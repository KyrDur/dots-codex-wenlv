#!/usr/bin/env python3
"""邮箱回信检查点和私聊通知去重。只接收已核验的摘要，绝不联网、收发邮件或发送通知。"""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time
from contextlib import closing

from ledger import encoded, identity, private, require

# A received-time overlap catches delayed indexing. The original mailbox remains authoritative.
OVERLAP = 24 * 3600
KINDS = {"reply", "receipt", "supplement", "rejection", "award", "bounce", "other"}
BASES = {"contest_ref", "contest_thread", "organizer_event", "personal_ref", "personal_thread", "none"}
ACTIVE = {"start", "scan", "reserve", "resume"}
SCHEMA = (
    """CREATE TABLE settings (
      owner TEXT NOT NULL, account TEXT NOT NULL, scope TEXT NOT NULL,
      opened INTEGER NOT NULL, cursor INTEGER NOT NULL, stopped INTEGER NOT NULL)""",
    """CREATE TABLE notices (
      digest TEXT PRIMARY KEY, received INTEGER NOT NULL, kind TEXT NOT NULL, basis TEXT NOT NULL,
      state TEXT NOT NULL, ticket TEXT)""",
    """CREATE TABLE attempts (
      ticket TEXT PRIMARY KEY, reserved INTEGER NOT NULL, state TEXT NOT NULL,
      checked INTEGER, evidence TEXT)""",
)


def digest(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value),
            "标识应为原始记录的 SHA-256 小写十六进制摘要")
    return value


def fields(obj, *keys):
    require(type(obj) is dict and set(obj) == set(keys), "输入字段有误，禁止传入正文、地址或原始标识")


