from __future__ import annotations

import ctypes
import io
import logging
import re
import sys
from pathlib import Path
from typing import Any

from .debug import CORE_LEVEL

_logger = logging.getLogger("nox.clib")

_C_TYPE_MAP: dict[str, Any] = {
    "void": None,
    "int": ctypes.c_int,
    "unsigned": ctypes.c_uint,
    "unsigned int": ctypes.c_uint,
    "long": ctypes.c_long,
    "unsigned long": ctypes.c_ulong,
    "long long": ctypes.c_longlong,
    "unsigned long long": ctypes.c_ulonglong,
    "int8_t": ctypes.c_int8,
    "uint8_t": ctypes.c_uint8,
    "int16_t": ctypes.c_int16,
    "uint16_t": ctypes.c_uint16,
    "int32_t": ctypes.c_int32,
    "uint32_t": ctypes.c_uint32,
    "int64_t": ctypes.c_int64,
    "uint64_t": ctypes.c_uint64,
    "intptr_t": ctypes.c_ssize_t,
    "uintptr_t": ctypes.c_size_t,
    "bool": ctypes.c_bool,
    "short": ctypes.c_short,
    "unsigned short": ctypes.c_ushort,
    "char": ctypes.c_char,
    "wchar_t": ctypes.c_wchar,
    "signed char": ctypes.c_byte,
    "unsigned char": ctypes.c_ubyte,
    "float": ctypes.c_float,
    "double": ctypes.c_double,
    "size_t": ctypes.c_size_t,
    "char*": ctypes.c_char_p,
    "const char*": ctypes.c_char_p,
    "void*": ctypes.c_void_p,
}


def _map_type(type_str: str) -> Any:
    raw = " ".join(type_str.replace("\t", " ").split())
    pointer_count = raw.count("*")
    base = raw.replace("*", "").strip()
    if base.startswith("const "):
        base = base[6:].strip()

    if base == "void" and pointer_count == 0:
        return None
    if base == "char" and pointer_count == 1:
        return ctypes.c_char_p
    if base == "char" and pointer_count == 2:
        return ctypes.POINTER(ctypes.c_char_p)
    if base == "void" and pointer_count >= 1:
        return ctypes.c_void_p

    ctype = _C_TYPE_MAP.get(base, ctypes.c_void_p)
    if ctype is None:
        ctype = ctypes.c_void_p
    for _ in range(pointer_count):
        ctype = ctypes.POINTER(ctype)
    return ctype


def _preprocess_header(header_path: str) -> str:
    try:
        import pcpp

        class _SilentPreprocessor(pcpp.Preprocessor):
            def on_error(self, file, line, msg):
                pass

        pp = _SilentPreprocessor()
        pp.line_directive = None
        with open(header_path, encoding="utf-8", errors="replace") as f:
            src = f.read()
        pp.parse(src, header_path)
        out = io.StringIO()
        pp.write(out)
        return out.getvalue()
    except ImportError:
        pass

    with open(header_path, encoding="utf-8", errors="replace") as f:
        src = f.read()
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.DOTALL)
    src = re.sub(r"//[^\n]*", "", src)
    src = re.sub(r"^\s*#[^\n]*", "", src, flags=re.MULTILINE)
    return src


_FUNC_RE = re.compile(
    r"""
    ([\w\s\*]+?)        
    \s+
    (\w+)               
    \s*\(\s*
    ((?:[^()]|\([^()]*\))*)
    \)\s*;
    """,
    re.VERBOSE | re.DOTALL,
)

_TYPEDEF_FUNC_RE = re.compile(
    r"""
    typedef\s+
    ([\w\s\*]+?)\s*     
    \(\s*\*\s*(\w+)\s*\)  
    \s*\(\s*([^)]*)\)\s*;
    """,
    re.VERBOSE | re.DOTALL,
)


