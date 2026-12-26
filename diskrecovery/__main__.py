"""入口：python -m diskrecovery [镜像文件]"""

from __future__ import annotations

import sys


def main():
    if sys.version_info < (3, 12):
        sys.exit("需要 Python 3.12 或更高版本。")
    from .ui.window import main as run_window

    run_window()


if __name__ == "__main__":
    main()
