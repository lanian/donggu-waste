"""담당 행정동 범위의 접수 실적, 실제 수거 업무량과 배출표·수납 집계."""
from __future__ import annotations

import calendar
import datetime as dt
import json
from collections import defaultdict

from . import core as C, dong_work as DW, dong_workload
from .derive import FINAL


def _periods(start, end):
    if not C._date_ok(start) or not C._date_ok(end) or start > end:
        raise C.UserError("조회 시작일과 종료일을 확인하세요.")
    first, last = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    try:
        prior_end = first - dt.timedelta(days=1)
        if first.day == 1 and first == last.replace(day=1):
            prior_start = prior_end.replace(day=1)
            if last.day != calendar.monthrange(last.year, last.month)[1]:
                prior_end = prior_end.replace(day=min(last.day, prior_end.day))
        else:
            prior_start = prior_end - (last - first)
        periods = [(start, end), (prior_start.isoformat(), prior_end.isoformat())]
        for a, b in periods:
            C._kst_range(a, b)
    except (OverflowError, ValueError) as exc:
        raise C.UserError("비교 기간을 계산할 수 있는 날짜를 선택하세요.") from exc
    return periods


def _empty():
    return dict.fromkeys(("received", "done", "partial", "not_collected", "on_hold", "cancelled",
                          "lead_total", "lead_count", "visits", "units", "work_min", "extra_min",
                          "volume_m3", "heavy_visits", "label_used", "levied", "unpaid",
                          "amount_pending", "pay", "refund"), 0)


def _period_metrics(con, where, args, start, end, group):
    a, b = C._kst_range(start, end)
    requests = con.execute(f"""SELECT dong,status,received_at,completed_at,levied,paid_total FROM request
        WHERE ({where}) AND received_at >= ? AND received_at < ?""", [*args, a, b])
    statuses = {"DONE": "done", "PARTIAL": "partial", "NOT_COLLECTED": "not_collected",
                "ON_HOLD": "on_hold", "CANCELLED": "cancelled"}
    for dong, status, received, completed, levied, paid in requests:
        row = group[dong or ""]
        row["received"] += 1
        if status in statuses:
            row[statuses[status]] += 1
        if status == "DONE" and completed:
            start_day, end_day = C._kst_date(received), C._kst_date(completed)
            if C._date_ok(end_day) and C._date_ok(start_day) and start_day <= end_day:
                row["lead_total"] += (dt.date.fromisoformat(end_day) - dt.date.fromisoformat(start_day)).days
                row["lead_count"] += 1
        if status in FINAL:
            if levied is None:
                row["amount_pending"] += 1
            else:
                row["levied"] += levied
                row["unpaid"] += max(0, levied - (paid or 0))

    scoped = f"WITH scoped AS (SELECT id,dong FROM request WHERE {where})"
    for dong, kind, amount in con.execute(scoped + """ SELECT r.dong,p.kind,SUM(p.amount)
            FROM payment p JOIN scoped r ON r.id=p.request_id
            WHERE p.void_reason IS NULL AND p.paid_on BETWEEN ? AND ? GROUP BY r.dong,p.kind""", [*args, start, end]):
        group[dong or ""]["pay" if kind == "PAY" else "refund"] += amount
    for dong, n in con.execute(scoped + """ SELECT r.dong,COUNT(*) FROM numbered_label l
            JOIN scoped r ON r.id=l.request_id
            LEFT JOIN numbered_label_allocation n ON n.number_key=l.number_key
            WHERE l.status='USED' AND n.voided_at IS NULL
            AND COALESCE(n.collection_at,l.used_at)>=? AND COALESCE(n.collection_at,l.used_at)<?
            GROUP BY r.dong""", [*args, a, b]):
        group[dong or ""]["label_used"] = n


def _finish(row):
    live = row["received"] - row["cancelled"]
    row["done_rate"] = round(100 * row["done"] / live, 1) if live else None
    count, days = row.pop("lead_count"), row.pop("lead_total")
    row["lead_days"] = round(days / count, 1) if count else None
    row["min_per_visit"] = round(row["work_min"] / row["visits"], 1) if row["visits"] else None
    row["volume_m3"] = round(row["volume_m3"], 3)
    row["net"] = row["pay"] - row["refund"]
    return row


def report(con, user, query):
    u = DW.actor(con, user)
    selected = query.get("dong") or "all"
    where, args = DW._selection(con, u, selected)
    periods = _periods(query.get("start"), query.get("end"))
    dongs = {d["name"]: d["id"] for d in DW.safe_dongs(con, u) if selected in ("all", d["id"])}
    if u["role"] != "DONG" and selected in ("all", "-"):
        dongs[""] = "-"

    groups = [defaultdict(_empty), defaultdict(_empty)]
    for period, group in zip(periods, groups):
        _period_metrics(con, where, args, *period, group)
    requests = C.rows(con, f"""SELECT id,dong,extra_work_min FROM request r WHERE ({where})
        AND EXISTS (SELECT 1 FROM result_event e WHERE e.request_id=r.id AND e.kind='ATTEMPT'
                    AND e.apply_status='APPLIED')""", args)
    dong_workload.add_workload(con, requests, periods, groups)

    today = C.today_kst()
    _, tomorrow = C._kst_range(today, today)
    stock = dict(con.execute("""SELECT stock_dong_id,COUNT(*) FROM numbered_label
        WHERE status='DISTRIBUTED' AND stock_dong_id IN (SELECT value FROM json_each(?))
        AND received_at<? AND (distributed_at IS NULL OR distributed_at<?) GROUP BY stock_dong_id""",
                             (json.dumps(list(dongs.values())), tomorrow, tomorrow)))
    # 삭제·개명된 동의 과거 접수도 본청의 기간 실적에 포함한다.
    historical = sorted((set(groups[0]) | set(groups[1])) - dongs.keys())
    result = []
    for name in [*dongs, *historical]:
        did = dongs.get(name)
        current, previous = [_finish(group[name]) for group in groups]
        current["stock"] = stock.get(did, 0)
        result.append({"id": did, "name": name or "동 미지정", "current": current, "previous": previous})
    return {"start": periods[0][0], "end": periods[0][1], "previous_start": periods[1][0],
            "previous_end": periods[1][1], "rows": result}
