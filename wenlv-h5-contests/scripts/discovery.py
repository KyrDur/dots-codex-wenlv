"""生成检索建议、保存真实检索记录并只读汇总。由经办 Dot 执行搜索和原文核验。"""
import argparse
from datetime import date, datetime, timedelta
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlsplit

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from archive import BEIJING, load, moment, update_file
from production import nonempty, require

REGIONS = ("北京 上海 江苏 浙江", "陕西 甘肃 青海 宁夏 新疆", "广东 广西 海南 福建",
           "四川 重庆 云南 贵州 西藏", "天津 河北 山西 内蒙古", "山东 河南 湖北 湖南",
           "辽宁 吉林 黑龙江", "安徽 江西 港澳台")
CHANNELS = ("文旅局", "高校 承办学院", "文旅集团", "博物馆", "景区运营", "非遗中心", "图书馆")
STATUS = {"待核", "未开放", "初筛通过", "未入选"}
SENSITIVE = re.compile(r"(?i)(?:\b(?:[\w.-]*token|password|signature|authorization|auth|session\w*|"
                       r"api[_-]?key|cookie|secret|x-amz-\w+)\s*[:=]|[?&#]code=|bearer\s+\S+|"
                       r"[\w.+-]+@[\w.-]+\.\w+)")
BASE = {"key", "contest", "track", "source", "status", "reason"}
PROOF = {"form", "delivery", "cash", "currency", "registration", "deadline"}


def plan(now):
    """Include a country-wide pass in every round, even if the local search is empty."""
    local = now.astimezone(BEIJING)
    slot = local.toordinal() * 2 + int(local.hour >= 12)
    region, channel = REGIONS[slot % len(REGIONS)], CHANNELS[slot % len(CHANNELS)]
    return dict(region=region, channel=channel, suggested_queries=[
        '文旅 景区 "创作者大赛" 应用 视频 平面',
        '文旅 景区 "全球创作者大赛" 应用 征集',
        "文博 非遗 数字文创 数字体验 创意征集",
        f"{region} {channel} 文旅创新 AI 创作大赛 应用类",
        f"{channel} 互动应用 小程序 作品征集 {local.year}",
        f"{region} 互动网页 H5 小游戏 征集 {local.year}",
        f"{local.year + 1} 文旅 数字交互 创作 征集",
    ])


def plain(value):
    return (nonempty(value) and len(value) <= 1000 and value == value.strip()
            and value.isprintable() and not SENSITIVE.search(unquote(unquote(value))))


def public_url(value):
    require(plain(value), "缺少公开来源")
    url = urlsplit(value)
    host = (url.hostname or "").rstrip(".")
    require(url.scheme in ("http", "https") and "." in host and "%" not in host
            and not host.endswith((".local", ".localhost", ".internal")) and not url.username
            and not url.password and not re.search(r"[\s\\@]", value),
            "请使用不含凭证的公开来源")
    try:
        address = ip_address(host)
    except ValueError:
        require(not host.rsplit(".", 1)[-1].isnumeric(), "来源地址异常")
    else:
        require(address.is_global, "仅记录公开地址")


def expired(value, now):
    if re.fullmatch(r"\d{4}-\d\d-\d\d", value):
        return date.fromisoformat(value) < now.date()
    return moment(value) < now


def check_item(row, at, sources):
    require(isinstance(row, dict) and BASE <= row.keys() <= BASE | PROOF | {"recheck_at"}
            and all(plain(v) for k, v in row.items() if k != "cash"), "请核实候选字段")
    require(row["source"] in sources and row["status"] in STATUS, "候选未关联本轮实际来源或状态错误")
    pending = row["status"] in ("待核", "未开放")
    require(("recheck_at" in row) == pending and (not pending or moment(row["recheck_at"]) > at),
            "待核或未开放须给出下次复查时间")
    if "deadline" in row:
        expired(row["deadline"], at)
    if "registration" in row and row["registration"] not in ("已报名", "随作品"):
        expired(row["registration"], at)
    if "cash" in row or "currency" in row:
        amount = row.get("cash")
        require(type(amount) in (int, float) and 0 < amount < float("inf")
                and re.fullmatch("[A-Z]{3}", row.get("currency", "")), "须为目标赛道现金及币种")
    if "form" in row:
        require(row["form"] in {"互动应用", "互动网页", "H5", "小游戏", "小程序", "可玩原型", "其他交互作品"},
                "仅有应用类名称时请省略 form，保留待核")
    if row["status"] == "初筛通过":
        require(PROOF <= row.keys() and valid_window(row, at), "交互形式、交件、现金或有效期缺证")


def valid_window(row, now):
    return (not expired(row["deadline"], now) and
            (row["registration"] in ("已报名", "随作品") or not expired(row["registration"], now)))


def validate_run(run):
    require(isinstance(run, dict) and set(run) == {"at", "queries", "candidates"}
            and isinstance(run["queries"], list) and run["queries"]
            and isinstance(run["candidates"], list), "缺少实际检索记录")
    at = moment(run["at"])
    sources, keys = set(), set()
    for q in run["queries"]:
        require(isinstance(q, dict) and {"query", "scope", "sources"} <= q.keys() <= {
            "query", "scope", "sources", "error"} and plain(q["query"]) and plain(q["scope"])
            and isinstance(q["sources"], list) and ("error" not in q or plain(q["error"])),
            "实查关键词、范围、来源或读取异常有误")
        for url in q["sources"]:
            public_url(url)
            sources.add(url)
    for row in run["candidates"]:
        check_item(row, at, sources)
        require(row["key"] not in keys, "同轮同赛道请先合并")
        keys.add(row["key"])
    return at


