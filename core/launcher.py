"""
Thin wrapper around minecraft_launcher_lib that gives us:
- version listing (release / snapshot / old versions)
- installing vanilla / fabric / forge / neoforge / quilt
- building launch options + launching the game
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from typing import Callable, Optional
from urllib.parse import quote

import minecraft_launcher_lib as mll
import requests

try:  # explicit import: only minecraft-launcher-lib 8.0+ has this package
    import minecraft_launcher_lib.mod_loader  # noqa: F401
except ImportError as _e:
    raise RuntimeError(
        "GLauncher needs minecraft-launcher-lib 8.0 or newer (found "
        f"{getattr(mll, '__version__', None) or 'an older version'}). "
        "Run:  python -m pip install -U -r requirements.txt"
    ) from _e

LOADERS = ["vanilla", "fabric", "quilt", "forge", "neoforge"]
LOADER_LABELS = {
    "vanilla": "Vanilla",
    "fabric": "Fabric",
    "quilt": "Quilt",
    "forge": "Forge",
    "neoforge": "NeoForge",
}


def offline_uuid(username: str) -> str:
    """Reproduces Minecraft's offline-mode UUID algorithm
    (MD5 of 'OfflinePlayer:<name>', version/variant bits patched to v3)."""
    digest = bytearray(hashlib.md5(f"OfflinePlayer:{username}".encode("utf-8")).digest())
    digest[6] = (digest[6] & 0x0F) | 0x30
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def get_version_list(include_snapshots: bool = True, include_old: bool = False):
    """Returns vanilla version dicts: {id, type, releaseTime}."""
    versions = mll.utils.get_version_list()
    out = []
    for v in versions:
        t = v["type"]
        if t == "release":
            out.append(v)
        elif t == "snapshot" and include_snapshots:
            out.append(v)
        elif t in ("old_beta", "old_alpha") and include_old:
            out.append(v)
    return out


# --------------------------------------------------------------------------
# Mod loader version lookups
#
# minecraft-launcher-lib's mod_loader package (8.0+) does the installing, but
# its *listing* code has gaps that made the version pickers unreliable:
#   - requests are made with no timeout and no status check, so an outage hangs
#     the UI or surfaces as a JSON decode error;
#   - Fabric/Quilt return every loader build ever made instead of the ones that
#     exist for the chosen Minecraft version;
#   - Forge lists builds oldest-first, so "latest" resolved to the oldest build;
#   - NeoForge parsing assumes the old "21.1.x" scheme and mislabels the new
#     year-based Minecraft versions (NeoForge "26.1.0.10-beta" is Minecraft
#     26.1, not 1.26.1).
# The subclasses below replace only the listing methods; installation is still
# done by the library.
# --------------------------------------------------------------------------
_HTTP_TIMEOUT = 15
_CACHE_TTL_SECONDS = 15 * 60
_USER_AGENT = "GLauncher (loader version lookup)"
_SAFE_VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
_http_cache: dict = {}
_http_cache_lock = threading.Lock()

_FABRIC_META = "https://meta.fabricmc.net/v2/versions"
_FABRIC_INSTALLER_MAVEN = "https://maven.fabricmc.net/net/fabricmc/fabric-installer/maven-metadata.xml"
_QUILT_META = "https://meta.quiltmc.org/v3/versions"
_QUILT_INSTALLER_MAVEN = "https://maven.quiltmc.org/repository/release/org/quiltmc/quilt-installer/maven-metadata.xml"
_FORGE_METADATA = "https://maven.minecraftforge.net/net/minecraftforge/forge/maven-metadata.xml"
_NEOFORGE_VERSIONS = "https://maven.neoforged.net/api/maven/versions/releases/net/neoforged/neoforge"


def _http_get(url: str) -> requests.Response:
    """GET with a timeout and a 15 minute cache of *successful* responses only
    (a failure is never cached, so the next attempt retries)."""
    now = time.monotonic()
    with _http_cache_lock:
        hit = _http_cache.get(url)
        if hit and now - hit[0] < _CACHE_TTL_SECONDS:
            return hit[1]
    resp = requests.get(url, headers={"User-Agent": _USER_AGENT}, timeout=_HTTP_TIMEOUT)
    resp.raise_for_status()
    with _http_cache_lock:
        _http_cache[url] = (now, resp)
    return resp


def _http_json(url: str):
    try:
        return _http_get(url).json()
    except ValueError as e:  # a captive portal / error page instead of JSON
        raise RuntimeError(f"Unexpected response from {url.split('/')[2]}.") from e


def _maven_versions(url: str) -> "list[str]":
    """Every <version> in a maven-metadata.xml, in file order."""
    return re.findall(r"<version>\s*([^<\s]+)\s*</version>", _http_get(url).text)


def _maven_release(url: str) -> str:
    text = _http_get(url).text
    for tag in ("release", "latest"):
        m = re.search(rf"<{tag}>\s*([^<\s]+)\s*</{tag}>", text)
        if m:
            return m.group(1)
    raise RuntimeError("Couldn't determine the latest installer version.")


def _numeric_key(version: str) -> tuple:
    """1.21.11 > 1.21.1 > 1.21 and 26.1 > 1.21.11: compares the numeric parts."""
    return tuple(int(n) for n in re.findall(r"\d+", version))


def _is_prerelease(version: str) -> bool:
    return bool(re.search(r"(alpha|beta|snapshot|pre|rc|nightly|-)", version, re.IGNORECASE))


def _newest_first(versions, key=_numeric_key) -> "list[str]":
    seen, unique = set(), []
    for v in versions:
        if v not in seen:
            seen.add(v)
            unique.append(v)
    return sorted(unique, key=key, reverse=True)


def _loader_key(version: str) -> tuple:
    """Version ordering for loader builds: 0.30.0 > 0.30.0-beta.8 > 0.20.0-beta.9."""
    base, _, pre = str(version).partition("-")
    return (tuple(int(n) for n in re.findall(r"\d+", base)), 0 if pre else 1, tuple(int(n) for n in re.findall(r"\d+", pre)))


# The first ASM release that can read the class files of each Java version. Fabric and Quilt
# loaders bundle ASM, and a loader whose ASM is older than the game's Java crashes at start-up
# with "Unsupported class file major version" (Minecraft 26.x = Java 25 needs ASM 9.8+).
_ASM_FOR_JAVA = {21: (9, 5), 22: (9, 6), 23: (9, 7), 24: (9, 7, 1), 25: (9, 8), 26: (9, 9)}
_MOJANG_MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"


class NoCompatibleLoader(RuntimeError):
    """No build of a mod loader can run this Minecraft version (yet)."""


def _required_java_major(minecraft_version: str) -> Optional[int]:
    """The Java version Mojang says this Minecraft version needs (None if unknown/old)."""
    try:
        for entry in _http_json(_MOJANG_MANIFEST).get("versions", []):
            if entry.get("id") == minecraft_version:
                return int(_http_json(entry["url"]).get("javaVersion", {}).get("majorVersion") or 8)
    except Exception:
        return None   # can't tell: don't hide anything because of a network hiccup
    return None


def _asm_needed(java_major: Optional[int]) -> Optional[tuple]:
    if not java_major or java_major < 21:
        return None
    return _ASM_FOR_JAVA.get(java_major, _ASM_FOR_JAVA[max(_ASM_FOR_JAVA)])


class _FabricQuiltMixin:
    """Per-Minecraft-version loader lists + a timeout-guarded installer lookup."""
    _meta: str = ""
    _installer_maven: str = ""
    _installer_name: str = ""
    _loader_id: str = ""

    def get_minecraft_versions(self, stable_only: bool) -> "list[str]":
        out = []
        for entry in _http_json(f"{self._meta}/game"):
            version = entry.get("version") if isinstance(entry, dict) else None
            if version and (entry.get("stable", True) or not stable_only):
                out.append(version)
        return out  # the meta API already lists newest first

    def _asm_version(self, minecraft_version: str, loader_version: str) -> Optional[tuple]:
        """ASM version a loader build ships, read from its published profile (None if unknown)."""
        profile = _http_json(f"{self._meta}/loader/{quote(minecraft_version, safe='')}/{quote(loader_version, safe='')}/profile/json")
        for lib in (profile.get("libraries") or []) if isinstance(profile, dict) else []:
            m = re.fullmatch(r"org\.ow2\.asm:asm:(\d+(?:\.\d+)*)", str(lib.get("name", "")))
            if m:
                return tuple(int(n) for n in m.group(1).split("."))
        return None

    def _can_run(self, minecraft_version: str, loader_version: str, need: tuple) -> bool:
        try:
            asm = self._asm_version(minecraft_version, loader_version)
        except Exception:
            return True   # unknown (offline blip, odd profile): don't hide it
        return asm is None or asm >= need

    def _only_compatible(self, minecraft_version: str, versions: "list[str]") -> "list[str]":
        """Drop loader builds too old to run this Minecraft version. Newer builds never lose
        support, so the cut-off is found by bisecting the newest-first list (a handful of
        small requests) instead of checking every build."""
        java = _required_java_major(minecraft_version)
        need = _asm_needed(java)
        if need is None or not versions:
            return versions
        if not self._can_run(minecraft_version, versions[0], need):
            raise NoCompatibleLoader(
                f"No {self.get_name()} build can run Minecraft {minecraft_version} yet "
                f"(it needs Java {java}, and every {self.get_name()} release still bundles an older ASM). "
                f"Try Fabric, or a different Minecraft version.")
        lo, hi = 0, len(versions) - 1          # versions[lo] is known to work
        if self._can_run(minecraft_version, versions[hi], need):
            return versions
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if self._can_run(minecraft_version, versions[mid], need):
                lo = mid
            else:
                hi = mid
        return versions[: lo + 1]

    def get_loader_versions(self, minecraft_version: str, stable_only: bool) -> "list[str]":
        entries = _http_json(f"{self._meta}/loader/{quote(str(minecraft_version), safe='')}")
        found, stable = [], {}
        for entry in entries:
            info = entry.get("loader", entry) if isinstance(entry, dict) else {}
            version = info.get("version")
            if not version:
                continue
            found.append(version)
            stable[version] = info.get("stable") is not False and not _is_prerelease(version)
        versions = _newest_first(found, key=_loader_key)             # never trust the API's order
        versions = self._only_compatible(str(minecraft_version), versions)   # nor that every build fits
        if stable_only:
            versions = [v for v in versions if stable.get(v)] or versions
        return versions

    def get_installer_url(self, minecraft_version: str, loader_version: str) -> str:
        v = _maven_release(self._installer_maven)
        base = self._installer_maven.rsplit("/", 1)[0]
        return f"{base}/{v}/{self._installer_name}-installer-{v}.jar"

    def install(self, minecraft_version: str, minecraft_directory: str, callback: dict, java: str, loader_version: str) -> None:
        """Install without running the loader's installer jar.

        The installer jar only fetches this loader's version profile and its
        libraries, and it fails (with its output hidden) on new Minecraft
        versions or Java setups. The same profile is published by the loader's
        meta service, so it's fetched directly, written where the game expects
        it, and the libraries are downloaded by minecraft-launcher-lib. No Java
        and no installer are involved."""
        for label, value in (("Minecraft", minecraft_version), ("loader", loader_version)):
            if not isinstance(value, str) or not _SAFE_VERSION_RE.fullmatch(value):
                raise ValueError(f"Invalid {label} version: {value!r}")
        callback.get("setStatus", lambda _s: None)(f"Fetching the {self.get_name()} profile")
        profile = _http_json(f"{self._meta}/loader/{quote(minecraft_version, safe='')}/{quote(loader_version, safe='')}/profile/json")
        if not isinstance(profile, dict) or not profile.get("libraries") or not profile.get("mainClass"):
            raise RuntimeError(f"{self.get_name()} has no build {loader_version} for Minecraft {minecraft_version}.")
        version_id = self.get_installed_version(minecraft_version, loader_version)
        profile = dict(profile, id=version_id, inheritsFrom=minecraft_version)
        version_dir = os.path.join(minecraft_directory, "versions", version_id)
        os.makedirs(version_dir, exist_ok=True)
        with open(os.path.join(version_dir, f"{version_id}.json"), "w", encoding="utf-8") as f:
            json.dump(profile, f, ensure_ascii=False, indent=4)
        # Downloads the loader's libraries (and anything the parent version still needs).
        mll.install.install_minecraft_version(version_id, minecraft_directory, callback=callback)


class _Fabric(_FabricQuiltMixin, mll.mod_loader.Fabric):
    _meta, _installer_maven = _FABRIC_META, _FABRIC_INSTALLER_MAVEN
    _installer_name, _loader_id = "fabric-installer", "fabric"


class _Quilt(_FabricQuiltMixin, mll.mod_loader.Quilt):
    _meta, _installer_maven = _QUILT_META, _QUILT_INSTALLER_MAVEN
    _installer_name, _loader_id = "quilt-installer", "quilt"


class _Forge(mll.mod_loader.Forge):
    @staticmethod
    def _pairs() -> "list[tuple[str, str]]":
        pairs = []
        for entry in _maven_versions(_FORGE_METADATA):
            mc, sep, build = entry.partition("-")
            if sep and mc and build:
                pairs.append((mc, build))
        return pairs

    def get_minecraft_versions(self, stable_only: bool) -> "list[str]":
        return _newest_first(mc for mc, _ in self._pairs())

    def get_loader_versions(self, minecraft_version: str, stable_only: bool) -> "list[str]":
        builds = [b for mc, b in self._pairs() if mc == minecraft_version]
        return _newest_first(builds)


def neoforge_minecraft_version(neoforge_version: str) -> Optional[str]:
    """The Minecraft version a NeoForge build is for, or None if it isn't one.

    Old scheme  <minor>.<patch>.<build>          21.1.77   -> 1.21.1   (21.0.x -> 1.21)
    New scheme  <year>.<drop>.<hotfix>.<build>   26.1.0.10 -> 26.1     (26.1.2.5 -> 26.1.2)
    Anything starting 0. (April-fools / experimental) is skipped."""
    base = re.split(r"[-+]", str(neoforge_version), maxsplit=1)[0]
    parts = base.split(".")
    if len(parts) < 3 or not all(p.isdigit() for p in parts):
        return None
    first, second, third = int(parts[0]), int(parts[1]), int(parts[2])
    if first == 0:
        return None
    if first >= 26:  # year-based Minecraft versions
        return f"{first}.{second}" + (f".{third}" if third else "")
    return f"1.{first}" + (f".{second}" if second else "")


class _NeoForge(mll.mod_loader.Neoforge):
    @staticmethod
    def _builds() -> "list[tuple[str, str]]":
        data = _http_json(_NEOFORGE_VERSIONS)
        versions = data.get("versions") if isinstance(data, dict) else None
        if not isinstance(versions, list):
            raise RuntimeError("Unexpected response from maven.neoforged.net.")
        out = []
        for v in versions:
            mc = neoforge_minecraft_version(v) if isinstance(v, str) else None
            if mc:
                out.append((mc, v))
        return out

    def get_minecraft_versions(self, stable_only: bool) -> "list[str]":
        builds = self._builds()
        if stable_only:
            stable = {mc for mc, v in builds if not _is_prerelease(v)}
            if stable:
                builds = [(mc, v) for mc, v in builds if mc in stable]
        return _newest_first(mc for mc, _ in builds)

    def get_loader_versions(self, minecraft_version: str, stable_only: bool) -> "list[str]":
        builds = [v for mc, v in self._builds() if mc == minecraft_version]
        if stable_only:
            builds = [v for v in builds if not _is_prerelease(v)] or builds
        return _newest_first(builds, key=lambda v: (_numeric_key(re.split(r"[-+]", v, maxsplit=1)[0]), not _is_prerelease(v)))


_LOADER_CLASSES = {"fabric": _Fabric, "quilt": _Quilt, "forge": _Forge, "neoforge": _NeoForge}


def get_loader(loader_id: str):
    """The library's ModLoader wrapper (install(), get_latest_loader_version(), ...)
    around the listing fixes above."""
    cls = _LOADER_CLASSES.get(loader_id)
    if cls is None:
        raise ValueError(f"Unknown mod loader: {loader_id!r}")
    return mll.mod_loader.ModLoader(cls())


def get_loader_minecraft_versions(loader_id: str, stable_only: bool = False):
    """Minecraft versions compatible with a given loader, newest first."""
    if loader_id == "vanilla":
        return [v["id"] for v in get_version_list(include_snapshots=True, include_old=True)]
    return get_loader(loader_id).get_minecraft_versions(stable_only)


def get_loader_versions(loader_id: str, mc_version: str, stable_only: bool = False):
    """Loader build versions for one Minecraft version, newest first. Network or
    parsing problems are raised (not hidden as an empty list) so the UI can say
    what went wrong."""
    if loader_id == "vanilla":
        return []
    return get_loader(loader_id).get_loader_versions(mc_version, stable_only)


def get_minecraft_directory() -> str:
    return mll.utils.get_minecraft_directory()


def is_version_installed(version_id: str, minecraft_directory: str) -> bool:
    return mll.utils.is_version_valid(version_id, minecraft_directory)


def find_java(
    version_id: str,
    minecraft_directory: str,
    user_java: str = "",
    callback: Optional[dict] = None,
) -> str:
    """The Java executable to use for `version_id`.

    Order: a Java path the player set in Settings (if that file exists), then the
    runtime Mojang ships for this exact Minecraft version - which is downloaded
    into the launcher's own folder if it isn't there yet, so nothing has to be
    installed on the PC - and only then a Java on PATH. Raises JavaNotFound with
    a readable message instead of letting Windows report "[WinError 2]"."""
    if (user_java and os.path.isfile(user_java)
            and os.path.basename(user_java).lower() in ("java", "java.exe", "javaw.exe")):
        return user_java
    info = None
    try:
        info = mll.runtime.get_version_runtime_information(version_id, minecraft_directory)
    except Exception:
        info = None  # version not installed yet / unreadable: fall through to PATH
    if info:
        exe = mll.runtime.get_executable_path(info["name"], minecraft_directory)
        if exe is None:
            try:
                mll.runtime.install_jvm_runtime(info["name"], minecraft_directory, callback=callback)
            except Exception as e:
                raise JavaNotFound(f"Couldn't download the Java runtime Minecraft needs ({e}). Check your internet connection and try again.") from e
            exe = mll.runtime.get_executable_path(info["name"], minecraft_directory)
        if exe:
            return exe
    system = shutil.which("java")
    if system:
        return system
    raise JavaNotFound("Couldn't find or download Java for this Minecraft version.")


class JavaNotFound(RuntimeError):
    pass


def _installer_failure(label: str, error: "subprocess.CalledProcessError", java: Optional[str]) -> str:
    """Forge/NeoForge installers run as a separate Java program; minecraft-launcher-lib
    only reports 'exit status 1', hiding the reason. Show the program's own last lines."""
    def text(blob):
        if isinstance(blob, bytes):
            blob = blob.decode("utf-8", errors="replace")
        return (blob or "").strip()
    lines = [ln.strip() for ln in (text(error.stderr) + "\n" + text(error.stdout)).splitlines() if ln.strip()]
    tail = " | ".join(lines[-6:])[-700:]
    msg = f"The {label} installer failed (exit code {error.returncode})."
    if tail:
        msg += f" Installer said: {tail}"
    return msg


