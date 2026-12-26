from __future__ import annotations

from dataclasses import fields, is_dataclass
from typing import Any

from .ast_nodes import Program, Var

BUILTIN_NAMES = {
    "input",
    "argv",
    "len",
    "length",
    "type",
    "istype",
    "sort",
    "sum",
    "enum",
    "min",
    "max",
    "round",
    "int",
    "float",
    "str",
    "bool",
    "list",
    "dict",
    "set",
    "tuple",
    "Exception",
    "ValueError",
    "TypeError",
    "RuntimeError",
    "IndexError",
    "KeyError",
    "ZeroDivisionError",
    "FileNotFoundError",
    "range",
    "any",
    "all",
    "enumerate",
    "zip",
    "sleep",
    "open",
    "create_task",
    "gather",
    "run_async",
    "none",
    "parent",
    "math",
    "string",
    "time",
    "json",
    "fs",
    "os",
    "random",
    "datetime",
    "path",
    "http",
    "async",
    "Async",
    "asyncio",
    "asyncIO",
    "threads",
    "Threads",
    "threading",
    "process",
    "compiler",
    "clib",
    "collections",
    "regex",
}


def undefined_names(program: Program) -> list[tuple[str, int | None]]:
    """Return likely unresolved identifiers using a conservative whole-file scope."""
    definitions = set(BUILTIN_NAMES)
    references: list[tuple[str, int | None]] = []

    def visit(value: Any) -> None:
        if isinstance(value, Var):
            references.append((value.name, getattr(value, "line", None)))
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                visit(item)
            return
        if not is_dataclass(value):
            return

        kind = type(value).__name__
        if kind in {"Assign", "ConstDef", "Define", "StructDef", "TraitDef", "EnumDef"}:
            definitions.add(value.name)
        elif kind == "ClassDef":
            definitions.add(value.name)
            references.extend(
                (name, getattr(value, "line", None))
                for name in (value.parents or ([value.parent] if value.parent else []))
            )
            references.extend(
                (name, getattr(value, "line", None)) for name in (value.traits or [])
            )
        elif kind == "CompoundAssign":
            references.append((value.name, getattr(value, "line", None)))
        elif kind == "AssignUnpack":
            definitions.update(value.names)
            if value.star_name:
                definitions.add(value.star_name)
        elif kind == "For":
            definitions.update(value.names or [value.name])
        elif kind == "ImportModule":
            definitions.add(value.alias or value.module[-1])
        elif kind == "ImportFrom":
            definitions.update(alias or name for name, alias in value.names)
        elif kind == "NamedExpr":
            definitions.add(value.name)
        elif kind == "With":
            definitions.update(
                name for _, name in (value.items or [(value.expr, value.name)])
            )
        elif kind == "Try":
            definitions.update(name for _, name, _ in (value.except_body or []) if name)
        elif kind == "Param":
            definitions.add(value.name)
        elif kind == "Implement":
            references.append((value.trait_name, getattr(value, "line", None)))
        elif kind == "StructInit":
            references.append((value.name, getattr(value, "line", None)))
        elif kind == "ScopeDecl":
            references.extend(
                (name, getattr(value, "line", None)) for name in value.names
            )

        for field in fields(value):
            visit(getattr(value, field.name))

    visit(program)
    return sorted(
        {(name, line) for name, line in references if name not in definitions},
        key=lambda item: (item[1] or 0, item[0]),
    )
