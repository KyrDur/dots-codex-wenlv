"""Local Dots/Codex production queue. No network calls, submissions, or command execution."""
import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unicodedata
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

LIMITS = dict(visual=25, interaction=25, culture=20, stability=20, delivery=10)
LEASE = 7200
IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}")
HANDOFF_NEXT = {
    "resolve": "check_mandate",
    "production": "deliver_to_owner",
    "single": "reconcile_submission",
    "continuous": "reconcile_continuous",
}
# Closing a separate header reader can release SQLite's process-wide POSIX
# locks. Keep these checks and connections together within this process.
QUEUE_LOCK = threading.Lock()
MISSING = "制作库未初始化或原库缺失，请先核查原环境"


def require(test, text):
    if not test:
        raise ValueError(text)


def encoded(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False,
                       allow_nan=False, separators=(",", ":")) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def name(value):
    require(nonempty(value) and not any(ord(c) < 32 or c in "\\:" for c in value)
            and all(part and not part.startswith(".") for part in value.split("/")),
            "只允许无隐藏项的相对文件名")
    return unicodedata.normalize("NFC", value)


def directory(path, create=False):
    path = Path(path).expanduser().absolute()
    require(".." not in path.parts and not path.is_symlink(), "目录异常")
    if create:
        path.mkdir(mode=0o700, exist_ok=True, parents=True)
    require(stat.S_ISDIR(path.lstat().st_mode), "需要目录")
    return path


