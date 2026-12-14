"""Adding mods / shader packs / resource packs to an instance by hand.

The files come from a native file dialog (the page never supplies a path), but
this still validates everything: it only copies real archives with the expected
extension, never overwrites what's already in the instance, writes through a
temp file so an interrupted copy can't leave a half-written .jar behind, and
keeps every destination inside the instance's own folder.

It also looks inside each file (names only - nothing is extracted) to catch the
most common manual-install mistakes and reports them as warnings rather than
refusing: a Forge mod dropped into a Fabric instance, a resource pack zipped
with an extra top-level folder, and so on.
"""
from __future__ import annotations

import os
import zipfile
from typing import Callable, Iterable, Optional

from .security import ensure_within_directory, safe_filename

# project_type -> where it lives in an instance and what it looks like
CONTENT_RULES = {
    "mod": {"folder": "mods", "exts": (".jar",), "noun": "mod", "dialog": "Mod files (*.jar)"},
    "resourcepack": {"folder": "resourcepacks", "exts": (".zip",), "noun": "resource pack", "dialog": "Resource packs (*.zip)"},
    "shader": {"folder": "shaderpacks", "exts": (".zip",), "noun": "shader pack", "dialog": "Shader packs (*.zip)"},
}

MAX_CONTENT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB per file
_CHUNK = 1024 * 1024

# What each instance loader can actually run. Quilt loads Fabric mods; NeoForge
# kept reading Forge's mods.toml for a while, so don't cry wolf about those.
_LOADER_ACCEPTS = {
    "fabric": {"fabric"},
    "quilt": {"quilt", "fabric"},
    "forge": {"forge"},
    "neoforge": {"neoforge", "forge"},
}
_LOADER_LABEL = {"fabric": "Fabric", "quilt": "Quilt", "forge": "Forge", "neoforge": "NeoForge", "vanilla": "vanilla"}


def detect_mod_loaders(names: Iterable[str]) -> "set[str]":
    """Which loaders a mod jar was built for, judged by its metadata files."""
    names = set(names)
    found = set()
    if "fabric.mod.json" in names:
        found.add("fabric")
    if "quilt.mod.json" in names:
        found.add("quilt")
    if "META-INF/neoforge.mods.toml" in names:
        found.add("neoforge")
    if "META-INF/mods.toml" in names:
        found.add("forge")
    if "mcmod.info" in names and not found:
        found.add("forge")  # pre-1.13 Forge
    return found


def _top_level_dirs(names: Iterable[str]) -> "set[str]":
    return {n.split("/", 1)[0] for n in names if "/" in n}


def layout_warning(project_type: str, names: Iterable[str]) -> Optional[str]:
    """Why Minecraft might not recognise this pack, or None if it looks fine."""
    names = set(names)
    if project_type == "resourcepack":
        if "pack.mcmeta" in names:
            return None
        if any(n.count("/") == 1 and n.endswith("/pack.mcmeta") for n in names):
            return "was zipped with an extra folder around it - Minecraft won't see it unless pack.mcmeta is at the top level"
        return "has no pack.mcmeta, so Minecraft may not recognise it as a resource pack"
    if project_type == "shader":
        if "shaders" in _top_level_dirs(names):
            return None
        if any(n.count("/") >= 1 and n.split("/", 2)[1] == "shaders" for n in names if "/" in n):
            return "was zipped with an extra folder around it - the shaders folder needs to be at the top level"
        return "has no shaders folder, so it may not be a shader pack"
    return None


def _inspect(path: str, project_type: str, instance_loader: Optional[str], filename: str) -> "tuple[Optional[str], Optional[str]]":
    """(error, warning) for one candidate file. error means skip it."""
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
    except (zipfile.BadZipFile, OSError):
        return "isn't a valid archive", None
    if not names:
        return "is an empty archive", None

    if project_type == "mod":
        built_for = detect_mod_loaders(names)
        accepts = _LOADER_ACCEPTS.get(instance_loader or "")
        if built_for and accepts is not None and not (built_for & accepts):
            labels = " / ".join(sorted(_LOADER_LABEL[b] for b in built_for))
            return None, f"{filename} looks like a {labels} mod, but this instance uses {_LOADER_LABEL.get(instance_loader, instance_loader)}"
        return None, None
    msg = layout_warning(project_type, names)
    return None, (f"{filename} {msg}" if msg else None)


