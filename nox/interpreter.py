from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import http.cookiejar
from collections.abc import Callable
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .constants import LIBRARY_METADATA_FILENAME, MODULE_INIT_FILENAME, MODULE_SCOPE
from .ast_nodes import (
    Assert,
    Assign,
    AssignAttr,
    AssignIndex,
    AssignUnpack,
    Await,
    Binary,
    Break,
    Call,
    ClassDef,
    CompareChain,
    CompoundAssign,
    Comprehension,
    ConstDef,
    Continue,
    Define,
    DictLiteral,
    EnumDef,
    Expr,
    ExprStmt,
    For,
    FString,
    GetAttr,
    If,
    ImportFrom,
    ImportModule,
    Index,
    Lambda,
    ListLiteral,
    Literal,
    Match,
    NamedExpr,
    Param,
    Pass,
    Print,
    Program,
    Raise,
    RepeatTimes,
    Return,
    ScopeDecl,
    SetLiteral,
    Slice,
    Stmt,
    StructDef,
    StructInit,
    Ternary,
    TraitDef,
    Try,
    TupleLiteral,
    Unary,
    Var,
    While,
    With,
    YieldStmt,
)
from .bytecode import (
    BytecodeCompiler,
    BytecodeFunction,
    UnsupportedBytecodeError,
    VirtualMachine,
)
from .debug import CORE_LEVEL
from .errors import (
    NoxFileNotFoundError,
    NoxImportError,
    NoxIndexError,
    NoxNameError,
    NoxRuntimeError,
    NoxSyntaxError,
    NoxTypeError,
    NoxZeroDivisionError,
    StackFrame,
)
from .jit import NUMBA_AVAILABLE, jit  # noqa: F401 - public compatibility export
from .tls import create_ssl_context

_vm_logger = logging.getLogger("nox.vm")


def _walk_stmt(node: Any):
    yield node
    if is_dataclass(node):
        for field_info in fields(node):
            value = getattr(node, field_info.name)
            if isinstance(value, list):
                for child in value:
                    if is_dataclass(child):
                        yield from _walk_stmt(child)
                    elif isinstance(child, tuple):
                        for part in child:
                            if is_dataclass(part):
                                yield from _walk_stmt(part)
            elif is_dataclass(value):
                yield from _walk_stmt(value)


@jit
def _add_num(a: float, b: float) -> float:
    return a + b


@jit
def _sub_num(a: float, b: float) -> float:
    return a - b


@jit
def _mul_num(a: float, b: float) -> float:
    return a * b


@jit
def _div_num(a: float, b: float) -> float:
    return a / b


@jit
def _lt_num(a: float, b: float) -> bool:
    return a < b


@jit
def _lte_num(a: float, b: float) -> bool:
    return a <= b


@jit
def _gt_num(a: float, b: float) -> bool:
    return a > b


@jit
def _gte_num(a: float, b: float) -> bool:
    return a >= b


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _get_libraries_root():
    exe = Path(sys.argv[0]).resolve()
    if exe.suffix in (".exe",) or (not exe.suffix and exe.stat().st_mode & 0o111):
        path = exe.parent / "Libraries"
    else:
        path = Path(__file__).resolve().parent.parent / "Libraries"
    return path


def _read_simple_config(path: Path) -> dict[str, str]:
    def _strip_inline_comment(text: str) -> str:
        in_single = False
        in_double = False
        escaped = False
        for idx, ch in enumerate(text):
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if ch == "'" and not in_double:
                in_single = not in_single
                continue
            if ch == '"' and not in_single:
                in_double = not in_double
                continue
            if ch == "#" and not in_single and not in_double:
                return text[:idx].rstrip()
        return text.rstrip()

    data: dict[str, str] = {}
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = _strip_inline_comment(raw).strip()
            if not line or line.startswith(("#", ";")):
                continue
            if "=" in line:
                key, value = line.split("=", 1)
            elif ":" in line:
                key, value = line.split(":", 1)
            else:
                continue
            data[key.strip().lower()] = value.strip().strip("'\"")
    except OSError:
        pass
    return data


@dataclass
class Environment:
    values: dict[str, Any]
    parent: Environment | None = None
    global_names: set[str] | None = None
    nonlocal_names: set[str] | None = None

    def get(self, name: str) -> Any:
        if name in (self.global_names or set()):
            root = self
            while root.parent is not None:
                root = root.parent
            if name in root.values:
                return root.values[name]
        if name in (self.nonlocal_names or set()):
            scope = self.parent
            while scope is not None:
                if name in scope.values:
                    return scope.values[name]
                scope = scope.parent
        if name in self.values:
            return self.values[name]
        if self.parent is not None:
            return self.parent.get(name)
        raise NameError(f"Undefined variable '{name}'")

    def set(self, name: str, value: Any) -> None:
        if name in (self.global_names or set()):
            root = self
            while root.parent is not None:
                root = root.parent
            root.values[name] = value
            return
        if name in (self.nonlocal_names or set()):
            scope = self.parent
            while scope is not None:
                if name in scope.values:
                    scope.values[name] = value
                    return
                scope = scope.parent
        self.values[name] = value


@dataclass
class Function:
    name: str
    params: list[Param]
    body: list[Stmt]
    closure: Environment
    is_async: bool = False
    file: str | None = None
    line: int | None = None
    column: int | None = None
    owner_class: Class | None = None

    def call(
        self,
        interpreter: Interpreter,
        args: list[Any],
        kwargs: dict[str, Any] | None = None,
    ) -> Any:
        local = Environment(values={}, parent=self.closure)
        bound = interpreter._bind_args(self.params, args, local, kwargs or {})
        for name, value in bound.items():
            local.set(name, value)
        is_generator = any(
            isinstance(node, YieldStmt)
            for stmt in self.body
            for node in _walk_stmt(stmt)
        )
        if is_generator:
            previous = interpreter._yield_collector
            collector: list[Any] = []
            interpreter._yield_collector = collector
            try:
                interpreter._exec_function_body(self.body, local)
            finally:
                interpreter._yield_collector = previous
            return iter(collector)
        result = interpreter._exec_function_body(self.body, local)
        if self.is_async:
            return AsyncResult(result)
        return result


@dataclass
class Class:
    name: str
    methods: dict[str, Function]
    parent: Class | None = None
    parents: list[Class] | None = None
    traits: list[str] | None = None
    exception_base: type[BaseException] | None = None

    def call(
        self,
        interpreter: Interpreter,
        args: list[Any],
        kwargs: dict[str, Any] | None = None,
    ) -> Any:
        instance = Instance(self)
        init = self.get_method("__init__") or self.get_method("init")
        if init is not None:
            bound = BoundMethod(init, instance)
            bound.call(interpreter, args, kwargs)
        elif args or kwargs:
            if self.exception_base is None:
                raise RuntimeError(f"Class '{self.name}' does not take arguments")
            instance.fields["message"] = str(args[0]) if args else ""
            instance.fields["args"] = tuple(args)
        if self.exception_base is not None:
            if "message" not in instance.fields:
                instance.fields["message"] = str(args[0]) if args else ""
            if "args" not in instance.fields:
                instance.fields["args"] = tuple(args)
            return NoxRaisedException(self, instance, self.exception_base)
        return instance

    def get_method(self, name: str) -> Function | None:
        if name in self.methods:
            return self.methods[name]
        parents = self.parents or ([self.parent] if self.parent is not None else [])
        for parent in parents:
            method = parent.get_method(name)
            if method is not None:
                return method
        return None

    def is_subclass_of(self, target: Class) -> bool:
        if self is target:
            return True
        return any(parent.is_subclass_of(target) for parent in self.parents or [])


@dataclass
class Instance:
    klass: Class
    fields: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.fields is None:
            self.fields = {}

    def get(self, name: str) -> Any:
        if name in self.fields:
            return self.fields[name]
        method = self.klass.get_method(name)
        if method is not None:
            return BoundMethod(method, self)
        raise RuntimeError(f"Undefined property '{name}'")

    def set(self, name: str, value: Any) -> None:
        self.fields[name] = value


class NoxRaisedException(Exception):
    def __init__(
        self, klass: Class, instance: Instance, native_base: type[BaseException]
    ) -> None:
        self.klass = klass
        self.instance = instance
        self.native_base = native_base
        self.display_name = klass.name
        self.message = str(instance.fields.get("message", ""))
        self.args = (self.message,)
        super().__init__(self.message)

    def __str__(self) -> str:
        return self.message


@dataclass
class BoundMethod:
    function: Function
    instance: Instance

    def call(
        self,
        interpreter: Interpreter,
        args: list[Any],
        kwargs: dict[str, Any] | None = None,
    ) -> Any:
        return interpreter._call_function(
            self.function,
            [self.instance] + args,
            self.function,
            kwargs,
            method_owner=self.function.owner_class,
        )


@dataclass
class ParentProxy:
    instance: Instance
    parent: Class

    def get(self, name: str) -> Any:
        method = self.parent.get_method(name)
        if method is None:
            raise RuntimeError(f"Parent has no method '{name}'")
        return BoundMethod(method, self.instance)


@dataclass
class Trait:
    name: str
    methods: list[str]


@dataclass
class AsyncResult:
    value: Any


class Task:
    def __init__(self, worker: Callable[[], Any]) -> None:
        self._done = threading.Event()
        self._result: Any = None
        self._error: BaseException | None = None

        def _run() -> None:
            try:
                self._result = worker()
            except BaseException as exc:  # noqa: BLE001 - runtime boundary preserves failures for the caller
                self._error = exc
            finally:
                self._done.set()

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()

    def done(self) -> bool:
        return self._done.is_set()

    def result(self, timeout_ms: int | None = None) -> Any:
        timeout = None if timeout_ms is None else timeout_ms / 1000.0
        finished = self._done.wait(timeout)
        if not finished:
            raise RuntimeError("Task timeout")
        if self._error is not None:
            raise self._error
        return self._result


class ThreadWrapper:
    def __init__(self, target: Callable[..., Any], *args: Any) -> None:
        if not callable(target):
            raise TypeError("Thread target must be callable")
        self._target = lambda: target(*args)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._started = False
        self._result: Any = None
        self._error: BaseException | None = None

    def _run(self) -> None:
        try:
            self._result = self._target()
        except BaseException as exc:  # noqa: BLE001 - runtime boundary preserves failures for the caller
            self._error = exc

    def start(self) -> None:
        if self._started:
            raise RuntimeError("Thread already started")
        self._thread.start()
        self._started = True

    def join(self, timeout_ms: int | None = None) -> Any:
        timeout = None if timeout_ms is None else timeout_ms / 1000.0
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise RuntimeError("Thread join timeout")
        if self._error is not None:
            raise self._error
        return self._result

    def is_alive(self) -> bool:
        return self._thread.is_alive()


class LockWrapper:
    def __init__(self) -> None:
        self._lock = threading.Lock()

    def acquire(self, blocking: bool = True, timeout_ms: int | None = None) -> bool:
        if timeout_ms is not None:
            timeout = timeout_ms / 1000.0
            return self._lock.acquire(blocking, timeout)
        return self._lock.acquire(blocking)

    def release(self) -> None:
        self._lock.release()


@dataclass
class StructType:
    name: str
    fields: list[str]

    def call(self, _interpreter: Interpreter, args: list[Any]) -> Any:
        if args:
            raise RuntimeError("Struct constructor does not take positional args")
        return StructInstance(self)