def file_reader(path):
    require(stat.S_ISREG(path.lstat().st_mode), "禁止链接及非常规文件")
    f = os.fdopen(os.open(path, os.O_RDONLY | getattr(os,"O_NOFOLLOW",0) | getattr(os,"O_NONBLOCK",0) | getattr(os,"O_BINARY",0)), "rb")
    info = os.fstat(f.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(info,path.lstat()):
        f.close()
        raise ValueError("禁止硬链接及非常规文件")
    return f


def load(path):
    with file_reader(Path(path)) as f:
        data = f.read(1024 * 1024 + 1)
    require(len(data) <= 1024 * 1024, "单份说明最大 1 MiB")
    doc = json.loads(data.decode("utf8"))
    require(isinstance(doc, dict), "需要 JSON 对象")
    return doc


def write_new(path, data):
    with path.open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def snapshot(source, dest=None):
    """Copy and hash exactly the same bytes. Never follow links or open archives."""
    seen, rows = set(), {}

    def visit(folder, prefix):
        for item in directory(folder).iterdir():
            key = name(prefix + item.name)
            require(key.casefold() not in seen, "跨平台文件名冲突")
            seen.add(key.casefold())
            if stat.S_ISDIR(item.lstat().st_mode):
                visit(item, key + "/")
                continue
            with file_reader(item) as f:
                out = None
                if dest is not None:
                    p = dest / key
                    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    out = p.open("xb")
                try:
                    h, size = hashlib.sha256(), 0
                    for data in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(data)
                        size += len(data)
                        if out:
                            out.write(data)
                    if out:
                        out.flush()
                        os.fsync(out.fileno())
                finally:
                    if out:
                        out.close()
            require(size > 0, "文件内容为空")
            rows[key] = dict(bytes=size, sha256=h.hexdigest())

    visit(source, "")
    require(rows, "目录缺少文件")
    return rows


def queue_root(path):
    require(nonempty(os.fspath(path)), "制作目录不能为空")
    try:
        root = Path(path).expanduser().absolute()
        require(".." not in root.parts and not root.is_symlink(), "制作目录异常")
        return root.resolve()
    except RuntimeError as exc:
        raise ValueError("无法解析制作目录，请核查路径和链接") from exc


def queue_path(root):
    info = directory(root).lstat()
    require(not hasattr(os,"getuid") or (info.st_uid == os.getuid() and info.st_mode & 0o077 == 0),
            "请用本人独占的目录，权限 0700")
    return root / "production.sqlite3"


def initialize(root, *, confirmed_new=False):
    """Publish a complete new database without ever replacing an existing one."""
    require(confirmed_new is True, "首次建库须核实全新环境并指定 --confirmed-new")
    root = directory(root, create=True)
    db = queue_path(root)
    occupied = "制作目录非空或已有制作库，请核查原环境，禁止重复初始化"
    require(not any(root.iterdir()), occupied)
    # Reserve the same name across processes. A crash leaves a visible trace
    # for inspection instead of an apparently empty production queue.
    staging = root / ".production-init"
    try:
        staging.touch(mode=0o600, exist_ok=False)
    except FileExistsError as exc:
        raise ValueError(occupied) from exc
    original = staging.lstat()
    try:
        require(set(root.iterdir()) == {staging}, occupied)
        with closing(sqlite3.connect(staging.as_uri() + "?mode=rw", uri=True,
                                     isolation_level=None)) as cx:
            cx.execute("BEGIN IMMEDIATE")
            cx.execute("CREATE TABLE control (id INTEGER PRIMARY KEY, stopped INTEGER)")
            cx.execute("INSERT INTO control VALUES(1,0)")
            cx.execute("""CREATE TABLE orders (
                id TEXT PRIMARY KEY, event TEXT UNIQUE NOT NULL, brief BLOB NOT NULL,
                state TEXT NOT NULL, lease TEXT, until INTEGER, created INTEGER, updated INTEGER)""")
            cx.execute("""CREATE TABLE versions (
                job TEXT, number INTEGER, folder TEXT, manifest BLOB, passed INTEGER,
                delivered INTEGER, accepted INTEGER, reason TEXT, PRIMARY KEY(job,number))""")
            cx.commit()
        require(set(root.iterdir()) == {staging} and os.path.samestat(original, staging.lstat()),
                occupied)
        # link() is atomic and, unlike replace(), refuses a concurrent winner.
        os.link(staging, db)
    finally:
        if os.path.lexists(staging) and os.path.samestat(original, staging.lstat()):
            staging.unlink()
    state = probe(root)
    require(state["initialized"] and os.path.samestat(original, db.lstat()),
            "初始化后制作库已更换或缺失，请核查原环境")
    return state


def probe(path):
    """Inspect the original queue without opening a writer or creating a directory."""
    root = queue_root(path)
    location = digest(os.fsencode(root))
    missing = dict(initialized=False, stopped=None, in_flight=None, accepted_count=None,
                   location_sha256=location)
    try:
        db = queue_path(root)
    except FileNotFoundError:
        return dict(missing, reason="directory_missing")
    try:
        info = db.lstat()
    except FileNotFoundError:
        return dict(missing, reason="database_missing")
    with database(root) as cx:
        stopped = cx.execute("SELECT stopped FROM control WHERE id=1").fetchone()[0]
        total, pending = cx.execute(
            "SELECT count(*), count(CASE WHEN state IS NOT 'accepted' THEN 1 END) FROM orders"
        ).fetchone()
        require(os.path.samestat(info, db.lstat()), "制作库已更换，请核查原任务")
        return dict(initialized=True, stopped=bool(stopped), in_flight=bool(pending),
                    order_count=total, accepted_count=total-pending, location_sha256=location,
                    local_db_id=digest(encoded([location, info.st_dev, info.st_ino])))


@contextmanager
def database(root, *, write=False):
    """Open an existing, intact queue. Neither mode may create or repair a queue."""
    try:
        db = queue_path(root)
        expected = db.lstat()
    except FileNotFoundError as exc:
        raise ValueError(MISSING) from exc
    # SQLite may create shared-memory files when a WAL database is opened read-only.
    # The production queue uses rollback journals. Never ignore a pending recovery.
    with QUEUE_LOCK, file_reader(db) as stream:
        info = os.fstat(stream.fileno())
        require(os.path.samestat(expected, info), "制作库已更换，请核查原任务")
        header = stream.read(20)
        require(header[:16] == b"SQLite format 3\0" and header[18:20] == b"\x01\x01",
                "制作库格式异常或处于 WAL 模式，请在原环境核查")
        for suffix in ("-journal", "-wal", "-shm"):
            require(not os.path.lexists(str(db) + suffix), "制作库仍有事务或待核的日志，请在原环境核查")
        mode = "rw" if write else "ro"
        with closing(sqlite3.connect(db.as_uri() + "?mode=" + mode, uri=True,
                                     timeout=30, isolation_level=None)) as cx:
            if not write:
                cx.execute("PRAGMA query_only=ON")
            cx.execute("PRAGMA trusted_schema=OFF")
            cx.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            require(os.path.samestat(info, db.lstat()), "制作库已更换，请核查原任务")
            tables = cx.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('control','orders','versions')"
            ).fetchall()
            require(len(tables) == 3, "制作库结构不完整，请核查原环境")
            control = cx.execute("SELECT id, stopped FROM control").fetchall()
            require(control in ([(1, 0)], [(1, 1)]), "制作库停止状态异常")
            cx.execute("SELECT id,event,brief,state,lease,until,created,updated FROM orders LIMIT 0")
            cx.execute("SELECT job,number,folder,manifest,passed,delivered,accepted,reason FROM versions LIMIT 0")
            cx.row_factory = sqlite3.Row
            yield cx
            require(os.path.samestat(info, db.lstat()), "制作库已更换，请核查原任务")
            cx.commit()


