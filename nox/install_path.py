"""Per-user standalone PATH registration and Nox version discovery."""

from __future__ import annotations

import logging
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger("nox.install")

_VERSION = re.compile(r"\bNox version:\s*v?(\d+(?:\.\d+)*)(?:\s+(alpha|beta|rc)(\d*)?)?", re.IGNORECASE)
REMOVED_PREFIX = "# removed: "

_BEGIN = "# >>> Nox PATH >>>"
_END = "# <<< Nox PATH <<<"


def _version_key(value: str) -> tuple[tuple[int, ...], int, int] | None:
    match = _VERSION.search("Nox version: v" + value)
    if not match:
        return None
    numbers = [int(part) for part in match[1].split(".")]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    stage = {"alpha": 0, "beta": 1, "rc": 2, None: 3}[match[2].lower() if match[2] else None]
    return tuple(numbers), stage, int(match[3] or 0)


def _same_path(left: str | Path, right: str | Path) -> bool:
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


def _nox_version(executable: Path) -> tuple[tuple[int, ...], int, int] | None:
    if not executable.is_file():
        return None
    try:
        result = subprocess.run(
            [str(executable.resolve()), "--version"], capture_output=True,
            text=True, timeout=30, check=False,
            env={**os.environ, "NOX_SKIP_INSTALL_REGISTRATION": "1"},
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    match = _VERSION.search(output) if result.returncode == 0 else None
    return _version_key(match[0].split(":", 1)[1].strip().lstrip("vV")) if match else None


def is_older_nox(executable: Path, current_version: str) -> bool:
    current = _version_key(current_version)
    old = _nox_version(executable)
    return current is not None and old is not None and old < current


def _split_path(value: str) -> list[str]:
    return [part for part in value.split(os.pathsep) if part]


def _updated_entries(entries: list[str], executable: Path, version: str,
                     versions: dict[Path, tuple | None] | None = None) -> tuple[list[str], list[Path]]:
    directory = executable.parent
    name = "nox.exe" if os.name == "nt" else "nox"
    kept: list[str] = []
    removed: list[Path] = []
    current = _version_key(version)
    preferred_nox_exists = False
    for entry in entries:
        expanded = Path(os.path.expandvars(entry.strip('"'))).expanduser()
        if _same_path(expanded, directory):
            continue
        candidate = expanded / name
        if versions is None:
            older = is_older_nox(candidate, version)
        else:
            resolved = candidate.resolve()
            if resolved not in versions:
                versions[resolved] = _nox_version(resolved)
            old = versions[resolved]
            older = current is not None and old is not None and old < current
        if older:
            removed.append(candidate.resolve())
        else:
            kept.append(entry)
            if versions is None:
                existing_version = _nox_version(candidate)
            else:
                resolved = candidate.resolve()
                if resolved not in versions:
                    versions[resolved] = _nox_version(resolved)
                existing_version = versions[resolved]
            if current is not None and existing_version is not None and existing_version >= current:
                preferred_nox_exists = True
    if preferred_nox_exists:
        return kept, removed
    # Preserve the precedence of unrelated or newer programs named nox.
    occupied = any((Path(os.path.expandvars(p.strip('"'))) / name).is_file() for p in kept)
    return (kept + [str(directory)] if occupied else [str(directory)] + kept), removed


def _windows_path(executable: Path, version: str, versions: dict | None = None) -> list[Path]:
    import winreg

    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0,
                            winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
        try:
            value, value_type = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            value, value_type = "", winreg.REG_EXPAND_SZ
        entries, removed = _updated_entries(_split_path(value), executable, version, versions)
        updated = os.pathsep.join(entries)
        if updated != value:
            winreg.SetValueEx(key, "Path", 0, value_type, updated)
    changed = updated != value
    # The machine PATH can precede the user PATH. Remove an older Nox there
    # only when the current account already has permission to edit it.
    machine_key = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, machine_key) as key:
            machine_value, machine_type = winreg.QueryValueEx(key, "Path")
        machine_entries = _split_path(machine_value)
        _, machine_removed = _updated_entries(machine_entries, executable, version, versions)
        removed_paths = {os.path.normcase(str(p.parent)) for p in machine_removed}
        remaining = [
            entry for entry in machine_entries
            if os.path.normcase(os.path.realpath(
                os.path.expandvars(entry.strip('"'))
            )) not in removed_paths
        ]
        if remaining != machine_entries:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, machine_key, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.SetValueEx(key, "Path", 0, machine_type, os.pathsep.join(remaining))
            removed.extend(machine_removed)
            changed = True
    except FileNotFoundError:
        pass
    except PermissionError:
        logger.warning("An older Nox is in the system PATH; administrator access is required to remove it")
    if changed:
        _notify_windows_environment()
    return removed


