#!/usr/bin/env python3
"""检查解压包与运行依赖，不查用户资料或触发外发。"""
import ast, hashlib, importlib.util, json, sqlite3, sys
from pathlib import Path

base=Path(__file__).resolve().parents[1]
def main():
    if sys.version_info<(3,9):raise RuntimeError("需要 Python 3.9 或更新版本")
    issues=[]
    for row in (base/"SHA256SUMS").read_text(encoding="utf-8").splitlines():
        sha, name=row.split('  ',1)
        path=base/name
        if path.is_symlink() or base not in path.resolve().parents or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=sha:
            issues.append(name)
        elif name.endswith(".py"):
            ast.parse(path.read_text(encoding="utf-8"),feature_version=(3,9))
    for module in ('cryptography','docx'):
        if not importlib.util.find_spec(module):issues.append(module)
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo('Asia/Shanghai')
    except (ImportError,KeyError):issues.append('tzdata')
    print(json.dumps(dict(intact_and_ready=not issues,sqlite=sqlite3.sqlite_version,issues=issues),ensure_ascii=False))
    return int(bool(issues))

if __name__=="__main__":
    sys.exit(main())
