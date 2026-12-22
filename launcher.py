"""
Tiny stub meant to be frozen with auto-py-to-exe / PyInstaller instead of
main.py itself.

The problem this solves: a frozen main.py can't self-update, because
core/updater.py overwrites .py source files on disk, and a compiled exe
doesn't re-read those - it already has everything baked in. So instead of
freezing the actual app, we freeze this small launcher, and the app itself
(main.py, api.py, core/, web/) stays as plain files next to the exe.

How the exe runs the app - nothing else needs installing
--------------------------------------------------------
auto-py-to-exe bundles a Python interpreter into every exe. This file makes
sure it also bundles the LIBRARIES: the generated `_bundle_manifest()` at the
bottom imports every module main.py, api.py and core/ use (PyInstaller only
bundles what it can see being imported, and it never reads the app's own files).
At startup the exe imports those libraries from itself and runs main.py inside
its own process, on its own Python - no separate Python install, no pip, no
python-embed/ folder. sys.glauncher_hosted is set so core/updater.py knows the
code it's running is ordinary files on disk (see updater.is_frozen()), and the
in-app updater then works exactly as in a source checkout: it overwrites
main.py/core/web in place and the next start picks them up.

The price: a release that adds a new dependency (or a new `import` of a module
the exe wasn't built with) needs a rebuilt exe. After adding any import to the
app run `python scripts/gen_bundle_manifest.py` (a test fails if the manifest is
stale) and rebuild.

Fallbacks: if the exe turns out to have been built WITHOUT the libraries, or
GLAUNCHER_EXTERNAL_PYTHON=1 is set, or this is a plain `python launcher.py`, it
instead finds a Python on the machine and starts main.py with that (below).
GLAUNCHER_IN_PROCESS=1 asks a plain `python launcher.py` for the in-process mode.

Where it looks for main.py (and python-embed/), in order:
  1. Directly next to the exe - the recommended layout (see the
     Packaging section in README.md): build with auto-py-to-exe pointed
     at *only* this file, with no "Add Files"/"Add Folder" entries, then
     copy main.py, api.py, core/, web/, requirements.txt and python-embed/
     into the output folder next to the exe yourself, afterwards.
  2. Inside an _internal/ folder next to the exe. This is a fallback for
     when main.py (and friends) were instead added to auto-py-to-exe as
     "Additional Files" - PyInstaller 6+'s --onedir builds put anything
     bundled that way inside _internal/ rather than leaving it beside the
     exe, which is an easy layout to end up with by accident. It still
     works from there, but see the README note above: it means every
     update also lands inside _internal/ instead of next to the exe,
     which is a bit unusual to browse to by hand later.

Python itself (python-embed/) is looked for next to the exe first, then
inside whichever of the two locations above main.py was actually found in,
then finally a system Python on PATH.

If neither main.py nor a Python interpreter is found, this shows a plain
message box (no console window is assumed, since this is normally built
with auto-py-to-exe in "window based" mode) and exits instead of silently
doing nothing.

Which Python (only for the fallback route above)
------------------------------------------------
An embedded python-embed/ folder next to the exe is used if there is one, but it
is optional: otherwise any normal Python 3.10+ install works. Candidates found on
PATH are actually run to check they're real - this skips the Microsoft Store's
do-nothing `python3` placeholder that exists on most Windows machines - and on
Windows the `py` launcher is tried first, which finds python.org installs even
when "Add Python to PATH" wasn't ticked.

If anything in this stub fails unexpectedly it's logged to data/launcher.log and
shown in a message box rather than the exe just silently not opening.

Libraries (only for the fallback route above)
---------------------------------------------
Before starting the app with a separate Python, the stub makes sure every library it needs is there
and actually imports, so a missing or broken one is fixed up front instead of
the app dying at startup with nobody to tell you why (it runs windowless, and
the in-app updater deliberately never runs pip - so a release that needs a
newer or extra library used to just fail).

  * What's needed comes from requirements.txt next to main.py (exact `name==x.y`
    pins), falling back to the pins baked in below if it's missing.
  * Each library is imported for real in the interpreter that will run the app,
    and its installed version compared with the pin. This takes a fraction of a
    second, and nothing is installed when everything checks out.
  * Anything missing, at the wrong version or failing to import is installed
    with pip, wheels only (so no setup.py from the internet ever runs), behind a
    small progress window - needs an internet connection. Then it re-checks.

Why it can be trusted to run pip: this file is frozen into the .exe, so unlike
requirements.txt (which an update replaces) its contents can't be changed by an
update. It therefore only ever installs libraries on ALLOWED_PACKAGES below -
a requirements.txt that names anything else, or uses anything but exact pins
(URLs, -r/--index-url options, VCS links, ranges), gets those lines ignored, and
if such a library is genuinely missing you're told how to install it yourself
rather than the stub installing it. The price: a release that adds a brand new
dependency needs a rebuilt GLauncher.exe (add it to ALLOWED_PACKAGES).

Set GLAUNCHER_SKIP_LIB_CHECK=1 to skip all of this. If something fails, the
details are in data/launcher.log next to main.py.
"""
from __future__ import annotations

import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import threading
import time


def _base_dir() -> str:
    """Folder the stub itself lives in - next to the frozen .exe, or next
    to this .py file when run unfrozen during development."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _find_app_root(base: str) -> str | None:
    """Where main.py actually lives: directly in `base`, or inside a
    PyInstaller-generated `base/_internal/` (see the module docstring for
    why that happens). Returns None if it isn't in either place."""
    if os.path.isfile(os.path.join(base, "main.py")):
        return base
    internal = os.path.join(base, "_internal")
    if os.path.isfile(os.path.join(internal, "main.py")):
        return internal
    return None


def _no_window() -> int:
    return subprocess.CREATE_NO_WINDOW if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW") else 0


