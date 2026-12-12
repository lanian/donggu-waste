"""PC에서 개인 휴대폰으로 건네는 배차 조회용 QR. 발급마다 새 열쇠를 메모리에만 둔다."""
import base64
import datetime as dt
import heapq
import json
import os
import uuid
import zlib

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import dgproto
from dgpc import assign, geo, privacy, routing
from dgpc.core import UserError, audit, require_current_crew, today_kst, tx


READABLE_CHUNK_SIZE = 320
MAX_CHUNK_SIZE = 700
MAX_FRAMES = 256
MAX_PLAINTEXT = 1024 * 1024


def _visits(daylist):
    visits = []
    for stop in daylist["stops"]:
        items = []
        for item in stop["items"]:
            qty = item["qty"] - item["prior_collected"]
            if qty > 0:
                items.append({"name": item["name"], "spec": item["spec"] or "", "qty": qty,
                              "unit": item["unit_label"] or "개"})
        if items:
            visits.append({"seq": stop["seq"], "dong": stop["dong"], "address": stop["address"] or "", "items": items})
    return visits


def _nearby(daylist, visits):
    numbers = {v["seq"] for v in visits}
    points = {s["seq"]: (float(s["lat"]), float(s["lon"])) for s in daylist["stops"]
              if s["seq"] in numbers and geo.valid_point(s.get("lat"), s.get("lon"))}
    nearby = {}
    latitude_limit = geo.NEARBY_RADIUS_M / 110_000
    for seq, point in points.items():
        candidates = ((routing.haversine_km(point, other) * 1000, num)
                      for num, other in points.items() if num != seq and abs(point[0] - other[0]) <= latitude_limit)
        closest = heapq.nsmallest(geo.NEARBY_LIMIT, (pair for pair in candidates if pair[0] <= geo.NEARBY_RADIUS_M))
        nearby[seq] = [[num, round(distance)] for distance, num in closest]
    return nearby


def _point(site):
    if geo.valid_point(site.get("lat"), site.get("lon")):
        return {"point": [round(float(site["lat"]), 6), round(float(site["lon"]), 6)]}
    return {}


def _route(daylist, visits, batch):
    planned, history = assign._route_record(batch["route_json"])
    history = history or {}
    final = assign._last_final_unload(planned) or history.get("final_unload") or {}
    facility = history.get("unload_site") or {}
    destination = history.get("end") or final.get("depot")
    numbers = {visit["seq"] for visit in visits}
    nodes = []

    def add_unload(unload, is_final):
        # 구형 배차의 daylist에는 현재 설정 좌표가 보충되기도 한다. QR 지도는 확정 시점의 위치만 사용한다.
        site = {**facility, **final} if is_final else facility
        label = unload.get("label") or site.get("label") or "반입지"
        nodes.append({"kind": "final" if is_final else "mid", "label": label[:80], **_point(site)})

    for stop in daylist["stops"]:
        if stop["seq"] in numbers:
            nodes.append({"kind": "stop", "seq": stop["seq"], **_point(stop)})
        if unload := stop.get("unload_after"):
            add_unload(unload, unload.get("final") is True)
    if detached := daylist.get("final_unload"):
        add_unload(detached, True)
    if nodes and destination:
        kind = history.get("end_kind")
        point = _point(destination)
        if kind not in ("depot", "end"):
            # 이전 계산의 최종 하차는 차고지 복귀 전용이다. 현장 재계산 출발지는 차고지가 아닐 수 있다.
            known_depot = bool(point) and "initial_load" not in history and history.get("depot") == destination
            kind = "depot" if final or known_depot else "end"
        label = destination.get("label") or ("차고지" if kind == "depot" else "종료지")
        nodes.append({"kind": kind, "label": label[:80], **point})
    return nodes


def is_previous_day(work_date: str, today: str) -> bool:
    return work_date == (dt.date.fromisoformat(today) - dt.timedelta(days=1)).isoformat()


