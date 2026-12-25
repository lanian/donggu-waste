"""배차에 한정한 현장 업무 발급, 암호화된 수거팀 결과의 미리보기와 확인 반영."""

import base64
import binascii
import hashlib
import hmac
import json
import math
import os
import re
import time
import uuid
import zlib
from io import BytesIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from PIL import Image

from dgpc import (
    area,
    assign,
    core,
    devices,
    fees,
    guest_list,
    intake,
    label_auto,
    pc_collection,
    privacy,
    results,
)

TICKET_TYPE = b"dg.guest-work-ticket/1"
ACK_MAGIC = b"DGACKKEY"
VISIT_MAGIC = b"DGVISIT1"
VISIT_BYTES = 4 + 16  # 방문 순번과 해당 접수 버전의 128비트 대조값
ACK_DOMAIN = b"dg.guest-work-applied/1\0"
RETURN_SCHEMA = "dg.guest-return/1"
MAX_WIRE = 2 * 1024 * 1024
REVIEW_SECONDS = 10 * 60
# 발급 뒤 이 칸만 바뀐 접수는 현장에서 본 물건과 수량이 그대로다. 여기에 없는 칸이 하나라도 다르면 보류한다.
# 둘째 줄은 접수를 고치지 않아도 바뀌는 칸(수납·감면·확인 표시)으로, 판 번호가 같을 때에도 대조하지 않는다.
SAFE_CHANGES = {"req_ver", "updated_at", "name", "chosung", "phone", "memo",
                "fee_final", "levied", "paid_total", "pay_status", "field_checked_at", "field_checked_by",
                "reduction_code", "reduction_rate", "reduction_label", "reduction_proof", "reduction_checker",
                "reduction_at", "reduction_round_unit"}
CHANGE_LABELS = {"address": "주소", "spot_note": "상세 위치", "dong": "행정동", "planned_date": "예정일", "items": "품목·수량"}


class Held(Exception):
    """그대로 반영할 수 없는 기록 하나. 파일의 나머지는 반영한다.

    finish: 담당자가 PC에서 따로 처리했을 때 보류를 끝내는 동작. 아직 처리할 일이 남았으면 None."""

    def __init__(self, label, detail, reason, finish=None):
        super().__init__(reason)
        self.label, self.detail, self.reason, self.finish = label, detail, reason, finish


