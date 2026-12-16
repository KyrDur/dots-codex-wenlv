#!/usr/bin/env python3
"""核验解压包并安装到当前用户的技能目录。不会初始化资料、邮箱、任务或授权。"""
import argparse
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import zipfile

NAME = "wenlv-h5-contests"
MANIFEST = "SHA256SUMS"
FILES = {
    "SKILL.md", "requirements.txt", "START_HERE.md",
    "scripts/connect.py", "scripts/onboarding.py", "scripts/bridge.py", "scripts/browser_setup.py", "scripts/python_setup.py",
    "scripts/check.py", "scripts/ledger.py", "scripts/profile.py", "scripts/read_page.py",
    "scripts/fill_form.py", "scripts/production.py", "scripts/replies.py",
    "scripts/progress.py", "scripts/playcheck.py", "scripts/install.py", "scripts/delivery.py",
    "scripts/daily.py", "scripts/discovery.py", "scripts/archive.py", "scripts/mail_guard.py", "scripts/workbook.mjs",
    "scripts/runtime.py", "scripts/run_report.py", "references/runtime.md",
    "references/contest.md", "references/setup.md", "references/ledger.md",
    "references/submit.md", "references/replies.md", "references/production.md",
    "references/playcheck.md", "references/dispatch.md", "references/login.md", "references/mail.md",
}
LIMIT = 4 * 1024 * 1024


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def normal(path, *, directory=False, own=False):
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    require(valid and not (getattr(info, "st_file_attributes", 0) & 0x400),
            "文件、链接或目录类型异常")
    if own and hasattr(os, "getuid"):
        require(info.st_uid == os.getuid() and not info.st_mode & 0o022, "目标归属或写权限异常")
    return info


def load(path):
    info = normal(path)
    require(0 < info.st_size <= LIMIT, "包内文件为空或超出上限")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        require(os.path.samestat(info, opened), "文件已被替换")
        data = stream.read(LIMIT + 1)
        require(len(data) == info.st_size, "读取期间文件已变化")
        return data


def named(data):
    header = data.decode("utf-8-sig").split("---", 2)
    return len(header) == 3 and not header[0].strip() and any(
        line.strip() == "name: " + NAME for line in header[1].splitlines())


def verify(root):
    normal(root, directory=True)
    for sub in ("scripts", "references"):
        normal(root / sub, directory=True)
    manifest = load(root / MANIFEST)
    records = {}
    for line in manifest.decode("utf-8").splitlines():
        sha, sep, name = line.partition("  ")
        require(sep and re.fullmatch(r"[0-9a-f]{64}", sha) and name in FILES and name not in records,
                "摘要表格式、白名单或唯一性校验未通过")
        records[name] = sha
    require(set(records) == FILES, "摘要表不完整，请重新下载完整协作版")
    blobs = {MANIFEST: manifest}
    for name, sha in records.items():
        raw = load(root / name)
        require(hashlib.sha256(raw).hexdigest() == sha, "文件摘要不一致 " + name)
        if name.endswith(".py"):
            compile(raw, name, "exec")
        blobs[name] = raw
    require(named(blobs["SKILL.md"]), "技能标识有误")
    return blobs


def installed(root):
    """Unknown data at the destination is never moved, copied, or removed."""
    normal(root, directory=True, own=True)
    files = {}
    for p in root.iterdir():
        names = [p]
        if p.name in {"scripts", "references"}:
            normal(p, directory=True, own=True)
            names = list(p.iterdir())
        for entry in names:
            name = entry.relative_to(root).as_posix()
            require(name in FILES or name == MANIFEST, "已有目录包含其他文件，保留原目录并停止安装")
            normal(entry, own=True)
            files[name] = load(entry)
    require(not files or ("SKILL.md" in files and named(files["SKILL.md"])), "目标不是同名技能")
    return files


def preserve(parent, contents):
    with tempfile.NamedTemporaryFile(dir=parent, prefix=".wenlv-backup-", suffix=".zip",
                                     delete=False) as stream:
        path = Path(stream.name)
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for name, data in sorted(contents.items()):
                z.writestr(NAME + "/" + name, data)
        stream.flush()
        os.fsync(stream.fileno())
    with zipfile.ZipFile(path) as z:
        require(z.testzip() is None and all(z.read(NAME + "/" + k) == v for k, v in contents.items()),
                "备份回读失败，未替换原目录")
    return path


