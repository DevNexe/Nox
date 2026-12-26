from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

F = TypeVar("F", bound=Callable[..., Any])


def _identity(func: F) -> F:
    return func


try:
    from numba import njit

    def jit(func: F) -> F:
        return njit(cache=True)(func)

    NUMBA_AVAILABLE = True
except Exception:  # noqa: BLE001 - optional JIT import falls back to Python
    jit = _identity
    NUMBA_AVAILABLE = False
