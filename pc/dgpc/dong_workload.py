"""동별 현장 업무량. 한국시간의 접수별 방문일과 정정 후 확정 수거량 기준."""
from __future__ import annotations

from collections import defaultdict

from . import collection, core as C, fees, routing


def _period_attempts(con, chunk, periods, limits):
    """두 기간에 들어올 수 있는 방문만 추리고, 기기 시각의 신뢰 판정은 수거 기록과 공유한다."""
    ids = [request["id"] for request in chunk]
    marks = ",".join("?" for _ in ids)
    # 기기 시각 또는 가져온 시각 중 하나가 실제 시각이다. SQLite가 읽지 못하는
    # 형식도 event_time에서 판정한다. 늦게 가져온 지난달 휴대폰 기록도 포함한다.
    events = C.rows(con, f"""SELECT e.request_id,e.event_id,e.device_ts,i.imported_at
        FROM result_event e JOIN result_import i ON i.id=e.import_id
        WHERE e.request_id IN ({marks}) AND e.kind='ATTEMPT' AND e.apply_status='APPLIED'
        AND (julianday(e.device_ts) BETWEEN julianday(?) AND julianday(?)
          OR julianday(i.imported_at) BETWEEN julianday(?) AND julianday(?)
          OR julianday(e.device_ts) IS NULL OR julianday(i.imported_at) IS NULL)""", (*ids, *limits, *limits))
    attempts = defaultdict(dict)
    for event in events:
        day = C._kst_date(collection.event_time(event))
        if day and any(start <= day <= end for start, end in periods):
            attempts[event["request_id"]][event["event_id"]] = day
    return attempts


def add_workload(con, requests, periods, groups):
    """같은 접수·날짜의 수량 정정은 한 방문이다. 미수거 방문도 지점 기본시간을 사용한다.

    추가 현장시간은 접수 단위 입력이므로 정정 후 수거량이 남는 가장 이른 날 한 번만 반영한다.
    이동·하차 시간은 포함하지 않으며 현재 품목별 작업 기준과 부피 보정값을 적용한다.
    """
    base = C.get_setting(con, "service_min_base")
    per_item = C.get_setting(con, "service_min_per_item")
    overrides = fees.volume_overrides(con)
    limits = C._kst_range(min(start for start, _ in periods), max(end for _, end in periods))
    for chunk in C._chunks(requests):
        attempts = _period_attempts(con, chunk, periods, limits)
        candidates = [r for r in chunk if r["id"] in attempts]
        if not candidates:
            continue
        traces = collection.read_traces(con, candidates)
        for request in candidates:
            rid = request["id"]
            trace = traces[rid]
            visits = {day for eid, day in attempts[rid].items() if eid in trace["source_orders"]}
            lines = {line["line_id"]: line for line in trace["lines"]}
            collected = defaultdict(list)
            first_day = None
            for segment in trace["segments"]:
                day = segment["date"]
                if not day:
                    continue
                if first_day is None or day < first_day:
                    first_day = day
                if day in visits:
                    collected[day].append({**lines[segment["line_id"]], "qty": segment["qty"]})
            for (start, end), group in zip(periods, groups):
                row = group[request["dong"] or ""]
                for day in visits:
                    if not start <= day <= end:
                        continue
                    items = collected[day]
                    extra = request["extra_work_min"] if day == first_day else 0
                    row["visits"] += 1
                    row["units"] += sum(item["qty"] for item in items)
                    row["extra_min"] += extra
                    row["work_min"] += routing.work_min(items, base, per_item) + extra
                    row["volume_m3"] += sum(routing.volume_of(item, overrides) for item in items)
                    row["heavy_visits"] += bool({"TWO", "EQUIP"}.intersection(routing.tags_of(items)))
