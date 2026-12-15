#!/usr/bin/env python3
"""本地投稿台账。仅做本机事务和材料存证，所有外部操作由宿主执行。"""
import argparse
import datetime as dt
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import tempfile
import time
import unicodedata
from urllib.parse import urlsplit
import uuid

STAGES = ("registration", "submission")
WEB_ACTIONS = ("deploy", "submit", "publish")
# Ordered only for compact display. Submission, receipt and publication are
# independent facts. Never infer one from a higher-ranked observation.
WEB_RESULTS = ("deployed", "under_review", "approved", "entry_registered",
               "submitted", "received", "published", "rejected")
RESULTS = ("unknown", "sent", "registered", "bounced") + WEB_RESULTS
WAITS = {"login": 0, "device": -2}
SCHEMA = """
CREATE TABLE binding(owner TEXT, account TEXT, stopped INTEGER DEFAULT 0);
CREATE TABLE projects(
 key TEXT PRIMARY KEY, title TEXT, stopped INTEGER DEFAULT 0,
 note TEXT, wait_until INTEGER, lease_hash TEXT, expires INTEGER);
CREATE TABLE stages(
 key TEXT, stage TEXT, manifest TEXT, digest TEXT, approval TEXT,
 attempt TEXT UNIQUE, result TEXT, PRIMARY KEY(key,stage));
CREATE TABLE history(
 id INTEGER PRIMARY KEY, at INTEGER, key TEXT, stage TEXT, event TEXT, detail TEXT);
"""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def clean(value):
    require(value and value.strip() == value and value.isprintable(), "参数为空或含首尾空格、控制符")
    return value


def encoded(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, type=Path, help="当前用户已初始化的私有绝对目录")
    parser.add_argument("--account-sha256", required=True, help="由当前登录账号独立计算的 SHA256")
    commands = parser.add_subparsers(dest="cmd", required=True)

    def command(name, help_text, *, optional=False, stage=False, lease=False):
        p = commands.add_parser(name, help=help_text, description=help_text)
        p.add_argument("--key", required=not optional, help="主办方和赛事届次的固定唯一标识")
        if stage:
            p.add_argument("--stage", required=True, choices=STAGES)
        if lease:
            p.add_argument("--lease", required=True, help="claim 返回的租约")
        return p

    command("add", "登记新赛事").add_argument("--title", required=True)
    command("status", "只读查看全局或单场状态和记录", optional=True)
    command("stop", "立即停用全部或单场，撤销租约和待执行授权", optional=True)
    command("resume", "用户明确要求后解除指定范围的停止或等待", optional=True)
    command("claim", "获取独占租约").add_argument("--ttl", type=int, default=900, help="秒，1 至 3600")
    command("release", "主动释放租约", lease=True)
    p = command("checkpoint", "记录进度，可释放租约并等待", lease=True)
    p.add_argument("--note", required=True)
    p.add_argument("--wait-until", help="含时区的 ISO 8601 时间、login、device 或 manual")
    p.add_argument("--reminder-key", help="登录或设备验证本轮的稳定非敏感标识，仅预留首次提醒")
    p = command("session", "经办方实查同一页面后登记本次登录证据", stage=True, lease=True)
    p.add_argument("--digest",required=True,help="本阶段已冻结的内容摘要")
    p.add_argument("--action", choices=WEB_ACTIONS, help="多步网页投稿必须指定本次实际动作")
    p.add_argument("--evidence",type=Path,required=True,help="本机私有的脱敏核对记录")
    p = command("freeze", "冻结本阶段全部文件和唯一目标", stage=True, lease=True)
    p.add_argument("--channel", choices=("web", "email"), required=True)
    p.add_argument("--target", required=True, help="单个邮箱或 HTTPS 表单网址")
    p.add_argument("--review", type=Path, required=True, help="本阶段真实验收记录，永不作为投稿附件")
    p.add_argument("--delivery", type=Path, help="作品投稿需要 Dots 验收后导出的交付记录，不能作为附件")
    p.add_argument("--file", type=Path, action="append", required=True, help="材料文件，可重复")
    for name, label in (("authorize", "登记用户逐场逐阶段的明确授权"), ("begin", "消耗授权，锁定本阶段唯一一次外部动作")):
        p = command(name, label, stage=True, lease=name == "begin")
        p.add_argument("--digest", required=True, help="freeze 返回的完整摘要")
        if name == "authorize":
            p.add_argument("--approval", required=True, help="可追溯的用户授权消息标识")
        else:
            p.add_argument("--action", choices=WEB_ACTIONS, help="多步网页投稿必须指定本次实际动作")
    p = command("reconcile", "登记只读核对所得证据和结果", stage=True)
    p.add_argument("--attempt", required=True)
    p.add_argument("--result", required=True, choices=RESULTS)
    p.add_argument("--source", help="可回查的服务端记录标识")
    p.add_argument("--evidence", type=Path, help="服务端凭证原件文件")
    a = parser.parse_args(argv)
    if a.key is not None:
        a.key = clean("".join(unicodedata.normalize("NFKC", a.key).casefold().split()))
    return a