def install_version(
    minecraft_directory: str,
    mc_version: str,
    loader_id: str = "vanilla",
    loader_version: Optional[str] = None,
    progress_cb: Optional[Callable[[str, int, int], None]] = None,
    java: Optional[str] = None,
) -> str:
    """
    Installs vanilla or a modloader into `minecraft_directory`.
    progress_cb(status_text, current, maximum) is called throughout the install.
    Returns the version id that should be passed to get_minecraft_command / launch().
    """
    state = {"status": "", "progress": 0, "max": 0}
    last_fired = {"t": 0.0}

    def _fire(force: bool = False):
        if not progress_cb:
            return
        now = time.monotonic()
        is_done = state["max"] and state["progress"] >= state["max"]
        # setProgress fires once per file - libraries/assets alone can be 1000-3000+ calls.
        # Forwarding every single one floods the UI update queue and makes the app stutter
        # or appear to hang, so only forward at most ~10x/second (always forward on
        # status changes and on completion, so nothing important gets dropped).
        if force or is_done or now - last_fired["t"] >= 0.1:
            progress_cb(state["status"], state["progress"], state["max"])
            last_fired["t"] = now

    def set_status(s):
        state["status"] = s
        _fire(force=True)

    def set_progress(p):
        state["progress"] = p
        _fire()

    def set_max(m):
        state["max"] = m
        _fire(force=True)

    callback = {"setStatus": set_status, "setProgress": set_progress, "setMax": set_max}

    os.makedirs(minecraft_directory, exist_ok=True)

    if loader_id == "vanilla":
        mll.install.install_minecraft_version(mc_version, minecraft_directory, callback=callback)
        return mc_version

    # Fabric/Quilt/Forge/NeoForge all run an installer jar, which needs Java: get
    # vanilla (and with it Mojang's runtime) in first and run the installer with that.
    mll.install.install_minecraft_version(mc_version, minecraft_directory, callback=callback)
    if not java:
        java = find_java(mc_version, minecraft_directory, callback=callback)

    loader = get_loader(loader_id)
    try:
        installed_version = loader.install(
            mc_version,
            minecraft_directory,
            loader_version=loader_version,
            callback=callback,
            java=java,
        )
    except subprocess.CalledProcessError as e:
        raise RuntimeError(_installer_failure(LOADER_LABELS.get(loader_id, loader_id), e, java)) from e
    return installed_version


