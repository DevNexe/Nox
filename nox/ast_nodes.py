from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class Program:
    statements: list[Stmt]


class Stmt:
    pass


@dataclass
class Assign(Stmt):
    name: str
    value: Expr


@dataclass
class CompoundAssign(Stmt):
    name: str
    op: str
    value: Expr


@dataclass
class ConstDef(Stmt):
    name: str
    value: Expr


@dataclass
class AssignUnpack(Stmt):
    names: list[str]
    value: Expr
    star_name: str | None = None
    star_index: int | None = None


@dataclass
class ScopeDecl(Stmt):
    kind: str
    names: list[str]


@dataclass
class Raise(Stmt):
    value: Expr | None
    cause: Expr | None = None


@dataclass
class YieldStmt(Stmt):
    value: Expr | None


@dataclass
class Assert(Stmt):
    condition: Expr
    message: Expr | None = None


@dataclass
class EnumDef(Stmt):
    name: str
    members: list[tuple[str, Expr | None]]


@dataclass
class Print(Stmt):
    values: list[Expr]


@dataclass
class ExprStmt(Stmt):
    expr: Expr


@dataclass
class If(Stmt):
    condition: Expr
    then_body: list[Stmt]
    elif_parts: list[tuple[Expr, list[Stmt]]]
    else_body: list[Stmt] | None


@dataclass
class While(Stmt):
    condition: Expr
    body: list[Stmt]
    else_body: list[Stmt] | None = None


@dataclass
class For(Stmt):
    name: str
    iterable: Expr
    body: list[Stmt]
    else_body: list[Stmt] | None = None
    names: list[str] | None = None


@dataclass
class Match(Stmt):
    value: Expr
    cases: list[tuple[list[Expr], list[Stmt]]]
    otherwise: list[Stmt] | None


@dataclass
class Return(Stmt):
    value: Expr | None


@dataclass
class Define(Stmt):
    name: str
    params: list[Param]
    body: list[Stmt]
    is_async: bool = False
    decorators: list[Expr] | None = None


@dataclass
class Break(Stmt):
    pass


@dataclass
class Continue(Stmt):
    pass


@dataclass
class Pass(Stmt):
    pass


@dataclass
class AssignIndex(Stmt):
    target: Expr
    index: Expr
    value: Expr


@dataclass
class RepeatTimes(Stmt):
    count: Expr
    body: list[Stmt]
    else_body: list[Stmt] | None = None


@dataclass
class Try(Stmt):
    try_body: list[Stmt]
    except_body: list[tuple[Expr | None, str | None, list[Stmt]]] | None
    finally_body: list[Stmt] | None


@dataclass
class ClassDef(Stmt):
    name: str
    methods: list[Define]
    parent: str | None = None
    parents: list[str] | None = None
    traits: list[str] | None = None


@dataclass
class AssignAttr(Stmt):
    target: Expr
    name: str
    value: Expr


@dataclass
class ImportModule(Stmt):
    module: list[str]
    alias: str | None


@dataclass
class ImportFrom(Stmt):
    module: list[str]
    names: list[tuple[str, str | None]]


@dataclass
class TraitDef(Stmt):
    name: str
    methods: list[str]


@dataclass
class Implement(Stmt):
    trait_name: str


@dataclass
class StructDef(Stmt):
    name: str
    fields: list[str]


@dataclass
class With(Stmt):
    expr: Expr
    name: str
    body: list[Stmt]
    items: list[tuple[Expr, str]] | None = None
    is_async: bool = False


class Expr:
    pass


@dataclass
class Binary(Expr):
    left: Expr
    op: str
    right: Expr


@dataclass
class Ternary(Expr):
    condition: Expr
    then_expr: Expr
    else_expr: Expr


@dataclass
class Unary(Expr):
    op: str
    expr: Expr


@dataclass
class Literal(Expr):
    value: Any


@dataclass
class Var(Expr):
    name: str


@dataclass
class Call(Expr):
    callee: Expr
    args: list[Expr]
    keywords: list[tuple[str, Expr]] | None = None
    star_args: list[Expr] | None = None
    star_kwargs: list[Expr] | None = None


@dataclass
class NamedExpr(Expr):
    name: str
    value: Expr


@dataclass
class CompareChain(Expr):
    operands: list[Expr]
    operators: list[str]


@dataclass
class Starred(Expr):
    expr: Expr
    is_keyword: bool = False


@dataclass
class Comprehension(Expr):
    kind: str
    value: Expr
    key: Expr | None
    clauses: list[tuple[str, Expr, list[Expr], bool]]


@dataclass
class ListLiteral(Expr):
    items: list[Expr]


@dataclass
class Index(Expr):
    target: Expr
    index: Expr


@dataclass
class Slice(Expr):
    target: Expr
    start: Expr | None
    stop: Expr | None
    step: Expr | None = None


@dataclass
class DictLiteral(Expr):
    items: list[tuple[Expr, Expr]]


@dataclass
class SetLiteral(Expr):
    items: list[Expr]


@dataclass
class TupleLiteral(Expr):
    items: list[Expr]


@dataclass
class Lambda(Expr):
    params: list[Param]
    body: Expr


@dataclass
class FString(Expr):
    parts: list[Any]


@dataclass
class Await(Expr):
    expr: Expr


@dataclass
class Param:
    name: str
    default: Expr | None = None
    is_vararg: bool = False
    annotation: str | None = None
    is_kwarg: bool = False
    is_kwonly: bool = False


@dataclass
class GetAttr(Expr):
    target: Expr
    name: str


@dataclass
class StructInit(Expr):
    name: str
    fields: list[tuple[str, Expr]]