def ledger_stopped(home, owner, account):
    # A hosted submission ledger may be elsewhere. A separate live check is mandatory.
    path = home / "ledger.sqlite3"
    if not (path.exists() or path.is_symlink()):
        return None
    private(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as con:
        con.execute("PRAGMA trusted_schema=OFF")
        rows = con.execute("SELECT owner,account,stopped FROM binding").fetchall()
        require(len(rows) == 1 and rows[0][:2] == (owner, account), "投稿台账归属不匹配")
        return rows[0][2] != 0


def interested(item, scope):
    """The mailbox reader, not this offline process, verifies headers and direction."""
    fields(item, "id_sha256", "received", "incoming", "kind", "basis")
    digest(item["id_sha256"])
    kind, basis = item["kind"], item["basis"]
    require(type(item["incoming"]) is bool and kind in KINDS and basis in BASES,
            "邮件类型、方向或关联依据无效")
    if not item["incoming"] or kind == "other" or basis == "none":
        return False
    if kind == "bounce":
        return basis == "contest_ref"
    if basis in ("personal_ref", "personal_thread"):
        return scope == "all" and kind == "reply"
    return True


def since(row):
    return max(row["opened"], row["cursor"] - OVERLAP)


def execute(args, data, sql, cfg, now):
    cmd = args.command
    if cmd == "start":
        require(cfg["scope"] == args.scope, "范围已绑定，不能重置基线或覆盖历史")
    if cmd == "stop":
        sql("UPDATE settings SET stopped=1")
    if cmd == "resume":
        sql("UPDATE settings SET stopped=0")
    if cmd == "scan":
        fields(data, "cursor", "query_from", "through", "complete", "items")
        require(data["complete"] is True and type(data["items"]) is list,
                "查询未完整覆盖所有分页，保留原检查点")
        require(all(type(data[k]) is int for k in ("cursor", "query_from", "through"))
                and data["cursor"] == cfg["cursor"] and data["query_from"] == since(cfg)
                and cfg["cursor"] <= data["through"] <= now, "检查点过期、时段不符或时钟异常")
        for item in data["items"]:
            matched = interested(item, cfg["scope"])
            received = item["received"]
            require(type(received) is int and data["query_from"] <= received <= data["through"],
                    "收件时间不在查询范围内")
            if matched:
                sql("""INSERT INTO notices(digest,received,kind,basis,state)
                    VALUES(?,?,?,?,'pending') ON CONFLICT(digest) DO NOTHING""",
                    (item["id_sha256"], received, item["kind"], item["basis"]))
        sql("UPDATE settings SET cursor=?", (data["through"],))
    if cmd == "reserve":
        fields(data, "ids")
        ids = data["ids"]
        require(type(ids) is list and ids and len({digest(d) for d in ids}) == len(ids),
                "通知须包含未重复的待办摘要")
        ticket = secrets.token_hex(16)
        sql("INSERT INTO attempts(ticket,reserved,state) VALUES(?,?,'unknown')", (ticket, now))
        for key in ids:
            require(sql("""UPDATE notices SET state='unknown',ticket=?
                        WHERE digest=? AND state='pending'""", (ticket, key)).rowcount == 1,
                    "摘要缺失、已占用或已发，整批已撤回")
        return {"ticket": ticket, "ids": ids, "state": "unknown"}
    if cmd == "resolve":
        fields(data, "ticket", "outcome", "evidence_sha256")
        outcome, ticket, evidence = data["outcome"], data["ticket"], digest(data["evidence_sha256"])
        require(outcome in ("sent", "not_sent") and re.fullmatch("[0-9a-f]{32}", ticket),
                "只接受已核实的发送或未发送结果")
        prior = sql("SELECT state,evidence FROM attempts WHERE ticket=?", (ticket,)).fetchone()
        require(prior is not None, "找不到该通知批次")
        if prior["state"] != "unknown":
            require(tuple(prior) == (outcome, evidence), "已有核实结果，不可改写")
        else:
            sql("UPDATE attempts SET state=?,checked=?,evidence=? WHERE ticket=?",
                (outcome, now, evidence, ticket))
            sql("UPDATE notices SET state=?,ticket=? WHERE ticket=? AND state='unknown'",
                ("sent" if outcome == "sent" else "pending", ticket if outcome == "sent" else None, ticket))
        return {"ticket": ticket, "state": outcome}


def run(args, data=None):
    owner, account = identity(args)
    store = args.home / "replies.sqlite3"
    found = store.exists() or store.is_symlink()
    if found:
        private(store)
    if args.command in ACTIVE:
        require(args.running_confirmed, "先由 经办 Dot 实查原任务和投稿台账均未停止，确认后加 --running-confirmed")
    if args.command == "status" and not found:
        return {"initialized": False, "ledger_stopped": ledger_stopped(args.home, owner, account)}
    if not found:
        require(args.command == "start", "尚未初始化或原检查点丢失，核对后再处理")
    mode = "ro" if args.command == "status" else ("rwc" if args.command == "start" else "rw")
    with closing(sqlite3.connect(store.as_uri() + "?mode=" + mode, uri=True, timeout=30)) as con:
        private(store)
        con.row_factory = sqlite3.Row
        sql = con.execute
        sql("PRAGMA trusted_schema=OFF")
        sql("BEGIN" if mode == "ro" else "BEGIN IMMEDIATE")
        now = int(time.time())
        if not sql("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
            require(args.command == "start", "通知库尚未就绪")
            for stmt in SCHEMA:
                sql(stmt)
            sql("INSERT INTO settings VALUES(?,?,?,?,?,0)", (owner, account, args.scope, now, now))
        rows = sql("SELECT * FROM settings").fetchall()
        require(len(rows) == 1 and (rows[0]["owner"], rows[0]["account"]) == (owner, account),
                "通知库归属与当前账号不一致")
        cfg = rows[0]
        if args.command in ACTIVE:
            require(args.command == "resume" or not cfg["stopped"], "回信监控已停止")
            require(not ledger_stopped(args.home, owner, account), "投稿台账已全局停止")
        result = execute(args, data, sql, cfg, now)
        require(identity(args) == (owner, account), "账号绑定已变更")
        if args.command == "stop":
            # Record the stop even if the external ledger is unavailable.
            con.commit()
            return {"initialized": True, "stopped": True}
        stopped = ledger_stopped(args.home, owner, account)
        if args.command in ACTIVE:
            require(not stopped, "投稿台账已全局停止")
        if result is None:
            cfg = sql("SELECT * FROM settings").fetchone()
            waiting = [dict(r) for r in sql("""SELECT digest AS id_sha256,received,kind,basis,state,ticket
                FROM notices WHERE state<>'sent' ORDER BY received,digest""")]
            result = {"initialized": True, "scope": cfg["scope"], "stopped": bool(cfg["stopped"]),
                      "ledger_stopped": stopped, "cursor": cfg["cursor"], "query_from": since(cfg),
                      "outstanding": waiting,
                      "sent_count": sql("SELECT COUNT(*) FROM notices WHERE state='sent'").fetchone()[0]}
        con.commit()
        return result


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, type=Path, help="已绑定的私有账号绝对目录")
    parser.add_argument("--account-sha256", required=True, help="按当前登录账号重新计算")
    sub = parser.add_subparsers(dest="command", required=True)
    for cmd in ("start", "status", "scan", "reserve", "resolve", "stop", "resume"):
        p = sub.add_parser(cmd)
        if cmd in ACTIVE:
            p.add_argument("--running-confirmed", action="store_true", help="已实时回查原任务、原台账未停止")
        if cmd == "start":
            p.add_argument("--scope", choices=["contest", "all"], default="contest")
    args = parser.parse_args()
    data = json.load(sys.stdin) if args.command in ("scan", "reserve", "resolve") else None
    return run(args, data)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(encoded(cli()))
    except json.JSONDecodeError:
        sys.exit("输入须为单个完整 JSON")
    except ValueError as exc:
        sys.exit(str(exc))
    except (TypeError, KeyError, sqlite3.Error, OSError) as exc:
        sys.exit("通知库或绑定检查失败，不能外发。请核对原记录。 " + type(exc).__name__)