def _parse_param_type(param: str) -> Any:
    param = param.strip()
    if not param or param == "void":
        return None
    if re.search(r"\(\s*\*\s*(?:\w+\s*)?\)", param):
        return ctypes.c_void_p
    param = re.sub(r"(?<=\*)[A-Za-z_]\w*\s*$", "", param).rstrip()
    param = re.sub(r"\s+[A-Za-z_]\w*\s*$", "", param).rstrip()
    if "[" in param and "]" in param:
        param = param[:param.index("[")].rstrip() + "*"
    return _map_type(param)


def _split_c_parameters(params_raw: str) -> list[str]:
    params: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(params_raw):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            params.append(params_raw[start:index].strip())
            start = index + 1
    tail = params_raw[start:].strip()
    if tail:
        params.append(tail)
    return params


def _parse_functions(header_content: str) -> dict[str, dict[str, Any]]:
    functions: dict[str, dict[str, Any]] = {}

    for m in _FUNC_RE.finditer(header_content):
        ret_raw = m.group(1).strip()
        name = m.group(2).strip()
        params_raw = m.group(3).strip()

        if ret_raw in {"typedef", "struct", "enum", "union"}:
            continue
        if name.startswith("_"):
            continue

        ret_type = _map_type(ret_raw)
        arg_types = []
        if params_raw and params_raw != "void":
            for p in _split_c_parameters(params_raw):
                pt = _parse_param_type(p)
                if pt is not None:
                    arg_types.append(pt)

        functions[name] = {"restype": ret_type, "argtypes": arg_types}

    return functions


class CLib:
    def __init__(self, lib: ctypes.CDLL, name: str) -> None:
        self._lib = lib
        self._name = name
        self._callbacks: set[CCallback] = set()

    def get(self, attr: str) -> Any:
        try:
            fn = getattr(self._lib, attr)
        except AttributeError as exc:
            message = f"C library '{self._name}' has no symbol '{attr}'"
            if _logger.isEnabledFor(CORE_LEVEL):
                raise RuntimeError(message) from exc
            raise RuntimeError(message) from None

        def wrapper(*args):
            converted = []
            for arg in args:
                if isinstance(arg, str):
                    converted.append(arg.encode("utf-8"))
                else:
                    converted.append(arg)
            result = fn(*converted)
            if isinstance(result, bytes):
                return result.decode("utf-8")
            return result

        return wrapper

    def __getattr__(self, attr: str) -> Any:
        if attr.startswith("_"):
            raise AttributeError(attr)
        return self.get(attr)

    def retain(self, callback: CCallback) -> CCallback:
        if not isinstance(callback, CCallback):
            raise TypeError("retain expects a clib callback")
        callback._ensure_open()
        self._callbacks.add(callback)
        return callback

    def release(self, callback: CCallback) -> None:
        if callback in self._callbacks:
            self._callbacks.remove(callback)
            callback.close()

    def __repr__(self) -> str:
        return f"<CLib '{self._name}'>"


def _find_lib(base_path: str) -> str:
    p = Path(base_path)
    if p.exists():
        return str(p)

    if sys.platform == "win32":
        exts = [".dll"]
    elif sys.platform == "darwin":
        exts = [".dylib", ".so"]
    else:
        exts = [".so", ".so.0"]

    for ext in exts:
        candidate = p.with_suffix(ext)
        if candidate.exists():
            return str(candidate)

    if sys.platform != "win32":
        parent = p.parent
        for ext in exts:
            candidate = parent / f"lib{p.name}{ext}"
            if candidate.exists():
                return str(candidate)

    if sys.platform == "win32":
        if p.suffix:
            return p.name
        return f"{p.name}.dll"
    if sys.platform == "darwin":
        if p.suffix:
            return p.name
        return f"lib{p.name}.dylib"
    if p.suffix:
        return p.name
    return f"lib{p.name}.so"


def _uint_ref(value: int = 0) -> Any:
    return ctypes.c_uint(int(value))


def _int_ref(value: int = 0) -> Any:
    return ctypes.c_int(int(value))


def _float_ref(value: float = 0.0) -> Any:
    return ctypes.c_float(float(value))


def _double_ref(value: float = 0.0) -> Any:
    return ctypes.c_double(float(value))


