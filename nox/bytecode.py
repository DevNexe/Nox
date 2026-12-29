from __future__ import annotations

import hashlib
import logging
import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .ast_nodes import (
    Assert,
    Assign,
    Await,
    Binary,
    Call,
    CompoundAssign,
    ConstDef,
    Define,
    Expr,
    ExprStmt,
    For,
    FString,
    GetAttr,
    If,
    Lambda,
    ListLiteral,
    Literal,
    Print,
    Program,
    RepeatTimes,
    Return,
    Stmt,
    Ternary,
    Unary,
    Var,
    While,
)
from .debug import CORE_LEVEL
from .lexer import Lexer
from .parser import Parser

_logger = logging.getLogger("nox.vm")

MAGIC = b"NOXBC"
LEGACY_MAGIC = b"NOXBC1"
LEGACY_FORMAT_VERSION = 3

OPCODES = {
    "LOAD_CONST": 1,
    "LOAD_NAME": 2,
    "STORE_NAME": 3,
    "BINARY_OP": 4,
    "PRINT": 5,
    "RETURN": 6,
    "POP": 7,
    "JUMP": 8,
    "JUMP_IF_FALSE": 9,
    "GET_ITER": 10,
    "FOR_ITER": 11,
    "CALL": 12,
    "REPEAT_INIT": 13,
    "REPEAT_NEXT": 14,
    "MAKE_FUNCTION": 15,
    "LIST_BUILD": 16,
    "PRINT_MANY": 17,
    "FSTRING_BUILD": 18,
    "CONST_STORE": 19,
    "GET_ATTR": 20,
    "DECORATE": 21,
    "STAR_ARG": 22,
    "KEYWORD_ARG": 23,
    "STAR_KWARG": 24,
    "AWAIT": 25,
    "TO_BOOL": 26,
    "UNARY_OP": 27,
    "ASSERT": 28,
    "ASSERT_FAIL": 29,
}
OPCODE_TO_NAME = {value: key for key, value in OPCODES.items()}

BINARY_OP_CODES = {
    "+": 1,
    "-": 2,
    "*": 3,
    "/": 4,
    "==": 5,
    "!=": 6,
    "<": 7,
    "<=": 8,
    ">": 9,
    ">=": 10,
    "**": 11,
    "??": 12,
    "in": 13,
    "//": 14,
    "%": 15,
    "&": 16,
    "|": 17,
    "^": 18,
    "<<": 19,
    ">>": 20,
    "is": 21,
    "is not": 22,
    "not in": 23,
}
BINARY_OP_TO_NAME = {value: key for key, value in BINARY_OP_CODES.items()}
UNARY_OP_CODES = {"+": 1, "-": 2, "not": 3}
UNARY_OP_TO_NAME = {value: key for key, value in UNARY_OP_CODES.items()}


class UnsupportedBytecodeError(RuntimeError):
    pass


@dataclass(frozen=True)
class Instruction:
    op: str
    arg: Any = None


@dataclass
class CodeObject:
    instructions: list[Instruction]
    consts: list[Any] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    functions: list[FunctionCode] = field(default_factory=list)


@dataclass
class ParameterCode:
    name: str
    default: CodeObject | None = None
    is_vararg: bool = False
    annotation: str | None = None
    is_kwarg: bool = False
    is_kwonly: bool = False


@dataclass
class FunctionCode:
    name: str
    params: list[ParameterCode]
    code: CodeObject
    is_async: bool = False


@dataclass(frozen=True)
class _StarPositional:
    value: Any


@dataclass(frozen=True)
class _NamedArgument:
    name: str
    value: Any


@dataclass(frozen=True)
class _StarKeyword:
    value: Any


