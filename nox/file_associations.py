"""First-launch, per-user associations for Nox source and bytecode files."""

from __future__ import annotations

import configparser
import logging
import os
import shlex
import shutil
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from . import __version__
from .debug import CORE_LEVEL
from .install_path import _same_path, is_older_nox, register_path

logger = logging.getLogger("nox.associations")

SOURCE_ICON = "nox.png"
BYTECODE_ICON = "noxc.png"
DEFAULT_APPLICATIONS_SECTION = "Default Applications"
ADDED_ASSOCIATIONS_SECTION = "Added Associations"

APP_ID = "nox-lang"
WINDOWS_MARKER_KEY = r"Software\Nox\Install"
WINDOWS_MARKER_NAME = "FileAssociationsInstalled"
LINUX_MARKER_NAME = "file-associations-installed"

FILE_TYPES = (
    (".nox", "Nox.Source", "Nox source file", SOURCE_ICON, "nox-source", "text/x-nox"),
    (
        ".noxc",
        "Nox.Bytecode",
        "Nox bytecode file",
        BYTECODE_ICON,
        "nox-bytecode",
        "application/x-nox-bytecode",
    ),
)


def _is_standalone() -> bool:
    if getattr(sys, "frozen", False):
        return True
    try:
        _ = __compiled__  # type: ignore[name-defined]
    except NameError:
        return False
    return True


def _icon_source(name: str) -> Path:
    source = Path(__file__).resolve().parent / "icons" / name
    if source.is_file():
        return source
    # Onefile builds may omit data files. Keep association icons available
    # through the compiled Python module in that case.
    import base64

    from .embedded_icons import ICONS

    if name not in ICONS:
        raise FileNotFoundError(f"Unknown Nox icon: {name}")
    target = _app_data_dir() / "icons" / "embedded" / name
    data = base64.b64decode(ICONS[name])
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file() or target.read_bytes() != data:
        target.write_bytes(data)
    return target


def _app_data_dir() -> Path:
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        root = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return root / "Nox"


def _png_to_ico(png_path: Path, ico_path: Path) -> None:
    """Wrap a 256x256 PNG in an ICO container, without third-party packages."""
    png = png_path.read_bytes()
    if len(png) < 24 or png[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"Not a PNG icon: {png_path}")
    width, height = struct.unpack_from(">II", png, 16)
    if (width, height) != (256, 256):
        raise ValueError(f"Icon must be 256x256: {png_path} is {width}x{height}")

    # ICO uses zero in the dimension byte to represent 256 pixels. Windows
    # Vista and newer accept PNG-compressed image data inside an ICO frame.
    directory = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png), 22)
    ico_path.parent.mkdir(parents=True, exist_ok=True)
    data = directory + entry + png
    if not ico_path.is_file() or ico_path.read_bytes() != data:
        ico_path.write_bytes(data)


def _standalone_executable() -> Path | None:
    if not _is_standalone():
        return None
    # Nuitka onefile builds expose the original launcher through argv[0].
    if not getattr(sys, "frozen", False) and sys.argv:
        launcher = Path(sys.argv[0])
        if not launcher.is_file():
            found = shutil.which(sys.argv[0])
            launcher = Path(found) if found else launcher
        if launcher.is_file():
            return launcher.resolve()
    executable = Path(sys.executable)
    if not executable.is_file():
        return None
    return executable.resolve()


def _windows_marker_exists() -> bool:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_MARKER_KEY) as key:
            value, _ = winreg.QueryValueEx(key, WINDOWS_MARKER_NAME)
            return value in {1, "1"}
    except FileNotFoundError:
        return False


def _set_registry_value(path: str, name: str, value: str, value_type: int) -> None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            if winreg.QueryValueEx(key, name) == (value, value_type):
                return
    except FileNotFoundError:
        pass
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        path,
        0,
        winreg.KEY_SET_VALUE | winreg.KEY_CREATE_SUB_KEY,
    ) as key:
        winreg.SetValueEx(key, name, 0, value_type, value)


def _get_registry_value(path: str, name: str = "") -> str | None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            value, _ = winreg.QueryValueEx(key, name)
            return value if isinstance(value, str) else None
    except FileNotFoundError:
        return None


def _merged_class_value(path: str) -> str | None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, path) as key:
            value, _ = winreg.QueryValueEx(key, "")
            return value if isinstance(value, str) else None
    except FileNotFoundError:
        return None


def _command_executable(command: str) -> Path | None:
    # Nox writes a quoted executable followed by the file argument.
    command = command.strip()
    if command.startswith('"'):
        end = command.find('"', 1)
        return Path(command[1:end]) if end > 1 else None
    return Path(command.split()[0]) if command else None


