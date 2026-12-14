"""
Minimal Modrinth API client used for the Content browser tab.
No API key is required for Modrinth's public API.

project_type: "mod" | "modpack" | "resourcepack" | "shader"
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Optional

from .security import ensure_within_directory, is_https_host, safe_filename

import requests

API_BASE = "https://api.modrinth.com/v2"
USER_AGENT = "GlassLauncher/1.0 (custom minecraft launcher)"

FOLDER_FOR_TYPE = {
    "mod": "mods",
    "resourcepack": "resourcepacks",
    "shader": "shaderpacks",
}

# Loader ids that are meaningful as a Modrinth "categories" facet for a given project type.
LOADER_FACET_APPLICABLE = {"mod": True, "modpack": True, "resourcepack": False, "shader": False}


def _headers():
    return {"User-Agent": USER_AGENT}


# IDs arrive from the page, so they are validated before being put in a URL path.
_VERSION_ID_RE = re.compile(r"^[A-Za-z0-9]{8}$")
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024


def search(
    query: str,
    project_type: str,
    loader: Optional[str] = None,
    game_version: Optional[str] = None,
    limit: int = 20,
    offset: int = 0,
) -> dict:
    # Shaders, resource packs, and modpacks aren't tied to a specific instance's mod loader
    # or Minecraft version the way individual mods are - browse everything for those.
    if project_type in ("shader", "resourcepack", "modpack"):
        loader = None
        game_version = None

    facets = [[f"project_type:{project_type}"]]
    if loader and loader != "vanilla" and LOADER_FACET_APPLICABLE.get(project_type):
        facets.append([f"categories:{loader}"])
    if game_version:
        facets.append([f"versions:{game_version}"])

    params = {
        "query": query,
        "limit": limit,
        "offset": offset,
        "facets": json.dumps(facets),
        "index": "relevance",
    }
    resp = requests.get(f"{API_BASE}/search", params=params, headers=_headers(), timeout=20)
    resp.raise_for_status()
    return resp.json()


def get_project_versions(
    project_id: str,
    loader: Optional[str] = None,
    game_version: Optional[str] = None,
    project_type: Optional[str] = None,
) -> list:
    if project_type in ("shader", "resourcepack", "modpack"):
        loader = None
        game_version = None

    params = {}
    if loader and loader != "vanilla":
        params["loaders"] = json.dumps([loader])
    if game_version:
        params["game_versions"] = json.dumps([game_version])
    resp = requests.get(f"{API_BASE}/project/{project_id}/version", params=params, headers=_headers(), timeout=20)
    resp.raise_for_status()
    return resp.json()


def filter_compatible_versions(
    versions: list,
    loader: Optional[str] = None,
    game_version: Optional[str] = None,
) -> list:
    """Defensive client-side filter on top of the API's own loader/game_version params -
    only keeps versions that actually declare support for the given loader and/or MC version.
    Versions are returned newest-first (Modrinth already sorts them that way)."""
    out = []
    for v in versions:
        if loader and loader not in ("vanilla",):
            if v.get("loaders") and loader not in v["loaders"]:
                continue
        if game_version:
            if v.get("game_versions") and game_version not in v["game_versions"]:
                continue
        out.append(v)
    return out


def download_file(url: str, dest_path: str, progress_cb=None, expected_sha512: Optional[str] = None) -> str:
    # Version metadata ultimately crosses the JS bridge, so do not trust either
    # the URL or destination just because the UI normally supplies them from
    # Modrinth. Only the official Modrinth CDN is accepted.
    if not is_https_host(url, {"cdn.modrinth.com"}):
        raise ValueError("Refusing to download content from an untrusted host.")

    parent = os.path.dirname(dest_path) or "."
    ensure_within_directory(parent, dest_path)
    os.makedirs(parent, exist_ok=True)

    tmp_path = dest_path + ".part"
    digest = hashlib.sha512()
    try:
        with requests.get(url, headers=_headers(), stream=True, timeout=60, allow_redirects=True) as r:
            r.raise_for_status()
            if not is_https_host(r.url, {"cdn.modrinth.com"}):
                raise ValueError("Modrinth redirected the download to an untrusted host.")
            total = int(r.headers.get("content-length", 0))
            if total > MAX_DOWNLOAD_BYTES:
                raise ValueError("That download is unexpectedly large.")
            written = 0
            last_report = 0.0
            with open(tmp_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=1 << 16):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > MAX_DOWNLOAD_BYTES:
                        raise ValueError("That download is unexpectedly large.")
                    f.write(chunk)
                    digest.update(chunk)
                    if progress_cb and total:
                        now = time.monotonic()
                        if now - last_report >= 0.1 or written >= total:
                            progress_cb(written, total)
                            last_report = now
        if expected_sha512 and digest.hexdigest().lower() != str(expected_sha512).lower():
            raise ValueError("The downloaded file didn't match Modrinth's checksum and was discarded.")
        os.replace(tmp_path, dest_path)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
    return dest_path


def install_content(
    instance_dir: str,
    project_type: str,
    version: dict,
    progress_cb=None,
) -> str:
    """Downloads the primary file of a Modrinth version into the right instance subfolder.
    For project_type == 'modpack', downloads the .mrpack to a temp path and returns that
    path instead (caller should then run launcher.install_modpack on it)."""
    files = version.get("files", [])
    primary = next((f for f in files if f.get("primary")), files[0] if files else None)
    if primary is None:
        raise ValueError("This version has no downloadable files.")

    filename = safe_filename(primary.get("filename", ""))
    url = str(primary.get("url", ""))

    if project_type == "modpack":
        dest_root = os.path.join(instance_dir, ".modrinth_cache")
    else:
        subfolder = FOLDER_FOR_TYPE.get(project_type, "mods")
        dest_root = os.path.join(instance_dir, subfolder)
    dest = os.path.join(dest_root, filename)
    ensure_within_directory(dest_root, dest)

    expected = (primary.get("hashes") or {}).get("sha512")
    return download_file(url, dest, progress_cb=progress_cb, expected_sha512=expected)


def trusted_version(version: object) -> dict:
    """A version dict that crossed the JS bridge is only used to find out *which*
    version the person picked: the real record (file URL, name, checksum,
    dependencies) is fetched again from Modrinth, so the page can't choose what
    gets written into an instance's folders."""
    version_id = version.get("id") if isinstance(version, dict) else None
    if not isinstance(version_id, str) or not _VERSION_ID_RE.fullmatch(version_id):
        raise ValueError("Invalid Modrinth version.")
    return get_version(version_id)


