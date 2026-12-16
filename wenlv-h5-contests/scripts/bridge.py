"""Once-only file exchange with a Codex task. No production data or account details."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time

import install

TTL = 3600
NAME = install.NAME
HEX = re.compile(r"[a-f0-9]{64}")


def require(ok, why):
    if not ok:
        raise ValueError(why)


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def private(path, create=False):
    path = Path(path).expanduser().absolute()
    require(".." not in path.parts and not path.is_symlink(), "请指定私有真实目录")
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = install.normal(path, directory=True, own=True)
    require(not hasattr(os, "getuid") or not info.st_mode & 0o077, "请使用权限为 0700 的独立目录")
    return path.resolve(strict=True)


def write(path, data):
    with path.open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def small(path):
    require(install.normal(path, own=True).st_size <= 8192, "核验文件过大")
    return install.load(path)


def manifest(source):
    files = install.verify(source)
    return dict(manifest_sha256=sha(files[install.MANIFEST]), files=len(files),
                total_bytes=sum(map(len, files.values())))


def fresh(request, expected):
    require(isinstance(request, dict) and request.get("id") == expected
            and type(request.get("time")) is int and 0 <= time.time() - request["time"] < TTL,
            "核验已过期或轮次不一致，请查明原任务状态后重新核验")


def expected_file(request, summary):
    fresh(request, request["id"])
    require(request["source"] == summary, "Codex 使用的技能版本与经办端不符")
    return encode(dict(request_sha256=sha(encode(request)), id=request["id"], **summary))


def issue(root, source, mode, *, work_requested=False, binding=None):
    """Only work/ is the Codex working directory. Keep the original challenge outside it."""
    links = private(root / "links", True)
    run_id = secrets.token_hex(16)
    place = links / run_id
    place.mkdir(mode=0o700)
    work = private(place / "work", True)
    request = dict(id=run_id, time=int(time.time()), source=manifest(source), mode=mode)
    if binding is not None:
        request["binding"] = binding
    if work_requested:
        # Bind this round's requested continuation to both the private pin and the receipt.
        request["purpose"] = "find_and_make_once"
    install.install(source, work / NAME)
    write(place / "pin.json", encode(request))
    write(work / "request.json", encode(request))
    return work, run_id


def location(root, run_id):
    require(isinstance(run_id, str) and re.fullmatch("[0-9a-f]{32}", run_id), "无效的核验轮次")
    place = private(private(root / "links") / run_id)
    return place, private(place / "work")


def reply(source):
    """Executed by the producer, using only the skill copy in the task directory."""
    work = private(source.parent)
    require(source.name == NAME and work.name == "work", "请从本轮任务目录运行回传命令")
    raw = small(work / "request.json")
    request = json.loads(raw)
    require(encode(request) == raw, "核验请求格式已变")
    fresh(request, work.parent.name)
    data = expected_file(request, manifest(source))
    write(work / "receipt.json", data)
    saved = small(work / "receipt.json")
    require(saved == data, "写回后读取不一致")
    return dict(bytes=len(saved), sha256=sha(saved))


def verify(root, source, run_id, task, length, digest, *, mode="native", consume=True):
    place, work = location(root, run_id)
    require(isinstance(task, str) and task.strip() and task.isprintable()
            and len(task) <= 512, "缺少真实任务引用")
    require(type(length) is int and 0 < length <= 8192 and isinstance(digest, str) and HEX.fullmatch(digest),
            "请提供原任务返回的字节数和完整摘要")
    original = small(place / "pin.json")
    request = json.loads(original)
    fresh(request, run_id)
    require(mode in ("cli", "native") and request["mode"] == mode and original == encode(request)
            and original == small(work / "request.json"), "核验请求或派发途径不匹配")
    proof = small(work / "receipt.json")
    require(len(proof) == length and sha(proof) == digest, "实收文件与任务返回的字节数或摘要不符")
    summary = manifest(source)
    require(proof == expected_file(request, summary) and manifest(work / NAME) == summary,
            "回传内容、轮次或技能文件有误")
    result = dict(id=run_id, via=mode, task_ref_sha256=sha(task.encode()),
                  bytes=length, sha256=digest, manifest_sha256=summary["manifest_sha256"],
                  file_verified=True, verified_at=int(time.time()))
    if consume:
        require(not (place / "verified.json").exists(), "本轮已经核实，不重复确认")
        write(place / "verified.json", encode(result))
    return result


def codex_status():
    """Only inspect trusted clients. Do not return their output, credentials or account data."""
    state = "missing"
    candidates = [shutil.which("codex")]
    if sys.platform == "darwin":
        candidates.append("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
    for filename in dict.fromkeys(candidates):
        if not filename or not Path(filename).is_absolute() or Path(filename).parent == Path.cwd():
            continue
        try:
            path = Path(filename).resolve(strict=True)
            if not path.is_file() or path.parent == Path.cwd().resolve():
                continue
            if hasattr(os, "getuid") and any(p.stat().st_uid not in (0, os.getuid())
                                            or p.stat().st_mode & 0o022 for p in (path, path.parent)):
                continue
            if os.name == "nt" and path.suffix.lower() not in (".exe", ".com"):
                continue
            if state == "missing":
                state = "unavailable"
            env = cli_env()
            login = subprocess.run([str(path), "login", "status"], stdin=subprocess.DEVNULL,
                                   env=env, capture_output=True, timeout=20)
            output = (login.stdout + login.stderr).lower()
            if login.returncode == 0 and re.search(rb"(?m)^\s*logged in using chatgpt\b", output):
                return str(path), "ready"
            if b"not logged in" in output or b"logged in using" in output:
                state = "login_required"
        except (OSError, subprocess.TimeoutExpired):
            continue
    return None, state


def find_codex():
    return codex_status()[0]


def cli_env():
    env = dict(os.environ)
    for key in ("CODEX_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL", "PYTHONPATH", "PYTHONHOME",
                "WENLV_PRODUCTION_ROOT", "NODE_OPTIONS"):
        env.pop(key, None)
    return env


def instruction():
    return ("仅在给定的 work 目录操作。不要递归启动任务、调用外部服务或读取其他资料。"
            "使用本机 Python 3.9+ 直接运行 python3 -I -B wenlv-h5-contests/scripts/connect.py reply "
            "（Windows 可用 python）。这条命令只校验任务副本并生成 receipt.json。"
            "只执行一次。成功后原样返回命令输出的 JSON（bytes 和 sha256），不得自行编写回传文件。")


def reply_command(line):
    """Accept an interpreter call (possibly shell-wrapped), never an echoed command."""
    if not isinstance(line, str):
        return False
    try:
        parts = shlex.split(line.replace(chr(92), "/"))
        if not parts:
            return False
        shell = parts[0].rsplit("/", 1)[-1].lower().removesuffix(".exe")
        if shell in ("sh", "bash", "zsh", "powershell", "pwsh", "cmd"):
            if (len(parts) < 3 or parts[-2].lower() not in ("-c", "-lc", "-command", "/c")
                    or any(p.lower() not in ("-noprofile", "-noninteractive") for p in parts[1:-2])):
                return False
            parts = shlex.split(parts[-1])
        return (len(parts) == 5 and re.fullmatch(r"python(?:3(?:[.]\d+)?)?(?:[.]exe)?",
                parts[0].rsplit("/", 1)[-1], re.I) is not None
                and parts[1:3] == ["-I", "-B"]
                and parts[3].removeprefix("./") == NAME + "/scripts/connect.py"
                and parts[4] == "reply")
    except ValueError:
        return False


def read_events(raw):
    """Require a completed real command and its stdout, not a model's success claim."""
    thread = None
    reports = []
    done = False
    for line in raw.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        require(isinstance(event, dict), "Codex 事件格式无效")
        kind = event.get("type")
        if kind == "thread.started":
            require(thread is None and not done, "出现多个 Codex 会话")
            thread = event.get("thread_id")
            require(isinstance(thread, str) and thread.strip(), "缺少任务引用")
        if kind in ("error", "turn.failed"):
            raise ValueError("Codex 核验未完成")
        if kind == "turn.completed":
            require(thread and not done and reports, "任务顺序不正确")
            done = True
        item = event.get("item", {})
        require(isinstance(item, dict), "异常的命令记录")
        if (kind == "item.completed" and item.get("type") == "command_execution"
                and type(item.get("exit_code")) is int and item["exit_code"] == 0
                and reply_command(item.get("command", ""))):
            require(thread and not done, "命令与会话顺序不匹配")
            require(isinstance(item.get("aggregated_output"), str), "命令没有输出")
            for row in item["aggregated_output"].splitlines():
                try:
                    value = json.loads(row)
                except ValueError:
                    continue
                if isinstance(value, dict) and set(value) == {"bytes", "sha256"}:
                    require(type(value["bytes"]) is int and 0 < value["bytes"] <= 8192
                            and isinstance(value["sha256"], str) and HEX.fullmatch(value["sha256"]),
                            "回传摘要格式不合法")
                    reports.append(value)
    require(thread and done and len(reports) == 1, "缺少 Codex 任务、完成事件或唯一的回传摘要")
    return thread, reports[0]


def invoke(executable, work):
    cmd = [executable, "exec", "--ephemeral", "--skip-git-repo-check", "--sandbox",
           "workspace-write", "--json", "-"]
    result = subprocess.run(cmd, cwd=work, env=cli_env(), input=instruction().encode("utf-8"),
                            capture_output=True, timeout=300)
    require(result.returncode == 0, "Codex 任务未完成，请核实登录、网络和用量限制")
    return read_events(result.stdout)