def _can_update_command(command: str | None, executable: Path) -> bool:
    if not command:
        return True
    previous = _command_executable(command)
    return previous is not None and (
        _same_path(previous, executable) or is_older_nox(previous, __version__)
    )


def _register_windows(executable: Path) -> bool:
    import winreg

    source_png = _icon_source(SOURCE_ICON)
    bytecode_png = _icon_source(BYTECODE_ICON)
    icon_dir = _app_data_dir() / "icons"
    source_ico = icon_dir / "nox.ico"
    bytecode_ico = icon_dir / "noxc.ico"
    _png_to_ico(source_png, source_ico)
    _png_to_ico(bytecode_png, bytecode_ico)

    command = f'"{executable}" "%1"'
    classes_root = r"Software\Classes"
    capabilities_key = r"Software\Nox\Capabilities"

    for extension, prog_id, description, _png, _mime_icon, _mime_type in FILE_TYPES:
        extension_key = f"{classes_root}\\{extension}"
        prog_id_key = f"{classes_root}\\{prog_id}"
        command_key = f"{prog_id_key}\\shell\\open\\command"
        existing = _merged_class_value(f"{prog_id}\\shell\\open\\command")
        if not _can_update_command(existing, executable):
            continue
        # Never replace another application's default association.
        default = _get_registry_value(extension_key)
        if not default:
            # A machine-wide default may also exist in the merged classes view.
            try:
                with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, extension) as key:
                    merged, _ = winreg.QueryValueEx(key, "")
            except FileNotFoundError:
                merged = None
            if not merged:
                _set_registry_value(extension_key, "", prog_id, winreg.REG_SZ)
        _set_registry_value(
            f"{extension_key}\\OpenWithProgids", prog_id, "", winreg.REG_SZ
        )

        _set_registry_value(prog_id_key, "", description, winreg.REG_SZ)
        icon_file = source_ico if extension == ".nox" else bytecode_ico
        _set_registry_value(
            f"{prog_id_key}\\DefaultIcon", "", f'"{icon_file}",0', winreg.REG_SZ
        )
        _set_registry_value(
            command_key, "", command, winreg.REG_SZ
        )
        _set_registry_value(
            f"{capabilities_key}\\FileAssociations", extension, prog_id, winreg.REG_SZ
        )

    _set_registry_value(capabilities_key, "ApplicationName", "Nox", winreg.REG_SZ)
    _set_registry_value(
        capabilities_key,
        "ApplicationDescription",
        "Nox programming language runtime",
        winreg.REG_SZ,
    )
    _set_registry_value(
        r"Software\RegisteredApplications",
        "Nox",
        capabilities_key,
        winreg.REG_SZ,
    )

    # Retain the marker for compatibility with older Nox installations.
    _set_registry_value(WINDOWS_MARKER_KEY, WINDOWS_MARKER_NAME, "1", winreg.REG_SZ)
    try:
        import ctypes

        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)
    except (AttributeError, OSError):
        logger.debug("Could not notify shell of association changes", exc_info=True)
    return True


def _linux_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))