def private(path, directory=False):
    info = path.lstat()
    require((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
            "目录、文件类型或链接异常")
    if hasattr(os, "getuid"):
        require(info.st_uid == os.getuid() and not info.st_mode & 0o077, "目录或文件不属于当前用户或权限过宽")


def identity(a):
    require(a.home.is_absolute() and a.home.resolve(strict=True) == a.home, "home 须为真实绝对目录")
    private(a.home, True)
    path = a.home / "binding.json"
    private(path)
    obj = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(obj, dict) and set(obj) == {"owner_id", "account_sha256"}, "绑定文件异常")
    account = a.account_sha256.lower()
    require(re.fullmatch("[0-9a-f]{64}", account) and isinstance(obj["account_sha256"], str)
            and hmac.compare_digest(account, obj["account_sha256"].lower()), "当前登录账号与目录不匹配")
    return str(uuid.UUID(obj["owner_id"])), account


def snapshot(home, path):
    require(path.is_file() and not path.is_symlink(), "须提供普通文件原件")
    root = home / "ledger-files"
    root.mkdir(mode=0o700, exist_ok=True)
    private(root, True)
    slot = Path(tempfile.mkdtemp(dir=root))
    dest = slot / clean(path.name)
    with path.open("rb") as src, dest.open("xb") as out:
        digest, size = hash_stream(src, out)
        out.flush()
        os.fsync(out.fileno())
    require(size, "拒绝空文件")
    dest.chmod(0o400)
    return {"path": str(dest), "sha256": digest, "bytes": size}


def hash_stream(src, out=None):
    digest, size = hashlib.sha256(), 0
    for block in iter(lambda: src.read(1024 * 1024), b""):
        digest.update(block)
        size += len(block)
        if out is not None:
            out.write(block)
    return digest.hexdigest(), size


def verify_snapshot(home, item):
    root = home / "ledger-files"
    private(root, True)
    path = Path(item["path"])
    require(path.resolve(strict=True) == path and path.parent.parent == root, "材料越界")
    private(path.parent, True)
    private(path)
    with path.open("rb") as src:
        require(hash_stream(src) == (item["sha256"], item["bytes"]), "材料已变动，禁止执行")


def verify(home, manifest):
    for item in manifest["files"] + [manifest["review"]] + ([manifest["delivery"]] if "delivery" in manifest else []):
        verify_snapshot(home, item)
    review_check(manifest)