def add_content_files(
    instance_dir: str,
    project_type: str,
    paths: "list[str]",
    instance_loader: Optional[str] = None,
    progress_cb: Optional[Callable[[Optional[float], str], None]] = None,
) -> dict:
    """Copies `paths` into the instance's folder for `project_type`.

    Returns {"added": [filename], "skipped": [{"filename", "reason"}],
    "warnings": [str]}. Never raises for a bad individual file - that file is
    reported under "skipped" and the rest carry on."""
    rule = CONTENT_RULES.get(project_type)
    if rule is None:
        raise ValueError("Unknown content type.")
    dest_root = os.path.join(instance_dir, rule["folder"])
    os.makedirs(dest_root, exist_ok=True)

    added, skipped, warnings = [], [], []
    plan = []  # (src, filename, dest, size) for files that passed every check
    seen = set()

    for src in paths:
        src = str(src or "")
        base = os.path.basename(src)

        def skip(reason, name=None):
            skipped.append({"filename": name or base or "(unnamed)", "reason": reason})

        try:
            filename = safe_filename(base)
        except ValueError:
            skip("has a file name that can't be used")
            continue
        if not filename.lower().endswith(rule["exts"]):
            skip(f"isn't a {'/'.join(rule['exts'])} file")
            continue
        if not os.path.isfile(src):
            skip("couldn't be found")
            continue
        size = os.path.getsize(src)
        if size == 0:
            skip("is empty")
            continue
        if size > MAX_CONTENT_BYTES:
            skip("is too large (2 GB max)")
            continue
        key = filename.lower()
        if key in seen:
            skip("was chosen twice")
            continue
        seen.add(key)
        try:
            dest = ensure_within_directory(dest_root, os.path.join(dest_root, filename))
        except ValueError:
            skip("has a file name that can't be used")
            continue
        if os.path.exists(dest):
            skip("is already in this instance")
            continue
        error, warning = _inspect(src, project_type, instance_loader, filename)
        if error:
            skip(error)
            continue
        if warning:
            warnings.append(warning)
        plan.append((src, filename, dest, size))

    if project_type == "mod" and instance_loader == "vanilla" and plan:
        warnings.insert(0, "This instance has no mod loader, so mods won't load - create a Fabric, Quilt, Forge or NeoForge instance for them")

    total = sum(p[3] for p in plan) or 1
    done_bytes = 0
    for src, filename, dest, size in plan:
        if progress_cb:
            progress_cb(done_bytes / total, f"Adding {filename}...")
        tmp = dest + ".part"
        try:
            with open(src, "rb") as fin, open(tmp, "wb") as fout:
                while True:
                    chunk = fin.read(_CHUNK)
                    if not chunk:
                        break
                    fout.write(chunk)
                    done_bytes += len(chunk)
                    if progress_cb:
                        progress_cb(min(done_bytes / total, 1.0), f"Adding {filename}...")
            os.replace(tmp, dest)
            added.append(filename)
        except OSError as e:
            skipped.append({"filename": filename, "reason": f"couldn't be copied ({e.strerror or e})"})
            done_bytes += size  # keep the bar moving
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
    if progress_cb:
        progress_cb(1.0, "Done")
    return {"added": added, "skipped": skipped, "warnings": warnings}


def summarize(project_type: str, result: dict) -> str:
    """One readable line for a toast / the Activity list."""
    noun = CONTENT_RULES[project_type]["noun"]
    n = len(result["added"])
    parts = []
    if n:
        parts.append(f"Added {n} {noun}{'' if n == 1 else 's'}")
    if result["skipped"]:
        s = result["skipped"]
        detail = "; ".join(f"{x['filename']} {x['reason']}" for x in s[:3])
        more = f" (+{len(s) - 3} more)" if len(s) > 3 else ""
        parts.append(f"skipped {len(s)}: {detail}{more}")
    if not parts:
        parts.append("Nothing was added")
    return " - ".join(parts)