class BytecodeCompiler:
    def __init__(self) -> None:
        self.instructions: list[Instruction] = []
        self.consts: list[Any] = []
        self.names: list[str] = []
        self._const_indices: dict[Any, int] = {}
        self._name_indices: dict[str, int] = {}
        self.functions: list[FunctionCode] = []

    def _const_index(self, value: Any) -> int:
        try:
            if value in self._const_indices:
                return self._const_indices[value]
        except TypeError:
            for idx, item in enumerate(self.consts):
                if item == value:
                    return idx
        self.consts.append(value)
        index = len(self.consts) - 1
        try:
            self._const_indices[value] = index
        except TypeError:
            pass
        return index

    def _name_index(self, name: str) -> int:
        if name in self._name_indices:
            return self._name_indices[name]
        self.names.append(name)
        index = len(self.names) - 1
        self._name_indices[name] = index
        return index

    def _emit(self, op: str, arg: Any = None) -> None:
        self.instructions.append(Instruction(op, arg))

    def _patch(self, index: int, target: int) -> None:
        self.instructions[index] = Instruction(self.instructions[index].op, target)

    def compile(self, program: Program) -> CodeObject:
        self.instructions.clear()
        self.consts.clear()
        self.names.clear()
        self._const_indices.clear()
        self._name_indices.clear()
        self.functions.clear()
        for stmt in program.statements:
            self._compile_stmt(stmt)
        return CodeObject(
            list(self.instructions),
            list(self.consts),
            list(self.names),
            list(self.functions),
        )

    def _compile_stmt(self, stmt: Stmt) -> None:
        if isinstance(stmt, Assign):
            self._compile_expr(stmt.value)
            self._emit("STORE_NAME", self._name_index(stmt.name))
            return
        if isinstance(stmt, CompoundAssign):
            if stmt.op not in BINARY_OP_CODES:
                raise NotImplementedError(
                    f"Bytecode compiler does not support operator: {stmt.op}"
                )
            self._emit("LOAD_NAME", self._name_index(stmt.name))
            self._compile_expr(stmt.value)
            self._emit("BINARY_OP", stmt.op)
            self._emit("STORE_NAME", self._name_index(stmt.name))
            return
        if isinstance(stmt, ConstDef):
            self._compile_expr(stmt.value)
            self._emit("CONST_STORE", self._name_index(stmt.name))
            return
        if isinstance(stmt, Print):
            for value in stmt.values:
                self._compile_expr(value)
            self._emit("PRINT_MANY", len(stmt.values))
            return
        if isinstance(stmt, ExprStmt):
            self._compile_expr(stmt.expr)
            self._emit("POP")
            return
        if isinstance(stmt, Assert):
            self._compile_expr(stmt.condition)
            success_jump = self._emit_jump("JUMP_IF_FALSE")
            end_jump = self._emit_jump("JUMP")
            self._patch(success_jump, len(self.instructions))
            if stmt.message is None:
                self._emit("LOAD_CONST", self._const_index("Assertion failed"))
            else:
                self._compile_expr(stmt.message)
            self._emit("ASSERT_FAIL")
            self._patch(end_jump, len(self.instructions))
            return
        if isinstance(stmt, Return):
            if stmt.value is None:
                self._emit("LOAD_CONST", self._const_index(None))
            else:
                self._compile_expr(stmt.value)
            self._emit("RETURN")
            return
        if isinstance(stmt, Define):
            nested = BytecodeCompiler().compile(Program(stmt.body))
            function_index = len(self.functions)
            params = [
                ParameterCode(
                    param.name,
                    self._compile_default(param.default),
                    param.is_vararg,
                    param.annotation,
                    param.is_kwarg,
                    param.is_kwonly,
                )
                for param in stmt.params
            ]
            self.functions.append(
                FunctionCode(stmt.name, params, nested, stmt.is_async)
            )
            self._emit("MAKE_FUNCTION", function_index)
            for decorator in reversed(stmt.decorators or []):
                self._compile_expr(decorator)
                self._emit("DECORATE")
            self._emit("STORE_NAME", self._name_index(stmt.name))
            return
        if isinstance(stmt, If):
            self._compile_expr(stmt.condition)
            false_jump = len(self.instructions)
            self._emit("JUMP_IF_FALSE", 0)
            for child in stmt.then_body:
                self._compile_stmt(child)
            end_jumps = [self._emit_jump("JUMP")]
            self._patch(false_jump, len(self.instructions))
            for condition, body in stmt.elif_parts:
                self._compile_expr(condition)
                next_jump = len(self.instructions)
                self._emit("JUMP_IF_FALSE", 0)
                for child in body:
                    self._compile_stmt(child)
                end_jumps.append(self._emit_jump("JUMP"))
                self._patch(next_jump, len(self.instructions))
            if stmt.else_body is not None:
                for child in stmt.else_body:
                    self._compile_stmt(child)
            for jump in end_jumps:
                self._patch(jump, len(self.instructions))
            return
        if isinstance(stmt, While):
            if stmt.else_body is not None:
                raise NotImplementedError(
                    "Bytecode compiler does not support while-else"
                )
            start = len(self.instructions)
            self._compile_expr(stmt.condition)
            exit_jump = len(self.instructions)
            self._emit("JUMP_IF_FALSE", 0)
            for child in stmt.body:
                self._compile_stmt(child)
            self._emit("JUMP", start)
            self._patch(exit_jump, len(self.instructions))
            return
        if isinstance(stmt, RepeatTimes):
            if stmt.else_body is not None:
                raise NotImplementedError(
                    "Bytecode compiler does not support repeat-else"
                )
            self._compile_expr(stmt.count)
            self._emit("REPEAT_INIT", len(self.instructions) + 1)
            start = len(self.instructions)
            for child in stmt.body:
                self._compile_stmt(child)
            self._emit("REPEAT_NEXT", start)
            return
        if isinstance(stmt, For):
            if stmt.names and len(stmt.names) != 1:
                raise NotImplementedError(
                    "Bytecode compiler does not support unpacking for-targets"
                )
            self._compile_expr(stmt.iterable)
            self._emit("GET_ITER")
            start = len(self.instructions)
            exit_jump = len(self.instructions)
            self._emit("FOR_ITER", 0)
            self._emit("STORE_NAME", self._name_index(stmt.name))
            for child in stmt.body:
                self._compile_stmt(child)
            self._emit("JUMP", start)
            self._patch(exit_jump, len(self.instructions))
            return
        raise NotImplementedError(
            f"Bytecode compiler does not support statement: {type(stmt).__name__}"
        )

    def _compile_expr(self, expr: Expr) -> None:
        if isinstance(expr, Literal):
            self._emit("LOAD_CONST", self._const_index(expr.value))
            return
        if isinstance(expr, Var):
            self._emit("LOAD_NAME", self._name_index(expr.name))
            return
        if isinstance(expr, Binary):
            if expr.op == "and":
                self._compile_expr(expr.left)
                false_jump = self._emit_jump("JUMP_IF_FALSE")
                self._compile_expr(expr.right)
                self._emit("TO_BOOL")
                end_jump = self._emit_jump("JUMP")
                self._patch(false_jump, len(self.instructions))
                self._emit("LOAD_CONST", self._const_index(False))
                self._patch(end_jump, len(self.instructions))
                return
            if expr.op == "or":
                self._compile_expr(expr.left)
                eval_right = self._emit_jump("JUMP_IF_FALSE")
                self._emit("LOAD_CONST", self._const_index(True))
                end_jump = self._emit_jump("JUMP")
                self._patch(eval_right, len(self.instructions))
                self._compile_expr(expr.right)
                self._emit("TO_BOOL")
                self._patch(end_jump, len(self.instructions))
                return
            if expr.op not in BINARY_OP_CODES:
                raise NotImplementedError(
                    f"Bytecode compiler does not support operator: {expr.op}"
                )
            self._compile_expr(expr.left)
            self._compile_expr(expr.right)
            self._emit("BINARY_OP", expr.op)
            return
        if isinstance(expr, Call):
            if isinstance(expr.callee, Var) and expr.callee.name == "parent":
                raise NotImplementedError("parent() requires AST class-method context")
            self._compile_expr(expr.callee)
            for arg in expr.args:
                self._compile_expr(arg)
            count = len(expr.args)
            for arg in expr.star_args or []:
                self._compile_expr(arg)
                self._emit("STAR_ARG")
                count += 1
            for name, value in expr.keywords or []:
                self._compile_expr(value)
                self._emit("KEYWORD_ARG", self._name_index(name))
                count += 1
            for arg in expr.star_kwargs or []:
                self._compile_expr(arg)
                self._emit("STAR_KWARG")
                count += 1
            self._emit("CALL", count)
            return
        if isinstance(expr, GetAttr):
            self._compile_expr(expr.target)
            self._emit("GET_ATTR", self._name_index(expr.name))
            return
        if isinstance(expr, Lambda):
            nested = BytecodeCompiler().compile(Program([Return(expr.body)]))
            function_index = len(self.functions)
            params = [
                ParameterCode(
                    param.name,
                    self._compile_default(param.default),
                    param.is_vararg,
                    param.annotation,
                    param.is_kwarg,
                    param.is_kwonly,
                )
                for param in expr.params
            ]
            self.functions.append(FunctionCode("<lambda>", params, nested))
            self._emit("MAKE_FUNCTION", function_index)
            return
        if isinstance(expr, Await):
            self._compile_expr(expr.expr)
            self._emit("AWAIT")
            return
        if isinstance(expr, Unary):
            if expr.op not in UNARY_OP_CODES:
                raise NotImplementedError(
                    f"Bytecode compiler does not support unary operator: {expr.op}"
                )
            self._compile_expr(expr.expr)
            self._emit("UNARY_OP", expr.op)
            return
        if isinstance(expr, FString):
            for part in expr.parts:
                if isinstance(part, str):
                    self._emit("LOAD_CONST", self._const_index(part))
                else:
                    self._compile_expr(part)
            self._emit("FSTRING_BUILD", len(expr.parts))
            return
        if isinstance(expr, Ternary):
            self._compile_expr(expr.condition)
            false_jump = self._emit_jump("JUMP_IF_FALSE")
            self._compile_expr(expr.then_expr)
            end_jump = self._emit_jump("JUMP")
            self._patch(false_jump, len(self.instructions))
            self._compile_expr(expr.else_expr)
            self._patch(end_jump, len(self.instructions))
            return
        if isinstance(expr, ListLiteral):
            for item in expr.items:
                self._compile_expr(item)
            self._emit("LIST_BUILD", len(expr.items))
            return
        raise NotImplementedError(
            f"Bytecode compiler does not support expression: {type(expr).__name__}"
        )

    def _compile_default(self, expr: Expr | None) -> CodeObject | None:
        if expr is None:
            return None
        return BytecodeCompiler().compile(Program([Return(expr)]))

    def _emit_jump(self, op: str) -> int:
        index = len(self.instructions)
        self._emit(op, 0)
        return index


