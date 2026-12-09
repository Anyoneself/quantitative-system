#!/usr/bin/env python3
"""导出当前同花顺客户端的辅助功能快照树到文件，供离线分析页面结构（不含密码框内容）。

用法：scripts/dump_client_tree.py [输出文件]  默认 data/client-tree.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from desktop.macos import MacClient  # noqa: E402


def main() -> int:
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "data/client-tree.json")
    tree = MacClient().read()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(tree, ensure_ascii=False), encoding="utf-8")
    print(f"saved {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
