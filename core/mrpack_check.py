"""Checks a Modrinth modpack (.mrpack) the player picked from disk *before*
anything is installed from it.

Why this exists: minecraft_launcher_lib installs a pack by downloading
whatever URL each file entry lists (any host, any scheme), then reading each
bundled override fully into memory. A pack the player downloaded from some
random site isn't vetted by Modrinth the way a pack installed through the
launcher's own Modrinth search is, so before handing it over this verifies:

  * it really is a zip with a Modrinth index of the expected shape
    (and says so clearly if it's a CurseForge pack, which isn't supported);
  * every download comes from a host Modrinth's pack format permits, over https;
  * every file path - both index entries and bundled overrides - is a plain
    relative path that can't climb out of the instance folder;
  * nothing can overwrite the launcher's own bookkeeping files;
  * the sizes are sane (no zip bombs).

Everything raises MrpackError with a message meant to be shown to the player.
"""
from __future__ import annotations

import json
import os
import re
import zipfile
from typing import Optional

from .security import is_https_host

# Modrinth's published rules for where a pack's files may be downloaded from.
ALLOWED_DOWNLOAD_HOSTS = {"cdn.modrinth.com", "github.com", "raw.githubusercontent.com", "gitlab.com"}

MAX_MRPACK_BYTES = 1024 * 1024 * 1024          # the .mrpack itself
MAX_INDEX_BYTES = 16 * 1024 * 1024
MAX_INDEX_FILES = 20_000
MAX_ZIP_ENTRIES = 60_000
MAX_OVERRIDE_FILE_BYTES = 512 * 1024 * 1024    # minecraft_launcher_lib reads each whole file into memory
MAX_OVERRIDES_TOTAL_BYTES = 2 * 1024 * 1024 * 1024

# Files in an instance's root that belong to the launcher, not the pack.
RESERVED_ROOT_NAMES = {"instance.json", "content.json", "icon.png"}

_OVERRIDE_PREFIXES = ("overrides/", "client-overrides/")
_SHA1_RE = re.compile(r"^[0-9a-fA-F]{40}$")


class MrpackError(ValueError):
    """The pack can't (or shouldn't) be installed. str(e) is player-facing."""


def _clean_relative_path(path: object, what: str) -> str:
    """A pack-supplied path, normalised to forward slashes, or MrpackError."""
    if not isinstance(path, str) or not path:
        raise MrpackError(f"This pack has an invalid file path ({what}).")
    if "\x00" in path or "\\" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        raise MrpackError(f"This pack has a file path that isn't allowed: {path[:80]}")
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise MrpackError(f"This pack has a file path that isn't allowed: {path[:80]}")
    if len(path) > 400:
        raise MrpackError("This pack has a file path that is too long.")
    if len(parts) == 1 and parts[0].lower() in RESERVED_ROOT_NAMES:
        raise MrpackError(f"This pack tries to replace a launcher file ({parts[0]}).")
    return path


def _read_index(zf: zipfile.ZipFile) -> dict:
    names = set(zf.namelist())
    if "modrinth.index.json" not in names:
        if "manifest.json" in names:
            raise MrpackError("This looks like a CurseForge modpack. Only Modrinth packs (.mrpack) are supported.")
        raise MrpackError("This isn't a valid .mrpack file (no modrinth.index.json inside).")
    info = zf.getinfo("modrinth.index.json")
    if info.file_size > MAX_INDEX_BYTES:
        raise MrpackError("This pack's index is unreasonably large.")
    with zf.open(info) as f:
        raw = f.read(MAX_INDEX_BYTES + 1)
    if len(raw) > MAX_INDEX_BYTES:
        raise MrpackError("This pack's index is unreasonably large.")
    try:
        index = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        raise MrpackError("This pack's index couldn't be read - the file may be corrupted.") from None
    if not isinstance(index, dict):
        raise MrpackError("This pack's index is malformed.")
    return index


def _loader_from_dependencies(deps: dict) -> "tuple[str, Optional[str]]":
    for key, loader in (("forge", "forge"), ("neoforge", "neoforge"), ("fabric-loader", "fabric"), ("quilt-loader", "quilt")):
        if key in deps:
            return loader, str(deps[key])
    return "vanilla", None


def _clean_text(value: object, limit: int) -> str:
    text = "".join(ch for ch in str(value or "") if ch.isprintable()).strip()
    return text[:limit]


