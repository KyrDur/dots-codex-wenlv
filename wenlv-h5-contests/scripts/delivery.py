"""Read accepted production evidence. No identity data, send permission or network."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import unicodedata
from zipfile import BadZipFile, ZipFile
import zlib

import production as prod
from production import require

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


def read_report(path):
    """Hash exactly the bytes used to check the original report."""
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "核验依据含重复字段")
        return obj

    path = Path(path)
    with prod.file_reader(path) as f:
        raw = f.read(1024 * 1024 + 1)
    require(0 < len(raw) <= 1024 * 1024, "核验依据为空或超过 1 MiB")
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    require(isinstance(obj, dict), "核验依据须为 JSON 对象")
    return obj, dict(path=str(path.resolve(strict=True)), sha256=prod.digest(raw))


def acceptance_fields(checked, acceptance, evidence):
    """Bind the independent assessment to the same handoff and playthrough."""
    report, source = read_report(acceptance)
    play, proof = read_report(evidence)
    artifact = checked["files"][checked["artifact"]]["sha256"]
    # Accept both a current handoff and the earlier independent acceptance format.
    # Legacy reports also carry the skill's string version alongside version_accepted.
    version = report.get("version_accepted", report.get("version"))
    current = report.get("version", version)
    require(report.get("order_id", report.get("order")) == checked["order"]
            and report.get("order", checked["order"]) == checked["order"]
            and type(version) is int and version == checked["version"]
            and (isinstance(current, str) or type(current) is int and current == version)
            and report.get("delivery_sha256") == checked["delivery_sha256"]
            and report.get("production_status") == report.get("acceptance_status") == "accepted",
            "验收工单、版次、清单或状态不符")
    require(report.get("acceptance_report_sha256") == proof["sha256"]
            and report.get("game_zip_sha256", artifact) == play.get("game_sha256") == artifact
            and report.get("production_score", checked["total"]) == checked["total"]
            and report.get("codex_self_assessment", checked["total"]) == checked["total"],
            "独立实玩记录与本次交付不符")
    views = play.get("views", [play])
    require(isinstance(views, list) and views and all(
        isinstance(v, dict) and v.get("complete") is True and not v.get("page_errors")
        for v in views) and play.get("complete", True) is True, "独立实玩未通过")
    audit = report.get("independent_acceptance")
    require(isinstance(audit, dict) and prod.nonempty(audit.get("reason"))
            and not audit.get("blockers"), "缺少独立验收依据或仍有阻断")
    scores = audit.get("scores")
    if isinstance(scores, list):
        require(len(scores) == len(prod.LIMITS), "独立验收分项数量不符")
        scores = dict(zip(prod.LIMITS, scores))
    require(isinstance(scores, dict) and scores.keys() == prod.LIMITS.keys()
            and all(type(scores[k]) is int and 0 <= scores[k] <= cap
                    for k, cap in prod.LIMITS.items()), "独立验收分项不符")
    total = sum(scores.values())
    require(type(audit.get("score")) is int and audit["score"] == total
            and total >= checked["threshold"], "独立验收总分不符或未达标")
    return dict(order=checked["order"], version=checked["version"],
                delivery_sha256=checked["delivery_sha256"], threshold=checked["threshold"],
                production_score=checked["total"], independent_score=total, score=total,
                acceptance=dict(report=source, evidence=proof, scores=scores, reason=audit["reason"]))


def stream_hash(stream):
    h = hashlib.sha256()
    count = 0
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        h.update(block)
        count += len(block)
    return dict(bytes=count, sha256=h.hexdigest())


def check_archive(archive, artifact, tree):
    """Compare members in place. Never extract, execute or trust an internal hash list."""
    seen, members = set(), set()
    with prod.file_reader(archive) as f:
        require(stream_hash(f) == artifact, "部署来源与实玩 ZIP 不符")
        f.seek(0)
        try:
            with ZipFile(f) as z:
                for info in z.infolist():
                    is_dir = info.is_dir()
                    name = prod.name(info.filename[:-1] if is_dir else info.filename)
                    mode = stat.S_IFMT(info.external_attr >> 16)
                    require(info.orig_filename == info.filename and not info.flag_bits & 1
                            and mode in (0, stat.S_IFDIR if is_dir else stat.S_IFREG)
                            and name.casefold() not in seen, "ZIP 含链接、加密、异常路径或重名")
                    seen.add(name.casefold())
                    if is_dir:
                        require(info.file_size == 0, "ZIP 目录含文件内容")
                        continue
                    # Bound decompression by the size of the corresponding local file.
                    require(name in tree and info.file_size == tree[name]["bytes"],
                            "ZIP 路径或长度与部署目录不符")
                    with z.open(info) as stream:
                        require(stream_hash(stream) == tree[name], "ZIP 文件与部署字节不符")
                    members.add(name)
        except (BadZipFile, EOFError, RuntimeError, zlib.error) as exc:
            raise ValueError("部署 ZIP 损坏或格式不受支持") from exc
    require(members == tree.keys(), "部署目录含 ZIP 清单之外的文件")


def check_packaging(path, tree):
    """Accept the platform's packaging report or a direct final file list."""
    raw, source = read_report(path)
    data = raw.get("data", raw)
    package = data.get("packaging", data)
    require(raw.get("ok", True) is True and data.get("ok", True) is True
            and not data.get("excluded") and not package.get("changes"), "平台检查未通过或发现改动")
    rows = package.get("files")
    require(isinstance(rows, list) and len(rows) == len(tree), "缺少完整的平台打包清单")
    seen = set()
    for item in rows:
        key = prod.name(item["path"])
        require(key not in seen and key in tree and type(item.get("bytes")) is int
                and prod.name(item.get("originalPath", key)) == key
                and tree[key] == dict(bytes=item["bytes"], sha256=item["sha256"]),
                "平台清单路径、长度或摘要不符")
        seen.add(key)
    return source


