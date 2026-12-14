"""Find or provision a private Chromium driver. Readiness requires a real offline click."""

import base64
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from urllib.request import HTTPRedirectHandler, build_opener
import zipfile


VERSION = "1.66.0"
NODE = "node.exe" if os.name == "nt" else "node"
# Base64 SHA-256 of the official wheels at https://pypi.org/project/playwright/1.66.0/#files.
# Only use the self-contained JS driver. No Python package import or pip/npm is needed.
WHEELS = {
    ("Darwin", "x86_64"): "pOQsN7dbog4JRNEla4Cm5xV6QJqnvW2cQ8gtfYyeJVw=",
    ("Darwin", "arm64"): "tUwveQi+lapEP/dP0cD4QsqHsL7wCGUsM55a4n5Iv50=",
    ("Linux", "x86_64"): "HHYeOdW2ZeONmav5OXgepB1NI6GMFhaDgWw1PZcmoUM=",
    ("Linux", "arm64"): "EF8xJJtwM5YxNWAbMSx0MziYRb0sq71z4vX9bis+Z/M=",
    ("Windows", "x86_64"): "fl3D7L5zJC+F3AN53LGPOZOKmrJGPMlgZivXzTvsr30=",
    ("Windows", "arm64"): "Gho2FqAhLVu6Ng5pXUbSY2TB0CyXIWnPLv0mjdg+VDE=",
}


class SetupError(Exception):
    """Safe to display, without command output, private paths or proxy details."""


def private_directory(path):
    info = path.lstat()
    if (path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400 or not path.is_dir()
            or hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o022)):
        raise SetupError("浏览器运行目录归属、链接或写权限异常")


