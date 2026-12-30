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
                if isinstance(n, ast.Attribute) and n.attr == "skip":
                    return True
                # 条件 skipif 不排除, 与装饰器口径统一防藏活测试
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                        and n.func.attr == "skipif" and n.args \
                        and isinstance(n.args[0], ast.Constant) \
                        and n.args[0].value is True:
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


def _is_source_call(v, src_helpers=()):
    if not isinstance(v, ast.Call):
        return False
    f = v.func
    if isinstance(f, ast.Attribute) and f.attr in ("read_text", "getsource"):
        return True
    if isinstance(f, ast.Attribute) and f.attr == "read" \
            and isinstance(f.value, ast.Call) \
            and isinstance(f.value.func, ast.Name) \
            and f.value.func.id == "open":
        return True
    # 同文件源码 helper: _src()/_read(path) 等, 其函数体含源码读取
    if isinstance(f, ast.Name) and f.id in src_helpers:
        return True
    if isinstance(f, ast.Attribute) and f.attr in src_helpers:
        return True
    return False


def _source_helpers(tree):
    """返回源码文本的 helper 名。

    只认「返回值是源码污点」的 helper: extract 型 helper 读源码后
    exec 出可调用对象/计数/布尔结论, 断言查的是行为而非源码文本,
    此前一律打 T4 属误标 (迭代47口径修正)。
    """
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and not n.name.startswith("test_"):
            if any(isinstance(x, ast.Call) and isinstance(x.func, ast.Name)
                   and x.func.id in ("exec", "compile")
                   for x in ast.walk(n)):
                continue  # 提取执行型: 返回行为对象, 非源码文本
            tainted = _source_vars(n)
            _handles = set()
            for _w in ast.walk(n):
                if isinstance(_w, ast.With):
                    for _it in _w.items:
                        if _is_open_call(_it.context_expr) and isinstance(_it.optional_vars, ast.Name):
                            _handles.add(_it.optional_vars.id)
            for x in ast.walk(n):
                if isinstance(x, ast.Return) and x.value is not None:
                    if isinstance(x.value, ast.Call) and isinstance(x.value.func, ast.Attribute) \
                            and x.value.func.attr in ("read", "readlines") \
                            and isinstance(x.value.func.value, ast.Name) \
                            and x.value.func.value.id in _handles:
                        out.add(n.name); break
                    names = {y.id for y in ast.walk(x.value)
                             if isinstance(y, ast.Name)}
                    if names & tainted or _is_source_call(x.value):
                        out.add(n.name)
                        break
    return out


def _is_open_call(v):
    return isinstance(v, ast.Call) and isinstance(v.func, ast.Name) \
        and v.func.id == "open"


def _source_vars(fn, src_helpers=()):
    """污点: 赋值为源码文本的变量名(含 helper 调用/拼接传播)。

    另认两条隐藏形态 (迭代47): with open() as f: content=f.read();
    all_pass 聚合 (源码检查结果决定布尔标志/失败容器, assert all_pass)。
    """
    vars_ = set()
    handles = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.With):
            for item in n.items:
                if _is_open_call(item.context_expr) \
                        and isinstance(item.optional_vars, ast.Name):
                    handles.add(item.optional_vars.id)
        if isinstance(n, ast.Assign) and len(n.targets) == 1 \
                and isinstance(n.targets[0], ast.Name):
            if _is_open_call(n.value):
                handles.add(n.targets[0].id)
            elif _is_source_call(n.value, src_helpers) or (
                    isinstance(n.value, (ast.List, ast.Tuple, ast.Dict, ast.Set))
                    and any(_is_source_call(x, src_helpers)
                            for x in ast.walk(n.value)
                            if isinstance(x, ast.Call))):
                vars_.add(n.targets[0].id)
            elif isinstance(n.value, ast.Call) \
                    and isinstance(n.value.func, ast.Attribute) \
                    and n.value.func.attr in ("read", "readlines") \
                    and isinstance(n.value.func.value, ast.Name) \
                    and n.value.func.value.id in handles:
                vars_.add(n.targets[0].id)
    # 传播: x = src / x = src + ... / x = src.splitlines() / exists = k in src
    # 聚合: if <污点条件>: all_pass = False / failures.append(...)
    assigns = []  # (target, value_names)
    for n in ast.walk(fn):
        if isinstance(n, (ast.For, ast.AsyncFor)):
            iter_names = {x.id for x in ast.walk(n.iter) if isinstance(x, ast.Name)}
            for x in ast.walk(n.target):
                if isinstance(x, ast.Name):
                    assigns.append((x.id, iter_names))
    aggregations = []  # (test_names, [target,...])
    for n in ast.walk(fn):
        if isinstance(n, ast.Assign) and len(n.targets) == 1 \
                and isinstance(n.targets[0], ast.Name):
            assigns.append((n.targets[0].id,
                            {x.id for x in ast.walk(n.value)
                             if isinstance(x, ast.Name)}))
        elif isinstance(n, ast.If):
            targets = []
            for stmt in n.body + n.orelse:
                for x in ast.walk(stmt):
                    if isinstance(x, ast.Assign) and len(x.targets) == 1 \
                            and isinstance(x.targets[0], ast.Name) \
                            and isinstance(x.value, ast.Constant) \
                            and isinstance(x.value.value, bool):
                        targets.append(x.targets[0].id)
                    elif isinstance(x, ast.Call) \
                            and isinstance(x.func, ast.Attribute) \
                            and x.func.attr in ("append", "extend", "add") \
                            and isinstance(x.func.value, ast.Name):
                        targets.append(x.func.value.id)
            if targets:
                aggregations.append(
                    ({x.id for x in ast.walk(n.test) if isinstance(x, ast.Name)},
                     targets))
    changed = True
    while changed:
        changed = False
        for target, names in assigns:
            if target not in vars_ and names & vars_:
                vars_.add(target)
                changed = True
        for names, targets in aggregations:
            if names & vars_:
                for target in targets:
                    if target not in vars_:
                        vars_.add(target)
                        changed = True
    return vars_


