"""在已核验的技能包之外准备 Python。直接执行本文件只检查当前解释器。"""
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile


SCRIPT = Path(__file__).resolve()
SKILL = SCRIPT.parents[1]
REQUIREMENTS = SKILL / "requirements.txt"
APPROVED = ("cryptography>=41", 'tzdata; platform_system == "Windows"', "python-docx>=1.1")
INDEX = "https://pypi.org/simple"
FLAGS = ("-I", "-B", "-X", "utf8")


def dependency_issues():
    """Check actual imports as well as distribution metadata, including timezone data."""
    from importlib.metadata import version
    missing = []
    try:
        from cryptography.fernet import Fernet
        if int(version("cryptography").split(".")[0]) < 41:
            raise ImportError
    except (ImportError, ValueError, OSError, RuntimeError):
        missing.append("cryptography>=41")
    try:
        from docx import Document
        if tuple(map(int, version("python-docx").split(".")[:2])) < (1, 1):
            raise ImportError
    except (ImportError, ValueError, OSError, RuntimeError):
        missing.append("python-docx>=1.1")
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo("Asia/Shanghai")
    except (ImportError, KeyError, OSError, ValueError):
        missing.append("tzdata")
    return missing


def _regular(path, *, directory=False, private=False):
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError
    if hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & (0o077 if private else 0o022)):
        raise ValueError


def _requirements():
    # Pass only approved specifiers as arguments. Never let pip interpret extra
    # directives, URLs or nested files, even if the file changes after verification.
    _regular(REQUIREMENTS)
    if REQUIREMENTS.stat().st_size > 1024:
        raise ValueError
    lines = tuple(REQUIREMENTS.read_text(encoding="utf-8").splitlines())
    if lines != APPROVED:
        raise ValueError
    return lines


def _run(args, work, timeout=30):
    # Only platform essentials. In particular do not forward authentication,
    # Python search paths, package mirrors, .netrc or the caller's pip config.
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "LANG", "LC_ALL") if k in os.environ}
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CACHE_HOME",
                "XDG_CONFIG_HOME", "TMPDIR", "TMP", "TEMP", "UV_CACHE_DIR"):
        env[key] = str(work)
    env.update(PATH=os.defpath, PIP_CONFIG_FILE=os.devnull, UV_PYTHON_DOWNLOADS="never", UV_LINK_MODE="copy")
    try:
        result = subprocess.run(args, env=env, cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=timeout,
                                umask=0o077 if os.name == "posix" else -1)
        return result.stdout if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _probe(python, work, venv=None):
    data = json.loads(_run([python, *FLAGS, str(SCRIPT)], work) or b"null")
    if not data or (venv and Path(data["prefix"]).resolve(strict=True) != venv):
        raise ValueError
    return data


def _venv_python(venv):
    _regular(venv, directory=True, private=True)
    config = venv / "pyvenv.cfg"
    _regular(config)
    lines = config.read_text(encoding="utf-8").lower().splitlines()
    settings = [line.partition("=")[2].strip() for line in lines
                if line.partition("=")[0].strip() == "include-system-site-packages"]
    if settings != ["false"]:
        raise ValueError
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    _regular(python.parent, directory=True)
    if os.name == "nt":
        _regular(python)
    elif python.resolve(strict=True) != Path(getattr(sys, "_base_executable", sys.executable)).resolve(strict=True):
        # Standard POSIX venv launchers are links to this interpreter.
        raise ValueError
    # Inspect before starting Python, which processes .pth files at startup.
    library = venv / ("Lib" if os.name == "nt" else "lib")
    _regular(library, directory=True)
    lib64 = venv / "lib64"
    if lib64.exists() and lib64.resolve(strict=True) != library:
        raise ValueError
    for folder, directories, files in os.walk(library):
        for name in directories:
            _regular(Path(folder) / name, directory=True)
        for name in files:
            _regular(Path(folder) / name)
    return str(python)


def _uv():
    found = shutil.which("uv")
    if not found or not Path(found).is_absolute() or Path(found).parent == Path.cwd():
        return None
    path = Path(found).resolve(strict=True)
    if not path.is_file() or path.parent == Path.cwd():
        return None
    if hasattr(os, "getuid"):
        for item in (path, path.parent):
            info = item.stat()
            if info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022:
                return None
    return str(path)