def issue(con, batch_id: str, *, work_fields=None, include_nearby=False, include_route=False, previous_day=False):
    if not isinstance(batch_id, str) or not 1 <= len(batch_id) <= 36:
        raise UserError("배차 목록을 선택해 주세요.")
    with tx(con):
        daylist, batch = assign.build_daylist(con, batch_id)
        require_current_crew(con, batch["crew_id"])
        today = today_kst()
        entry_until = None
        if previous_day:
            if not work_fields or not is_previous_day(daylist["work_date"], today):
                raise UserError("전일 수거 결과 QR은 어제 배차에서 발급할 수 있습니다.")
            entry_until = today
        elif daylist["work_date"] < today:
            raise UserError("지난 날짜의 배차 목록입니다. 오늘 이후의 배차를 선택해 주세요.")
        info = {"work_date": daylist["work_date"], "crew": daylist["crew"], "assign_ver": daylist["assign_ver"]}
        if entry_until:
            current_ids = {row[0] for row in con.execute(
                """SELECT a.request_id FROM active_assignment a JOIN request r ON r.id=a.request_id
                WHERE a.batch_id=? AND r.planned_date=? AND r.status NOT IN ('DONE','CANCELLED') AND r.pii_purged_at IS NULL""",
                (batch_id, daylist["work_date"]),
            )}
            daylist = {**daylist, "stops": [stop for stop in daylist["stops"] if stop["request_id"] in current_ids]}
            info["entry_until"] = entry_until
        visits = _visits(daylist)
        if entry_until and not visits:
            raise UserError("전일 배차에 입력할 수거지가 없습니다.")
        detail = {"crew_id": batch["crew_id"], "work_date": info["work_date"], "count": len(visits)}
        if entry_until:
            detail["entry_until"] = entry_until
        entity = "guest_work_list" if work_fields else "guest_list"
        audit(con, entity, batch_id, "ISSUE", detail)
        # 같은 배정 차수 안에서도 주소와 잔여 수량이 바뀐다. 이번 발급 이력의 순번으로 이전 QR을 구분한다.
        issue_no = con.execute(
            "SELECT id FROM audit_log WHERE entity=? AND entity_id=? AND action='ISSUE' ORDER BY id DESC LIMIT 1",
            (entity, batch_id),
        ).fetchone()[0]
        projection = {"schema": "dg.guest-list/1", **info, "crew_id": batch["crew_id"], "issue_no": issue_no, "stops": visits}
        if work_fields:
            projection.update(schema="dg.guest-work/1",
                              **work_fields(con, daylist, batch, issue_no, visits=visits, entry_until=entry_until))
        if include_nearby is True:
            nearby = _nearby(daylist, visits)
            if nearby:
                projection.update(schema="dg.guest-work/2" if work_fields else "dg.guest-list/2", nearby=nearby)
        if work_fields and not entry_until and include_route is True:
            projection.update(schema="dg.guest-work/3", route=_route(daylist, visits, batch))
        plain = json.dumps(projection, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        size_error = "조회용 QR로 보내기에는 목록이 너무 큽니다. 배차표 인쇄를 이용해 주세요."
        if "route" in projection:
            size_error = "목록 QR의 크기 한도를 넘었습니다. 수거 지도·하차/복귀 또는 주변 수거지 거리 옵션을 해제한 뒤 다시 발급하세요."
        if len(plain) > MAX_PLAINTEXT:
            raise UserError(size_error)
        bundle_id = uuid.uuid4()
        context = f"DGVIEW1:{bundle_id.hex}"
        key = AESGCM.generate_key(bit_length=256)
        nonce = os.urandom(12)
        envelope = nonce + AESGCM(key).encrypt(nonce, zlib.compress(plain), context.encode("ascii"))
        if len(envelope) > MAX_CHUNK_SIZE * MAX_FRAMES:
            raise UserError(size_error)
        # 큰 목록도 기존 휴대폰의 256장 한도 안에 담는다.
        chunk_size = max(READABLE_CHUNK_SIZE, (len(envelope) + MAX_FRAMES - 1) // MAX_FRAMES)
        frames = ["DGV1." + frame for frame in dgproto.split_frames(envelope, bundle_id.bytes, chunk_size)]
        purpose = "수거팀 현장 업무 QR 발급" if work_fields else "등록 없이 배차 목록 조회용 QR 발급"
        privacy.record_access(con, "EXPORT", batch_id, len(visits), purpose)
    encoded_key = base64.urlsafe_b64encode(key).decode("ascii").rstrip("=")
    return {**info, "key_qr": context + ":" + encoded_key, "frames": frames, "count": len(visits)}
