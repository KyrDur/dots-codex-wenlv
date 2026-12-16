"""本人提醒邮件防重。只在本机记录一次认领和已核实的证据摘要，邮件由宿主处理。"""
import argparse
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys

BEIJING = timezone(timedelta(hours=8))


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # Invalid arguments may contain raw identifiers. Do not echo them.
        self.exit(2, "参数有误，请用 --help 查看用法，只接受摘要和北京日期。\n")


def digest(value):
    if not re.fullmatch("[0-9A-Fa-f]{64}", value):
        raise ValueError("需要 SHA-256 摘要")
    return value.lower()


def parse(argv):
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--home", type=Path, required=True, help="本人独占的防重目录绝对路径")
    parser.add_argument("--account-sha256", required=True, type=digest, help="当前已核实的本人发件账号摘要")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", allow_abbrev=False)
    init.add_argument("--confirmed-new", action="store_true", required=True, help="已核实无旧库或在途操作")
    for command in ("status", "claim", "record"):
        sub = commands.add_parser(command, allow_abbrev=False)
        key = sub.add_mutually_exclusive_group(required=command != "status")
        key.add_argument("--daily", type=date.fromisoformat, help="北京时间 YYYY-MM-DD")
        key.add_argument("--event-sha256", type=digest, help="同一事项跨轮次不变的摘要")
        if command == "claim":
            sub.add_argument("--recipient-sha256", type=digest, required=True, help="唯一收件人摘要，无抄送或密送")
            for flag, note in (("--authorized", "已核对本人对本类邮件的授权"),
                               ("--running-confirmed", "已实查原任务及有关事项均未停止"),
                               ("--history-checked", "已核对原记录和已发送邮件，无同一事项或未决发送")):
                sub.add_argument(flag, required=True, action="store_true", help=note)
        if command == "record":
            evidence = sub.add_mutually_exclusive_group(required=True)
            evidence.add_argument("--sent-sha256", type=digest, help="核实已发送记录所得摘要")
            evidence.add_argument("--received-sha256", type=digest, help="核实收件箱记录所得摘要")
    flags = [arg.split("=", 1)[0] for arg in argv if arg.startswith("--")]
    if len(flags) != len(set(flags)):
        parser.error("重复参数")
    return parser.parse_args(argv)


def private(path, directory=False):
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid or (hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise ValueError("须使用本人独占的目录和普通文件，禁止链接和共享权限")
    return info


def initialize(sql, account):
    sql("CREATE TABLE binding(account_sha256 TEXT NOT NULL)")
    sql("INSERT INTO binding VALUES(?)", (account,))
    sql("""CREATE TABLE notices(
        kind TEXT NOT NULL, key TEXT NOT NULL, claimed_at TEXT NOT NULL,
        sent_sha256 TEXT UNIQUE, received_sha256 TEXT UNIQUE,
        PRIMARY KEY(kind, key), CHECK(sent_sha256 <> received_sha256))""")


def notice(sql, args):
    kind, key = ("daily", args.daily.isoformat()) if args.daily else ("event", args.event_sha256)
    query = """SELECT kind,key,claimed_at,sent_sha256,received_sha256,
               CASE WHEN sent_sha256 IS NULL THEN 'unknown' ELSE 'sent' END AS state
               FROM notices"""
    if key is None:
        return {"notices": [dict(row) for row in sql(query + " ORDER BY claimed_at,kind,key")]}
    query += " WHERE kind=? AND key=?"
    item = (kind, key)
    send_once = False
    if args.command == "claim":
        now = datetime.now(BEIJING)
        if args.recipient_sha256 != args.account_sha256:
            raise ValueError("只能发往已核实的本人账号")
        if args.daily and (args.daily != now.date() or now.hour < 20):
            raise ValueError("仅可在北京时间当日 20 点起认领当日晚报")
        # Never release an ambiguous call. Only a newly committed insertion can permit sending.
        send_once = sql("""INSERT INTO notices(kind,key,claimed_at) VALUES(?,?,?)
                           ON CONFLICT(kind,key) DO NOTHING""", (*item, now.isoformat())).rowcount == 1
    if args.command == "record":
        field = "sent_sha256" if args.sent_sha256 else "received_sha256"
        proof = getattr(args, field)
        updated = sql(f"""UPDATE notices SET {field}=? WHERE kind=? AND key=?
                          AND ({field} IS NULL OR {field}=?)""", (proof, *item, proof))
        if updated.rowcount != 1:
            raise ValueError("未认领或已有不同凭证，禁止覆盖或补发")
    row = sql(query, item).fetchone()
    if row is None and args.command != "status":
        raise ValueError("无法回读原认领记录，请核实原库")
    result = dict(row) if row else dict(kind=kind, key=key, state="unclaimed")
    return dict(result, send_once=send_once)


def guarded(args, filename, initialize_db, operate, *, readonly=False):
    """Run one account-bound transaction. Each channel owns a separate private directory."""
    home = args.home
    if not home.is_absolute() or home.resolve() != home:
        raise ValueError("须使用无链接的绝对目录")
    path = home / filename
    if args.command == "init":
        home.mkdir(mode=0o700, exist_ok=True)
        private(home, directory=True)
        if any(home.iterdir()):
            raise ValueError("目录非空，禁止覆盖或重建原库")
        path.touch(mode=0o600, exist_ok=False)
    if args.command == "status" and not home.exists():
        return dict(initialized=False, send_once=False)
    private(home, directory=True)
    if args.command == "status" and not any(home.iterdir()):
        return dict(initialized=False, send_once=False)
    original = private(path)
    for suffix in ("-wal", "-shm"):
        if os.path.lexists(str(path) + suffix):
            raise ValueError("防重库日志异常，请先核实原库")
    journal = path.with_name(path.name + "-journal")
    try:
        private(journal)
    except FileNotFoundError:
        pass
    readonly = readonly or args.command == "status"
    mode = "ro" if readonly else "rw"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=30)) as con:
        con.row_factory = sqlite3.Row
        sql = con.execute
        sql("PRAGMA trusted_schema=OFF")
        sql("BEGIN" if readonly else "BEGIN IMMEDIATE")
        if args.command == "init":
            initialize_db(sql, args.account_sha256)
        if [r[0] for r in sql("SELECT account_sha256 FROM binding")] != [args.account_sha256]:
            raise ValueError("当前账号与防重库绑定不符")
        result = dict(initialized=True, send_once=False)
        if args.command != "init":
            result.update(operate(sql, args))
        if not os.path.samestat(original, private(path)):
            raise ValueError("防重库已变更，请核实原记录")
        con.commit()
    return result


def run(argv):
    return guarded(parse(argv), "mail_guard.sqlite3", initialize, notice)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(run(sys.argv[1:]), ensure_ascii=False))
    except ValueError as error:
        sys.exit(str(error))
    except (OSError, RuntimeError, sqlite3.Error):
        sys.exit("无法确认防重库或凭证，请检查原记录，禁止发送。")
