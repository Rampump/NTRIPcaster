# -*- coding: utf-8 -*-
"""pytest 收集配置。

`tests/` 里混着两类文件，都是 `test_*.py`，但用途不同：

1. **pytest 用例**（含 `def test_xxx`）—— `pytest` 直接跑。
2. **验收脚本 / 压测脚本**（自带 `main()`，打印 `PASS=n FAIL=m`）——
   要用 `python tests/<file>.py` 跑。它们 import 阶段零副作用，
   pytest 从里面收集不到用例，import 一下也无害，所以不禁用。

下面两个是例外：它们依赖 `requests`，而 `requests` **不是**本项目依赖
（不在 requirements.txt 里），pytest 收集时会直接 ImportError 把整轮打断。
它们本质是 2025-08 的旧压测脚本，功能已被 `.stress_tmp/press.py` +
`load.py` 取代，仅作历史参考保留，因此让 pytest 跳过。
"""
import os

_HERE = os.path.dirname(os.path.abspath(__file__))

collect_ignore = [
    os.path.join(_HERE, 'test_add_users.py'),
    os.path.join(_HERE, 'test_ntrip_concurrent.py'),
]