def validate_request(brief):
    require(all(nonempty(brief.get(k)) for k in ("event_key", "rules_url", "deadline", "requirements")),
            "缺少赛事键、公开规则链接、截止或制作要求")
    url = urlsplit(brief["rules_url"])
    require(url.scheme in ("http", "https") and url.hostname and url.username is None,
            "规则必须是公开链接")
    items = brief.get("deliverables")
    require(isinstance(items, list) and items, "缺交件清单")
    items = brief["deliverables"] = [name(n) for n in items]
    require(len({n.casefold() for n in items}) == len(items), "文件名冲突")
    threshold = brief.setdefault("threshold", 85)
    require(type(threshold) is int and 85 <= threshold <= 100, "阈值须为 85 至 100 的整数")
    require(type(brief.setdefault("independent_required", False)) is bool, "独立评审设置异常")


def score(brief, audit, files, proof, previous=None):
    points, reasons = audit["scores"], audit["basis"]
    require(isinstance(points, dict) and isinstance(reasons, dict)
            and points.keys() == reasons.keys() == LIMITS.keys(), "缺评分项")
    for key, cap in LIMITS.items():
        require(type(points[key]) is int and 0 <= points[key] <= cap and nonempty(reasons[key]),
                "分数或依据不合规 " + key)
    require(audit["review_mode"] in ("self", "independent") and nonempty(audit["reviewer"]),
            "须注明实际评审方式和评审者")
    if audit["review_mode"] == "independent":
        require(name(audit["independent_evidence"]) in proof, "缺少独立评审记录")
    for field in ("blockers", "fixes"):
        require(isinstance(audit[field], list) and all(nonempty(x) for x in audit[field]),
                "阻断项和修复项均应为文本列表")
    play = audit["playthrough"]
    require(isinstance(play, dict) and nonempty(play["environment"]) and nonempty(play["path"])
            and type(play["complete"]) is bool and name(play["evidence"]) in proof,
            "缺少本版实玩记录")
    item = name(play["artifact"])
    require(item in files and files[item]["sha256"] == play["sha256"],
            "实玩文件与成品不一致")
    if previous:
        require(audit["fixes"] and nonempty(audit.get("retest")), "修订版须记录改动和复测")
        require(proof[name(play["evidence"])] not in previous["evidence"].values(),
                "本轮实玩须有新证据")
    total = sum(points.values())
    issues = list(audit["blockers"])
    if total < brief["threshold"]:
        issues.append("得分低于门槛")
    if not play["complete"]:
        issues.append("未完成本轮实玩")
    if brief["independent_required"] and audit["review_mode"] != "independent":
        issues.append("本单需要独立评审")
    if sorted(files) != sorted(brief["deliverables"]):
        issues.append("成品与交付清单不符")
    return total, issues


def latest(cx, job):
    return cx.execute("SELECT * FROM versions WHERE job=? ORDER BY number DESC LIMIT 1",
                      (job,)).fetchone()