def _write_linux_mime_xml(path: Path) -> None:
    root = ET.Element(
        "mime-info",
        {"xmlns": "http://www.freedesktop.org/standards/shared-mime-info"},
    )
    for extension, _prog_id, description, _png, icon_name, mime_type in FILE_TYPES:
        mime = ET.SubElement(root, "mime-type", {"type": mime_type})
        ET.SubElement(mime, "comment").text = description
        ET.SubElement(mime, "glob", {"pattern": f"*{extension}", "weight": "80"})
        ET.SubElement(mime, "icon", {"name": icon_name})
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def _register_linux(executable: Path) -> bool:
    data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    config_home = _linux_config_home()
    marker = config_home / "nox" / LINUX_MARKER_NAME
    desktop_file = data_home / "applications" / f"{APP_ID}.desktop"
    if desktop_file.is_file():
        desktop = configparser.ConfigParser(interpolation=None, strict=False)
        desktop.optionxform = str
        desktop.read(desktop_file, encoding="utf-8")
        command = desktop.get("Desktop Entry", "Exec", fallback="")
        if command:
            try:
                parts = shlex.split(command)
            except ValueError:
                return False
            if parts and _same_path(parts[0], executable) and marker.is_file():
                return True
            if not parts or not (
                _same_path(parts[0], executable)
                or is_older_nox(Path(parts[0]), __version__)
            ):
                return False

    source_icon = _icon_source(SOURCE_ICON)
    bytecode_icon = _icon_source(BYTECODE_ICON)
    icons = {
        "nox-app": source_icon,
        "nox-source": source_icon,
        "nox-bytecode": bytecode_icon,
    }
    for icon_name, source_path in icons.items():
        if not source_path.is_file():
            raise FileNotFoundError(f"Missing Nox icon: {source_path}")
        target = (
            data_home
            / "icons"
            / "hicolor"
            / "256x256"
            / ("apps" if icon_name == "nox-app" else "mimetypes")
            / f"{icon_name}.png"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, target)

    applications_dir = data_home / "applications"
    applications_dir.mkdir(parents=True, exist_ok=True)
    desktop_file = applications_dir / f"{APP_ID}.desktop"
    escaped_executable = str(executable).replace("\\", "\\\\").replace('"', '\\"')
    desktop_file.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Nox\n"
        "Comment=Run Nox source and bytecode files\n"
        f'Exec="{escaped_executable}" "%f"\n'
        "Icon=nox-app\n"
        "Terminal=true\n"
        "NoDisplay=true\n"
        "Categories=Development;\n"
        "MimeType=text/x-nox;application/x-nox-bytecode;\n",
        encoding="utf-8",
    )

    mime_xml = data_home / "mime" / "packages" / f"{APP_ID}.xml"
    _write_linux_mime_xml(mime_xml)
    update_mime = shutil.which("update-mime-database")
    if update_mime is None:
        raise RuntimeError(
            "update-mime-database is required to register Nox file types"
        )
    result = subprocess.run(  # noqa: S603, RUF100 - invoke update-mime-database from PATH
        [update_mime, str(data_home / "mime")],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode("utf-8", errors="replace").strip())

    mimeapps_path = config_home / "mimeapps.list"
    mimeapps_path.parent.mkdir(parents=True, exist_ok=True)
    mimeapps = configparser.ConfigParser(interpolation=None, strict=False)
    mimeapps.optionxform = str
    if mimeapps_path.is_file():
        mimeapps.read(mimeapps_path, encoding="utf-8")
    changed = False
    if not mimeapps.has_section(DEFAULT_APPLICATIONS_SECTION):
        mimeapps.add_section(DEFAULT_APPLICATIONS_SECTION)
    if not mimeapps.has_section(ADDED_ASSOCIATIONS_SECTION):
        mimeapps.add_section(ADDED_ASSOCIATIONS_SECTION)
    for _extension, _prog_id, _description, _png, _icon_name, mime_type in FILE_TYPES:
        current = mimeapps.get(DEFAULT_APPLICATIONS_SECTION, mime_type, fallback="")
        default_ids = [item for item in current.split(";") if item]
        if default_ids and default_ids[0] != f"{APP_ID}.desktop":
            continue
        if not current.strip("; "):
            mimeapps.set(DEFAULT_APPLICATIONS_SECTION, mime_type, f"{APP_ID}.desktop;")
            changed = True
        added = mimeapps.get(ADDED_ASSOCIATIONS_SECTION, mime_type, fallback="")
        ids = [item for item in added.split(";") if item]
        if f"{APP_ID}.desktop" not in ids:
            ids.append(f"{APP_ID}.desktop")
            mimeapps.set(ADDED_ASSOCIATIONS_SECTION, mime_type, ";".join(ids) + ";")
            changed = True
    if changed:
        with mimeapps_path.open("w", encoding="utf-8") as file:
            mimeapps.write(file)

    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("1\n", encoding="ascii")
    return True


def register_file_associations_on_first_launch() -> bool:
    """Register .nox/.noxc for a standalone build once per user account."""
    executable = _standalone_executable()
    if executable is None:
        return False

    try:
        if os.name == "nt":
            return _register_windows(executable)
        if sys.platform.startswith("linux"):
            return _register_linux(executable)
    except Exception as exc:
        # Association failure must not prevent the interpreter from starting.
        logger.log(CORE_LEVEL, "Could not register Nox file associations: %s", exc, exc_info=True)
    return False


def register_standalone_installation() -> None:
    """Update user PATH and Nox-owned file associations for standalone builds."""
    if os.environ.get("NOX_SKIP_INSTALL_REGISTRATION") == "1":
        return
    executable = _standalone_executable()
    if executable is None:
        return
    try:
        register_path(executable, __version__)
    except (OSError, ValueError) as exc:
        logger.warning("Could not update Nox PATH: %s", exc)
    register_file_associations_on_first_launch()