def _clean_env(extra=None) -> dict:
    """The environment for a *different* Python started from here. A PyInstaller exe leaves
    variables behind that point at ITS bundled Python (PYTHONHOME, PYTHONPATH, _MEIPASS2,
    _PYI_*); another Python that inherits them can fail to even start ("No module named
    encodings", "python3xx.dll conflicts with this version of Python"), which looks exactly
    like "no Python installed". So they're dropped when running as an exe."""
    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        env = {k: v for k, v in env.items()
               if not (k.upper() in ("PYTHONHOME", "PYTHONPATH", "_MEIPASS2") or k.upper().startswith("_PYI_"))}
    env.update(extra or {})
    return env


_probe_notes: list = []   # why each Python that was tried was rejected (written to the log)


def _run(cmd, timeout, env_extra=None, input_text=None):
    """Run a helper process and capture its output - for a process with no console.

    Everything is redirected explicitly, stdin included: a windowless frozen .exe has
    no usable stdin, and leaving it unset makes Windows fail with "WinError 6: The
    handle is invalid" before the process even starts. Output is forced to UTF-8 (and
    decoded leniently) so a non-ASCII user name in a path can't break parsing, and no
    console window flashes up."""
    env = _clean_env(dict(PYTHONIOENCODING="utf-8", PYTHONUTF8="1", **(env_extra or {})))
    # Either a script is handed over on stdin (input_text) or stdin is explicitly empty.
    stdin = {"input": input_text} if input_text is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, creationflags=_no_window(), env=env, **stdin,
    )


