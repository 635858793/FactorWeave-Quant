#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
合适的买卖点交易系统 - 依赖安装脚本

此脚本用于安装系统所需的所有依赖包，包括：
- 基础依赖 (在requirements.txt中)
- 可视化依赖 (seaborn, PyQt5, PyQtWebEngine)
"""

import logging
import sys
import subprocess
import os
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)

def install_package(package_name):
    """安装指定的包"""
    logger.info(f"正在安装 {package_name}...")
    try:
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", package_name])
        logger.info(f"{package_name} 安装成功！")
        return True
    except subprocess.CalledProcessError:
        logger.info(f"{package_name} 安装失败，请手动安装。")
        return False

def install_from_requirements(requirements_file):
    """从requirements.txt文件安装依赖"""
    if not os.path.exists(requirements_file):
        logger.info(f"错误：{requirements_file} 文件不存在！")
        return False

    logger.info(f"正在从 {requirements_file} 安装依赖...")
    try:
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", "-r", requirements_file])
        logger.info("requirements.txt 中的依赖安装成功！")
        return True
    except subprocess.CalledProcessError:
        logger.info("requirements.txt 中的依赖安装失败，请手动安装。")
        return False

def main():
    """主函数"""
    # 获取当前脚本所在目录
    current_dir = Path(__file__).parent
    requirements_file = current_dir / "requirements.txt"

    logger.info("========== 合适的买卖点交易系统 - 依赖安装 ==========")
    logger.info("将要安装以下依赖：")
    logger.info("1. requirements.txt 中的基础依赖")
    logger.info("2. seaborn (用于可视化)")
    logger.info("3. PyQt5 (用于GUI界面)")
    logger.info("4. PyQtWebEngine (用于GUI中的Web内容)")

    if "--yes" not in sys.argv[1:]:
        choice = input("是否继续安装？(y/n): ")
        if choice.lower() != 'y':
            logger.info("安装已取消")
            return 0

    ok = install_from_requirements(requirements_file)
    extra_packages = ["seaborn", "PyQt5", "PyQtWebEngine"]
    for package in extra_packages:
        ok = install_package(package) and ok
    if not ok:
        logger.error("部分依赖安装失败，请查看上方日志后手动安装。")
        return 1
    logger.info("\n所有依赖安装完成！")
    logger.info("现在您可以运行 python main.py 启动系统了。")

if __name__ == "__main__":
    sys.exit(main() or 0)