def _create(venv, work):
    if _run([sys.executable, *FLAGS, "-m", "venv", "--without-pip", str(venv)], work) is not None:
        return True
    uv = _uv()
    return bool(uv and _run([uv, "--no-config", "--offline", "venv", "--python", sys.executable,
                             str(venv)], work) is not None)


def _install(python, work, venv, probe, requirements):
    # A minimal Unix install may lack the OS timezone database.
    if "tzdata" in probe["issues"] and os.name != "nt":
        requirements = (*requirements, "tzdata")
    options = ["--index-url", INDEX, "--only-binary=:all:", *requirements]
    if _run([python, *FLAGS, "-m", "ensurepip"], work, 90) is not None:
        command = [python, *FLAGS, "-m", "pip", "--isolated", "install"]
    elif _run([sys.executable, *FLAGS, "-m", "pip", "--version"], work) is not None:
        # Same interpreter and ABI. Target only the new environment's site-packages.
        target = Path(probe["purelib"])
        if target.resolve(strict=True) != target or venv not in target.parents:
            raise ValueError
        command = [sys.executable, *FLAGS, "-m", "pip", "--isolated", "install", "--target", str(target)]
    else:
        uv = _uv()
        if not uv:
            return "no_installer"
        command = [uv, "--no-config", "--no-cache", "pip", "install", "--python", python]
        return "installed" if _run(command + options, work, 180) is not None else "install_failed"
    command += ["--disable-pip-version-check", "--no-input", "--no-cache-dir", "--no-compile",
                "--retries", "1", "--timeout", "20"]
    return "installed" if _run(command + options, work, 180) is not None else "install_failed"


def ensure_python(root: Path, install: bool) -> dict:
    """Use an existing interpreter first. The caller verifies the skill and creates a private root."""
    current = sys.executable
    issues = []

    def failure(status, hint):
        return dict(ready=False, status=status, python=current, issues=issues, next=hint)

    if sys.version_info < (3, 9):
        return failure("python_version", "请用 Python 3.9 或更高版本重试。")
    try:
        root = Path(root)
        if (not root.is_absolute() or root != root.resolve(strict=True) or root == SKILL
                or SKILL in root.parents or root in SKILL.parents):
            raise ValueError
        _regular(root, directory=True, private=True)
        requirements = _requirements()
        issues = _probe(current, root)["issues"]
        if not issues:
            return dict(ready=True, status="current", python=current, issues=[])
        venv = root / "venv"
        if venv.exists() or venv.is_symlink():
            python = _venv_python(venv)
            issues = _probe(python, root, venv)["issues"]
            if not issues:
                return dict(ready=True, status="reused", python=python, issues=[])
            return failure("incomplete", "已有虚拟环境依赖不完整，请核对并移走该环境后重试。")
        if not install:
            return failure("missing", "使用自动安装补齐当前用户的 Python 依赖。")

        venv.mkdir(mode=0o700)
        keep = False
        try:
            with tempfile.TemporaryDirectory(dir=root) as tmp:
                work = Path(tmp)
                unavailable = "请使用包含 venv 和 ensurepip 的 Python，或安装 uv 后重试。"
                if not _create(venv, work):
                    return failure("no_venv", unavailable)
                python = _venv_python(venv)
                probe = _probe(python, work, venv)
                status = _install(python, work, venv, probe, requirements)
                if status == "no_installer":
                    return failure(status, unavailable)
                if status != "installed":
                    return failure(status, "请检查 PyPI 网络连接及当前平台的二进制包支持，再运行自动安装。")
                python = _venv_python(venv)
                issues = _probe(python, work, venv)["issues"]
                if issues:
                    return failure("verification_failed", "依赖加载检查未通过，请核对 Python 版本后重试。")
            keep = True
            return dict(ready=True, status="installed", python=python, issues=[])
        finally:
            if not keep:
                shutil.rmtree(venv)
    except (OSError, ValueError, RuntimeError, KeyError):
        return failure("invalid_setup", "请核对私有目录、依赖清单和 Python 解释器，保留原有目录后重试。")


if __name__ == "__main__":
    import sqlite3
    print(json.dumps(dict(issues=dependency_issues(), prefix=sys.prefix, sqlite=sqlite3.sqlite_version,
                          purelib=sysconfig.get_path("purelib"))))
