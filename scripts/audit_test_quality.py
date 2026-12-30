"""测试质量棘轮扫描器 (台账 T2/T4/T5/T6)。

纯 AST 扫描 tests/ 下 pytest 收集口径的测试函数, 四类可重叠打标:
- T2 真无断言: 无 Assert/assert*/pytest.raises|warns|fail/
  raise AssertionError, 且未调用同文件含断言的 helper, 且无 skip
  (含模块/类级 pytestmark skip/skipif)。
- T4 源码字符串-only: 全部 Assert 都只查源码文本变量 (read_text/
  open().read()/inspect.getsource 污点), 无行为断言。
- T5 弱断言-only: 全部 Assert 都是可枚举弱模式 (is not None/真值/
  len>0/isinstance/assert True), 或仅 return True。is None 是精确
  期望, 算强断言。
- T6 吞异常: try 内有调用/断言 + 宽捕获 (裸/Exception/BaseException/
  含其元组) + handler 只有 pass/print/log/return/continue; handler
  把失败写入后续断言引用的容器/标志 (errors.append/all_pass=False
  + assert 把关) 不算吞。

基线 tests/test_quality_baseline.json 存 nodeid 清单; 棘轮测试断言
无新增、无过期。--write-baseline 重新生成 (只许在清理后收紧)。
"""
import ast
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests" / "test_quality_baseline.json"
CATEGORIES = ("T2_no_assert", "T4_source_only", "T5_weak_only", "T6_swallow")


def _is_test_file(p: pathlib.Path) -> bool:
    return p.name.startswith("test_") or p.name.endswith("_test.py")


def _assert_nodes(fn):
    out = []
    for n in ast.walk(fn):
        if isinstance(n, ast.Assert):
            out.append(n)
        elif isinstance(n, ast.Raise) and n.exc is not None:
            exc = n.exc.func if isinstance(n.exc, ast.Call) else n.exc
            if isinstance(exc, ast.Name) and exc.id == "AssertionError":
                out.append(n)
        elif isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Attribute) and (
                    f.attr.startswith("assert") or f.attr in ("fail",)):
                out.append(n)
            elif isinstance(f, ast.Attribute) and f.attr in ("raises", "warns") \
                    and isinstance(f.value, ast.Name) and f.value.id == "pytest":
                out.append(n)
    return out


def _mark_skip(node):
    """模块/类级 pytestmark = pytest.mark.skip/skipif (含列表形态)。"""
    for stmt in getattr(node, "body", []):
        if isinstance(stmt, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "pytestmark"
                for t in stmt.targets):
            for n in ast.walk(stmt.value):
                if isinstance(n, ast.Attribute) and n.attr in ("skip", "skipif"):
                    return True
    return False


def _decorator_skip(node):
    """@pytest.mark.skip 一律无条件; skipif 仅首参常量 True 算无条件
    (条件 skipif 不排除, 防藏活测试)。"""
    for dec in getattr(node, "decorator_list", []):
        call = dec if isinstance(dec, ast.Call) else None
        func = call.func if call else dec
        if isinstance(func, ast.Attribute) and func.attr == "skip":
            return True
        if isinstance(func, ast.Attribute) and func.attr == "skipif" and call \
                and call.args and isinstance(call.args[0], ast.Constant) \
                and call.args[0].value is True:
            return True
    return False


def _has_skip(fn):
    for n in ast.walk(fn):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                and n.func.attr in ("skip", "skipTest", "xfail"):
            return True
    return False


def _source_vars(fn):
    """污点: 赋值为源码文本的变量名。"""
    vars_ = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Assign) and len(n.targets) == 1 \
                and isinstance(n.targets[0], ast.Name):
            v = n.value
            is_src = False
            if isinstance(v, ast.Call):
                f = v.func
                if isinstance(f, ast.Attribute) and f.attr in ("read_text", "getsource"):
                    is_src = True
                elif isinstance(f, ast.Attribute) and f.attr == "read" \
                        and isinstance(f.value, ast.Call) \
                        and isinstance(f.value.func, ast.Name) \
                        and f.value.func.id == "open":
                    is_src = True
            if is_src:
                vars_.add(n.targets[0].id)
    return vars_


def _assert_is_source_only(node, src_vars):
    if not src_vars:
        return False
    names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
    return bool(names & src_vars)


def _assert_is_weak(node):
    if isinstance(node, ast.Call):
        return False  # assert*/raises/fail 视为强
    t = node.test
    if isinstance(t, ast.Constant):
        return t.value is True
    if isinstance(t, ast.Compare) and len(t.ops) == 1:
        op, right = t.ops[0], t.comparators[0]
        if isinstance(op, ast.IsNot) and isinstance(right, ast.Constant) \
                and right.value is None:
            return True  # is None 是精确期望, 不算弱
        if isinstance(op, ast.Gt) and isinstance(right, ast.Constant) \
                and right.value == 0 and isinstance(t.left, ast.Call) \
                and isinstance(t.left.func, ast.Name) and t.left.func.id == "len":
            return True
        if isinstance(op, ast.In) and isinstance(right, (ast.Tuple, ast.List)) \
                and all(isinstance(e, ast.Constant) and isinstance(e.value, bool)
                        for e in right.elts):
            return True
        return False
    if isinstance(t, ast.Call) and isinstance(t.func, ast.Name) \
            and t.func.id in ("bool", "isinstance"):
        return True
    if isinstance(t, (ast.Name, ast.Attribute, ast.Subscript)):
        return True  # 裸真值
    return False