def detect_mrpack_loader(mrpack_path: str):
    """Reads modrinth.index.json inside a .mrpack file and returns (loader_id, loader_version)
    for whichever mod loader the pack depends on (or ("vanilla", None) if none)."""
    import json
    import zipfile

    with zipfile.ZipFile(mrpack_path, "r") as zf:
        with zf.open("modrinth.index.json", "r") as f:
            index = json.load(f)
    deps = index.get("dependencies", {})
    if "forge" in deps:
        return "forge", deps["forge"]
    if "neoforge" in deps:
        return "neoforge", deps["neoforge"]
    if "fabric-loader" in deps:
        return "fabric", deps["fabric-loader"]
    if "quilt-loader" in deps:
        return "quilt", deps["quilt-loader"]
    return "vanilla", None


def install_modpack(
    mrpack_path: str,
    minecraft_directory: str,
    modpack_directory: Optional[str] = None,
    progress_cb: Optional[Callable[[str, int, int], None]] = None,
):
    """Installs a Modrinth .mrpack modpack (downloads its overrides + required mod files)."""
    state = {"status": "", "progress": 0, "max": 0}
    last_fired = {"t": 0.0}

    def _fire(force: bool = False):
        if not progress_cb:
            return
        now = time.monotonic()
        is_done = state["max"] and state["progress"] >= state["max"]
        if force or is_done or now - last_fired["t"] >= 0.1:
            progress_cb(state["status"], state["progress"], state["max"])
            last_fired["t"] = now

    callback = {
        "setStatus": lambda s: (state.update(status=s), _fire(force=True)),
        "setProgress": lambda p: (state.update(progress=p), _fire()),
        "setMax": lambda m: (state.update(max=m), _fire(force=True)),
    }
    # The library would install the pack's mod loader itself, but it runs the loader's installer
    # with no Java path (so on a PC without Java on PATH it fails with "[WinError 2]") and with
    # none of the loader fixes above. So it only fetches the pack's files here, and the game +
    # loader are installed by install_version(), which uses the Java the launcher downloads.
    mll.mrpack.install_mrpack(
        mrpack_path, minecraft_directory, modpack_directory, callback=callback,
        mrpack_install_options={"skipDependenciesInstall": True},
    )
    loader_id, loader_version = detect_mrpack_loader(mrpack_path)
    mc_version = mll.mrpack.get_mrpack_information(mrpack_path)["minecraftVersion"]
    return install_version(minecraft_directory, mc_version, loader_id, loader_version, progress_cb=progress_cb)