def _encode_scalar(value: Any) -> bytes:
    if value is None:
        return b"\x00"
    if isinstance(value, bool):
        return b"\x01" + struct.pack("<B", 1 if value else 0)
    if isinstance(value, int):
        return b"\x02" + struct.pack("<q", value)
    if isinstance(value, float):
        return b"\x03" + struct.pack("<d", value)
    if isinstance(value, str):
        encoded = value.encode("utf-8")
        return b"\x04" + struct.pack("<I", len(encoded)) + encoded
    raise TypeError(f"Unsupported constant type: {type(value).__name__}")


def _decode_scalar(data: bytes, offset: int) -> tuple[Any, int]:
    tag = data[offset]
    offset += 1
    if tag == 0:
        return None, offset
    if tag == 1:
        return bool(data[offset]), offset + 1
    if tag == 2:
        value = struct.unpack_from("<q", data, offset)[0]
        return value, offset + 8
    if tag == 3:
        value = struct.unpack_from("<d", data, offset)[0]
        return value, offset + 8
    if tag == 4:
        length = struct.unpack_from("<I", data, offset)[0]
        offset += 4
        value = data[offset : offset + length].decode("utf-8")
        return value, offset + length
    raise ValueError(f"Unsupported constant tag: {tag}")


def _serialize_code(code: CodeObject, version: int | None = None) -> bytes:
    legacy = version is not None
    payload = bytearray()
    payload.extend(LEGACY_MAGIC if legacy else MAGIC)
    if legacy:
        payload.extend(struct.pack("<B", version))
    payload.extend(struct.pack("<I", len(code.instructions)))
    payload.extend(struct.pack("<I", len(code.consts)))
    payload.extend(struct.pack("<I", len(code.names)))
    if not legacy or version >= 2:
        payload.extend(struct.pack("<I", len(code.functions)))

    for instruction in code.instructions:
        opcode = OPCODES.get(instruction.op)
        if opcode is None:
            raise ValueError(f"Unknown instruction op: {instruction.op}")
        payload.append(opcode)
        if instruction.op == "BINARY_OP":
            arg = BINARY_OP_CODES.get(str(instruction.arg), 0)
        elif instruction.op == "UNARY_OP":
            arg = UNARY_OP_CODES.get(str(instruction.arg), 0)
        else:
            arg = int(instruction.arg) if instruction.arg is not None else 0
        payload.extend(struct.pack("<H", arg))

    for value in code.consts:
        payload.extend(_encode_scalar(value))

    for name in code.names:
        encoded = name.encode("utf-8")
        payload.extend(struct.pack("<I", len(encoded)))
        payload.extend(encoded)

    for function in code.functions:
        function_name = function.name.encode("utf-8")
        payload.extend(struct.pack("<I", len(function_name)))
        payload.extend(function_name)
        if not legacy or version >= 3:
            payload.extend(struct.pack("<B", int(function.is_async)))
        payload.extend(struct.pack("<I", len(function.params)))
        for raw_param in function.params:
            param = (
                raw_param
                if isinstance(raw_param, ParameterCode)
                else ParameterCode(raw_param)
            )
            name = param.name
            encoded = name.encode("utf-8")
            payload.extend(struct.pack("<I", len(encoded)))
            payload.extend(encoded)
            if not legacy or version >= 3:
                flags = (
                    (1 if param.is_vararg else 0)
                    | (2 if param.is_kwarg else 0)
                    | (4 if param.is_kwonly else 0)
                )
                payload.extend(struct.pack("<B", flags))
                annotation = (param.annotation or "").encode("utf-8")
                payload.extend(struct.pack("<I", len(annotation)))
                payload.extend(annotation)
                default = (
                    _serialize_code(param.default, version) if param.default else b""
                )
                payload.extend(struct.pack("<I", len(default)))
                payload.extend(default)
        nested = _serialize_code(function.code, version)
        payload.extend(struct.pack("<I", len(nested)))
        payload.extend(nested)

    return bytes(payload)


