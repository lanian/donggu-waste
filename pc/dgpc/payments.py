"""수납: 납부·환불 기록과 취소(마감한 날은 사유 필수).
"""
from __future__ import annotations

import re
import uuid

from dgpc import settings as SR
from dgpc.core import UserError, _date_ok, audit, close_info, now, one, rows, today_kst, tx
from dgpc.derive import payment_status

# ------------------------------------------------------------------ 수납 (담당자 확인 기록) — 계산 금액·납부 금액·상태를 분리
PAY_METHODS = ("현장 카드", "현장 현금", "가상계좌", "무통장 입금", "스티커 구매", "기타")
LEGACY_PAY_METHODS = ("현장 납부",)  # 이전 버전 기록·시험용 (화면에는 내지 않음)
REFUND_PAY_METHODS = ("계좌 이체", "현금", "카드 취소", "기타")


def _won(v, what: str = "금액") -> int:
    """화면에서 받은 금액(숫자·'12,000'·'12000원') → 정수. 숫자가 아니면 업무 오류."""
    if isinstance(v, bool):
        raise UserError(f"{what}을 숫자로 적어 주세요.")
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not v.is_integer():
            raise UserError(f"{what}은 원 단위 정수로 적어 주세요.")
        return int(v)
    t = re.sub(r"[,\s]|원$", "", str(v or ""))
    if not re.fullmatch(r"-?\d{1,12}", t):
        raise UserError(f"{what}을 숫자로 적어 주세요.")
    return int(t)


def closed_days(con, rid: str, paid_on: str) -> list[str]:
    """예정일·납부일(지급일) 가운데 이미 마감한 날. 그날 세입은 납부일로 모으므로 예정일만 보면 마감한 날의 세입이 표시 없이 바뀐다."""
    r = one(con, "SELECT planned_date FROM request WHERE id=?", (rid,))
    return [d for d in dict.fromkeys((r and r["planned_date"], paid_on)) if d and close_info(con, d)]


def audit_closed(con, entity: str, entity_id: str, action: str, detail: dict, days: list[str]):
    """이력은 한 번 남긴다. 예정일과 납부일이 서로 다른 마감한 날이면 두 번째 날의 '마감 후 수정'에도 보이게 한 줄 더 남긴다."""
    audit(con, entity, entity_id, action, {**detail, **({"after_close": days[0]} if days else {})})
    for day in days[1:]:
        audit(con, entity, entity_id, "REVENUE_DATE", {**detail, "after_close": day})


def add_payment(con, rid: str, data: dict) -> dict:
    if not one(con, "SELECT 1 AS x FROM request WHERE id=?", (rid,)):
        raise UserError("접수를 찾을 수 없습니다.")
    paid_on = (data.get("paid_on") or today_kst()).strip() if isinstance(data.get("paid_on") or "", str) else ""
    closed = closed_days(con, rid, paid_on)
    why = (data.get("reason") or "").strip()
    if closed and not why:
        raise UserError((f"납부일 {paid_on}은(는) 이미 마감한 날입니다. 납부일이 맞으면 [마감 후 수정 사유]를 적어 주세요."
                         if closed[0] == paid_on else f"마감한 날({closed[0]})의 접수입니다. [마감 후 수정 사유]를 적어 주세요."))
    kind = data.get("kind", "PAY")
    amount = _won(data.get("amount") or 0)
    method = data.get("method") or ""
    if kind == "REFUND":  # 환불은 결재선(신청 → 다른 사람 결재 → 지급 기록)으로만
        raise UserError("환불은 [환불] 화면에서 신청·결재한 뒤 지급 기록으로 남깁니다. 여기서는 납부만 기록합니다.")
    if kind != "PAY" or amount <= 0:
        raise UserError("금액을 1원 이상으로 적어 주세요.")
    if method not in PAY_METHODS + LEGACY_PAY_METHODS + (REFUND_PAY_METHODS if kind == "REFUND" else ()):
        raise UserError("납부 방법을 골라 주세요.")
    ref = str(data.get("receipt_ref") or "").strip()[:40] or None
    if not _date_ok(paid_on):
        raise UserError("날짜 형식이 올바르지 않습니다.")
    pid = str(uuid.uuid4())
    with tx(con):
        con.execute("INSERT INTO payment (id, request_id, kind, amount, method, paid_on, note, recorded_at, receipt_ref, source) VALUES (?,?,?,?,?,?,?,?,?,'수기')",
                    (pid, rid, kind, amount, method, paid_on, (data.get("note") or "").strip()[:100], now(), ref))
        audit_closed(con, "payment", pid, kind, {"request": rid, "amount": amount, "method": method, **({"ref": ref} if ref else {}),
                                                 **({"reason": why[:200]} if why else {})}, closed)
    return payment_status(con, rid)


def void_payment(con, pid: str, reason: str) -> dict:
    if not (reason or "").strip():
        raise UserError("정정 사유를 적어 주세요.")
    with tx(con):
        p = one(con, "SELECT * FROM payment WHERE id=?", (pid,))
        if not p or p["void_reason"]:
            raise UserError("정정할 수납 기록이 없습니다.")
        con.execute("UPDATE payment SET void_reason=?, voided_at=? WHERE id=?", (reason.strip(), now(), pid))
        audit_closed(con, "payment", pid, "VOID", {"request": p["request_id"], "reason": reason.strip()}, closed_days(con, p["request_id"], p["paid_on"]))
        if p["kind"] == "REFUND":
            # 지급 정정과 환불 결재 건의 해소가 함께 반영되어야 한다. 지급·결재 원본과 연결은 보존한다.
            for case in rows(con, "SELECT id FROM refund_case WHERE request_id=? AND payment_id=? AND status='PAID'", (p["request_id"], pid)):
                con.execute("UPDATE refund_case SET status='VOID', void_reason=? WHERE id=?", (reason.strip()[:200], case["id"]))
                audit(con, "refund", case["id"], "VOID", {"request": p["request_id"], "payment": pid, "reason": reason.strip()[:200]})
    return payment_status(con, p["request_id"])


@SR.contribute("pay_methods")
def _settings_part(con) -> dict:
    return {"pay_methods": list(PAY_METHODS), "refund_methods": list(REFUND_PAY_METHODS)}
