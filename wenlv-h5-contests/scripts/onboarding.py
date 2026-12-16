"""Private, resumable first-run checks. No scheduler, credentials or user profile."""
import json
import os
import secrets
import time

import bridge
from bridge import require


def identity(queue):
    """Include the expected location even before the user's first queue exists."""
    return bridge.sha(bridge.encode([queue.get(k) for k in
                                    ("location_sha256", "initialized", "local_db_id")]))


def checkpoint(args, root, manifest, queue, prior):
    # The calling Dot keeps the digest in the original task. Changing the file's
    # intent, environment or random nonce invalidates an earlier continuation.
    path = root / "onboarding.json"
    current = dict(manifest=manifest, queue=identity(queue),
                   runtime=bridge.sha(os.fsencode(root)))
    if args.action == "guide":
        intent = "work" if args.work else ("verify" if args.verify else "inspect")
        record = dict(current, intent=intent, nonce=secrets.token_hex(16), prior=prior)
        raw = bridge.encode(record)
        if os.path.lexists(path):
            bridge.small(path)
        stage = root / (record["nonce"] + ".tmp")
        bridge.write(stage, raw)
        os.replace(stage, path)
    else:
        raw = bridge.small(path)
        require(secrets.compare_digest(bridge.sha(raw), args.ticket),
                "请在原任务使用当前接入凭据，不能代用其他轮次")
        record = json.loads(raw)
        require(record["queue"] == current["queue"], "制作库或原目录已变化，请核对原任务")
        require(record["manifest"] == manifest and record["runtime"] == current["runtime"],
                "技能版本或接入目录已变化，请核对原任务")
        require(record["intent"] in ("work", "verify", "inspect"), "原委托无法核实")
    return dict(ticket=bridge.sha(raw), intent=record["intent"], prior=record["prior"])


def binding(session, queue):
    # Only non-reversible identifiers enter the isolated verification directory.
    return dict(session=bridge.sha(session["ticket"].encode()), queue=identity(queue))


def channel(native_available, wait_seconds, check_active):
    """Bounded recheck within a live task. Never start a watcher or issue a task here."""
    end = time.monotonic() + wait_seconds
    while True:
        check_active()
        exe, state = bridge.codex_status()
        if exe or native_available or time.monotonic() >= end:
            return exe, state
        time.sleep(max(0, min(5, end - time.monotonic())))


def advice(step, action, message=""):
    return dict(step=step, action=action, message=message)


def dependencies(result):
    py = result.get("python", {})
    if py.get("ready") is False:
        state = py["status"]
        if state == "python_version":
            return advice(state, "ask_user", "这台电脑的 Python 版本偏低。请安装 Python 3.9 或更高版本，然后回到这个对话。")
        if state in ("no_venv", "no_installer"):
            return advice(state, "ask_user", "当前 Python 缺少创建独立环境的组件。请用含 venv 和 pip 的完整 Python 安装包补齐。")
        if state == "install_failed":
            return advice(state, "check_host", "安装依赖没有完成，请确认这台电脑可以连接 PyPI。")
        if state == "incomplete":
            return advice(state, "check_host", "已有的 Python 环境缺少组件，需核查原环境。请保留原目录。")
        return advice(state, "check_host", "请检查当前 Python 环境和个人目录的可写权限。")
    problem = result.get("browser", {}).get("error", "")
    if "沙箱" in problem or ("运行库" in problem and "安装失败" not in problem):
        return advice("browser_runtime", "check_host", "浏览器启动检查没有通过。请检查系统运行库或改用支持沙箱的制作环境。")
    if "超时" in problem or "连接" in problem or "安装失败" in problem:
        return advice("browser_install", "check_host", "浏览器组件未能就绪，请检查下载连接和磁盘空间。")
    return advice("browser", "check_host", "浏览器未通过离线操作检查，请核对当前设备支持和可用的浏览器。")


def explain(result, session):
    state = result["state"]
    if state == "missing_dependencies":
        hint = dependencies(result)
    elif state == "cli_unavailable":
        key = result["cli_status"]
        messages = {
            "missing": "这台电脑上暂未找到可用的 Codex。请安装或更新 Codex，我会再检查连接。",
            "login_required": "请在这台电脑上用本人的 ChatGPT 账号登录 Codex。密码和验证码只在登录页填写。检测到登录后，我会接着办。",
            "unavailable": "暂时无法读取 Codex 登录状态。请确认此设备的 Codex 能正常打开。"
        }
        hint = advice("codex_" + key, "ask_user" if key != "unavailable" else "check_host",
                      messages[key])
    elif state == "native_task_required":
        hint = advice("native", "verify_original_task" if result.get("existing_round") else "dispatch_native")
    elif state in ("expired", "check_previous_task"):
        hint = advice(state, "verify_original_task")
    elif state == "previously_verified":
        hint = advice("existing", "check_existing")
    elif state == "dependencies_ready":
        hint = advice("prepared", "await_request", "环境检查已通过。需要找赛并制作时，在这里说「开始」即可。")
    else:
        require(state == "verified" and result["ready"], "接入状态无法核实")
        hint = advice("verified", "continue_work" if session["intent"] == "work" else "done")
    result["onboarding"] = dict(hint, ticket=session["ticket"], intent=session["intent"])
    return result
