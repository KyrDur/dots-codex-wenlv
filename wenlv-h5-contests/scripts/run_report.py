"""只汇总宿主实查的排程和运行记录。计划时点和人工接续不计入自动运行。"""
from datetime import datetime, timedelta

from archive import BEIJING, moment as iso_time
from production import nonempty, require

ROLES = {"main": "主任务", "patrol": "巡检", "daily": "晚报"}
STATES = {"DONE": "成功", "FAILED": "失败", "EXPIRED": "超时", "BLOCKED": "受阻",
          "STOPPED": "已停止", "RUNNING": "执行中"}
INVALID = (KeyError, TypeError, ValueError, OSError, OverflowError)
MAX_AGE = timedelta(hours=1)


def moment(value):
    if type(value) is int:
        return datetime.fromtimestamp(value, BEIJING)
    return iso_time(value)


def _stamp(row, key, alias):
    """Legacy exports carry epoch seconds alongside ISO timestamps."""
    stamps = [moment(row[k]) if row[k] is not None else None for k in (key, alias) if k in row]
    require(len(stamps) < 2 or stamps[0] == stamps[1], "同一时间的两份记录不符")
    return stamps[0] if stamps else None


def _history(rows, observed, now, stale):
    runs = {}
    for row in rows:
        start = _stamp(row, "started", "started_at")
        end = _stamp(row, "finished", "finished_at")
        slot = _stamp(row, "slot", "scheduled_for") or start
        state = row["state"]
        require(start and slot <= start <= observed and state in STATES, "运行来源待核")
        require((end is None) == (state == "RUNNING") and (not end or start <= end <= observed),
                "完成时间与运行状态不符")
        entry = (start, end, state)
        require(runs.setdefault(slot, entry) == entry, "同一轮运行凭据冲突")
    if not runs:
        return {}
    start, end, state = max(runs.values(), key=lambda row: row[0])
    success = max((e for _, e, s in runs.values() if s == "DONE"), default=None)
    today = None
    if not stale:
        started = sum(s.date() == now.date() for s, _, _ in runs.values())
        results = [s for _, e, s in runs.values() if e and e.date() == now.date()]
        if started or results:
            today = dict(started=started, succeeded=results.count("DONE"),
                         failed=results.count("FAILED") + results.count("EXPIRED"),
                         blocked=results.count("BLOCKED"), stopped=results.count("STOPPED"))
    return dict(latest_slot=max(runs).isoformat(), last_started_at=start.isoformat(), last_finished_at=end and end.isoformat(),
                last_state=state, last_success_at=success and success.isoformat(), today=today)


def summarize(watch, now):
    """Return only public labels, timestamps and counts. Unknown values remain null."""
    require(now.utcoffset() is not None, "缺少时区")
    now = now.astimezone(BEIJING)
    result = dict(stopped=None, observed_at=None, stale=None, schedules={})
    if not isinstance(watch, dict) or type(watch.get("stopped")) is not bool:
        return result
    if watch["stopped"]:
        return {"stopped": True}
    try:
        observed = moment(watch["observed_at"])
        require(observed <= now, "快照时间异常")
    except INVALID:
        return result
    stale = now - observed > MAX_AGE
    result.update(stopped=False, observed_at=observed.isoformat(), stale=stale)
    schedules = watch.get("schedules")
    rows = watch.get("collected_runs")
    if (watch.get("provider_evidence_not_inferred_from_schedule") is not True
            or not isinstance(schedules, dict) or not isinstance(rows, list)
            or not all(isinstance(row, dict) for row in rows)):
        return result
    ids = [value.get("automation_id") for value in schedules.values() if isinstance(value, dict)]
    for role in ROLES:
        source = schedules.get(role)
        key = source.get("automation_id") if isinstance(source, dict) else None
        if (not nonempty(key) or not key.isprintable() or key != key.strip()
                or key == "OWNER_RESUME_MAIN" or ids.count(key) != 1):
            continue
        enabled = source.get("enabled")
        if stale or type(enabled) is not bool:
            enabled = None
        item = dict(enabled=enabled, next_run_at=None, last_started_at=None, last_finished_at=None,
                    latest_slot=None, history_verified=False,
                    last_state=None, last_success_at=None, today=None)
        if not stale and enabled is not False and source.get("next_run_at"):
            try:
                due = iso_time(source["next_run_at"])
                if due > now:
                    item["next_run_at"] = due.isoformat()
            except INVALID:
                pass
        try:
            selected = (row for row in rows if row.get("automation") == key)
            item.update(_history(selected, observed, now, stale))
            item["history_verified"] = True
        except INVALID:
            # Conflicting observations invalidate this task, never the other roles.
            pass
        result["schedules"][role] = item
    return result


def render(report):
    if report["stopped"]:
        return "文旅任务已停止，暂停简报。"
    if not report["schedules"]:
        return "自动运行记录待核。"
    lines = [f"自动运行记录截至北京时间 {moment(report['observed_at']):%m 月 %d 日 %H:%M}。"]
    if report["stale"]:
        lines.append("记录已超过一小时，当前状态待核。")
    for role, item in report["schedules"].items():
        parts = []
        if not report["stale"]:
            day = item["today"]
            if day:
                parts.append(f"今日启动 {day['started']} 次，成功 {day['succeeded']} 次")
                for key, label in (("failed", "失败"), ("blocked", "受阻"), ("stopped", "停止")):
                    if day[key]:
                        parts.append(f"{label} {day[key]} 次")
            else:
                parts.append("今日运行待核")
        state = item["last_state"]
        if state:
            stamp = moment(item["last_started_at"])
            end = item["last_finished_at"]
            result = "记录为执行中"
            if end:
                finish = moment(end)
                at = finish.strftime("%H:%M:%S" if stamp.date() == finish.date() else "%m-%d %H:%M:%S")
                result = f"{at} {STATES[state]}"
            parts.append(f"最近一轮 {stamp:%m-%d %H:%M:%S} 启动，{result}")
        if item["last_success_at"] and item["last_success_at"] != item["last_finished_at"]:
            parts.append(f"最近成功 {moment(item['last_success_at']):%m-%d %H:%M}")
        if not report["stale"]:
            status = {True: "排程已启用", False: "排程已停用", None: "排程状态待核"}[item["enabled"]]
            due = item["next_run_at"]
            if item["enabled"] is not False:
                status += f"，下次 {moment(due):%m-%d %H:%M:%S}" if due else "，下次时间待核"
            parts.append(status)
        lines.append(f"{ROLES[role]} · " + "。".join(parts or ["运行待核"]) + "。")
    return "\n".join(lines)
