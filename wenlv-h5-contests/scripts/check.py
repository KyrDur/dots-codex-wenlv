#!/usr/bin/env python3
"""快速检查安装清单和 Python 依赖。完整接入请运行 connect.py start。"""
import json
from pathlib import Path
import sqlite3
import sys

sys.dont_write_bytecode = True
base = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(base / "scripts"))


def main():
    import install
    issues = []
    try:
        install.verify(base)
        intact = True
    except (OSError, SyntaxError, ValueError):
        issues.append("SHA256SUMS")
        intact = False
    if sys.version_info < (3, 9):
        issues.append("Python >= 3.9")
    if not issues:
        from python_setup import dependency_issues
        issues.extend(dependency_issues())
    result = dict(ready=False, python_ready=not issues, manifest_verified=intact, scope="python_and_files",
                  browser_verified=False, codex_verified=False, python=sys.version.split()[0],
                  sqlite=sqlite3.sqlite_version, issues=issues)
    result["next"] = ("python3 -B scripts/connect.py start" if intact else "请重新取得完整技能包")
    print(json.dumps(result, ensure_ascii=False))
    return int(bool(issues))


if __name__ == "__main__":
    sys.exit(main())
