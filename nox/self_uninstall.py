"""Remove only the current standalone Nox installation's registration."""

from __future__ import annotations

import configparser
import os
import re
import shlex
import shutil
import sys
from pathlib import Path

from .file_associations import (
    ADDED_ASSOCIATIONS_SECTION,
    DEFAULT_APPLICATIONS_SECTION,
    APP_ID,
    FILE_TYPES,
    LINUX_MARKER_NAME,
    WINDOWS_MARKER_KEY,
    _command_executable,
    _get_registry_value,
    _linux_config_home,
    _standalone_executable,
)
from .install_path import (
    _BEGIN,
    _END,
    _notify_windows_environment,
    _same_path,
    _split_path,
)


def _remove_windows_path(executable: Path) -> None:
    import winreg

    keys = [
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, "Environment"),
    ]
    changed = False
    for hive, key_path in keys:
        try:
            with winreg.OpenKey(hive, key_path, 0, winreg.KEY_READ) as key:
                value, value_type = winreg.QueryValueEx(key, "Path")
            entries = _split_path(value)
            remaining = [entry for entry in entries if not _same_path(
                os.path.expandvars(entry.strip('"')), executable.parent
            )]
            if remaining != entries:
                with winreg.OpenKey(hive, key_path, 0, winreg.KEY_SET_VALUE) as key:
                    winreg.SetValueEx(key, "Path", 0, value_type, os.pathsep.join(remaining))
                changed = True
        except FileNotFoundError:
            continue
    if changed:
        _notify_windows_environment()


def _delete_registry_tree(path: str) -> None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_READ) as key:
            children = []
            index = 0
            while True:
                try:
                    children.append(winreg.EnumKey(key, index))
                    index += 1
                except OSError:
                    break
        for child in children:
            _delete_registry_tree(path + "\\" + child)
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
    except FileNotFoundError:
        pass


def _delete_registry_value(path: str, name: str) -> None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, name)
    except FileNotFoundError:
        pass


def _remove_windows_associations(executable: Path) -> None:
    import ctypes

    owned = False
    for extension, prog_id, *_ in FILE_TYPES:
        base = rf"Software\Classes\{prog_id}"
        command = _get_registry_value(base + r"\shell\open\command")
        previous = _command_executable(command) if command else None
        if previous is None or not _same_path(previous, executable):
            continue
        owned = True
        extension_key = rf"Software\Classes\{extension}"
        if _get_registry_value(extension_key) == prog_id:
            _delete_registry_value(extension_key, "")
        _delete_registry_value(extension_key + r"\OpenWithProgids", prog_id)
        caps = r"Software\Nox\Capabilities\FileAssociations"
        if _get_registry_value(caps, extension) == prog_id:
            _delete_registry_value(caps, extension)
        _delete_registry_tree(base)
    if owned:
        import winreg

        caps = r"Software\Nox\Capabilities"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, caps + r"\FileAssociations") as key:
                remaining = winreg.QueryInfoKey(key)[1]
        except FileNotFoundError:
            remaining = 0
        if not remaining:
            registered = r"Software\RegisteredApplications"
            if _get_registry_value(registered, "Nox") == caps:
                _delete_registry_value(registered, "Nox")
            _delete_registry_tree(caps)
            _delete_registry_value(WINDOWS_MARKER_KEY, "FileAssociationsInstalled")
        try:
            ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)
        except (AttributeError, OSError):
            pass


def _remove_linux(executable: Path) -> None:
    profile = Path.home() / ".profile"
    if profile.is_file():
        original = profile.read_text(encoding="utf-8")
        pattern = re.escape(_BEGIN) + r"\n.*?" + re.escape(_END) + r"\n?"
        directory = shlex.quote(str(executable.parent))
        for block in re.finditer(pattern, original, re.DOTALL):
            assignments = [line for line in block[0].splitlines() if line.startswith("PATH=")]
            expected = [
                "PATH=" + directory + "${_nox_new_path:+:$_nox_new_path}",
                "PATH=${_nox_new_path:+$_nox_new_path:}" + directory,
            ]
            if any(line in expected for line in assignments):
                profile.write_text(original[:block.start()] + original[block.end():], encoding="utf-8")
                break
    data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    desktop = data_home / "applications" / f"{APP_ID}.desktop"
    if not desktop.is_file():
        return
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser.read(desktop, encoding="utf-8")
    command = parser.get("Desktop Entry", "Exec", fallback="")
    try:
        parts = shlex.split(command)
    except ValueError:
        return
    if not parts or not _same_path(parts[0], executable):
        return
    config = _linux_config_home() / "mimeapps.list"
    if config.is_file():
        apps = configparser.ConfigParser(interpolation=None, strict=False)
        apps.optionxform = str
        apps.read(config, encoding="utf-8")
        changed = False
        for section in (DEFAULT_APPLICATIONS_SECTION, ADDED_ASSOCIATIONS_SECTION):
            if not apps.has_section(section):
                continue
            for *_rest, mime in FILE_TYPES:
                values = [v for v in apps.get(section, mime, fallback="").split(";") if v]
                remaining = [v for v in values if v != f"{APP_ID}.desktop"]
                if remaining != values:
                    changed = True
                    if remaining:
                        apps.set(section, mime, ";".join(remaining) + ";")
                    else:
                        apps.remove_option(section, mime)
        if changed:
            with config.open("w", encoding="utf-8") as stream:
                apps.write(stream)
    desktop.unlink()
    mime_file = data_home / "mime" / "packages" / f"{APP_ID}.xml"
    mime_file.unlink(missing_ok=True)
    for icon, category in (("nox-app", "apps"), ("nox-source", "mimetypes"), ("nox-bytecode", "mimetypes")):
        (data_home / "icons" / "hicolor" / "256x256" / category / f"{icon}.png").unlink(missing_ok=True)
    (_linux_config_home() / "nox" / LINUX_MARKER_NAME).unlink(missing_ok=True)
    update = shutil.which("update-mime-database")
    if update:
        import subprocess
        subprocess.run([update, str(data_home / "mime")], check=False, capture_output=True)


def uninstall() -> None:
    executable = _standalone_executable()
    if executable is None:
        raise ValueError("Uninstall requires a standalone Nox executable")
    if os.name == "nt":
        _remove_windows_path(executable)
        _remove_windows_associations(executable)
        from .self_update import _windows_after_exit
        _windows_after_exit(executable, None)
    elif sys.platform.startswith("linux"):
        _remove_linux(executable)
        executable.unlink()
    else:
        raise ValueError("Uninstall is supported on Windows and Linux")
