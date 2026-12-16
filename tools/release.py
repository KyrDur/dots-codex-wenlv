"""Build a deterministic, allow-listed release. Never access production state."""
import argparse
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
NAME = "wenlv-h5-contests"
SOURCE = ROOT / NAME
VERSION = "v1.8.0"
PREFIX = "dots-codex-wenlv-" + VERSION
START = "新用户启动词.txt"
EXTRAS = {
    "README.md", "docs/使用与验收.md", START, ".gitattributes", ".gitignore",
    "tools/release.py", "tests/test_delivery.py", "tests/test_install.py",
    "tests/test_playcheck.py", "tests/test_production.py", "tests/test_replies.py",
    "tests/test_bridge.py", "tests/test_python_setup.py", "tests/test_browser_setup.py",
    "tests/test_first_run.py", "tests/test_onboarding.py", "tests/test_progress.py", "tests/test_ledger_flow.py",
    "tests/test_daily.py", "tests/test_archive.py", "tests/test_mail_guard.py", "tests/test_discovery.py",
    "tests/test_runtime.py",
}
PRIVATE = re.compile(
    r"/(?:Users|home)/[^/\s]+/|[A-Z]:\\Users\\|"
    r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?<!\d)1[3-9]\d{9}(?!\d)|"
    r"(?<!\d)\d{17}[0-9X](?!\d)|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"(?:gh[pousr]_|github_pat_)[a-z0-9_]{20,}|[0-9a-f]{32,}|"
    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|SUB-[0-9]{4,}|opengame\.io/g/[a-z0-9_-]+", re.I
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(name):
    p = ROOT / name
    require(p.resolve() == p and p.is_file() and p.stat().st_nlink == 1, "非法路径 " + name)
    raw = p.read_bytes()
    text = raw.decode("utf-8")
    require(raw and not PRIVATE.search(text) and "\x00" not in text, "请复核敏感内容 " + name)
    if name.endswith((".md", ".txt")):
        for link in re.findall(r"\]\(([^)#]+)", text):
            if "://" not in link:
                target = (p.parent / link).resolve()
                require(ROOT in target.parents and target.is_file(), "无效链接 " + link)
    return raw


def sums(files):
    return "".join(hashlib.sha256(files[n]).hexdigest() + "  " + n + "\n"
                   for n in sorted(files)).encode("utf-8")


def archive(files, prefix=""):
    buf = io.BytesIO()
    with ZipFile(buf, "w") as handle:
        for name, raw in sorted(files.items()):
            info = ZipInfo(prefix + name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            handle.writestr(info, raw, compress_type=ZIP_DEFLATED, compresslevel=9)
    with ZipFile(buf) as check:
        expected = [prefix + k for k in sorted(files)]
        require(check.testzip() is None and check.namelist() == expected, "压缩包清单错误")
        for name in files:
            require(check.read(prefix + name) == files[name], "归档内容变更 " + name)
    return buf.getvalue()


def isolated_install(blob):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        with ZipFile(io.BytesIO(blob)) as z:
            z.extractall(root / "source")
        src = root / "source" / NAME
        for user in ("本地验收", "second home"):
            home = root / user
            home.mkdir(mode=0o700)
            env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
            for var in ("WENLV_PRODUCTION_ROOT", "PYTHONPATH", "PYTHONHOME", "CODEX_HOME"):
                env.pop(var, None)

            def run(folder, command, *args):
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", str(folder / "scripts" / (command + ".py")), *args],
                    env=env, cwd=home, stdin=subprocess.DEVNULL, capture_output=True,
                    encoding="utf-8", timeout=30
                )
                require(proc.returncode == 0, f"{command} failed: {proc.stderr} {proc.stdout}")
                return json.loads(proc.stdout)

            dest = home / ".codex/skills" / NAME
            require(run(src, "install", "--check")["status"] == "verified", "清单校验失败")
            result = run(src, "install", "--dest", str(dest))
            require(result["status"] == "installed" and Path(result["dest"]) == dest, "安装失败")
            require(run(src, "install", "--dest", str(dest))["status"] == "unchanged", "重复安装异常")
            require(run(dest, "check")["python_ready"], "依赖不完整")
            queue = home / "production"
            def production(*actions):
                return run(dest, "production", "--root", str(queue), *actions)
            require(production("probe")["stopped"] is None and not queue.exists(), "只读检查误建库")
            require(production("init", "--confirmed-new")["initialized"], "制作库未初始化")
            require(production("list") == {"stopped": False, "orders": []}, "队列不是初始状态")
            require(production("stop")["stopped"] and production("list")["stopped"], "停止未生效")
            require(not (home / ".wenlv-private").exists(), "意外初始化个人资料")


def publish(path, raw):
    require(not path.is_symlink(), "拒绝链接 " + path.name)
    if path.is_file() and path.read_bytes() == raw:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        stage = Path(f.name)
        f.write(raw)
    try:
        os.replace(stage, path)
    finally:
        stage.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="核对现有清单，在临时目录验证，不写入发布包")
    args = parser.parse_args()
    read(NAME + "/scripts/install.py")
    spec = importlib.util.spec_from_file_location("skill_install", SOURCE / "scripts/install.py")
    install = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(install)
    files = {name: read(NAME + "/" + name) for name in sorted(install.FILES)}
    bundle = {name: read(name) for name in EXTRAS}
    manifest = sums(files)
    path = SOURCE / install.MANIFEST
    if not args.check:
        publish(path, manifest)
    require(not path.is_symlink() and path.read_bytes() == manifest, "技能清单与源码不一致")
    checked = install.verify(SOURCE)
    require(checked == dict(files, SHA256SUMS=manifest), "技能内容不一致")
    sources = {NAME + "/" + key: value for key, value in checked.items()}
    skill = archive(sources)
    isolated_install(skill)
    bundle.update(sources)
    bundle[NAME + ".zip"] = skill
    assets = {NAME + ".zip": skill, PREFIX + ".zip": archive(bundle, PREFIX + "/"),
              "start-here.txt": bundle[START]}
    assets["SHA256SUMS"] = sums(assets)
    if args.check and (ROOT / (NAME + ".zip")).is_file():
        with ZipFile(ROOT / (NAME + ".zip")) as embedded:
            require(embedded.testzip() is None and sorted(embedded.namelist()) == sorted(sources)
                    and all(embedded.read(n) == raw for n, raw in sources.items()), "随附 ZIP 与校验源码不一致")
    if not args.check:
        dist = ROOT / "dist"
        require(not dist.is_symlink(), "输出目录为链接")
        dist.mkdir(exist_ok=True)
        for name, raw in assets.items():
            publish(dist / name, raw)
    print(f"{VERSION} · {len(checked)} 个技能文件 · {len(bundle)} 个合集文件 · 两个独立安装通过")
    print(assets["SHA256SUMS"].decode(), end="")


if __name__ == "__main__":
    main()
