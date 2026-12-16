"""合并本人已核实的参赛记录，按档案截至日汇总。只读写本地 JSON。"""
import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import sys
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from production import file_reader, nonempty, require

BEIJING = timezone(timedelta(hours=8))
WORK = set("key title contest track status next_step source reference url submitted_at "
           "deadline award awarded_at amount currency".split())
EVENT = set("key at stage detail source".split())


def moment(value):
    require(isinstance(value, str) and re.fullmatch(
        r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d{1,6})?)?(Z|[+-]\d\d:[0-5]\d)", value),
        "时间须为带时区的 ISO 格式")
    stamp = re.sub(r"\.([0-9]+)", lambda m: "." + m[1].ljust(6, "0"), value)
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(BEIJING)


def validate(row, allowed, required):
    require(isinstance(row, dict) and required <= row.keys() <= allowed, "记录字段不完整或不支持")
    for field, value in row.items():
        if field == "amount":
            require(type(value) in (int, float) and 0 <= value < float("inf"), "奖金须为非负数值")
        else:
            require(nonempty(value) and value == value.strip() and len(value) <= 32767 and
                    not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value), "空字段请省略，文本须有效")


def check_work(row, cutoff, refs):
    require({"title", "contest", "status", "source"} <= row.keys(), "作品缺少名称、赛事、状态或依据")
    require(("reference" in row) == ("submitted_at" in row), "正式投稿须同时提供编号与时间")
    if "reference" in row:
        ref = row["contest"].casefold(), row["reference"].casefold()
        require(ref not in refs, "投稿编号重复")
        refs.add(ref)
        require(moment(row["submitted_at"]) <= cutoff, "投稿时间晚于档案截止时间")
    require(("award" in row) == ("awarded_at" in row), "确认获奖后才可填奖项及通知时间")
    if "award" in row:
        require("reference" in row and moment(row["submitted_at"]) <= moment(row["awarded_at"]) <= cutoff,
                "获奖缺少投稿凭据或通知时间异常")
    if "amount" in row or "currency" in row:
        require("award" in row and "amount" in row and re.fullmatch("[A-Z]{3}", row.get("currency", "")),
                "奖金须有获奖记录、金额及三位大写币种")


def merge(previous, update):
    """Replay the original before applying a delta. Never infer a state from text."""
    works, events, latest = {}, {}, {}
    cutoff = None
    for data in ([previous, update] if previous is not None else [update]):
        require(isinstance(data, dict) and set(data) == {"as_of", "works", "history"}
                and isinstance(data["works"], list) and isinstance(data["history"], list),
                "档案须包含 as_of、works 和 history")
        at = moment(data["as_of"])
        require(cutoff is None or at >= cutoff, "档案截止时间回退")
        cutoff = at
        touched, changed, advanced = set(), set(), set()
        for row in data["works"]:
            validate(row, WORK, {"key"})
            key = row["key"]
            require(key not in touched, "同批作品标识重复")
            touched.add(key)
            old = works.get(key, {})
            new = {**old, **row}
            for field in ("contest", "reference", "submitted_at", "award", "awarded_at", "amount", "currency"):
                if field in old and field in row:
                    require(row[field] == old[field] or (field.endswith("_at") and
                            moment(row[field]) == moment(old[field])), "赛事、投稿或获奖凭据冲突")
                    new[field] = old[field]
            if new != old:
                changed.add(key)
            works[key] = new
        refs = set()
        for item in works.values():
            check_work(item, cutoff, refs)
        batch_latest = dict(latest)
        for event in data["history"]:
            validate(event, EVENT, {"key", "at", "stage", "source"})
            key, stamp = event["key"], moment(event["at"])
            require(key in works and stamp <= cutoff, "进展未关联作品或晚于档案截止时间")
            identity = key, stamp, event["stage"]
            if identity in events:
                require(dict(event, at=events[identity]["at"]) == events[identity], "同一进展内容冲突")
                continue
            events[identity] = event
            if key not in latest or stamp >= latest[key]:
                advanced.add(key)
            batch_latest[key] = max(stamp, batch_latest.get(key, stamp))
        require(changed <= advanced, "新增或变更作品须附新进展，进展时间不得回退")
        latest = batch_latest
    return dict(as_of=update["as_of"], works=list(works.values()), history=list(events.values()))


