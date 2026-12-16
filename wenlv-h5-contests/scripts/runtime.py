"""核对原任务状态并为本人原私聊预留一次提示。这里不调度任务，不发送消息。"""
import argparse
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import urlsplit

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from archive import BEIJING, load, moment
from mail_guard import digest, guarded
from production import require
from run_report import ROLES, MAX_AGE, summarize, moment as snapshot_time

AREAS = {**ROLES, "production": "作品制作", "global": "文旅自动化"}
TASKS = {"main": "搜赛并推进参赛", "patrol": "只读核查进展", "daily": "汇总当日进度"}
REASONS = {
    "offline": ("所需电脑离线", "请让这台电脑联网，并保持 ChatGPT 桌面应用打开"),
    "codex_login": ("Codex 登录已失效", "请在原设备用本人的 ChatGPT 账号登录 Codex"),
    "quota": ("Codex 可用额度不足", "请在 Codex 查看可用额度，额度恢复后回到原任务"),
    "login": ("需要本人登录", "请回到原任务，在对应比赛的官方页面完成登录"),
    "signature": ("等待本人签署", "请在原任务核对需签署的文件并亲自完成签署"),
    "verification": ("等待本人验证", "请回到原任务，在原页面完成验证"),
    "access": ("缺少电脑访问权限", "请在目标电脑的 ChatGPT 桌面端打开 Dot 资料，在 Computers 中确认 Allow access"),
    "failure": ("执行失败", "请打开 Dot 的活动记录，查看这次失败需要处理的事项"),
    "task_disabled": ("原排程意外停用", "请在原私聊确认是否恢复该任务"),
    "heartbeat_missing": ("未查到本轮执行记录，运行状态待核实", "请在原任务查看连接和活动记录"),
}
BASE = {"kind", "at", "source_sha256"}


def hashed(text):
    return sha256(text.encode("utf-8")).hexdigest()


def initialize(sql, account):
    sql("CREATE TABLE binding(account_sha256 TEXT NOT NULL)")
    sql("INSERT INTO binding VALUES(?)", (account,))
    sql("CREATE TABLE control(state TEXT NOT NULL, at TEXT, roles TEXT NOT NULL)")
    sql("INSERT INTO control VALUES('unconfigured',NULL,'{}')")
    sql("""CREATE TABLE issues(scope TEXT PRIMARY KEY, reason TEXT, at TEXT NOT NULL,
           notified TEXT NOT NULL, source TEXT NOT NULL)""")
    sql("""CREATE TABLE events(key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
           kind TEXT NOT NULL, scope TEXT NOT NULL, at TEXT NOT NULL,
           delivery TEXT NOT NULL, message_sha256 TEXT UNIQUE)""")


def plain_label(value):
    require(isinstance(value, str) and 0 < len(value) <= 90 and value.strip() == value
            and value.isprintable() and not re.search(
                r"https?[:：]|www\.|[<>@\[\]\x60\\]|(?:令牌|验证码|密码|密钥)|\d{7,}", value, re.I),
            "仅接受不含账号、链接和凭证的公开简称")
    return value


def area(row):
    scope = row.get("scope", "global")
    require(isinstance(scope, str), "影响范围不完整")
    if re.fullmatch(r"case:[a-zA-Z0-9_-]{1,100}", scope):
        title = plain_label(row.get("label")) if row["kind"] == "blocked" or "label" in row else "该场比赛"
        return "case:" + hashed(scope), title
    require(scope in AREAS and "label" not in row, "请明确受影响的原任务或赛事")
    return scope, AREAS[scope]


