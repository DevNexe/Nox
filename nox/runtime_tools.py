"""Information and cache maintenance for the Nox runtime."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from . import __version__
from .file_associations import _standalone_executable
from .package import libraries_root

CACHE_NAME = "__noxcache__"


def runtime_info() -> dict[str, str]:
    executable = _standalone_executable()
    return {
        "Version": __version__,
        "Build": "standalone" if executable else "Python source",
        "Runtime": str(executable or Path(__file__).resolve().parent),
        "Libraries": str(libraries_root()),
        "Working directory": str(Path.cwd()),
        "Project cache": str(Path.cwd() / CACHE_NAME),
    }


def clean_cache(directory: Path, dry_run: bool = False) -> list[Path]:
    root = directory.resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"Not a directory: {root}")
    caches = []
    if root.name == CACHE_NAME:
        caches.append(root)
    else:
        for current, dirs, _files in os.walk(root, followlinks=False):
            parent = Path(current)
            for name in list(dirs):
                path = parent / name
                if path.is_symlink() or path.is_junction():
                    dirs.remove(name)
                elif name == CACHE_NAME:
                    caches.append(path)
                    dirs.remove(name)
    if not dry_run:
        for cache in caches:
            shutil.rmtree(cache)
    return caches
