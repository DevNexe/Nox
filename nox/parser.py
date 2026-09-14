from __future__ import annotations

import re
from typing import List, Optional

from .ast_nodes import (
    Assign,
    CompoundAssign,
    ConstDef,
    AssignUnpack,
    Assert,
    AssignIndex,
    AssignAttr,
    Binary,
    Call,
    Continue,
    Break,
    Pass,
    ClassDef,
    TraitDef,
    Implement,
    StructDef,
    With,
    Define,
    Param,
    Expr,
    ExprStmt,
    EnumDef,
    FString,
    For,
    GetAttr,
    If,
    ImportFrom,
    ImportModule,
    Index,
    Slice,
    ListLiteral,
    DictLiteral,
    SetLiteral,
    TupleLiteral,
    Lambda,
    Await,
    Literal,
    Match,
    Print,
    Program,
    Return,
    RepeatTimes,
    Try,
    Stmt,
    Unary,
    Var,
    While,
    StructInit,
    Ternary,
)
from .tokens import Token, TokenType
from .errors import NoxSyntaxError
from .lexer import Lexer


class Parser:
    def __init__(self, tokens: List[Token]) -> None:
        self.tokens = tokens
        self.current = 0
        self.bracket_depth = 0

    def parse(self) -> Program:
        statements: List[Stmt] = []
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
            raise NoxSyntaxError("Unexpected token in interpolation", token.line, token.column)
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
        if self._match(TokenType.TRAIT):
            return self._with_loc(self._trait_stmt(), self._previous())
        if self._match(TokenType.ASYNC):
            if self._match(TokenType.DEFINE):
                return self._with_loc(self._define_stmt(is_async=True), self._previous())
            token = self._peek()
            raise NoxSyntaxError("Expected define after async", token.line, token.column)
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
        if self._check(TokenType.IDENT) and self._check_next(TokenType.COMMA):
            names = [self._advance().value]
            while self._match(TokenType.COMMA):
                names.append(self._consume(TokenType.IDENT, "Expected name in unpacking assignment").value)
            self._consume(TokenType.EQ, "Expected '=' after unpacking targets")
            return self._with_loc(AssignUnpack(names, self._expression()), start_token)
        if self._check(TokenType.IDENT) and self._check_next_any(
            TokenType.PLUS_EQ, TokenType.MINUS_EQ, TokenType.STAR_EQ, TokenType.SLASH_EQ, TokenType.INCREMENT
        ):
            name = self._advance().value
            operator = self._advance()
            if operator.type == TokenType.INCREMENT:
                value = Literal(1)
                op = "+"
            else:
                value = self._expression()
                op = operator.value[:-1]
            return self._with_loc(CompoundAssign(name, op, value), start_token)
        if self._match(TokenType.PRINT):
            values: List[Expr] = []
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
                return self._with_loc(AssignIndex(expr.target, expr.index, value), start_token)
            if isinstance(expr, GetAttr):
                return self._with_loc(AssignAttr(expr.target, expr.name, value), start_token)
            token = self._previous()
            raise NoxSyntaxError("Invalid assignment target", token.line, token.column)

        if isinstance(expr, Var) and self._match(TokenType.INCREMENT):
            return self._with_loc(CompoundAssign(expr.name, "+", Literal(1)), start_token)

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
        members: List[tuple[str, Optional[Expr]]] = []
        if self._match(TokenType.NEWLINE):
            self._consume(TokenType.INDENT, "Expected indented enum body")
            while not self._check(TokenType.DEDENT) and not self._is_at_end():
                if self._match(TokenType.NEWLINE, TokenType.SEMICOLON):
                    continue
                member = self._consume(TokenType.IDENT, "Expected enum member name").value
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
            alias = self._consume(TokenType.IDENT, "Expected alias name after 'as'").value
        return ImportModule(module, alias)

    def _from_import_stmt(self) -> Stmt:
        module = self._module_path("Expected module name after from")
        self._consume(TokenType.CONNECT, "Expected 'connect' after module name")
        names: List[tuple[str, Optional[str]]] = []
        name = self._consume(TokenType.IDENT, "Expected name to connect").value
        alias = None
        if self._match(TokenType.AS):
            alias = self._consume(TokenType.IDENT, "Expected alias name after 'as'").value
        names.append((name, alias))
        while self._match(TokenType.COMMA):
            name = self._consume(TokenType.IDENT, "Expected name to connect").value
            alias = None
            if self._match(TokenType.AS):
                alias = self._consume(TokenType.IDENT, "Expected alias name after 'as'").value
            names.append((name, alias))
        return ImportFrom(module, names)

    def _if_stmt(self) -> Stmt:
        condition = self._expression()
        self._consume(TokenType.COLON, "Expected ':' after if condition")
        then_body = self._block()

        elif_parts: List[tuple[Expr, List[Stmt]]] = []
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
        name_token = self._consume(TokenType.IDENT, "Expected loop variable after 'for'")
        self._consume(TokenType.IN, "Expected 'in' after loop variable")
        iterable = self._expression()
        self._consume(TokenType.COLON, "Expected ':' after for expression")
        body = self._block(allow_multiple=False)
        return For(name_token.value, iterable, body, self._loop_else())

    def _loop_else(self) -> Optional[List[Stmt]]:
        if not self._match(TokenType.ELSE):
            return None
        self._consume(TokenType.COLON, "Expected ':' after loop else")
        return self._block(allow_multiple=False)

    def _match_stmt(self) -> Stmt:
        value = self._expression()
        self._consume(TokenType.COLON, "Expected ':' after match expression")
        self._consume(TokenType.NEWLINE, "Expected newline after ':'")
        self._consume(TokenType.INDENT, "Expected indented block after match")
        cases: List[tuple[List[Expr], List[Stmt]]] = []
        while self._match(TokenType.CASE):
            patterns: List[Expr] = [self._expression()]
            while self._match(TokenType.COMMA):
                patterns.append(self._expression())
            self._consume(TokenType.COLON, "Expected ':' after case pattern")
            self._consume(TokenType.NEWLINE, "Expected newline after ':'")
            body = self._block()
            cases.append((patterns, body))
        otherwise_body = None
        if self._match(TokenType.ELSE):
            self._consume(TokenType.COLON, "Expected ':' after else")
            self._consume(TokenType.NEWLINE, "Expected newline after ':'")
            otherwise_body = self._block()
        self._consume(TokenType.DEDENT, "Expected end of match block")
        return Match(value, cases, otherwise_body)

    def _try_stmt(self) -> Stmt:
        self._consume(TokenType.COLON, "Expected ':' after try")
        try_body = self._block()
        except_body = None
        finally_body = None
        if self._match(TokenType.EXCEPT):
            self._consume(TokenType.COLON, "Expected ':' after except")
            except_body = self._block()
        if self._match(TokenType.FINALLY):
            self._consume(TokenType.COLON, "Expected ':' after finally")
            finally_body = self._block()
        if except_body is None and finally_body is None:
            token = self._previous()
            raise NoxSyntaxError("Expected except or finally after try block", token.line, token.column)
        return Try(try_body, except_body, finally_body)

    def _class_stmt(self) -> Stmt:
        name = self._consume(TokenType.IDENT, "Expected class name").value
        parent = None
        if self._match(TokenType.LPAREN):
            parent = self._consume(TokenType.IDENT, "Expected parent class name").value
            self._consume(TokenType.RPAREN, "Expected ')' after parent class")
        self._consume(TokenType.COLON, "Expected ':' after class name")
        methods: List[Define] = []
        traits: List[str] = []
        if self._match(TokenType.NEWLINE):
            self._consume(TokenType.INDENT, "Expected indented class body")
            while not self._check(TokenType.DEDENT) and not self._is_at_end():
                if self._match(TokenType.NEWLINE, TokenType.SEMICOLON):
                    continue
                if self._match(TokenType.IMPLEMENT):
                    trait_name = self._consume(TokenType.IDENT, "Expected trait name").value
                    traits.append(trait_name)
                    continue
                if self._match(TokenType.DEFINE):
                    methods.append(self._define_stmt())
                    continue
                token = self._peek()
                raise NoxSyntaxError("Only define statements are allowed inside class", token.line, token.column)
            self._consume(TokenType.DEDENT, "Expected end of class block")
        else:
            while not self._check(TokenType.NEWLINE) and not self._is_at_end():
                if self._match(TokenType.SEMICOLON):
                    continue
                if not self._check_any(TokenType.IMPLEMENT, TokenType.DEFINE):
                    break
                if self._match(TokenType.IMPLEMENT):
                    trait_name = self._consume(TokenType.IDENT, "Expected trait name").value
                    traits.append(trait_name)
                    continue
                if self._match(TokenType.DEFINE):
                    methods.append(self._define_stmt())
                    continue
        return ClassDef(name, methods, parent=parent, traits=traits)

    def _define_stmt(self, is_async: bool = False, decorators: Optional[List[Expr]] = None) -> Stmt:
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
        decorators: List[Expr] = []
        token = self._previous()
        decorators.append(self._expression())
        self._consume(TokenType.NEWLINE, "Expected newline after decorator")
        while self._match(TokenType.AT):
            decorators.append(self._expression())
            self._consume(TokenType.NEWLINE, "Expected newline after decorator")
        if self._match(TokenType.ASYNC):
            self._consume(TokenType.DEFINE, "Expected define after async")
            return self._with_loc(self._define_stmt(is_async=True, decorators=decorators), token)
        if self._match(TokenType.DEFINE):
            return self._with_loc(self._define_stmt(decorators=decorators), token)
        raise NoxSyntaxError("Expected define after decorator", token.line, token.column)

    def _struct_stmt(self) -> Stmt:
        name = self._consume(TokenType.IDENT, "Expected struct name").value
        self._consume(TokenType.COLON, "Expected ':' after struct name")
        fields: List[str] = []
        if self._match(TokenType.NEWLINE):
            self._consume(TokenType.INDENT, "Expected indented struct body")
            while not self._check(TokenType.DEDENT) and not self._is_at_end():
                if self._match(TokenType.NEWLINE, TokenType.SEMICOLON):
                    continue
                field_name = self._consume(TokenType.IDENT, "Expected field name").value
                self._consume(TokenType.COLON, "Expected ':' after field name")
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
                field_name = self._consume(TokenType.IDENT, "Expected field name").value
                self._consume(TokenType.COLON, "Expected ':' after field name")
                self._consume(TokenType.IDENT, "Expected type name")
                fields.append(field_name)
                if self._match(TokenType.SEMICOLON):
                    continue
                break
        return StructDef(name, fields)

    def _with_stmt(self) -> Stmt:
        expr = self._expression()
        self._consume(TokenType.AS, "Expected 'as' after with expression")
        name = self._consume(TokenType.IDENT, "Expected name after 'as'").value
        self._consume(TokenType.COLON, "Expected ':' after with statement")
        body = self._block(allow_multiple=False)
        return With(expr, name, body)

    def _trait_stmt(self) -> Stmt:
        name = self._consume(TokenType.IDENT, "Expected trait name").value
        self._consume(TokenType.COLON, "Expected ':' after trait name")
        self._consume(TokenType.NEWLINE, "Expected newline after ':'")
        self._consume(TokenType.INDENT, "Expected indented trait body")
        methods: List[str] = []
        while not self._check(TokenType.DEDENT) and not self._is_at_end():
            if self._match(TokenType.NEWLINE):
                continue
            if self._match(TokenType.DEFINE):
                method_name = self._consume(TokenType.IDENT, "Expected method name").value
                self._consume(TokenType.LPAREN, "Expected '(' after method name")
                if not self._check(TokenType.RPAREN):
                    self._consume(TokenType.IDENT, "Expected parameter name")
                    while self._match(TokenType.COMMA):
                        if self._match(TokenType.STAR):
                            self._consume(TokenType.IDENT, "Expected parameter name")
                            break
                        self._consume(TokenType.IDENT, "Expected parameter name")
                self._consume(TokenType.RPAREN, "Expected ')' after parameters")
                self._consume(TokenType.COLON, "Expected ':' after method signature")
                self._consume(TokenType.NEWLINE, "Expected newline after ':'")
                self._block()
                methods.append(method_name)
                continue
            token = self._peek()
            raise NoxSyntaxError("Only define statements are allowed inside trait", token.line, token.column)
        self._consume(TokenType.DEDENT, "Expected end of trait block")
        return TraitDef(name, methods)

    def _return_stmt(self) -> Stmt:
        if self._check(TokenType.NEWLINE):
            return Return(None)
        return Return(self._expression())

    def _block(self, allow_multiple: bool = True, valid_starters: Optional[tuple[TokenType, ...]] = None) -> List[Stmt]:
        if self._match(TokenType.NEWLINE):
            self._consume(TokenType.INDENT, "Expected indented block")
            statements: List[Stmt] = []
            while not self._check(TokenType.DEDENT) and not self._is_at_end():
                if self._match(TokenType.NEWLINE, TokenType.SEMICOLON):
                    continue
                statements.append(self._statement())
            self._consume(TokenType.DEDENT, "Expected end of block")
            return statements

        statements: List[Stmt] = []
        if not allow_multiple:
            if not self._check(TokenType.NEWLINE) and not self._is_at_end():
                statements.append(self._statement())
            while self._match(TokenType.SEMICOLON):
                continue
            return statements

        while not self._check(TokenType.NEWLINE) and not self._check(TokenType.DEDENT) and not self._is_at_end():
            if self._match(TokenType.SEMICOLON):
                continue
            if self._check(TokenType.ELSE) or self._check(TokenType.EXCEPT) or self._check(TokenType.FINALLY) or self._check(TokenType.CASE):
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
            params = self._parse_params()
            self._consume(TokenType.COLON, "Expected ':' after lambda parameters")
            body = self._expression()
            return Lambda(params, body)
        return self._or()

    def _or(self) -> Expr:
        self._skip_newlines()
        expr = self._and()
        while self._match(TokenType.OR):
            op = self._previous().value
            self._skip_newlines()
            right = self._and()
            expr = Binary(expr, op, right)
        if self._match(TokenType.IF):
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
        while self._match(TokenType.EQEQ, TokenType.NEQ, TokenType.NULL_COALESCE):
            op = self._previous().value
            self._skip_newlines()
            right = self._comparison()
            expr = Binary(expr, op, right)
        return expr

    def _comparison(self) -> Expr:
        self._skip_newlines()
        expr = self._term()
        while self._match(TokenType.LT, TokenType.LTE, TokenType.GT, TokenType.GTE, TokenType.IN):
            op = self._previous().value
            self._skip_newlines()
            right = self._term()
            expr = Binary(expr, op, right)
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
        while self._match(TokenType.STAR, TokenType.SLASH):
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
            parts: List[object] = []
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
            expr: Expr = Literal(self._previous().value)
            return self._postfix(expr)
        if self._match(TokenType.TRUE):
            return self._postfix(Literal(True))
        if self._match(TokenType.FALSE):
            return self._postfix(Literal(False))
        if self._match(TokenType.NONE):
            return self._postfix(Literal(None))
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
            items: List[Expr] = []
            self._skip_newlines()
            if not self._check(TokenType.RBRACKET):
                items.append(self._expression())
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
        raise NoxSyntaxError(f"Unexpected token {token.type}", token.line, token.column)

    def _parse_params(self) -> List[Param]:
        params: List[Param] = []
        if self._check(TokenType.RPAREN) or self._check(TokenType.COLON):
            return params
        vararg_seen = False
        while True:
            if self._match(TokenType.STAR):
                if vararg_seen:
                    token = self._previous()
                    raise NoxSyntaxError("Only one vararg parameter is allowed", token.line, token.column)
                name = self._consume(TokenType.IDENT, "Expected parameter name").value
                params.append(Param(name=name, default=None, is_vararg=True))
                vararg_seen = True
            else:
                name = self._consume(TokenType.IDENT, "Expected parameter name").value
                annotation = None
                if self._match(TokenType.COLON):
                    annotation = self._consume(TokenType.IDENT, "Expected parameter type name").value
                default = None
                if self._match(TokenType.EQ):
                    default = self._expression()
                params.append(Param(name=name, default=default, is_vararg=False, annotation=annotation))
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
                args: List[Expr] = []
                keywords: List[tuple[str, Expr]] = []
                self._skip_newlines()
                if not self._check(TokenType.RPAREN):
                    if self._check(TokenType.IDENT) and self._check_next(TokenType.EQ):
                        key = self._advance().value
                        self._advance()
                        keywords.append((key, self._expression()))
                    else:
                        args.append(self._expression())
                    while self._match(TokenType.COMMA):
                        self._skip_newlines()
                        if self._check(TokenType.RPAREN):
                            break
                        if self._check(TokenType.IDENT) and self._check_next(TokenType.EQ):
                            key = self._advance().value
                            self._advance()
                            keywords.append((key, self._expression()))
                        else:
                            args.append(self._expression())
                self._skip_newlines()
                self._consume(TokenType.RPAREN, "Expected ')' after arguments")
                self.bracket_depth -= 1
                expr = self._with_expr_loc(Call(expr, args, keywords), token)
                continue
            if self._match(TokenType.LBRACKET):
                token = self._previous()
                self.bracket_depth += 1
                self._skip_newlines()
                if self._check(TokenType.COLON):
                    self._advance()
                    stop = None
                    self._skip_newlines()
                    if not self._check(TokenType.RBRACKET) and not self._check(TokenType.COLON):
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
                        if not self._check(TokenType.RBRACKET) and not self._check(TokenType.COLON):
                            stop = self._expression()
                        step = None
                        if self._match(TokenType.COLON):
                            self._skip_newlines()
                            if not self._check(TokenType.RBRACKET):
                                step = self._expression()
                        self._skip_newlines()
                        self._consume(TokenType.RBRACKET, "Expected ']' after slice")
                        self.bracket_depth -= 1
                        expr = self._with_expr_loc(Slice(expr, first, stop, step), token)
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
                    raise NoxSyntaxError("Struct literal must start with struct name", token.line, token.column)
                fields: List[tuple[str, Expr]] = []
                self._skip_newlines()
                if not self._check(TokenType.RBRACE):
                    field_name = self._consume(TokenType.IDENT, "Expected field name").value
                    self._consume(TokenType.COLON, "Expected ':' after field name")
                    field_value = self._expression()
                    fields.append((field_name, field_value))
                    while self._match(TokenType.COMMA):
                        self._skip_newlines()
                        if self._check(TokenType.RBRACE):
                            break
                        field_name = self._consume(TokenType.IDENT, "Expected field name").value
                        self._consume(TokenType.COLON, "Expected ':' after field name")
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

    def _module_path(self, message: str) -> List[str]:
        token = self._peek()
        if token.type in {TokenType.IDENT, TokenType.ASYNC}:
            parts = [self._advance().value]
        else:
            raise NoxSyntaxError(message, token.line, token.column)
        while self._match(TokenType.DOT):
            parts.append(self._consume(TokenType.IDENT, "Expected identifier after '.'").value)
        return parts

    def _skip_newlines(self) -> None:
        if self.bracket_depth > 0:
            while self._check(TokenType.NEWLINE):
                self._advance()

    def _with_loc(self, stmt: Stmt, token: Token) -> Stmt:
        setattr(stmt, "line", token.line)
        setattr(stmt, "column", token.column)
        return stmt

    def _with_expr_loc(self, expr: Expr, token: Token) -> Expr:
        setattr(expr, "line", token.line)
        setattr(expr, "column", token.column)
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
        return self.current + 1 < len(self.tokens) and self.tokens[self.current + 1].type in types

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