def summary(row, vr, now):
    result = dict(id=row["id"], state=row["state"], updated=row["updated"],
                  lease_until=row["until"], active=(row["until"] or 0) > now,
                  version=0, total=None)
    if vr:
        doc = json.loads(vr["manifest"])
        result.update(version=vr["number"], total=doc["total"], issues=doc["issues"],
                      returned_for=vr["reason"], delivered_at=vr["delivered"],
                      accepted_at=vr["accepted"])
    return result


def verify(root, row, vr):
    require(vr and vr["passed"] and not vr["reason"], "当前版本不能交付")
    job, folder = row["id"], vr["folder"]
    require(IDENTIFIER.fullmatch(job) and re.fullmatch(r"v[0-9]+-[a-f0-9]{16}", folder),
            "版本路径异常")
    version = directory(directory(root / job) / folder)
    with file_reader(version / "manifest.json") as f:
        require(f.read(len(vr["manifest"]) + 1) == vr["manifest"], "清单已变")
    doc = json.loads(vr["manifest"])
    require(doc["id"] == job and doc["version"] == vr["number"]
            and doc["request_sha256"] == digest(row["brief"]), "清单与需求不一致")
    for key in ("files", "evidence"):
        require(snapshot(version / key) == doc[key], "实物已变 " + key)
    return dict(delivery_sha256=digest(vr["manifest"]),
                directory=str(version), manifest=doc)


def handoff_record(row, vr, checked, scope, stopped):
    """Rebuild the handoff from verified production data, never from a cached task reply."""
    brief = json.loads(row["brief"])
    validate_request(brief)
    doc = checked["manifest"]
    total, issues = score(brief, doc["review"], doc["files"], doc["evidence"])
    require(not issues and not doc["issues"] and total == doc["total"], "已验收评分与实物不符")
    require(row["state"] == "accepted" and vr["accepted"] and vr["delivered"]
            and doc["at"] <= vr["delivered"] <= vr["accepted"], "验收状态或时间不一致")
    require("".join(unicodedata.normalize("NFKC", brief["event_key"]).casefold().split())
            == row["event"], "验收赛事不一致")
    return dict(order=row["id"], event_key=brief["event_key"], version=vr["number"],
                delivery_sha256=checked["delivery_sha256"], threshold=brief["threshold"],
                production_score=total, accepted_at=vr["accepted"],
                production_status="accepted", acceptance_status="accepted", scope=scope,
                stopped=stopped, next="stopped" if stopped else HANDOFF_NEXT[scope],
                grants_outbound=False, grants_schedule=False)


def handoffs(cx, root, args, stopped):
    # An accepted order can be old, submitted, or still waiting for its first handoff.
    # Only the original Dot's ledger can distinguish these cases.
    require(args.scope != "single" or args.id, "单场参赛须指定原工单编号")
    if args.id is not None:
        require(IDENTIFIER.fullmatch(args.id), "工单编号格式异常")
        rows = cx.execute("SELECT * FROM orders WHERE id=?", (args.id,)).fetchall()
        require(rows and rows[0]["state"] == "accepted", "没有该工单的验收记录")
    else:
        rows = cx.execute("SELECT * FROM orders WHERE state='accepted' ORDER BY created, id")
    records, blocked = [], []
    for row in rows:
        vr = latest(cx, row["id"])
        try:
            checked = verify(root, row, vr)
            records.append(handoff_record(row, vr, checked, args.scope, stopped))
        except (ValueError, TypeError, KeyError, OSError) as exc:
            if args.id is not None:
                raise
            blocked.append(dict(order=row["id"], reason=str(exc)))
    return dict(stopped=stopped, scope=args.scope, handoffs=records, blocked=blocked,
                grants_outbound=False, grants_schedule=False)