def _pointer(value: Any) -> Any:
    if isinstance(value, CBuffer):
        return ctypes.cast(value._as_parameter_, ctypes.POINTER(ctypes.c_ubyte))
    return ctypes.pointer(value)


def _ref(value: Any, ctype: Any) -> Any:
    return ctype(value)


def _cast(value: Any, ctype: Any) -> Any:
    return ctypes.cast(value, ctype)


def _deref(value: Any) -> Any:
    if value is None:
        raise ValueError("Cannot dereference a null pointer")
    if hasattr(value, "contents"):
        return value.contents.value
    if hasattr(value, "value"):
        return value.value
    raise TypeError("deref expects a C reference or pointer")


def _set_ref(ref: Any, value: Any) -> None:
    target = ref.contents if hasattr(ref, "contents") else ref
    if not hasattr(target, "value"):
        raise TypeError("set_ref expects a C reference or pointer")
    target.value = value


class CBuffer:
    """Owned mutable memory for native calls."""

    def __init__(self, size_or_data: Any) -> None:
        if isinstance(size_or_data, int):
            if size_or_data < 0:
                raise ValueError("buffer size cannot be negative")
            self.size = size_or_data
            initial = b""
        else:
            initial = bytes(size_or_data)
            self.size = len(initial)
        self._storage = ctypes.create_string_buffer(max(self.size, 1))
        self.closed = False
        if initial:
            ctypes.memmove(self.address, initial, len(initial))

    @property
    def address(self) -> int:
        self._ensure_open()
        return ctypes.addressof(self._storage)

    @property
    def _as_parameter_(self) -> Any:
        self._ensure_open()
        return ctypes.c_void_p(ctypes.addressof(self._storage))

    def __len__(self) -> int:
        return self.size

    def _ensure_open(self) -> None:
        if self.closed or self._storage is None:
            raise ValueError("buffer is closed")

    def read(self, size: int | None = None, offset: int = 0) -> bytes:
        self._ensure_open()
        count = self.size - offset if size is None else int(size)
        if offset < 0 or count < 0 or offset + count > self.size:
            raise ValueError("buffer read is outside its bounds")
        return ctypes.string_at(self.address + offset, count)

    def write(self, data: Any, offset: int = 0) -> int:
        self._ensure_open()
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        if offset < 0 or offset + len(raw) > self.size:
            raise ValueError("buffer write is outside its bounds")
        if raw:
            ctypes.memmove(self.address + offset, raw, len(raw))
        return len(raw)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._storage = None

    def __enter__(self) -> CBuffer:
        self._ensure_open()
        return self

    def __exit__(self, _error_type, _error, _traceback) -> bool:
        self.close()
        return False


class CHandle:
    """A native handle with an explicit, idempotent destructor."""

    def __init__(self, value: Any, destructor: Any, owner: Any = None) -> None:
        if isinstance(value, ctypes.c_void_p):
            is_null = value.value is None or value.value == 0
        else:
            is_null = value is None or value == 0
        if is_null:
            raise ValueError("handle cannot be null")
        if not callable(destructor):
            raise TypeError("handle destructor must be callable")
        self._value = value
        self._destructor = destructor
        self._owner = owner
        self.closed = False

    @property
    def value(self) -> Any:
        if self.closed:
            raise ValueError("handle is closed")
        return self._value

    @property
    def _as_parameter_(self) -> Any:
        return self.value

    def close(self) -> None:
        if not self.closed:
            value = self._value
            self._value = None
            self.closed = True
            destructor = self._destructor
            try:
                destructor(value)
            finally:
                self._destructor = None
                self._owner = None

    def __enter__(self) -> CHandle:
        if self.closed:
            raise ValueError("handle is closed")
        return self

    def __exit__(self, _error_type, _error, _traceback) -> bool:
        self.close()
        return False


