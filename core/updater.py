"""
Self-update from GitHub Releases on the GLauncher repo.

This tracks the repo's *latest published release* (tag name, release name,
and changelog body) rather than raw commits, so the update prompt can show
a real version name and changelog instead of a commit hash. That means
updates only show up once a release is actually published on GitHub - a
push to `main` alone won't trigger anything. When it's time to ship an
update, publish a GitHub Release (Releases > Draft a new release) and this
picks it up on its own.

The release's own source zip is what gets applied: every file in it is
compared (by content hash) against what's on disk and any that are missing
or different get installed, except a short exclusion list (see
EXCLUDED_FROM_SYNC below) - so a release that adds a brand new file or
folder just installs it, no code change needed here to recognise it. After
installing, everything is compared again and the update fails loudly if
anything didn't land. The data/ directory (accounts, instances, settings)
is always left untouched.

check_file_integrity() runs that same comparison, once per install and again
whenever a new release comes out, but only ever *reports* what it finds -
nothing on disk changes until apply_file_repair() is called, which only ever
happens after the person using the launcher explicitly agrees. Declining is
remembered per release (discard_file_repair()) so the same one isn't asked
about again on every launch. Files it replaces are copied to data/backups/
first.
The updater deliberately does not execute pip after downloading release
source; dependency changes must be installed by the trusted build/install
process rather than by network-delivered requirements.txt. That process is
launcher.py (frozen into the exe, so an update can't alter it). Normally the
exe simply contains the libraries (it imports everything the app needs, so
PyInstaller bundles it) and runs this code on its own bundled Python; only an
exe built without them falls back to a separate Python, where launcher.py
installs what's missing - but only exact pins of the libraries it was built
with, never anything an update's requirements.txt merely names.

This only takes effect while the app's code is plain .py files on disk - i.e.
`python main.py` directly, or `launcher.py` (see that file) running main.py
either as a separate Python process or inside the launcher's own exe (the
exe is frozen, but main.py, api.py and core/ are still files next to it). If
main.py itself were ever frozen directly with PyInstaller, the running
executable would be a compiled binary that new .py files wouldn't affect, so
the check is skipped in that case (see is_frozen()) - `launcher.py` exists
specifically so that doesn't happen.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Callable, Optional
from pathlib import PurePosixPath

from .security import ensure_within_directory, is_https_host
from .instances import _launcher_root

REPO = "lazvom00/GLauncher"
API_LATEST_RELEASE_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
USER_AGENT = "GLauncher-updater"

VERSION_FILENAME = ".glauncher_version"

# Everything in the launcher root is synced from a release EXCEPT these -
# so a release that adds a brand new file or folder just shows up after
# updating, with nothing to configure here. data/ is the user's accounts,
# instances and settings; python-embed/ is the runtime a packaged .exe
# runs on (see scripts/setup_python_embed.ps1); the rest is either
# bookkeeping that doesn't belong in a running install, or metadata that
# only makes sense inside a git checkout, not something GitHub's own
# release zipball can strip out on its own.
EXCLUDED_FROM_SYNC = {
    "data", "python-embed", "__pycache__", VERSION_FILENAME,
    ".git", ".github", ".gitignore", ".gitattributes", "LICENSE",
}

MAX_UPDATE_ARCHIVE_BYTES = 250 * 1024 * 1024

# Two distinct stages, two distinct expected hosts - conflating them is what
# made every real update report "unexpected update host":
#  1. The release JSON's own "zipball_url" field is an api.github.com URL
#     (e.g. https://api.github.com/repos/<repo>/zipball/<tag>) - that's the
#     host GitHub documents for this field, so it's what gets checked before
#     we ever follow it.
#  2. Actually requesting that URL 302s to a signed, short-lived download on
#     codeload.github.com - that's the host that must serve the real bytes,
#     checked against resp.geturl() in apply_update() after redirects.
ALLOWED_API_ZIP_HOSTS = {"api.github.com"}
ALLOWED_ZIP_HOSTS = {"codeload.github.com", "github.com"}

# Extracted releases waiting on a user decision from check_file_integrity(),
# keyed by token. In-memory only (one running process) - see
# discard_pending_verifications() for cleanup on shutdown.
_PENDING_VERIFICATIONS: dict = {}


def is_hosted() -> bool:
    """True when launcher.py's exe is running this code from the .py files next to it,
    on the exe's own bundled Python (it sets sys.glauncher_hosted)."""
    return bool(getattr(sys, "glauncher_hosted", False))


