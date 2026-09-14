from __future__ import annotations

import hashlib
import pickle
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

from .ast_nodes import Assign, Binary, Call, CompoundAssign, ConstDef, Define, Expr, For, FString, GetAttr, If, Lambda, ListLiteral, Literal, Print, Program, RepeatTimes, Return, Stmt, Ternary, Var, While
from .lexer import Lexer
from .parser import Parser

MAGIC = b"NOXBC1"
VERSION = 2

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
}
BINARY_OP_TO_NAME = {value: key for key, value in BINARY_OP_CODES.items()}


@dataclass(frozen=True)
class Instruction:
    op: str
    arg: Any = None


@dataclass
class CodeObject:
    instructions: List[Instruction]
    consts: List[Any] = field(default_factory=list)
    names: List[str] = field(default_factory=list)
    functions: List["FunctionCode"] = field(default_factory=list)


@dataclass
class FunctionCode:
    name: str
    params: List[str]
    code: CodeObject


class BytecodeCompiler:
    def __init__(self) -> None:
        self.instructions: List[Instruction] = []
        self.consts: List[Any] = []
        self.names: List[str] = []
        self.functions: List[FunctionCode] = []

    def _const_index(self, value: Any) -> int:
        for idx, item in enumerate(self.consts):
            if item == value:
                return idx
        self.consts.append(value)
        return len(self.consts) - 1

    def _name_index(self, name: str) -> int:
        for idx, item in enumerate(self.names):
            if item == name:
                return idx
        self.names.append(name)
        return len(self.names) - 1

    def _emit(self, op: str, arg: Any = None) -> None:
        self.instructions.append(Instruction(op, arg))

    def _patch(self, index: int, target: int) -> None:
        self.instructions[index] = Instruction(self.instructions[index].op, target)

    def compile(self, program: Program) -> CodeObject:
        self.instructions.clear()
        self.consts.clear()
        self.names.clear()
        self.functions.clear()
        for stmt in program.statements:
            self._compile_stmt(stmt)
        return CodeObject(list(self.instructions), list(self.consts), list(self.names), list(self.functions))

    def _compile_stmt(self, stmt: Stmt) -> None:
        if isinstance(stmt, Assign):
            self._compile_expr(stmt.value)
            self._emit("STORE_NAME", self._name_index(stmt.name))
            return
        if isinstance(stmt, CompoundAssign):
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
            self.functions.append(FunctionCode(stmt.name, [param.name for param in stmt.params], nested))
            self._emit("MAKE_FUNCTION", function_index)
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
            self._compile_expr(stmt.count)
            self._emit("REPEAT_INIT", len(self.instructions) + 1)
            start = len(self.instructions)
            for child in stmt.body:
                self._compile_stmt(child)
            self._emit("REPEAT_NEXT", start)
            return
        if isinstance(stmt, For):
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
        raise NotImplementedError(f"Bytecode compiler does not support statement: {type(stmt).__name__}")

    def _compile_expr(self, expr: Expr) -> None:
        if isinstance(expr, Literal):
            self._emit("LOAD_CONST", self._const_index(expr.value))
            return
        if isinstance(expr, Var):
            self._emit("LOAD_NAME", self._name_index(expr.name))
            return
        if isinstance(expr, Binary):
            self._compile_expr(expr.left)
            self._compile_expr(expr.right)
            self._emit("BINARY_OP", expr.op)
            return
        if isinstance(expr, Call):
            self._compile_expr(expr.callee)
            for arg in expr.args:
                self._compile_expr(arg)
            self._emit("CALL", len(expr.args))
            return
        if isinstance(expr, GetAttr):
            self._compile_expr(expr.target)
            self._emit("GET_ATTR", self._name_index(expr.name))
            return
        if isinstance(expr, Lambda):
            nested = BytecodeCompiler().compile(Program([Return(expr.body)]))
            function_index = len(self.functions)
            self.functions.append(FunctionCode("<lambda>", [param.name for param in expr.params], nested))
            self._emit("MAKE_FUNCTION", function_index)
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
        raise NotImplementedError(f"Bytecode compiler does not support expression: {type(expr).__name__}")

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