def review_check(manifest):
    record = json.loads(Path(manifest["review"]["path"]).read_text(encoding="utf-8"))
    require(all(record.get(k)==manifest[k] for k in ("key","stage","channel","target")), "验收与本场目标不符")
    url = urlsplit(record["rules_url"])
    require(url.scheme in ("http","https") and url.hostname and not url.username,"缺本届官方来源")
    due = record["deadline"]
    require(isinstance(due,str) and due not in ("login","manual"),"缺正式截止日期")
    if len(due) == 10:
        # 只公布日期时按赛事所在时区核对日期，截止当天仍由经办端核实收件状态。
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(record["timezone"])
        require(dt.datetime.now(zone).date() <= dt.date.fromisoformat(due),"本阶段已截止")
    else:
        deadline(due)
    required = record["required"]
    files = {Path(item["path"]).name: item["sha256"] for item in manifest["files"]}
    require(isinstance(required,list) and required and set(required)<=files.keys(), "主办方必交材料未齐")
    require(files == record["files"],"附件、正文或表单与验收摘要不符")
    checks = ("eligible","format","truthful","rights","personal_data","signing","ai_disclosure")
    require(all(record["checks"].get(k) is True for k in checks), "赛事、署名、签署或资料未核实")
    require(bool(clean(record["basis"])), "缺核对依据")
    if manifest["stage"]=="submission":
        from delivery import validate_submission
        require("delivery" in manifest,"缺少制作验收记录")
        score,threshold = record["score"], record["threshold"]
        require(type(score) in (float,int) and type(threshold) in (float,int) and
                85 <= threshold <= score <= 100, "质量验收未通过")
        require(bool(clean(record["playthrough"])) and record["work"] in files, "缺实玩复测或正式作品")

        validate_submission(manifest, record, files)


def deadline(value):
    if value is None:
        return None
    if value == "login":
        return 0
    if value == "manual":
        return -1
    moment = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(moment.tzinfo and moment.timestamp() > time.time(), "等待时间需在未来并含时区")
    return int(moment.timestamp() + 0.999999)


def target(a):
    value = clean(a.target)
    require(not re.search(r"\s", value), "目标不能含空白")
    if a.channel == "email":
        require(re.fullmatch(r"[A-Za-z0-9_+.'%-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", value), "须为单一邮箱")
    else:
        url = urlsplit(value)
        require(url.scheme == "https" and url.hostname and url.username is None and "\\" not in value,
                "须为无嵌入账号的 HTTPS 表单网址")
    return value


def bind_plan(manifest):
    """Only the frozen review can opt in to additional external actions."""
    review = json.loads(Path(manifest["review"]["path"]).read_text(encoding="utf-8"))
    if "actions" in review:
        plan = review["actions"]
        require(manifest["channel"] == "web" and manifest["stage"] == "submission"
                and isinstance(plan, list) and plan and plan[0] == "deploy"
                and all(step in WEB_ACTIONS for step in plan) and len(plan) == len(set(plan)),
                "多步交件只支持网页投稿，以 deploy 开始，每种动作最多一次")
        manifest["actions"] = plan
    if "device_required" in review:
        require(type(review["device_required"]) is bool, "设备验证标志必须为布尔值")
        if review["device_required"]:
            require(manifest["channel"] == "web", "设备验证仅适用网页")
            manifest["device_required"] = True


def next_step(actions, facts):
    """An attempt blocks its own replay even if its response was lost."""
    if "rejected" in facts:
        return None
    done = {"deploy": {"deployed", "approved"}, "submit": {"submitted", "received"},
            "publish": {"published"}}
    for step, record in actions.items():
        if record["attempt"]:
            # A late proof from a previous attempt cannot resolve this attempt.
            observed = set(record["milestones"])
            if not observed & done[step]:
                return None
            if "under_review" in observed and not observed & {"approved", "published"}:
                return None
            continue
        # Some platforms register entries while deploying, before publication.
        if facts & done[step]:
            continue
        if step == "publish" and "approved" not in facts:
            return None
        if step == "submit" and "entry_registered" in facts:
            return None  # Registration without an explicit submission needs clarification.
        return step
    return None