def execute(cx, root, args):
    action = args.action
    now = int(time.time())
    stopped = bool(cx.execute("SELECT stopped FROM control WHERE id=1").fetchone()[0])
    if action in ("stop", "resume"):
        if action == "resume":
            require(args.confirmed, "恢复须有本人新指令并指定 --confirmed")
        else:
            cx.execute("UPDATE orders SET lease=NULL, until=NULL WHERE lease IS NOT NULL")
        cx.execute("UPDATE control SET stopped=? WHERE id=1", (int(action == "stop"),))
        return dict(stopped=action == "stop")
    if action == "list":
        return dict(stopped=stopped, orders=[summary(r, latest(cx,r["id"]), now)
                    for r in cx.execute("SELECT * FROM orders ORDER BY created, id")])
    if action == "handoff":
        return handoffs(cx, root, args, stopped)
    job = args.id
    require(IDENTIFIER.fullmatch(job), "工单编号格式异常")
    row = cx.execute("SELECT * FROM orders WHERE id=?", (job,)).fetchone()
    vr = latest(cx, job)
    if action == "status":
        require(row, "未找到工单")
        return dict(**summary(row, vr, now), stopped=stopped, request=json.loads(row["brief"]),
                    latest=json.loads(vr["manifest"]) if vr else None)
    require(not stopped or action == "verify", "制作队列已停止")
    if action == "request":
        brief = load(args.brief)
        validate_request(brief)
        event = "".join(unicodedata.normalize("NFKC",brief["event_key"]).casefold().split())
        if row:
            require(encoded(brief) == row["brief"], "同一单号已有不同需求")
            return dict(**summary(row,vr,now), existing=True)
        require(not cx.execute("SELECT 1 FROM orders WHERE event=?", (event,)).fetchone(),
                "同一赛事键已派单，查原单")
        cx.execute("INSERT INTO orders VALUES (?,?,?,'queued',NULL,NULL,?,?)",
                   (job,event,encoded(brief),now,now))
        return dict(id=job, state="queued", request_sha256=digest(encoded(brief)))
    require(row, "未找到工单")
    state = row["state"]
    if action in ("verify", "accept", "return"):
        require(state in ("delivered", "accepted") and vr and vr["delivered"], "没有已交付版本")
        # A corrupt or incomplete transfer can still be returned against the
        # originally announced digest. It can never be accepted or verified.
        if action != "return":
            checked = verify(root,row,vr)
        if action == "verify":
            return dict(**checked, state=state, stopped=stopped)
        require(digest(vr["manifest"]) == args.sha256, "不是本次交付的清单")
        if action == "return":
            require(state == "delivered" and nonempty(args.reason), "只能退回未验收版本并说明原因")
            cx.execute("UPDATE versions SET reason=? WHERE job=? AND number=?",
                       (args.reason, job, vr["number"]))
            state = "revise"
        elif state != "accepted":
            cx.execute("UPDATE versions SET accepted=coalesce(accepted,?) WHERE job=? AND number=?",
                       (now,job,vr["number"]))
            state = "accepted"
        if state != row["state"]:
            cx.execute("UPDATE orders SET state=?,updated=? WHERE id=?", (state,now,job))
        result = dict(id=job, state=state, delivery_sha256=args.sha256)
        if state == "accepted":
            row = cx.execute("SELECT * FROM orders WHERE id=?", (job,)).fetchone()
            result["handoff"] = handoff_record(row, latest(cx, job), checked, "resolve", stopped)
        return result
    require(state not in ("delivered", "accepted"), "禁止重复交付")
    if action == "claim":
        require(not row["lease"] or row["until"] <= now, "制作中，请勿重复认领")
        token = secrets.token_hex(24)
        if state == "queued":
            state = "producing"
        cx.execute("UPDATE orders SET state=?,lease=?,until=?,updated=? WHERE id=?",
                   (state,digest(token.encode()), now+LEASE, now,job))
        return dict(id=job, state=state, token=token, lease_until=now+LEASE)
    token = args.token
    require(row["lease"] and secrets.compare_digest(row["lease"],digest(token.encode()))
            and row["until"] > now, "制作租约已失效")
    if action == "renew":
        cx.execute("UPDATE orders SET until=?,updated=? WHERE id=?", (now+LEASE,now,job))
        return dict(id=job, state=state, lease_until=now+LEASE)
    if action == "review":
        audit = load(args.report)
        source, evidence = directory(args.files), directory(args.evidence)
        for x,y in ((source,evidence),(source,root),(evidence,root)):
            a,b = x.resolve(),y.resolve()
            require(a != b and a not in b.parents and b not in a.parents, "三个目录必须独立")
        target = directory(root/job,create=True)
        number = vr["number"]+1 if vr else 1
        folder = "v%d-%s" % (number,secrets.token_hex(8))
        with tempfile.TemporaryDirectory(dir=target) as tmp:
            stage = Path(tmp) / "version"
            stage.mkdir(mode=0o700)
            files = snapshot(source,stage/"files")
            proof = snapshot(evidence,stage/"evidence")
            total,issues = score(json.loads(row["brief"]),audit,files,proof,
                                 json.loads(vr["manifest"]) if vr else None)
            doc = dict(id=job, version=number, at=now, request_sha256=digest(row["brief"]),
                       files=files, evidence=proof, review=audit, total=total, issues=issues)
            manifest = encoded(doc)
            write_new(stage/"manifest.json",manifest)
            require(row["until"] > int(time.time()), "制作租约已过期")
            stage.rename(target/folder)
        cx.execute("INSERT INTO versions VALUES(?,?,?,?,?,NULL,NULL,NULL)",
                   (job,number,folder,manifest,int(not issues)))
        state = "revise" if issues else "passed"
        cx.execute("UPDATE orders SET state=?,updated=? WHERE id=?", (state,now,job))
        return dict(id=job, state=state, version=number, issues=issues, total=total)
    require(action == "deliver" and state == "passed","未达标，不交付")
    checked = verify(root,row,vr)
    require(row["until"] > int(time.time()), "制作租约已过期")
    cx.execute("UPDATE versions SET delivered=? WHERE job=? AND number=?", (now,job,vr["number"]))
    cx.execute("UPDATE orders SET state='delivered', lease=NULL, until=NULL, updated=? WHERE id=?",
               (now,job))
    return dict(id=job,state="delivered",**checked)


