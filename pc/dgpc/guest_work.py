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


def _prepare_collection(con, ticket, entry, pc_checked):
    ref = ticket["stops"].get(str(entry["seq"]))
    if type(entry["seq"]) is not int or not ref:
        raise core.UserError("이번 배차에 없는 방문 순번입니다.")
    req = core.one(con, "SELECT * FROM request WHERE id=?", (ref["rid"],))
    active = core.one(con, "SELECT batch_id FROM active_assignment WHERE request_id=?", (ref["rid"],))
    if (
        not req
        or not active
        or active["batch_id"] != ticket["batch"]
        or req["pii_purged_at"]
        or req["status"] in ("DONE", "CANCELLED")
    ):
        raise core.StaleError("방문할 접수 상태가 바뀌었습니다. PC에서 최신 배차를 확인해 주세요.")
    current = pc_collection.preview(con, req)
    if current["basis"] != ref["basis"] or req["req_ver"] != ref["version"]:
        raise core.StaleError("발급 후 접수나 수거량이 바뀌었습니다. PC에서 최신 수거 결과를 확인해 주세요.")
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
        "req_ver": ref["version"],
        "basis": ref["basis"],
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
            for phase, jpeg in photos.items():
                con.execute(
                    """INSERT INTO photo (photo_id, request_id, phase, sha256, bytes, device_id, data,
                                          recovery_status, recovered_at) VALUES (?,?,?,?,?,?,?,'RECOVERED',?)""",
                    (str(uuid.uuid4()), req["id"], phase, hashlib.sha256(jpeg).hexdigest(), len(jpeg),
                     "GUEST-WORK:" + ticket["crew"], jpeg, core.now()),
                )
        return record["id"]

    return f"{entry['seq']}번 · {outcome}", " / ".join([req["address"] or "", *detail]), save


def _prepare(con, ticket, entry, pc_checked=False):
    if entry["kind"] == "collection":
        return _prepare_collection(con, ticket, entry, pc_checked)
    if entry["kind"] == "unload":
        site = _text(entry["site"], "반입지", 120)
        kg = entry["weight_kg"]
        if type(kg) not in (float, int) or not 0 < kg <= 1_000_000 or not math.isfinite(kg):
            raise core.UserError("하차 중량은 0보다 크고 1,000,000kg 이하로 입력해 주세요.")
        data = {"crew_id": ticket["crew"], "work_date": ticket["date"], "place": site, "weight_kg": kg}
        return "하차", f"{site} · {kg:g} kg", lambda: assign.add_unload(con, data)
    check_dong, detail, save = prepare_intake(con, entry, ticket["date"], "GUEST-WORK:" + ticket["crew"])
    return ("현장 접수 · 행정동 확인" if check_dong else "현장 접수"), detail, save


def prepare_intake(con, entry, work_date, origin, *, request_id=None, received_at=None):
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
                "SELECT detail FROM audit_log WHERE entity='guest_work' AND entity_id=? AND action='APPLY'",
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
                        "detail": "이미 담당자가 반영한 기록입니다.",
                        "duplicate": True,
                    }
                )
                continue
            if closed or batch["status"] != "ACTIVE" or ticket["date"] > core.today_kst():
                raise core.UserError("수거일 전이거나 이미 마감·재배정한 배차입니다. PC 배차 상태를 확인해 주세요.")
            core.require_current_crew(con, ticket["crew"])
            label, detail, action = _prepare(con, ticket, entry, entry["id"] in confirmed_labels)
            row = {"label": label, "detail": detail, "duplicate": False}
            if entry["kind"] == "collection":
                try:
                    action(preview=True)
                except (pc_collection.LabelsNotChecked, label_auto.InsufficientStock) as exc:
                    row["held"] = str(exc)
                    if isinstance(exc, pc_collection.LabelsNotChecked):
                        row["confirm_labels"] = entry["id"]
            rows.append(row)
            visible = [label, detail, row["held"]] if "held" in row else [label, detail]
            view_hash = hmac.digest(proof_key, _json(visible), "sha256").hex()
            reviewed.append(view_hash)
            if "held" not in row:
                actions.append((action, entry, digest, view_hash))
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
            return _with_work_ack(con, body, ticket, entries, payload, response, complete=not actions and not held)
        if not hmac.compare_digest(proof, expected):
            raise core.StaleError("검토한 내용 또는 담당자가 바뀌었습니다. 파일을 다시 미리 보세요.")
        for action, entry, digest, view_hash in actions:
            record_id = action()
            core.audit(
                con,
                "guest_work",
                entry["id"],
                "APPLY",
                {
                    "kind": entry["kind"],
                    "batch_id": ticket["batch"],
                    "record_id": record_id,
                    "digest": digest,
                    "reviewed": view_hash,
                },
            )
        response = {"applied": len(actions), "duplicates": len(rows) - len(actions) - held}
        if held:
            response["held"] = held
        return _with_work_ack(con, body, ticket, entries, payload, response, complete=not held)