def progress(sql, row, manifest, verify_home=None):
    """Fold append-only events from the existing ledger without a second store."""
    steps = {step: dict(action=step, attempt=None, result=None, source=None, milestones=[])
             for step in manifest["actions"]}
    attempts, facts, source = {}, set(), None
    for item in sql("SELECT event,detail FROM history WHERE key=? AND stage=? "
                    "AND event IN ('begin','reconcile') ORDER BY id", (row["key"], row["stage"])):
        detail = json.loads(item["detail"])
        step, attempt = detail["action"], detail["attempt"]
        current = steps[step]
        if item["event"] == "begin":
            require(detail["digest"] == row["digest"] and not current["attempt"]
                    and attempt not in attempts, "多步执行记录与原单不符")
            attempts[attempt] = step
            current.update(attempt=attempt, result="unknown")
            continue
        require(attempts.get(attempt) == step, "核验记录与动作不符")
        if detail.get("source"):
            require(not source or source == detail["source"], "官方记录标识冲突")
            source = current["source"] = detail["source"]
        result = detail["result"]
        if result != "unknown":
            if verify_home is not None:
                verify_snapshot(verify_home, detail["evidence"])
            facts.add(result)
            if result not in current["milestones"]:
                current["milestones"].append(result)
                current["milestones"].sort(key=WEB_RESULTS.index)
            if current["result"] == "unknown" or WEB_RESULTS.index(result) > WEB_RESULTS.index(current["result"]):
                current.update(result=result, evidence=detail["evidence"])
    require(row["attempt"] == next(reversed(attempts), None), "原动作记录不完整，禁止重复办理")
    return dict(actions=list(steps.values()), milestones=[r for r in WEB_RESULTS if r in facts],
                next_action=next_step(steps, facts), source=source)


def reconcile(a, sql, event, row):
    require(row and row["attempt"], "未找到对应动作")
    pair = (a.key, a.stage)
    manifest = json.loads(row["manifest"])
    flow = progress(sql, row, manifest) if "actions" in manifest else None
    detail = dict(attempt=a.attempt, result=a.result)
    if flow:
        step = next((r["action"] for r in flow["actions"] if r["attempt"] == a.attempt), None)
        require(step and (a.result == "unknown" or a.result in WEB_RESULTS), "动作或平台状态不符")
        require(not a.source or not flow["source"] or a.source == flow["source"], "须沿用原官方记录标识")
        detail["action"] = step
    else:
        require(row["attempt"] == a.attempt, "未找到对应动作")
    if a.result != "unknown" or a.source or a.evidence:
        require(a.source and a.evidence, "须提供服务端记录标识和原始凭证")
        detail["source"] = clean(a.source)
        require(a.evidence.is_file() and not a.evidence.is_symlink(), "须提供普通文件原件")
        with a.evidence.open("rb") as stream:
            proof_hash, size = hash_stream(stream)
        for item in sql("SELECT detail FROM history WHERE key=? AND stage=? AND event='reconcile'", pair):
            prev = json.loads(item["detail"])
            if all(prev.get(k) == v for k, v in detail.items()) and prev.get("evidence", {}).get("sha256") == proof_hash:
                return dict(key=a.key, stage=a.stage, event=a.cmd, attempt=a.attempt,
                            result=row["result"], duplicate=True)
    if not flow:
        valid = {"unknown": {"unknown","sent","registered","submitted","received","rejected","bounced"},
                 "sent": {"registered","submitted","received","rejected","bounced"},
                 "registered": {"received", "rejected", "bounced"},
                 "submitted": {"received", "rejected", "bounced"}, "received": {"rejected"}}
        require(a.result in valid.get(row["result"], set()), "不允许该状态变更")
        require(a.result != ("registered" if a.stage == "submission" else "submitted"), "结果与阶段不符")
        if a.result == "sent":
            require(manifest["channel"] == "email", "仅邮件可记录为已发")
    if "source" in detail:
        proof = snapshot(a.home, a.evidence)
        require((proof["sha256"], proof["bytes"]) == (proof_hash, size), "凭证发生变化")
        detail["evidence"] = proof
    report = event(**detail)
    result = a.result
    if flow:
        latest = progress(sql, row, manifest)
        result = (latest["milestones"] or ["unknown"])[-1]
        report.update(observed=a.result, result=result, milestones=latest["milestones"])
    sql("UPDATE stages SET result=? WHERE key=? AND stage=?", (result, *pair))
    return report