def _deserialize_code(blob: bytes) -> CodeObject:
    legacy = blob.startswith(LEGACY_MAGIC)
    if not legacy and not blob.startswith(MAGIC):
        raise ValueError("Invalid .noxc file header")
    if legacy:
        offset = len(LEGACY_MAGIC)
        version = struct.unpack_from("<B", blob, offset)[0]
        offset += 1
        if version not in {1, 2, LEGACY_FORMAT_VERSION}:
            raise ValueError(f"Unsupported legacy .noxc version: {version}")
    else:
        offset = len(MAGIC)
        version = LEGACY_FORMAT_VERSION

    instruction_count = struct.unpack_from("<I", blob, offset)[0]
    offset += 4
    const_count = struct.unpack_from("<I", blob, offset)[0]
    offset += 4
    name_count = struct.unpack_from("<I", blob, offset)[0]
    offset += 4
    function_count = 0
    if not legacy or version >= 2:
        function_count = struct.unpack_from("<I", blob, offset)[0]
        offset += 4

    instructions: list[Instruction] = []
    for _ in range(instruction_count):
        opcode = blob[offset]
        offset += 1
        arg = struct.unpack_from("<H", blob, offset)[0]
        offset += 2
        op_name = OPCODE_TO_NAME.get(opcode, "UNKNOWN")
        if op_name == "BINARY_OP":
            arg = BINARY_OP_TO_NAME.get(arg, "?")
        elif op_name == "UNARY_OP":
            arg = UNARY_OP_TO_NAME.get(arg, "?")
        instructions.append(Instruction(op_name, arg))

    consts: list[Any] = []
    for _ in range(const_count):
        value, offset = _decode_scalar(blob, offset)
        consts.append(value)

    names: list[str] = []
    for _ in range(name_count):
        length = struct.unpack_from("<I", blob, offset)[0]
        offset += 4
        names.append(blob[offset : offset + length].decode("utf-8"))
        offset += length

    functions: list[FunctionCode] = []
    for _ in range(function_count):
        name_length = struct.unpack_from("<I", blob, offset)[0]
        offset += 4
        function_name = blob[offset : offset + name_length].decode("utf-8")
        offset += name_length
        has_extended_params = not legacy or version >= 3
        is_async = bool(blob[offset]) if has_extended_params else False
        if has_extended_params:
            offset += 1
        param_count = struct.unpack_from("<I", blob, offset)[0]
        offset += 4
        params: list[ParameterCode] = []
        for _ in range(param_count):
            length = struct.unpack_from("<I", blob, offset)[0]
            offset += 4
            param_name = blob[offset : offset + length].decode("utf-8")
            offset += length
            if has_extended_params:
                flags = blob[offset]
                offset += 1
                annotation_length = struct.unpack_from("<I", blob, offset)[0]
                offset += 4
                annotation = (
                    blob[offset : offset + annotation_length].decode("utf-8") or None
                )
                offset += annotation_length
                default_length = struct.unpack_from("<I", blob, offset)[0]
                offset += 4
                default_code = (
                    _deserialize_code(blob[offset : offset + default_length])
                    if default_length
                    else None
                )
                offset += default_length
                params.append(
                    ParameterCode(
                        param_name,
                        default_code,
                        bool(flags & 1),
                        annotation,
                        bool(flags & 2),
                        bool(flags & 4),
                    )
                )
            else:
                params.append(ParameterCode(param_name))
        nested_length = struct.unpack_from("<I", blob, offset)[0]
        offset += 4
        nested = _deserialize_code(blob[offset : offset + nested_length])
        offset += nested_length
        functions.append(FunctionCode(function_name, params, nested, is_async))

    return CodeObject(
        instructions=instructions, consts=consts, names=names, functions=functions
    )