def is_frozen() -> bool:
    """True when this code is compiled INTO the executable, so replacing .py files
    on disk can't change it. (A hosted exe is frozen too, but its app code is plain
    files - exactly what the self-updater can replace - so it doesn't count.)"""
    return bool(getattr(sys, "frozen", False)) and not is_hosted()


def _version_file() -> str:
    return os.path.join(_launcher_root(), VERSION_FILENAME)


def get_local_release() -> Optional[dict]:
    """The release we last updated to: {"tag", "name"}, or None if this
    install has never recorded one (fresh checkout, or updater just added)."""
    try:
        with open(_version_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if not data.get("tag"):
            return None
        return data
    except Exception:
        return None


def _read_state() -> dict:
    try:
        with open(_version_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_state(**changes) -> None:
    """Merges into the version file rather than replacing it, so the release
    we're on and the "verified" marker never clobber each other."""
    state = _read_state()
    state.update(changes)
    try:
        with open(_version_file(), "w", encoding="utf-8") as f:
            json.dump(state, f)
    except OSError:
        pass


def _set_local_release(tag: str, name: str) -> None:
    _write_state(tag=tag, name=name)


def _get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_remote_release() -> Optional[dict]:
    """The latest published release: {"tag", "name", "body", "date",
    "zip_url"}, or None if the repo has no releases published yet. Raises
    on any other network/API failure - callers should catch and surface it."""
    try:
        data = _get_json(API_LATEST_RELEASE_URL)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        if e.code == 403 and e.headers and e.headers.get("X-RateLimit-Remaining") == "0":
            # GitHub's unauthenticated API limit is 60 requests/hour, shared
            # by everyone behind the same IP (offices, CGNAT, VPNs...) - easy
            # to hit without it meaning anything is actually wrong.
            raise RuntimeError("GitHub API rate limit exceeded for your network - try again later.") from e
        raise
    zip_url = data["zipball_url"]
    if not is_https_host(zip_url, ALLOWED_API_ZIP_HOSTS):
        raise ValueError("GitHub returned an unexpected update host.")
    # Host alone isn't enough: api.github.com serves every repo on GitHub. The
    # archive must be this repo's own zipball.
    if not urllib.parse.urlparse(zip_url).path.startswith(f"/repos/{REPO}/zipball/"):
        raise ValueError("GitHub returned an update that isn't from the GLauncher repository.")
    if data.get("draft") or data.get("prerelease"):
        return None
    return {
        "tag": data["tag_name"],
        "name": data.get("name") or data["tag_name"],
        "body": data.get("body") or "",
        "date": data.get("published_at", ""),
        "zip_url": zip_url,
    }


def check_for_update() -> dict:
    """Returns a dict describing update status, or {"error": ...}. Never
    raises. If this is the very first check (no local release recorded
    yet), the current latest release is adopted as the baseline silently,
    rather than reporting an "update" for a version that may already be
    what's on disk."""
    if is_frozen():
        return {"update_available": False, "frozen": True}
    try:
        remote = get_remote_release()
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError, RuntimeError) as e:
        return {"error": str(e)}

    if remote is None:
        local = get_local_release()
        return {"update_available": False, "current": local["name"] if local else None, "no_releases": True}

    local = get_local_release()
    if local is None:
        _set_local_release(remote["tag"], remote["name"])
        return {"update_available": False, "current": remote["name"]}

    return {
        "update_available": local["tag"] != remote["tag"],
        "current": local["name"],
        "latest": remote["name"],
        "latest_tag": remote["tag"],
        "body": remote["body"],
        "date": remote["date"],
    }


def _safe_extract_zip(archive_bytes: bytes, destination: str) -> None:
    """Extract only normal relative files/directories and reject Zip Slip paths."""
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
        root = os.path.abspath(destination)
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if not name or name.startswith("/"):
                raise RuntimeError("Unsafe path in update archive.")
            path = PurePosixPath(name)
            if any(part in {"", ".", ".."} for part in path.parts):
                raise RuntimeError("Unsafe path in update archive.")
            if any(":" in part for part in path.parts):
                raise RuntimeError("Unsafe drive-qualified path in update archive.")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise RuntimeError("Symlinks are not allowed in update archives.")
            target = os.path.abspath(os.path.join(root, *path.parts))
            if target != root and not target.startswith(root + os.sep):
                raise RuntimeError("Unsafe path in update archive.")
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst, length=1 << 16)