def summary(data):
    today = moment(data["as_of"]).date()
    entries = [row for row in data["works"] if "reference" in row]
    awards = [row for row in entries if "award" in row]

    def count(day):
        submitted = [r for r in entries if not day or moment(r["submitted_at"]).date() == day]
        won = [r for r in awards if not day or moment(r["awarded_at"]).date() == day]
        totals = defaultdict(Decimal)
        for row in won:
            if "amount" in row:
                totals[row["currency"]] += Decimal(str(row["amount"]))
        return dict(contests=len({r["contest"].casefold() for r in submitted}) if entries else None,
                    works=len(submitted) if entries else None,
                    awarded_works=len(won) if awards else None,
                    amounts={k: format(v, "f") for k, v in sorted(totals.items())} or None,
                    unpriced_awards=sum("amount" not in r for r in won) if awards else None)

    return dict(as_of=data["as_of"], tracked_works=len(data["works"]), history_events=len(data["history"]),
                today=count(today), cumulative=count(None))


def load(path):
    def unique(pairs):
        row = dict(pairs)
        require(len(row) == len(pairs), "档案含重复字段")
        return row

    with file_reader(path) as stream:
        result = json.load(stream, object_pairs_hook=unique)
    require(isinstance(result, dict), "需要档案对象")
    return result


def update_file(dest, source, confirmed_new, *, combine=merge, report=summary):
    """Serialize a validated JSON update in an owner-only directory."""
    folder = dest.parent
    info = folder.stat()
    require(not folder.is_symlink() and (not hasattr(os, "getuid") or
            (info.st_uid == os.getuid() and not info.st_mode & 0o077)), "总档案须放在本人独占目录内")
    require(dest.resolve() != source.resolve(), "请分开保存总档案和增量")
    lock = dest.with_name("." + dest.name + ".lock")
    lock.mkdir(mode=0o700)
    temp = None
    try:
        exists = os.path.lexists(dest)
        require(exists != confirmed_new, "仅核实首次建档后用 --confirmed-new，已有档案不能重建")
        old = load(dest) if exists else None
        data = combine(old, load(source))
        result = report(data)
        if data != old:
            with tempfile.NamedTemporaryFile(dir=folder, mode="w", encoding="utf-8", delete=False) as out:
                temp = Path(out.name)
                json.dump(data, out, ensure_ascii=False, allow_nan=False, indent=2)
                out.flush()
                os.fsync(out.fileno())
            if exists:
                os.replace(temp, dest)
            else:
                os.link(temp, dest)
        return result
    finally:
        if temp:
            temp.unlink(missing_ok=True)
        lock.rmdir()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("summary", help="只读汇总").add_argument("archive", type=Path)
    merging = commands.add_parser("merge", help="增量合并并输出汇总", allow_abbrev=False)
    merging.add_argument("archive", type=Path)
    merging.add_argument("delta", type=Path)
    merging.add_argument("--confirmed-new", action="store_true", help="已核实为首次建档")
    args = parser.parse_args()
    if args.action == "summary":
        return summary(merge(None, load(args.archive)))
    return update_file(args.archive, args.delta, args.confirmed_new)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(main(), ensure_ascii=False, indent=2))
    except (ValueError, OverflowError, RecursionError):
        sys.exit("请核实字段、编号、进展及时间，禁止用不完整或冲突的记录覆盖原档案。")
    except (OSError, RuntimeError):
        sys.exit("无法访问档案，请核对原件、独占目录权限和并发写入状态。")
