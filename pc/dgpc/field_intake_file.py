"""배차를 받지 않은 휴대폰의 암호화 현장 접수 파일(.dgintake)."""
import datetime as dt
import hmac
import json
import re
import time
import zlib

from dgpc import core, guest_work, privacy, results, store


FORMAT = "dg.field-intake/1"
MAX_BYTES = 2 * 1024 * 1024
ORIGIN = "FIELD-INTAKE-FILE"


def open_file(raw, password):
    if len(raw) > MAX_BYTES:
        raise core.UserError("현장 접수 파일은 2MB까지 가져올 수 있습니다.")
    if not password or len(password.encode("utf-8")) > 512:
        raise core.UserError("휴대폰에서 정한 파일 비밀번호를 입력해 주세요.")
    compressed = results.decrypt_phone_file(raw, password, "휴대폰 현장 접수(.dgintake)")
    try:
        inflater = zlib.decompressobj(-15)
        plain = inflater.decompress(compressed, MAX_BYTES + 1)
        if len(plain) > MAX_BYTES or not inflater.eof or inflater.unused_data:
            raise ValueError
        data = json.loads(plain.decode("utf-8"))
    except (UnicodeError, ValueError, zlib.error, RecursionError) as exc:
        raise core.UserError("현장 접수 파일의 내용을 읽을 수 없습니다. 휴대폰에서 파일을 다시 저장해 주세요.") from exc
    if not isinstance(data, dict) or set(data) != {"format", "work_date", "entries"} or data["format"] != FORMAT:
        raise core.UserError("휴대폰에서 내보낸 현장 접수 파일(.dgintake)을 선택해 주세요.")
    if not core._date_ok(data["work_date"]):
        raise core.UserError("현장 접수의 업무일을 확인해 주세요.")
    entries = data["entries"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 500:
        raise core.UserError("한 파일에는 현장 접수 1~500건을 담을 수 있습니다.")
    ids = set()
    for row in entries:
        if not isinstance(row, dict) or row.get("kind") != "intake":
            raise core.UserError("현장 접수 파일에는 접수 기록만 담을 수 있습니다.")
        guest_work._validate_entry({k: v for k, v in row.items() if k != "received_at"}, ids, set())
        stamp = row.get("received_at")
        if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z", stamp):
            raise core.UserError("휴대폰의 현장 접수 시각을 확인해 주세요.")
        try:
            received = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError as exc:
            raise core.UserError("휴대폰의 현장 접수 시각을 확인해 주세요.") from exc
        if received > dt.datetime.now(dt.timezone.utc):
            raise core.UserError("현장 접수 시각이 PC의 현재 시각보다 늦습니다. 휴대폰과 PC의 시각을 확인해 주세요.")
        if received.astimezone(core.KST).date().isoformat() != data["work_date"]:
            raise core.UserError("업무일과 현장 접수 시각의 한국 날짜가 다릅니다. 휴대폰에서 해당 날짜의 파일을 다시 저장해 주세요.")
    return data


def review(con, data, user, *, apply=False, token=None):
    key = guest_work._pc_secret(con, b"dg.field-intake-file/1")
    date = data["work_date"]
    now = int(time.time())
    stamp = now
    if apply:
        if not isinstance(token, str) or not re.fullmatch(r"[0-9]{1,12}\.[A-Za-z0-9_-]{43}", token):
            raise core.UserError("현장 접수 파일을 먼저 미리 보고 확인해 주세요.")
        stamp = int(token.split(".")[0])
        if not now - guest_work.REVIEW_SECONDS <= stamp <= now:
            raise core.StaleError("미리보기 시간이 지났습니다. 파일을 다시 미리 보세요.")
    with core.tx(con):
        rows, reviewed, actions = [], [], []
        for entry in data["entries"]:
            try:
                digest = hmac.digest(key, guest_work._json([date, entry]), "sha256").hex()
            except (ValueError, RecursionError) as exc:
                raise core.UserError("현장 접수의 값을 확인해 주세요.") from exc
            rid = entry["id"]
            if store.restored_purge(con, rid):
                raise core.UserError("이미 개인정보를 파기한 접수입니다.")
            prior = core.one(con, "SELECT detail FROM audit_log WHERE entity='field_intake_file' AND entity_id=? AND action='APPLY'", (rid,))
            check_dong = False
            if prior:
                receipt = json.loads(prior["detail"])
                if not hmac.compare_digest(digest, receipt["digest"]):
                    raise core.StaleError("같은 접수 번호로 다른 내용이 제출됐습니다. PC에 먼저 반영한 접수를 확인해 주세요.")
                view_hash = receipt["reviewed"]
                detail = "이미 PC에 반영한 접수입니다."
            else:
                if core.one(con, "SELECT id FROM request WHERE id=?", (rid,)):
                    raise core.StaleError("같은 번호의 다른 접수가 PC에 있습니다. 원본 접수를 확인해 주세요.")
                check_dong, detail, save = guest_work.prepare_intake(
                    con, entry, date, ORIGIN, request_id=rid, received_at=entry["received_at"], source="현장 접수 파일"
                )
                view_hash = hmac.digest(key, detail.encode(), "sha256").hex()
                actions.append((rid, save, digest, view_hash))
            rows.append({"received_at": entry["received_at"], "detail": detail, "duplicate": bool(prior),
                         "check_dong": check_dong})
            reviewed.append(view_hash)
        expected = guest_work._review_token(key, data, user, stamp, reviewed)
        counts = {"new": len(actions), "already": len(rows) - len(actions), "work_date": date}
        if not apply:
            privacy.record_access(con, "VIEW", "", len(rows), "배차 없는 현장 접수 파일 미리보기")
            return {**counts, "rows": rows, "preview_token": expected}
        if not hmac.compare_digest(token, expected):
            raise core.StaleError("파일, 담당자 또는 PC 요금표가 바뀌었습니다. 파일을 다시 미리 보세요.")
        for rid, save, digest, view_hash in actions:
            save()
            core.audit(con, "field_intake_file", rid, "APPLY", {"digest": digest, "reviewed": view_hash})
        return {**counts, "added": len(actions)}
