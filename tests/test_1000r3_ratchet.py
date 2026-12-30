"""假通过棘轮: 吞断言数只许降不许升(基线第三轮1000批次5后)。"""
import ast
import pathlib


def _swallow_count():
    count = 0
    for p in (pathlib.Path(__file__).resolve().parent).rglob("*.py"):
        tree = ast.parse(p.read_text(errors="ignore"), filename=str(p))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Try, getattr(ast, 'TryStar', ast.Try))):
                continue
            has_assert = any(
                isinstance(n, ast.Assert) or (
                    isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and n.func.attr.startswith("assert"))
                for stmt in node.body for n in ast.walk(stmt))
            if not has_assert:
                continue
            # 已有 except AssertionError: raise 的 try 不计
            if any(isinstance(h.type, ast.Name) and h.type.id == "AssertionError"
                   for h in node.handlers):
                continue
            for h in node.handlers:
                broad = h.type is None or (
                    isinstance(h.type, ast.Name)
                    and h.type.id in ("Exception", "BaseException")) or (
                    isinstance(h.type, ast.Tuple) and any(
                        isinstance(e, ast.Name)
                        and e.id in ("Exception", "BaseException")
                        for e in h.type.elts))
                if not broad:
                    continue
                if any(isinstance(n, ast.Raise)
                       for stmt in h.body for n in ast.walk(stmt)):
                    continue
                if any(isinstance(n, ast.Call)
                       and isinstance(n.func, ast.Attribute)
                       and n.func.attr in ("fail", "skipTest")
                       for stmt in h.body for n in ast.walk(stmt)):
                    continue
                count += 1
    return count


def test_swallowed_assertions_ratchet():
    # 批次5机械修复87处后应为0; 新增吞断言即失败
    assert _swallow_count() == 0