def _swallows(fn):
    for node in ast.walk(fn):
        if not isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            continue
        body_has = any(isinstance(n, (ast.Call, ast.Assert))
                       for stmt in node.body for n in ast.walk(stmt))
        if not body_has:
            continue
        for h in node.handlers:
            broad = h.type is None
            if isinstance(h.type, ast.Name) and h.type.id in ("Exception", "BaseException"):
                broad = True
            if isinstance(h.type, ast.Tuple) and any(
                    isinstance(e, ast.Name) and e.id in ("Exception", "BaseException")
                    for e in h.type.elts):
                broad = True
            if not broad:
                continue
            bad = False
            for stmt in h.body:
                for n in ast.walk(stmt):
                    if isinstance(n, (ast.Raise, ast.Assert)):
                        bad = True
                    if isinstance(n, ast.Call):
                        f = n.func
                        name = f.attr if isinstance(f, ast.Attribute) else \
                            getattr(f, "id", "")
                        if name in ("fail", "skip", "skipTest"):
                            bad = True
            if bad:
                continue
            # 失败记录型 handler: 写入容器/标志且后续断言引用该名 -> 不算吞
            written = set()
            for stmt in h.body:
                for n in ast.walk(stmt):
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                            and n.func.attr in ("append", "extend", "add") \
                            and isinstance(n.func.value, ast.Name):
                        written.add(n.func.value.id)
                    if isinstance(n, (ast.Assign, ast.AugAssign)):
                        targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                        for t in targets:
                            if isinstance(t, ast.Name):
                                written.add(t.id)
                            elif isinstance(t, ast.Subscript) \
                                    and isinstance(t.value, ast.Name):
                                written.add(t.value.id)
            if written:
                asserted = {x.id for a in _assert_nodes(fn)
                            for x in ast.walk(a) if isinstance(x, ast.Name)}
                # 断言须在 try 之后 (行号大于 try 结束)
                after = {x.id for a in _assert_nodes(fn)
                         if getattr(a, "lineno", 0) > getattr(node, "end_lineno", 0)
                         for x in ast.walk(a) if isinstance(x, ast.Name)}
                if written & after:
                    continue
            return True
    return False


def scan(root: pathlib.Path = ROOT):
    result = {c: [] for c in CATEGORIES}
    tests_dir = root / "tests"
    for p in sorted(tests_dir.rglob("*.py")):
        if not _is_test_file(p):
            continue
        tree = ast.parse(p.read_text(errors="ignore"), filename=str(p))
        # 同文件含断言的 helper 名
        helpers = set()
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and not n.name.startswith("test_") and _assert_nodes(n):
                helpers.add(n.name)
        rel = p.relative_to(root).as_posix()

        module_skip = _mark_skip(tree)

        def visit(fn, prefix, class_skip=False):
            if module_skip or class_skip or _decorator_skip(fn):
                return  # 无条件 skip 四类统一排除(口径修正, 非变强)
            nodeid = f"{rel}::{prefix}{fn.name}"
            asserts = _assert_nodes(fn)
            called = {n.func.id for n in ast.walk(fn)
                      if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
            called |= {n.func.attr for n in ast.walk(fn)
                       if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
            # helper 作为参数传入(run_async_test(helper))同样真跑断言
            for n in ast.walk(fn):
                if isinstance(n, ast.Call):
                    for a in list(n.args) + [k.value for k in n.keywords]:
                        if isinstance(a, ast.Name):
                            called.add(a.id)
                        elif isinstance(a, ast.Attribute):
                            called.add(a.attr)
            if not asserts and not (called & helpers) and not _has_skip(fn):
                result["T2_no_assert"].append(nodeid)
            if asserts and all(isinstance(a, ast.Assert) for a in asserts):
                src = _source_vars(fn)
                if src and all(_assert_is_source_only(a, src) for a in asserts):
                    result["T4_source_only"].append(nodeid)
                if all(_assert_is_weak(a) for a in asserts):
                    result["T5_weak_only"].append(nodeid)
            if not asserts and any(
                    isinstance(n, ast.Return) and isinstance(n.value, ast.Constant)
                    and n.value.value is True for n in ast.walk(fn)):
                result["T5_weak_only"].append(nodeid)
            if _swallows(fn):
                result["T6_swallow"].append(nodeid)

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and node.name.startswith("test_"):
                visit(node, "")
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                            and item.name.startswith("test_"):
                        visit(item, f"{node.name}::", _mark_skip(node) or _decorator_skip(node))
    for c in CATEGORIES:
        result[c] = sorted(set(result[c]))
    return result


def main():
    data = scan()
    if "--write-baseline" in sys.argv:
        BASELINE.write_text(json.dumps(
            {"schema": 1, "categories": data}, ensure_ascii=False, indent=1) + "\n")
        print({c: len(v) for c, v in data.items()})
        return 0
    print(json.dumps({c: len(v) for c, v in data.items()}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