def build_options(
    username: str,
    uuid_: str,
    token: str = "",
    ram_min_mb: int = 1024,
    ram_max_mb: int = 4096,
    extra_jvm_args: Optional[list] = None,
    game_directory: Optional[str] = None,
    demo: bool = False,
    java_path: Optional[str] = None,
) -> dict:
    options: dict = {
        "username": username,
        "uuid": uuid_,
        "token": token or "",
        "launcherName": "GlassLauncher",
        "launcherVersion": "1.0",
    }
    jvm_args = [f"-Xms{ram_min_mb}M", f"-Xmx{ram_max_mb}M"]
    if extra_jvm_args:
        jvm_args.extend(extra_jvm_args)
    options["jvmArguments"] = jvm_args
    if game_directory:
        options["gameDirectory"] = game_directory
    if demo:
        options["demo"] = True
    if java_path:
        options["executablePath"] = java_path
    return options


def get_launch_command(version_id: str, minecraft_directory: str, options: dict) -> list:
    return mll.command.get_minecraft_command(version_id, minecraft_directory, options)


def launch(version_id: str, minecraft_directory: str, options: dict, cwd: Optional[str] = None) -> subprocess.Popen:
    command = get_launch_command(version_id, minecraft_directory, options)
    popen_kwargs = {}
    if sys.platform.startswith("win"):
        # Without this, launching the JVM pops up a visible console/cmd window
        # alongside the game on Windows - this suppresses that while still
        # letting us capture stdout/stderr normally for the console panel.
        popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.Popen(
        command,
        cwd=cwd or options.get("gameDirectory") or minecraft_directory,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        **popen_kwargs,
    )