def calendar(schedules, now):
    require(isinstance(schedules, dict) and "main" in schedules and schedules.keys() <= ROLES.keys(),
            "缺少已回读的主任务")
    stamps, roles = [], {}
    for name, title in ROLES.items():
        if name not in schedules:
            continue
        spec = schedules[name]
        require(isinstance(spec, dict) and spec.keys() <= {
            "enabled", "automation_id", "next_run_at", "times", "interval_minutes"
        } and spec.get("enabled") is True, "排程未确认启用")
        task = spec.get("automation_id")
        require(isinstance(task, str) and task.strip() and hashed(task) not in roles.values(),
                "缺少原任务标识或重复角色")
        roles[name] = hashed(task)
        require(("times" in spec) != ("interval_minutes" in spec), "需给出一种已核实的运行频率")
        if "times" in spec:
            slots = spec["times"]
            require(isinstance(slots, list) and slots and all(isinstance(t, str) and re.fullmatch(
                r"(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", t) for t in slots), "北京时间格式错误")
            frequency = "每天 " + "、".join(sorted(set(slots)))
        else:
            minutes = spec["interval_minutes"]
            require(type(minutes) is int and minutes > 0, "巡检间隔无效")
            frequency = f"每 {minutes} 分钟"
        if "next_run_at" in spec:
            upcoming = moment(spec["next_run_at"])
            require(upcoming > now, "请重新读取下一次运行时间")
            frequency += f"，下次 {upcoming:%m月%d日 %H:%M:%S}"
        else:
            require(name == "patrol" and "interval_minutes" in spec, "缺少下一次运行时间")
        stamps.append(f"· {title}（{TASKS[name]}）{frequency}")
    return roles, "\n".join(stamps)


def blocked_message(row, title, now):
    reason = row["reason"]
    description, prompt = REASONS[reason]
    if "detail" in row:
        description += "，" + plain_label(row["detail"])
    heading = "⚠️" if reason in ("failure", "task_disabled", "heartbeat_missing") else "⏸"
    parts = [f"{heading} {title}，{description}。"]
    if row["action_required"]:
        parts.append(prompt + "。")
    else:
        parts.append("暂时无需你操作。")
    if "url" in row:
        url = row["url"]
        require(isinstance(url, str) and len(url) <= 400 and re.fullmatch(
            r"https://[a-zA-Z0-9.-]+(?::\d+)?(?:/[\w./~-]*)?", url)
            and "." in (urlsplit(url).hostname or ""), "仅可使用无私有参数的官方公开页面")
        parts.append(url)
    if "retry_at" in row:
        retry = moment(row["retry_at"])
        require(retry > now, "复查时间须在未来")
        parts.append(f"下次复查为北京时间 {retry:%m月%d日 %H:%M}。")
    if "reset_at" in row:
        reset = moment(row["reset_at"])
        require(reason == "quota" and reset > now, "仅记录服务方确认的额度恢复时间")
        parts.append(f"平台预计北京时间 {reset:%m月%d日 %H:%M} 恢复额度。")
    if row["scope"].startswith("case:"):
        parts.append("只暂停这场比赛的相关步骤。")
    return "\n".join(parts)


