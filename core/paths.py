"""数据路径锚定单源。

此前各模块默认相对路径（``data/...``、``cache/...``）按进程 cwd 解析：
从仓库外启动（桌面快捷方式、systemd、脚本）时数据会落到启动目录，
与仓库内 ``data/`` 分叉成两份。统一规则：

- 数据根 = 环境变量 ``FACTORWEAVE_DATA_DIR``（若设置），否则仓库根
  （本文件上两级，即 ``core/`` 的父目录），与 cwd 无关。
- ``data_path(*parts)``：数据根下拼接，返回绝对 ``Path``。
- ``resolve_data_path(p)``：绝对路径原样返回；相对路径锚定到数据根
  （显式传入的相对路径同样锚定，不再随 cwd 漂移）。

``main.py`` 启动时调用 ``anchor_data_root()``：把数据根写入环境变量
（未设置时）并 ``chdir`` 到数据根，使尚未迁移的相对路径（config/、
logs/、icons/ 等）也落在同一根下。注意：设置 FACTORWEAVE_DATA_DIR
指向仓库外时，这些相对资源也随之改到该目录下，需自行拷贝 config/
等目录；默认（仓库根）行为与从仓库启动完全一致。

本模块只依赖标准库，可在任何重型导入之前安全加载。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Union

ENV_DATA_DIR = "FACTORWEAVE_DATA_DIR"

REPO_ROOT = Path(__file__).resolve().parent.parent


def data_root() -> Path:
    """数据根目录：$FACTORWEAVE_DATA_DIR 或仓库根（绝对路径）。"""
    env = os.environ.get(ENV_DATA_DIR, "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return REPO_ROOT


def data_path(*parts: Union[str, Path]) -> Path:
    """数据根下的绝对路径，如 data_path('data', 'x.duckdb')。"""
    return data_root().joinpath(*parts)


def resolve_data_path(path: Union[str, Path]) -> Path:
    """绝对路径原样；相对路径锚定数据根（不随 cwd）。"""
    p = Path(path).expanduser()
    if p.is_absolute():
        return p
    return data_root() / p


def anchor_data_root() -> Path:
    """启动锚定：env 未设置时写入数据根，并 chdir 到数据根。

    返回数据根。目录不存在时创建（数据根须可写）。
    """
    root = data_root()
    os.environ.setdefault(ENV_DATA_DIR, str(root))
    root.mkdir(parents=True, exist_ok=True)
    os.chdir(root)
    return root