def compile_nox_file(
    source: str, source_path: str = "program.nox", output_path: str = "program.noxc"
) -> str:
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tokens = Lexer(source).tokenize()
    program = Parser(tokens).parse()
    code = BytecodeCompiler().compile(program)
    serialized = _serialize_code(code)
    target.write_bytes(serialized)
    _logger.log(
        CORE_LEVEL,
        "wrote bytecode source=%s file=%s format=versionless bytes=%d",
        source_path,
        target,
        len(serialized),
    )
    source_digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    bytecode_digest = hashlib.sha256(serialized).hexdigest()
    target.with_suffix(target.suffix + ".sha256").write_text(
        f"{source_digest} {bytecode_digest}\n", encoding="ascii"
    )
    return str(target)


def is_noxc_current(
    source: str, source_path: str | Path, bytecode_path: str | Path
) -> bool:
    _logger.log(CORE_LEVEL, "checking bytecode source=%s file=%s", source_path, bytecode_path)
    target = Path(bytecode_path)
    digest_file = target.with_suffix(target.suffix + ".sha256")
    if not target.exists() or not digest_file.exists():
        return False
    try:
        stored_source_digest, separator, stored_bytecode_digest = (
            digest_file.read_text(encoding="ascii").strip().partition(" ")
        )
        if not separator:
            return False
        expected_source_digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        expected_bytecode_digest = hashlib.sha256(target.read_bytes()).hexdigest()
        return (
            stored_source_digest == expected_source_digest
            and stored_bytecode_digest == expected_bytecode_digest
        )
    except OSError:
        return False