def change(sql, row, args, current, at, now):
    kind = row["kind"]
    state = current["state"]
    if kind == "stopped":
        require(set(row) == BASE | {"stop_verified"} and row["stop_verified"] is True
                and args.control == "stopped", "需先回读停控结果")
        if state == "stopped":
            return "", "silent"
        sql("UPDATE control SET state='stopped',at=?", (at,))
        sql("DELETE FROM issues")
        return ("已确认文旅自动化停止。需要恢复时，在原私聊说「恢复文旅赛事自动化」，"
                "我会先核对原任务和进度。"), "reply"
    require(args.control == "running", "停止后禁止后台提示")
    if kind in ("started", "resumed"):
        resumed = kind == "resumed"
        require(set(row) == BASE | {"schedules"} | ({"continued"} if resumed else set()),
                "启用或恢复字段不完整")
        if resumed:
            require(args.resume_authorized and row["continued"] is True and state == "stopped",
                    "须由本人明确恢复并核实已接续")
        else:
            require(state != "stopped", "不能用首次启动解除停止")
        roles, timing = calendar(row["schedules"], now)
        previous = json.loads(current["roles"])
        if args.closed_role:
            require(resumed and set(args.closed_role) <= previous.keys(), "请核实已单独关闭的排程")
            for role in set(args.closed_role):
                del previous[role]
        if state == "active" or (resumed and previous):
            require(roles == previous, "原任务范围已变化，请复核排程")
        if state == "active":
            return "", "silent"
        sql("UPDATE control SET state='active',at=?,roles=?", (at, json.dumps(roles)))
        title = "文旅自动化已恢复，原任务已继续" if resumed else "文旅自动化已启用"
        return (f"🟢 {title}（北京时间）\n{timing}\n需要你操作时，我会在这里提醒。"
                "随时可在这里说「停止文旅赛事自动化」。"), "unknown"

    require(state == "active" and "scope" in row, "未确认持续运行或缺少影响范围")
    scope, title = area(row)
    if scope in ROLES:
        require(scope in json.loads(current["roles"]), "未登记该任务")
    old = sql("SELECT * FROM issues WHERE scope=?", (scope,)).fetchone()
    require(not old or moment(at) >= moment(old["at"]), "事件不能早于同一范围的最新核验")
    if kind == "blocked":
        require(row.keys() <= BASE | {"scope", "label", "reason", "action_required", "detail",
                                     "retry_at", "reset_at", "url"}
                and row.get("reason") in REASONS and type(row.get("action_required")) is bool,
                "缺少已核实的原因或处理方式")
        reason = row["reason"]
        message = blocked_message(row, title, now)
        notified = json.loads(old["notified"]) if old else []
        visible = (row["action_required"] or args.already_notified) and reason not in notified
        if visible:
            notified.append(reason)
        sql("INSERT OR REPLACE INTO issues VALUES(?,?,?,?,?)",
            (scope, reason, at, json.dumps(notified), row["source_sha256"]))
        if visible and message:
            return message, "unknown"
    elif kind == "recovered":
        require(row.keys() <= BASE | {"scope", "continued", "label"} and row.get("continued") is True,
                "尚未核实原步骤已继续")
        require(old and old["reason"] and moment(at) > moment(old["at"])
                and old["source"] != row["source_sha256"], "缺少先前阻碍或新的恢复证据")
        sql("UPDATE issues SET reason=NULL,at=?,notified='[]',source=? WHERE scope=?",
            (at, row["source_sha256"], scope))
        if json.loads(old["notified"]):
            return f"🟢 {title}已恢复，原步骤已继续，无需重复操作。", "unknown"
    else:
        raise ValueError("未知状态事件")
    return "", "silent"


def observe(sql, args, now):
    require(args.continuous and args.owner_verified and args.history_checked,
            "须核实持续委托、本人私聊和已有提醒")
    row = load(args.event)
    require(BASE <= row.keys() and row["kind"] in ("started", "resumed", "blocked", "recovered", "stopped"),
            "状态事件不完整")
    kind = row["kind"]
    require(not args.closed_role or kind == "resumed", "仅在明确恢复时核对原可选任务")
    scope, _ = area(row)
    evidence = digest(row["source_sha256"])
    row["source_sha256"] = evidence
    key = hashed("|".join((kind, scope, evidence)))
    fingerprint = hashed(json.dumps([row, sorted(args.closed_role)], sort_keys=True, allow_nan=False))
    old = sql("SELECT * FROM events WHERE key=?", (key,)).fetchone()
    if old:
        require(old["fingerprint"] == fingerprint, "同一核验依据内容冲突")
        return dict(key=key, send_once=False, reply_only=False, delivery=old["delivery"], message="")
    current = sql("SELECT * FROM control").fetchone()
    observed = moment(row["at"])
    require(observed <= now and (not current["at"] or observed >= moment(current["at"])),
            "状态时间超前或早于上次启停")
    require(now - observed <= MAX_AGE or kind == "stopped", "需回读最新状态，不能发送历史通知")
    at = observed.isoformat()
    if kind in ("stopped", "resumed"):
        last = sql("SELECT MAX(at) FROM events").fetchone()[0]
        require(not last or observed >= moment(last), "启停不能早于已核实事件")
    message, delivery = change(sql, row, args, current, at, now)
    if args.already_notified and message:
        delivery, message = "merged", ""
    sql("INSERT INTO events VALUES(?,?,?,?,?,?,NULL)", (key, fingerprint, kind, scope, at, delivery))
    return dict(key=key, send_once=delivery == "unknown", reply_only=delivery == "reply",
                delivery=delivery, message=message)