def run(a):
    require(a.home.is_absolute() and not a.home.is_symlink(), "home 须为真实绝对目录")
    a.home = a.home.resolve(strict=True)
    owner, account = identity(a)
    db = a.home / "ledger.sqlite3"
    read = a.cmd == "status"
    if db.exists() or db.is_symlink():
        private(db)
    elif read:
        return {"initialized": False, "projects": []}
    else:
        require(a.cmd in ("add", "stop") and not (a.cmd == "stop" and a.key), "尚未建账")
    con = sqlite3.connect(db.as_uri() + ("?mode=ro" if read else "?mode=rwc"), uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("BEGIN" if read else "BEGIN IMMEDIATE")
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='binding'").fetchone():
            require(not read and a.cmd in ("add", "stop"), "台账未初始化")
            for statement in SCHEMA.strip().split(";"):
                if statement.strip():
                    con.execute(statement)
            con.execute("INSERT INTO binding(owner,account) VALUES(?,?)", (owner, account))
        bound = con.execute("SELECT * FROM binding").fetchall()
        require(len(bound) == 1 and (bound[0]["owner"], bound[0]["account"]) == (owner, account), "台账归属不匹配")
        result = execute(a, con.execute, owner, bool(bound[0]["stopped"]))
        if not read:
            require(identity(a) == (owner, account), "绑定发生变化")
        con.commit()
        return result
    finally:
        con.close()


def execute(a, sql, owner, stopped):
    key, cmd, stage = a.key, a.cmd, getattr(a, "stage", None)
    now = int(time.time())
    params = (key,) if key else ()
    where = " WHERE key=?" if key else ""
    project = sql("SELECT * FROM projects WHERE key=?", (key,)).fetchone()
    if key and cmd != "add":
        require(project, "赛事未登记")

    def event(**detail):
        sql("INSERT INTO history(at,key,stage,event,detail) VALUES(?,?,?,?,?)",
            (int(time.time()), key, stage, cmd, encoded(detail)))
        return {"key": key, "stage": stage, "event": cmd, **detail}

    if cmd == "status":
        rows = []
        for p in sql("SELECT * FROM projects" + where + " ORDER BY key", params):
            item = dict(p)
            item.pop("lease_hash")
            item["stages"] = []
            for s in sql("SELECT * FROM stages WHERE key=? ORDER BY stage", (p["key"],)):
                stage_item = dict(s, manifest=json.loads(s["manifest"]))
                if "actions" in stage_item["manifest"]:
                    flow = progress(sql, s, stage_item["manifest"])
                    if stopped or p["stopped"] or p["wait_until"] is not None:
                        flow["next_action"] = None
                    stage_item.update(flow)
                item["stages"].append(stage_item)
            rows.append(item)
        history = [dict(r, detail=json.loads(r["detail"])) for r in sql(
            "SELECT * FROM history" + (" WHERE key=? OR key IS NULL" if key else "") + " ORDER BY id", params)]
        return {"initialized": True, "stopped": stopped, "projects": rows, "history": history}
    if cmd in ("stop", "resume"):
        if not key:
            sql("UPDATE binding SET stopped=?", (int(cmd == "stop"),))
        elif cmd == "resume":
            sql("UPDATE projects SET stopped=0,wait_until=NULL WHERE key=?", params)
        else:
            sql("UPDATE projects SET stopped=1 WHERE key=?", params)
        if cmd == "stop":
            sql("UPDATE projects SET lease_hash=NULL,expires=NULL" + where, params)
            # Revoke unused parts of a multi-action approval even after deployment.
            # Historic authorizations and all attempts remain in the audit log.
            sql("UPDATE stages SET approval=NULL" + where, params)
        return event()
    if cmd == "add":
        require(not stopped and not project, "已停止或赛事已存在")
        sql("INSERT INTO projects(key,title) VALUES(?,?)", (key, clean(a.title)))
        return event(title=a.title)
    pair = (key, stage)
    s = sql("SELECT * FROM stages WHERE key=? AND stage=?", pair).fetchone()
    if cmd == "reconcile":
        return reconcile(a, sql, event, s)
    require(not stopped and not project["stopped"], "已停止")
    wait = project["wait_until"]
    # 登录等待允许原任务重新领用检查，不能直接授权、交件或解除停止。
    require(wait is None or (wait in WAITS.values() and cmd == "claim") or 0 < wait <= now, "尚在等待")
    if cmd == "claim":
        require(1 <= a.ttl <= 3600 and (project["expires"] or 0) <= now, "租约有效或有效期超出范围")
        token = secrets.token_hex(24)
        sql("UPDATE projects SET lease_hash=?,expires=?,wait_until=NULL WHERE key=?",
            (hashlib.sha256(token.encode()).hexdigest(), now + a.ttl, key))
        followup = {"resume_check": name for name, code in WAITS.items() if wait == code}
        return {**event(expires=now + a.ttl, **followup), "lease": token}

    def check_lease():
        require((project["expires"] or 0) > time.time() and hmac.compare_digest(
            project["lease_hash"], hashlib.sha256(a.lease.encode()).hexdigest()), "租约错误或过期")

    if cmd != "authorize":
        check_lease()
    if cmd in ("checkpoint", "release"):
        until, reminder = None, {}
        if cmd == "checkpoint":
            until = WAITS[a.wait_until] if a.wait_until in WAITS else deadline(a.wait_until)
            if getattr(a, "reminder_key", None) is not None:
                require(a.wait_until in WAITS, "仅在等待登录或设备验证时预留提醒")
                token = hashlib.sha256(encoded([a.wait_until, clean(a.reminder_key)]).encode()).hexdigest()
                seen = any(json.loads(r["detail"]).get("reminder_hash") == token for r in sql(
                    "SELECT detail FROM history WHERE key=? AND event='checkpoint'", params))
                reminder = {"reminder_hash": token, "notify_once": not seen}
        if cmd == "release" or until is not None:
            sql("UPDATE projects SET lease_hash=NULL,expires=NULL WHERE key=?", params)
        if cmd == "release":
            return event()
        sql("UPDATE projects SET note=?,wait_until=? WHERE key=?", (clean(a.note), until, key))
        return event(note=a.note, wait_until=until, **reminder)
    action = getattr(a, "action", None)
    if s and s["attempt"]:
        require(cmd != "freeze" and "actions" in json.loads(s["manifest"]),
                "该阶段已锁定，仅可只读核对")
    other = sql("SELECT stage,result FROM stages WHERE key=? AND stage<>?", pair).fetchone()
    if stage == "submission":
        require(not other or other["result"] in ("registered", "received"), "报名尚未确认")
    else:
        require(not other or not other["result"], "已交作品，禁止补发报名")
    if cmd == "freeze":
        manifest = {"owner_id": owner, "key": key, "title": project["title"], "stage": stage,
                    "channel": a.channel, "target": target(a)}
        require(a.review.stat().st_size<=1024*1024 and not any(a.review.samefile(x) for x in a.file),
                "验收记录过大或混入投稿文件")
        if stage=="submission":
            require(a.delivery and a.delivery.stat().st_size<=1024*1024 and
                    not any(a.delivery.samefile(x) for x in [a.review,*a.file]),"缺交付记录或混入正式材料")
            manifest["delivery"]=snapshot(a.home,a.delivery)
        manifest["review"]=snapshot(a.home,a.review)
        require(len(set(f.name.casefold() for f in a.file)) == len(a.file), "材料重名")
        manifest["files"] = [snapshot(a.home, f) for f in a.file]
        bind_plan(manifest)
        verify(a.home,manifest)
        check_lease()
        body = encoded(manifest)
        digest = hashlib.sha256(body.encode()).hexdigest()
        sql("INSERT OR REPLACE INTO stages(key,stage,manifest,digest) VALUES(?,?,?,?)", (*pair, body, digest))
        return {**event(digest=digest), **manifest}
    require(s and a.digest == s["digest"] == hashlib.sha256(s["manifest"].encode()).hexdigest(), "冻结摘要不匹配")
    manifest = json.loads(s["manifest"])
    require((manifest["owner_id"], manifest["key"], manifest["stage"]) == (owner, key, stage), "清单归属不匹配")
    verify(a.home, manifest)
    if "actions" in manifest:
        flow = progress(sql, s, manifest, verify_home=a.home)
        require(flow["next_action"], "无可执行的下一步，请核对原动作，禁止重试")
        if cmd != "authorize":
            require(action == flow["next_action"], "须按冻结的顺序办理，禁止重复或跳步")
    else:
        require(not action, "原单未授权多步外发")
    action_field = {"action": action} if action else {}
    if cmd == "session":
        require(manifest["channel"]=="web" and a.evidence.stat().st_size<=65536, "仅供网页操作，记录须小于 64 KiB")
        observation=json.loads(a.evidence.read_text(encoding="utf8"))
        # An explicit device checkpoint remains pending across claims and restarts.
        needs_device = manifest.get("device_required", False)
        for row in sql("SELECT event,detail FROM history WHERE key=? "
                       "AND event IN ('session','checkpoint') ORDER BY id DESC", params):
            prior = json.loads(row["detail"])
            if row["event"] == "session" and prior.get("device_verified") is True:
                break
            if row["event"] == "checkpoint" and prior.get("wait_until") == WAITS["device"]:
                needs_device = True
                break
        device = observation.get("device_verified", not needs_device)
        require(device is True, "缺少本次设备验证，按原会话续办")
        if "device_verified" in observation:
            action_field["device_verified"] = observation.pop("device_verified")
        require(set(observation)=={"seen_at","target","account_matches","original_verified","history_clear","source_ref"}
                and observation["target"]==manifest["target"]
                and all(observation[k] is True for k in ("account_matches","original_verified","history_clear"))
                and type(observation["seen_at"]) is int and 0 <= now-observation["seen_at"] <= 300
                and re.fullmatch("[a-f0-9]{64}",observation["source_ref"]),
                "登录、原稿、历史或核验时间有误")
        check_lease()
        return event(digest=s["digest"],lease_hash=project["lease_hash"],**action_field,**observation)
    if cmd == "authorize":
        approval = clean(a.approval)
        if approval == s["approval"]:
            return dict(key=key, stage=stage, event=cmd, approval=approval, duplicate=True)
        require(not sql("SELECT 1 FROM history WHERE key=? AND stage=? AND event='authorize' AND detail=?",
                        (*pair, encoded({"approval": approval}))).fetchone(), "请取得新的明确授权")
        sql("UPDATE stages SET approval=? WHERE key=? AND stage=?", (approval, *pair))
        return event(approval=approval)
    require(cmd == "begin" and s["approval"], "缺少该赛事本阶段授权")
    check_lease()
    if manifest["channel"]=="web":
        evidence=sql("SELECT detail FROM history WHERE key=? AND stage=? AND event='session' ORDER BY id DESC LIMIT 1",pair).fetchone()
        observed=json.loads(evidence[0]) if evidence else {}
        require(observed.get("digest")==s["digest"] and observed.get("lease_hash")==project["lease_hash"]
                and observed.get("action") == action
                and (not manifest.get("device_required") or observed.get("device_verified") is True)
                and 0 <= time.time()-observed["seen_at"] <= 300, "请经办方实查本次登录和原稿")
    check_lease()
    attempt = uuid.uuid4().hex
    sql("UPDATE stages SET attempt=?,result=coalesce(result,'unknown') WHERE key=? AND stage=?", (attempt, *pair))
    return {**event(attempt=attempt, digest=a.digest, result="unknown", **action_field), **manifest}


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(encoded(run(cli())))
    except (OSError, ValueError, TypeError, AttributeError, KeyError, sqlite3.Error) as error:
        print(encoded({"error": str(error)}), file=sys.stderr)
        sys.exit(1)