def load_noxc(path: str | Path) -> CodeObject:
    raw_path = Path(path)
    raw = raw_path.read_bytes()
    if raw.startswith(LEGACY_MAGIC):
        version = struct.unpack_from("<B", raw, len(LEGACY_MAGIC))[0]
        _logger.log(
            CORE_LEVEL, "loaded legacy bytecode file=%s version=%d", raw_path, version
        )
        if version == 0:
            return CodeObject(instructions=[], consts=[], names=[])
        return _deserialize_code(raw)
    if raw.startswith(MAGIC):
        _logger.log(CORE_LEVEL, "loaded bytecode file=%s format=versionless", raw_path)
        return _deserialize_code(raw)

    raise TypeError(
        f"Invalid .noxc payload in '{raw_path}': expected a NOXBC bytecode file"
    )


def disassemble(code: CodeObject) -> list[str]:
    lines: list[str] = []
    if not code.instructions:
        return [
            "<unsupported-or-empty bytecode: script uses constructs not yet compilable>"
        ]
    for idx, instruction in enumerate(code.instructions):
        if instruction.op == "LOAD_CONST":
            value = code.consts[instruction.arg]
            lines.append(f"{idx:02d}: LOAD_CONST {instruction.arg} ; {value!r}")
        elif instruction.op == "LOAD_NAME":
            lines.append(
                f"{idx:02d}: LOAD_NAME {instruction.arg} ; "
                f"{code.names[instruction.arg]}"
            )
        elif instruction.op == "STORE_NAME":
            lines.append(
                f"{idx:02d}: STORE_NAME {instruction.arg} ; "
                f"{code.names[instruction.arg]}"
            )
        elif instruction.op == "BINARY_OP":
            lines.append(f"{idx:02d}: BINARY_OP {instruction.arg} ; {instruction.arg}")
        elif instruction.op == "PRINT":
            lines.append(f"{idx:02d}: PRINT")
        elif instruction.op == "RETURN":
            lines.append(f"{idx:02d}: RETURN")
        else:
            lines.append(f"{idx:02d}: {instruction.op} {instruction.arg}")
    return lines


@dataclass
class BytecodeFunction:
    function_code: FunctionCode
    closure: dict[str, Any]
    call_handler: Callable[[Any, list[Any], dict[str, Any]], Any] | None = None
    attribute_handler: Callable[[Any, str], Any] | None = None
    binary_handler: Callable[[Any, str, Any], Any] | None = None
    iterable_handler: Callable[[Any], Any] | None = None

    def call(self, args: list[Any], kwargs: dict[str, Any] | None = None) -> Any:
        local = dict(self.closure)
        keywords = dict(kwargs or {})
        params = [
            param if isinstance(param, ParameterCode) else ParameterCode(param)
            for param in self.function_code.params
        ]
        positional_params = [
            param
            for param in params
            if not param.is_vararg and not param.is_kwarg and not param.is_kwonly
        ]
        if len(args) > len(positional_params) and not any(p.is_vararg for p in params):
            raise TypeError(
                f"{self.function_code.name}() got too many positional arguments"
            )
        extra_args = args[len(positional_params) :]
        positional = iter(args[: len(positional_params)])
        vararg = next((p for p in params if p.is_vararg), None)
        kwarg = next((p for p in params if p.is_kwarg), None)
        if vararg is not None:
            local[vararg.name] = tuple(extra_args)

        for param in params:
            if param.is_vararg or param.is_kwarg:
                continue
            has_positional = False
            value = None
            if not param.is_kwonly:
                try:
                    value = next(positional)
                    has_positional = True
                except StopIteration:
                    pass
            if has_positional:
                if param.name in keywords:
                    raise TypeError(f"Multiple values for argument '{param.name}'")
            elif param.name in keywords:
                value = keywords.pop(param.name)
            elif param.default is not None:
                value = VirtualMachine(
                    local, self.call_handler, self.attribute_handler,
                    self.binary_handler, self.iterable_handler
                ).run(param.default)
            else:
                raise TypeError(f"Missing required argument '{param.name}'")

            expected = {"int": int, "float": float, "string": str, "bool": bool}.get(
                param.annotation
            )
            if expected is not None and not isinstance(value, expected):
                raise TypeError(f"Argument '{param.name}' expected {param.annotation}")
            local[param.name] = value

        if kwarg is not None:
            local[kwarg.name] = keywords
            keywords = {}
        if keywords:
            raise TypeError(f"Unexpected keyword argument '{next(iter(keywords))}'")

        result = VirtualMachine(
            local, self.call_handler, self.attribute_handler,
            self.binary_handler, self.iterable_handler
        ).run(
            self.function_code.code
        )
        if self.function_code.is_async:
            from .interpreter import AsyncResult

            return AsyncResult(result)
        return result


