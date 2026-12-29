from __future__ import annotations

import re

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
from .errors import NoxSyntaxError
from .lexer import Lexer
from .tokens import Token, TokenType


EXPECTED_ALIAS_NAME = "Expected alias name after 'as'"
EXPECTED_TRAIT_NAME = "Expected trait name"
EXPECTED_FIELD_NAME = "Expected field name"
EXPECTED_FIELD_COLON = "Expected ':' after field name"
EXPECTED_PARAMETER_NAME = "Expected parameter name"


class Parser:
    def __init__(self, tokens: list[Token]) -> None:
        self.tokens = tokens
        self.current = 0
        self.bracket_depth = 0

    def parse(self) -> Program:
        statements: list[Stmt] = []
        while not self._is_at_end():
            if self._match(TokenType.NEWLINE, TokenType.SEMICOLON):
                continue
            statements.append(self._statement())
        return Program(statements)

    def parse_expression(self) -> Expr:
        expression = self._expression()
        while self._match(TokenType.NEWLINE):
            pass
        if not self._is_at_end():
            token = self._peek()
            raise NoxSyntaxError("Invalid syntax", token.line, token.column)
        return expression

    def _statement(self) -> Stmt:
        if self._match(TokenType.AT):
            return self._decorated_define()
        if self._match(TokenType.CONNECT):
            return self._with_loc(self._import_stmt(), self._previous())
        if self._match(TokenType.FROM):
            return self._with_loc(self._from_import_stmt(), self._previous())
        if self._match(TokenType.STRUCT):
            return self._with_loc(self._struct_stmt(), self._previous())
        if self._match(TokenType.ENUM):
            return self._with_loc(self._enum_stmt(), self._previous())
        if self._match(TokenType.CONST):
            name = self._consume(TokenType.IDENT, "Expected constant name").value
            self._consume(TokenType.EQ, "Expected '=' after constant name")
            return self._with_loc(ConstDef(name, self._expression()), self._previous())
        if self._match(TokenType.GLOBAL, TokenType.NONLOCAL):
            kind = "global" if self._previous().type == TokenType.GLOBAL else "nonlocal"
            names = [self._consume(TokenType.IDENT, "Expected variable name").value]
            while self._match(TokenType.COMMA):
                names.append(
                    self._consume(TokenType.IDENT, "Expected variable name").value
                )
            return self._with_loc(ScopeDecl(kind, names), self._previous())
        if self._match(TokenType.RAISE):
            value = None if self._check(TokenType.NEWLINE) else self._expression()
            cause = None
            if value is not None and self._match(TokenType.FROM):
                cause = self._expression()
            return self._with_loc(Raise(value, cause), self._previous())
        if self._match(TokenType.YIELD):
            value = None if self._check(TokenType.NEWLINE) else self._expression()
            return self._with_loc(YieldStmt(value), self._previous())
        if self._match(TokenType.TRAIT):
            return self._with_loc(self._trait_stmt(), self._previous())
        if self._match(TokenType.ASYNC):
            if self._match(TokenType.DEFINE):
                return self._with_loc(
                    self._define_stmt(is_async=True), self._previous()
                )
            if self._match(TokenType.WITH):
                return self._with_loc(self._with_stmt(is_async=True), self._previous())
            token = self._peek()
            raise NoxSyntaxError(
                "Expected define after async", token.line, token.column
            )
        if self._match(TokenType.DEFINE):
            return self._with_loc(self._define_stmt(), self._previous())
        if self._match(TokenType.CLASS):
            return self._with_loc(self._class_stmt(), self._previous())
        if self._match(TokenType.WITH):
            return self._with_loc(self._with_stmt(), self._previous())
        if self._match(TokenType.RETURN):
            return self._with_loc(self._return_stmt(), self._previous())
        if self._match(TokenType.ASSERT):
            return self._with_loc(self._assert_stmt(), self._previous())
        if self._match(TokenType.BREAK):
            return self._with_loc(Break(), self._previous())
        if self._match(TokenType.CONTINUE):
            return self._with_loc(Continue(), self._previous())
        if self._match(TokenType.PASS):
            return self._with_loc(Pass(), self._previous())
        if self._match(TokenType.TRY):
            return self._with_loc(self._try_stmt(), self._previous())
        if self._match(TokenType.IF):
            return self._with_loc(self._if_stmt(), self._previous())
        if self._match(TokenType.REPEAT):
            return self._with_loc(self._repeat_stmt(), self._previous())
        if self._match(TokenType.FOR):
            return self._with_loc(self._for_stmt(), self._previous())
        if self._match(TokenType.MATCH):
            return self._with_loc(self._match_stmt(), self._previous())
        return self._simple_stmt()

    def _simple_stmt(self) -> Stmt:
        start_token = self._peek()
        if (
            self._check(TokenType.IDENT) and self._check_next(TokenType.COMMA)
        ) or self._check(TokenType.STAR):
            names: list[str] = []
            star_name = None
            star_index = None
            while True:
                if self._match(TokenType.STAR):
                    if star_name is not None:
                        token = self._previous()
                        raise NoxSyntaxError(
                            "Only one starred target is allowed",
                            token.line,
                            token.column,
                        )
                    star_name = self._consume(
                        TokenType.IDENT, "Expected name after '*' in unpacking"
                    ).value
                    star_index = len(names)
                else:
                    names.append(
                        self._consume(
                            TokenType.IDENT, "Expected name in unpacking assignment"
                        ).value
                    )
                if not self._match(TokenType.COMMA):
                    break
                if self._check(TokenType.EQ):
                    break
            self._consume(TokenType.EQ, "Expected '=' after unpacking targets")
            return self._with_loc(
                AssignUnpack(names, self._expression(), star_name, star_index),
                start_token,
            )
        if self._check(TokenType.IDENT) and self._check_next_any(
            TokenType.PLUS_EQ,
            TokenType.MINUS_EQ,
            TokenType.STAR_EQ,
            TokenType.SLASH_EQ,
            TokenType.FLOOR_DIV_EQ,
            TokenType.MODULO_EQ,
            TokenType.POW_EQ,
            TokenType.AMP_EQ,
            TokenType.PIPE_EQ,
            TokenType.CARET_EQ,
            TokenType.LSHIFT_EQ,
            TokenType.RSHIFT_EQ,
            TokenType.INCREMENT,
        ):
            name = self._advance().value
            operator = self._advance()
            if operator.type == TokenType.INCREMENT:
                value = Literal(1)
                op = "+"
            elif operator.type in {
                TokenType.FLOOR_DIV_EQ,
                TokenType.MODULO_EQ,
                TokenType.POW_EQ,
                TokenType.AMP_EQ,
                TokenType.PIPE_EQ,
                TokenType.CARET_EQ,
                TokenType.LSHIFT_EQ,
                TokenType.RSHIFT_EQ,
            }:
                value = self._expression()
                op = {
                    TokenType.FLOOR_DIV_EQ: "//",
                    TokenType.MODULO_EQ: "%",
                    TokenType.POW_EQ: "**",
                    TokenType.AMP_EQ: "&",
                    TokenType.PIPE_EQ: "|",
                    TokenType.CARET_EQ: "^",
                    TokenType.LSHIFT_EQ: "<<",
                    TokenType.RSHIFT_EQ: ">>",
                }[operator.type]
            else:
                value = self._expression()
                op = operator.value[:-1]
            return self._with_loc(CompoundAssign(name, op, value), start_token)
        if self._match(TokenType.PRINT):
            values: list[Expr] = []
            self._consume(TokenType.LPAREN, "Expected '(' after display")
            if not self._check(TokenType.RPAREN):
                values.append(self._expression())
                while self._match(TokenType.COMMA):
                    values.append(self._expression())
            self._consume(TokenType.RPAREN, "Expected ')' after display arguments")
            return self._with_loc(Print(values), self._previous())

        expr = self._expression()
        if self._match(TokenType.EQ):
            value = self._expression()
            if isinstance(expr, Var):
                return self._with_loc(Assign(expr.name, value), start_token)
            if isinstance(expr, Index):
                return self._with_loc(
                    AssignIndex(expr.target, expr.index, value), start_token
                )
            if isinstance(expr, GetAttr):
                return self._with_loc(
                    AssignAttr(expr.target, expr.name, value), start_token
                )
            token = self._previous()
            raise NoxSyntaxError("Invalid assignment target", token.line, token.column)

        if isinstance(expr, Var) and self._match(TokenType.INCREMENT):
            return self._with_loc(
                CompoundAssign(expr.name, "+", Literal(1)), start_token
            )

        return self._with_loc(ExprStmt(expr), start_token)

    def _assert_stmt(self) -> Stmt:
        condition = self._expression()
        message = None
        if self._match(TokenType.COMMA):
            message = self._expression()
        return Assert(condition, message)

    def _enum_stmt(self) -> Stmt:
        name = self._consume(TokenType.IDENT, "Expected enum name").value
        self._consume(TokenType.COLON, "Expected ':' after enum name")
        members: list[tuple[str, Expr | None]] = []
        if self._match(TokenType.NEWLINE):
            self._consume(TokenType.INDENT, "Expected indented enum body")
            while not self._check(TokenType.DEDENT) and not self._is_at_end():
                if self._match(TokenType.NEWLINE, TokenType.SEMICOLON):
                    continue
                member = self._consume(
                    TokenType.IDENT, "Expected enum member name"
                ).value
                value = None
                if self._match(TokenType.EQ):
                    value = self._expression()
                members.append((member, value))
                if self._check(TokenType.NEWLINE):
                    self._advance()
            self._consume(TokenType.DEDENT, "Expected end of enum block")
        else:
            member = self._consume(TokenType.IDENT, "Expected enum member name").value
            value = self._expression() if self._match(TokenType.EQ) else None
            members.append((member, value))
        return EnumDef(name, members)

    def _import_stmt(self) -> Stmt:
        module = self._module_path("Expected module name after connect")
        alias = None
        if self._match(TokenType.AS):
            alias = self._consume(
                TokenType.IDENT, EXPECTED_ALIAS_NAME
            ).value
        return ImportModule(module, alias)

    def _from_import_stmt(self) -> Stmt:
        module = self._module_path("Expected module name after from")
        self._consume(TokenType.CONNECT, "Expected 'connect' after module name")
        names: list[tuple[str, str | None]] = []
        name = self._consume(TokenType.IDENT, "Expected name to connect").value
        alias = None
        if self._match(TokenType.AS):
            alias = self._consume(
                TokenType.IDENT, EXPECTED_ALIAS_NAME
            ).value
        names.append((name, alias))
        while self._match(TokenType.COMMA):
            name = self._consume(TokenType.IDENT, "Expected name to connect").value
            alias = None
            if self._match(TokenType.AS):
                alias = self._consume(
                    TokenType.IDENT, EXPECTED_ALIAS_NAME
                ).value
            names.append((name, alias))
        return ImportFrom(module, names)

    def _if_stmt(self) -> Stmt:
        condition = self._expression()
        self._consume(TokenType.COLON, "Expected ':' after if condition")
        then_body = self._block()

        elif_parts: list[tuple[Expr, list[Stmt]]] = []
        else_body = None
        while self._match(TokenType.ELSE):
            if self._match(TokenType.IF):
                elif_cond = self._expression()
                self._consume(TokenType.COLON, "Expected ':' after else if condition")
                elif_body = self._block()
                elif_parts.append((elif_cond, elif_body))
                continue
            self._consume(TokenType.COLON, "Expected ':' after else")
            else_body = self._block(allow_multiple=False)
            break

        return If(condition, then_body, elif_parts, else_body)

    def _repeat_stmt(self) -> Stmt:
        if self._match(TokenType.TIMES):
            count = self._expression()
            self._consume(TokenType.COLON, "Expected ':' after repeat times condition")
            body = self._block(allow_multiple=False)
            return RepeatTimes(count, body, self._loop_else())
        condition = self._expression()
        self._consume(TokenType.COLON, "Expected ':' after repeat condition")
        body = self._block(allow_multiple=False)
        return While(condition, body, self._loop_else())

    def _for_stmt(self) -> Stmt:
        name_token = self._consume(
            TokenType.IDENT, "Expected loop variable after 'for'"
        )
        names = [name_token.value]
        while self._match(TokenType.COMMA):
            names.append(
                self._consume(TokenType.IDENT, "Expected loop variable after ','").value
            )
        self._consume(TokenType.IN, "Expected 'in' after loop variable")
        iterable = self._expression()
        self._consume(TokenType.COLON, "Expected ':' after for expression")
        body = self._block(allow_multiple=False)
        return For(name_token.value, iterable, body, self._loop_else(), names)

    def _loop_else(self) -> list[Stmt] | None:
        if not self._match(TokenType.ELSE):
            return None
        self._consume(TokenType.COLON, "Expected ':' after loop else")
        return self._block(allow_multiple=False)

    def _match_stmt(self) -> Stmt:
        value = self._expression()
        self._consume(TokenType.COLON, "Expected ':' after match expression")
        self._consume(TokenType.NEWLINE, "Expected newline after ':'")
        self._consume(TokenType.INDENT, "Expected indented block after match")
        cases: list[tuple[list[Expr], list[Stmt]]] = []
        while self._match(TokenType.CASE):
            patterns: list[Expr] = [self._expression()]
            while self._match(TokenType.COMMA):
                patterns.append(self._expression())
            self._consume(TokenType.COLON, "Expected ':' after case pattern")
            body = self._block()
            cases.append((patterns, body))
        otherwise_body = None
        if self._match(TokenType.ELSE):
            self._consume(TokenType.COLON, "Expected ':' after else")
            otherwise_body = self._block()
        self._consume(TokenType.DEDENT, "Expected end of match block")
        return Match(value, cases, otherwise_body)

    def _try_stmt(self) -> Stmt:
        self._consume(TokenType.COLON, "Expected ':' after try")
        try_body = self._block()
        except_body: list[tuple[Expr | None, str | None, list[Stmt]]] = []
        finally_body = None
        while self._match(TokenType.EXCEPT):
            error_type = None
            error_name = None
            if not self._check(TokenType.COLON):
                error_type = self._expression()
                if self._match(TokenType.AS):
                    error_name = self._consume(
                        TokenType.IDENT, "Expected exception variable"
                    ).value
            self._consume(TokenType.COLON, "Expected ':' after except")
            except_body.append((error_type, error_name, self._block()))
        if self._match(TokenType.FINALLY):
            self._consume(TokenType.COLON, "Expected ':' after finally")
            finally_body = self._block()
        if not except_body and finally_body is None:
            token = self._previous()
            raise NoxSyntaxError(
                "Expected except or finally after try block", token.line, token.column
            )
        return Try(try_body, except_body or None, finally_body)

    def _class_stmt(self) -> Stmt:
        name = self._consume(TokenType.IDENT, "Expected class name").value
        parent = None
        parents: list[str] = []
        if self._match(TokenType.LPAREN):
            parent = self._consume(TokenType.IDENT, "Expected parent class name").value
            parents.append(parent)
            while self._match(TokenType.COMMA):
                parents.append(
                    self._consume(TokenType.IDENT, "Expected parent class name").value
                )
            self._consume(TokenType.RPAREN, "Expected ')' after parent class")
        self._consume(TokenType.COLON, "Expected ':' after class name")
        methods: list[Define] = []
        traits: list[str] = []
        if self._match(TokenType.NEWLINE):
            self._consume(TokenType.INDENT, "Expected indented class body")
            while not self._check(TokenType.DEDENT) and not self._is_at_end():
                if self._match(TokenType.NEWLINE, TokenType.SEMICOLON):
                    continue
                if self._match(TokenType.IMPLEMENT):
                    trait_name = self._consume(
                        TokenType.IDENT, EXPECTED_TRAIT_NAME
                    ).value
                    traits.append(trait_name)
                    continue
                if self._match(TokenType.DEFINE):
                    methods.append(self._define_stmt())
                    continue
                token = self._peek()
                raise NoxSyntaxError(
                    "Only define statements are allowed inside class",
                    token.line,
                    token.column,
                )
            self._consume(TokenType.DEDENT, "Expected end of class block")
        else:
            while not self._check(TokenType.NEWLINE) and not self._is_at_end():
                if self._match(TokenType.SEMICOLON):
                    continue
                if not self._check_any(TokenType.IMPLEMENT, TokenType.DEFINE):
                    break
                if self._match(TokenType.IMPLEMENT):
                    trait_name = self._consume(
                        TokenType.IDENT, EXPECTED_TRAIT_NAME
                    ).value
                    traits.append(trait_name)
                    continue
                if self._match(TokenType.DEFINE):
                    methods.append(self._define_stmt())
                    continue
        return ClassDef(name, methods, parent=parent, parents=parents, traits=traits)

    def _define_stmt(
        self, is_async: bool = False, decorators: list[Expr] | None = None
    ) -> Stmt:
        name = self._consume(TokenType.IDENT, "Expected function name").value
        self._consume(TokenType.LPAREN, "Expected '(' after function name")
        params = self._parse_params()
        self._consume(TokenType.RPAREN, "Expected ')' after parameters")
        if self._match(TokenType.MINUS):
            self._consume(TokenType.GT, "Expected '>' in return annotation")
            self._consume(TokenType.IDENT, "Expected return type name")
        self._consume(TokenType.COLON, "Expected ':' after function signature")
        body = self._block()
        return Define(name, params, body, is_async=is_async, decorators=decorators)

    def _decorated_define(self) -> Stmt:
        decorators: list[Expr] = []
        token = self._previous()
        decorators.append(self._expression())
        self._consume(TokenType.NEWLINE, "Expected newline after decorator")
        while self._match(TokenType.AT):
            decorators.append(self._expression())
            self._consume(TokenType.NEWLINE, "Expected newline after decorator")
        if self._match(TokenType.ASYNC):
            self._consume(TokenType.DEFINE, "Expected define after async")
            return self._with_loc(
                self._define_stmt(is_async=True, decorators=decorators), token
            )
        if self._match(TokenType.DEFINE):
            return self._with_loc(self._define_stmt(decorators=decorators), token)
        raise NoxSyntaxError(
            "Expected define after decorator", token.line, token.column
        )

    def _struct_stmt(self) -> Stmt:
        name = self._consume(TokenType.IDENT, "Expected struct name").value
        self._consume(TokenType.COLON, "Expected ':' after struct name")
        fields: list[str] = []
        if self._match(TokenType.NEWLINE):
            self._consume(TokenType.INDENT, "Expected indented struct body")
            while not self._check(TokenType.DEDENT) and not self._is_at_end():
                if self._match(TokenType.NEWLINE, TokenType.SEMICOLON):
                    continue
                field_name = self._consume(TokenType.IDENT, EXPECTED_FIELD_NAME).value
                self._consume(TokenType.COLON, EXPECTED_FIELD_COLON)
                self._consume(TokenType.IDENT, "Expected type name")
                self._consume(TokenType.NEWLINE, "Expected newline after field")
                fields.append(field_name)
            self._consume(TokenType.DEDENT, "Expected end of struct block")
        else:
            while not self._check(TokenType.NEWLINE) and not self._is_at_end():
                if self._match(TokenType.SEMICOLON):
                    continue
                if not self._check(TokenType.IDENT):
                    break
                field_name = self._consume(TokenType.IDENT, EXPECTED_FIELD_NAME).value
                self._consume(TokenType.COLON, EXPECTED_FIELD_COLON)
                self._consume(TokenType.IDENT, "Expected type name")
                fields.append(field_name)
                if self._match(TokenType.SEMICOLON):
                    continue
                break
        return StructDef(name, fields)

    def _with_stmt(self, is_async: bool = False) -> Stmt:
        items: list[tuple[Expr, str]] = []
        while True:
            expr = self._expression()
            self._consume(TokenType.AS, "Expected 'as' after with expression")
            name = self._consume(TokenType.IDENT, "Expected name after 'as'").value
            items.append((expr, name))
            if not self._match(TokenType.COMMA):
                break
        self._consume(TokenType.COLON, "Expected ':' after with statement")
        body = self._block(allow_multiple=False)
        return With(items[0][0], items[0][1], body, items, is_async)

    def _trait_stmt(self) -> Stmt:
        name = self._consume(TokenType.IDENT, EXPECTED_TRAIT_NAME).value
        self._consume(TokenType.COLON, "Expected ':' after trait name")
        self._consume(TokenType.NEWLINE, "Expected newline after ':'")
        self._consume(TokenType.INDENT, "Expected indented trait body")
        methods: list[str] = []
        while not self._check(TokenType.DEDENT) and not self._is_at_end():
            if self._match(TokenType.NEWLINE):
                continue
            if self._match(TokenType.DEFINE):
                method_name = self._consume(
                    TokenType.IDENT, "Expected method name"
                ).value
                self._consume(TokenType.LPAREN, "Expected '(' after method name")
                if not self._check(TokenType.RPAREN):
                    self._consume(TokenType.IDENT, EXPECTED_PARAMETER_NAME)
                    while self._match(TokenType.COMMA):
                        if self._match(TokenType.STAR):
                            self._consume(TokenType.IDENT, EXPECTED_PARAMETER_NAME)
                            break
                        self._consume(TokenType.IDENT, EXPECTED_PARAMETER_NAME)
                self._consume(TokenType.RPAREN, "Expected ')' after parameters")
                self._consume(TokenType.COLON, "Expected ':' after method signature")
                self._block()
                methods.append(method_name)
                continue
            token = self._peek()
            raise NoxSyntaxError(
                "Only define statements are allowed inside trait",
                token.line,
                token.column,
            )
        self._consume(TokenType.DEDENT, "Expected end of trait block")
        return TraitDef(name, methods)

    def _return_stmt(self) -> Stmt:
        if self._check(TokenType.NEWLINE):
            return Return(None)
        return Return(self._expression())

    def _block(
        self,
        allow_multiple: bool = True,
        valid_starters: tuple[TokenType, ...] | None = None,
    ) -> list[Stmt]:
        if self._match(TokenType.NEWLINE):
            self._consume(TokenType.INDENT, "Expected indented block")
            statements: list[Stmt] = []
            while not self._check(TokenType.DEDENT) and not self._is_at_end():
                if self._match(TokenType.NEWLINE, TokenType.SEMICOLON):
                    continue
                statements.append(self._statement())
            self._consume(TokenType.DEDENT, "Expected end of block")
            return statements

        statements: list[Stmt] = []
        if not allow_multiple:
            if not self._check(TokenType.NEWLINE) and not self._is_at_end():
                statements.append(self._statement())
            while self._match(TokenType.SEMICOLON):
                continue
            return statements

        while (
            not self._check(TokenType.NEWLINE)
            and not self._check(TokenType.DEDENT)
            and not self._is_at_end()
        ):
            if self._match(TokenType.SEMICOLON):
                continue
            if (
                self._check(TokenType.ELSE)
                or self._check(TokenType.EXCEPT)
                or self._check(TokenType.FINALLY)
                or self._check(TokenType.CASE)
            ):
                break
            if valid_starters is not None and not self._check_any(*valid_starters):
                break
            statements.append(self._statement())
        return statements

    def _expression(self) -> Expr:
        if self._check(TokenType.IDENT) and self._check_next(TokenType.ARROW):
            name = self._advance().value
            self._advance()
            return Lambda([Param(name)], self._expression())
        if self._match(TokenType.LAMBDA):
            params = self._parse_params(allow_annotations=False)
            self._consume(TokenType.COLON, "Expected ':' after lambda parameters")
            body = self._expression()
            return Lambda(params, body)
        expr = self._or()
        if self._match(TokenType.WALRUS):
            if not isinstance(expr, Var):
                token = self._previous()
                raise NoxSyntaxError(
                    "Assignment expression requires a variable name",
                    token.line,
                    token.column,
                )
            expr = NamedExpr(expr.name, self._expression())
        return expr

    def _or(self, allow_ternary: bool = True) -> Expr:
        self._skip_newlines()
        expr = self._and()
        while self._match(TokenType.OR):
            op = self._previous().value
            self._skip_newlines()
            right = self._and()
            expr = Binary(expr, op, right)
        if allow_ternary and self._match(TokenType.IF):
            condition = self._or()
            self._consume(TokenType.ELSE, "Expected 'else' in ternary expression")
            expr = Ternary(condition, expr, self._or())
        return expr

    def _and(self) -> Expr:
        self._skip_newlines()
        expr = self._equality()
        while self._match(TokenType.AND):
            op = self._previous().value
            self._skip_newlines()
            right = self._equality()
            expr = Binary(expr, op, right)
        return expr

    def _equality(self) -> Expr:
        self._skip_newlines()
        expr = self._comparison()
        if self._match(TokenType.NULL_COALESCE):
            self._skip_newlines()
            expr = Binary(expr, "??", self._comparison())
        return expr

    def _comparison(self) -> Expr:
        self._skip_newlines()
        first = self._bit_or()
        operands = [first]
        operators: list[str] = []
        while True:
            if self._match(
                TokenType.LT,
                TokenType.LTE,
                TokenType.GT,
                TokenType.GTE,
                TokenType.IN,
                TokenType.IS,
                TokenType.EQEQ,
                TokenType.NEQ,
            ):
                op = self._previous().value
                if op == "is" and self._match(TokenType.NOT):
                    op = "is not"
            elif self._check(TokenType.NOT) and self._check_next(TokenType.IN):
                self._advance()
                self._advance()
                op = "not in"
            else:
                break
            self._skip_newlines()
            operators.append(op)
            operands.append(self._bit_or())
        if not operators:
            return first
        if len(operators) == 1:
            return Binary(operands[0], operators[0], operands[1])
        return CompareChain(operands, operators)

    def _bit_or(self) -> Expr:
        expr = self._bit_xor()
        while self._match(TokenType.PIPE):
            self._skip_newlines()
            expr = Binary(expr, "|", self._bit_xor())
        return expr

    def _bit_xor(self) -> Expr:
        expr = self._bit_and()
        while self._match(TokenType.CARET):
            self._skip_newlines()
            expr = Binary(expr, "^", self._bit_and())
        return expr

    def _bit_and(self) -> Expr:
        expr = self._shift()
        while self._match(TokenType.AMP):
            self._skip_newlines()
            expr = Binary(expr, "&", self._shift())
        return expr

    def _shift(self) -> Expr:
        expr = self._term()
        while self._match(TokenType.LSHIFT, TokenType.RSHIFT):
            op = self._previous().value
            self._skip_newlines()
            expr = Binary(expr, op, self._term())
        return expr

    def _term(self) -> Expr:
        self._skip_newlines()
        expr = self._factor()
        while self._match(TokenType.PLUS, TokenType.MINUS):
            op = self._previous().value
            self._skip_newlines()
            right = self._factor()
            expr = Binary(expr, op, right)
        return expr

    def _factor(self) -> Expr:
        self._skip_newlines()
        expr = self._power()
        while self._match(
            TokenType.STAR, TokenType.SLASH, TokenType.FLOOR_DIV, TokenType.MODULO
        ):
            op = self._previous().value
            self._skip_newlines()
            right = self._power()
            expr = Binary(expr, op, right)
        return expr

    def _power(self) -> Expr:
        expr = self._unary()
        if self._match(TokenType.POW):
            expr = Binary(expr, "**", self._power())
        return expr

    def _unary(self) -> Expr:
        self._skip_newlines()
        if self._match(TokenType.AWAIT):
            expr = self._unary()
            return Await(expr)
        if self._match(TokenType.MINUS, TokenType.PLUS, TokenType.NOT):
            op = self._previous().value
            right = self._unary()
            return Unary(op, right)
        return self._primary()

    def _primary(self) -> Expr:
        if self._match(TokenType.FSTRING):
            raw = self._previous().value
            parts: list[object] = []
            cursor = 0
            for match in re.finditer(r"\{([^{}]+)\}", raw):
                if match.start() > cursor:
                    parts.append(raw[cursor : match.start()])
                expression_tokens = Lexer(match.group(1)).tokenize()
                parts.append(Parser(expression_tokens).parse_expression())
                cursor = match.end()
            if cursor < len(raw):
                parts.append(raw[cursor:])
            return self._postfix(FString(parts))
        if self._match(TokenType.NUMBER, TokenType.STRING):
            value = self._previous().value
            while self._match(TokenType.STRING):
                value += self._previous().value
            expr: Expr = Literal(value)
            return self._postfix(expr)
        if self._match(TokenType.TRUE):
            return self._postfix(Literal(True))
        if self._match(TokenType.FALSE):
            return self._postfix(Literal(False))
        if self._match(TokenType.NONE):
            return self._postfix(Literal(None))
        if self._match(TokenType.ENUM):
            expr = Var("enum")
            return self._postfix(expr)
        if self._match(TokenType.IDENT):
            expr = Var(self._previous().value)
            return self._postfix(expr)
        if self._match(TokenType.INPUT):
            expr = Var("input")
            return self._postfix(expr)
        if self._match(TokenType.LEN):
            expr = Var("len")
            return self._postfix(expr)
        if self._match(TokenType.LPAREN):
            self.bracket_depth += 1
            self._skip_newlines()
            if self._check(TokenType.RPAREN):
                self._consume(TokenType.RPAREN, "Expected ')'")
                self.bracket_depth -= 1
                return self._postfix(TupleLiteral([]))
            expr = self._expression()
            self._skip_newlines()
            if self._check(TokenType.FOR) or (
                self._check(TokenType.ASYNC) and self._check_next(TokenType.FOR)
            ):
                comp = self._parse_comprehension("generator", expr, None)
                self._skip_newlines()
                self._consume(
                    TokenType.RPAREN, "Expected ')' after generator expression"
                )
                self.bracket_depth -= 1
                return self._postfix(comp)
            if self._match(TokenType.COMMA):
                items = [expr]
                self._skip_newlines()
                if not self._check(TokenType.RPAREN):
                    items.append(self._expression())
                    while self._match(TokenType.COMMA):
                        self._skip_newlines()
                        if self._check(TokenType.RPAREN):
                            break
                        items.append(self._expression())
                self._skip_newlines()
                self._consume(TokenType.RPAREN, "Expected ')' after tuple")
                self.bracket_depth -= 1
                return self._postfix(TupleLiteral(items))
            self._skip_newlines()
            self._consume(TokenType.RPAREN, "Expected ')' after expression")
            self.bracket_depth -= 1
            return self._postfix(expr)
        if self._match(TokenType.LBRACE):
            self.bracket_depth += 1
            self._skip_newlines()
            if self._check(TokenType.RBRACE):
                self._consume(TokenType.RBRACE, "Expected '}'")
                self.bracket_depth -= 1
                return self._postfix(DictLiteral([]))
            first = self._expression()
            self._skip_newlines()
            if self._match(TokenType.COLON):
                value = self._expression()
                if self._check(TokenType.FOR) or (
                    self._check(TokenType.ASYNC) and self._check_next(TokenType.FOR)
                ):
                    comp = self._parse_comprehension("dict", value, first)
                    self._skip_newlines()
                    self._consume(
                        TokenType.RBRACE, "Expected '}' after dict comprehension"
                    )
                    self.bracket_depth -= 1
                    return self._postfix(comp)
                items = [(first, value)]
                while self._match(TokenType.COMMA):
                    self._skip_newlines()
                    if self._check(TokenType.RBRACE):
                        break
                    key = self._expression()
                    self._consume(TokenType.COLON, "Expected ':' after dict key")
                    value = self._expression()
                    items.append((key, value))
                self._skip_newlines()
                self._consume(TokenType.RBRACE, "Expected '}' after dict")
                self.bracket_depth -= 1
                return self._postfix(DictLiteral(items))
            if self._check(TokenType.FOR) or (
                self._check(TokenType.ASYNC) and self._check_next(TokenType.FOR)
            ):
                comp = self._parse_comprehension("set", first, None)
                self._skip_newlines()
                self._consume(TokenType.RBRACE, "Expected '}' after set comprehension")
                self.bracket_depth -= 1
                return self._postfix(comp)
            items = [first]
            while self._match(TokenType.COMMA):
                self._skip_newlines()
                if self._check(TokenType.RBRACE):
                    break
                items.append(self._expression())
            self._skip_newlines()
            self._consume(TokenType.RBRACE, "Expected '}' after set")
            self.bracket_depth -= 1
            return self._postfix(SetLiteral(items))
        if self._match(TokenType.LBRACKET):
            self.bracket_depth += 1
            items: list[Expr] = []
            self._skip_newlines()
            if not self._check(TokenType.RBRACKET):
                first = self._expression()
                if self._check(TokenType.FOR) or (
                    self._check(TokenType.ASYNC) and self._check_next(TokenType.FOR)
                ):
                    comp = self._parse_comprehension("list", first, None)
                    self._skip_newlines()
                    self._consume(
                        TokenType.RBRACKET, "Expected ']' after list comprehension"
                    )
                    self.bracket_depth -= 1
                    return self._postfix(comp)
                items.append(first)
                while self._match(TokenType.COMMA):
                    self._skip_newlines()
                    if self._check(TokenType.RBRACKET):
                        break
                    items.append(self._expression())
            self._skip_newlines()
            self._consume(TokenType.RBRACKET, "Expected ']' after list literal")
            self.bracket_depth -= 1
            return self._postfix(ListLiteral(items))
        token = self._peek()
        raise NoxSyntaxError("Invalid syntax", token.line, token.column)

    def _parse_comprehension(
        self, kind: str, value: Expr, key: Expr | None
    ) -> Comprehension:
        clauses: list[tuple[str, Expr, list[Expr], bool]] = []
        while True:
            is_async = self._match(TokenType.ASYNC)
            self._consume(TokenType.FOR, "Expected 'for' in comprehension")
            name = self._consume(
                TokenType.IDENT, "Expected comprehension variable"
            ).value
            self._consume(TokenType.IN, "Expected 'in' in comprehension")
            iterable = self._or(allow_ternary=False)
            filters: list[Expr] = []
            while self._match(TokenType.IF):
                filters.append(self._expression())
            clauses.append((name, iterable, filters, is_async))
            if not self._check(TokenType.FOR) and not (
                self._check(TokenType.ASYNC) and self._check_next(TokenType.FOR)
            ):
                break
        return Comprehension(kind, value, key, clauses)

    def _parse_params(self, allow_annotations: bool = True) -> list[Param]:
        params: list[Param] = []
        if self._check(TokenType.RPAREN) or self._check(TokenType.COLON):
            return params
        vararg_seen = False
        kwonly = False
        while True:
            if self._match(TokenType.POW):
                name = self._consume(
                    TokenType.IDENT, "Expected keyword argument name after '**'"
                ).value
                params.append(Param(name=name, is_kwarg=True, is_kwonly=True))
                kwonly = True
            elif self._match(TokenType.STAR):
                if self._check(TokenType.COMMA) or self._check(TokenType.RPAREN):
                    kwonly = True
                    if not self._match(TokenType.COMMA):
                        break
                    continue
                if vararg_seen:
                    token = self._previous()
                    raise NoxSyntaxError(
                        "Only one vararg parameter is allowed", token.line, token.column
                    )
                name = self._consume(TokenType.IDENT, EXPECTED_PARAMETER_NAME).value
                params.append(Param(name=name, default=None, is_vararg=True))
                vararg_seen = True
                kwonly = True
            else:
                name = self._consume(TokenType.IDENT, EXPECTED_PARAMETER_NAME).value
                annotation = None
                if allow_annotations and self._match(TokenType.COLON):
                    annotation = self._consume(
                        TokenType.IDENT, "Expected parameter type name"
                    ).value
                default = None
                if self._match(TokenType.EQ):
                    default = self._expression()
                params.append(
                    Param(
                        name=name,
                        default=default,
                        is_vararg=False,
                        annotation=annotation,
                        is_kwonly=kwonly,
                    )
                )
            if not self._match(TokenType.COMMA):
                break
            if self._check(TokenType.RPAREN):
                break
        return params

    def _postfix(self, expr: Expr) -> Expr:
        while True:
            if self._match(TokenType.LPAREN):
                token = self._previous()
                self.bracket_depth += 1
                args: list[Expr] = []
                keywords: list[tuple[str, Expr]] = []
                star_args: list[Expr] = []
                star_kwargs: list[Expr] = []
                self._skip_newlines()
                if not self._check(TokenType.RPAREN):
                    if self._match(TokenType.STAR):
                        star_args.append(self._expression())
                    elif self._match(TokenType.POW):
                        star_kwargs.append(self._expression())
                    elif self._check(TokenType.IDENT) and self._check_next(
                        TokenType.EQ
                    ):
                        key = self._advance().value
                        self._advance()
                        keywords.append((key, self._expression()))
                    else:
                        args.append(self._expression())
                    while self._match(TokenType.COMMA):
                        self._skip_newlines()
                        if self._check(TokenType.RPAREN):
                            break
                        if self._match(TokenType.STAR):
                            star_args.append(self._expression())
                        elif self._match(TokenType.POW):
                            star_kwargs.append(self._expression())
                        elif self._check(TokenType.IDENT) and self._check_next(
                            TokenType.EQ
                        ):
                            key = self._advance().value
                            self._advance()
                            keywords.append((key, self._expression()))
                        else:
                            args.append(self._expression())
                self._skip_newlines()
                self._consume(TokenType.RPAREN, "Expected ')' after arguments")
                self.bracket_depth -= 1
                expr = self._with_expr_loc(
                    Call(expr, args, keywords, star_args, star_kwargs), token
                )
                continue
            if self._match(TokenType.LBRACKET):
                token = self._previous()
                self.bracket_depth += 1
                self._skip_newlines()
                if self._check(TokenType.COLON):
                    self._advance()
                    stop = None
                    self._skip_newlines()
                    if not self._check(TokenType.RBRACKET) and not self._check(
                        TokenType.COLON
                    ):
                        stop = self._expression()
                    step = None
                    if self._match(TokenType.COLON):
                        self._skip_newlines()
                        if not self._check(TokenType.RBRACKET):
                            step = self._expression()
                    self._skip_newlines()
                    self._consume(TokenType.RBRACKET, "Expected ']' after slice")
                    self.bracket_depth -= 1
                    expr = self._with_expr_loc(Slice(expr, None, stop, step), token)
                else:
                    first = self._expression()
                    self._skip_newlines()
                    if self._match(TokenType.COLON):
                        self._skip_newlines()
                        stop = None
                        if not self._check(TokenType.RBRACKET) and not self._check(
                            TokenType.COLON
                        ):
                            stop = self._expression()
                        step = None
                        if self._match(TokenType.COLON):
                            self._skip_newlines()
                            if not self._check(TokenType.RBRACKET):
                                step = self._expression()
                        self._skip_newlines()
                        self._consume(TokenType.RBRACKET, "Expected ']' after slice")
                        self.bracket_depth -= 1
                        expr = self._with_expr_loc(
                            Slice(expr, first, stop, step), token
                        )
                    else:
                        self._skip_newlines()
                        self._consume(TokenType.RBRACKET, "Expected ']' after index")
                        self.bracket_depth -= 1
                        expr = self._with_expr_loc(Index(expr, first), token)
                continue
            if self._match(TokenType.DOT):
                token = self._previous()
                name = self._consume(TokenType.IDENT, "Expected attribute name").value
                expr = self._with_expr_loc(GetAttr(expr, name), token)
                continue
            if self._match(TokenType.LBRACE):
                token = self._previous()
                self.bracket_depth += 1
                if not isinstance(expr, Var):
                    self.bracket_depth -= 1
                    raise NoxSyntaxError(
                        "Struct literal must start with struct name",
                        token.line,
                        token.column,
                    )
                fields: list[tuple[str, Expr]] = []
                self._skip_newlines()
                if not self._check(TokenType.RBRACE):
                    field_name = self._consume(
                        TokenType.IDENT, EXPECTED_FIELD_NAME
                    ).value
                    self._consume(TokenType.COLON, EXPECTED_FIELD_COLON)
                    field_value = self._expression()
                    fields.append((field_name, field_value))
                    while self._match(TokenType.COMMA):
                        self._skip_newlines()
                        if self._check(TokenType.RBRACE):
                            break
                        field_name = self._consume(
                            TokenType.IDENT, EXPECTED_FIELD_NAME
                        ).value
                        self._consume(TokenType.COLON, EXPECTED_FIELD_COLON)
                        field_value = self._expression()
                        fields.append((field_name, field_value))
                self._skip_newlines()
                self._consume(TokenType.RBRACE, "Expected '}' after struct literal")
                self.bracket_depth -= 1
                expr = self._with_expr_loc(StructInit(expr.name, fields), token)
                continue
            break
        return expr

    def _check_next_next(self, t: TokenType) -> bool:
        if self.current + 2 >= len(self.tokens):
            return False
        return self.tokens[self.current + 2].type == t

    def _check_next_next_next(self, t: TokenType) -> bool:
        if self.current + 3 >= len(self.tokens):
            return False
        return self.tokens[self.current + 3].type == t

    def _module_path(self, message: str) -> list[str]:
        token = self._peek()
        if token.type == TokenType.DOT:
            dots = 0
            while self._match(TokenType.DOT):
                dots += 1
            parts = ["." * dots]
            if self._check(TokenType.IDENT):
                parts.append(self._advance().value)
                while self._match(TokenType.DOT):
                    parts.append(
                        self._consume(
                            TokenType.IDENT, "Expected identifier after '.'"
                        ).value
                    )
            return parts
        if token.type in {TokenType.IDENT, TokenType.ASYNC}:
            parts = [self._advance().value]
        else:
            raise NoxSyntaxError(message, token.line, token.column)
        while self._match(TokenType.DOT):
            parts.append(
                self._consume(TokenType.IDENT, "Expected identifier after '.'").value
            )
        return parts

    def _skip_newlines(self) -> None:
        if self.bracket_depth > 0:
            while self._check(TokenType.NEWLINE):
                self._advance()

    def _with_loc(self, stmt: Stmt, token: Token) -> Stmt:
        stmt.line = token.line
        stmt.column = token.column
        return stmt

    def _with_expr_loc(self, expr: Expr, token: Token) -> Expr:
        expr.line = token.line
        expr.column = token.column
        return expr

    def _check_any(self, *types: TokenType) -> bool:
        if self._is_at_end():
            return False
        return self._peek().type in types

    def _match(self, *types: TokenType) -> bool:
        for t in types:
            if self._check(t):
                self._advance()
                return True
        return False

    def _consume(self, t: TokenType, message: str) -> Token:
        if self._check(t):
            return self._advance()
        token = self._peek()
        raise NoxSyntaxError(message, token.line, token.column)

    def _check(self, t: TokenType) -> bool:
        if self._is_at_end():
            return False
        return self._peek().type == t

    def _check_next(self, t: TokenType) -> bool:
        if self.current + 1 >= len(self.tokens):
            return False
        return self.tokens[self.current + 1].type == t

    def _check_next_any(self, *types: TokenType) -> bool:
        return (
            self.current + 1 < len(self.tokens)
            and self.tokens[self.current + 1].type in types
        )

    def _advance(self) -> Token:
        if not self._is_at_end():
            self.current += 1
        return self._previous()

    def _is_at_end(self) -> bool:
        return self._peek().type == TokenType.EOF

    def _peek(self) -> Token:
        return self.tokens[self.current]

    def _previous(self) -> Token:
        return self.tokens[self.current - 1]