class CCallback:
    """A C-callable function pointer that owns its callback trampoline."""

    def __init__(
        self,
        function: Any,
        restype: Any = None,
        argtypes: list[Any] | tuple[Any, ...] | None = None,
        owner: Any = None,
    ) -> None:
        if not callable(function):
            raise TypeError("callback expects a callable")
        self._function = function
        self._owner = owner
        self._last_error: BaseException | None = None
        self._closed = False
        signature = tuple(argtypes or ())
        factory = ctypes.WINFUNCTYPE if sys.platform == "win32" else ctypes.CFUNCTYPE

        def dispatch(*args: Any) -> Any:
            try:
                return function(*args)
            except BaseException as exc:  # callback exceptions cannot cross a C ABI
                self._last_error = exc
                return None if restype is None else 0

        self._native = factory(restype, *signature)(dispatch)

    @property
    def address(self) -> int:
        self._ensure_open()
        return ctypes.cast(self._native, ctypes.c_void_p).value

    @property
    def _as_parameter_(self) -> Any:
        self._ensure_open()
        return ctypes.cast(self._native, ctypes.c_void_p)

    @property
    def last_error(self) -> BaseException | None:
        return self._last_error

    def __call__(self, *args: Any) -> Any:
        self._ensure_open()
        return self._native(*args)

    def raise_error(self) -> None:
        if self._last_error is not None:
            error = self._last_error
            self._last_error = None
            raise error

    def _ensure_open(self) -> None:
        if self._closed or self._native is None:
            raise ValueError("callback is closed")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._native = None
        self._function = None
        self._owner = None

    def __enter__(self) -> CCallback:
        self._ensure_open()
        return self

    def __exit__(self, _error_type, _error, _traceback) -> bool:
        self.close()
        return False


def _buffer(size_or_data: Any) -> CBuffer:
    return CBuffer(size_or_data)


def _bytes_buffer(data: Any) -> CBuffer:
    return CBuffer(data)


def _handle(value: Any, destructor: Any, owner: Any = None) -> CHandle:
    return CHandle(value, destructor, owner)


def _callback(
    function: Any,
    restype: Any = None,
    argtypes: list[Any] | tuple[Any, ...] | None = None,
    owner: Any = None,
) -> CCallback:
    return CCallback(function, restype, argtypes, owner)


def callback(
    function: Any,
    restype: Any = None,
    argtypes: list[Any] | tuple[Any, ...] | None = None,
    owner: Any = None,
) -> CCallback:
    return CCallback(function, restype, argtypes, owner)


def _copy_bytes(pointer: Any, size: Any) -> bytes:
    count = int(size)
    if count < 0:
        raise ValueError("byte count cannot be negative")
    if count and not pointer:
        raise ValueError("cannot read bytes from a null pointer")
    if isinstance(pointer, CBuffer):
        return pointer.read(count)
    return ctypes.string_at(pointer, count)


def _address(value: Any) -> int:
    if value is None:
        return 0
    return ctypes.cast(value, ctypes.c_void_p).value or 0


def _float_array(values: Any) -> Any:
    items = [float(v) for v in values]
    arr_t = ctypes.c_float * len(items)
    return arr_t(*items)


def _int_array(values: Any) -> Any:
    items = [int(v) for v in values]
    arr_t = ctypes.c_int * len(items)
    return arr_t(*items)


def _uint_array(values: Any) -> Any:
    items = [int(v) for v in values]
    arr_t = ctypes.c_uint * len(items)
    return arr_t(*items)


def _byte_array(values: Any) -> Any:
    items = [int(v) & 0xFF for v in values]
    arr_t = ctypes.c_ubyte * len(items)
    return arr_t(*items)


def _c_string(value: Any) -> Any:
    return ctypes.c_char_p(str(value).encode("utf-8"))


def _c_string_array(values: Any) -> Any:
    if isinstance(values, str):
        values = [values]
    items = [str(v).encode("utf-8") for v in values]
    arr_t = ctypes.c_char_p * len(items)
    return arr_t(*items)


def _string_buffer(size: Any) -> Any:
    n = max(int(size), 1)
    return ctypes.create_string_buffer(n)


def _buffer_text(buf: Any) -> str:
    raw = buf.read() if isinstance(buf, CBuffer) else bytes(buf)
    end = raw.find(b"\x00")
    if end >= 0:
        raw = raw[:end]
    return raw.decode("utf-8", errors="replace")


