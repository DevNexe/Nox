"""TLS trust bundle management for Nox network requests."""

from __future__ import annotations

import logging
import os
import ssl
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from ._embedded_ca import CA_BUNDLE as _EMBEDDED_CA_BUNDLE
except ModuleNotFoundError as exc:
    if exc.name != f"{__package__}._embedded_ca":
        raise
    _EMBEDDED_CA_BUNDLE = None

_logger = logging.getLogger("nox.tls")
CA_BUNDLE_URL = (
    "https://raw.githubusercontent.com/certifi/python-certifi/master/certifi/cacert.pem"
)
CA_BUNDLE_HOST = "raw.githubusercontent.com"
MAX_CA_BUNDLE_SIZE = 8 * 1024 * 1024


def _app_data_dir() -> Path:
    from .file_associations import _app_data_dir as app_data_dir

    return app_data_dir()


def _bundle_path() -> Path:
    return _app_data_dir() / "certificates" / "cacert.pem"


def _validate_bundle(data: bytes) -> None:
    if not data or len(data) > MAX_CA_BUNDLE_SIZE:
        raise ValueError("Invalid CA bundle size")
    try:
        pem = data.decode("ascii")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=pem)
    except (UnicodeDecodeError, ssl.SSLError) as exc:
        raise ValueError("Downloaded CA bundle is invalid") from exc


def _write_bundle(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, staged_name = tempfile.mkstemp(prefix=".cacert-", dir=path.parent)
    staged_path = Path(staged_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(staged_path, path)
    except OSError:
        staged_path.unlink(missing_ok=True)
        raise


def ca_bundle_path() -> Path:
    path = _bundle_path()
    if path.is_file():
        try:
            _validate_bundle(path.read_bytes())
            return path
        except (OSError, ValueError) as exc:
            _logger.warning("Stored CA bundle is invalid; restoring bundled roots: %s", exc)

    data = _bundled_ca_data()
    _validate_bundle(data)
    _write_bundle(path, data)
    return path


def _bundled_ca_data() -> bytes:
    if _EMBEDDED_CA_BUNDLE is not None:
        return _EMBEDDED_CA_BUNDLE
    import certifi

    return Path(certifi.where()).read_bytes()


def create_ssl_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    context.load_verify_locations(cafile=str(ca_bundle_path()))
    return context


def update_ca_bundle() -> Path:
    path = ca_bundle_path()
    request = urllib.request.Request(
        CA_BUNDLE_URL, headers={"User-Agent": "Nox certificate updater"}
    )
    with urllib.request.urlopen(
        request, timeout=30, context=create_ssl_context()
    ) as response:
        final_url = urllib.parse.urlsplit(response.geturl())
        if final_url.scheme != "https" or final_url.hostname != CA_BUNDLE_HOST:
            raise ValueError("Unexpected CA bundle download URL")
        data = response.read(MAX_CA_BUNDLE_SIZE + 1)

    _validate_bundle(data)
    _write_bundle(path, data)
    return path
