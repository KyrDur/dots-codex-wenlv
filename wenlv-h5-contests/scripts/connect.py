#!/usr/bin/env python3
"""首次接入、Codex 文件回传与离线实玩。不会初始化制作库、发信或投稿。"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

sys.dont_write_bytecode = True
SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE / "scripts"))
import install
import bridge
import onboarding
from bridge import private, require


def arguments():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cmds = p.add_subparsers(dest="action", required=True)
    cmds.add_parser("reply", help="仅供本次 Codex 任务在 work 目录内执行")
    for cmd in ("guide", "resume", "start", "setup", "status", "finish", "play"):
        sub = cmds.add_parser(cmd, allow_abbrev=False)
        sub.add_argument("--runtime", type=Path, default=Path.home()/".wenlv-runtime")
        if cmd in ("guide", "resume"):
            sub.add_argument("--native-available", action="store_true",
                             help="Dot 已核实本轮可原生派 Codex，且双方可访问同一个私有目录")
        if cmd == "guide":
            intent = sub.add_mutually_exclusive_group()
            intent.add_argument("--work", action="store_true", help="接通后继续本次找赛与制作委托")
            intent.add_argument("--verify", action="store_true", help="只核验 Codex 文件回传")
        if cmd == "resume":
            sub.add_argument("--ticket", required=True, help="本次首次引导返回的接续凭据")
            sub.add_argument("--wait-seconds", type=int, default=0, help="原任务内等候 Codex 就绪，最多 300 秒")
        if cmd == "start":
            sub.add_argument("--work", action="store_true",
                             help="本人委托本次找赛和制作时使用。由 Dot 当轮继续，不授予外发或排程权限")
            sub.add_argument("--via", choices=("auto", "native", "cli"), default="auto")
            sub.add_argument("--new-check", action="store_true", help="核实旧任务已结束后主动重测")
        if cmd == "finish":
            sub.add_argument("--id", required=True)
            sub.add_argument("--task-ref", required=True)
            sub.add_argument("--bytes", type=int, required=True)
            sub.add_argument("--sha256", required=True)
        if cmd == "play":
            sub.add_argument("args", nargs=argparse.REMAINDER)
    return p.parse_args()


@contextmanager
def exclusive(root):
    # OS locks are released on process exit, including during a failed download.
    lock = root / "connect.lock"
    require(not lock.is_symlink(), "连接锁为链接")
    if lock.exists():
        install.normal(lock, own=True)
    with lock.open("a+b") as file:
        try:
            if os.name == "nt":
                import msvcrt
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("已有接入任务正在运行，请核对原任务")
        yield


def readiness(root, do_install):
    import python_setup
    import browser_setup
    py_root = root / "python"
    if not do_install and not py_root.exists():
        py = dict(ready=False, status="not_prepared", next="请先运行 setup。")
    else:
        py = python_setup.ensure_python(private(py_root, do_install), install=do_install)
    web = browser_setup.ensure_browser(root, install=do_install)
    return dict(python=py, browser={k: v for k, v in web.items() if k not in ("env", "node_path")},
                dependencies_ready=py["ready"] and web["ready"])


def persist(root, info):
    version = private(private(root / "skills", True) / info["manifest_sha256"], True)
    target = version / install.NAME
    if SOURCE != target:
        install.install(SOURCE, target)
    require(bridge.manifest(target) == info, "持久副本与原版本不一致")
    return str(target)


def queue():
    import production
    value = production.probe(os.environ.get("WENLV_PRODUCTION_ROOT", "~/.wenlv-production"))
    require(value["stopped"] is not True, "制作库已停止，未派接入任务")
    return value


def pending(root, run_id):
    place, work = bridge.location(root, run_id)
    request = json.loads(bridge.small(place / "pin.json"))
    require(request["id"] == run_id, "核验记录不一致")
    if (place / "verified.json").exists():
        return {"state": "previously_verified", "id": run_id}
    if time.time() - request["time"] >= bridge.TTL:
        return {"state": "expired", "id": run_id}
    if request["mode"] == "cli" or (work / "receipt.json").exists():
        return {"state": "check_previous_task", "id": run_id}
    return dict(state="native_task_required", id=run_id, work=str(work),
                prompt=bridge.instruction(), file_exists=(work / "receipt.json").exists(),
                next="由经办 Dot 核实该轮未派发后调用一次原生 Codex 任务，取真实任务标识与回传值执行 finish。")


def active(root):
    path = root / "active.json"
    if not path.exists() and not path.is_symlink():
        return None
    return json.loads(bridge.small(path))["id"]


def select(root, run_id):
    temp = root / (run_id + ".tmp")
    bridge.write(temp, bridge.encode(dict(id=run_id)))
    os.replace(temp, root / "active.json")


def next_for_dot(result):
    """Return an instruction to the host. No work order is created by a connection check."""
    if result.get("state") == "previously_verified":
        action = "check_existing"
        instruction = ("立即查公开赛事，复核当前连接、历史回执与技能版本。"
                       "原连接可用且版本一致就沿用。需要换版核验时核清旧任务结束后加 --new-check，"
                       "完成后同轮继续制作。")
    elif not result["ready"]:
        action = "screen_only"
        instruction = ("先核查公开赛事，同时按接入状态续办。未验通前不派制作单。"
                       "给出本届来源、筛选结果和未解决事项。")
    elif result["queue"].get("in_flight"):
        action = "review_existing"
        instruction = ("先核对原工单和实际制作任务，沿用原稿，不重复派发。"
                       "等待中的单场不影响核查其他赛事。")
    else:
        action = "screen_and_dispatch"
        instruction = ("本轮继续查本届官网，核对互动形式、目标赛道现金、报名和交稿期限。"
                       "核实资格、规则、历史、原库和停控后，给 Codex 派第一场合格作品，实玩、复测、验收。"
                       "仅缺上线或交件许可时先交付私有作品。无合格项则回报已查来源和原因。")
    instruction += ("按 references/contest.md 分组宽搜综合赛与互动应用，先不限定 H5、奖金或赛名。"
                    "将真实查询、待核赛道、复查时间和未入选原因写入原检索记录。")
    dot = dict(scope="find_and_make_once", action=action, instruction=instruction,
               guide="references/dispatch.md", grants_outbound=False, grants_schedule=False)
    if result["queue"].get("accepted_count"):
        dot["recovery"] = "scripts/production.py handoff"
        dot["instruction"] = (
            "先在原制作库只读运行 production.py handoff，按原委托和唯一台账核对已验收工单，"
            "已交或结果不明时只查证。验收件不重复派发，单场受阻时继续其他事项。" + instruction)
    return dot


def connect(args, root, info):
    if args.action in ("guide", "resume"):
        return guided(args, root, info)
    requested = args.action == "start" and getattr(args, "work", False)
    if args.action == "finish" and args.id == active(root):
        place, _ = bridge.location(root, args.id)
        requested = json.loads(bridge.small(place / "pin.json")).get("purpose") == "find_and_make_once"
    result = connect_once(args, root, info)
    if args.action == "finish" and result["state"] == "missing_dependencies":
        result["onboarding"] = dict(onboarding.dependencies(result), retry="finish")
    if requested:
        result["dot"] = next_for_dot(result)
    return result


def guided(args, root, info):
    wait = getattr(args, "wait_seconds", 0)
    require(0 <= wait <= 300, "接入复查时长须在 0 到 300 秒之间")
    prior, initial = active(root), queue()
    session = onboarding.checkpoint(args, root, info["manifest_sha256"], initial, prior)
    binding = onboarding.binding(session, initial)
    work = session["intent"] == "work"
    result = dict(action=args.action, manifest_sha256=info["manifest_sha256"],
                  codex_verified=False, ready=False, queue=initial)

    def check_active():
        current = queue()
        require(onboarding.identity(current) == binding["queue"], "制作库或原目录已变化")
        require(active(root) == prior, "请核查原接入任务，待办轮次已变化")
        result["queue"] = current

    def report(state=None):
        if state:
            result["state"] = state
        if work:
            result["dot"] = next_for_dot(result)
        return onboarding.explain(result, session)

    if args.action == "resume" and prior != session["prior"]:
        require(prior, "原接入任务丢失")
        place, _ = bridge.location(root, prior)
        require(json.loads(bridge.small(place / "pin.json")).get("binding") == binding,
                "接入轮次已经变化，请回到原任务核对")
    result["skill_dir"] = persist(root, info)
    result.update(readiness(root, True))
    check_active()
    if not result["dependencies_ready"]:
        return report("missing_dependencies")
    existing = None
    if prior and session["intent"] != "inspect":
        old = pending(root, prior)
        if old["state"] != "previously_verified":
            result.update(old, existing_round=True)
            return report()
        place, _ = bridge.location(root, prior)
        verified = json.loads(bridge.small(place / "verified.json"))
        require(verified.get("id") == prior and verified.get("file_verified") is True,
                "原回传记录异常，请核实原任务")
        if verified.get("manifest_sha256") == info["manifest_sha256"]:
            existing = old
            if prior != session["prior"]:
                result.update(old, same_version=True)
                return report()

    exe, result["cli_status"] = onboarding.channel(args.native_available, wait, check_active)
    if not exe and not args.native_available:
        return report("cli_unavailable")
    result["via"] = "cli" if exe else "native"
    if session["intent"] == "inspect":
        return report("dependencies_ready")
    if existing:
        result.update(existing, same_version=True)
        return report()

    check_active()
    issue_check(root, result, exe, work, binding)
    return report()


def issue_check(root, result, exe, requested, binding=None):
    """Issue a single pinned challenge. Mark the active round before any external call."""
    work, run_id = bridge.issue(root, SOURCE, "cli" if exe else "native",
                                work_requested=requested, binding=binding)
    select(root, run_id)
    if not exe:
        result.update(pending(root, run_id))
        return
    try:
        task, report = bridge.invoke(exe, work)
    except (OSError, ValueError, subprocess.SubprocessError):
        if binding is None:
            raise
        result.update(state="check_previous_task", id=run_id,
                      next="未确认本轮 Codex 回传。只核实原进程和回传结果，不重复派发。")
        return
    current = queue()
    require(onboarding.identity(current) == onboarding.identity(result["queue"]), "核验期间制作库发生变化")
    result["queue"] = current
    result["receipt"] = bridge.verify(root, SOURCE, run_id, task, report["bytes"], report["sha256"], mode="cli")
    result.update(codex_verified=True, ready=True, state="verified")


def connect_once(args, root, info):
    result = dict(action=args.action, manifest_sha256=info["manifest_sha256"],
                  codex_verified=False, ready=False, queue=queue())
    if args.action != "status":
        result["skill_dir"] = persist(root, info)
    result.update(readiness(root, args.action in ("start", "setup", "finish")))
    prior = active(root)
    if args.action in ("status", "setup"):
        result["state"] = "dependencies_ready" if result["dependencies_ready"] else "missing_dependencies"
        if prior:
            result["last_check"] = pending(root, prior)
            place, work = bridge.location(root, prior)
            if result["last_check"]["state"] == "previously_verified":
                prior_result = json.loads(bridge.small(place / "verified.json"))
                result["last_check"] = dict(prior_result, state="previously_verified",
                    same_version=prior_result.get("manifest_sha256") == info["manifest_sha256"])
        return result
    if not result["dependencies_ready"]:
        return dict(result, state="missing_dependencies",
                    next="请用 setup 补齐依赖，再重试原命令。保留本轮文件和任务，不重新派发。")
    if args.action == "finish":
        require(prior == args.id, "不是当前核验轮次")
        place, _ = bridge.location(root, prior)
        pin = json.loads(bridge.small(place / "pin.json"))
        current = queue()
        require(current.get("local_db_id") == result["queue"].get("local_db_id"), "制作库有变化")
        if "binding" in pin:
            require(pin["binding"]["queue"] == onboarding.identity(current), "核验期间制作库发生变化")
        result["queue"] = current
        result["receipt"] = bridge.verify(root, SOURCE, args.id, args.task_ref, args.bytes, args.sha256)
    else:
        if prior and not args.new_check:
            p = pending(root, prior)
            result.update(p)
            if p["state"] == "previously_verified":
                place, _ = bridge.location(root, prior)
                prior_record = json.loads(bridge.small(place / "verified.json"))
                result["same_version"] = prior_record.get("manifest_sha256") == info["manifest_sha256"]
                result["next"] = "已验过该轮。查看 status，确需重测时使用 --new-check。"
            return result
        exe = None if args.via == "native" else bridge.find_codex()
        if not exe and args.via == "cli":
            return dict(result, state="cli_unavailable", next="请在本人设备登录 Codex 或改用已授权的原生任务。")
        current = queue()
        require(current.get("local_db_id") == result["queue"].get("local_db_id"), "制作库有变化")
        issue_check(root, result, exe, getattr(args, "work", False))
        return result
    result["codex_verified"] = True
    result["ready"] = True
    result["state"] = "verified"
    return result


def emit(value, stream):
    utf8 = (stream.encoding or "").lower() in ("utf-8", "utf8")
    print(json.dumps(value, ensure_ascii=not utf8), file=stream)


def main():
    os.umask(0o077)
    args = arguments()
    info = bridge.manifest(SOURCE)
    if args.action == "reply":
        print(bridge.encode(bridge.reply(SOURCE)).decode(), end="")
        return 0
    target = args.runtime.expanduser().absolute()
    require(SOURCE != target.resolve() and SOURCE not in target.resolve().parents,
            "运行目录必须位于技能目录之外")
    if args.action == "status" and not target.exists() and not target.is_symlink():
        print(json.dumps(dict(action="status", state="not_prepared", ready=False,
                              codex_verified=False, dependencies_ready=False)))
        return 2
    root = private(target, args.action in ("start", "setup", "guide"))
    if args.action == "play":
        from browser_setup import ensure_browser
        web = ensure_browser(root, install=False)
        require(web["ready"], web.get("error") or "请先运行 setup")
        argv = args.args[1:] if args.args[:1] == ["--"] else args.args
        return subprocess.call([sys.executable, "-I", "-B", str(SOURCE/"scripts/playcheck.py"), *argv],
                               env={**os.environ, **web["env"]})
    if args.action == "status":
        result = connect(args, root, info)
    else:
        with exclusive(root):
            result = connect(args, root, info)
    emit(result, sys.stdout)
    if not result["dependencies_ready"]:
        return 2
    if args.action in ("guide", "resume") and result["state"] not in ("verified", "dependencies_ready"):
        return 3
    if args.action == "start" and not result["codex_verified"]:
        return 3
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, sqlite3.Error,
            SyntaxError, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        emit(dict(ready=False, error=reason, next="核对原接入记录，不自动重复派发。"), sys.stderr)
        sys.exit(1)