def history(log):
    require(isinstance(log, dict) and set(log) == {"runs"} and isinstance(log["runs"], list)
            and log["runs"], "原检索记录不完整")
    last, identities = None, {}
    for run in log["runs"]:
        at = validate_run(run)
        require(last is None or at > last, "轮次乱序或重复")
        last = at
        for row in run["candidates"]:
            identity = (row["contest"], row["track"])
            require(identities.setdefault(row["key"], identity) == identity, "同一标识对应不同赛事或赛道")
        yield at, run


def append(previous, run):
    at = validate_run(run)
    require(at <= datetime.now(BEIJING), "不能记录尚未执行的轮次")
    runs = []
    if previous is not None:
        for stamp, old in history(previous):
            if stamp == at:
                require(run == old, "同一时刻的检索记录冲突")
            else:
                runs.append(old)
        if len(runs) < len(previous["runs"]):
            return previous
    result = {"runs": runs + [run]}
    list(history(result))
    return result


def effective(item, stamp):
    if item and item["status"] == "初筛通过" and not valid_window(item, stamp):
        return dict(item, status="未入选", reason="已过原定期限，复核延期后再评估")
    return item


def summary(log, now=None, since=None):
    now = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    start = moment(since) if since else now.replace(hour=0, minute=0, second=0, microsecond=0)
    require(start <= now, "汇总起点不能在未来")
    first, latest, before = {}, {}, {}
    errors, total, runs = [], 0, 0
    for at, run in history(log):
        require(at <= now, "检索时间晚于汇总时间")
        if at >= start:
            runs += 1
            total += len(run["queries"])
            errors.extend(q["error"] for q in run["queries"] if "error" in q)
        for row in run["candidates"]:
            key = row["key"]
            first.setdefault(key, at)
            latest[key] = row
            if at < start:
                before[key] = row
    added, pending, passed, excluded, due = [], [], [], [], []
    for key, item in latest.items():
        item = effective(item, now)
        prior = effective(before.get(key), start - timedelta(microseconds=1))
        state = item["status"]
        if first[key] >= start and state != "未入选":
            added.append(item)
        if state in ("待核", "未开放"):
            pending.append(item)
            if moment(item["recheck_at"]) <= now:
                due.append(item)
        elif item != prior:
            if state == "未入选":
                excluded.append(item)
            elif not prior or prior["status"] != state:
                passed.append(item)
    return dict(as_of=now.isoformat(), since=start.isoformat(), last_run=at.isoformat(), runs=runs,
                queries=total, errors=errors, added=added, pending=pending, due=due,
                qualified=passed, excluded=excluded)


def render(data):
    lines = []
    if not data["runs"]:
        lines.append("本时段缺少检索记录，上次核实于 " + data["last_run"] + "。")
    else:
        lines.append(f"搜赛 {data['runs']} 轮，实查 {data['queries']} 次。")
        if data["errors"]:
            lines.append("检索有缺口，" + "、".join(dict.fromkeys(data["errors"])) + "。")
    for label, group in (("新增候选", "added"), ("新通过初筛", "qualified"),
                         ("待核及未开放", "pending"), ("未入选", "excluded")):
        rows = data[group]
        if not rows:
            continue
        if group == "added":
            lines.append(f"新增候选 {len(rows)} 个赛道，已分列在下方。")
            continue
        lines.append(f"{label} {len(rows)} 个赛道")
        for row in rows:
            note = ""
            if group == "pending":
                when = moment(row["recheck_at"])
                prefix = "复查已到期" if row in data["due"] else "建议复查"
                note = f"。{prefix} {when:%Y-%m-%d %H:%M}（北京时间）"
            lines.append(f"- {row['contest']} · {row['track']}，{row['reason'].rstrip('。')}{note}。{row['source']}")
    if data["runs"] and not data["errors"] and not data["added"]:
        lines.append("该时段未发现新增候选。")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("plan", help="按北京时间生成建议，不写运行记录")
    record = actions.add_parser("record", allow_abbrev=False)
    record.add_argument("log", type=Path)
    record.add_argument("run", type=Path)
    record.add_argument("--confirmed-new", action="store_true")
    report = actions.add_parser("summary", allow_abbrev=False)
    report.add_argument("log", type=Path)
    report.add_argument("--since", help="含时区的实际起点，默认北京当日零时")
    report.add_argument("--text", action="store_true")
    args = parser.parse_args()
    if args.action == "plan":
        return plan(datetime.now(BEIJING))
    if args.action == "record":
        return update_file(args.log, args.run, args.confirmed_new, combine=append, report=summary)
    result = summary(load(args.log), since=args.since)
    return render(result) if args.text else result


if __name__ == "__main__":
    os.umask(0o077)
    try:
        result = main()
        print(result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OverflowError, RecursionError, TypeError, OSError, RuntimeError):
        sys.exit("检索记录无法核实。请检查来源、状态、时间、目录权限及是否首次建档，保留原记录。")
