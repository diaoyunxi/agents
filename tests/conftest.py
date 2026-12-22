"""让测试在任意 cwd 下都能 import 仓库根目录的模块。

pytest 会把测试文件所在目录放到 sys.path 前面；加了 __init__.py 后测试以
tests.test_* 导入，仓库根不一定在路径里，这里显式补上，同时保证
python -m unittest discover 从根目录递归进来时行为一致。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