class VirtualMachine:
    def __init__(
        self,
        globals_map: dict[str, Any] | None = None,
        call_handler: Callable[[Any, list[Any], dict[str, Any]], Any] | None = None,
        attribute_handler: Callable[[Any, str], Any] | None = None,
        binary_handler: Callable[[Any, str, Any], Any] | None = None,
        iterable_handler: Callable[[Any], Any] | None = None,
    ) -> None:
        self.globals: dict[str, Any] = {} if globals_map is None else dict(globals_map)
        self.stack: list[Any] = []
        self.constants: set[str] = set()
        self.call_handler = call_handler
        self.attribute_handler = attribute_handler
        self.binary_handler = binary_handler
        self.iterable_handler = iterable_handler

    def validate(self, code: CodeObject) -> None:
        for instruction in code.instructions:
            if instruction.op not in OPCODES:
                raise UnsupportedBytecodeError(
                    f"VM does not support opcode '{instruction.op}'"
                )
            if instruction.op in {"LOAD_CONST"}:
                valid = isinstance(instruction.arg, int) and 0 <= instruction.arg < len(
                    code.consts
                )
            elif instruction.op in {
                "LOAD_NAME",
                "STORE_NAME",
                "CONST_STORE",
                "GET_ATTR",
                "KEYWORD_ARG",
            }:
                valid = isinstance(instruction.arg, int) and 0 <= instruction.arg < len(
                    code.names
                )
            elif instruction.op == "MAKE_FUNCTION":
                valid = isinstance(instruction.arg, int) and 0 <= instruction.arg < len(
                    code.functions
                )
            elif instruction.op in {
                "JUMP",
                "JUMP_IF_FALSE",
                "FOR_ITER",
                "REPEAT_INIT",
                "REPEAT_NEXT",
            }:
                valid = isinstance(
                    instruction.arg, int
                ) and 0 <= instruction.arg <= len(code.instructions)
            elif instruction.op in {
                "CALL",
                "PRINT_MANY",
                "FSTRING_BUILD",
                "LIST_BUILD",
            }:
                valid = isinstance(instruction.arg, int) and instruction.arg >= 0
            elif instruction.op == "ASSERT_FAIL":
                valid = True
            elif instruction.op == "BINARY_OP":
                valid = instruction.arg in BINARY_OP_CODES
            elif instruction.op == "UNARY_OP":
                valid = instruction.arg in UNARY_OP_CODES
            else:
                valid = True
            if not valid:
                raise UnsupportedBytecodeError(
                    f"VM cannot execute malformed {instruction.op} instruction"
                )

        for function in code.functions:
            self.validate(function.code)
            for param in function.params:
                if isinstance(param, ParameterCode) and param.default is not None:
                    self.validate(param.default)

    def run(self, code: CodeObject) -> Any:
        self.validate(code)
        self.stack.clear()
        pc = 0
        while pc < len(code.instructions):
            instruction = code.instructions[pc]
            op = instruction.op
            arg = instruction.arg
            _logger.log(
                CORE_LEVEL,
                "VM pc=%d op=%s arg=%r stack=%r",
                pc,
                op,
                arg,
                self.stack,
            )

            if op == "LOAD_CONST":
                self.stack.append(code.consts[arg])
            elif op == "LOAD_NAME":
                name = code.names[arg]
                if name not in self.globals:
                    raise NameError(f"Undefined variable '{name}'")
                self.stack.append(self.globals[name])
            elif op == "STORE_NAME":
                name = code.names[arg]
                self.globals[name] = self.stack.pop()
            elif op == "CONST_STORE":
                name = code.names[arg]
                if name in getattr(self, "constants", set()):
                    raise RuntimeError(f"Cannot reassign constant '{name}'")
                self.globals[name] = self.stack.pop()
                self.constants.add(name)
            elif op == "GET_ATTR":
                target = self.stack.pop()
                name = code.names[arg]
                if self.attribute_handler is not None:
                    self.stack.append(self.attribute_handler(target, name))
                else:
                    self.stack.append(getattr(target, name))
            elif op == "MAKE_FUNCTION":
                function_code = code.functions[arg]
                self.stack.append(
                    BytecodeFunction(
                        function_code,
                        self.globals,
                        self.call_handler,
                        self.attribute_handler,
                        self.binary_handler,
                        self.iterable_handler,
                    )
                )
            elif op == "DECORATE":
                decorator = self.stack.pop()
                target = self.stack.pop()
                self.stack.append(self._call(decorator, [target], {}))
            elif op == "STAR_ARG":
                self.stack.append(_StarPositional(self.stack.pop()))
            elif op == "KEYWORD_ARG":
                self.stack.append(_NamedArgument(code.names[arg], self.stack.pop()))
            elif op == "STAR_KWARG":
                self.stack.append(_StarKeyword(self.stack.pop()))
            elif op == "LIST_BUILD":
                items = self.stack[-arg:] if arg else []
                if arg:
                    del self.stack[-arg:]
                self.stack.append(items)
            elif op == "BINARY_OP":
                right = self.stack.pop()
                left = self.stack.pop()
                if self.binary_handler is not None:
                    self.stack.append(self.binary_handler(left, arg, right))
                else:
                    self.stack.append(self._apply_binary_op(left, arg, right))
            elif op == "UNARY_OP":
                value = self.stack.pop()
                if arg == "+":
                    self.stack.append(+value)
                elif arg == "-":
                    self.stack.append(-value)
                elif arg == "not":
                    self.stack.append(not bool(value))
                else:
                    raise UnsupportedBytecodeError(
                        f"Unsupported unary bytecode operator: {arg}"
                    )
            elif op == "TO_BOOL":
                self.stack.append(bool(self.stack.pop()))
            elif op == "PRINT":
                value = self.stack.pop()
                print(value)
            elif op == "PRINT_MANY":
                values = self.stack[-arg:] if arg else []
                if arg:
                    del self.stack[-arg:]
                print(*values)
            elif op == "FSTRING_BUILD":
                values = self.stack[-arg:] if arg else []
                if arg:
                    del self.stack[-arg:]
                self.stack.append("".join(str(value) for value in values))
            elif op == "AWAIT":
                value = self.stack.pop()
                from .interpreter import AsyncResult, Task

                if isinstance(value, Task):
                    value = value.result()
                elif isinstance(value, AsyncResult):
                    value = value.value
                self.stack.append(value)
            elif op == "POP":
                self.stack.pop()
            elif op == "ASSERT_FAIL":
                raise AssertionError(self.stack.pop())
            elif op == "RETURN":
                return self.stack.pop()
            elif op == "JUMP":
                pc = arg
                continue
            elif op == "JUMP_IF_FALSE":
                if not bool(self.stack.pop()):
                    pc = arg
                    continue
            elif op == "GET_ITER":
                value = self.stack.pop()
                if self.iterable_handler is not None:
                    value = self.iterable_handler(value)
                self.stack.append(iter(value))
            elif op == "FOR_ITER":
                iterator = self.stack[-1]
                try:
                    self.stack.append(next(iterator))
                except StopIteration:
                    self.stack.pop()
                    pc = arg
                    continue
            elif op == "CALL":
                entries = self.stack[-arg:] if arg else []
                if arg:
                    del self.stack[-arg:]
                callee = self.stack.pop()
                args: list[Any] = []
                kwargs: dict[str, Any] = {}
                for entry in entries:
                    if isinstance(entry, _StarPositional):
                        args.extend(entry.value)
                    elif isinstance(entry, _NamedArgument):
                        kwargs[entry.name] = entry.value
                    elif isinstance(entry, _StarKeyword):
                        kwargs.update(entry.value)
                    else:
                        args.append(entry)
                self.stack.append(self._call(callee, args, kwargs))
            elif op == "REPEAT_INIT":
                count = self.stack.pop()
                if not isinstance(count, int):
                    raise TypeError("repeat times expects an integer")
                if count <= 0:
                    pc = arg
                    continue
                self.stack.append(count)
            elif op == "REPEAT_NEXT":
                count = self.stack.pop() - 1
                if count > 0:
                    self.stack.append(count)
                    pc = arg
                    continue
            else:
                raise NotImplementedError(f"Unsupported bytecode op: {op}")

            pc += 1

        return None

    def _apply_binary_op(self, left: Any, op: str, right: Any) -> Any:
        if op == "+":
            return left + right
        if op == "-":
            return left - right
        if op == "*":
            return left * right
        if op == "/":
            return left / right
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
        if op == "??":
            return right if left is None else left
        if op == "in":
            return left in right
        if op == "//":
            return left // right
        if op == "%":
            return left % right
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
        raise NotImplementedError(f"Unsupported binary opcode: {op}")

    def _call(self, callee: Any, args: list[Any], kwargs: dict[str, Any]) -> Any:
        if isinstance(callee, BytecodeFunction):
            return callee.call(args, kwargs)
        if self.call_handler is not None:
            return self.call_handler(callee, args, kwargs)
        if callable(callee):
            return callee(*args, **kwargs)
        raise TypeError("Can only call functions in bytecode")