class DirectOnly(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise SetupError("PyPI 地址发生重定向，已停止安装")


def download_wheel(target):
    arch = platform.machine().lower()
    arch = {"amd64": "x86_64", "aarch64": "arm64"}.get(arch, arch)
    pin = WHEELS.get((platform.system(), arch))
    if not pin:
        raise SetupError("当前平台无适配的 Playwright 驱动包")
    digest = base64.b64decode(pin)
    client = build_opener(DirectOnly)
    with client.open(f"https://pypi.org/pypi/playwright/{VERSION}/json", timeout=20) as response:
        release = json.loads(response.read(1024 * 1024))
    url = next((item["url"] for item in release["urls"]
                if item["digests"]["sha256"] == digest.hex()), "")
    if not url.startswith("https://files.pythonhosted.org/packages/") or not url.endswith(".whl"):
        raise SetupError("PyPI 缺少与预置 SHA-256 一致的 Playwright 包")
    actual = hashlib.sha256()
    with client.open(url, timeout=45) as response, target.open("xb") as output:
        for chunk in iter(lambda: response.read(1024 * 1024), b""):
            if output.tell() + len(chunk) > 80 * 1024 * 1024:
                raise SetupError("Playwright 安装包超过大小限制")
            actual.update(chunk)
            output.write(chunk)
    if actual.digest() != digest:
        raise SetupError("Playwright 安装包 SHA-256 不符，未执行")


def install_driver(dest):
    with tempfile.TemporaryDirectory(prefix=".pw-", dir=dest.parent) as staging:
        wheel = Path(staging) / "driver.whl"
        download_wheel(wheel)
        with zipfile.ZipFile(wheel) as archive:
            for item in archive.infolist():
                if item.filename.startswith("playwright/driver/"):
                    archive.extract(item, staging)
        driver = Path(staging) / "playwright/driver"
        (driver / NODE).chmod(0o700)
        driver.rename(dest)


def configured(key):
    value = Path(os.environ.get(key, ""))
    return value if value.is_absolute() else None


def trusted_file(path):
    """Skip relative, working-directory and publicly writable executable candidates."""
    if not path.is_absolute() or not path.is_file() or path.parent == Path.cwd():
        return False
    resolved = path.resolve(strict=True)
    if resolved.parent == Path.cwd():
        return False
    if hasattr(os, "getuid"):
        for item in (resolved, resolved.parent):
            info = item.stat()
            if info.st_uid not in (0, os.getuid()) or info.st_mode & 0o002:
                return False
    return True


def drivers(dest):
    """Never resolve modules from a work order, the process cwd or NODE_PATH."""
    codex = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node"
    python_driver = Path(sysconfig.get_path("purelib")) / "playwright/driver"
    local = shutil.which(NODE)
    supplied = configured("PLAYWRIGHT_MODULE")
    if supplied and supplied.is_file():
        supplied = supplied.parent
    if local and Path(local).is_absolute():
        node = Path(local)
        if supplied:
            yield node, supplied
        prefix = node.resolve().parent
        for directory in (prefix / "node_modules", prefix.parent / "lib/node_modules",
                          prefix.parent / "node_modules"):
            for name in ("playwright", "playwright-core"):
                yield node, directory / name
    for driver in (dest, python_driver):
        yield driver / NODE, driver / "package"
    node = codex / "bin" / NODE
    yield node, codex / "node_modules/playwright"
    yield node, codex / "node_modules/playwright-core"


def browsers():
    explicit = configured("CHROME_EXEC")
    if explicit:
        yield explicit
    if sys.platform == "darwin":
        for folder in (Path("/Applications"), Path.home() / "Applications"):
            for name in ("Google Chrome", "Chromium"):
                yield folder / (name + ".app") / "Contents/MacOS" / name
    elif os.name == "nt":
        for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            if configured(var):
                yield configured(var) / "Google/Chrome/Application/chrome.exe"
    else:
        for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
            location = shutil.which(name)
            if location and Path(location).is_absolute():
                yield Path(location)


def user_cache():
    explicit = configured("PLAYWRIGHT_BROWSERS_PATH")
    if explicit:
        return explicit
    if os.name == "nt":
        prefix = configured("LOCALAPPDATA") or Path.home() / "AppData/Local"
    elif sys.platform == "darwin":
        prefix = Path.home() / "Library/Caches"
    else:
        prefix = configured("XDG_CACHE_HOME") or Path.home() / ".cache"
    return prefix / "ms-playwright"


def runtime_env(node, module, cache):
    paths = [str(node.parent)]
    paths += [p for p in os.defpath.split(os.pathsep) if os.path.isabs(p)]
    if os.name == "nt" and configured("SystemRoot"):
        paths.append(str(configured("SystemRoot") / "System32"))
    return dict(PATH=os.pathsep.join(paths), PLAYWRIGHT_MODULE=str(module),
                PLAYWRIGHT_BROWSERS_PATH=str(cache or ""), CHROME_EXEC="")


def run(node, args, env, timeout, data=b"", work=None):
    # No account profile, JS startup flags, download mirrors or inherited secrets.
    with tempfile.TemporaryDirectory(prefix="pw-", dir=work) as tmp:
        isolated = {k: os.environ[k] for k in ("SystemRoot", "LANG") if k in os.environ}
        isolated.update({k: tmp for k in ("TMP", "TMPDIR", "TEMP", "USERPROFILE", "HOME",
                                           "LOCALAPPDATA", "APPDATA", "XDG_CACHE_HOME")})
        return subprocess.run([str(node), *args], cwd=tmp, input=data, capture_output=True,
                              env={**isolated, **env}, timeout=timeout)


PROBE = r"""
const {chromium} = require(process.env.PLAYWRIGHT_MODULE);
const fs = require('node:fs');
const options = JSON.parse(fs.readFileSync(0,'utf8'));
async function check(executablePath) {
  const browser = await chromium.launch({headless:true, chromiumSandbox:true,
    executablePath:executablePath || undefined, timeout:10000});
  try {
    const page = await browser.newPage({offline:true, serviceWorkers:'block',
      acceptDownloads:false, permissions:[]});
    page.setDefaultTimeout(3000);
    await page.setContent('<button onclick="this.textContent=1">0</button>');
    await page.getByRole('button',{name:'0',exact:true}).click();
    await page.getByRole('button',{name:'1',exact:true}).waitFor({state:'visible'});
    if (!(await page.screenshot()).length) throw Error('Empty image');
    return {node:process.version, chromium:browser.version(), executablePath};
  } finally { await browser.close(); }
}
(async () => {
  for (const file of new Set(['',chromium.executablePath(),...options])) {
    if (file && !fs.existsSync(file)) continue;
    try { process.stdout.write(JSON.stringify(await check(file))); return; }
    catch(e) { process.stderr.write(String(e.message).slice(0,5000)); }
  }
  process.exitCode = 3;
})();
"""


def probe(node, module, cache, root):
    env = runtime_env(node, module, cache)
    options = [str(p) for p in browsers() if trusted_file(p) and os.access(p, os.X_OK)]
    process = run(node, ["-e", PROBE], env, 45, json.dumps(options).encode(),
                  work=root if root.is_dir() else None)
    if process.returncode:
        if re.search(rb"no usable sandbox|running as root|failed to move to new namespace|"
                     rb"error while loading shared libraries|missing dependencies|library not loaded|"
                     rb"0xc0000135", process.stderr, re.I):
            raise SetupError("Chromium 缺少系统运行库或无法启用沙箱，请检查宿主环境")
        return None, process.returncode == 3
    result = json.loads(process.stdout)
    env["CHROME_EXEC"] = result["executablePath"]
    return dict(node=result["node"], chromium=result["chromium"], ready=True, env=env,
                node_path=str(node)), True


def find_driver(candidates, cache, root):
    """Prefer any working combination to downloading a missing browser."""
    caches = [cache] if cache.is_dir() else []
    caches.append(user_cache())
    usable = None
    for node, module in candidates:
        try:
            if (os.pathsep in str(node.parent) or not trusted_file(node)
                    or not trusted_file(module / "package.json")
                    or not trusted_file(module / "index.js")):
                continue
            pkg = json.loads((module / "package.json").read_bytes())
            if (pkg["name"] not in ("playwright", "playwright-core")
                    or not re.fullmatch(r"\d+\.\d+\.\d+[a-zA-Z0-9.\-]*", pkg["version"])):
                continue
            for path in dict.fromkeys(caches):
                result, valid = probe(node, module, path, root)
                if result:
                    return dict(result, playwright=pkg["version"]), None
                if valid and not usable and trusted_file(module / "cli.js"):
                    usable = node, module, pkg["version"]
        except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
            continue
    return None, usable


def ensure_browser(root: Path, install: bool) -> dict:
    """Return only the overlay needed by playcheck.py. Inspection never downloads."""
    status = dict(ready=False, env={}, installed=[], node="", chromium="", playwright="", error="")
    try:
        root = root.expanduser().absolute()
        if install and not root.exists():
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        dest, cache = root / ("driver-" + VERSION), root / "browsers"
        for folder in (root, dest, cache):
            if folder.exists() or folder.is_symlink():
                private_directory(folder)
        result, usable = find_driver(drivers(dest), cache, root)
        if not result and not usable and install:
            if dest.exists():
                raise SetupError("私有 Playwright 驱动无法启动，请检查平台或运行库")
            install_driver(dest)
            status["installed"].append("playwright-driver")
            result, usable = find_driver([(dest / NODE, dest / "package")], cache, root)
        if result:
            return dict(status, **result)
        if not usable:
            raise SetupError("未找到可启动的 Node 和 Playwright 驱动")
        if not install:
            raise SetupError("Chromium 离线点击检查未通过")
        node, module, version = usable
        env = runtime_env(node, module, cache)
        proc = run(node, [str(module / "cli.js"), "install", "--only-shell", "chromium"],
                   env, 1800, work=root)
        if proc.returncode:
            raise SetupError("Chromium 安装失败，请检查官方源连接、磁盘空间和系统运行库")
        status["installed"].append("chromium")
        result, _ = probe(node, module, cache, root)
        if not result:
            raise SetupError("Chromium 安装后离线点击检查未通过，请检查系统运行库和沙箱")
        return dict(status, **result, playwright=version)
    except SetupError as exc:
        status["error"] = str(exc)
    except subprocess.TimeoutExpired:
        status["error"] = "Chromium 安装或启动超时"
    except (OSError, ValueError, KeyError, TypeError, HTTPException, zipfile.BadZipFile):
        status["error"] = "浏览器驱动准备失败，请检查 PyPI 连接、磁盘空间及目录权限"
    return status