def _serialize_code(code: CodeObject, version: int = VERSION) -> bytes:
    payload = bytearray()
    payload.extend(MAGIC)
    payload.extend(struct.pack("<B", version))
    payload.extend(struct.pack("<I", len(code.instructions)))
    payload.extend(struct.pack("<I", len(code.consts)))
    payload.extend(struct.pack("<I", len(code.names)))
    if version >= 2:
        payload.extend(struct.pack("<I", len(code.functions)))

    for instruction in code.instructions:
        opcode = OPCODES.get(instruction.op)
        if opcode is None:
            raise ValueError(f"Unknown instruction op: {instruction.op}")
        payload.append(opcode)
        if instruction.op == "BINARY_OP":
            arg = BINARY_OP_CODES.get(str(instruction.arg), 0)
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
        payload.extend(struct.pack("<I", len(function.params)))
        for param in function.params:
            encoded = param.encode("utf-8")
            payload.extend(struct.pack("<I", len(encoded)))
            payload.extend(encoded)
        nested = _serialize_code(function.code, version)
        payload.extend(struct.pack("<I", len(nested)))
        payload.extend(nested)

    return bytes(payload)


def _deserialize_code(blob: bytes) -> CodeObject:
    if not blob.startswith(MAGIC):
        raise ValueError("Invalid .noxc file header")
    offset = len(MAGIC)
    version = struct.unpack_from("<B", blob, offset)[0]
    offset += 1
    if version not in {1, VERSION}:
        raise ValueError(f"Unsupported .noxc version: {version}")

    instruction_count = struct.unpack_from("<I", blob, offset)[0]
    offset += 4
    const_count = struct.unpack_from("<I", blob, offset)[0]
    offset += 4
    name_count = struct.unpack_from("<I", blob, offset)[0]
    offset += 4
    function_count = 0
    if version >= 2:
        function_count = struct.unpack_from("<I", blob, offset)[0]
        offset += 4

    instructions: List[Instruction] = []
    for _ in range(instruction_count):
        opcode = blob[offset]
        offset += 1
        arg = struct.unpack_from("<H", blob, offset)[0]
        offset += 2
        op_name = OPCODE_TO_NAME.get(opcode, "UNKNOWN")
        if op_name == "BINARY_OP":
            arg = BINARY_OP_TO_NAME.get(arg, "+")
        instructions.append(Instruction(op_name, arg))

    consts: List[Any] = []
    for _ in range(const_count):
        value, offset = _decode_scalar(blob, offset)
        consts.append(value)

    names: List[str] = []
    for _ in range(name_count):
        length = struct.unpack_from("<I", blob, offset)[0]
        offset += 4
        names.append(blob[offset : offset + length].decode("utf-8"))
        offset += length

    functions: List[FunctionCode] = []
    for _ in range(function_count):
        name_length = struct.unpack_from("<I", blob, offset)[0]
        offset += 4
        function_name = blob[offset : offset + name_length].decode("utf-8")
        offset += name_length
        param_count = struct.unpack_from("<I", blob, offset)[0]
        offset += 4
        params = []
        for _ in range(param_count):
            length = struct.unpack_from("<I", blob, offset)[0]
            offset += 4
            params.append(blob[offset : offset + length].decode("utf-8"))
            offset += length
        nested_length = struct.unpack_from("<I", blob, offset)[0]
        offset += 4
        nested = _deserialize_code(blob[offset : offset + nested_length])
        offset += nested_length
        functions.append(FunctionCode(function_name, params, nested))

    return CodeObject(instructions=instructions, consts=consts, names=names, functions=functions)


def compile_nox_file(source: str, source_path: str = "program.nox", output_path: str = "program.noxc") -> str:
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tokens = Lexer(source).tokenize()
    program = Parser(tokens).parse()
    code = BytecodeCompiler().compile(program)
    target.write_bytes(_serialize_code(code, 2))
    target.with_suffix(target.suffix + ".sha256").write_text(
        hashlib.sha256(source.encode("utf-8")).hexdigest(), encoding="ascii"
    )
    return str(target)


def is_noxc_current(source: str, source_path: str | Path, bytecode_path: str | Path) -> bool:
    source_file = Path(source_path)
    target = Path(bytecode_path)
    digest_file = target.with_suffix(target.suffix + ".sha256")
    if not target.exists() or not digest_file.exists():
        return False
    try:
        expected = hashlib.sha256(source.encode("utf-8")).hexdigest()
        return digest_file.read_text(encoding="ascii").strip() == expected
    except OSError:
        return False