def _make_func(addr: Any, restype: Any = None, argtypes: Any = None) -> Any:
    if addr is None:
        raise RuntimeError("make_func expects non-null address")
    if isinstance(addr, ctypes.c_void_p):
        addr = addr.value
    if not addr:
        raise RuntimeError("make_func expects non-zero address")
    if argtypes is None:
        argtypes = []
    if sys.platform == "win32":
        fn_type = ctypes.WINFUNCTYPE(restype, *argtypes)
    else:
        fn_type = ctypes.CFUNCTYPE(restype, *argtypes)
    return fn_type(int(addr))


def load(path: str, base_dir: str | None = None) -> CLib:
    p = Path(path)
    if not p.is_absolute():
        if base_dir:
            p = Path(base_dir) / p
        else:
            p = Path.cwd() / p

    if p.suffix == ".h":
        header_content = _preprocess_header(str(p))
        functions = _parse_functions(header_content)
        lib_path = _find_lib(str(p.with_suffix("")))
        lib = ctypes.CDLL(lib_path)
        for name, sig in functions.items():
            try:
                fn = getattr(lib, name)
                fn.restype = sig["restype"]
                if sig["argtypes"]:
                    fn.argtypes = sig["argtypes"]
            except AttributeError:
                pass
        return CLib(lib, p.stem)
    else:
        lib_path = _find_lib(str(p))
        lib = ctypes.CDLL(lib_path)
        return CLib(lib, p.stem)


def call(clib: Any, func_name: str, *args: Any) -> Any:
    if not isinstance(clib, CLib):
        raise TypeError("clib.call expects a CLib object as first argument")
    fn = clib.get(func_name)
    return fn(*args)


def _make_module_values() -> dict[str, Any]:
    return {
        "load": load,
        "call": call,
        "callback": _callback,
        "buffer": _buffer,
        "bytes_buffer": _bytes_buffer,
        "handle": _handle,
        "copy_bytes": _copy_bytes,
        "address": _address,
        "uint_ref": _uint_ref,
        "int_ref": _int_ref,
        "float_ref": _float_ref,
        "double_ref": _double_ref,
        "pointer": _pointer,
        "ref": _ref,
        "cast": _cast,
        "deref": _deref,
        "set_ref": _set_ref,
        "float_array": _float_array,
        "int_array": _int_array,
        "uint_array": _uint_array,
        "byte_array": _byte_array,
        "c_string": _c_string,
        "c_string_array": _c_string_array,
        "string_buffer": _string_buffer,
        "buffer_text": _buffer_text,
        "make_func": _make_func,
        "c_int": ctypes.c_int,
        "c_uint": ctypes.c_uint,
        "c_ubyte": ctypes.c_ubyte,
        "c_byte": ctypes.c_byte,
        "c_char": ctypes.c_char,
        "c_short": ctypes.c_short,
        "c_ushort": ctypes.c_ushort,
        "c_longlong": ctypes.c_longlong,
        "c_ulong": ctypes.c_ulong,
        "c_ulonglong": ctypes.c_ulonglong,
        "c_bool": ctypes.c_bool,
        "c_wchar": ctypes.c_wchar,
        "c_wchar_p": ctypes.c_wchar_p,
        "c_int8": ctypes.c_int8,
        "c_uint8": ctypes.c_uint8,
        "c_int16": ctypes.c_int16,
        "c_uint16": ctypes.c_uint16,
        "c_int32": ctypes.c_int32,
        "c_uint32": ctypes.c_uint32,
        "c_int64": ctypes.c_int64,
        "c_uint64": ctypes.c_uint64,
        "c_float": ctypes.c_float,
        "c_double": ctypes.c_double,
        "c_char_p": ctypes.c_char_p,
        "c_void_p": ctypes.c_void_p,
        "c_long": ctypes.c_long,
        "c_size_t": ctypes.c_size_t,
        "c_ssize_t": ctypes.c_ssize_t,
    }