def get_version(version_id: str) -> dict:
    if not isinstance(version_id, str) or not _VERSION_ID_RE.fullmatch(version_id):
        raise ValueError("Invalid Modrinth version id.")
    resp = requests.get(f"{API_BASE}/version/{version_id}", headers=_headers(), timeout=20)
    resp.raise_for_status()
    return resp.json()


def resolve_dependencies(
    version: dict,
    loader: Optional[str] = None,
    game_version: Optional[str] = None,
    already_installed: Optional[set] = None,
    _seen: Optional[set] = None,
) -> list:
    """Recursively resolves a version's 'required' dependencies into a flat list of
    version dicts to also install. Skips optional/incompatible/embedded dependencies,
    anything already embedded in the jar, and anything whose project_id is in
    already_installed (a set of Modrinth project ids already present in the target
    instance - so a mod that several others depend on only gets downloaded once, and
    not re-downloaded on every subsequent install)."""
    if _seen is None:
        _seen = set()
    if already_installed is None:
        already_installed = set()

    resolved = []
    for dep in version.get("dependencies", []) or []:
        if dep.get("dependency_type") != "required":
            continue
        project_id = dep.get("project_id")
        if not project_id or project_id in _seen:
            continue
        _seen.add(project_id)
        if project_id in already_installed:
            continue  # already there - nothing to download, and assume its own deps are too

        dep_version = None
        try:
            version_id = dep.get("version_id")
            if version_id:
                dep_version = get_version(version_id)
            else:
                candidates = get_project_versions(project_id, loader=loader, game_version=game_version)
                candidates = filter_compatible_versions(candidates, loader=loader, game_version=game_version)
                if candidates:
                    dep_version = candidates[0]
        except Exception:
            dep_version = None

        if dep_version:
            resolved.append(dep_version)
            resolved.extend(resolve_dependencies(dep_version, loader, game_version, already_installed, _seen))

    return resolved


_CONTENT_FOLDER_TO_TYPE = {"mods": "mod", "resourcepacks": "resourcepack", "shaderpacks": "shader"}


