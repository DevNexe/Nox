"""Update the standalone runtime from the project's GitHub releases."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

from . import __version__
from .file_associations import _standalone_executable
from .tls import create_ssl_context

RELEASES_URL = "https://github.com/devnexe/nox/releases"
MAX_ARCHIVE = 256 * 1024 * 1024
MAX_EXECUTABLE = 512 * 1024 * 1024
_TAG = re.compile(r"v?(\d+(?:\.\d+)*)(?:[- .]?(alpha|beta|rc)[. -]?(\d*))?", re.IGNORECASE)


def release_version(value: str) -> tuple[tuple[int, ...], int, int] | None:
    match = _TAG.fullmatch(value.strip())
    if not match:
        return None
    numbers = [int(part) for part in match[1].split(".")]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    stage = {"alpha": 0, "beta": 1, "rc": 2, None: 3}[match[2].lower() if match[2] else None]
    return tuple(numbers), stage, int(match[3] or 0)


def _request(url: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers={
        "User-Agent": f"Nox/{__version__}",
    })


def find_release(include_prerelease: bool = False) -> dict | None:
    current = release_version(__version__)
    if current is None:
        raise ValueError("Cannot compare the current Nox version")
    prefix = "/devnexe/nox/releases/tag/"
    if include_prerelease:
        class ReleaseLinks(HTMLParser):
            def __init__(self):
                super().__init__()
                self.tags: set[str] = set()

            def handle_starttag(self, tag, attrs):
                href = dict(attrs).get("href") or ""
                if tag == "a" and href.startswith(prefix):
                    self.tags.add(unquote(href[len(prefix):].split("?")[0]))

        with urllib.request.urlopen(
            _request(RELEASES_URL), timeout=20, context=create_ssl_context()
        ) as response:
            page = response.read().decode("utf-8")
        links = ReleaseLinks()
        links.feed(page)
        tags = links.tags
    else:
        with urllib.request.urlopen(
            _request(RELEASES_URL + "/latest"),
            timeout=20,
            context=create_ssl_context(),
        ) as response:
            path = urlsplit(response.geturl()).path
        if not path.startswith(prefix):
            raise ValueError("GitHub did not return a Nox release")
        tags = {unquote(path[len(prefix):])}
    candidates = [(version, tag) for tag in tags
                  if (version := release_version(tag)) is not None and version > current]
    if not candidates:
        return None
    _, tag = max(candidates)
    base = RELEASES_URL + "/download/" + quote(tag, safe="") + "/"
    return {"tag_name": tag, "assets": [
        {"name": name, "browser_download_url": base + name}
        for name in ("nox_windows.zip", "nox_linux.tar.gz")
    ]}


def _asset(release: dict) -> dict:
    if os.name == "nt":
        name = "nox_windows.zip"
    elif sys.platform.startswith("linux"):
        name = "nox_linux.tar.gz"
    else:
        raise ValueError("Standalone updates are supported on Windows and Linux")
    for asset in release.get("assets", []):
        if asset.get("name") == name:
            return asset
    raise ValueError(f"Release has no {name} asset")


def _stage_update(release: dict, target: Path) -> Path:
    asset = _asset(release)
    url = asset.get("browser_download_url", "")
    if not url.startswith("https://github.com/devnexe/nox/releases/download/"):
        raise ValueError("Unexpected release download URL")
    digest = hashlib.sha256()
    with tempfile.TemporaryFile() as archive:
        with urllib.request.urlopen(
            _request(url), timeout=60, context=create_ssl_context()
        ) as response:
            if not response.geturl().startswith("https://"):
                raise ValueError("Release download did not use HTTPS")
            total = 0
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_ARCHIVE:
                    raise ValueError("Release archive is too large")
                digest.update(chunk)
                archive.write(chunk)
        expected = asset.get("digest")
        if expected and expected != "sha256:" + digest.hexdigest():
            raise ValueError("Release archive checksum does not match")
        archive.seek(0)
        filename = "nox.exe" if os.name == "nt" else "nox"
        if os.name == "nt":
            with zipfile.ZipFile(archive) as bundle:
                members = [m for m in bundle.infolist() if PurePosixPath(m.filename).name == filename and not m.is_dir()]
                if len(members) != 1 or members[0].file_size > MAX_EXECUTABLE:
                    raise ValueError("Release must contain one Nox executable")
                with bundle.open(members[0]) as executable:
                    data = executable.read(MAX_EXECUTABLE + 1)
        else:
            with tarfile.open(fileobj=archive, mode="r:gz") as bundle:
                members = [m for m in bundle.getmembers() if PurePosixPath(m.name).name == filename and m.isfile()]
                if len(members) != 1 or members[0].size > MAX_EXECUTABLE:
                    raise ValueError("Release must contain one Nox executable")
                executable = bundle.extractfile(members[0])
                if executable is None:
                    raise ValueError("Cannot read Nox executable")
                with executable:
                    data = executable.read(MAX_EXECUTABLE + 1)
        if not data or len(data) > MAX_EXECUTABLE:
            raise ValueError("Invalid Nox executable size")
    fd, name = tempfile.mkstemp(prefix=".nox-update-", dir=target.parent)
    stage = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        stage.chmod(target.stat().st_mode)
    except OSError:
        stage.unlink(missing_ok=True)
        raise
    return stage


def _windows_after_exit(target: Path, stage: Path | None) -> None:
    # A running Windows executable cannot be replaced or deleted. A short-lived
    # PowerShell process retries after the runtime and its onefile launcher exit.
    script = """$ErrorActionPreference = 'Stop'
try {
    Wait-Process -Id ([int]$env:NOX_UPDATE_PID) -ErrorAction SilentlyContinue
    for ($i = 0; $i -lt 120; $i++) {
        try {
            if ($env:NOX_UPDATE_STAGE) {
                $backup = $env:NOX_UPDATE_STAGE + '.bak'
                [System.IO.File]::Replace($env:NOX_UPDATE_STAGE, $env:NOX_UPDATE_TARGET, $backup)
                Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
            } else {
                [System.IO.File]::Delete($env:NOX_UPDATE_TARGET)
            }
            exit 0
        } catch { Start-Sleep -Milliseconds 500 }
    }
    [System.IO.File]::WriteAllText($env:NOX_UPDATE_TARGET + '.nox-operation-failed', 'Nox update or removal failed. Check file permissions.')
    exit 1
} catch { exit 1 }
"""
    env = {**os.environ, "NOX_UPDATE_PID": str(os.getpid()),
           "NOX_UPDATE_TARGET": str(target), "NOX_UPDATE_STAGE": str(stage) if stage else ""}
    subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env=env, creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True,
    )


def apply_release(release: dict) -> None:
    target = _standalone_executable()
    if target is None:
        raise ValueError("Self-update requires a standalone Nox executable")
    stage = _stage_update(release, target)
    try:
        if os.name == "nt":
            _windows_after_exit(target, stage)
        else:
            os.replace(stage, target)
    except OSError:
        stage.unlink(missing_ok=True)
        raise
