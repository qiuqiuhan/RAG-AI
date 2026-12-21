"""解释器自举：确保脚本跑在项目自己的虚拟环境里。

常见情况是在项目目录直接敲 `python app_window.py`，而系统里那个 python
并没有装本项目的依赖。这里先检测，能自动切到 .venv 就切过去，
切不了再给出明确的修复步骤，而不是甩一串 ModuleNotFoundError。
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

_REEXEC_FLAG = "MYRAG_VENV_REEXEC"
_SKIP_FLAG = "MYRAG_SKIP_BOOTSTRAP"

# 这三个缺任何一个都跑不起来，挑体积小、导入快的来探测
REQUIRED_MODULES = ("dotenv", "streamlit", "chromadb")


def venv_python(base_dir: Path) -> Path:
    if os.name == "nt":
        return base_dir / ".venv" / "Scripts" / "python.exe"
    return base_dir / ".venv" / "bin" / "python"


def _missing(modules: tuple[str, ...]) -> list[str]:
    missing = []
    for name in modules:
        try:
            if importlib.util.find_spec(name) is None:
                missing.append(name)
        except (ImportError, ValueError):
            missing.append(name)
    return missing


def _commands(script: str) -> tuple[list[str], str, str]:
    """返回 (启动方式列表, 激活命令, 装依赖命令)。"""
    if os.name == "nt":
        py = r".venv\Scripts\python.exe"
        activate = r".venv\Scripts\activate"
        pip = r".venv\Scripts\pip install -r requirements.txt"
        bat = "run-window.bat" if "window" in script else "run-cli.bat"
        launch = [f"{py} {script}", f"双击 {bat}"]
    else:
        py = ".venv/bin/python"
        activate = "source .venv/bin/activate"
        pip = ".venv/bin/pip install -r requirements.txt"
        launch = [f"{py} {script}"]

    launch.append(activate + "  然后重新运行")
    return launch, activate, pip


def _explain(
    base_dir: Path, target: Path, missing: list[str], script: str, reexec_done: bool
) -> None:
    from src.term import bold, cyan, dim, red, setup_console, yellow

    setup_console()
    launch, _, pip = _commands(script)

    print()
    print(red(f"  当前 Python 环境缺少依赖：{', '.join(missing)}"))
    print()
    print(dim("  python 位置    ") + sys.executable)
    state = "已存在" if target.exists() else "不存在"
    print(dim("  项目虚拟环境  ") + f"{target}  ({state})")
    print()
    print(bold("  这样启动："))
    for index, line in enumerate(launch, start=1):
        print(f"    {index}. {cyan(line)}")
    print()

    if target.exists() and reexec_done:
        # 已经在 .venv 里了，那就是确实没装包
        print(yellow("  虚拟环境里的依赖不全，补装一下："))
        print(f"    {cyan(pip)}")
    elif target.exists():
        print(yellow("  自动切换到虚拟环境失败，请手动执行上面的第 1 条命令。"))
    else:
        print(bold("  虚拟环境还没建，先执行："))
        print(f"    {cyan('python -m venv .venv')}")
        print(f"    {cyan(pip)}")
    print()


def ensure_venv(base_dir: Path, required: tuple[str, ...] = REQUIRED_MODULES) -> None:
    """依赖齐全就直接返回；否则尝试切换到 .venv 重新执行本脚本。"""
    if os.environ.get(_SKIP_FLAG) == "1":
        return

    missing = _missing(required)
    if not missing:
        return

    target = venv_python(base_dir)
    already_reexec = os.environ.get(_REEXEC_FLAG) == "1"

    if target.exists() and not already_reexec:
        os.environ[_REEXEC_FLAG] = "1"
        try:
            # 用子进程而不是 os.execv：Windows 上 execv 换进程后
            # WebView2 / CLR 初始化会失败，窗口刚建就退出。
            completed = subprocess.run([str(target), *sys.argv])
        except OSError:
            pass
        else:
            raise SystemExit(completed.returncode)

    script = Path(sys.argv[0]).name or "app_window.py"
    _explain(base_dir, target, missing, script, already_reexec)
    raise SystemExit(1)