def identify_installed_files(instance_dir: str, only: "set[tuple[str, str]] | None" = None) -> list:
    """Scans the instance's mods/resourcepacks/shaderpacks folders and identifies
    every file that matches something on Modrinth by content hash (via Modrinth's
    bulk hash-lookup endpoint). This is what actually landed on disk, so unlike
    parsing a modpack's index.json, it catches mods a pack bundled as raw files
    (in its `overrides/` folder) just as reliably as ones it listed as a tracked
    CDN download - a modpack shipping e.g. Sodium either way still gets picked up.
    `only`, if given, limits this to those (folder, filename) pairs - e.g. just the
    files the player added by hand - instead of the whole instance.
    Returns a list of {project_id, version_id, filename, project_type} dicts for
    every file Modrinth recognized; anything it doesn't recognize (private mods,
    hand-written configs, non-Modrinth content) is silently skipped."""
    import hashlib

    hash_to_file = {}  # sha1 hex -> (filename, project_type)
    for folder, project_type in _CONTENT_FOLDER_TO_TYPE.items():
        dir_path = os.path.join(instance_dir, folder)
        if not os.path.isdir(dir_path):
            continue
        for fname in os.listdir(dir_path):
            if only is not None and (folder, fname) not in only:
                continue
            fpath = os.path.join(dir_path, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                digest = hashlib.sha1()
                with open(fpath, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 16), b""):
                        digest.update(chunk)
                hash_to_file[digest.hexdigest()] = (fname, project_type)
            except Exception:
                continue

    if not hash_to_file:
        return []

    try:
        resp = requests.post(
            f"{API_BASE}/version_files",
            headers={**_headers(), "Content-Type": "application/json"},
            json={"hashes": list(hash_to_file.keys()), "algorithm": "sha1"},
            timeout=30,
        )
        resp.raise_for_status()
        matches = resp.json()
    except Exception:
        return []

    results = []
    for sha1, version in matches.items():
        entry = hash_to_file.get(sha1)
        if not entry or not version.get("project_id"):
            continue
        filename, project_type = entry
        results.append({
            "project_id": version["project_id"],
            "version_id": version.get("id"),
            "filename": filename,
            "project_type": project_type,
        })
    return results


def get_project(project_id: str) -> dict:
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        raise ValueError("Invalid Modrinth project id.")
    resp = requests.get(f"{API_BASE}/project/{project_id}", headers=_headers(), timeout=20)
    resp.raise_for_status()
    return resp.json()


def get_projects(project_ids: list) -> list:
    """Batch project lookup (title + icon_url, among other fields) for the
    Manage tab, so filling in display names for a whole list of installed
    mods/shaders/resource packs costs one request instead of one per item."""
    ids = [pid for pid in dict.fromkeys(project_ids) if pid]
    if not ids:
        return []
    resp = requests.get(
        f"{API_BASE}/projects", params={"ids": json.dumps(ids)}, headers=_headers(), timeout=20,
    )
    resp.raise_for_status()
    return resp.json()


# ----------------------------------------------------------- project icons
# Where Modrinth serves project icons from. Python downloads these on the
# page's behalf, so the host is pinned: a modpack's metadata or a compromised
# page can't turn this into "fetch any URL".
ICON_HOSTS = {"cdn.modrinth.com"}
MAX_ICON_DOWNLOAD_BYTES = 4 * 1024 * 1024


def is_allowed_icon_url(url: object) -> bool:
    return isinstance(url, str) and is_https_host(url, ICON_HOSTS)


def fetch_icon_bytes(url: str) -> bytes:
    """Downloads a Modrinth project icon. Only https://cdn.modrinth.com/... is
    accepted, redirects are refused (so the host can't be swapped after the
    check) and the size is capped. Raises ValueError/requests errors on failure."""
    if not is_allowed_icon_url(url):
        raise ValueError("That icon isn't hosted on Modrinth.")
    resp = requests.get(url, headers=_headers(), timeout=20, stream=True, allow_redirects=False)
    try:
        if 300 <= resp.status_code < 400:
            raise ValueError("Modrinth redirected the icon somewhere unexpected.")
        resp.raise_for_status()
        declared = resp.headers.get("Content-Length", "")
        if declared.isdigit() and int(declared) > MAX_ICON_DOWNLOAD_BYTES:
            raise ValueError("That icon is too large.")
        data = bytearray()
        for chunk in resp.iter_content(1 << 16):
            data += chunk
            if len(data) > MAX_ICON_DOWNLOAD_BYTES:
                raise ValueError("That icon is too large.")
        return bytes(data)
    finally:
        resp.close()


def project_icon_url(project_id: str) -> Optional[str]:
    """The project's icon URL, or None if it has none / the lookup fails."""
    try:
        url = get_project(project_id).get("icon_url")
    except Exception:
        return None
    return url if is_allowed_icon_url(url) else None


def lookup_pack_icon_url(mrpack_path: str) -> Optional[str]:
    """For a .mrpack the player already has on disk: if it's a file Modrinth
    hosts (the usual case - it was downloaded from there), the icon of the
    project it belongs to. Identified by the file's SHA-1 like the content
    hash lookup above; a pack from anywhere else simply has no icon (None).
    Never raises - this is a nicety, not something an import should fail over."""
    import hashlib

    try:
        digest = hashlib.sha1()
        with open(mrpack_path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                digest.update(chunk)
        sha1 = digest.hexdigest()
        resp = requests.post(
            f"{API_BASE}/version_files",
            headers={**_headers(), "Content-Type": "application/json"},
            json={"hashes": [sha1], "algorithm": "sha1"},
            timeout=20,
        )
        resp.raise_for_status()
        version = resp.json().get(sha1)
        project_id = version.get("project_id") if isinstance(version, dict) else None
        return project_icon_url(project_id) if project_id else None
    except Exception:
        return None
