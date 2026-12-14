"""Arithmetic-only expression evaluator for template tools.

Allowed: numbers, {param} references (replaced by their numeric value before parsing), + - * / // % **,
parentheses, unary minus, comparisons (< <= > >= == !=, giving 1 or 0) and round/min/max/abs.
Nothing else parses: no names, attributes, calls to anything else, subscripts, strings or comprehensions.
"""
from __future__ import annotations

import ast
import operator
import re

_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow}
_UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos}
_CMP = {ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
        ast.Eq: operator.eq, ast.NotEq: operator.ne}
_FUNCS = {"round": round, "min": min, "max": max, "abs": abs}
_PH = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
MAX_LEN = 300


class ExprError(ValueError):
    pass


def evaluate(expr: str, values: dict) -> float:
    if len(expr) > MAX_LEN:
        raise ExprError("expression too long")

    def sub(m):
        name = m.group(1)
        if name not in values:
            raise ExprError(f"unknown input {name!r}")
        v = values[name]
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise ExprError(f"input {name!r} is not a number") from None
        return f"({v!r})"

    source = _PH.sub(sub, expr)
    try:
        tree = ast.parse(source, mode="eval")
    except SyntaxError as exc:
        raise ExprError(f"not a valid arithmetic expression: {exc.msg}") from None
    return _eval(tree.body)


def _eval(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
        left, right = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and (abs(right) > 100 or abs(left) > 1e6):
            raise ExprError("power too large")
        try:
            return _BIN[type(node.op)](left, right)
        except ZeroDivisionError:
            raise ExprError("division by zero") from None
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _CMP:
        return int(_CMP[type(node.ops[0])](_eval(node.left), _eval(node.comparators[0])))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _UNARY[type(node.op)](_eval(node.operand))
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS
            and not node.keywords and 1 <= len(node.args) <= 4):
        return _FUNCS[node.func.id](*[_eval(a) for a in node.args])
    raise ExprError(f"{type(node).__name__} is not allowed in an expression")