def _notify_windows_environment() -> None:
    try:
        import ctypes
        from ctypes import wintypes

        send = ctypes.windll.user32.SendMessageTimeoutW
        send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                         wintypes.LPCWSTR, wintypes.UINT, wintypes.UINT,
                         ctypes.POINTER(ctypes.c_size_t)]
        result = ctypes.c_size_t()
        send(0xFFFF, 0x001A, 0, "Environment", 2, 2000, ctypes.byref(result))
    except (AttributeError, OSError):
        logger.debug("Could not broadcast environment change", exc_info=True)


def _linux_path(executable: Path, version: str, versions: dict | None = None) -> list[Path]:
    # Only edit our own managed block. Existing user shell configuration stays intact.
    updated_entries, removed = _updated_entries(
        _split_path(os.environ.get("PATH", "")), executable, version, versions
    )
    append = updated_entries[-1] == str(executable.parent)
    profile = Path.home() / ".profile"
    original = profile.read_text(encoding="utf-8") if profile.exists() else ""
    match = re.search(re.escape(_BEGIN) + r"\n.*?" + re.escape(_END) + r"\n?", original, re.DOTALL)
    previous = match.group(0) if match else ""
    # Remember previously removed directories across launches.
    old_dirs = []
    for line in previous.splitlines():
        if line.startswith(REMOVED_PREFIX):
            try:
                old_dirs.extend(shlex.split(line[len(REMOVED_PREFIX):]))
            except ValueError:
                pass
    dirs = list(dict.fromkeys([*old_dirs, *(str(p.parent) for p in removed)]))
    directory = shlex.quote(str(executable.parent))
    lines = [_BEGIN, REMOVED_PREFIX + " ".join(shlex.quote(p) for p in dirs),
             '_nox_old_ifs=$IFS', 'IFS=:', '_nox_new_path=',
             'for _nox_dir in $PATH; do', '    [ -n "$_nox_dir" ] || continue',
             '    case "$_nox_dir" in']
    for old in [*dirs, str(executable.parent)]:
        lines.append(f"        {shlex.quote(old)}) continue ;;")
    assignment = (
        f'PATH=${{_nox_new_path:+$_nox_new_path:}}{directory}' if append
        else f'PATH={directory}${{_nox_new_path:+:$_nox_new_path}}'
    )
    lines.extend(['    esac', '    _nox_new_path=${_nox_new_path:+$_nox_new_path:}$_nox_dir',
                  'done', 'IFS=$_nox_old_ifs', assignment,
                  'export PATH', 'unset _nox_old_ifs _nox_new_path _nox_dir', _END])
    block = "\n".join(lines) + "\n"
    updated = original[:match.start()] + block + original[match.end():] if match else original.rstrip("\n") + "\n" + block
    if updated != original:
        profile.write_text(updated, encoding="utf-8")
    return removed


def register_path(executable: Path, version: str) -> list[Path]:
    """Register a standalone executable for this user and return replaced Nox paths."""
    executable = executable.resolve()
    versions: dict[Path, tuple | None] = {}
    if os.name == "nt":
        removed = _windows_path(executable, version, versions)
    elif sys.platform.startswith("linux"):
        removed = _linux_path(executable, version, versions)
    else:
        return []
    entries, _ = _updated_entries(_split_path(os.environ.get("PATH", "")), executable, version, versions)
    os.environ["PATH"] = os.pathsep.join(entries)
    return removed
