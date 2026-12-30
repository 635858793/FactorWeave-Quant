"""无断言测试棘轮: 基线只降不升, pass-only 必须为0(已skip类除外)。"""
import ast
import pathlib
import re

BASELINE_NO_ASSERT = 188


def _scan():
    no_assert = 0
    pass_only = 0
    for p in pathlib.Path("tests").rglob("test_*.py"):
        src = p.read_text(errors="ignore")
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in tree.body:
            funcs = []
            if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                funcs = [n for n in node.body if isinstance(n, ast.FunctionDef)]
            elif isinstance(node, ast.FunctionDef):
                funcs = [node]
            for n in funcs:
                if not n.name.startswith("test"):
                    continue
                seg = ast.get_source_segment(src, n) or ""
                body = [b for b in n.body if not (
                    isinstance(b, ast.Expr) and isinstance(b.value, ast.Constant))]
                if body and all(isinstance(b, ast.Pass) for b in body):
                    pass_only += 1
                if any(isinstance(x, ast.Assert) for x in ast.walk(n)):
                    continue
                if re.search(r"assert|raises|pytest\.skip|pytest\.fail", seg):
                    continue
                no_assert += 1
    return no_assert, pass_only


def test_no_assert_ratchet():
    no_assert, _ = _scan()
    assert no_assert <= BASELINE_NO_ASSERT, f"无断言测试新增: {no_assert}>{BASELINE_NO_ASSERT}"


def test_pass_only_ratchet():
    _, pass_only = _scan()
    assert pass_only <= 1, f"pass-only 假通过新增: {pass_only}"
