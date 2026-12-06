"""Calculator: arithmetic, units of numbers, statistics and algebra (SymPy), without running code.

The expression is checked character by character and name by name before SymPy reads it: only
numbers, operators, brackets, commas, single-letter or short variable names and a list of maths
functions are allowed. Python features (dots after names, underscores, quotes, imports) are refused.
"""
from __future__ import annotations

import asyncio
import re
import threading
from typing import Tuple

ALLOWED_FUNCS = {
    # algebra & calculus
    "solve", "simplify", "expand", "factor", "diff", "integrate", "limit", "summation", "Sum", "Eq", "nsolve",
    "apart", "together", "cancel", "series", "Derivative", "Integral", "Matrix", "det",
    # functions
    "sqrt", "cbrt", "root", "exp", "log", "ln", "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "sinh", "cosh",
    "tanh", "Abs", "abs", "floor", "ceiling", "round", "factorial", "binomial", "gcd", "lcm", "mod", "Mod", "min",
    "max", "Min", "Max", "re", "im", "sign", "rad", "deg",
    # constants
    "pi", "E", "I", "oo", "inf",
    # statistics (handled below)
    "mean", "median", "stdev", "variance", "total",
}
_TOKEN = re.compile(r"[A-Za-z]+[0-9]*")
_SAFE_CHARS = re.compile(r"^[0-9A-Za-z\s+\-*/^().,=<>%!\[\]]*$")
MAX_LEN = 600


def check(expr: str) -> str:
    e = (expr or "").strip()
    if not e:
        raise ValueError("empty expression")
    if len(e) > MAX_LEN:
        raise ValueError("expression too long")
    e = e.replace("×", "*").replace("÷", "/").replace("−", "-").replace("·", "*").replace("²", "**2").replace("³", "**3")
    if not _SAFE_CHARS.match(e):
        raise ValueError("only numbers, letters, + - * / ^ ( ) , = and brackets are allowed")
    # a dot is only allowed as a decimal point (2.5, .5): "(x).func" would reach Python attributes
    if re.search(r"\.(?!\d)", e) or re.search(r"[^\d\s(+\-*/^,=<>]\s*\.", e):
        raise ValueError("dots are only allowed inside numbers")
    # Sizes that would make the calculation run for hours or fill the memory (the AI can call this tool, and a
    # web page can try to make it): big exponents, powers of powers, factorials of big numbers.
    if re.search(r"(\*\*|\^)\s*\(?\s*-?\d{4,}", e):
        raise ValueError("exponent too large")
    if re.search(r"(\*\*|\^)\s*[\w.]+\s*(\*\*|\^)", e) or re.search(r"(\*\*|\^)\s*\([^()]*(\d\s*(\*\*|\^)|!|factorial)", e):
        raise ValueError("powers of powers aren't calculated")
    if re.search(r"\d{4,}\s*!|(factorial|binomial|summation|Sum)\s*\([^)]*\d{5,}", e):
        raise ValueError("number too large for that")
    for tok in _TOKEN.findall(e):
        if tok in ALLOWED_FUNCS or len(tok) <= 3:     # functions, or short variable names (x, y, v0, abc)
            continue
        raise ValueError(f"unknown name '{tok}'")
    return e


def _evaluate(e: str) -> Tuple[str, str]:
    import statistics
    import sympy
    from sympy.parsing.sympy_parser import (convert_xor, implicit_multiplication_application, parse_expr,
                                            standard_transformations)
    ns = {n: getattr(sympy, n) for n in ALLOWED_FUNCS if hasattr(sympy, n)}
    ns.update({"ln": sympy.log, "abs": sympy.Abs, "inf": sympy.oo, "round": lambda x, n=0: sympy.Float(round(float(x), int(n))),
               "rad": lambda d: d * sympy.pi / 180, "deg": lambda r: r * 180 / sympy.pi, "mod": sympy.Mod,
               "min": sympy.Min, "max": sympy.Max, "cbrt": sympy.cbrt,
               "mean": lambda *a: sympy.nsimplify(statistics.fmean(float(x) for x in a)),
               "median": lambda *a: sympy.nsimplify(statistics.median(float(x) for x in a)),
               "stdev": lambda *a: sympy.Float(statistics.stdev(float(x) for x in a)),
               "variance": lambda *a: sympy.Float(statistics.variance(float(x) for x in a)),
               "total": lambda *a: sum(a)})
    glob = {"__builtins__": {}}
    glob.update({k: getattr(sympy, k) for k in ("Integer", "Float", "Rational", "Symbol", "Function")})
    tr = standard_transformations + (implicit_multiplication_application, convert_xor)
    e = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"(\1/100)", e)
    if "=" in e and not re.search(r"[<>!=]=|Eq\(", e) and not e.startswith("solve"):
        left, right = e.split("=", 1)          # "2x + 3 = 11" -> solve it
        expr = parse_expr(f"({left})-({right})", local_dict=ns, global_dict=glob, transformations=tr)
        free = sorted(expr.free_symbols, key=str)
        result = sympy.solve(expr, free[0]) if free else sympy.simplify(expr) == 0
    else:
        result = parse_expr(e, local_dict=ns, global_dict=glob, transformations=tr)
        if hasattr(result, "doit"):
            result = result.doit()
    exact = str(result)
    approx = ""
    def whole(r):
        return getattr(r, "is_Integer", False) or getattr(r, "is_Boolean", False) or isinstance(r, bool)
    try:
        if isinstance(result, (list, tuple)):
            approx = "" if all(whole(r) for r in result) else ", ".join(str(sympy.N(r, 10)) for r in result)
        elif whole(result):
            approx = ""
        else:
            n = sympy.N(result, 12)
            approx = str(n) if n != result else ""
    except Exception:
        approx = ""
    return exact, approx


# One calculation at a time. A calculation that runs past its time limit can't be stopped (Python threads can't
# be killed), so while it still runs no new one starts: a stuck calculation can use at most one processor core.
_busy = threading.Lock()


def _run(e: str):
    try:
        return _evaluate(e)
    finally:
        _busy.release()


async def calculate(expr: str, timeout: float = 8.0) -> Tuple[str, str, str]:
    """-> (checked expression, exact result, decimal approximation)"""
    e = check(expr)
    if not _busy.acquire(blocking=False):
        raise ValueError("an earlier calculation is still running; try again in a moment")
    try:
        fut = asyncio.get_running_loop().run_in_executor(None, _run, e)
    except BaseException:
        _busy.release()
        raise
    exact, approx = await asyncio.wait_for(asyncio.shield(fut), timeout)
    return e, exact, approx