def _assert_is_source_only(node, src_vars, src_helpers=()):
    names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
    if names & src_vars:
        return True
    # 内联: assert "x" in (ROOT/f).read_text() / assert "x" in _src()
    return any(_is_source_call(n, src_helpers)
               for n in ast.walk(node) if isinstance(n, ast.Call))


def _assert_is_weak(node):
    if isinstance(node, ast.Call):
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr == "assertIsNotNone":
            return True
        if isinstance(f, ast.Attribute) and f.attr == "assertTrue" and node.args:
            # 仅内层本身弱模式才算弱, assertTrue(强条件)是强断言
            return _assert_is_weak(ast.Assert(test=node.args[0]))
        return False  # 其余 assert*/raises/fail 视为强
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
        src_helpers = _source_helpers(tree)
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
            # except 内 raise AssertionError 是失败兜底, 不阻断分类;
            # try 体内 raise 守卫/assert*/raises 仍算行为断言阻断
            _except_raises = {id(x) for n in ast.walk(fn)
                              if isinstance(n, ast.Try)
                              for h in n.handlers for stmt in h.body
                              for x in ast.walk(stmt) if isinstance(x, ast.Raise)}
            _src_methods = {"assertIn", "assertNotIn", "assertRegex",
                            "assertNotRegex", "assertTrue", "assertFalse",
                            "assertIsNotNone"}
            _classifiable = [a for a in asserts
                             if isinstance(a, ast.Assert)
                             or id(a) in _except_raises
                             or (isinstance(a, ast.Call)
                                 and isinstance(a.func, ast.Attribute)
                                 and a.func.attr in _src_methods)]
            _is_t4 = False
            if _classifiable and len(_classifiable) == len(asserts):
                src = _source_vars(fn, src_helpers)
                _plain = [a for a in _classifiable if not isinstance(a, ast.Raise)]
                if _plain and all(_assert_is_source_only(a, src, src_helpers)
                                  for a in _plain):
                    result["T4_source_only"].append(nodeid)
                    _is_t4 = True
            if not asserts and (called & helpers):
                # 断言全在 helper 内且传入源码文本: 仍是源码-only
                src = _source_vars(fn, src_helpers)
                for n in ast.walk(fn):
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) \
                            and n.func.id in helpers:
                        arg_names = {x.id for a in n.args
                                     for x in ast.walk(a) if isinstance(x, ast.Name)}
                        if arg_names & src:
                            result["T4_source_only"].append(nodeid)
                            break
            if not _is_t4 and _classifiable \
                    and len(_classifiable) == len(asserts) \
                    and all(_assert_is_weak(a) for a in _classifiable
                            if not (isinstance(a, ast.Raise))) \
                    and any(not isinstance(a, ast.Raise) for a in _classifiable):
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
