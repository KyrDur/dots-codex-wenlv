"""Read-only daily facts for a private contest brief. No scheduler, network or delivery."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import production as prod
import discovery
import run_report

BEIJING = timezone(timedelta(hours=8))
INVALID = (ValueError, KeyError, TypeError, AttributeError, OSError, OverflowError, RecursionError)
PHASES = {"queued": "待制作", "producing": "制作中", "revise": "返工中",
          "passed": "待交付", "delivered": "待验收", "accepted": "已验收"}


def read_record(path):
    with prod.file_reader(path) as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    prod.require(len(raw) <= 4 * 1024 * 1024, "文件过大")

    def unique(items):
        row = dict(items)
        prod.require(len(row) == len(items), "记录含重复字段")
        return row

    record = json.loads(raw, object_pairs_hook=unique)
    prod.require(isinstance(record, dict), "需要记录对象")
    return record


def moment(value):
    if type(value) is int:
        return datetime.fromtimestamp(value, BEIJING)
    prod.require(isinstance(value, str), "时间缺失")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    prod.require(dt.tzinfo is not None, "缺少时区")
    return dt.astimezone(BEIJING)


def linked_submission(record, anchor, accepted):
    """Bind a provider record to this production queue, including legacy anchors."""
    sub = record["submission"]
    jam = sub["jam"]
    order = anchor["order"]
    prod.require(order in accepted and sub["ref"] == anchor["review_reference"]
                 and sub["releaseId"] == anchor["release_id"]
                 and jam["entryId"] == anchor["jam_entry_id"]
                 and anchor["competition"] in (jam["slug"], jam["name"])
                 and anchor["track"] in {t["key"] for t in jam["tracks"]}, "稿件关联不符")
    for key in ("entryId", "slug"):
        prod.require(isinstance(jam[key], str) and re.fullmatch(r"[\w-]{1,100}", jam[key]), "缺参赛编号")
    prod.require(prod.nonempty(sub["id"]) and prod.nonempty(sub["releaseId"])
                 and re.fullmatch(r"SUB-\d{1,20}", sub["ref"])
                 and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", sub["gamePublicId"]), "缺官方编号")
    item = accepted[order]
    for field in ("delivery_sha256", "version"):
        prod.require(field not in anchor or anchor[field] == item[field], "稿件版本不符")
    return jam["slug"], jam["entryId"]


def published(record, item, now):
    sub = record["submission"]
    jam = sub["jam"]
    url = "https://opengame.io/g/" + sub["gamePublicId"]
    prod.require(sub["state"] == "published" and sub["live"]["listed"] is True
                 and sub["live"]["url"] == sub["gameUrl"] == url and not sub.get("replacedBy"),
                 "未确认公开参赛")
    # The older export contains the decision. The newer one also binds release and details.
    if "outcome" in sub:
        prod.require(sub["outcome"]["decision"] == "publish"
                     and record.get("visibility", "published") == "published", "审核待核")
    else:
        prod.require(record["review"]["done"] is True and record["review"]["state"] == "published"
                     and record["release"]["id"] == sub["releaseId"]
                     and record["release"]["live"] is True
                     and record["details"]["publicId"] == sub["gamePublicId"], "上架依据不完整")
    observed = moment(record.get("checked_at") or record["observed_at"])
    submitted = moment(sub["submittedAt"])
    prod.require(moment(item["accepted_at"]) <= submitted <= observed <= now, "核验时间异常")
    title = record.get("title") or record["details"]["title"]
    prod.require(prod.nonempty(title) and len(title) <= 100 and title.isprintable()
                 and not re.search(r"[\[\]<>@\x60\\]|://", title), "作品名待核")
    return dict(jam=jam["slug"], entry=jam["entryId"], reference=sub["ref"], title=title,
                url=url, submitted=submitted.isoformat(), observed=observed.isoformat())


def collect_entries(root, accepted, now, gaps):
    found = {}
    rejected, revoked = set(), set()
    for folder in sorted(root.iterdir()):
        if folder.is_symlink() or not folder.is_dir():
            continue
        proof = folder / "opengame-verified.json"
        anchor = folder / "opengame-result.json"
        if not (proof.exists() or anchor.exists() or proof.is_symlink() or anchor.is_symlink()):
            continue
        try:
            record, link = read_record(proof), read_record(anchor)
            key = linked_submission(record, link, accepted)
            sub = record["submission"]
            if (sub["state"] in ("withdrawn", "removed", "rejected", "replaced")
                    or sub.get("replacedBy") or (sub.get("outcome") or {}).get("decision") == "reject"):
                rejected.add(key)
                revoked.add(sub["ref"])
                continue
            row = published(record, accepted[link["order"]], now)
            prior = found.get(key)
            if prior and (prior["url"], prior["reference"], prior["submitted"]) != (
                    row["url"], row["reference"], row["submitted"]):
                rejected.add(key)
            if not prior or row["observed"] > prior["observed"]:
                found[key] = row
        except INVALID:
            gaps.add("部分投稿凭据待核")
    refs = defaultdict(set)
    for key, row in found.items():
        refs[row["reference"]].add(key)
    for ref, keys in refs.items():
        if len(keys) > 1 or ref in revoked:
            rejected.update(keys)
    if rejected:
        gaps.add("已撤回、被替换、被拒或编号冲突的记录未计入")
    return sorted((v for k, v in found.items() if k not in rejected), key=lambda v: v["submitted"])


def count(rows):
    return {"contests": len({r["jam"] for r in rows}), "works": len(rows)}


def build(handoff_dir, production_root, now, search_log=None, run_log=None):
    root = prod.directory(handoff_dir)
    now = moment(now.isoformat())
    gaps = set()
    checked = None
    waiting = None
    watch = None
    try:
        watch = read_record(root / "l4-runs.json")
        if watch["stopped"] is True:
            return {"stopped": True}
        prod.require(watch["stopped"] is False, "停止状态待核")
        observed = moment(watch["observed_at"])
        prod.require(observed <= now, "时钟异常")
        checked = observed
        cases = watch["cases"]
        prod.require(isinstance(cases, list), "事项列表待核")
        waiting = len({c["id"] for c in cases if c["state"] == "WAIT_EVIDENCE"})
    except INVALID:
        gaps.add("巡检待核事项不完整" if checked else "云端巡检记录不完整，请核实原任务停止状态")

    # A separate provider export can refresh the report, never override a stop.
    if run_log is not None:
        try:
            watch = read_record(Path(run_log))
        except INVALID:
            watch = None
    runs = run_report.summarize(watch, now)
    if runs["stopped"]:
        return {"stopped": True}
    sync = checked and checked.isoformat()
    if checked and now - checked > run_report.MAX_AGE and (
            not runs["schedules"] or runs["observed_at"] != sync):
        gaps.add("巡检记录已超过一小时")

    # Read status and validate the corresponding accepted files in the same snapshot.
    db = prod.queue_root(production_root)
    with prod.database(db, write=False) as cx:
        queue = prod.execute(cx, db, prod.parse(["list"]))
        if queue["stopped"]:
            return {"stopped": True}
        handoff = prod.execute(cx, db, prod.parse(["handoff"]))
    if handoff["blocked"]:
        gaps.add("部分验收实物未通过复核")
    orders = queue["orders"]
    accepted = {item["order"]: item for item in handoff["handoffs"]}
    states = Counter(o["state"] for o in orders)
    if states.keys() - PHASES.keys():
        gaps.add("部分制作状态待核")
    entries = collect_entries(root, accepted, now, gaps)
    today = [r for r in entries if moment(r["submitted"]).date() == now.date()]
    if not entries:
        gaps.add("未读取到可核实的公开参赛凭据")
    facts = {}
    if search_log is not None:
        try:
            facts["discovery"] = discovery.summary(discovery.load(search_log), now)
        except INVALID:
            gaps.add("检索记录未核实，候选和初筛结果待核")
    return dict(stopped=False, as_of=now.isoformat(), synced_at=sync, waiting_evidence=waiting, runs=runs, **facts,
                production=dict(states), accepted_today=sum(
                    moment(v["accepted_at"]).date() == now.date() for v in accepted.values()),
                today=count(today) if entries else None,
                cumulative=count(entries) if entries else None, entries=entries, gaps=sorted(gaps))


def render(r):
    if r["stopped"]:
        return "文旅任务已停止，暂停简报。"
    now = moment(r["as_of"])
    lines = [f"**文旅参赛简报 · {now:%m 月 %d 日}**"]
    if "runs" in r:
        lines.append(run_report.render(r["runs"]))
    if "discovery" in r:
        lines.append(discovery.render(r["discovery"]))
    if r["entries"]:
        day, total = r["today"], r["cumulative"]
        lines.append(f"OpenGame 今日可核实投稿 {day['contests']} 场 {day['works']} 件，"
                     f"累计可核实 {total['contests']} 场 {total['works']} 件。")
        for row in r["entries"]:
            stamp = moment(row["submitted"])
            if stamp.date() == now.date():
                lines.append(f"- {stamp:%H:%M} [{row['title']}]({row['url']}) · {row['reference']} · 已公开参赛")
    pending = [f"{label} {r['production'][k]} 件" for k, label in PHASES.items()
               if k != "accepted" and r["production"].get(k)]
    lines.append("，".join([f"今日验收通过 {r['accepted_today']} 件"] + pending) + "。")
    runs = r.get("runs", {})
    same_source = runs.get("schedules") and r["synced_at"] == runs["observed_at"]
    if r["synced_at"] and (r["waiting_evidence"] or not same_source):
        sync = moment(r["synced_at"])
        wait = r["waiting_evidence"]
        note = f"，{wait} 项待核实" if wait else ""
        lines.append(f"巡检记录截至北京时间 {sync:%m 月 %d 日 %H:%M}{note}。")
    lines.extend(item + "。" for item in r["gaps"])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--handoff-dir", required=True, type=Path)
    parser.add_argument("--production-root", required=True, type=Path)
    parser.add_argument("--search-log", type=Path, help="原经办私有检索记录，只读")
    parser.add_argument("--run-log", type=Path, help="宿主实查运行快照，只读，默认使用交接目录内的 l4-runs.json")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        data = build(args.handoff_dir, args.production_root, datetime.now(BEIJING), args.search_log, args.run_log)
    except INVALID + (sqlite3.Error,):
        sys.exit("无法核对原制作库或交接目录，请核实数据来源和停止状态。")
    print(json.dumps(data, ensure_ascii=False, indent=2) if args.json else render(data))


if __name__ == "__main__":
    main()