def deployment_fields(checked, archive, dist, packaging=None):
    """Pin all bytes in the actual deployment folder, including nested assets."""
    artifact = checked["files"][checked["artifact"]]
    archive, dist = Path(archive), prod.directory(dist)
    tree = prod.snapshot(dist)
    check_archive(archive, artifact, tree)
    result = dict(archive=str(archive.resolve(strict=True)), archive_sha256=artifact["sha256"],
                  dist=str(dist.resolve(strict=True)), files=tree, tree_sha256=prod.digest(prod.encoded(tree)))
    if packaging is not None:
        result["packaging"] = check_packaging(packaging, tree)
    return result


def validate_submission(manifest, record, files):
    """Recheck the frozen record on freeze, authorization and each attempted action."""
    pack = prod.load(manifest["delivery"]["path"])
    checked = validate(pack, manifest["key"], record["delivery_sha256"],
                       record["version"], record["threshold"])
    require(checked["order"] == record["order"] and checked["threshold"] == record["threshold"],
            "工单或门槛错误")
    original = checked["files"]
    mapped, work = record["production_files"], record["work"]
    require(isinstance(mapped, dict) and work in mapped and set(mapped) <= files.keys(),
            "缺少实际交件文件映射")
    dual = {"acceptance", "production_score", "independent_score", "deployment"}
    if "actions" in manifest or dual & record.keys():
        a = record.get("acceptance")
        require(isinstance(a, dict), "缺少独立验收依据")
        fields = acceptance_fields(checked, a["report"]["path"], a["evidence"]["path"])
        require(prod.encoded(fields) == prod.encoded({k: record.get(k) for k in fields}),
                "评分或独立验收依据已变动")
        private = {a["report"]["sha256"], a["evidence"]["sha256"]}
        if "deployment" in record:
            d = record["deployment"]
            platform = d["packaging"]["path"] if "packaging" in d else None
            verified = deployment_fields(checked, d["archive"], d["dist"], platform)
            require(prod.encoded(verified) == prod.encoded(d), "部署清单已变动")
            if platform:
                private.add(verified["packaging"]["sha256"])
            private.add(verified["archive_sha256"])
        require(private.isdisjoint(files.values()), "内部核验材料混入正式文件")
    else:
        # v1.2 direct submissions have one score already frozen against the handoff.
        require(record["score"] == checked["total"], "分数与原交付不一致")

    if "deployment" in record:
        tree = record["deployment"]["files"]
        names = [v for v in mapped.values() if v in tree]
        require(mapped[work] in tree and len(names) == len(tree) and set(names) == tree.keys(),
                "部署文件映射缺失或重复")
        original = {**original, **tree}
    else:
        require(mapped[work] == checked["artifact"], "实玩对象与交件文件不符")
    require(all(v in original and files[k] == original[v]["sha256"] for k, v in mapped.items()),
            "拟交文件与验收版本不符")
    require(all(files[k] == v["sha256"] for k, v in original.items() if k in files),
            "同名文件已更换")
    return checked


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
    check.add_argument("--acceptance", type=Path, help="独立验收汇总")
    check.add_argument("--evidence", type=Path, help="独立实玩原件")
    check.add_argument("--archive", type=Path, help="已验收的 ZIP")
    check.add_argument("--dist", type=Path, help="实际部署目录")
    check.add_argument("--packaging", type=Path, help="平台最终打包清单")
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
        checked = validate(prod.load(a.pack), a.key, a.pin, a.version, a.minimum)
        if any((a.acceptance, a.evidence, a.archive, a.dist, a.packaging)):
            require(a.acceptance and a.evidence, "须同时提供验收汇总与独立实玩原件")
            fields = acceptance_fields(checked, a.acceptance, a.evidence)
            if any((a.archive, a.dist, a.packaging)):
                require(a.archive and a.dist, "须同时提供 ZIP 与部署目录")
                fields["deployment"] = deployment_fields(checked, a.archive, a.dist, a.packaging)
            checked["review_fields"] = fields
        print(json.dumps(checked, ensure_ascii=False))

if __name__=="__main__":
    os.umask(0o077)
    try:main()
    except (OSError, ValueError, AttributeError, TypeError, KeyError, sqlite3.Error) as e:
        print(json.dumps({"error":str(e)},ensure_ascii=False),file=sys.stderr)
        sys.exit(1)