def exchange(a, b):
    """Use a single atomic directory exchange when the operating system supports it."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        result = libc.renamex_np(os.fsencode(a), os.fsencode(b), 2)  # RENAME_SWAP
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, os.fsencode(a), -100, os.fsencode(b), 2)  # RENAME_EXCHANGE
    else:
        return False
    if result == 0:
        return True
    code = ctypes.get_errno()
    if code in {errno.ENOSYS, errno.ENOTSUP, errno.EINVAL}:
        return False
    raise OSError(code, os.strerror(code))


def publish(staged, dest, old, blobs):
    if old is None:
        require(not dest.exists() and not dest.is_symlink(), "目标目录已出现，请重新核对")
        os.rename(staged, dest)
        try:
            require(installed(dest) == blobs, "安装回读失败")
        except BaseException:
            os.rename(dest, staged)
            raise
        return "rename"
    require(installed(dest) == old, "旧版本有变动，未覆盖")
    if exchange(staged, dest):
        try:
            require(installed(dest) == blobs and installed(staged) == old, "升级回读失败")
        except BaseException:
            require(exchange(staged, dest), "回滚失败，保留备份")
            raise
        return "exchange"
    # Windows and filesystems without exchange support use a recoverable pair of renames.
    previous = staged.with_suffix(".previous")
    require(not previous.is_symlink() and not previous.exists(), "恢复目录已占用")
    os.rename(dest, previous)
    try:
        os.rename(staged, dest)
        try:
            require(installed(dest) == blobs, "升级回读失败")
        except BaseException:
            os.rename(dest, staged)
            raise
    except BaseException:
        os.rename(previous, dest)
        raise
    shutil.rmtree(previous)
    return "rename_with_rollback"


def install(src, target, upgrade=False, check=False):
    blobs = verify(src)
    result = {"checked": len(FILES), "sha256sums": hashlib.sha256(blobs[MANIFEST]).hexdigest()}
    if check:
        return dict(result, status="verified")
    raw = target.expanduser().absolute()
    require(raw.name not in ("", ".", "..") and not raw.is_symlink(), "目标路径无效")
    require(not raw.parent.is_symlink(), "父目录不能为链接")
    dest = raw.parent.resolve() / raw.name
    require(src != dest and src not in dest.parents and dest not in src.parents, "安装与解压目录不能重叠")
    parent = dest.parent
    parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    normal(parent, directory=True, own=True)
    lock = parent / (".install-" + hashlib.sha256(os.fsencode(dest)).hexdigest()[:16])
    lock.mkdir(mode=0o700)
    try:
        old = installed(dest) if dest.exists() or dest.is_symlink() else None
        if old == blobs:
            return dict(result, dest=str(dest), status="unchanged")
        require(not old or upgrade, "已有其他版本。请核对后明确使用 --upgrade")
        with tempfile.TemporaryDirectory(prefix=".wenlv-new-", dir=parent) as tmp:
            staged = Path(tmp)
            for name, data in blobs.items():
                file = staged / name
                file.parent.mkdir(mode=0o700, exist_ok=True)
                with file.open("xb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            require(verify(staged) == blobs, "临时副本校验失败")
            if old:
                result["backup"] = str(preserve(parent, old))
            result["publication"] = publish(staged, dest, old, blobs)
        return dict(result, dest=str(dest), status="upgraded" if old else "installed")
    finally:
        lock.rmdir()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=Path.home() / ".codex" / "skills" / NAME,
                        help="当前用户的目标技能目录，默认 ~/.codex/skills/wenlv-h5-contests")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="只核对解压包，不安装")
    mode.add_argument("--upgrade", action="store_true", help="备份现有同名技能后升级，回读失败自动回滚")
    args = parser.parse_args()
    script = Path(__file__).absolute()
    require(not script.is_symlink() and not script.parent.is_symlink() and not script.parents[1].is_symlink(),
            "请从解压后的真实目录启动")
    return install(script.resolve(strict=True).parents[1], args.dest, args.upgrade, args.check)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except (ValueError, OSError, SyntaxError, zipfile.BadZipFile) as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
