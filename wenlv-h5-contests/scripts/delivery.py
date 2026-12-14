"""Read accepted production evidence. No identity data, send permission or network."""
import argparse
import json
import os
from pathlib import Path
import sys
import unicodedata
import sqlite3
import production as prod

def event_key(value):
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())

def export(root, job, pin):
    # Only export an accepted, still-intact version from this queue.
    target = prod.queue_root(root)
    with prod.database(target, write=False) as cx:
        info = prod.execute(cx,target,prod.parse(["status",job]))
        checked = prod.execute(cx,target,prod.parse(["verify",job]))
        prod.require(not checked["stopped"] and checked["state"] == "accepted"
                     and info["accepted_at"], "制作尚未验收或已停止")
        prod.require(checked["delivery_sha256"] == pin, "与接收时记录不同")
        return dict(request=info["request"],manifest=checked["manifest"],
                    accepted_at=info["accepted_at"], delivery_sha256=pin)

def validate(pack, key, pin, version, minimum=85):
    require = prod.require
    brief, data = pack["request"], pack["manifest"]
    prod.validate_request(brief)
    require(event_key(brief["event_key"]) == event_key(key), "交付赛事不一致")
    require(type(pack["accepted_at"]) is int and pack["accepted_at"] >= data["at"],
            "缺验收时间")
    require(prod.IDENTIFIER.fullmatch(data["id"]) and type(version) is int
            and version >= 1 and data["version"] == version, "制作版本不一致")
    require(prod.digest(prod.encoded(brief)) == data["request_sha256"], "制作需求已变")
    require(prod.digest(prod.encoded(data)) == pin == pack["delivery_sha256"], "交付摘要不匹配")
    total, issues = prod.score(brief, data["review"], data["files"], data["evidence"])
    require(not issues and not data["issues"] and data["total"] == total
            and type(minimum) is int and 85 <= minimum <= total, "交付未达标")
    return dict(order=data["id"],version=version,total=total,
                threshold=max(minimum,brief["threshold"]),
                artifact=data["review"]["playthrough"]["artifact"],
                files=data["files"],delivery_sha256=pin)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="action",required=True)
    exp=sub.add_parser("export")
    exp.add_argument("id")
    exp.add_argument("--root",default=os.environ.get("WENLV_PRODUCTION_ROOT","~/.wenlv-production"))
    exp.add_argument("--output",type=Path,required=True)
    check=sub.add_parser("check")
    check.add_argument("pack",type=Path)
    check.add_argument("--key",required=True)
    check.add_argument("--version",type=int,required=True)
    check.add_argument("--minimum",type=int,default=85)
    for cmd in (check, exp):
        cmd.add_argument("--pin",required=True)
    a=p.parse_args()
    if a.action=="export":
        pack=export(a.root,a.id,a.pin)
        raw=prod.encoded(pack)
        prod.require(len(raw)<=1024*1024,"验收包超过 1 MiB，缩减证据索引")
        prod.write_new(a.output,raw)
        print(json.dumps(dict(sha256=prod.digest(raw),version=pack["manifest"]["version"])))
    else:
        print(json.dumps(validate(prod.load(a.pack),a.key,a.pin,a.version,a.minimum),ensure_ascii=False))

if __name__=="__main__":
    os.umask(0o077)
    try:main()
    except (OSError, ValueError, AttributeError, TypeError, KeyError, sqlite3.Error) as e:
        print(json.dumps({"error":str(e)},ensure_ascii=False),file=sys.stderr)
        sys.exit(1)
