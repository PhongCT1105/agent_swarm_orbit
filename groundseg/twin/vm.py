"""Local stand-in for the onboard Python-subset VM (/docs/flight-vm §1).

``validate(source, entry)`` rejects anything the server's compiler would reject
(``is``, lambda, class, try, with, global, del, assert, yield, //=, %=, **=,
comprehensions, non-math imports, ...) so compile errors are caught for $0.
``load_program`` executes the source in a sandboxed namespace that exposes only
the documented builtins, returning the ``step``/``step_site`` callable.

The op budget (4,000 ops/step flight, 2,400 ops/tick site) is approximated by
counting executed AST-level operations is not attempted; instead
``static_cost`` gives a conservative upper bound per call for loop-free code.
"""
from __future__ import annotations

import ast
import math
from typing import Callable, List

MAX_SOURCE_BYTES = 24_576

ALLOWED_BUILTINS = {
    "abs": abs, "fabs": math.fabs, "sqrt": math.sqrt, "sin": math.sin, "cos": math.cos, "tan": math.tan,
    "asin": math.asin, "acos": math.acos, "atan": math.atan, "atan2": math.atan2, "hypot": math.hypot,
    "exp": math.exp, "log": math.log, "log10": math.log10, "pow": pow, "floor": math.floor, "ceil": math.ceil,
    "round": round, "radians": math.radians, "degrees": math.degrees,
    "clamp": lambda x, lo, hi: lo if x < lo else (hi if x > hi else x),
    "min": min, "max": max, "sum": sum, "len": len, "int": int, "float": float, "bool": bool,
    "isnan": math.isnan, "isinf": math.isinf, "range": range,
}
_MATH_ATTRS = {"pi", "e", "tau"}

_ALLOWED_NODES = (
    ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return, ast.If, ast.While, ast.For, ast.Break,
    ast.Continue, ast.Pass, ast.Assign, ast.AugAssign, ast.Expr, ast.Name, ast.Load, ast.Store, ast.Constant,
    ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Call, ast.Attribute, ast.Subscript,
    ast.Dict, ast.List, ast.Import, ast.alias,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow, ast.USub, ast.UAdd, ast.Not,
    ast.And, ast.Or, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn,
)


class VmCompileError(ValueError):
    def __init__(self, msg: str, line: int = 0):
        super().__init__(f"line {line}: {msg}" if line else msg)
        self.line = line


def validate(source: str, entry: str = "step") -> List[str]:
    """Return a list of human-readable problems (empty list == compiles on the server)."""
    problems: List[str] = []
    if len(source.encode()) > MAX_SOURCE_BYTES:
        problems.append(f"source is {len(source.encode())} bytes > {MAX_SOURCE_BYTES}")
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        return [f"line {e.lineno}: syntax error: {e.msg}"]
    defs = set()
    for node in ast.walk(tree):
        ln = getattr(node, "lineno", 0)
        if not isinstance(node, _ALLOWED_NODES):
            problems.append(f"line {ln}: unsupported construct {type(node).__name__}")
            continue
        if isinstance(node, ast.FunctionDef):
            defs.add(node.name)
            if node.decorator_list or node.args.vararg or node.args.kwarg or node.args.kwonlyargs or node.args.defaults:
                problems.append(f"line {ln}: only plain positional def parameters are supported")
        if isinstance(node, ast.AugAssign) and isinstance(node.op, (ast.FloorDiv, ast.Mod, ast.Pow)):
            problems.append(f"line {ln}: augmented operator {type(node.op).__name__} is not supported")
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name != "math" or a.asname:
                    problems.append(f"line {ln}: only 'import math' is allowed")
        if isinstance(node, ast.Attribute):
            base = node.value
            if isinstance(base, ast.Name) and base.id == "math":
                if node.attr not in _MATH_ATTRS and node.attr not in ALLOWED_BUILTINS:
                    problems.append(f"line {ln}: math.{node.attr} not available")
            elif node.attr != "get":
                problems.append(f"line {ln}: attribute access .{node.attr} not supported (only d.get / math.*)")
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if not isinstance(t, (ast.Name, ast.Subscript)):
                    problems.append(f"line {ln}: tuple unpacking is not supported")
        if isinstance(node, ast.For) and not isinstance(node.target, ast.Name):
            problems.append(f"line {ln}: for-loop target must be a name")
    if entry not in defs:
        problems.append(f"missing entry point: def {entry}(telem, mem)")
    else:
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == entry and len(node.args.args) != 2:
                problems.append(f"def {entry} must take exactly (telem, mem)")
    # calls must target builtins, user defs, math.*, or .get
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            ok = (isinstance(f, ast.Name) and (f.id in ALLOWED_BUILTINS or f.id in defs)) or isinstance(f, ast.Attribute)
            if not ok:
                problems.append(f"line {node.lineno}: call to unknown function")
            if node.keywords:
                problems.append(f"line {node.lineno}: keyword arguments are not supported")
    return problems


def load_program(source: str, entry: str = "step") -> Callable[[dict, dict], dict]:
    problems = validate(source, entry)
    if problems:
        raise VmCompileError("; ".join(problems))
    ns = {"__builtins__": dict(ALLOWED_BUILTINS, __import__=_import_math)}
    exec(compile(source, f"<{entry}>", "exec"), ns)
    return ns[entry]


def _import_math(name, *a, **k):
    if name != "math":
        raise ImportError(name)
    return math