@dataclass
class StructInstance:
    struct: StructType
    fields: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.fields is None:
            self.fields = {name: None for name in self.struct.fields}

    def get(self, name: str) -> Any:
        if name in self.fields:
            return self.fields[name]
        raise RuntimeError(f"Undefined field '{name}'")

    def set(self, name: str, value: Any) -> None:
        if name not in self.fields:
            raise RuntimeError(f"Unknown field '{name}'")
        self.fields[name] = value


@dataclass
class Module:
    name: str
    values: dict[str, Any]

    def get(self, name: str) -> Any:
        if name in self.values:
            return self.values[name]
        raise RuntimeError(f"Undefined module attribute '{name}'")


def _module(name: str, values: dict[str, Any]) -> Module:
    return Module(name, values)


@dataclass
class RequestsResponse:
    status_code: int
    text: str
    headers: dict[str, str]
    url: str
    content: bytes
    reason: str = ""
    history: list[Any] | None = None

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 400

    @property
    def status(self) -> int:
        return self.status_code

    def json(self) -> Any:
        return json.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self.reason}")


class RequestsSession:
    def __init__(self, interpreter: Any) -> None:
        self.interpreter = interpreter
        self.headers: dict[str, str] = {"User-Agent": "NoxRequests/0.1"}
        self.cookies = http.cookiejar.CookieJar()
        self.closed = False

    def request(self, method: Any, url: Any, **kwargs: Any) -> RequestsResponse:
        if self.closed:
            raise RuntimeError("Session is closed")
        return self.interpreter._requests_request(method, url, _session=self, **kwargs)

    def get(self, url: Any, **kwargs: Any) -> RequestsResponse:
        return self.request("GET", url, **kwargs)

    def post(self, url: Any, **kwargs: Any) -> RequestsResponse:
        return self.request("POST", url, **kwargs)

    def put(self, url: Any, **kwargs: Any) -> RequestsResponse:
        return self.request("PUT", url, **kwargs)

    def patch(self, url: Any, **kwargs: Any) -> RequestsResponse:
        return self.request("PATCH", url, **kwargs)

    def delete(self, url: Any, **kwargs: Any) -> RequestsResponse:
        return self.request("DELETE", url, **kwargs)

    def head(self, url: Any, **kwargs: Any) -> RequestsResponse:
        return self.request("HEAD", url, **kwargs)

    def options(self, url: Any, **kwargs: Any) -> RequestsResponse:
        return self.request("OPTIONS", url, **kwargs)

    def close(self) -> None:
        self.closed = True


class ReturnSignal(Exception):
    def __init__(self, value: Any) -> None:
        self.value = value


class BreakSignal(Exception):
    pass


class ContinueSignal(Exception):
    pass


