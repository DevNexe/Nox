"""First-launch, per-user associations for Nox source and bytecode files."""

from __future__ import annotations

import configparser
import logging
import os
import shutil
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

logger = logging.getLogger("nox.associations")

APP_ID = "nox-lang"
WINDOWS_MARKER_KEY = r"Software\Nox\Install"
WINDOWS_MARKER_NAME = "FileAssociationsInstalled"
LINUX_MARKER_NAME = "file-associations-installed"

FILE_TYPES = (
    (".nox", "Nox.Source", "Nox source file", "nox.png", "nox-source", "text/x-nox"),
    (".noxc", "Nox.Bytecode", "Nox bytecode file", "noxc.png", "nox-bytecode", "application/x-nox-bytecode"),
)


def _is_standalone() -> bool:
    if getattr(sys, "frozen", False):
        return True
    try:
        import __compiled__  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        return False
    return True


def _icon_source(name: str) -> Path:
    return Path(__file__).resolve().parent / "icons" / name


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
    ico_path.write_bytes(directory + entry + png)


def _standalone_executable() -> Path | None:
    if not _is_standalone():
        return None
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

    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        path,
        0,
        winreg.KEY_SET_VALUE | winreg.KEY_CREATE_SUB_KEY,
    ) as key:
        winreg.SetValueEx(key, name, 0, value_type, value)


def _register_windows(executable: Path) -> bool:
    import winreg

    if _windows_marker_exists():
        return True

    source_png = _icon_source("nox.png")
    bytecode_png = _icon_source("noxc.png")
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
        _set_registry_value(extension_key, "", prog_id, winreg.REG_SZ)
        _set_registry_value(
            f"{extension_key}\\OpenWithProgids", prog_id, "", winreg.REG_SZ
        )

        prog_id_key = f"{classes_root}\\{prog_id}"
        _set_registry_value(prog_id_key, "", description, winreg.REG_SZ)
        icon_file = source_ico if extension == ".nox" else bytecode_ico
        _set_registry_value(
            f"{prog_id_key}\\DefaultIcon", "", f'"{icon_file}",0', winreg.REG_SZ
        )
        _set_registry_value(
            f"{prog_id_key}\\shell\\open\\command", "", command, winreg.REG_SZ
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

    # This marker prevents later launches from rewriting the user's choices.
    _set_registry_value(WINDOWS_MARKER_KEY, WINDOWS_MARKER_NAME, "1", winreg.REG_SZ)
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
    if marker.is_file():
        return True

    source_icon = _icon_source("nox.png")
    bytecode_icon = _icon_source("noxc.png")
    icons = {
        "nox-app": source_icon,
        "nox-source": source_icon,
        "nox-bytecode": bytecode_icon,
    }
    for icon_name, source_path in icons.items():
        if not source_path.is_file():
            raise FileNotFoundError(f"Missing Nox icon: {source_path}")
        target = data_home / "icons" / "hicolor" / "256x256" / (
            "apps" if icon_name == "nox-app" else "mimetypes"
        ) / f"{icon_name}.png"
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
        raise RuntimeError("update-mime-database is required to register Nox file types")
    result = subprocess.run(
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
    if not mimeapps.has_section("Default Applications"):
        mimeapps.add_section("Default Applications")
    if not mimeapps.has_section("Added Associations"):
        mimeapps.add_section("Added Associations")
    for _extension, _prog_id, _description, _png, _icon_name, mime_type in FILE_TYPES:
        mimeapps.set("Default Applications", mime_type, f"{APP_ID}.desktop;")
        mimeapps.set("Added Associations", mime_type, f"{APP_ID}.desktop;")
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
        logger.warning("Could not register Nox file associations: %s", exc)
    return False