def load_noxc(path: str | Path) -> CodeObject:
    raw_path = Path(path)
    raw = raw_path.read_bytes()
    if raw.startswith(MAGIC):
        version = struct.unpack_from("<B", raw, len(MAGIC))[0]
        if version == 0:
            return CodeObject(instructions=[], consts=[], names=[])
        return _deserialize_code(raw)

    try:
        payload = pickle.loads(raw)
    except Exception as exc:
        raise TypeError(f"Invalid .noxc payload in '{raw_path}'") from exc

    if isinstance(payload, CodeObject):
        return payload
    if isinstance(payload, dict) and "code" in payload:
        code = payload["code"]
        if isinstance(code, CodeObject):
            return code
    raise TypeError(f"Invalid .noxc payload in '{raw_path}'")


def disassemble(code: CodeObject) -> list[str]:
    lines: list[str] = []
    if not code.instructions:
        return ["<unsupported-or-empty bytecode: script uses constructs not yet compilable>"]
    for idx, instruction in enumerate(code.instructions):
        if instruction.op == "LOAD_CONST":
            value = code.consts[instruction.arg]
            lines.append(f"{idx:02d}: LOAD_CONST {instruction.arg} ; {value!r}")
        elif instruction.op == "LOAD_NAME":
            lines.append(f"{idx:02d}: LOAD_NAME {instruction.arg} ; {code.names[instruction.arg]}")
        elif instruction.op == "STORE_NAME":
            lines.append(f"{idx:02d}: STORE_NAME {instruction.arg} ; {code.names[instruction.arg]}")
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
    closure: Dict[str, Any]

    def call(self, args: List[Any]) -> Any:
        if len(args) != len(self.function_code.params):
            raise TypeError(
                f"{self.function_code.name}() takes {len(self.function_code.params)} arguments"
            )
        local = dict(self.closure)
        local.update(zip(self.function_code.params, args))
        return VirtualMachine(local).run(self.function_code.code)


class VirtualMachine:
    def __init__(self, globals_map: Dict[str, Any] | None = None) -> None:
        self.globals: Dict[str, Any] = {} if globals_map is None else dict(globals_map)
        self.stack: List[Any] = []
        self.constants: set[str] = set()

    def run(self, code: CodeObject) -> Any:
        self.stack.clear()
        pc = 0
        while pc < len(code.instructions):
            instruction = code.instructions[pc]
            op = instruction.op
            arg = instruction.arg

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
                if isinstance(target, str):
                    methods = {
                        "trim": lambda: target.strip(),
                        "contains": lambda value: value in target,
                        "starts_with": lambda value: target.startswith(value),
                        "ends_with": lambda value: target.endswith(value),
                    }
                    if name in methods:
                        self.stack.append(methods[name])
                        pc += 1
                        continue
                self.stack.append(getattr(target, name))
            elif op == "MAKE_FUNCTION":
                function_code = code.functions[arg]
                self.stack.append(BytecodeFunction(function_code, self.globals))
            elif op == "LIST_BUILD":
                items = self.stack[-arg:] if arg else []
                if arg:
                    del self.stack[-arg:]
                self.stack.append(items)
            elif op == "BINARY_OP":
                right = self.stack.pop()
                left = self.stack.pop()
                self.stack.append(self._apply_binary_op(left, arg, right))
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
            elif op == "POP":
                self.stack.pop()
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
                self.stack.append(iter(self.stack.pop()))
            elif op == "FOR_ITER":
                iterator = self.stack[-1]
                try:
                    self.stack.append(next(iterator))
                except StopIteration:
                    self.stack.pop()
                    pc = arg
                    continue
            elif op == "CALL":
                args = self.stack[-arg:] if arg else []
                if arg:
                    del self.stack[-arg:]
                callee = self.stack.pop()
                if isinstance(callee, BytecodeFunction):
                    self.stack.append(callee.call(args))
                elif callable(callee):
                    self.stack.append(callee(*args))
                else:
                    raise TypeError("Can only call functions in bytecode")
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
            return left ** right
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
        raise NotImplementedError(f"Unsupported binary opcode: {op}")
