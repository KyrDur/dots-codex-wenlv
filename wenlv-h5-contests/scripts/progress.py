"""只读合并同一验收版的官网记录。保留原始凭证，不授予任何操作权限。"""
import argparse
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def text(value):
    return isinstance(value, str) and value.strip() == value and bool(value) and value.isprintable()


def load(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 4 * 1024 * 1024,
            "请选择小于 4 MiB 的普通记录文件")
    data = path.read_bytes()
    obj = json.loads(data)
    require(isinstance(obj, dict), "记录须为 JSON 对象")
    return obj, sha256(data).hexdigest()


def web_url(url):
    parts = urlsplit(url)
    require(parts.scheme == "https" and parts.hostname and not parts.username and
            not parts.password and not parts.query and not parts.fragment, "请用无凭据的正式作品链接")
    return url


def platform_record(source, anchor):
    """Map the official jam submission object. Never equate a preview with an entry."""
    s = source["submission"]
    jam = s["jam"]
    require(s["ref"] == anchor["review_reference"] and s["releaseId"] == anchor["release_id"]
            and jam["slug"] == anchor["competition"], "回执与原稿、赛事或发布版本不符")
    require(anchor["track"] in {row["key"] for row in jam["tracks"]}, "参赛赛道不符")
    entry = jam.get("entryId")
    require(text(s.get("id")) and text(s.get("submittedAt")), "缺少平台投递编号或交稿时间")
    facts = {"submitted"}
    if entry:
        facts.add("entry_registered")
    state = s["state"]
    decision = (s.get("outcome") or {}).get("decision")
    live = s.get("live") or {}
    url = None
    if state == "published":
        require(live.get("listed") is True and decision == "publish" and
                live.get("url") and live["url"] == s.get("gameUrl"), "上架证据不完整")
        url = web_url(live["url"])
        facts.update(("approved", "published"))
    elif state in ("rejected", "withdrawn", "removed") or decision == "reject":
        facts.add("rejected")
    elif state in ("approved", "publishing") and decision == "publish":
        facts.add("approved")
    elif state in ("pending", "under_review", "reviewing"):
        facts.add("under_review")
    else:
        raise ValueError("平台状态待核，请保留原稿")
    return facts, entry, s["id"], url


FACTS = {"deployed", "under_review", "approved", "submitted", "entry_registered",
         "received", "published", "rejected", "bounced"}


def observation(source, anchor):
    # Other hosts map only facts verified from the named original provider evidence.
    for name in ("competition", "track", "release_id", "review_reference", "order"):
        require(source.get(name) == anchor[name], "官网证据与登记的原稿不符")
    require(re.fullmatch(r"[a-f0-9]{64}", source["source_sha256"]), "缺官网原件摘要")
    require(isinstance(source["facts"], list), "缺少平台核实项")
    facts = set(source["facts"])
    require(facts and facts <= FACTS, "未知平台核实项")
    entry, url = source.get("jam_entry_id"), None
    if "entry_registered" in facts:
        require(text(entry), "缺参赛记录编号")
    if "published" in facts:
        url = web_url(source["public_game_url"])
    return facts, entry, source.get("submission_id"), url


def reconcile(accepted, anchor, receipts, order, pin):
    require(isinstance(accepted.get("handoffs"), list) and type(accepted.get("stopped")) is bool,
            "需要原制作库 handoff 结果")
    items = [x for x in accepted["handoffs"] if x["order"] == order]
    require(len(items) == 1 and items[0]["production_status"] == "accepted" and
            items[0]["acceptance_status"] == "accepted" and items[0]["delivery_sha256"] == pin
            and re.fullmatch(r"[a-f0-9]{64}", pin), "原工单未验收或摘要不匹配")
    item = items[0]
    require(anchor["order"] == order and all(text(anchor.get(k)) for k in
            ("competition", "track", "release_id", "review_reference")), "请核实原工单与平台编号")
    if "delivery_sha256" in anchor:
        require(anchor["delivery_sha256"] == pin, "登记的作品已变化")
    if "version" in anchor:
        require(anchor["version"] == item["version"], "验收版本已变化")
    checks = {"jam_entry_id": anchor.get("jam_entry_id"),
              "submission_id": anchor.get("submission_id"),
              "public_game_url": anchor.get("public_game_url")}
    facts, seen = set(), set()
    for digest, source in receipts:
        if digest in seen:
            continue
        seen.add(digest)
        require(all(source.get(k, anchor.get(k)) == anchor.get(k) for k in
                    ("order", "release_id", "competition", "track", "review_reference")),
                "回执关联信息冲突")
        stamp = source.get("observed_at") or source.get("checked_at")
        require(text(stamp) and datetime.fromisoformat(stamp.replace("Z", "+00:00")).tzinfo,
                "核实时间需含时区")
        mapper = platform_record if "submission" in source else observation
        found, entry, submission, url = mapper(source, anchor)
        for name, value in (("jam_entry_id", entry), ("submission_id", submission), ("public_game_url", url)):
            if value is not None:
                require(text(value) and checks[name] in (None, value), "多份凭证指向不同稿件")
                checks[name] = value
        facts.update(found)
    # Rejection, withdrawal and bounce are never cleared by a stale positive snapshot.
    disputed = bool(facts & {"rejected", "bounced"})
    published = "published" in facts and not disputed
    registered = "entry_registered" in facts and "submitted" in facts and not disputed
    stage = ("requires_review" if disputed else "published" if published else
             "received" if "received" in facts else "submitted" if "submitted" in facts
             else "pending_verification")
    return dict(order=order, version=item["version"], delivery_sha256=pin,
                production_status="accepted", acceptance_status="accepted",
                review_reference=anchor["review_reference"], release_id=anchor["release_id"],
                stage=stage, evidence_sha256=sorted(seen), facts=sorted(facts),
                entry_verified=registered, published=published,
                received="received" in facts and not disputed,
                public_game_url=checks["public_game_url"] if published else None,
                jam_entry_id=checks["jam_entry_id"] if registered else None,
                stopped=accepted["stopped"], grants_outbound=False,
                next=("stopped" if accepted["stopped"] else "check_conflict" if disputed
                      else "track_only" if (registered and published) or "received" in facts
                      else "verify_only"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--handoff", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path, required=True, help="原经办保存的工单及平台编号")
    parser.add_argument("--receipt", action="append", type=Path, default=[])
    parser.add_argument("--order", required=True)
    parser.add_argument("--pin", required=True)
    args = parser.parse_args()
    result = reconcile(load(args.handoff)[0], load(args.snapshot)[0],
                       [(digest, obj) for obj, digest in map(load, args.receipt)],
                       args.order, args.pin)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, AttributeError, KeyError, TypeError, OSError, RecursionError) as error:
        print(json.dumps({"error": str(error), "grants_outbound": False}, ensure_ascii=False),
              file=sys.stderr)
        sys.exit(1)