def _identity(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _probe_python(command: str):
    """Actually runs `command` to find out whether it's a real Python 3.10+ (what the
    app needs). Returns (what to launch with, which interpreter it really is) or None.

    This matters on Windows, where most machines have a Microsoft Store placeholder
    called python3.exe that is found on PATH but only prints "Python was not found" -
    choosing it by name meant the app silently never started even with Python installed."""
    is_py_launcher = os.path.basename(command).lower() in ("py", "py.exe")   # the Windows launcher
    code = "import sys; print(sys.executable); sys.exit(0 if sys.version_info >= (3, 10) else 3)"
    try:
        proc = _run([command, *(["-3"] if is_py_launcher else []), "-c", code], timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        _probe_notes.append(f"{command}: could not be started ({type(e).__name__}: {e})")
        return None
    if proc.returncode != 0:
        detail = ((proc.stderr or "").strip().splitlines() or [""])[-1][:200]
        why = "is older than Python 3.10" if proc.returncode == 3 else f"exited with code {proc.returncode} {detail}".strip()
        _probe_notes.append(f"{command}: {why}")
        return None
    lines = (proc.stdout or "").strip().splitlines()
    reported = lines[-1].strip() if lines else ""
    if is_py_launcher:
        # `py` needs a "-3" argument every time, so hand back the interpreter it resolved to
        return (reported, _identity(reported)) if reported and os.path.isfile(reported) else None
    # Anything else is used exactly as it was found: the path a Microsoft Store Python
    # *reports* can't be launched directly, only through the alias we found it by.
    return command, _identity(reported or command)


def _verify_python(command: str) -> str | None:
    probe = _probe_python(command)
    return probe[0] if probe else None


def _windows_registered_pythons() -> list:
    """python.exe of every Python registered the standard way (PEP 514), i.e. every
    python.org / most installer-based Pythons, whether or not they're on PATH."""
    found = []
    try:
        import winreg
    except ImportError:
        return found
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (0, getattr(winreg, "KEY_WOW64_64KEY", 0), getattr(winreg, "KEY_WOW64_32KEY", 0)):
            try:
                core = winreg.OpenKey(hive, r"SOFTWARE\Python\PythonCore", 0, winreg.KEY_READ | view)
            except OSError:
                continue
            with core:
                index = 0
                while True:
                    try:
                        version = winreg.EnumKey(core, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        with winreg.OpenKey(core, version + r"\InstallPath") as key:
                            try:
                                exe = winreg.QueryValueEx(key, "ExecutablePath")[0]
                            except OSError:
                                exe = os.path.join(winreg.QueryValueEx(key, "")[0], "python.exe")
                    except OSError:
                        continue
                    if exe and os.path.isfile(exe):
                        found.append(exe)
    return found


def _version_dir_key(path: str):
    """Sort key putting Python3.13 before Python3.9 (newest first)."""
    return tuple(-int(n) for n in re.findall(r"\d+", os.path.basename(os.path.dirname(path)))) or (0,)


def _extra_python_commands() -> list:
    """Places a Python is commonly installed but that are not on PATH (and have no `py`
    launcher): the registry, the usual install folders, conda. Only a starting list -
    every entry is run and checked before it's used."""
    import glob

    commands = []
    if os.name == "nt":
        commands += _windows_registered_pythons()
        env = os.environ.get
        roots = [
            os.path.join(env("LOCALAPPDATA", ""), "Programs", "Python"),
            os.path.join(env("ProgramFiles", r"C:\Program Files"), "Python*"),
            os.path.join(env("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Python*"),
            os.path.join(env("SystemDrive", "C:") + os.sep, "Python*"),
        ]
        for root in roots:
            pattern = root if "*" in root else os.path.join(root, "Python*")
            hits = glob.glob(os.path.join(pattern, "python.exe"))
            commands += sorted(hits, key=_version_dir_key)
        home = env("USERPROFILE", "")
        for conda in ("anaconda3", "miniconda3", "Anaconda3", "Miniconda3"):
            commands += [os.path.join(home, conda, "python.exe"), os.path.join(env("ProgramData", r"C:\ProgramData"), conda, "python.exe")]
    else:
        commands += ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"]
    return [c for c in commands if c and os.path.isfile(c)]


def _explicit_python(*search_dirs: str) -> list:
    """A Python the person chose on purpose: the GLAUNCHER_PYTHON environment variable, or
    a data/python.txt (or python.txt) next to the app holding the full path to python.exe."""
    chosen = []
    if os.environ.get("GLAUNCHER_PYTHON"):
        chosen.append(os.environ["GLAUNCHER_PYTHON"].strip().strip('"'))
    for d in search_dirs:
        for name in (os.path.join("data", "python.txt"), "python.txt"):
            try:
                with open(os.path.join(d, name), encoding="utf-8-sig") as f:
                    line = f.readline().strip().strip('"')
            except OSError:
                continue
            if line:
                chosen.append(line)
    return [c for c in chosen if os.path.isfile(c)]


def _python_candidates(which=None, probe=None) -> list:
    """Every working Python 3.10+ we can find, best guess first, each only once.

    When this is a plain `python launcher.py` run, the Python running it is the first
    candidate (it's the one you chose). Then whatever `python` is on PATH - which is
    the one you'd normally have installed your libraries into - then the Windows `py`
    launcher, then `python3`."""
    which = which or shutil.which
    probe = probe or _probe_python
    commands = []
    if not getattr(sys, "frozen", False) and sys.executable:
        commands.append(sys.executable)
    for name in (("python", "py", "python3") if os.name == "nt" else ("python3", "python")):
        found = which(name)
        if found:
            commands.append(found)
    if probe is _probe_python:
        commands += _extra_python_commands()   # real run only: Pythons that aren't on PATH
    seen, found_pythons = set(), []
    for command in commands:
        result = probe(command)
        if result and result[1] not in seen:
            seen.add(result[1])
            found_pythons.append(result[0])
    return found_pythons


def _find_python(*search_dirs: str, pins: dict = None) -> str | None:
    for d in search_dirs:
        embed_dir = os.path.join(d, "python-embed")
        if os.name == "nt":
            candidates = [
                os.path.join(embed_dir, "pythonw.exe"),  # no console flash
                os.path.join(embed_dir, "python.exe"),
            ]
        else:
            candidates = [
                os.path.join(embed_dir, "bin", "python3"),
                os.path.join(embed_dir, "bin", "python"),
            ]
        for c in candidates:
            if os.path.isfile(c):
                return c

    # A Python the person pointed us at on purpose wins over guessing.
    for chosen in _explicit_python(*search_dirs):
        verified = _verify_python(chosen)
        if verified:
            return verified

    # No embedded Python is needed: a normal Python install works just as well.
    found = _python_candidates()
    if not found:
        return None
    if len(found) > 1 and pins:
        # Several Pythons are installed. Use the one that already has everything working -
        # that's the one the libraries were installed into - rather than guessing by name.
        for candidate in found:
            try:
                status = inspect_libraries(_console_python(candidate), pins)
            except RuntimeError:
                continue
            if not (status["missing"] or status["broken"] or status["unsupported"]):
                return candidate
    return found[0]


# ---------------------------------------------------------------- libraries
# distribution name (normalised) -> the module name to import to prove it works.
# Keep in step with requirements.txt. See the module docstring for why this list
# is hard-coded here instead of being read from requirements.txt.
ALLOWED_PACKAGES = {
    "minecraft-launcher-lib": "minecraft_launcher_lib",
    "pywebview": "webview",
    "requests": "requests",
}
# pip is run wheels-only (so no setup.py from the internet ever executes) - except
# for these few dependencies of the libraries above that PyPI publishes only as
# source archives, which pip couldn't otherwise install at all. (pywebview ->
# proxy_tools.) Set GLAUNCHER_ALLOW_SOURCE_BUILDS=1 to drop the wheels-only rule
# entirely if a future dependency turns out to be source-only too.
SOURCE_BUILD_ALLOWED = ("proxy_tools",)
# Used only if requirements.txt can't be found.
FALLBACK_REQUIREMENTS = {
    "minecraft-launcher-lib": "8.0",
    "pywebview": "6.2.1",
    "requests": "2.34.2",
}

_PIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*([0-9]+(?:\.[0-9]+)*)$")
_LOG_NAME = "launcher.log"
_LOG_MAX_BYTES = 200 * 1024
_PERMISSION_MARKERS = ("permission denied", "access is denied", "errno 13", "winerror 5")


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _version_key(version: str):
    """1.20.0 and 1.20 are the same version to pip; compare them that way."""
    try:
        parts = [int(p) for p in version.split(".")]
    except ValueError:
        return version
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _same_version(installed: str, wanted: str) -> bool:
    return _version_key(installed) == _version_key(wanted)


def parse_requirements(text: str):
    """requirements.txt text -> ({normalised name: version}, [problems]).

    Only exact `name==1.2.3` pins are understood. Everything else - ranges,
    extras, environment markers, URLs, VCS links, -r / --index-url / --hash
    style options - is not acted on and is reported in the second list, since
    each of those could make pip install something this stub never vetted."""
    pins = {}
    problems = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = _PIN_RE.match(line)
        if not match:
            problems.append(f"requirements.txt line {number} ignored (only exact name==version pins are supported): {line[:80]}")
            continue
        pins[_normalize_name(match.group(1))] = match.group(2)
    return pins, problems


def load_requirements(root: str):
    """-> (pins, problems) from requirements.txt in `root`, or the built-in set."""
    path = os.path.join(root, "requirements.txt")
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            pins, problems = parse_requirements(f.read())
    except OSError:
        return dict(FALLBACK_REQUIREMENTS), []
    return (pins or dict(FALLBACK_REQUIREMENTS)), problems


def _console_python(python: str) -> str:
    """pythonw.exe is the right interpreter for the app (no console flash) but it
    has no stdout, so output can't be read back from it. Use its console sibling
    (hidden via CREATE_NO_WINDOW) for the checks and installs."""
    folder, name = os.path.split(python)
    if name.lower() == "pythonw.exe":
        sibling = os.path.join(folder, "python.exe")
        if os.path.isfile(sibling):
            return sibling
    return python


_CHECK_SCRIPT = r"""
import json, os, sys
sys.path[:] = [p for p in sys.path if p not in ("", os.getcwd())]   # never import from the current folder
from importlib import metadata
out = {}
for dist, module in json.loads(os.environ["GLAUNCHER_LIBS"]):
    try:
        version = metadata.version(dist)
    except Exception:
        version = None
    error = None
    if module and version is not None:
        try:
            __import__(module)
        except BaseException as e:
            error = "%s: %s" % (type(e).__name__, e)
    out[dist] = {"version": version, "error": error}
out["__venv__"] = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
print("GLAUNCHER-LIBCHECK:" + json.dumps(out))
"""

# The check script is handed to the other Python on stdin (`python -`), and only the plain
# list of libraries travels in an environment variable. (It used to be an encoded blob
# executed straight from a variable, which is harmless here but looks exactly like what
# malware does, and security scanners flag it.)

def inspect_libraries(python: str, pins: dict, allowed: dict = None) -> dict:
    """Imports every pinned library in `python` and compares versions.

    Returns {"missing": [(name, wanted)], "wrong_version": [(name, wanted, have)],
    "broken": [(name, error)], "unsupported": [(name, wanted)], "venv": bool}
    where `unsupported` are libraries that need fixing but aren't on the allow-list
    (so this stub won't install them). Raises RuntimeError if the interpreter
    itself couldn't be asked."""
    allowed = ALLOWED_PACKAGES if allowed is None else allowed
    request = [[name, allowed.get(name)] for name in pins]
    try:
        proc = _run([python, "-"], timeout=120, env_extra={"GLAUNCHER_LIBS": json.dumps(request)},
                    input_text=_CHECK_SCRIPT)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"Couldn't run Python to check the libraries: {e}") from e
    line = next((l for l in reversed((proc.stdout or "").splitlines()) if l.startswith("GLAUNCHER-LIBCHECK:")), None)
    if line is None:
        raise RuntimeError("Couldn't check the libraries: " + ((proc.stderr or proc.stdout or "no output").strip()[-300:]))
    found = json.loads(line[len("GLAUNCHER-LIBCHECK:"):])

    result = {"missing": [], "wrong_version": [], "broken": [], "unsupported": [], "ignored": [], "venv": bool(found.get("__venv__"))}
    for name, wanted in pins.items():
        info = found.get(name) or {"version": None, "error": None}
        have = info["version"]
        if have is None:
            bucket = ("missing", (name, wanted))
        elif not _same_version(have, wanted):
            bucket = ("wrong_version", (name, wanted, have))
        elif info["error"]:
            bucket = ("broken", (name, info["error"]))
        else:
            continue
        kind, item = bucket
        if name in allowed:
            result[kind].append(item)
        elif kind == "missing":
            result["unsupported"].append((name, wanted))      # needed, absent, and not something this stub installs
        else:
            result["ignored"].append((name, wanted, have))    # present, just not at the pinned version - not ours to change
    return result


def _owns_python(python: str) -> bool:
    """True for GLauncher's own embedded interpreter (python-embed/). Libraries in
    there exist only for this app, so they're kept at the pinned versions. A Python
    from anywhere else (the system's, a developer's) is somebody else's: only
    missing or broken libraries get fixed in it, never a version they chose."""
    return "python-embed" in os.path.normpath(python).split(os.sep)


def _pip_install(python: str, specs, force: bool = False, user: bool = False):
    """-> (ok, combined output). Wheels only (--only-binary=:all:), so nothing
    from the internet gets to run a setup.py - bar the SOURCE_BUILD_ALLOWED few."""
    cmd = [python, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
           "--no-warn-script-location", "--timeout", "30"]
    if not os.environ.get("GLAUNCHER_ALLOW_SOURCE_BUILDS"):
        cmd.append("--only-binary=:all:")
        cmd += [f"--no-binary={name}" for name in SOURCE_BUILD_ALLOWED]
    if force:
        cmd.append("--force-reinstall")
    if user:
        cmd.append("--user")
    cmd += list(specs)
    try:
        proc = _run(cmd, timeout=900)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{type(e).__name__}: {e}"
    return proc.returncode == 0, ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()


def install_libraries(python: str, specs, force: bool = False, venv: bool = False):
    """Installs `specs` (["name==1.2", ...]) into `python`, handling the two usual
    snags: no pip in that Python yet (-> ensurepip), and a system Python whose
    folders aren't writable (-> a per-user install). Returns (ok, output)."""
    ok, out = _pip_install(python, specs, force)
    if not ok and "no module named pip" in out.lower():
        ensure_ok, ensure_out = _run_quiet([python, "-m", "ensurepip", "--upgrade", "--default-pip"])
        out += "\n" + ensure_out
        if ensure_ok:
            ok, out = _pip_install(python, specs, force)
    if not ok and not venv and any(m in out.lower() for m in _PERMISSION_MARKERS):
        ok, out2 = _pip_install(python, specs, force, user=True)
        out += "\n" + out2
    return ok, out


def _run_quiet(cmd):
    try:
        proc = _run(cmd, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{type(e).__name__}: {e}"
    return proc.returncode == 0, ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()


def _log(root: str, text: str) -> None:
    """Appends to data/launcher.log (best effort; trimmed so it can't grow forever)."""
    try:
        folder = os.path.join(root, "data")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, _LOG_NAME)
        entry = text.rstrip() + "\n\n"
        existing = ""
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                existing = f.read()
        if existing.endswith(entry):
            return  # same note as last time (it would otherwise repeat on every launch)
        if len(existing) > _LOG_MAX_BYTES:
            existing = existing[-_LOG_MAX_BYTES // 2:]
        with open(path, "w", encoding="utf-8") as f:
            f.write(existing + entry)
    except (OSError, ValueError):  # ValueError: e.g. a NUL byte in the path - a log must never stop the launch
        pass


def _run_with_progress(message: str, work):
    """Runs work() on a thread behind a small "setting up" window. If there's no
    way to show a window (no tkinter / no display) it just runs work() directly."""
    try:
        import tkinter
        from tkinter import ttk

        window = tkinter.Tk()
    except Exception:
        return work()
    outcome = {}

    def runner():
        try:
            outcome["value"] = work()
        except BaseException as e:  # handed back to the caller below
            outcome["error"] = e

    try:
        window.title("GLauncher")
        window.resizable(False, False)
        window.protocol("WM_DELETE_WINDOW", lambda: None)  # can't be closed halfway through
        frame = ttk.Frame(window, padding=22)
        frame.pack()
        ttk.Label(frame, text="Setting up GLauncher", font=("Segoe UI", 12, "bold")).pack(anchor="w")
        ttk.Label(frame, text=message, wraplength=340, justify="left").pack(anchor="w", pady=(6, 14))
        bar = ttk.Progressbar(frame, mode="indeterminate", length=340)
        bar.pack()
        bar.start(12)
        window.update_idletasks()
        thread = threading.Thread(target=runner, daemon=True)
        thread.start()

        def poll():
            if thread.is_alive():
                window.after(120, poll)
            else:
                window.destroy()

        window.after(120, poll)
        window.mainloop()
    except Exception:
        # The window itself failed; make sure the work still happened exactly once.
        if "value" not in outcome and "error" not in outcome:
            try:
                thread.join()
            except NameError:
                return work()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def _describe(status: dict, include_versions: bool = True) -> str:
    lines = [f"{n}=={w} (not installed)" for n, w in status["missing"]]
    if include_versions:
        lines += [f"{n}=={w} (found {h})" for n, w, h in status["wrong_version"]]
    lines += [f"{n} (installed but won't import: {e})" for n, e in status["broken"]]
    return "\n".join(f"  - {l}" for l in lines)


def _unsupported_message(items) -> str:
    specs = " ".join(f"{n}=={w}" for n, w in items)
    return (
        "This version of GLauncher needs a library that isn't installed and that this launcher "
        "isn't set up to install by itself (for safety it only installs the libraries it was built with):\n\n"
        + "\n".join(f"  - {n}=={w}" for n, w in items)
        + f"\n\nInstall it yourself with:\n\n  python -m pip install {specs}\n\nor get an updated GLauncher.exe."
    )


def ensure_libraries(python: str, root: str):
    """Makes sure every library the app needs is installed and imports, installing
    what's missing. Returns (ok, message); when ok is False the message is meant
    for the player. When all is well it installs nothing and costs a fraction of a second.

    It only ever says "don't start" when a library is genuinely absent (the app couldn't
    run without it). Anything subtler - an installed library at a different version, or one
    that failed this check's import test - is repaired if it's GLauncher's own Python and
    otherwise just logged: the check could be wrong, and blocking an app that would have
    worked is worse than letting it try."""
    if os.environ.get("GLAUNCHER_SKIP_LIB_CHECK"):
        return True, ""
    checker = _console_python(python)
    owns = _owns_python(python)
    pins, problems = load_requirements(root)
    if problems:
        _log(root, "\n".join(problems))
    try:
        status = inspect_libraries(checker, pins)
    except RuntimeError as e:
        _log(root, str(e))
        return False, f"{e}\n\nDetails are in data/{_LOG_NAME}."

    # In somebody else's Python (a normal install) nothing but a missing library is touched.
    wrong = status["wrong_version"] if owns else []
    broken = status["broken"] if owns else []
    untouched = ([] if owns else [f"{n} (wanted {w}, found {h})" for n, w, h in status["wrong_version"]]
                 + [f"{n} (won't import: {e})" for n, e in status["broken"]])
    if untouched:
        _log(root, "Leaving these alone in a Python that isn't GLauncher's own: " + ", ".join(untouched))
    to_fix = list(status["missing"]) + [(n, w) for n, w, _ in wrong] + [(n, pins[n]) for n, _ in broken]

    if not to_fix:
        return (False, _unsupported_message(status["unsupported"])) if status["unsupported"] else (True, "")

    specs = [f"{n}=={w}" for n, w in to_fix]
    shown = {"missing": status["missing"], "wrong_version": wrong, "broken": broken}
    _log(root, f"Libraries need attention:\n{_describe(shown)}\nInstalling: {' '.join(specs)}")
    ok, output = _run_with_progress(
        "Installing the libraries GLauncher needs. This only happens when something is missing, "
        "and needs an internet connection.",
        lambda: install_libraries(checker, specs, force=bool(broken), venv=status["venv"]),
    )
    _log(root, f"pip {'succeeded' if ok else 'FAILED'}:\n{output[-4000:]}")

    # Trust, but verify: import everything again.
    try:
        after = inspect_libraries(checker, pins)
    except RuntimeError as e:
        return False, str(e)
    imperfect = [f"{n} (wanted {w}, found {h})" for n, w, h in after["wrong_version"]] + [f"{n} (won't import: {e})" for n, e in after["broken"]]
    if imperfect:
        _log(root, "Still not perfect after installing, but starting the app anyway: " + ", ".join(imperfect))
    if after["missing"]:
        if "externally-managed-environment" in output.lower():
            return False, (
                "GLauncher needs some libraries, but the Python it found is managed by your operating system, "
                "which doesn't allow adding to it:\n\n" + _describe({"missing": after["missing"], "wrong_version": [], "broken": []}, include_versions=False)
                + "\n\nUse GLauncher's own embedded Python (scripts/setup_python_embed.ps1) or create a virtual "
                "environment and install requirements.txt there:\n\n  python -m venv .venv\n  .venv/bin/pip install -r requirements.txt"
            )
        tail = "\n".join([l for l in output.strip().splitlines() if l.strip()][-6:])
        hint = ""
        if "from versions: none" in output:  # the signature of a dependency with no wheel
            hint = "\n\nA dependency may only be available as source code. Setting GLAUNCHER_ALLOW_SOURCE_BUILDS=1 lets pip build it."
        return False, (
            "GLauncher couldn't install the libraries it needs:\n\n"
            + _describe({"missing": after["missing"], "wrong_version": [], "broken": []})
            + ("\n\nWhat pip said:\n" + tail if tail else "") + hint
            + f"\n\nCheck your internet connection and try again. Details are in data/{_LOG_NAME}."
        )
    if after["unsupported"]:
        return False, _unsupported_message(after["unsupported"])
    return True, ""


def _message_box_windows(message: str, icon: int = 0x10) -> bool:
    """A native Windows message box (0x10 = error icon, 0x40 = information). Needs
    nothing but ctypes - no tkinter, no Tcl - so it still works from a stripped-down
    frozen exe."""
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, message, "GLauncher", icon)
        return True
    except Exception:
        return False


def _show_message(message: str, error: bool = True) -> None:
    try:
        print(message, file=sys.stderr)   # (there is no stderr in a windowless exe - harmless then)
    except Exception:
        pass
    if os.name == "nt" and _message_box_windows(message, 0x10 if error else 0x40):
        return
    try:
        import tkinter
        from tkinter import messagebox

        root = tkinter.Tk()
        root.withdraw()
        (messagebox.showerror if error else messagebox.showinfo)("GLauncher", message)
        root.destroy()
    except Exception:
        pass  # no way to show a window - stderr above is the best we can do


def _show_error(message: str) -> None:
    _show_message(message, error=True)


def _show_info(message: str) -> None:
    _show_message(message, error=False)


def _tail(path: str, lines: int = 12, limit: int = 1800) -> str:
    """The last few lines of a text file, for showing in a message."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 8192))
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    kept = [l.rstrip() for l in text.splitlines() if l.strip()][-lines:]
    return "\n".join(kept)[-limit:]


# ---------------------------------------------------------------- running the app inside the exe
def _in_process_requested() -> bool:
    """Should main.py run inside this very process, on the Python and libraries bundled
    in the exe (no separate Python needed)? Yes for a frozen exe. GLAUNCHER_IN_PROCESS=1
    asks for it from a plain `python launcher.py` (development, tests); setting
    GLAUNCHER_EXTERNAL_PYTHON=1 forces the older "find a Python and start it" route."""
    if os.environ.get("GLAUNCHER_EXTERNAL_PYTHON"):
        return False
    return bool(os.environ.get("GLAUNCHER_IN_PROCESS")) or bool(getattr(sys, "frozen", False))


def _bundled_library_problems() -> list:
    """[(module, error)] for every library the app needs that can't be imported by THIS
    process. Empty means the exe really does contain them all."""
    import importlib

    problems = []
    for module in ALLOWED_PACKAGES.values():
        try:
            importlib.import_module(module)
        except BaseException as e:
            problems.append((module, f"{type(e).__name__}: {e}"))
    return problems


def _exit_code(code) -> int:
    """What a SystemExit's value means as a process exit code."""
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    try:
        print(code, file=sys.stderr)
    except Exception:
        pass
    return 1


def _run_hosted(main_py: str, root: str) -> int:
    """Runs main.py inside this process. main.py, api.py, core/ and web/ are still plain
    files next to the exe (that's what lets the in-app updater replace them); only the
    Python interpreter and the libraries come from the exe.

    The output goes to data/app-output.log when there's no console (a windowless exe has
    none), and anything that goes wrong - including an error at import time - is caught
    here, written down and shown, so a failure is never just a program that doesn't open."""
    log_path = os.path.join(root, "data", "app-output.log")
    sink = None
    saved_streams = (sys.stdout, sys.stderr)
    if sys.stdout is None or sys.stderr is None:
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            sink = open(log_path, "w", encoding="utf-8", errors="replace", buffering=1)
        except (OSError, ValueError):
            sink = None
        if sink:
            sys.stdout = sys.stdout or sink
            sys.stderr = sys.stderr or sink
    saved = (os.getcwd(), list(sys.path), list(sys.argv))
    sys.glauncher_hosted = True                 # tells core/updater.py and core/instances.py what mode this is
    os.chdir(root)
    sys.path.insert(0, root)                    # so main.py can import api / core from the files on disk
    sys.argv = [main_py, *saved[2][1:]]
    started = time.monotonic()
    crashed = None
    code = 0
    try:
        runpy.run_path(main_py, run_name="__main__")
    except SystemExit as e:
        code = _exit_code(e.code)
    except BaseException:
        import traceback

        crashed = traceback.format_exc()
        code = 1
        try:
            print(crashed, file=sys.stderr)
        except Exception:
            pass
        _log(root, "The app crashed:\n" + crashed)
    finally:
        try:
            os.chdir(saved[0])
        except OSError:
            pass
        sys.path[:] = saved[1]
        sys.argv = saved[2]
        if sink:
            try:
                sink.flush()
                sink.close()
            except OSError:
                pass
        sys.stdout, sys.stderr = saved_streams
    if crashed:
        last = [l for l in crashed.strip().splitlines() if l.strip()][-1]
        _show_error(
            f"GLauncher stopped because of an error:\n\n{last}\n\n"
            "The full details are in data/app-output.log and data/launcher.log. If it says a module "
            "wasn't found, this exe was built without it - run scripts/gen_bundle_manifest.py and rebuild."
        )
    elif code != 0 and time.monotonic() - started < APP_CRASH_WINDOW_SECONDS:
        tail = _tail(log_path) if sink else ""
        _show_error(f"GLauncher closed right after starting (exit code {code}).\n\n" + (tail + "\n\n" if tail else "")
                    + "The full output is in data/app-output.log.")
    return code


def _bundled_library_versions() -> list:
    """['minecraft-launcher-lib 8.0', ...] for the libraries this process can import - used by
    --glauncher-diagnose so you can SEE which versions an exe was built with."""
    import importlib
    import importlib.metadata as metadata

    out = []
    for dist, module in ALLOWED_PACKAGES.items():
        try:
            mod = importlib.import_module(module)
        except BaseException as e:
            out.append(f"{dist}: NOT AVAILABLE ({type(e).__name__})")
            continue
        try:
            version = metadata.version(dist)
        except Exception:
            version = getattr(mod, "__version__", None) or "version unknown"
        out.append(f"{dist} {version}")
    try:
        import minecraft_launcher_lib.mod_loader  # noqa: F401  (only in 8.0+)
        out.append("minecraft-launcher-lib mod_loader: present (8.0+ - needed for Fabric/Quilt/Forge/NeoForge)")
    except BaseException:
        out.append("minecraft-launcher-lib mod_loader: MISSING - this is an older version than 8.0")
    return out


def diagnose_report(base: str, root) -> str:
    """Everything the launcher can see about this machine, as plain text - for working out
    why an exe won't start. Run `GLauncher.exe --glauncher-diagnose` (or
    `python launcher.py --glauncher-diagnose`)."""
    frozen = bool(getattr(sys, "frozen", False))
    lines = [
        "GLauncher launcher diagnostics", "",
        f"launcher:       {'frozen exe' if frozen else 'python script'} ({sys.executable})",
        f"base folder:    {base}",
        f"app folder:     {root if root else 'NOT FOUND - no main.py next to the launcher'}",
        f"embedded python: {'yes' if any(os.path.isdir(os.path.join(d, 'python-embed')) for d in {base, root or base}) else 'no (that is fine)'}",
        "",
    ]
    problems = []
    if _in_process_requested():
        problems = _bundled_library_problems()
        if not problems:
            lines += [f"run mode:       the app runs INSIDE this exe, on its own bundled Python {sys.version.split()[0]} - no separate Python is needed",
                      "bundled libraries: " + ", ".join(f"{m} OK" for m in ALLOWED_PACKAGES.values()),
                      *[f"  {v}" for v in _bundled_library_versions()], ""]
        else:
            lines += ["run mode:       this exe was built WITHOUT the libraries, so it falls back to a Python installed on the machine",
                      "NOT bundled: " + "; ".join(f"{m} ({e})" for m, e in problems),
                      "  -> rebuild the exe from this launcher.py (it imports everything the app needs, so PyInstaller bundles it)", ""]
    else:
        lines += ["run mode:       the app is started with a separate Python (a plain `python launcher.py`, or the fallback)", ""]
    try:
        pins, problems = load_requirements(root or base)
        lines.append("libraries wanted: " + ", ".join(f"{n}=={v}" for n, v in pins.items()))
        lines += [f"  ignored line: {p}" for p in problems]
    except Exception as e:
        pins = {}
        lines.append(f"couldn't read requirements: {e}")
    lines += ["", "Python commands on this machine:"]
    which_names = ("python", "py", "python3") if os.name == "nt" else ("python3", "python")
    for name in which_names:
        found = shutil.which(name)
        if not found:
            lines.append(f"  {name:8} not found on PATH")
            continue
        probe = _probe_python(found)
        lines.append(f"  {name:8} {found}  ->  " + (f"works ({probe[0]})" if probe else "NOT usable (not Python 3.10+, or just a placeholder)"))
    lines += ["", "Pythons that would be considered:"]
    candidates = _python_candidates()
    for c in candidates or []:
        try:
            st = inspect_libraries(_console_python(c), pins) if pins else None
            summary = "n/a" if st is None else ("all libraries OK" if not (st["missing"] or st["broken"] or st["wrong_version"]) else
                                                 "missing: " + ", ".join(n for n, _ in st["missing"]) + "; broken: " + ", ".join(n for n, _ in st["broken"]) + "; other versions: " + ", ".join(n for n, _, _ in st["wrong_version"]))
        except Exception as e:
            summary = f"couldn't check ({e})"
        lines.append(f"  {c}\n      {summary}")
    if not candidates:
        lines.append("  none")
    try:
        chosen = _find_python(*{d: None for d in (base, root) if d}, pins=pins or None)
    except Exception as e:
        chosen = f"error: {e}"
    lines += ["", f"would use: {chosen or 'NOTHING - no usable Python'}", "",
              f"logs: {os.path.join(root or base, 'data', _LOG_NAME)} and app-output.log in the same folder"]
    return "\n".join(lines)


APP_CRASH_WINDOW_SECONDS = 20


def _launch_app(python: str, main_py: str, root: str) -> int:
    """Starts the app and waits for it. Its output goes to data/app-output.log (fresh each
    launch): the app runs with no console, so without that a startup crash - a library that
    won't import, an error in main.py - leaves nothing to look at. If it exits with an error
    straight after starting, the last lines are shown."""
    # Every standard handle is given explicitly: a windowless exe has none of its own to
    # inherit, and Windows fails with "WinError 6: the handle is invalid" if asked to copy them.
    log_path = os.path.join(root, "data", "app-output.log")
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        sink = open(log_path, "wb")
    except (OSError, ValueError):
        sink = None
    started = time.monotonic()
    env = _clean_env()   # drops the PyInstaller variables that point at the exe's own Python
    try:
        proc = subprocess.Popen(
            [python, main_py, *sys.argv[1:]], cwd=root, creationflags=_no_window(), env=env,
            stdin=subprocess.DEVNULL, stdout=sink or subprocess.DEVNULL, stderr=subprocess.STDOUT if sink else subprocess.DEVNULL,
        )
        code = proc.wait()
    finally:
        if sink:
            sink.close()
    if code != 0 and time.monotonic() - started < APP_CRASH_WINDOW_SECONDS:
        tail = _tail(log_path)
        _show_error(
            f"GLauncher closed right after starting (exit code {code}).\n\n"
            + (f"The last thing it printed:\n\n{tail}\n\n" if tail else "It didn't print anything.\n\n")
            + "The full output is in data/app-output.log"
            + ("; the launcher's own notes are in data/launcher.log." if os.path.exists(os.path.join(root, "data", _LOG_NAME)) else ".")
        )
    return code


def main() -> int:
    base = _base_dir()
    root = _find_app_root(base)

    if sys.argv[1:2] == ["--glauncher-diagnose"]:
        report = diagnose_report(base, root)
        try:
            folder = os.path.join(root or base, "data")
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, "launcher-diagnostics.txt"), "w", encoding="utf-8") as f:
                f.write(report + "\n")
        except (OSError, ValueError):
            pass
        try:
            print(report)
        except Exception:
            pass
        _show_info(report)
        return 0

    if root is None:
        _show_error(
            "main.py wasn't found next to GLauncher.exe (or in an "
            "_internal/ folder next to it).\n\n"
            "This launcher expects to sit alongside main.py, api.py, core/ "
            "and web/ - the actual app source - not to contain it. If you "
            "added those as \"Additional Files\" in auto-py-to-exe, try "
            "building with just this file instead, and copy the source "
            "files next to the built exe by hand afterwards."
        )
        return 1
    main_py = os.path.join(root, "main.py")

    # A frozen exe carries its own Python and the libraries (see the generated manifest at
    # the bottom of this file), so it runs the app itself. Only if this exe turns out to have
    # been built WITHOUT the libraries does it fall back to finding a Python on the machine.
    problems = []
    if _in_process_requested():
        problems = _bundled_library_problems()
        if not problems:
            return _run_hosted(main_py, root)
        _log(root, "This launcher doesn't contain the libraries the app needs, so it will look for a Python instead. Can't import: "
             + ", ".join(f"{m} ({e})" for m, e in problems)
             + (f"\nTo bundle them: install them into the Python that builds the exe (this exe was built with "
                f"Python {sys.version_info.major}.{sys.version_info.minor}), e.g.  py -{sys.version_info.major}.{sys.version_info.minor} -m pip install -r requirements.txt"
                f"  - then rebuild from launcher.py." if getattr(sys, "frozen", False) else ""))

    python = _find_python(base, root, pins=load_requirements(root)[0])
    if not python and _probe_notes:
        _log(root, "No usable Python was found. What was tried:\n  " + "\n  ".join(_probe_notes[-40:]))
    if not python and problems and getattr(sys, "frozen", False):
        missing = ", ".join(sorted({m.split(".")[0] for m, _ in problems}))
        _show_error(
            "GLauncher couldn't find a Python that has its libraries, and this exe wasn't built "
            f"with them ({missing}).\n\n"
            "Easiest fix: create a file data\\python.txt next to GLauncher.exe containing the full "
            "path to the python.exe you already use for GLauncher "
            "(for example C:\\Users\\You\\AppData\\Local\\Programs\\Python\\Python312\\python.exe).\n\n"
            "Or rebuild the exe after running 'python -m pip install -r requirements.txt' with the "
            "SAME Python that runs auto-py-to-exe, so the libraries get bundled.\n\n"
            "Details: data/launcher.log"
        )
        return 1
    if not python:
        _show_error(
            "GLauncher couldn't find Python.\n\n"
            "Install Python 3.10 or newer from python.org (an embedded python-embed/ "
            "folder next to GLauncher.exe is optional - a normal Python install is "
            "enough), then start GLauncher again.\n\n"
            "If you already have Python, tell GLauncher where it is: create a file "
            "data\\python.txt next to GLauncher.exe containing the full path to python.exe "
            "(for example C:\\Users\\You\\AppData\\Local\\Programs\\Python\\Python312\\python.exe).\n\n"
            "If Python is already installed, make sure it isn't just the Microsoft Store "
            "shortcut: open Settings > Apps > Advanced app settings > App execution aliases "
            "and turn off the 'python' and 'python3' aliases."
        )
        return 1

    # Make sure the libraries the app imports are there (and fix them if not)
    # *before* starting it - see "Libraries" in the module docstring. This is a
    # safety net, so if the check itself ever breaks that must not stop the app
    # from at least trying to start.
    try:
        libraries_ok, message = ensure_libraries(python, root)
    except Exception:
        import traceback

        _log(root, "The library check crashed (starting the app anyway):\n" + traceback.format_exc())
        libraries_ok, message = True, ""
    if not libraries_ok:
        _show_error(message)
        return 1

    # Run main.py as a normal, unfrozen script. This process, not the
    # stub, is what the in-app updater checks/replaces/restarts - the
    # stub's only job is finding an interpreter and getting out of the way.
    return _launch_app(python, main_py, root)


def _entry() -> int:
    """main(), but if anything unexpected goes wrong it's written to data/launcher.log and
    shown in a message box. (A windowless exe has no console, so without this a failure
    is just a program that silently doesn't open.)"""
    try:
        return main()
    except SystemExit:
        raise
    except BaseException:
        import traceback

        details = traceback.format_exc()
        try:
            _log(_base_dir(), "The launcher crashed:\n" + details)
        except Exception:
            pass
        last = details.strip().splitlines()[-1] if details.strip() else "unknown error"
        _show_error(
            "GLauncher's launcher hit an unexpected error and couldn't start the app.\n\n"
            f"{last}\n\nDetails are in data/launcher.log next to GLauncher.exe."
        )
        return 1


if __name__ == "__main__":
    sys.exit(_entry())


# ---- BEGIN GENERATED BUNDLE MANIFEST (scripts/gen_bundle_manifest.py) ----
def _bundle_manifest():  # pragma: no cover - never called, see scripts/gen_bundle_manifest.py
    """Every module the app imports, so PyInstaller bundles them into the exe."""
    import base64
    import binascii
    import ctypes
    import ctypes.wintypes
    import dataclasses
    import hashlib
    import html
    import html.parser
    import http.server
    import io
    import json
    import minecraft_launcher_lib
    import minecraft_launcher_lib.mod_loader
    import os
    import pathlib
    import queue
    import re
    import requests
    import secrets
    import shutil
    import stat
    import struct
    import subprocess
    import sys
    import tempfile
    import threading
    import time
    import traceback
    import typing
    import urllib.error
    import urllib.parse
    import urllib.request
    import uuid
    import webbrowser
    import webview
    import zipfile
    # loaded by name at run time (pywebview's GUI backends etc.) - see EXTRA_MODULES
    try:
        import webview.platforms.edgechromium
    except ImportError:
        pass
    try:
        import webview.platforms.winforms
    except ImportError:
        pass
    try:
        import webview.platforms.mshtml
    except ImportError:
        pass
    try:
        import webview.platforms.cocoa
    except ImportError:
        pass
    try:
        import webview.platforms.gtk
    except ImportError:
        pass
    try:
        import webview.platforms.qt
    except ImportError:
        pass
    try:
        import clr_loader
    except ImportError:
        pass
    try:
        import clr
    except ImportError:
        pass
    try:
        import pythonnet
    except ImportError:
        pass
    try:
        import proxy_tools
    except ImportError:
        pass
    try:
        import bottle
    except ImportError:
        pass
    try:
        import typing_extensions
    except ImportError:
        pass
    try:
        import certifi
    except ImportError:
        pass
    try:
        import charset_normalizer
    except ImportError:
        pass
    try:
        import idna
    except ImportError:
        pass
    try:
        import urllib3
    except ImportError:
        pass
# ---- END GENERATED BUNDLE MANIFEST ----