def inspect_watch(sql, path, now):
    """Independent read-only comparison. A missing heartbeat is not evidence of a stop."""
    control = sql("SELECT * FROM control").fetchone()
    if control["state"] != "active":
        return dict(state=control["state"], checks=[])
    raw = load(path)
    try:
        observed = snapshot_time(raw["observed_at"])
        require(moment(control["at"]) <= observed <= now and now - observed <= MAX_AGE,
                "需回读最新状态")
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        return dict(state="unknown", checks=[], gap="快照缺失、已过期或早于本次启用，请回查宿主")
    report = summarize(raw, now)
    if report.get("stopped"):
        return dict(state="stopped", checks=[])
    if not report.get("schedules"):
        return dict(state="unknown", checks=[], gap="缺少近期运行依据，请回查宿主")
    checks, gaps = [], []
    for role, expected in json.loads(control["roles"]).items():
        task = report["schedules"].get(role)
        if not task or hashed(raw["schedules"][role]["automation_id"]) != expected:
            gaps.append(role)
            continue
        if task["enabled"] is False:
            checks.append(dict(scope=role, reason="task_disabled"))
        elif not task["history_verified"]:
            gaps.append(role)
        elif (task["last_state"] in ("FAILED", "EXPIRED") and
              moment(task["last_finished_at"]) >= moment(control["at"])):
            checks.append(dict(scope=role, reason="failure"))
        elif task["enabled"] is not True:
            gaps.append(role)
        elif {"expected_by", "expected_since"} & raw["schedules"][role].keys():
            # A deadline supplied by an independent monitor, including its grace period.
            try:
                start = moment(raw["schedules"][role]["expected_since"])
                due = moment(raw["schedules"][role]["expected_by"])
                require(moment(control["at"]) <= start < due, "监控窗口不符")
            except (KeyError, ValueError, TypeError, OverflowError):
                gaps.append(role)
                continue
            if due <= observed and (not task["latest_slot"] or moment(task["latest_slot"]) < start):
                checks.append(dict(scope=role, reason="heartbeat_missing"))
        elif not task["last_started_at"]:
            gaps.append(role)
    return dict(state="review" if checks else ("unknown" if gaps else "checked"),
                checks=checks, unverified=gaps)


def run(argv, now=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--account-sha256", required=True, type=digest)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", allow_abbrev=False).add_argument("--confirmed-new", action="store_true", required=True)
    commands.add_parser("status", allow_abbrev=False)
    watch = commands.add_parser("watch", allow_abbrev=False)
    watch.add_argument("snapshot", type=Path)
    event = commands.add_parser("observe", allow_abbrev=False)
    event.add_argument("event", type=Path)
    for flag in ("continuous", "owner-verified", "history-checked", "already-notified", "resume-authorized"):
        event.add_argument("--" + flag, action="store_true")
    event.add_argument("--control", choices=("running", "stopped"), required=True)
    event.add_argument("--closed-role", action="append", choices=("patrol", "daily"), default=[])
    ack = commands.add_parser("record", allow_abbrev=False)
    ack.add_argument("key", type=digest)
    ack.add_argument("--message-sha256", type=digest, required=True)
    args = parser.parse_args(argv)
    now = (now or datetime.now(BEIJING)).astimezone(BEIJING)

    def operate(sql, args):
        if args.command == "observe":
            return observe(sql, args, now)
        if args.command == "watch":
            return inspect_watch(sql, args.snapshot, now)
        if args.command == "record":
            updated = sql("""UPDATE events SET message_sha256=?,delivery='sent'
                             WHERE key=? AND delivery IN ('unknown','sent')
                             AND (message_sha256 IS NULL OR message_sha256=?)""",
                          (args.message_sha256, args.key, args.message_sha256))
            require(updated.rowcount == 1, "未认领或回执冲突，请查原消息")
            return dict(key=args.key, delivery="sent")
        result = dict(sql("SELECT state,at FROM control").fetchone())
        result["blocked"] = [dict(row) for row in sql(
            "SELECT scope,reason,at FROM issues WHERE reason IS NOT NULL ORDER BY at")]
        result["unknown"] = [row[0] for row in sql("SELECT key FROM events WHERE delivery='unknown'")]
        return result

    return guarded(args, "runtime.sqlite3", initialize, operate, readonly=args.command == "watch")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(run(sys.argv[1:]), ensure_ascii=False, indent=2))
    except (ValueError, TypeError, OSError, RuntimeError, KeyError, OverflowError, RecursionError, sqlite3.Error):
        sys.exit("运行依据、权限或原记录未通过核验。请回查原任务，不发送或补发提醒。")
