"""版本号单源：pyproject.toml 的 [project] version。

此前检查更新硬编码 "2.0"、main.py 启动日志写 "2.0"，与实际发布线
（10.x）完全脱节。统一从仓库根 pyproject.toml 读取；读不到时返回
"0.0.0" 并由调用方如实提示，不编造版本号。

版本语义：pyproject version 表示最近发布线版本；开发分支 HEAD 可
领先于该版本（未发布提交），发版时在此处 bump 一处即可。
"""
from __future__ import annotations

import tomllib
from pathlib import Path

from core.paths import REPO_ROOT

GITHUB_REPO = "635858793/FactorWeave-Quant"

_cached: str | None = None


def get_version(pyproject_path: Path | None = None) -> str:
    """读 pyproject.toml [project] version；失败返回 '0.0.0'。"""
    global _cached
    if pyproject_path is None and _cached is not None:
        return _cached
    path = pyproject_path or (REPO_ROOT / "pyproject.toml")
    try:
        with open(path, "rb") as f:
            version = str(tomllib.load(f)["project"]["version"]).strip()
        if not version:
            raise ValueError("empty version")
    except Exception:
        version = "0.0.0"
    if pyproject_path is None:
        _cached = version
    return version


def is_newer_version(remote: str, local: str) -> bool | None:
    """remote 是否比 local 新（packaging 语义比较，如 10.9 < 10.13）。

    任一版本无法解析（如空 tag、非版本号）返回 None，调用方须如实
    提示无法判断，不得把字符串不等当成有新版。
    """
    from packaging.version import InvalidVersion, Version

    try:
        return Version(remote.lstrip("vV")) > Version(local.lstrip("vV"))
    except (InvalidVersion, AttributeError):
        return None
