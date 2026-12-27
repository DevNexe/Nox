"""Generate an embedded CA bundle module for standalone builds."""

from __future__ import annotations

import base64
import sys
import textwrap
from pathlib import Path

TARGET = Path(__file__).with_name("_embedded_ca.py")


def main() -> int:
    if sys.argv[1:] == ["--clean"]:
        TARGET.unlink(missing_ok=True)
        return 0
    if sys.argv[1:]:
        raise SystemExit("usage: python -m nox.embed_ca_bundle [--clean]")

    import certifi

    encoded = textwrap.wrap(
        base64.b85encode(Path(certifi.where()).read_bytes()).decode("ascii"),
        100,
    )
    lines = [
        "from base64 import b85decode",
        "",
        "CA_BUNDLE = b85decode(",
        *(f"    {chunk.encode('ascii')!r}" for chunk in encoded),
        ")",
        "",
    ]
    TARGET.write_text("\n".join(lines), encoding="ascii")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