# Line endings are normalised for these before hashing, so a Windows checkout
# with CRLF conversion doesn't look "changed" against GitHub's LF archive.
_TEXT_SUFFIXES = {
    ".py", ".js", ".css", ".html", ".md", ".txt", ".json", ".ps1", ".bat",
    ".cfg", ".toml", ".yml", ".yaml", ".svg",
}


def _digest(data: bytes, name: str) -> str:
    if os.path.splitext(name)[1].lower() in _TEXT_SUFFIXES:
        data = data.replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def _digest_path(path: str, name: str) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            return _digest(f.read(), name)
    except OSError:
        return None


def _download_release(remote: dict, update: Callable[[Optional[float], str], None],
                      span: float, label: str) -> bytes:
    """Fetches the release zip, enforcing the redirect-host and size limits.
    Progress is reported over 0..span."""
    update(0, label)
    req = urllib.request.Request(remote["zip_url"], headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp:
        final_url = resp.geturl()
        if not is_https_host(final_url, ALLOWED_ZIP_HOSTS):
            raise RuntimeError("GitHub redirected the update to an unexpected host.")
        total = resp.length or 0
        if total and total > MAX_UPDATE_ARCHIVE_BYTES:
            raise RuntimeError("Update archive is unexpectedly large.")
        chunks = []
        read = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            read += len(chunk)
            if read > MAX_UPDATE_ARCHIVE_BYTES:
                raise RuntimeError("Update archive exceeds the safety limit.")
            chunks.append(chunk)
            if total:
                update(min(span, span * read / total), label)
            else:
                update(None, label)
        return b"".join(chunks)


def _extract_release(archive_bytes: bytes, tmp: str) -> str:
    _safe_extract_zip(archive_bytes, tmp)
    # GitHub's release/zipball archives contain one top-level folder,
    # e.g. "lazvom-GLauncher-abc1234".
    entries = os.listdir(tmp)
    if len(entries) != 1:
        raise RuntimeError("Unexpected archive layout from GitHub.")
    return os.path.join(tmp, entries[0])


def _release_files(extracted_root: str) -> "list[str]":
    """Every file the release ships (posix-style relative paths), minus the
    top-level entries in EXCLUDED_FROM_SYNC."""
    out = []
    for top in sorted(os.listdir(extracted_root)):
        if top in EXCLUDED_FROM_SYNC:
            continue
        base = os.path.join(extracted_root, top)
        if os.path.isdir(base):
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for fn in filenames:
                    full = os.path.join(dirpath, fn)
                    out.append(os.path.relpath(full, extracted_root).replace(os.sep, "/"))
        else:
            out.append(top)
    return out


def _plan_sync(extracted_root: str, root: str) -> "tuple[list[str], list[str]]":
    """Compares the release against the install on disk. Returns
    (missing, changed) as lists of relative paths."""
    missing, changed = [], []
    for rel in _release_files(extracted_root):
        parts = rel.split("/")
        dest = os.path.join(root, *parts)
        ensure_within_directory(root, dest)
        if not os.path.isfile(dest):
            missing.append(rel)
            continue
        if _digest_path(dest, rel) != _digest_path(os.path.join(extracted_root, *parts), rel):
            changed.append(rel)
    return missing, changed


def _install_files(extracted_root: str, root: str, rels: "list[str]",
                   backup_dir: Optional[str],
                   update: Callable[[Optional[float], str], None],
                   lo: float, hi: float, label: str) -> None:
    """Copies each file into place (via a temp file + rename, so a failure
    never leaves a half-written .py behind), backing up whatever it replaces."""
    total = max(len(rels), 1)
    for i, rel in enumerate(rels):
        parts = rel.split("/")
        src = os.path.join(extracted_root, *parts)
        dest = os.path.join(root, *parts)
        ensure_within_directory(root, dest)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if backup_dir and os.path.isfile(dest):
            saved = os.path.join(backup_dir, *parts)
            os.makedirs(os.path.dirname(saved), exist_ok=True)
            shutil.copy2(dest, saved)
        staged = dest + ".glauncher_new"
        try:
            shutil.copyfile(src, staged)
            try:
                os.replace(staged, dest)
            except PermissionError:
                os.chmod(dest, stat.S_IREAD | stat.S_IWRITE)  # read-only file (Windows)
                os.replace(staged, dest)
        finally:
            if os.path.exists(staged):
                try:
                    os.remove(staged)
                except OSError:
                    pass
        update(lo + (hi - lo) * (i + 1) / total, label)


def _backup_dir(kind: str) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return os.path.join(_launcher_root(), "data", "backups", f"{stamp}-{kind}")


def _prune_backups(keep: int = 3) -> None:
    base = os.path.join(_launcher_root(), "data", "backups")
    try:
        dirs = sorted(d for d in os.listdir(base) if os.path.isdir(os.path.join(base, d)))
    except OSError:
        return
    for d in dirs[:-keep]:
        shutil.rmtree(os.path.join(base, d), ignore_errors=True)


def _sync_release(extracted_root: str, root: str, kind: str,
                  update: Callable[[Optional[float], str], None],
                  lo: float, hi: float, label: str) -> "tuple[list[str], list[str]]":
    """Installs whatever is missing/changed, then compares again and raises
    if anything still doesn't match - so a silent partial install can't
    pass for a successful one. Returns (missing, changed) as found."""
    missing, changed = _plan_sync(extracted_root, root)
    if missing or changed:
        backup = _backup_dir(kind) if changed else None
        _install_files(extracted_root, root, missing + changed, backup, update, lo, hi, label)
        _prune_backups()
        left_missing, left_changed = _plan_sync(extracted_root, root)
        leftover = left_missing + left_changed
        if leftover:
            shown = ", ".join(leftover[:5]) + (" ..." if len(leftover) > 5 else "")
            raise RuntimeError(f"Some files could not be installed: {shown}")
    return missing, changed


def _summary(missing: "list[str]", changed: "list[str]") -> str:
    parts = []
    if missing:
        parts.append(f"{len(missing)} new file{'s' if len(missing) != 1 else ''}")
    if changed:
        parts.append(f"{len(changed)} updated")
    return ", ".join(parts) if parts else "no file changes"


def apply_update(update: Callable[[Optional[float], str], None]) -> dict:
    """Downloads the latest release's source zip and installs every file in
    it that's missing or different (see EXCLUDED_FROM_SYNC for what's left
    alone), then re-checks that everything landed. Dependency installation
    is intentionally not performed by the self-updater.
    `update(progress, detail)` is called as work proceeds, matching the
    TaskManager work_fn convention (progress is 0..1, or None while
    indeterminate). Returns {"tag", "name", "installed", "updated"} on
    success; raises on failure so the caller's task ends up in the "error"
    state."""
    if is_frozen():
        raise RuntimeError("Auto-update isn't available for this build yet.")

    remote = get_remote_release()
    if remote is None:
        raise RuntimeError("No published release found.")

    archive_bytes = _download_release(remote, update, 0.55, "Downloading update...")

    update(0.6, "Extracting...")
    root = _launcher_root()
    with tempfile.TemporaryDirectory(prefix="glauncher_update_") as tmp:
        extracted_root = _extract_release(archive_bytes, tmp)
        update(0.65, "Applying update...")
        missing, changed = _sync_release(extracted_root, root, "update", update, 0.65, 0.98, "Applying update...")

    # Do not run pip against files that just arrived over the network.
    # Dependencies must be installed separately from the trusted build process.
    _set_local_release(remote["tag"], remote["name"])
    _write_state(verified_tag=remote["tag"])
    update(1.0, f"Update installed ({_summary(missing, changed)})")
    return {"tag": remote["tag"], "name": remote["name"], "installed": len(missing), "updated": len(changed)}


def is_dev_checkout() -> bool:
    """A git checkout (or an explicit opt-out) is a developer's working copy,
    where "changed" just means "being worked on" - never auto-repair those."""
    if os.environ.get("GLAUNCHER_SKIP_VERIFY"):
        return True
    return os.path.exists(os.path.join(_launcher_root(), ".git"))


def should_verify() -> bool:
    """False once verified (a clean install, or an accepted repair);
    otherwise True as long as we're not frozen and not a dev checkout. A
    previous decline does not disable this permanently - it only suppresses
    the specific release that was declined, which check_file_integrity()
    checks once it knows the current release's tag."""
    if is_frozen() or is_dev_checkout():
        return False
    return not _read_state().get("verified_tag")


def check_file_integrity(update: Optional[Callable[[Optional[float], str], None]] = None) -> dict:
    """Downloads the latest release and compares it against what's on disk -
    read-only, nothing on disk is touched. If nothing is missing or changed
    there's nothing to ask consent for, so this marks it verified itself and
    returns {"up_to_date": True}. Otherwise it returns the counts/paths found
    plus a `token` that must be passed to apply_file_repair() or
    discard_file_repair() - the extracted release is kept on disk (in a temp
    dir) under that token until one of those is called or discard_pending_
    verification() is used to clean up an abandoned one (e.g. on app exit).
    Raises on network/API failure - nothing is marked verified, so the next
    launch retries."""
    update = update or (lambda progress, detail: None)
    if not should_verify():
        return {"skipped": True}

    update(None, "Checking for the latest release...")
    remote = get_remote_release()
    if remote is None:
        return {"no_releases": True}
    if remote["tag"] == _read_state().get("verify_declined_tag"):
        # Already asked about this exact release and the answer was no -
        # don't ask again until a newer one is published.
        return {"skipped": True}

    archive_bytes = _download_release(remote, update, 0.7, "Downloading launcher files...")
    update(0.8, "Comparing files...")
    root = _launcher_root()
    tmp = tempfile.mkdtemp(prefix="glauncher_verify_")
    try:
        extracted_root = _extract_release(archive_bytes, tmp)
        missing, changed = _plan_sync(extracted_root, root)
        if not missing and not changed:
            shutil.rmtree(tmp, ignore_errors=True)
            _set_local_release(remote["tag"], remote["name"])
            _write_state(verified_tag=remote["tag"])
            update(1.0, "Files verified - everything matches.")
            return {"tag": remote["tag"], "name": remote["name"], "up_to_date": True}
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise

    token = os.path.basename(tmp)
    _PENDING_VERIFICATIONS[token] = {"tmp": tmp, "extracted_root": extracted_root, "root": root, "remote": remote}
    update(1.0, f"Found {_summary(missing, changed)} to restore - waiting for confirmation.")
    return {
        "tag": remote["tag"], "name": remote["name"],
        "missing": len(missing), "changed": len(changed),
        "files": (missing + changed)[:20],
        "token": token,
    }


def apply_file_repair(token: str, update: Optional[Callable[[Optional[float], str], None]] = None) -> dict:
    """Installs the files check_file_integrity() found missing/changed, using
    the release it already downloaded for that token. Only ever called after
    the user has explicitly agreed."""
    update = update or (lambda progress, detail: None)
    pending = _PENDING_VERIFICATIONS.pop(token, None)
    if pending is None:
        raise RuntimeError("This file check has expired - run it again.")
    try:
        missing, changed = _sync_release(pending["extracted_root"], pending["root"], "repair", update, 0, 0.9, "Restoring files...")
    finally:
        shutil.rmtree(pending["tmp"], ignore_errors=True)
    remote = pending["remote"]
    _set_local_release(remote["tag"], remote["name"])
    _write_state(verified_tag=remote["tag"])
    update(1.0, f"Files verified ({_summary(missing, changed)})")
    return {
        "tag": remote["tag"], "name": remote["name"],
        "missing": len(missing), "changed": len(changed),
        "repaired": len(missing) + len(changed),
        "files": (missing + changed)[:20],
    }


def discard_file_repair(token: str) -> None:
    """Called when the user declines. Nothing is installed; the release is
    remembered as declined so the same one isn't offered again on every
    launch (a new release can still prompt again)."""
    pending = _PENDING_VERIFICATIONS.pop(token, None)
    if pending is None:
        return
    shutil.rmtree(pending["tmp"], ignore_errors=True)
    _write_state(verify_declined_tag=pending["remote"]["tag"])


def discard_pending_verifications() -> None:
    """Cleans up any check_file_integrity() temp dirs nobody responded to -
    call on app shutdown. Does not mark anything as declined, so the check
    runs again (and re-downloads) next launch."""
    for token in list(_PENDING_VERIFICATIONS):
        pending = _PENDING_VERIFICATIONS.pop(token)
        shutil.rmtree(pending["tmp"], ignore_errors=True)


def restart_app() -> None:
    """Relaunches the same executable/script with the same arguments and
    ends this process. Call after apply_update() succeeds so the freshly
    copied files actually take effect."""
    python = sys.executable
    if is_hosted():
        # sys.executable is GLauncher.exe, and sys.argv[0] is main.py (set by the launcher
        # for the script's benefit) - which the exe must not be handed as an argument.
        args = [python] + sys.argv[1:]
    else:
        args = [python] + sys.argv
    os.execv(python, args)
