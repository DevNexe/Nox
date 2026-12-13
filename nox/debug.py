from __future__ import annotations

import logging
import sys


CORE_LEVEL = 5
logging.addLevelName(CORE_LEVEL, "CORE")


def configure_debug(mode: str | None) -> None:
    if mode != "core":
        return

    root = logging.getLogger()
    root.setLevel(CORE_LEVEL)
    if any(getattr(handler, "_nox_core_handler", False) for handler in root.handlers):
        return

    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(CORE_LEVEL)
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        )
    )
    handler._nox_core_handler = True  # type: ignore[attr-defined]
    root.addHandler(handler)