def _json(data):
    return json.dumps(data, ensure_ascii=True, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("ascii")


def _encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _decode(value, limit=MAX_WIRE):
    if not isinstance(value, str) or not 0 < len(value) <= limit or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("base64url")
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if _encode(raw) != value:
        raise ValueError("base64url")
    return raw


def _pc_secret(con, purpose):
    # 도메인별로 분리한다. 휴대폰에는 이번 발급의 임의 회신 열쇠만 건넨다.
    secret = devices.pc_key(con, "kex").private_numbers().private_value.to_bytes(32, "big")
    return hmac.digest(secret, purpose, "sha256")


def _ticket_header(con):
    return ACK_MAGIC + devices.P.pub_raw(devices.pc_key(con, "sign"))


def _visit_header(con, ticket, visits):
    """같은 배차·방문·잔여 수량일 때만 같은 값이다. QR에 접수 ID나 개인정보를 추가하지 않는다."""
    key = _pc_secret(con, b"dg.guest-visit/1")
    parts = [VISIT_MAGIC, len(visits).to_bytes(4, "big")]
    for visit in visits:
        seq = visit["seq"]
        ref = ticket["stops"][str(seq)]
        binding = _json([ticket["batch"], ticket["crew"], ticket["date"], ref, visit])
        parts.extend((seq.to_bytes(4, "big"), hmac.digest(key, binding, "sha256")[:16]))
    return b"".join(parts)


def _work_fields(con, daylist, batch, issue_no, *, visits, entry_until=None):
    if core.close_info(con, batch["work_date"]):
        raise core.UserError("이미 마감한 날짜의 현장 업무는 발급할 수 없습니다.")
    stops = {}
    for stop in daylist["stops"]:
        lines = [i["line_id"] for i in stop["items"] if i["qty"] > i["prior_collected"]]
        if lines:
            req = core.one(con, "SELECT * FROM request WHERE id=?", (stop["request_id"],))
            stops[str(stop["seq"])] = {
                "rid": req["id"],
                "version": req["req_ver"],
                "basis": pc_collection.basis(con, req),
                "lines": lines,
            }
    key = _encode(os.urandom(32))
    ticket = {
        "batch": batch["id"],
        "crew": batch["crew_id"],
        "date": batch["work_date"],
        "issue": issue_no,
        "stops": stops,
        "key": key,
    }
    if entry_until:
        ticket["entry_until"] = entry_until
    iv = os.urandom(12)
    header = _ticket_header(con)
    # 예전 수거폰도 발급표는 그대로 돌려주고 첫 공개키로 반영 확인을 검증한다.
    # 대조값도 발급표의 AES-GCM 인증 범위에 넣는다. 회신 열쇠와 IV는 매번 새로 만든다.
    if header:
        header += _visit_header(con, ticket, visits)
    sealed = AESGCM(_pc_secret(con, TICKET_TYPE)).encrypt(iv, zlib.compress(_json(ticket)), TICKET_TYPE + header)
    return {"ticket": _encode(header + iv + sealed), "return_key": key}


def issue(con, body):
    if not isinstance(body, dict):
        raise core.UserError("배차 목록을 선택해 주세요.")
    return guest_list.issue(con, body.get("batch_id"), work_fields=_work_fields,
                            include_nearby=body.get("include_nearby"), include_route=body.get("include_route"),
                            previous_day=body.get("previous_day") is True)


def _open_file(con, file):
    try:
        if (
            not isinstance(file, dict)
            or set(file) != {"schema", "ticket", "iv", "ciphertext"}
            or file["schema"] != RETURN_SCHEMA
        ):
            raise ValueError("schema")
        sealed = _decode(file["ticket"])
        header = sealed[:len(ACK_MAGIC) + 65] if sealed.startswith(ACK_MAGIC) else b""
        if header and sealed.startswith(VISIT_MAGIC, len(header)):
            offset = len(header) + len(VISIT_MAGIC)
            end = offset + 4 + int.from_bytes(sealed[offset:offset + 4], "big") * VISIT_BYTES
            if end + 12 + 16 > len(sealed):
                raise ValueError("visit header")
            header = sealed[:end]
        sealed = sealed[len(header):]
        data = AESGCM(_pc_secret(con, TICKET_TYPE)).decrypt(sealed[:12], sealed[12:], TICKET_TYPE + header)
        ticket = json.loads(zlib.decompress(data))
        iv = _decode(file["iv"], 16)
        if len(iv) != 12:
            raise ValueError("nonce")
        payload = AESGCM(_decode(ticket["key"], 43)).decrypt(
            iv, _decode(file["ciphertext"]), file["ticket"].encode("ascii")
        )
        decoded = json.loads(payload)
        if not isinstance(decoded, dict) or set(decoded) != {"entries"}:
            raise ValueError("schema")
        entries = decoded["entries"]
        if not isinstance(entries, list) or not 1 <= len(entries) <= 500:
            raise ValueError("entries")
        return ticket, entries, payload
    except (InvalidTag, UnicodeError, ValueError, binascii.Error, zlib.error, RecursionError) as exc:
        raise core.UserError("이 PC에서 발급한 현장 업무의 결과 파일인지 확인해 주세요.") from exc


def _number(value, label, lower=0):
    if type(value) is not int or not lower <= value <= 9999:
        raise core.UserError(f"{label}은 {lower}~9999 사이 정수로 입력해 주세요.")
    return value


def _text(value, label, maximum, *, optional=False):
    if not isinstance(value, str) or len(value) > maximum or (not optional and not value.strip()):
        raise core.UserError(f"{label}을 {maximum}자 이내로 입력해 주세요.")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise core.UserError(f"{label}의 글자를 확인해 주세요.") from exc
    return value.strip()


def _items(con, items, *, additions=False):
    if not isinstance(items, list) or len(items) > 100 or (not additions and not items):
        raise core.UserError("현장 품목을 확인해 주세요. 한 기록에 100종까지 입력할 수 있습니다.")
    if not items:
        return [], []
    rows, descriptions = [], []
    fields = {"name", "qty", "collected"} if additions else {"name", "qty"}
    rate_fields = fields | {"fee_rate_id", "fee_version_id"}
    catalog, version = fees.fee_rows(con), fees.fee_state(con)
    for item in items:
        if not isinstance(item, dict) or set(item) not in (fields, rate_fields):
            raise core.UserError("현장 품목 형식을 확인해 주세요.")
        name = _text(item["name"], "품목명", 60)
        qty = _number(item["qty"], "현장 수량", 1)
        row = {"name": name, "qty": qty}
        price = "단가 확인 대기"
        unit = "개"
        if "fee_rate_id" in item:
            rate_id = _text(item["fee_rate_id"], "공식 품목 번호", 80)
            source = _text(item["fee_version_id"], "휴대폰 요금표 버전", 80)
            base = re.escape(version["base_version"])
            rate = catalog.get(rate_id) if re.fullmatch(base + r"(?:-r[1-9]\d*)?", source) else None
            if rate:
                row.update(name=rate["name"], fee_rate_id=rate_id)
                name = " ".join(filter(None, (rate["name"], rate["spec"])))
                unit = rate["unit_label"]
                if rate["status"] == "CONFIRMED":
                    price = f"{rate['price']:,}원 × {qty} = {rate['price'] * qty:,}원"
                if source != version["version_id"]:
                    price += f" · PC 현행 요금표 {version['version_id']} 적용"
            else:
                price += " · PC에서 공식 규격 재확인"
        description = f"{name} {qty}{unit} · {price}"
        if additions:
            collected = _number(item["collected"], "수거 수량")
            if collected > qty:
                raise core.UserError("수거 수량이 현장 확인 수량을 넘습니다.")
            row.update(confirmed_qty=qty, qty=collected)
            description = f"추가 {description} · 수거 {collected}{unit}"
        rows.append(row)
        descriptions.append(description)
    return rows, descriptions


def _collection_photos(value):
    if not isinstance(value, list) or len(value) > 2:
        raise core.UserError("수거 전·후 사진은 각각 한 장씩 첨부할 수 있습니다.")
    photos = {}
    for photo in value:
        if not isinstance(photo, dict) or set(photo) != {"phase", "jpeg"}:
            raise core.UserError("수거 사진의 종류와 파일을 확인해 주세요.")
        phase = photo["phase"]
        if phase not in ("BEFORE", "AFTER") or phase in photos:
            raise core.UserError("수거 전·후 사진의 구분을 확인해 주세요.")
        try:
            encoded = photo["jpeg"]
            if not isinstance(encoded, str) or not 0 < len(encoded) <= 320 * 1024:
                raise ValueError
            data = base64.b64decode(encoded, validate=True)
            if not data.endswith(b"\xff\xd9"):
                raise ValueError
            with Image.open(BytesIO(data), formats=["JPEG"]) as image:
                if max(image.size) > 1280:
                    raise ValueError
                image.load()
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise core.UserError("수거 사진을 읽을 수 없습니다. 휴대폰에서 사진을 다시 첨부해 주세요.") from exc
        photos[phase] = data
    return photos


def _save_photos(con, rid, crew, photos):
    for phase, jpeg in photos.items():
        con.execute(
            """INSERT INTO photo (photo_id, request_id, phase, sha256, bytes, device_id, data,
                                  recovery_status, recovered_at) VALUES (?,?,?,?,?,?,?,'RECOVERED',?)""",
            (str(uuid.uuid4()), rid, phase, hashlib.sha256(jpeg).hexdigest(), len(jpeg),
             "GUEST-WORK:" + crew, jpeg, core.now()),
        )


def _changed_fields(con, req, version):
    """발급 때의 판(version)과 지금 접수에서 다른 칸. 그 판의 기록이 없으면 None."""
    saved = core.one(con, "SELECT snapshot_json FROM request_version WHERE request_id=? AND req_ver=?", (req["id"], version))
    if not saved:
        return None
    states = json.loads(saved["snapshot_json"]), intake._snapshot(con, req["id"])
    for state in states:
        state["items"] = sorted(state["items"], key=lambda item: item["line_id"])
    before, after = states
    return {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}


def _visit_change(con, ticket, ref, req):
    """발급한 뒤 달라져 그대로 반영할 수 없는 이유와, PC 처리가 끝나 보류를 끝내도 되는지. 그대로면 None.

    같은 팀·같은 날로 다시 확정한 배차는 접수 상태와 반영된 결과가 발급 때와 같을 때만 받는다."""
    if req["pii_purged_at"]:
        return "개인정보를 파기해 수거 결과를 입력할 수 없는 접수입니다.", True
    if req["status"] == "CANCELLED":
        return "취소된 접수라 수거 결과를 입력할 수 없습니다. 실제로 수거했다면 새로 접수해 입력하세요.", True
    todo = (f"휴대폰 기록을 보고 PC 접수 상세의 [수거 처리]에 실제 수거일 {ticket['date']}로 입력하세요. "
            "입력한 뒤 이 파일을 다시 미리 보면 보류를 끝낼 수 있습니다.")
    entered = core.one(
        con,
        """SELECT 1 FROM audit_log WHERE entity_id=? AND entity='request' AND action='PC_COLLECTION' AND id>?
           AND json_extract(detail,'$.collected_on')=? LIMIT 1""",
        (req["id"], ticket["issue"], ticket["date"]),
    )
    if req["status"] == "DONE" or entered:
        return ("QR을 발급한 뒤 PC에 이 방문의 수거 결과가 먼저 들어왔습니다. 이 기록은 다시 더하지 않습니다. "
                "PC 수거 누계와 다르면 접수 상세의 [수거 처리]를 확인하세요."), True
    active = core.one(
        con,
        """SELECT b.crew_id, b.work_date FROM active_assignment a JOIN assignment_batch b ON b.id=a.batch_id
           WHERE a.request_id=? AND b.status='ACTIVE'""",
        (req["id"],),
    )
    if not active or (active["crew_id"], active["work_date"]) != (ticket["crew"], ticket["date"]):
        if req["planned_date"] != ticket["date"]:
            return f"마감 이월이나 일정 변경으로 예정일이 바뀐 접수입니다(현재 {req['planned_date'] or '미정'}). {todo}", False
        return f"다시 확정한 배차에서 빠졌거나 다른 팀으로 옮긴 접수입니다. {todo}", False
    if pc_collection.basis(con, {**req, "req_ver": ref["version"]}, ticket["batch"]) != ref["basis"]:
        return f"QR을 발급한 뒤 접수 상태나 수거 결과가 바뀌었습니다. {todo}", False
    if req["req_ver"] != ref["version"]:
        changed = _changed_fields(con, req, ref["version"])
        if changed is None or changed - SAFE_CHANGES:
            names = [label for key, label in CHANGE_LABELS.items() if key in (changed or ())]
            return f"QR을 발급한 뒤 고친 접수입니다(바뀐 내용: {', '.join(names) or '접수 내용'}). {todo}", False
    return None


def _held_visit(con, ticket, ref, req, entry, reason, may_finish):
    """담당자가 PC에 옮겨 적을 수 있도록 휴대폰에 적힌 수량을 PC의 누계와 함께 보인다."""
    qty = entry["qty"]
    confirmed = entry.get("confirmed", [None] * len(ref["lines"]))
    if not all(isinstance(values, list) and len(values) == len(ref["lines"]) for values in (qty, confirmed)):
        raise core.UserError("발급된 모든 품목의 수량을 확인해 주세요.")
    names = {row["line_id"]: row for row in core.rows(con, "SELECT line_id,name,spec FROM request_item WHERE request_id=?", (ref["rid"],))}
    live = {line["line_id"]: line for line in pc_collection.preview(con, req)["lines"]}
    detail = [req["address"] or ""]
    for key, n, count in zip(ref["lines"], qty, confirmed):
        line = live.get(key) or names.get(key) or {"name": "지금 접수에 없는 품목", "spec": ""}
        text = f"{line['name']} {line['spec'] or ''} · "
        if count is not None:
            text += f"현장 {_number(count, '현장 확인 수량')}, "
        text += f"수거 {_number(n, '수거 수량')}"
        if key in live:
            text += f" (PC 수거 누계 {live[key]['previous']})"
        detail.append(text)
    detail.extend(_items(con, entry["additions"], additions=True)[1])
    if text := _text(entry["reason"], "사유", 200, optional=True):
        detail.append(text)
    photos = _collection_photos(entry.get("photos", []))
    if photos:
        detail.append(f"수거 전 {int('BEFORE' in photos)}장 · 수거 후 {int('AFTER' in photos)}장")
        if may_finish and not req["pii_purged_at"]:
            reason += " 보류를 끝내면 사진은 이 접수에 저장합니다."

    def finish():
        if not req["pii_purged_at"]:
            _save_photos(con, req["id"], ticket["crew"], photos)
        return req["id"]

    return Held(f"{entry['seq']}번 · 접수 {req['receipt_no']}", " / ".join(detail), reason, finish if may_finish else None)


def _prepare_collection(con, ticket, entry, pc_checked):
    ref = ticket["stops"].get(str(entry["seq"]))
    req = core.one(con, "SELECT * FROM request WHERE id=?", (ref["rid"],)) if ref else None
    if type(entry["seq"]) is not int or not req:
        raise core.UserError("이번 배차에 없는 방문 순번입니다.")
    if change := _visit_change(con, ticket, ref, req):
        raise _held_visit(con, ticket, ref, req, entry, *change)
    current = pc_collection.preview(con, req)
    live = {line["line_id"]: line for line in current["lines"]}
    qty = entry["qty"]
    confirmed = entry.get("confirmed", [live[key]["remaining"] for key in ref["lines"]])
    if not all(isinstance(values, list) and len(values) == len(ref["lines"]) for values in (qty, confirmed)):
        raise core.UserError("발급된 모든 품목의 수량을 확인해 주세요.")
    items = {key: {"line_id": key, "qty": 0} for key in live}
    detail = []
    changed = False
    for key, n, count in zip(ref["lines"], qty, confirmed):
        line = live[key]
        _number(n, "수거 수량")
        _number(count, "현장 확인 수량")
        if n > count or line["previous"] + count > 9999:
            raise core.UserError("현장 확인 수량과 이번 수거 수량을 확인해 주세요.")
        items[key].update(qty=n, confirmed_qty=line["previous"] + count)
        changed |= count != line["remaining"]
        detail.append(f"{line['name']} {line['spec'] or ''} · 잔여 {line['remaining']} → 현장 {count}, 수거 {n}")
    additions, added_details = _items(con, entry["additions"], additions=True)
    reason = _text(entry["reason"], "사유", 200, optional=True)
    detail.extend(added_details)
    now_collected = sum(qty) + sum(item["qty"] for item in additions)
    phone_checked = entry.get("labels_checked") is True
    if now_collected:
        source = "휴대폰 확인" if phone_checked else "PC 담당자 확인" if pc_checked else "확인 전"
        detail.append(f"실물 배출표 {now_collected}장 · {source}")
    total = current["previous_total"] + now_collected
    remaining = sum(confirmed) + sum(item["confirmed_qty"] for item in additions) - now_collected
    outcome = "수거 완료" if total and not remaining else "부분 수거" if total else "미수거"
    if (changed or additions or outcome != "수거 완료") and not reason:
        raise core.UserError("현장 변동·부분 수거·미수거 사유를 입력해 주세요.")
    data = {
        "req_ver": req["req_ver"],
        "basis": current["basis"],
        "client_req_id": entry["id"],
        "collected_on": ticket["date"],
        "labels_checked": phone_checked or pc_checked,
        "label_confirmation_source": "PHONE" if phone_checked else "PC",
        "items": list(items.values()),
        "field_items": additions,
        "reason": reason,
    }
    if reason:
        detail.append(reason)
    photos = _collection_photos(entry.get("photos", []))
    if photos:
        detail.append(f"수거 전 {int('BEFORE' in photos)}장 · 수거 후 {int('AFTER' in photos)}장")

    def save(*, preview=False):
        record = pc_collection.save(con, req["id"], data, guest_entry=entry["id"])
        if not preview:
            _save_photos(con, req["id"], ticket["crew"], photos)
        return record["id"]

    return f"{entry['seq']}번 · {outcome}", " / ".join([req["address"] or "", *detail]), save


def _recorded_in_other_batch(con, ticket, table, where, args):
    """배차를 다시 확정하기 전후의 QR 양쪽에 적은 같은 접수·하차인지. 한 배차의 파일 두 개에 든 것은 실제 두 건으로 본다."""
    return core.one(
        con,
        f"""SELECT x.id FROM audit_log g JOIN assignment_batch b ON b.id=json_extract(g.detail,'$.batch_id')
            JOIN {table} x ON x.id=json_extract(g.detail,'$.record_id')
            WHERE g.entity='guest_work' AND g.action='APPLY' AND b.id<>? AND b.crew_id=? AND b.work_date=? AND {where} LIMIT 1""",
        (ticket["batch"], ticket["crew"], ticket["date"], *args),
    )


def _prepare(con, ticket, entry, pc_checked=False):
    if entry["kind"] == "collection":
        return _prepare_collection(con, ticket, entry, pc_checked)
    if entry["kind"] == "unload":
        site = _text(entry["site"], "반입지", 120)
        kg = entry["weight_kg"]
        if type(kg) not in (float, int) or not 0 < kg <= 1_000_000 or not math.isfinite(kg):
            raise core.UserError("하차 중량은 0보다 크고 1,000,000kg 이하로 입력해 주세요.")
        data = {"crew_id": ticket["crew"], "work_date": ticket["date"], "place": site, "weight_kg": kg}
        detail = f"{site} · {kg:g} kg"
        same = _recorded_in_other_batch(
            con, ticket, "unload_log", "x.place=? AND x.weight_kg=? AND x.void_reason IS NULL", (site, kg))
        if same:
            raise Held("하차", detail, "다시 확정하기 전후의 배차 파일에 장소와 중량이 같은 하차가 있어 하나만 반영했습니다. 같은 하차면 "
                       "보류를 끝내고, 따로 한 하차면 [일일 마감]의 하차 기록에 입력한 뒤 끝내세요.", lambda: same["id"])
        return "하차", detail, lambda: assign.add_unload(con, data)
    origin = "GUEST-WORK:" + ticket["crew"]
    check_dong, detail, save = prepare_intake(con, entry, ticket["date"], origin)
    same = _recorded_in_other_batch(
        con, ticket, "request", "x.phone=? AND x.address=? AND x.status<>'CANCELLED'",
        (core.norm_phone(entry["phone"]), entry["address"].strip()))
    if same:
        raise Held("현장 접수", detail, "다시 확정하기 전후의 배차 파일에 연락처와 주소가 같은 접수가 있어 하나만 반영했습니다. 같은 접수면 "
                   "보류를 끝내고, 다른 접수면 [접수 등록]에서 따로 등록한 뒤 끝내세요.", lambda: same["id"])
    return ("현장 접수 · 행정동 확인" if check_dong else "현장 접수"), detail, save


def prepare_intake(con, entry, work_date, origin, *, request_id=None, received_at=None, source="현장 업무 QR 결과"):
    """파일 미리보기와 PC 접수 반영에 같은 행정동·공식 요금표 판정을 사용한다."""
    name = _text(entry["name"], "신청인 이름", 60)
    phone = core.norm_phone(_text(entry["phone"], "연락처", 30))
    if not re.fullmatch(r"0[0-9]{8,10}", phone):
        raise core.UserError("현장 접수 연락처를 확인해 주세요.")
    address = _text(entry["address"], "배출 주소", 300)
    entered = _text(entry["dong"], "행정동", 20, optional=True)
    # 종전 휴대폰의 법정동·오타는 담당 동으로 확정하지 않는다. 주소 판정과 실제 반영은 같은 규칙을 쓴다.
    chosen = entered if entered and area.get_dong(con, entered) else ""
    dong = results.field_intake_dong(con, address, chosen)
    check_dong = not dong or bool(entered and not chosen)
    items, descriptions = _items(con, entry["items"])
    data = {
        "name": name,
        "phone": phone,
        "address": address,
        "dong": dong,
        "items": items,
        "planned_date": work_date,
    }
    description = " / ".join(descriptions)

    def save():
        rid = request_id or str(uuid.uuid4())
        results._field_request(con, rid, data, origin, device_ts=received_at)
        results._mark_closed(con, {rid: {}}, {rid: None}, set(), source=source)
        return rid

    detail = f"{name} · {phone} · {address} {dong} · {description}"
    if check_dong:
        detail += f" · 행정동 확인 필요 (휴대폰 입력 {entered or '없음'} · PC 판정 {dong or '미지정'})"
    return check_dong, detail, save


_FIELDS = {
    "collection": {"seq", "qty", "reason", "additions"},
    "intake": {"name", "phone", "address", "dong", "items"},
    "unload": {"site", "weight_kg"},
}


def _validate_entry(entry, ids, visits):
    if not isinstance(entry, dict) or not isinstance(entry.get("kind"), str) or entry["kind"] not in _FIELDS:
        raise core.UserError("현장 결과의 종류를 확인해 주세요.")
    kind = entry["kind"]
    fields = set(entry) - {"id", "kind"}
    if kind == "collection":
        fields.discard("confirmed")
        fields.discard("labels_checked")
        fields.discard("photos")
        if "labels_checked" in entry and type(entry["labels_checked"]) is not bool:
            raise core.UserError("실물 배출표 확인 값을 확인해 주세요.")
    if fields != _FIELDS[kind]:
        raise core.UserError("현장 결과의 입력 항목을 확인해 주세요.")
    eid = entry.get("id")
    try:
        if not isinstance(eid, str) or str(uuid.UUID(eid)) != eid or eid in ids:
            raise ValueError
    except ValueError as exc:
        raise core.UserError("현장 기록 번호가 올바르지 않거나 중복되었습니다.") from exc
    ids.add(eid)
    if kind == "collection":
        seq = entry["seq"]
        if type(seq) is not int or seq in visits:
            raise core.UserError("방문 순번이 올바르지 않거나 중복되었습니다.")
        visits.add(seq)


def _with_work_ack(con, body, ticket, entries, payload, response, *, complete):
    if not complete or body.get("request_ack") is not True:
        return response
    sealed = body["file"]["ticket"]
    data = ACK_DOMAIN + sealed.encode("ascii") + b"\0" + hashlib.sha256(payload).digest()
    signer = devices.pc_key(con, "sign")
    signature = devices.P.sign_raw(signer, data)
    fields = ["DGACK1", entries[0]["id"], str(len(entries)), _encode(signature)]
    if not _decode(sealed).startswith(ACK_MAGIC):
        # 구 배차는 발급할 때 PC 공개키를 받지 않았다. 배차 키로 연결하고 양쪽에서 PC 지문을 대조한다.
        public = devices.P.pub_raw(signer)
        binding = hmac.digest(_decode(ticket["key"]), data + public + signature, "sha256")
        fields.extend([_encode(public), _encode(binding)])
        fingerprint = hashlib.sha256(public).hexdigest()[:12].upper()
        response["ack_pc"] = "-".join(fingerprint[i:i + 4] for i in range(0, 12, 4))
    response["ack"] = ":".join(fields)
    return response


def _review_token(key, file, user, stamp, reviewed):
    proof = hmac.digest(key, _json([user, stamp, hashlib.sha256(_json(file)).hexdigest(), reviewed]), "sha256")
    return f"{stamp}.{_encode(proof)}"


def _chosen(body, key, entries, message):
    """담당자가 미리보기에서 확인 단추를 누른 기록 번호."""
    chosen = body.get(key, [])
    if (not isinstance(chosen, list) or any(not isinstance(eid, str) for eid in chosen)
            or len(chosen) != len(set(chosen)) or len(chosen) > len(entries)):
        raise core.UserError(message)
    return set(chosen)


def review(con, body, user, *, apply=False):
    if not isinstance(body, dict):
        raise core.UserError("현장 결과 파일을 선택해 주세요.")
    file = body.get("file")
    ticket, entries, payload = _open_file(con, file)
    checked = body.get("confirmed_labels", [])
    if not isinstance(checked, list) or len(checked) > len(entries) or any(not isinstance(eid, str) for eid in checked):
        raise core.UserError("실물 배출표를 확인한 수거 기록을 다시 선택해 주세요.")
    confirmed_labels = set(checked)
    if len(checked) != len(confirmed_labels):
        raise core.UserError("실물 확인한 수거 기록이 중복되었습니다.")
    finished = _chosen(body, "finished", entries, "보류를 끝낼 기록을 다시 선택해 주세요.")
    proof_key = _pc_secret(con, b"dg.guest-work-review/1")
    now = int(time.time())
    stamp = now
    if apply:
        proof = body.get("preview_token")
        if not isinstance(proof, str) or not re.fullmatch(r"[0-9]{1,12}\.[A-Za-z0-9_-]{43}", proof):
            raise core.UserError("결과 파일을 먼저 미리 보고 확인해 주세요.")
        stamp = int(proof.split(".")[0])
        if not now - REVIEW_SECONDS <= stamp <= now:
            raise core.StaleError("검토 시간이 지났습니다. 다시 미리 보세요.")
    with core.tx(con):
        batch = core.one(
            con,
            """SELECT b.*,c.name AS crew_name FROM assignment_batch b
            JOIN crew c ON c.id=b.crew_id WHERE b.id=?""",
            (ticket["batch"],),
        )
        if not batch or batch["crew_id"] != ticket["crew"] or batch["work_date"] != ticket["date"] or not core.one(
            con,
            "SELECT id FROM audit_log WHERE id=? AND entity='guest_work_list' AND entity_id=? AND action='ISSUE'",
            (ticket["issue"], ticket["batch"]),
        ):
            raise core.UserError("이 PC에 발급 기록이 없습니다. 백업에서 복원했다면 복원 전에 발급한 QR입니다. "
                                 "휴대폰 화면을 보고 PC 접수 상세의 [수거 처리]와 [접수 등록]에 직접 입력하세요.")
        closed = core.close_info(con, ticket["date"])
        ids, visits, rows, actions = set(), set(), [], []
        reviewed = [batch["crew_name"]]
        # 각 방문의 실제 배정 로직을 같은 재고에서 순서대로 시험한 뒤, 미리보기 쓰기를 모두 되돌린다.
        con.execute("SAVEPOINT guest_label_preview")
        for entry in entries:
            _validate_entry(entry, ids, visits)
            if ticket.get("entry_until") and entry["kind"] != "collection":
                raise core.UserError("전일 수거 결과 QR은 수거 결과만 입력할 수 있습니다.")
            # 감사 이력에 개인정보 원문이나 사전 대입 가능한 평문 해시를 남기지 않는다.
            try:
                digest = hmac.new(proof_key, _json([ticket["batch"], entry]), hashlib.sha256).hexdigest()
            except (ValueError, RecursionError) as exc:
                raise core.UserError("현장 결과 값이 올바르지 않습니다.") from exc
            prior = core.one(
                con,
                "SELECT action, detail FROM audit_log WHERE entity='guest_work' AND entity_id=? AND action IN ('APPLY','FINISH')",
                (entry["id"],),
            )
            if prior:
                receipt = json.loads(prior["detail"])
                if receipt["digest"] != digest:
                    raise core.UserError(
                        "같은 기록 번호로 다른 현장 결과가 제출됐습니다. 먼저 반영된 내용을 확인해 주세요."
                    )
                reviewed.append(receipt["reviewed"])
                rows.append(
                    {
                        "label": {"collection": "수거 결과", "intake": "현장 접수", "unload": "하차"}[entry["kind"]],
                        "detail": "이미 담당자가 반영한 기록입니다." if prior["action"] == "APPLY"
                        else "담당자가 PC에서 따로 처리하고 보류를 끝낸 기록입니다.",
                        "duplicate": True,
                    }
                )
                continue
            if ticket["date"] > core.today_kst():
                raise core.UserError("수거일 전인 배차입니다. 휴대폰과 PC의 날짜를 확인해 주세요.")
            core.require_current_crew(con, ticket["crew"])
            try:
                label, detail, action = _prepare(con, ticket, entry, entry["id"] in confirmed_labels)
                row = {"label": label, "detail": detail, "duplicate": False}
                if entry["kind"] == "collection":
                    action(preview=True)
            except (pc_collection.LabelsNotChecked, label_auto.InsufficientStock) as exc:
                row["held"] = str(exc)
                if isinstance(exc, pc_collection.LabelsNotChecked):
                    row["confirm_labels"] = entry["id"]
            except Held as exc:
                row = {"label": exc.label, "detail": exc.detail, "duplicate": False}
                action = exc.finish
                if action and entry["id"] in finished:
                    row["finished"] = True
                else:
                    row["held"] = exc.reason
                    if action:
                        row["can_finish"] = entry["id"]
            rows.append(row)
            # 미리 본 뒤 그날을 마감했으면 '마감 후 수정'이 되므로 다시 미리 보게 한다.
            visible = [row["label"], row["detail"], row.get("held"), row.get("finished"), bool(closed)]
            view_hash = hmac.digest(proof_key, _json(visible), "sha256").hex()
            reviewed.append(view_hash)
            if "held" not in row:
                actions.append((action, entry, digest, view_hash, "FINISH" if "finished" in row else "APPLY"))
        con.execute("ROLLBACK TO guest_label_preview")
        con.execute("RELEASE guest_label_preview")
        if confirmed_labels - {e["id"] for e in entries if e["kind"] == "collection"}:
            raise core.UserError("이 파일에 있는 수거 기록만 실물 확인할 수 있습니다.")
        held = sum("held" in row for row in rows)
        expected = _review_token(proof_key, file, user, stamp, reviewed)
        if not apply:
            privacy.record_access(con, "VIEW", ticket["batch"], len(rows), "수거팀 현장 결과 파일 미리보기")
            response = {
                "work_date": ticket["date"],
                "crew": batch["crew_name"],
                "rows": rows,
                "preview_token": expected,
            }
            if closed:
                response["closed"] = True
            return _with_work_ack(con, body, ticket, entries, payload, response, complete=not actions and not held)
        if not hmac.compare_digest(proof, expected):
            raise core.StaleError("검토한 내용 또는 담당자가 바뀌었습니다. 파일을 다시 미리 보세요.")
        for action, entry, digest, view_hash, outcome in actions:
            record_id = action()
            core.audit(
                con,
                "guest_work",
                entry["id"],
                outcome,
                {
                    "kind": entry["kind"],
                    "batch_id": ticket["batch"],
                    "record_id": record_id,
                    "digest": digest,
                    "reviewed": view_hash,
                },
            )
        ended = sum("finished" in row for row in rows)
        response = {"applied": len(actions) - ended, "duplicates": len(rows) - len(actions) - held}
        if ended:
            response["finished"] = ended
        if held:
            response["held"] = held
        return _with_work_ack(con, body, ticket, entries, payload, response, complete=not held)