class Interpreter:
    def __init__(
        self,
        base_dir: Path | None = None,
        module_cache: dict[str, Module] | None = None,
        current_file: Path | None = None,
        argv: list[str] | None = None,
    ) -> None:
        self.base_dir = base_dir
        self.current_file = current_file
        self.script_file = current_file
        self.argv = list(argv or [])
        self.module_cache = module_cache if module_cache is not None else {}
        self.builtins = {
            "input": lambda prompt="": input(prompt),
            "argv": self.argv,
            "len": self._builtin_len,
            "length": self._builtin_len,
            "type": type,
            "istype": lambda value, cls: isinstance(value, cls),
            "sort": lambda values, **kwargs: sorted(values, **kwargs),
            "sum": sum,
            "enum": lambda values: list(enumerate(values)),
            "min": min,
            "max": max,
            "round": round,
            "int": int,
            "float": float,
            "str": self._builtin_str,
            "bool": bool,
            "list": self._builtin_list,
            "bytes": self._builtin_bytes,
            "bytearray": self._builtin_bytearray,
            "memoryview": memoryview,
            "dict": self._builtin_dict,
            "set": self._builtin_set,
            "tuple": self._builtin_tuple,
            "Exception": Exception,
            "ValueError": ValueError,
            "TypeError": TypeError,
            "RuntimeError": RuntimeError,
            "IndexError": IndexError,
            "KeyError": KeyError,
            "ZeroDivisionError": ZeroDivisionError,
            "FileNotFoundError": FileNotFoundError,
            "StopIteration": StopIteration,
            "iter": self._builtin_iter,
            "next": self._builtin_next,
            "range": self._builtin_range,
            "any": lambda values: any(values),
            "all": lambda values: all(values),
            "enumerate": lambda values: list(enumerate(values)),
            "zip": lambda *values: list(zip(*values, strict=False)),
            "sleep": self._builtin_sleep,
            "open": self._builtin_open,
            "create_task": self._builtin_create_task,
            "gather": self._builtin_gather,
            "run_async": self._builtin_run_async,
            "none": None,
        }
        self.use_bytecode = os.getenv("NOX_USE_BYTECODE", "1").lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        self.env = Environment(values=dict(self.builtins))
        self.constants: set[str] = set()
        self.call_stack: list[StackFrame] = []
        self._active_method_classes: list[Class | None] = []
        self.module_line: int | None = None
        self.module_column: int | None = None
        self._yield_collector: list[Any] | None = None
        self._active_exceptions: list[BaseException] = []
        self.traits: dict[str, Trait] = {}
        for trait_name, methods in {
            "Mapping": ["__getitem__", "__iter__", "__len__", "keys"],
            "MutableMapping": ["__getitem__", "__setitem__", "__iter__", "__len__", "keys"],
            "Sequence": ["__getitem__", "__iter__", "__len__"],
            "MutableSequence": ["__getitem__", "__setitem__", "__iter__", "__len__"],
        }.items():
            self.traits[trait_name] = Trait(trait_name, methods)
        self.stdlib_modules: dict[str, Module] = {}
        self._install_stdlib()

        self.builtins["network"] = self.env.get("network")
        self.builtins["string"] = self.env.get("string")
        self.builtins["fs"] = self.env.get("fs")

    def _can_use_bytecode(self, program: Program) -> bool:
        if not self.use_bytecode:
            return False

        supported = (
            Assign,
            CompoundAssign,
            ConstDef,
            Print,
            ExprStmt,
            Return,
            If,
            While,
            RepeatTimes,
            For,
            Define,
        )
        expr_supported = (
            Literal,
            Var,
            Binary,
            Call,
            ListLiteral,
            FString,
            Ternary,
            GetAttr,
            Lambda,
        )

        def _allowed_expr(expr: Any) -> bool:
            if isinstance(expr, expr_supported):
                if isinstance(expr, Binary):
                    return (
                        expr.op
                        in {
                            "+",
                            "-",
                            "*",
                            "/",
                            "==",
                            "!=",
                            "<",
                            "<=",
                            ">",
                            ">=",
                            "**",
                            "??",
                            "in",
                        }
                        and _allowed_expr(expr.left)
                        and _allowed_expr(expr.right)
                    )
                if isinstance(expr, Call):
                    return (
                        not expr.keywords
                        and not expr.star_args
                        and not expr.star_kwargs
                        and _allowed_expr(expr.callee)
                        and all(_allowed_expr(arg) for arg in expr.args)
                    )
                if isinstance(expr, ListLiteral):
                    return all(_allowed_expr(item) for item in expr.items)
                if isinstance(expr, FString):
                    return all(
                        _allowed_expr(item)
                        for item in expr.parts
                        if not isinstance(item, str)
                    )
                if isinstance(expr, Ternary):
                    return (
                        _allowed_expr(expr.condition)
                        and _allowed_expr(expr.then_expr)
                        and _allowed_expr(expr.else_expr)
                    )
                if isinstance(expr, GetAttr):
                    return _allowed_expr(expr.target)
                if isinstance(expr, Lambda):
                    return all(
                        param.default is None
                        and param.annotation is None
                        and not param.is_vararg
                        and not param.is_kwarg
                        and not param.is_kwonly
                        for param in expr.params
                    ) and all(_allowed_stmt(child) for child in [Return(expr.body)])
                return True
            return False

        def _allowed_stmt(stmt: Any) -> bool:
            if not isinstance(stmt, supported):
                return False
            if isinstance(stmt, Assign):
                return _allowed_expr(stmt.value)
            if isinstance(stmt, CompoundAssign):
                return stmt.op in {"+", "-", "*", "/"} and _allowed_expr(stmt.value)
            if isinstance(stmt, ConstDef):
                return _allowed_expr(stmt.value)
            if isinstance(stmt, Print):
                for value in stmt.values:
                    if not _allowed_expr(value):
                        return False
                return True
            if isinstance(stmt, Return):
                return stmt.value is None or _allowed_expr(stmt.value)
            if isinstance(stmt, Define):
                return (
                    not stmt.is_async
                    and not stmt.decorators
                    and all(
                        param.default is None
                        and param.annotation is None
                        and not param.is_vararg
                        and not param.is_kwarg
                        and not param.is_kwonly
                        for param in stmt.params
                    )
                    and all(_allowed_stmt(child) for child in stmt.body)
                )
            if isinstance(stmt, If):
                return (
                    _allowed_expr(stmt.condition)
                    and all(_allowed_stmt(child) for child in stmt.then_body)
                    and all(
                        _allowed_expr(cond)
                        and all(_allowed_stmt(child) for child in body)
                        for cond, body in stmt.elif_parts
                    )
                    and (
                        stmt.else_body is None
                        or all(_allowed_stmt(child) for child in stmt.else_body)
                    )
                )
            if isinstance(stmt, While):
                return (
                    stmt.else_body is None
                    and _allowed_expr(stmt.condition)
                    and all(_allowed_stmt(child) for child in stmt.body)
                )
            if isinstance(stmt, RepeatTimes):
                return (
                    stmt.else_body is None
                    and _allowed_expr(stmt.count)
                    and all(_allowed_stmt(child) for child in stmt.body)
                )
            if isinstance(stmt, For):
                return (
                    len(stmt.names or [stmt.name]) == 1
                    and stmt.else_body is None
                    and _allowed_expr(stmt.iterable)
                    and all(_allowed_stmt(child) for child in stmt.body)
                )
            return False

        return all(_allowed_stmt(stmt) for stmt in program.statements)

    def run(self, program: Program) -> None:
        _vm_logger.log(
            CORE_LEVEL,
            "dispatch file=%s statements=%d bytecode_enabled=%s",
            self.current_file or MODULE_SCOPE,
            len(program.statements),
            self.use_bytecode,
        )
        if self.use_bytecode:
            try:
                code = BytecodeCompiler().compile(program)
                _vm_logger.log(
                    CORE_LEVEL,
                    "compiled file=%s instructions=%d constants=%d functions=%d",
                    self.current_file or MODULE_SCOPE,
                    len(code.instructions),
                    len(code.consts),
                    len(code.functions),
                )
            except NotImplementedError as exc:
                _vm_logger.log(
                    CORE_LEVEL,
                    "VM cannot compile this action (%s); falling back to AST",
                    exc,
                )
            else:
                vm = VirtualMachine(
                    globals_map=self.env.values,
                    call_handler=self._invoke_callable,
                    attribute_handler=self._get_vm_attribute,
                    binary_handler=self._apply_binary,
                    iterable_handler=self._iterate_value,
                )
                try:
                    result = vm.run(code)
                except UnsupportedBytecodeError as exc:
                    _vm_logger.log(
                        CORE_LEVEL,
                        "VM cannot execute this action (%s); falling back to AST",
                        exc,
                    )
                except Exception as exc:  # noqa: BLE001 - VM fallback reports failures through the debug logger
                    line = (
                        getattr(program.statements[0], "line", None)
                        if len(program.statements) == 1
                        else None
                    )
                    stack = self._build_stack(line, None)
                    wrapped = NoxRuntimeError(str(exc), line=line, stack=stack)
                    wrapped.display_name = getattr(
                        exc, "display_name", type(exc).__name__
                    )
                    wrapped.original_exception = exc
                    raise wrapped from None
                else:
                    self.env.values.update(vm.globals)
                    if result is not None:
                        return result
                    return None

        for stmt in program.statements:
            _vm_logger.log(
                CORE_LEVEL, "engine=ast file=%s", self.current_file or MODULE_SCOPE
            )
            self._exec_with_loc(stmt)

    def run_repl(self, program: Program) -> Any:
        result: Any = None
        for stmt in program.statements:
            if isinstance(stmt, ExprStmt):
                result = self._eval(stmt.expr)
            else:
                self._exec_with_loc(stmt)
                result = None
        return result

    def _resolve_fs_path(self, path: str) -> Path:
        p = Path(path)
        if p.is_absolute():
            return p
        if self.base_dir:
            candidate = self.base_dir / p
            if candidate.exists():
                return candidate
        exe = Path(sys.argv[0]).resolve()
        if exe.suffix in (".exe",) or (not exe.suffix and exe.stat().st_mode & 0o111):
            candidate = exe.parent / p
        else:
            candidate = Path(__file__).resolve().parent.parent / p
        if candidate.exists():
            return candidate
        if self.base_dir:
            return self.base_dir / p
        return p

    def _exec(self, stmt: Stmt) -> None:
        if isinstance(stmt, Assign):
            if stmt.name in self.constants:
                raise RuntimeError(f"Cannot reassign constant '{stmt.name}'")
            value = self._eval(stmt.value)
            self.env.set(stmt.name, value)
            return
        if isinstance(stmt, CompoundAssign):
            if stmt.name in self.constants:
                raise RuntimeError(f"Cannot reassign constant '{stmt.name}'")
            current = self.env.get(stmt.name)
            self.env.set(
                stmt.name, self._apply_binary(current, stmt.op, self._eval(stmt.value))
            )
            return
        if isinstance(stmt, ConstDef):
            if stmt.name in self.constants:
                raise RuntimeError(f"Constant '{stmt.name}' is already defined")
            self.env.set(stmt.name, self._eval(stmt.value))
            self.constants.add(stmt.name)
            return
        if isinstance(stmt, ScopeDecl):
            if stmt.kind == "global":
                if self.env.global_names is None:
                    self.env.global_names = set()
                self.env.global_names.update(stmt.names)
            else:
                if self.env.nonlocal_names is None:
                    self.env.nonlocal_names = set()
                self.env.nonlocal_names.update(stmt.names)
            return
        if isinstance(stmt, Raise):
            if stmt.value is None:
                if not self._active_exceptions:
                    raise RuntimeError("No active exception to reraise")
                raise self._active_exceptions[-1]
            error = self._eval(stmt.value)
            cause = self._eval(stmt.cause) if stmt.cause is not None else None
            if stmt.cause is not None and cause is not None and not isinstance(
                cause, BaseException
            ):
                raise TypeError("exception cause must derive from Exception")
            if isinstance(error, BaseException):
                if stmt.cause is not None:
                    raise error from cause
                raise error
            raise TypeError("raise expects an exception")
        if isinstance(stmt, YieldStmt):
            if self._yield_collector is None:
                raise RuntimeError("yield can only be used inside a function")
            self._yield_collector.append(
                self._eval(stmt.value) if stmt.value is not None else None
            )
            return
        if isinstance(stmt, AssignUnpack):
            values = self._eval(stmt.value)
            if isinstance(values, (str, bytes)) or not hasattr(values, "__iter__"):
                raise RuntimeError("Cannot unpack this value")
            unpacked = list(values)
            if stmt.star_name is None:
                if len(unpacked) != len(stmt.names):
                    raise RuntimeError(
                        f"Expected {len(stmt.names)} values, got {len(unpacked)}"
                    )
                for name, value in zip(stmt.names, unpacked, strict=False):
                    self.env.set(name, value)
            else:
                before = stmt.star_index or 0
                after = len(stmt.names) - before
                if len(unpacked) < before + after:
                    raise RuntimeError(
                        f"Expected at least {before + after} values, "
                        f"got {len(unpacked)}"
                    )
                for index, name in enumerate(stmt.names[:before]):
                    self.env.set(name, unpacked[index])
                end = len(unpacked) - after if after else len(unpacked)
                self.env.set(stmt.star_name, unpacked[before:end])
                for index, name in enumerate(stmt.names[before:]):
                    self.env.set(name, unpacked[end + index])
            return
        if isinstance(stmt, Assert):
            if not self._truthy(self._eval(stmt.condition)):
                message = (
                    self._eval(stmt.message)
                    if stmt.message is not None
                    else "Assertion failed"
                )
                raise AssertionError(message)
            return
        if isinstance(stmt, EnumDef):
            values: dict[str, Any] = {}
            next_value = 0
            for member, value_expr in stmt.members:
                value = self._eval(value_expr) if value_expr is not None else next_value
                values[member] = value
                next_value = value + 1 if isinstance(value, int) else next_value + 1
            self.env.set(stmt.name, Module(stmt.name, values))
            return
        if isinstance(stmt, AssignIndex):
            target = self._eval(stmt.target)
            index = self._eval(stmt.index)
            value = self._eval(stmt.value)
            if isinstance(target, Instance):
                method = target.klass.get_method("__setitem__")
                if method is not None:
                    self._call_function(
                        method,
                        [target, index, value],
                        method,
                        method_owner=method.owner_class,
                    )
                    return
            target[index] = value
            return
        if isinstance(stmt, AssignAttr):
            target = self._eval(stmt.target)
            value = self._eval(stmt.value)
            if isinstance(target, Instance):
                target.set(stmt.name, value)
                return
            if isinstance(target, StructInstance):
                target.set(stmt.name, value)
                return
            raise RuntimeError("Attribute assignment only works on class instances")
            return
        if isinstance(stmt, Print):
            values = [self._eval(expr) for expr in stmt.values]
            print(*(self._builtin_str(value) for value in values))
            return
        if isinstance(stmt, ExprStmt):
            self._eval(stmt.expr)
            return
        if isinstance(stmt, Define):
            func = Function(
                stmt.name, stmt.params, stmt.body, self.env, is_async=stmt.is_async
            )
            func.file = (
                str(self.current_file) if self.current_file is not None else None
            )
            func.line = getattr(stmt, "line", None)
            func.column = getattr(stmt, "column", None)
            decorated: Any = func
            if stmt.decorators:
                for decorator_expr in reversed(stmt.decorators):
                    decorator = self._eval(decorator_expr)
                    decorated = self._apply_decorator(
                        decorator, decorated, decorator_expr
                    )
            self.env.set(stmt.name, decorated)
            return
        if isinstance(stmt, StructDef):
            self.env.set(stmt.name, StructType(stmt.name, stmt.fields))
            return
        if isinstance(stmt, With):
            items = stmt.items or [(stmt.expr, stmt.name)]
            acquired: list[tuple[Any, Any, bool]] = []
            pending: BaseException | None = None
            try:
                for item_expr, item_name in items:
                    resource = self._eval(item_expr)
                    enter_name = "__aenter__" if stmt.is_async else "__enter__"
                    enter = self._get_optional_method(resource, enter_name)
                    if enter is not None:
                        value = self._call_context_method(enter)
                        if isinstance(value, AsyncResult):
                            value = value.value
                    else:
                        value = resource
                    self.env.set(item_name, value)
                    acquired.append((resource, enter, stmt.is_async))
                self._exec_block(stmt.body)
            except BaseException as exc:
                pending = exc

            for resource, enter, is_async in reversed(acquired):
                try:
                    exit_name = "__aexit__" if is_async else "__exit__"
                    exit_method = self._get_optional_method(resource, exit_name)
                    if exit_method is not None:
                        if pending is None or isinstance(
                            pending, (ReturnSignal, BreakSignal, ContinueSignal)
                        ):
                            exit_args = (None, None, None)
                        else:
                            visible_error = getattr(
                                pending, "original_exception", pending
                            )
                            error_type = (
                                visible_error.klass
                                if isinstance(visible_error, NoxRaisedException)
                                else type(visible_error)
                            )
                            exit_args = (
                                error_type,
                                visible_error,
                                pending.__traceback__,
                            )
                        exit_result = self._call_context_method(exit_method, exit_args)
                        if isinstance(exit_result, AsyncResult):
                            exit_result = exit_result.value
                        if pending is not None and not isinstance(
                            pending, (ReturnSignal, BreakSignal, ContinueSignal)
                        ) and self._truthy(exit_result):
                            pending = None
                    elif enter is None and hasattr(resource, "close"):
                        resource.close()
                except BaseException as exit_error:
                    pending = exit_error
            if pending is not None:
                raise pending
            return
        if isinstance(stmt, TraitDef):
            self.traits[stmt.name] = Trait(stmt.name, stmt.methods)
            return
        if isinstance(stmt, ClassDef):
            methods: dict[str, Function] = {}
            for method in stmt.methods:
                fn = Function(
                    method.name,
                    method.params,
                    method.body,
                    self.env,
                    is_async=method.is_async,
                )
                fn.file = (
                    str(self.current_file) if self.current_file is not None else None
                )
                fn.line = getattr(method, "line", None)
                fn.column = getattr(method, "column", None)
                methods[method.name] = fn
            parent_names = stmt.parents or ([stmt.parent] if stmt.parent else [])
            parents = [self.env.get(name) for name in parent_names]
            class_parents = [item for item in parents if isinstance(item, Class)]
            native_exception_parents = [
                item
                for item in parents
                if isinstance(item, type)
                and issubclass(item, BaseException)
            ]
            if len(class_parents) + len(native_exception_parents) != len(parents):
                raise RuntimeError("Parents must be classes")
            if len(native_exception_parents) > 1:
                raise RuntimeError("A class can inherit from only one built-in exception")
            parent = class_parents[0] if class_parents else None
            exception_base = (
                native_exception_parents[0]
                if native_exception_parents
                else next(
                    (item.exception_base for item in class_parents if item.exception_base),
                    None,
                )
            )
            klass = Class(
                stmt.name,
                methods,
                parent=parent,
                parents=class_parents,
                traits=stmt.traits or [],
                exception_base=exception_base,
            )
            for fn in methods.values():
                fn.owner_class = klass
            self._validate_traits(klass)
            self.env.set(stmt.name, klass)
            return
        if isinstance(stmt, ImportModule):
            try:
                module = self._load_module(stmt.module)
            except FileNotFoundError as exc:
                raise NoxImportError(str(exc)) from None
            name = stmt.alias if stmt.alias is not None else stmt.module[-1]
            self.env.set(name, module)
            return
        if isinstance(stmt, ImportFrom):
            try:
                module = self._load_module(stmt.module)
            except FileNotFoundError as exc:
                if not (stmt.module and stmt.module[0].startswith(".")):
                    raise NoxImportError(str(exc)) from None
                module = Module(".".join(stmt.module), {})
            for name, alias in stmt.names:
                value = None
                if stmt.module and stmt.module[0].startswith("."):
                    try:
                        value = self._load_module(stmt.module + [name])
                    except FileNotFoundError:
                        value = module.get(name)
                else:
                    value = module.get(name)
                self.env.set(alias if alias is not None else name, value)
            return
        if isinstance(stmt, Return):
            value = self._eval(stmt.value) if stmt.value is not None else None
            raise ReturnSignal(value)
        if isinstance(stmt, Break):
            raise BreakSignal()
        if isinstance(stmt, Continue):
            raise ContinueSignal()
        if isinstance(stmt, Pass):
            return
        if isinstance(stmt, If):
            if self._truthy(self._eval(stmt.condition)):
                self._exec_block(stmt.then_body)
                return
            for cond, body in stmt.elif_parts:
                if self._truthy(self._eval(cond)):
                    self._exec_block(body)
                    return
            if stmt.else_body is not None:
                self._exec_block(stmt.else_body)
            return
        if isinstance(stmt, While):
            completed = True
            while self._truthy(self._eval(stmt.condition)):
                try:
                    self._exec_block(stmt.body)
                except ContinueSignal:
                    continue
                except BreakSignal:
                    completed = False
                    break
            if completed and stmt.else_body is not None:
                self._exec_block(stmt.else_body)
            return
        if isinstance(stmt, RepeatTimes):
            count = self._eval(stmt.count)
            if not isinstance(count, int):
                raise TypeError("repeat times expects an integer")
            completed = True
            for _ in range(count):
                try:
                    self._exec_block(stmt.body)
                except ContinueSignal:
                    continue
                except BreakSignal:
                    completed = False
                    break
            if completed and stmt.else_body is not None:
                self._exec_block(stmt.else_body)
            return
        if isinstance(stmt, For):
            iterable = self._eval(stmt.iterable)
            completed = True
            for item in self._iterate_value(iterable):
                names = stmt.names or [stmt.name]
                if len(names) == 1:
                    self.env.set(names[0], item)
                else:
                    unpacked = list(item)
                    if len(unpacked) != len(names):
                        raise RuntimeError(
                            f"Expected {len(names)} loop values, got {len(unpacked)}"
                        )
                    for name, value in zip(names, unpacked, strict=False):
                        self.env.set(name, value)
                try:
                    self._exec_block(stmt.body)
                except ContinueSignal:
                    continue
                except BreakSignal:
                    completed = False
                    break
            if completed and stmt.else_body is not None:
                self._exec_block(stmt.else_body)
            return
        if isinstance(stmt, Match):
            value = self._eval(stmt.value)
            for patterns, body in stmt.cases:
                if self._match_any_pattern(patterns, value):
                    self._exec_block(body)
                    return
            if stmt.otherwise is not None:
                self._exec_block(stmt.otherwise)
            return
        if isinstance(stmt, Try):
            signal: Exception | None = None
            try:
                self._exec_block(stmt.try_body)
            except (ReturnSignal, BreakSignal, ContinueSignal) as ex:
                signal = ex
            except Exception as ex:
                handled = False
                for error_type_expr, error_name, body in stmt.except_body or []:
                    if error_type_expr is None:
                        matches = True
                    else:
                        error_type = self._eval(error_type_expr)
                        original = getattr(ex, "original_exception", ex)
                        matches = False
                        if isinstance(error_type, type):
                            matches = (
                                isinstance(original, error_type)
                                or getattr(ex, "display_name", None)
                                == getattr(error_type, "__name__", None)
                            )
                            if isinstance(original, NoxRaisedException):
                                matches = matches or issubclass(
                                    original.native_base, error_type
                                )
                        elif isinstance(error_type, Class) and isinstance(
                            original, NoxRaisedException
                        ):
                            matches = original.klass.is_subclass_of(error_type)
                    if matches:
                        if error_name:
                            self.env.set(
                                error_name, getattr(ex, "original_exception", ex)
                            )
                        self._active_exceptions.append(ex)
                        try:
                            self._exec_block(body)
                        finally:
                            self._active_exceptions.pop()
                        handled = True
                        break
                if not handled:
                    raise
            finally:
                if stmt.finally_body is not None:
                    self._exec_block(stmt.finally_body)
            if signal is not None:
                raise signal
            return
        raise RuntimeError(f"Unknown statement {stmt}")

    def _exec_block(self, statements: list[Stmt]) -> None:
        for stmt in statements:
            self._exec_with_loc(stmt)

    def _exec_function_body(self, statements: list[Stmt], env: Environment) -> Any:
        previous = self.env
        self.env = env
        try:
            for stmt in statements:
                self._exec_with_loc(stmt)
        except ReturnSignal as signal:
            return signal.value
        finally:
            self.env = previous
        return None

    def _exec_with_loc(self, stmt: Stmt) -> None:
        line = getattr(stmt, "line", None)
        column = getattr(stmt, "column", None)
        _vm_logger.log(
            CORE_LEVEL,
            "AST file=%s line=%s column=%s statement=%s",
            self.current_file or MODULE_SCOPE,
            line,
            column,
            type(stmt).__name__,
        )
        if self.call_stack:
            frame = self.call_stack[-1]
            frame.line = line
            frame.column = column
            if frame.file is None and self.current_file is not None:
                frame.file = str(self.current_file)
        else:
            self.module_line = line
            self.module_column = column
        try:
            self._exec(stmt)
        except (ReturnSignal, BreakSignal, ContinueSignal):
            raise
        except NoxRuntimeError as exc:
            if exc.line is None or not exc.stack:
                stack = self._build_stack(line, column)
                exc.line = line
                exc.column = column
                exc.stack = stack
            raise
        except NameError as exc:
            stack = self._build_stack(line, column)
            raise NoxNameError(str(exc), line, column, stack=stack) from None
        except TypeError as exc:
            stack = self._build_stack(line, column)
            raise NoxTypeError(str(exc), line, column, stack=stack) from None
        except IndexError as exc:
            stack = self._build_stack(line, column)
            raise NoxIndexError(str(exc), line, column, stack=stack) from None
        except ZeroDivisionError as exc:
            stack = self._build_stack(line, column)
            raise NoxZeroDivisionError(str(exc), line, column, stack=stack) from None
        except FileNotFoundError as exc:
            stack = self._build_stack(line, column)
            raise NoxFileNotFoundError(str(exc), line, column, stack=stack) from None
        except Exception as exc:  # noqa: BLE001 - runtime boundary preserves failures for the caller
            stack = self._build_stack(line, column)
            wrapped = NoxRuntimeError(str(exc), line, column, stack=stack)
            wrapped.display_name = getattr(
                exc, "display_name", type(exc).__name__
            )
            wrapped.original_exception = exc
            raise wrapped from None

    def _eval(self, expr: Expr) -> Any:
        _vm_logger.log(
            CORE_LEVEL,
            "AST file=%s line=%s column=%s expression=%s",
            self.current_file or MODULE_SCOPE,
            getattr(expr, "line", None),
            getattr(expr, "column", None),
            type(expr).__name__,
        )
        if isinstance(expr, Literal):
            return expr.value
        if isinstance(expr, Var):
            return self.env.get(expr.name)
        if isinstance(expr, NamedExpr):
            value = self._eval(expr.value)
            self.env.set(expr.name, value)
            return value
        if isinstance(expr, CompareChain):
            left = self._eval(expr.operands[0])
            for op, operand in zip(
                expr.operators, expr.operands[1:], strict=False
            ):
                right = self._eval(operand)
                if not self._apply_binary(left, op, right):
                    return False
                left = right
            return True
        if isinstance(expr, Call):
            if isinstance(expr.callee, Var) and expr.callee.name == "parent":
                return self._eval_parent_call(expr)
            callee = self._eval(expr.callee)
            args = [self._eval(arg) for arg in expr.args]
            for spread in expr.star_args or []:
                args.extend(self._eval(spread))
            kwargs = {name: self._eval(value) for name, value in (expr.keywords or [])}
            for spread in expr.star_kwargs or []:
                kwargs.update(self._eval(spread))
            if isinstance(callee, Function):
                return self._call_function(callee, args, expr, kwargs)
            if isinstance(callee, BoundMethod):
                return self._call_function(
                    callee.function,
                    [callee.instance] + args,
                    expr,
                    kwargs,
                    method_owner=callee.function.owner_class,
                )
            if isinstance(callee, Class):
                return self._call_class(callee, args, expr, kwargs)
            if isinstance(callee, StructType):
                return callee.call(self, args)
            if callable(callee):
                if kwargs:
                    return callee(*args, **kwargs)
                return callee(*args)
            raise RuntimeError("Can only call functions")
        if isinstance(expr, Lambda):
            body_stmt = Return(expr.body)
            func = Function(
                "<lambda>", expr.params, [body_stmt], self.env, is_async=False
            )
            return func
        if isinstance(expr, FString):
            return "".join(
                part if isinstance(part, str) else self._builtin_str(self._eval(part))
                for part in expr.parts
            )
        if isinstance(expr, Await):
            value = self._eval(expr.expr)
            if isinstance(value, Task):
                return value.result()
            if isinstance(value, AsyncResult):
                return value.value
            return value
        if isinstance(expr, ListLiteral):
            return [self._eval(item) for item in expr.items]
        if isinstance(expr, Comprehension):
            return self._eval_comprehension(expr)
        if isinstance(expr, DictLiteral):
            return {self._eval(k): self._eval(v) for k, v in expr.items}
        if isinstance(expr, SetLiteral):
            return {self._eval(item) for item in expr.items}
        if isinstance(expr, TupleLiteral):
            return tuple(self._eval(item) for item in expr.items)
        if isinstance(expr, StructInit):
            struct = self.env.get(expr.name)
            if not isinstance(struct, StructType):
                raise TypeError(f"'{expr.name}' is not a struct")
            inst = StructInstance(struct)
            for key, value_expr in expr.fields:
                inst.set(key, self._eval(value_expr))
            return inst
        if isinstance(expr, Index):
            target = self._eval(expr.target)
            index = self._eval(expr.index)
            if isinstance(target, Instance):
                method = target.klass.get_method("__getitem__")
                if method is not None:
                    return self._call_function(
                        method,
                        [target, index],
                        method,
                        method_owner=method.owner_class,
                    )
            return target[index]
        if isinstance(expr, Slice):
            target = self._eval(expr.target)
            start = self._eval(expr.start) if expr.start is not None else None
            stop = self._eval(expr.stop) if expr.stop is not None else None
            step = self._eval(expr.step) if expr.step is not None else None
            return target[start:stop:step]
        if isinstance(expr, Unary):
            right = self._eval(expr.expr)
            if expr.op == "-":
                return -right
            if expr.op == "+":
                return +right
            if expr.op == "not":
                return not self._truthy(right)
            raise RuntimeError(f"Unknown unary operator {expr.op}")
        if isinstance(expr, Binary):
            left = self._eval(expr.left)
            if expr.op == "and":
                if not self._truthy(left):
                    return False
                return self._truthy(self._eval(expr.right))
            if expr.op == "or":
                if self._truthy(left):
                    return True
                return self._truthy(self._eval(expr.right))
            right = self._eval(expr.right)
            if expr.op == "??":
                return right if left is None else left
            if expr.op == "in":
                return self._apply_binary(left, "in", right)
            if expr.op == "not in":
                return self._apply_binary(left, "not in", right)
            return self._apply_binary(left, expr.op, right)
        if isinstance(expr, Ternary):
            return (
                self._eval(expr.then_expr)
                if self._truthy(self._eval(expr.condition))
                else self._eval(expr.else_expr)
            )
        if isinstance(expr, GetAttr):
            target = self._eval(expr.target)
            if isinstance(target, str):
                string_methods = {
                    "trim": lambda: target.strip(),
                    "contains": lambda value: value in target,
                    "ends_with": lambda value: target.endswith(value),
                    "starts_with": lambda value: target.startswith(value),
                }
                if expr.name in string_methods:
                    return string_methods[expr.name]
            if isinstance(target, Instance):
                return target.get(expr.name)
            if isinstance(target, ParentProxy):
                return target.get(expr.name)
            if isinstance(target, StructInstance):
                return target.get(expr.name)
            if isinstance(target, Module):
                return target.get(expr.name)
            if hasattr(target, expr.name):
                return getattr(target, expr.name)
            raise RuntimeError("Attribute access only works on class instances")
        raise RuntimeError(f"Unknown expression {expr}")

    def _truthy(self, value: Any) -> bool:
        if isinstance(value, Instance):
            method = value.klass.get_method("__bool__")
            if method is not None:
                result = self._call_function(
                    method, [value], method, method_owner=method.owner_class
                )
                if not isinstance(result, bool):
                    raise TypeError("__bool__ must return a boolean")
                return result
        return bool(value)

    def _iterate_value(self, value: Any) -> Any:
        if isinstance(value, Instance):
            method = value.klass.get_method("__iter__")
            if method is None:
                raise TypeError(f"'{value.klass.name}' object is not iterable")
            result = self._call_function(
                method, [value], method, method_owner=method.owner_class
            )
            if isinstance(result, Instance):
                next_method = result.klass.get_method("__next__")
                if next_method is None:
                    raise TypeError("__iter__ must return an iterator")

                def iterate_nox_iterator():
                    while True:
                        try:
                            yield self._call_function(
                                next_method,
                                [result],
                                next_method,
                                method_owner=next_method.owner_class,
                            )
                        except StopIteration:
                            return

                return iterate_nox_iterator()
            return iter(result)
        return iter(value)

    def _builtin_iter(self, value: Any) -> Any:
        return self._iterate_value(value)

    def _builtin_next(self, iterator: Any, default: Any = ...) -> Any:
        if isinstance(iterator, Instance):
            method = iterator.klass.get_method("__next__")
            if method is None:
                raise TypeError("object is not an iterator")
            try:
                return self._call_function(
                    method, [iterator], method, method_owner=method.owner_class
                )
            except StopIteration:
                if default is not ...:
                    return default
                raise
        if default is ...:
            return next(iterator)
        return next(iterator, default)

    def _builtin_list(self, values: Any = ()) -> list[Any]:
        return list(self._iterate_value(values))

    def _builtin_tuple(self, values: Any = ()) -> tuple[Any, ...]:
        return tuple(self._iterate_value(values))

    def _builtin_set(self, values: Any = ()) -> set[Any]:
        return set(self._iterate_value(values))

    def _builtin_dict(self, values: Any = (), **kwargs: Any) -> dict[Any, Any]:
        if isinstance(values, Instance):
            values = self._iterate_value(values)
        return dict(values, **kwargs)

    def _builtin_bytes(self, values: Any = b"", encoding: str | None = None) -> bytes:
        if isinstance(values, Instance):
            values = self._iterate_value(values)
        if encoding is None:
            return bytes(values)
        return bytes(values, encoding)

    def _builtin_bytearray(
        self, values: Any = b"", encoding: str | None = None
    ) -> bytearray:
        if isinstance(values, Instance):
            values = self._iterate_value(values)
        if encoding is None:
            return bytearray(values)
        return bytearray(values, encoding)

    def _apply_binary(self, left: Any, op: str, right: Any) -> Any:
        if op in {"in", "not in"} and isinstance(right, Instance):
            method = right.klass.get_method("__contains__")
            if method is not None:
                found = self._truthy(
                    self._call_function(
                        method,
                        [right, left],
                        method,
                        method_owner=method.owner_class,
                    )
                )
            else:
                found = any(
                    self._truthy(self._apply_binary(item, "==", left))
                    for item in self._iterate_value(right)
                )
            return not found if op == "not in" else found

        comparison_magic = {
            "==": "__eq__",
            "!=": "__ne__",
            "<": "__lt__",
            "<=": "__le__",
            ">": "__gt__",
            ">=": "__ge__",
        }
        comparison_method = comparison_magic.get(op)
        if isinstance(left, Instance) and comparison_method is not None:
            method = left.klass.get_method(comparison_method)
            if method is None and op == "!=":
                equal = left.klass.get_method("__eq__")
                if equal is not None:
                    return not self._truthy(
                        self._call_function(
                            equal, [left, right], equal, method_owner=equal.owner_class
                        )
                    )
            if method is not None:
                return self._call_function(
                    method,
                    [left, right],
                    method,
                    method_owner=method.owner_class,
                )
        reflected = {
            "<": "__gt__",
            "<=": "__ge__",
            ">": "__lt__",
            ">=": "__le__",
            "==": "__eq__",
            "!=": "__ne__",
        }.get(op)
        if isinstance(right, Instance) and reflected is not None:
            method = right.klass.get_method(reflected)
            if method is not None:
                return self._call_function(
                    method,
                    [right, left],
                    method,
                    method_owner=method.owner_class,
                )
        magic = {
            "+": "__add__",
            "-": "__sub__",
            "*": "__mul__",
            "/": "__truediv__",
            "//": "__floordiv__",
            "%": "__mod__",
            "**": "__pow__",
        }.get(op)
        if magic and isinstance(left, Instance):
            method = left.klass.get_method(magic)
            if method is not None:
                return self._call_function(
                    method, [left, right], method, method_owner=method.owner_class
                )
        if op == "+":
            return left + right
        if op == "-":
            return left - right
        if op == "*":
            return left * right
        if op == "/":
            return left / right
        if op == "//":
            return left // right
        if op == "%":
            return left % right
        if op == "**":
            return left**right
        if op == "==":
            return left == right
        if op == "!=":
            return left != right
        if op == "<":
            return left < right
        if op == "<=":
            return left <= right
        if op == ">":
            return left > right
        if op == ">=":
            return left >= right
        if op == "in":
            return left in right
        if op == "&":
            return left & right
        if op == "|":
            return left | right
        if op == "^":
            return left ^ right
        if op == "<<":
            return left << right
        if op == ">>":
            return left >> right
        if op == "is":
            return left is right
        if op == "is not":
            return left is not right
        if op == "not in":
            return left not in right
        raise RuntimeError(f"Unknown binary operator {op}")

    def _eval_parent_call(self, expr: Call) -> Any:
        try:
            instance = self.env.get("self")
        except NameError:
            raise RuntimeError(
                "parent() can only be used inside an instance method"
            ) from None
        if not isinstance(instance, Instance):
            raise TypeError("parent() can only be used inside an instance method")
        owner = (
            self._active_method_classes[-1]
            if self._active_method_classes
            else instance.klass
        )
        parents = owner.parents or ([owner.parent] if owner.parent else [])
        if not parents:
            raise RuntimeError("Class has no parent")
        parent = parents[0]
        if not expr.args and not expr.keywords and not expr.star_args:
            return ParentProxy(instance, parent)
        if (
            len(expr.args) == 1
            and isinstance(expr.args[0], Call)
            and isinstance(expr.args[0].callee, Var)
        ):
            call = expr.args[0]
            method = parent.get_method(call.callee.name)
            if method is None:
                raise RuntimeError(f"Parent has no method '{call.callee.name}'")
            return self._call_function(
                method,
                [instance] + [self._eval(arg) for arg in call.args],
                call,
                {key: self._eval(value) for key, value in (call.keywords or [])},
                method_owner=method.owner_class,
            )
        raise RuntimeError("Use parent().method() or parent(method(...))")

    def _builtin_len(self, value: Any) -> int:
        if isinstance(value, Instance):
            method = value.klass.get_method("__len__")
            if method is not None:
                result = self._call_function(
                    method, [value], method, method_owner=method.owner_class
                )
                if not isinstance(result, int):
                    raise TypeError("__len__ must return an integer")
                if result < 0:
                    raise ValueError("__len__ returned a negative value")
                return result
        return len(value)

    def _builtin_str(self, value: Any) -> str:
        if isinstance(value, NoxRaisedException):
            return str(value)
        if isinstance(value, Instance):
            method = value.klass.get_method("__str__")
            if method is not None:
                return str(
                    self._call_function(
                        method, [value], method, method_owner=method.owner_class
                    )
                )
        return str(value)

    def _eval_comprehension(self, expr: Comprehension) -> Any:
        results: list[Any] = []
        saved: dict[str, tuple[bool, Any]] = {}
        for name, _iterable, _filters, _is_async in expr.clauses:
            if name not in saved:
                saved[name] = (name in self.env.values, self.env.values.get(name))

        def collect(index: int) -> None:
            if index == len(expr.clauses):
                if expr.kind == "dict":
                    results.append((self._eval(expr.key), self._eval(expr.value)))
                else:
                    results.append(self._eval(expr.value))
                return
            name, iterable_expr, filters, _is_async = expr.clauses[index]
            for item in self._iterate_value(self._eval(iterable_expr)):
                self.env.set(name, item)
                if all(self._truthy(self._eval(condition)) for condition in filters):
                    collect(index + 1)

        try:
            collect(0)
        finally:
            for name, (existed, value) in saved.items():
                if existed:
                    self.env.values[name] = value
                else:
                    self.env.values.pop(name, None)
        if expr.kind == "dict":
            return dict(results)
        if expr.kind == "set":
            return set(results)
        if expr.kind == "generator":
            return iter(results)
        return results

    def _get_optional_method(self, value: Any, name: str) -> Any:
        if isinstance(value, Instance):
            try:
                return value.get(name)
            except RuntimeError:
                return None
        return getattr(value, name, None)

    def _call_context_method(self, method: Any, args: tuple[Any, ...] = ()) -> Any:
        if isinstance(method, BoundMethod):
            return method.call(self, list(args))
        if callable(method):
            return method(*args)
        return None

    def _match_any_pattern(self, patterns: list[Expr], value: Any) -> bool:
        for pattern in patterns:
            if isinstance(pattern, Var) and pattern.name == "_":
                return True
            if self._eval(pattern) == value:
                return True
        return False

    def _builtin_range(self, *args: Any) -> list[int]:
        if len(args) == 1 and isinstance(args[0], int):
            return list(range(args[0]))
        if len(args) == 2 and all(isinstance(a, int) for a in args):
            return list(range(args[0], args[1]))
        if len(args) == 3 and all(isinstance(a, int) for a in args):
            return list(range(args[0], args[1], args[2]))
        raise RuntimeError("range expects 1-3 integer arguments")

    def _builtin_sleep(self, ms: Any) -> AsyncResult:
        import time

        if not isinstance(ms, (int, float)):
            raise TypeError("sleep expects a number")
        time.sleep(ms / 1000.0)
        return AsyncResult(None)

    def _builtin_open(self, path: Any, mode: Any = "r") -> Any:
        if not isinstance(path, str):
            raise TypeError("open expects a string path")
        if not isinstance(mode, str):
            raise TypeError("open expects a string mode")
        return open(path, mode, encoding="utf-8")

    def _invoke_callable(
        self, target: Any, args: list[Any], kwargs: dict[str, Any] | None = None
    ) -> Any:
        kwargs = kwargs or {}
        if isinstance(target, BytecodeFunction):
            return target.call(args, kwargs)
        if isinstance(target, Function):
            temp = Interpreter(
                base_dir=self.base_dir,
                module_cache=self.module_cache,
                current_file=self.current_file,
            )
            return target.call(temp, args, kwargs)
        if isinstance(target, BoundMethod):
            temp = Interpreter(
                base_dir=self.base_dir,
                module_cache=self.module_cache,
                current_file=self.current_file,
            )
            return target.function.call(temp, [target.instance] + args, kwargs)
        if isinstance(target, Class):
            temp = Interpreter(
                base_dir=self.base_dir,
                module_cache=self.module_cache,
                current_file=self.current_file,
            )
            return target.call(temp, args, kwargs)
        if callable(target):
            return target(*args, **kwargs)
        raise RuntimeError("Target is not callable")

    def _get_vm_attribute(self, target: Any, name: str) -> Any:
        if isinstance(target, NoxRaisedException):
            if name == "message":
                return target.message
            return target.instance.get(name)
        if isinstance(target, str):
            string_methods = {
                "trim": lambda: target.strip(),
                "contains": lambda value: value in target,
                "ends_with": lambda value: target.endswith(value),
                "starts_with": lambda value: target.startswith(value),
            }
            if name in string_methods:
                return string_methods[name]
        if isinstance(target, (Instance, ParentProxy, StructInstance, Module)):
            return target.get(name)
        if hasattr(target, name):
            return getattr(target, name)
        raise RuntimeError("Attribute access only works on class instances")

    def _builtin_create_task(self, target: Any, *args: Any) -> Task:
        return Task(lambda: self._invoke_callable(target, list(args)))

    def _builtin_thread_create(self, target: Any, *args: Any) -> ThreadWrapper:
        if target is None:
            raise RuntimeError("Thread target cannot be none")
        return ThreadWrapper(lambda: self._invoke_callable(target, list(args)))

    def _builtin_lock(self) -> LockWrapper:
        return LockWrapper()

    def _builtin_gather(self, tasks: Any) -> AsyncResult:
        if not isinstance(tasks, list):
            raise TypeError("gather expects a list of tasks")
        results = []
        for task in tasks:
            if isinstance(task, Task):
                results.append(task.result())
            elif isinstance(task, AsyncResult):
                results.append(task.value)
            else:
                results.append(task)
        return AsyncResult(results)

    def _builtin_run_async(self, value: Any) -> Any:
        if isinstance(value, Task):
            return value.result()
        if isinstance(value, AsyncResult):
            return value.value
        return value

    def _builtin_http_request(
        self,
        method: Any,
        url: Any,
        headers: Any = None,
        data: Any = None,
        json_data: Any = None,
        timeout: Any = 30,
    ) -> Any:
        response = self._requests_request(
            method, url, headers=headers, data=data, json_data=json_data, timeout=timeout
        )
        return {
            "status": response.status_code,
            "text": response.text,
            "headers": response.headers,
            "json": self._response_json(response),
        }

    @staticmethod
    def _response_json(response: RequestsResponse) -> Any:
        try:
            return response.json()
        except (ValueError, json.JSONDecodeError):
            return None

    def _requests_request(
        self,
        method: Any,
        url: Any,
        params: Any = None,
        data: Any = None,
        json_data: Any = None,
        headers: Any = None,
        cookies: Any = None,
        timeout: Any = 30,
        allow_redirects: bool = True,
        verify: Any = True,
        _session: RequestsSession | None = None,
        **_kwargs: Any,
    ) -> RequestsResponse:
        if not isinstance(method, str):
            raise TypeError("requests.request expects string method")
        if not isinstance(url, str):
            raise TypeError("requests.request expects string url")
        if not isinstance(timeout, (int, float)):
            raise TypeError("requests.request expects numeric timeout")

        parsed_url = urllib.parse.urlsplit(url)
        if parsed_url.scheme.lower() not in {"http", "https"} or not parsed_url.netloc:
            raise RuntimeError("requests only supports http:// and https:// URLs")

        if params is not None:
            query = urllib.parse.urlencode(params, doseq=True)
            if query:
                url += ("&" if parsed_url.query else "?") + query

        req_headers: dict[str, str] = dict(_session.headers) if _session else {}
        if headers is not None:
            if not isinstance(headers, dict):
                raise RuntimeError("requests headers must be a dict")
            req_headers = {str(k): str(v) for k, v in headers.items()}

        body_bytes: bytes | None = None
        if json_data is not None:
            body_bytes = json.dumps(json_data).encode("utf-8")
            if "Content-Type" not in req_headers:
                req_headers["Content-Type"] = "application/json"
        elif data is not None:
            if isinstance(data, bytes):
                body_bytes = data
            elif isinstance(data, str):
                body_bytes = data.encode("utf-8")
            elif isinstance(data, dict):
                body_bytes = urllib.parse.urlencode(
                    {str(k): str(v) for k, v in data.items()}
                ).encode("utf-8")
                if "Content-Type" not in req_headers:
                    req_headers["Content-Type"] = "application/x-www-form-urlencoded"
            else:
                body_bytes = str(data).encode("utf-8")

        if cookies:
            cookie_items = cookies.items() if isinstance(cookies, dict) else cookies
            req_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookie_items)

        handlers: list[Any] = []
        if _session is not None:
            handlers.append(urllib.request.HTTPCookieProcessor(_session.cookies))
        if not allow_redirects:
            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, response_headers, new_url):
                    return None
            handlers.append(_NoRedirect())
        context = create_ssl_context() if verify is not False else __import__("ssl")._create_unverified_context()
        handlers.append(urllib.request.HTTPSHandler(context=context))
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(  # noqa: S310, RUF100
            url=url, data=body_bytes, method=method.upper(), headers=req_headers
        )
        try:
            with opener.open(req, timeout=float(timeout)) as resp:
                raw = resp.read()
                return RequestsResponse(int(resp.status), raw.decode("utf-8", errors="replace"), dict(resp.headers.items()), resp.geturl(), raw, str(getattr(resp, "reason", "")))
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return RequestsResponse(int(exc.code), raw.decode("utf-8", errors="replace"), dict(exc.headers.items()), exc.geturl(), raw, str(exc.reason))

    def _requests_session(self) -> RequestsSession:
        return RequestsSession(self)

    def _requests_method(self, method: str, url: Any, **kwargs: Any) -> RequestsResponse:
        return self._requests_request(method, url, **kwargs)

    def _builtin_http_get(
        self, url: Any, headers: Any = None, timeout: Any = 30
    ) -> Any:
        return self._builtin_http_request("GET", url, headers=headers, timeout=timeout)

    def _builtin_http_post(
        self,
        url: Any,
        headers: Any = None,
        data: Any = None,
        json_data: Any = None,
        timeout: Any = 30,
    ) -> Any:
        return self._builtin_http_request(
            "POST",
            url,
            headers=headers,
            data=data,
            json_data=json_data,
            timeout=timeout,
        )

    def _builtin_http_serve(
        self, routes: Any, port: Any = 8080, options: Any = None
    ) -> None:
        import http.server
        import json as _json
        import socketserver
        import ssl
        import sys as _sys
        from urllib.parse import parse_qs, urlparse

        if not isinstance(port, int):
            raise TypeError("http.serve expects integer port")
        if not isinstance(routes, list):
            raise TypeError("http.serve expects list of routes")

        compiled: list[tuple[str, list[str], Any]] = []
        for route in routes:
            if not isinstance(route, dict):
                raise TypeError("http.serve route must be a dict")
            method = route.get("method")
            path = route.get("path")
            handler = route.get("handler")
            if not isinstance(method, str) or not isinstance(path, str):
                raise TypeError("http.serve route requires method and path")
            parts = [p for p in path.strip("/").split("/") if p != ""]
            compiled.append((method.upper(), parts, handler))

        static_dir = None
        log_enabled = True
        mode = "http"
        use_https = False
        certfile = None
        keyfile = None
        if isinstance(options, dict):
            static_dir = options.get("static")
            log_enabled = options.get("log", True)
            mode = str(options.get("mode", "http")).lower()
            use_https = options.get("https", False) is True
            certfile = options.get("certfile")
            keyfile = options.get("keyfile")

        if use_https:
            mode = "https"

        if mode not in {"http", "https"}:
            raise ValueError("network.serve mode must be 'http' or 'https'")
        if mode == "https" and (not certfile or not keyfile):
            raise ValueError("network.serve with https=true requires certfile and keyfile")
        if mode == "http" and (certfile or keyfile):
            raise ValueError("certfile and keyfile require https=true")

        static_root = None
        if isinstance(static_dir, str) and static_dir.strip():
            static_root = self._resolve_fs_path(static_dir).resolve()

        def _match(method: str, path: str) -> tuple[Any, dict]:
            parts = [p for p in path.strip("/").split("/") if p != ""]
            for m, segs, handler in compiled:
                if m != method:
                    continue
                if len(segs) != len(parts):
                    continue
                params: dict[str, str] = {}
                matched = True
                for s, p in zip(segs, parts, strict=False):
                    if s.startswith("<") and s.endswith(">"):
                        params[s[1:-1]] = p
                    elif s != p:
                        matched = False
                        break
                if matched:
                    return handler, params
            return None, {}

        interpreter = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self) -> None:
                parsed = urlparse(self.path)
                handler, params = _match(self.command.upper(), parsed.path)
                if handler is None and static_root is not None:
                    rel = parsed.path.lstrip("/")
                    if rel == "":
                        rel = "index.html"
                    candidate = (static_root / rel).resolve()
                    try:
                        if (  # noqa: SIM102
                            static_root.resolve() in candidate.parents
                            or candidate == static_root.resolve()
                        ):
                            if candidate.exists() and candidate.is_file():
                                data = candidate.read_bytes()
                                suffix = candidate.suffix.lower()
                                mime = "application/octet-stream"
                                if suffix == ".html":
                                    mime = "text/html; charset=utf-8"
                                elif suffix == ".css":
                                    mime = "text/css; charset=utf-8"
                                elif suffix == ".js":
                                    mime = "text/javascript; charset=utf-8"
                                elif suffix == ".json":
                                    mime = "application/json; charset=utf-8"
                                elif suffix in {
                                    ".png",
                                    ".jpg",
                                    ".jpeg",
                                    ".gif",
                                    ".svg",
                                }:
                                    mime = f"image/{suffix.lstrip('.')}"
                                self.send_response(200)
                                self.send_header("Content-Type", mime)
                                self.end_headers()
                                self.wfile.write(data)
                                if log_enabled:
                                    print(
                                        f"{self.command} {parsed.path} 200",
                                        file=_sys.__stdout__,
                                        flush=True,
                                    )
                                return
                    except OSError as exc:
                        _vm_logger.log(
                            CORE_LEVEL,
                            "static file read failed path=%s: %s",
                            candidate,
                            exc,
                            exc_info=True,
                        )

                if handler is None:
                    self.send_response(404)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(b"Not Found")
                    if log_enabled:
                        print(
                            f"{self.command} {parsed.path} 404",
                            file=_sys.__stdout__,
                            flush=True,
                        )
                    return

                length = int(self.headers.get("Content-Length", "0") or "0")
                body_bytes = self.rfile.read(length) if length > 0 else b""
                body_text = body_bytes.decode("utf-8", errors="replace")
                json_body = None
                if body_text:
                    try:
                        json_body = _json.loads(body_text)
                    except _json.JSONDecodeError:
                        json_body = None

                req = SimpleNamespace(
                    method=self.command.upper(),
                    path=parsed.path,
                    query={
                        k: v[0] if len(v) == 1 else v
                        for k, v in parse_qs(parsed.query).items()
                    },
                    params=params,
                    headers={k: v for k, v in self.headers.items()},
                    body=body_text,
                    json=json_body,
                )

                try:
                    if isinstance(handler, (Function, BoundMethod)):
                        result = handler.call(interpreter, [req])
                    elif callable(handler):
                        result = handler(req)
                    else:
                        raise TypeError("Handler is not callable")
                except Exception as exc:  # noqa: BLE001 - HTTP handler reports unexpected failures
                    self.send_response(500)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(b"Internal Server Error")
                    if log_enabled:
                        print(
                            f"{self.command} {parsed.path} 500",
                            file=_sys.__stdout__,
                            flush=True,
                        )
                        error_name = getattr(exc, "display_name", type(exc).__name__)
                        if isinstance(exc, NoxRuntimeError) and exc.stack:
                            frame = exc.stack[-1]
                            error_file = frame.file or MODULE_SCOPE
                            error_line = (
                                frame.line if frame.line is not None else exc.line
                            )
                            scope = frame.name
                        else:
                            frame = (
                                interpreter.call_stack[-1]
                                if interpreter.call_stack
                                else None
                            )
                            error_file = (
                                frame.file
                                if frame and frame.file
                                else str(interpreter.current_file)
                                if interpreter.current_file
                                else MODULE_SCOPE
                            )
                            error_line = (
                                frame.line
                                if frame and frame.line is not None
                                else getattr(exc, "line", None)
                                or interpreter.module_line
                            )
                            scope = frame.name if frame else None

                        print("Traceback:", file=_sys.__stdout__)
                        line_label = str(error_line) if error_line is not None else "?"
                        scope_label = (
                            f" in {scope}" if scope and scope != MODULE_SCOPE else ""
                        )
                        print(
                            f"  Error in {error_file} at line "
                            f"{line_label}{scope_label}:",
                            file=_sys.__stdout__,
                        )

                        if error_line is not None and error_file != MODULE_SCOPE:
                            try:
                                source_lines = (
                                    Path(error_file)
                                    .read_text(encoding="utf-8")
                                    .splitlines()
                                )
                            except (OSError, UnicodeError):
                                source_lines = []
                            if 1 <= error_line <= len(source_lines):
                                start = max(1, error_line - 3)
                                end = min(len(source_lines), error_line + 3)
                                width = len(str(end))
                                for number in range(start, end + 1):
                                    marker = ">" if number == error_line else " "
                                    print(
                                        f"  {marker} {number:>{width}} "
                                        f"{source_lines[number - 1]}",
                                        file=_sys.__stdout__,
                                    )

                        print(file=_sys.__stdout__)
                        print(f"{error_name}: {exc}", file=_sys.__stdout__)
                        _sys.__stdout__.flush()
                    return

                status = 200
                headers: dict[str, str] = {}
                body = result
                if isinstance(result, tuple):
                    if len(result) == 2:
                        status, body = result
                    elif len(result) == 3:
                        status, body, headers = result

                if isinstance(body, (dict, list)):
                    body_bytes = _json.dumps(body).encode("utf-8")
                    headers.setdefault(
                        "Content-Type", "application/json; charset=utf-8"
                    )
                else:
                    body_bytes = str(body).encode("utf-8")
                    headers.setdefault("Content-Type", "text/html; charset=utf-8")

                self.send_response(int(status))
                for k, v in headers.items():
                    self.send_header(k, str(v))
                self.end_headers()
                if self.command.upper() != "HEAD":
                    self.wfile.write(body_bytes)
                if log_enabled:
                    print(
                        f"{self.command} {parsed.path} {int(status)}",
                        file=_sys.__stdout__,
                        flush=True,
                    )

            def do_GET(self) -> None:
                self._handle()

            def do_POST(self) -> None:
                self._handle()

            def do_PUT(self) -> None:
                self._handle()

            def do_PATCH(self) -> None:
                self._handle()

            def do_DELETE(self) -> None:
                self._handle()

            def do_HEAD(self) -> None:
                self._handle()

            def do_OPTIONS(self) -> None:
                self._handle()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002, ARG002
                return

        with socketserver.ThreadingTCPServer(("", port), Handler) as httpd:
            if mode == "https":
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(
                    str(self._resolve_fs_path(certfile)),
                    str(self._resolve_fs_path(keyfile)),
                )
                httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
            try:
                if log_enabled:
                    print(
                        f"* Running on {mode}://127.0.0.1:{port}",
                        file=_sys.__stdout__,
                        flush=True,
                    )
                    print("* Press CTRL+C to quit", file=_sys.__stdout__, flush=True)
                httpd.serve_forever()
            except KeyboardInterrupt:
                return

    @staticmethod
    def _dotenv_values(path: Any = ".env", interpolate: bool = True) -> dict[str, str]:
        values: dict[str, str] = {}
        file_path = Path(str(path))
        if not file_path.is_absolute():
            file_path = Path.cwd() / file_path
        if not file_path.exists():
            return values
        for raw_line in file_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            match = re.match(r"^([A-Za-z_][A-Za-z0-9_\.\-]*)\s*=\s*(.*)$", line)
            if not match:
                continue
            key, value = match.groups()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                quote = value[0]
                value = value[1:-1]
                if quote == '"':
                    value = re.sub(r"\\([\\\"nrt])", lambda m: {"n": "\n", "r": "\r", "t": "\t"}.get(m.group(1), m.group(1)), value)
            else:
                value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
            if interpolate:
                value = re.sub(
                    r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
                    lambda m: os.environ.get(m.group(1) or m.group(2), values.get(m.group(1) or m.group(2), "")),
                    value,
                )
            values[key] = value
        return values

    def _dotenv_load(
        self, path: Any = ".env", override: bool = False, interpolate: bool = True
    ) -> bool:
        values = self._dotenv_values(path, interpolate=interpolate)
        for key, value in values.items():
            if override or key not in os.environ:
                os.environ[key] = value
        return bool(values)

    def _install_stdlib(self) -> None:
        import datetime as _datetime
        import json as _json
        import math as _math
        import os as _os
        import random as _random
        import re as _re
        import time as _time
        from collections import Counter as _Counter

        from . import compiler as _compiler_module
        from . import process as _process_module

        math_mod = _module(
            "math",
            {
                "abs": abs,
                "min": min,
                "max": max,
                "floor": _math.floor,
                "ceil": _math.ceil,
                "sqrt": _math.sqrt,
                "pow": pow,
                "sin": _math.sin,
                "cos": _math.cos,
                "tan": _math.tan,
                "pi": _math.pi,
            },
        )

        string_mod = _module(
            "string",
            {
                "str": lambda v: str(v),
                "split": lambda s, sep=None: s.split(sep),
                "join": lambda items, sep="": sep.join(items),
                "lower": lambda s: s.lower(),
                "upper": lambda s: s.upper(),
                "replace": lambda s, a, b: s.replace(a, b),
                "startswith": lambda s, p: s.startswith(p),
            },
        )

        time_mod = _module(
            "time",
            {
                "sleep": self._builtin_sleep,
                "now": lambda: int(_time.time() * 1000),
                "date": _module(
                    "date", {"today": lambda: _datetime.date.today().isoformat()}
                ),
            },
        )

        json_mod = _module(
            "json",
            {
                "encode": lambda obj: _json.dumps(obj),
                "decode": lambda s: _json.loads(s),
            },
        )

        fs_mod = _module(
            "fs",
            {
                "read": lambda path: self._resolve_fs_path(path).read_text(
                    encoding="utf-8"
                ),
                "read_bytes": lambda path: self._resolve_fs_path(path).read_bytes(),
                "write": lambda path, text: self._resolve_fs_path(path).write_text(
                    str(text), encoding="utf-8"
                ),
                "write_bytes": lambda path, data: self._resolve_fs_path(path).write_bytes(
                    bytes(data)
                ),
                "exists": lambda path: self._resolve_fs_path(path).exists(),
                "script_dir": lambda: str(
                    self.script_file.resolve().parent
                    if self.script_file is not None
                    and str(self.script_file) != "<repl>"
                    else (self.base_dir or Path.cwd()).resolve()
                ),
                "path": lambda path: self._resolve_fs_path(str(path)),
                "mkdir": lambda path, parents=True, exist_ok=True: (
                    self._resolve_fs_path(str(path)).mkdir(
                        parents=parents, exist_ok=exist_ok
                    )
                ),
                "remove": lambda path: self._resolve_fs_path(str(path)).unlink(),
                "listdir": lambda path=".": [
                    item.name for item in self._resolve_fs_path(str(path)).iterdir()
                ],
            },
        )

        regex_mod = _module(
            "regex",
            {
                "findall": _re.findall,
                "search": _re.search,
                "match": _re.match,
                "sub": _re.sub,
                "split": _re.split,
                "compile": _re.compile,
            },
        )
        ansi_colors = {
            "black": 30, "red": 31, "green": 32, "yellow": 33,
            "blue": 34, "magenta": 35, "cyan": 36, "white": 37,
            "gray": 90,
        }

        def _richtext_style(value: Any, code: Any, enabled: bool = True) -> str:
            text = str(value)
            if not enabled:
                return text
            return f"\033[{int(code)}m{text}\033[0m"

        richtext_mod = _module(
            "richtext",
            {
                "style": _richtext_style,
                "color": lambda value, name, enabled=True: _richtext_style(
                    value, ansi_colors.get(str(name).lower(), 37), enabled
                ),
                "bold": lambda value, enabled=True: _richtext_style(value, 1, enabled),
                "dim": lambda value, enabled=True: _richtext_style(value, 2, enabled),
                "italic": lambda value, enabled=True: _richtext_style(value, 3, enabled),
                "underline": lambda value, enabled=True: _richtext_style(value, 4, enabled),
                "strip": lambda value: _re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", str(value)),
                "colors": list(ansi_colors),
            },
        )
        collections_mod = _module(
            "collections",
            {
                "count": lambda values: dict(_Counter(values)),
                "Counter": _Counter,
                "Mapping": self.traits["Mapping"],
                "MutableMapping": self.traits["MutableMapping"],
                "Sequence": self.traits["Sequence"],
                "MutableSequence": self.traits["MutableSequence"],
            },
        )

        os_mod = _module(
            "os",
            {
                "cwd": lambda: str(_os.getcwd()),
                "listdir": lambda path=".": _os.listdir(path),
            },
        )
        dotenv_mod = _module(
            "dotenv",
            {
                "load_dotenv": self._dotenv_load,
                "dotenv_values": self._dotenv_values,
                "get": lambda key, default=None: _os.environ.get(str(key), default),
                "set": lambda key, value: _os.environ.__setitem__(str(key), str(value)),
                "has": lambda key: str(key) in _os.environ,
            },
        )

        random_mod = _module(
            "random",
            {
                "random": _random.random,
                "randint": _random.randint,
                "choice": _random.choice,
                "shuffle": _random.shuffle,
            },
        )

        datetime_mod = _module(
            "datetime",
            {
                "now": lambda: _datetime.datetime.now().isoformat(),
                "today": lambda: _datetime.date.today().isoformat(),
            },
        )

        path_mod = _module(
            "path",
            {
                "join": lambda *parts: str(Path(*[str(part) for part in parts])),
                "basename": lambda value: Path(str(value)).name,
                "dirname": lambda value: str(Path(str(value)).parent),
                "exists": lambda value: Path(str(value)).exists(),
            },
        )

        network_mod = _module("network", {"serve": self._builtin_http_serve})
        requests_mod = _module(
            "requests",
            {
                "request": self._requests_request,
                "get": lambda url, **kwargs: self._requests_method("GET", url, **kwargs),
                "post": lambda url, **kwargs: self._requests_method("POST", url, **kwargs),
                "put": lambda url, **kwargs: self._requests_method("PUT", url, **kwargs),
                "patch": lambda url, **kwargs: self._requests_method("PATCH", url, **kwargs),
                "delete": lambda url, **kwargs: self._requests_method("DELETE", url, **kwargs),
                "head": lambda url, **kwargs: self._requests_method("HEAD", url, **kwargs),
                "options": lambda url, **kwargs: self._requests_method("OPTIONS", url, **kwargs),
                "Session": self._requests_session,
                "Response": RequestsResponse,
            },
        )

        async_mod = _module(
            "async",
            {
                "create_task": self._builtin_create_task,
                "gather": self._builtin_gather,
                "run": self._builtin_run_async,
                "sleep": self._builtin_sleep,
            },
        )

        threads_mod = _module(
            "threads",
            {
                "Thread": self._builtin_thread_create,
                "Lock": LockWrapper,
                "create_thread": self._builtin_thread_create,
            },
        )

        process_mod = _module("process", _process_module._make_process_module())

        compiler_mod = _module("compiler", _compiler_module._make_module_values())

        from . import clib as _clib_module

        _base = str(self.base_dir) if self.base_dir else None

        def _load_with_base(path):
            return _clib_module.load(path, base_dir=_base)

        def _make_nox_callback(function, restype=None, argtypes=None):
            def invoke(*args):
                return self._invoke_callable(function, list(args), {})

            return _clib_module.callback(
                invoke,
                restype=restype,
                argtypes=argtypes,
                owner=(self, function),
            )

        clib_values = {
            **_clib_module._make_module_values(),
            "load": _load_with_base,
            "callback": _make_nox_callback,
        }
        clib_mod = _module("clib", clib_values)

        self.stdlib_modules = {
            "math": math_mod,
            "time": time_mod,
            "json": json_mod,
            "fs": fs_mod,
            "os": os_mod,
            "dotenv": dotenv_mod,
            "random": random_mod,
            "datetime": datetime_mod,
            "path": path_mod,
            "network": network_mod,
            "requests": requests_mod,
            "async": async_mod,
            "Async": async_mod,
            "asyncio": async_mod,
            "asyncIO": async_mod,
            "threads": threads_mod,
            "Threads": threads_mod,
            "threading": threads_mod,
            "process": process_mod,
            "compiler": compiler_mod,
            "clib": clib_mod,
            "collections": collections_mod,
            "regex": regex_mod,
            "richtext": richtext_mod,
        }

        self.env.set("network", network_mod)
        self.env.set("string", string_mod)
        self.env.set("fs", fs_mod)
        self.env.set("regex", regex_mod)
        self.env.set("collections", collections_mod)

    def _bind_args(
        self,
        params: list[Param],
        args: list[Any],
        env: Environment,
        kwargs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        bound: dict[str, Any] = {}
        positional = list(args)
        keywords = dict(kwargs or {})
        vararg = next((p for p in params if p.is_vararg), None)
        kwarg = next((p for p in params if p.is_kwarg), None)
        positional_params = [
            p for p in params if not p.is_vararg and not p.is_kwarg and not p.is_kwonly
        ]
        if len(positional) > len(positional_params) and vararg is None:
            raise RuntimeError("Too many positional arguments")
        leftovers = positional[len(positional_params) :]
        positional = positional[: len(positional_params)]
        if vararg is not None:
            bound[vararg.name] = tuple(leftovers)
        for param in params:
            if param.is_vararg or param.is_kwarg:
                continue
            if not param.is_kwonly and positional:
                if param.name in keywords:
                    raise RuntimeError(f"Multiple values for argument '{param.name}'")
                bound[param.name] = positional.pop(0)
            elif param.name in keywords:
                bound[param.name] = keywords.pop(param.name)
            elif param.default is not None:
                bound[param.name] = self._eval_in_env(param.default, env)
            else:
                raise RuntimeError("Missing required argument")
        if kwarg is not None:
            bound[kwarg.name] = keywords
            keywords = {}
        if keywords:
            raise RuntimeError(f"Unexpected keyword argument '{next(iter(keywords))}'")
        for param in params:
            if param.annotation and param.name in bound:
                expected = {
                    "int": int,
                    "float": float,
                    "string": str,
                    "bool": bool,
                }.get(param.annotation)
                if expected is not None and not isinstance(bound[param.name], expected):
                    raise TypeError(
                        f"Argument '{param.name}' expected {param.annotation}"
                    )
        return bound

    def _eval_in_env(self, expr: Expr, env: Environment) -> Any:
        prev = self.env
        self.env = env
        try:
            return self._eval(expr)
        finally:
            self.env = prev

    def _validate_traits(self, klass: Class) -> None:
        for trait_name in klass.traits or []:
            trait = self.traits.get(trait_name)
            if trait is None:
                raise RuntimeError(f"Unknown trait '{trait_name}'")
            for method in trait.methods:
                if klass.get_method(method) is None:
                    raise RuntimeError(
                        f"Class '{klass.name}' missing trait method '{method}'"
                    )

    def _call_function(
        self,
        function: Function,
        args: list[Any],
        call_expr: Expr,
        kwargs: dict[str, Any] | None = None,
        method_owner: Class | None = None,
    ) -> Any:
        line = getattr(call_expr, "line", None)
        column = getattr(call_expr, "column", None)
        file_name = function.file or (
            str(self.current_file) if self.current_file is not None else MODULE_SCOPE
        )
        self.call_stack.append(StackFrame(file_name, line, column, function.name))
        if method_owner is not None:
            self._active_method_classes.append(method_owner)
        try:
            return function.call(self, args, kwargs)
        finally:
            if method_owner is not None:
                self._active_method_classes.pop()
            self.call_stack.pop()

    def _call_class(
        self,
        klass: Class,
        args: list[Any],
        call_expr: Expr,
        kwargs: dict[str, Any] | None = None,
    ) -> Any:
        line = getattr(call_expr, "line", None)
        column = getattr(call_expr, "column", None)
        file_name = (
            str(self.current_file) if self.current_file is not None else MODULE_SCOPE
        )
        self.call_stack.append(StackFrame(file_name, line, column, klass.name))
        try:
            return klass.call(self, args, kwargs)
        finally:
            self.call_stack.pop()

    def _apply_decorator(self, decorator: Any, target: Any, expr: Expr) -> Any:
        if isinstance(decorator, Function):
            return self._call_function(decorator, [target], expr)
        if isinstance(decorator, BoundMethod):
            return self._call_function(
                decorator.function, [decorator.instance, target], expr
            )
        if isinstance(decorator, Class):
            return self._call_class(decorator, [target], expr)
        if callable(decorator):
            return decorator(target)
        raise RuntimeError("Decorator must be callable")

    def _build_stack(self, line: int | None, column: int | None) -> list[StackFrame]:
        frames: list[StackFrame] = []
        file_name = (
            str(self.current_file) if self.current_file is not None else MODULE_SCOPE
        )
        frames.append(
            StackFrame(
                file_name,
                self.module_line or line,
                self.module_column or column,
                MODULE_SCOPE,
            )
        )
        frames.extend(self.call_stack)
        return frames

    def _load_module(self, module_parts: list[str]) -> Module:
        module_key = ".".join(module_parts)

        try:
            val = self.env.get(module_key)
            if isinstance(val, Module):
                return val
        except NameError:
            pass

        if module_key in self.stdlib_modules:
            return self.stdlib_modules[module_key]

        if module_key in self.module_cache:
            return self.module_cache[module_key]

        module_path = self._resolve_module_path(module_parts)
        if module_path is None:
            raise FileNotFoundError(f"Module not found: {'.'.join(module_parts)}")

        source = module_path.read_text(encoding="utf-8")
        from .lexer import Lexer
        from .parser import Parser

        try:
            tokens = Lexer(source).tokenize()
            program = Parser(tokens).parse()
        except NoxSyntaxError as exc:
            stack = [StackFrame(str(module_path), exc.line, exc.column, MODULE_SCOPE)]
            raise NoxRuntimeError(str(exc), exc.line, exc.column, stack=stack) from None

        module_env = Environment(values=dict(self.builtins))
        module_interpreter = Interpreter(
            base_dir=module_path.parent,
            module_cache=self.module_cache,
            current_file=module_path,
        )
        module_interpreter.script_file = self.script_file
        module_interpreter.env = module_env
        module_interpreter._install_stdlib()
        module_interpreter.run(program)

        module = Module(module_key, module_env.values)
        self.module_cache[module_key] = module
        return module

    def _resolve_module_path(self, module_parts: list[str]) -> Path | None:
        base_dir = self.base_dir if self.base_dir is not None else Path.cwd()
        candidates: list[Path] = []

        if module_parts and module_parts[0].startswith("."):
            dots = len(module_parts[0])
            relative_base = base_dir
            for _ in range(max(0, dots - 1)):
                relative_base = relative_base.parent
            relative_parts = module_parts[1:]
            if relative_parts:
                candidates.append(
                    relative_base.joinpath(*relative_parts).with_suffix(".nox")
                )
                candidates.append(
                    relative_base.joinpath(*relative_parts) / MODULE_INIT_FILENAME
                )
            else:
                candidates.append(relative_base / MODULE_INIT_FILENAME)
            return next(
                (candidate for candidate in candidates if candidate.exists()), None
            )

        candidates.append(base_dir.joinpath(*module_parts).with_suffix(".nox"))
        candidates.append(base_dir.joinpath(*module_parts) / MODULE_INIT_FILENAME)

        libs_root = _get_libraries_root()

        if libs_root.exists():
            lib_root = libs_root / module_parts[0]
            if len(module_parts) == 1:
                nxinfo = lib_root / LIBRARY_METADATA_FILENAME
                if nxinfo.exists():
                    meta = _read_simple_config(nxinfo)
                    entry = meta.get("entry")
                    if entry:
                        candidates.append(lib_root / entry)
                candidates.append(lib_root / f"{module_parts[0]}.nox")
                candidates.append(lib_root / "main.nox")
                candidates.append(lib_root / MODULE_INIT_FILENAME)
            else:
                tail = module_parts[1:]
                candidates.append(lib_root.joinpath(*tail).with_suffix(".nox"))
                candidates.append(lib_root.joinpath(*tail) / MODULE_INIT_FILENAME)

        for path in candidates:
            if path.exists():
                return path
        return None