def inspect_mrpack(path: str) -> dict:
    """Validates the pack and returns {"name", "summary", "version_id",
    "minecraft_version", "loader", "loader_version", "file_count",
    "override_count"}. Raises MrpackError if it shouldn't be installed."""
    try:
        size = os.path.getsize(path)
    except OSError:
        raise MrpackError("That file couldn't be opened.") from None
    if size > MAX_MRPACK_BYTES:
        raise MrpackError("That modpack file is too large (1 GB max).")
    if not str(path).lower().endswith(".mrpack"):
        raise MrpackError("Please choose a .mrpack file.")
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        raise MrpackError("That isn't a valid .mrpack file (it isn't a zip archive).") from None

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise MrpackError("This pack contains an unreasonable number of files.")

        # -- every archive entry name, whether or not it's an override
        override_count = 0
        override_total = 0
        for zi in infos:
            name = zi.filename
            if "\x00" in name or "\\" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise MrpackError(f"This pack contains a file path that isn't allowed: {name[:80]}")
            if any(seg == ".." for seg in name.split("/")):
                raise MrpackError(f"This pack contains a file path that isn't allowed: {name[:80]}")
            prefix = next((p for p in _OVERRIDE_PREFIXES if name.startswith(p)), None)
            if prefix is None or name.endswith("/"):
                continue
            _clean_relative_path(name[len(prefix):], "override")
            if zi.file_size > MAX_OVERRIDE_FILE_BYTES:
                raise MrpackError(f"This pack contains a file that is too large to install safely: {name[:80]}")
            override_count += 1
            override_total += zi.file_size
            if override_total > MAX_OVERRIDES_TOTAL_BYTES:
                raise MrpackError("This pack's bundled files are too large to install safely.")

        index = _read_index(zf)

    # -- index shape
    if index.get("formatVersion") != 1:
        raise MrpackError("This pack uses an unsupported .mrpack format version.")
    if index.get("game") != "minecraft":
        raise MrpackError("This pack isn't for Minecraft.")
    name = _clean_text(index.get("name"), 80)
    if not name:
        raise MrpackError("This pack has no name.")
    deps = index.get("dependencies")
    if not isinstance(deps, dict) or not isinstance(deps.get("minecraft"), str) or not deps["minecraft"]:
        raise MrpackError("This pack doesn't say which Minecraft version it needs.")
    if not isinstance(index.get("versionId"), str):
        raise MrpackError("This pack's index is missing its version.")
    files = index.get("files")
    if not isinstance(files, list):
        raise MrpackError("This pack's file list is malformed.")
    if len(files) > MAX_INDEX_FILES:
        raise MrpackError("This pack lists an unreasonable number of files.")

    # -- each listed download
    for entry in files:
        if not isinstance(entry, dict):
            raise MrpackError("This pack's file list is malformed.")
        _clean_relative_path(entry.get("path"), "file list")
        hashes = entry.get("hashes")
        if not isinstance(hashes, dict) or not _SHA1_RE.fullmatch(str(hashes.get("sha1", ""))):
            raise MrpackError(f"This pack has a file without a valid checksum: {str(entry.get('path'))[:80]}")
        downloads = entry.get("downloads")
        if not isinstance(downloads, list) or not downloads or not all(isinstance(u, str) for u in downloads):
            raise MrpackError(f"This pack has a file with no download link: {str(entry.get('path'))[:80]}")
        for url in downloads:
            if not is_https_host(url, ALLOWED_DOWNLOAD_HOSTS):
                host = _host_for_message(url)
                raise MrpackError(f"This pack downloads files from {host}, which isn't allowed. Modrinth packs may only use Modrinth, GitHub or GitLab.")
        env = entry.get("env")
        if env is not None and (not isinstance(env, dict) or "client" not in env):
            raise MrpackError("This pack's file list is malformed.")

    loader, loader_version = _loader_from_dependencies(deps)
    return {
        "name": name,
        "summary": _clean_text(index.get("summary"), 300),
        "version_id": _clean_text(index.get("versionId"), 80),
        "minecraft_version": deps["minecraft"],
        "loader": loader,
        "loader_version": loader_version,
        "file_count": len(files),
        "override_count": override_count,
    }


def _host_for_message(url: str) -> str:
    from urllib.parse import urlparse

    try:
        parsed = urlparse(url)
        if parsed.scheme.lower() != "https":
            return f"a non-https address ({parsed.scheme or 'no scheme'})"
        return parsed.hostname or "an unknown host"
    except Exception:
        return "an unknown host"
