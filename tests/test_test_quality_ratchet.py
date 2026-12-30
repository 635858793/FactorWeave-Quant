"""测试质量棘轮 (台账 T2/T4/T5/T6): 存量 grandfather, 新增坏测试红灯,
基线过期 (已清理未删) 也红灯。计数口径见 scripts/audit_test_quality.py。"""
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from audit_test_quality import CATEGORIES, scan  # noqa: E402


@pytest.fixture(scope="module")
def current():
    return scan(ROOT)


@pytest.fixture(scope="module")
def baseline():
    data = json.loads((ROOT / "tests" / "test_quality_baseline.json").read_text())
    return data["categories"]


@pytest.mark.parametrize("cat", CATEGORIES)
def test_no_new_bad_tests(cat, current, baseline):
    new = sorted(set(current[cat]) - set(baseline[cat]))
    assert not new, f"{cat} 新增坏测试 (修好或说明后收紧基线): {new[:10]}"


@pytest.mark.parametrize("cat", CATEGORIES)
def test_baseline_not_stale(cat, current, baseline):
    stale = sorted(set(baseline[cat]) - set(current[cat]))
    assert not stale, f"{cat} 基线过期 (已清理, 请 --write-baseline 收紧): {stale[:10]}"


def test_scanner_synthetic(tmp_path):
    """扫描器正/负例: helper 断言不算无断言, 混合源码+行为不算 T4。"""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_sample.py").write_text(
        "import pathlib\n"
        "def _check(x):\n    assert x == 1\n"
        "def test_helper():\n    _check(1)\n"
        "def test_no_assert():\n    print(1)\n"
        "def test_source_only():\n"
        "    src = pathlib.Path('x.py').read_text()\n"
        "    assert 'foo' in src\n"
        "def test_mixed():\n"
        "    src = pathlib.Path('x.py').read_text()\n"
        "    assert 'foo' in src\n    assert 1 + 1 == 2\n"
        "def test_weak():\n    x = object()\n    assert x is not None\n"
        "def test_swallow():\n"
        "    try:\n        assert 1 == 2\n"
        "    except Exception:\n        pass\n"
        "def test_specific_except_ok():\n"
        "    try:\n        raise ValueError\n"
        "    except ValueError:\n        assert True\n"
        "def test_raise_assertion():\n"
        "    if 1 != 1:\n        raise AssertionError('x')\n"
        "def test_is_none_strong():\n"
        "    assert {}.get('k') is None\n"
        "def test_failure_record_ok():\n"
        "    errors = []\n"
        "    try:\n        raise ValueError\n"
        "    except Exception:\n        errors.append(1)\n"
        "    assert len(errors) == 1\n"
        "import pytest\n"
        "@pytest.mark.skip(reason='x')\n"
        "def test_decorator_skip():\n    print(1)\n"
        "@pytest.mark.skipif(True, reason='x')\n"
        "def test_skipif_true():\n    print(1)\n"
        "@pytest.mark.skipif(False, reason='x')\n"
        "def test_skipif_cond():\n    print(1)\n"
        "def _run(fn):\n    fn()\n"
        "def test_helper_as_arg():\n    _run(_check)\n"
        # extract 型 helper: 读源码 exec 出行为对象, 断言查行为不算 T4
        "def _extract():\n"
        "    src = pathlib.Path('x.py').read_text()\n"
        "    ns = {}\n    exec(compile(src, 'x', 'exec'), ns)\n"
        "    return ns['f']\n"
        "def test_extract_behavior():\n"
        "    f = _extract()\n    assert f(1) == 2\n"
        # with-open + all_pass 聚合: 隐藏源码-only 须打 T4
        "def test_all_pass_source():\n"
        "    with open('x.py') as fh:\n        content = fh.read()\n"
        "    all_pass = True\n"
        "    for kw in ('a', 'b'):\n"
        "        if kw not in content:\n            all_pass = False\n"
        "    assert all_pass\n"
        "def _check_src(content):\n    assert 'a' in content\n"
        "def test_helper_source():\n"
        "    src = pathlib.Path('x.py').read_text()\n"
        "    _check_src(src)\n"
        "def test_except_raise_source():\n"
        "    src = pathlib.Path('x.py').read_text()\n"
        "    try:\n        assert 'a' in src\n"
        "    except AssertionError:\n        raise AssertionError('missing')\n")
    got = scan(tmp_path)
    assert got["T2_no_assert"] == [
        "tests/test_sample.py::test_no_assert",
        "tests/test_sample.py::test_skipif_cond"]
    assert got["T4_source_only"] == [
        "tests/test_sample.py::test_all_pass_source",
        "tests/test_sample.py::test_except_raise_source",
        "tests/test_sample.py::test_helper_source",
        "tests/test_sample.py::test_source_only"]
    assert "tests/test_sample.py::test_weak" in got["T5_weak_only"]
    assert got["T6_swallow"] == ["tests/test_sample.py::test_swallow"]
    # 口径修正正例: raise AssertionError/is None/失败记录不打标
    for cat in got:
        assert not any("raise_assertion" in x or "is_none_strong" in x
                       or "failure_record_ok" in x for x in got[cat]), cat