def parse(argv):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root",default=os.environ.get("WENLV_PRODUCTION_ROOT","~/.wenlv-production"))
    actions = p.add_subparsers(dest="action",required=True)
    actions.add_parser("probe", help="只读核对制作库、停止状态和在途工单，不创建目录或数据库")
    handoff = actions.add_parser("handoff", allow_abbrev=False, help="只读复核已验收实物并交回原经办")
    handoff.add_argument("id", nargs="?", help="省略时核对全部已验收工单，单场参赛须指定")
    handoff.add_argument("--scope", choices=tuple(HANDOFF_NEXT), default="resolve",
                         help="按原委托提示后续步骤，不提供外发或排程权限")
    init = actions.add_parser("init", allow_abbrev=False, help="仅首次接入时在空目录新建制作库")
    init.add_argument("--confirmed-new", action="store_true", help="已核实为全新环境，无旧任务")
    for action, names in {
        "list":"", "status":"id", "request":"id brief", "claim":"id", "renew":"id token",
        "review":"id token report files evidence", "deliver":"id token", "verify":"id",
        "accept":"id sha256", "return":"id sha256 reason", "stop":"", "resume":""
    }.items():
        cmd = actions.add_parser(action)
        for field in names.split():
            cmd.add_argument(field)
        if action == "resume":
            cmd.add_argument("--confirmed",action="store_true")
    return p.parse_args(argv)


def run(argv):
    args = parse(argv)
    if args.action == "probe":
        return probe(args.root)
    root = queue_root(args.root)
    if args.action == "init":
        return initialize(root, confirmed_new=args.confirmed_new)
    if getattr(args,"token",None) == "-":
        args.token = sys.stdin.readline().strip()
    with database(root, write=args.action not in ("list", "status", "verify", "handoff")) as cx:
        return execute(cx,root,args)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(run(sys.argv[1:]), ensure_ascii=False, sort_keys=True))
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"error":str(exc)}, ensure_ascii=False),file=sys.stderr)
        sys.exit(1)
