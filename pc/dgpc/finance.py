"""수수료 감면·부과번호·세입 일계표/월계표·대사(세외수입 납부 자료 맞추기)·환불 절차.

- 감면 사유·감면율은 설정의 목록(기본값은 '조례 확인 필요' 표시가 붙은 예시). 접수마다 사유·감면율·증빙 확인 방법·확인자만 남기고
  주민등록번호·수급자 증명번호 같은 식별번호는 저장하지 않는다.
- 금액: 계산 금액(현장 확인 수량 × 단가) → 감면액(계산 금액 × 감면율, 원 미만 버림) → 부과 금액. 수납 상태·통계·CSV는 부과 금액으로 비교한다.
- 부과번호: 연도-동코드-일련번호(service/store). 세외수입 시스템 연계 형식은 기관 확인이 필요하다.
- 환불: 신청(접수 담당자·관리자) → 결재(팀장·관리자, 신청자가 아닌 사람) → 지급 기록(지급일·방법, 계좌번호는 저장하지 않고 '계좌 확인함'과 끝 4자리만).
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import uuid

from dgpc import core as C, derive as D, geo, payments as PAY, peer_numbers, settings as SR
from dgpc.derive import fee_summary  # noqa: F401 — 감면 계산(순수)은 derive 로 옮김. FN.fee_summary 이름은 그대로

DEFAULT_REDUCTIONS = [
    {"code": "BASIC", "label": "기초생활수급자", "rate": 100, "note": "조례 확인 필요", "active": True},
    {"code": "NEAR_POOR", "label": "차상위계층", "rate": 50, "note": "조례 확인 필요", "active": True},
    {"code": "DISABLED", "label": "장애인", "rate": 50, "note": "조례 확인 필요", "active": True},
    {"code": "MERIT", "label": "국가유공자", "rate": 50, "note": "조례 확인 필요", "active": True},
]
PROOF_METHODS = ("서류 확인", "행정정보 공동이용", "기타")
REFUND_METHODS = ("계좌 이체", "현금", "카드 취소", "기타")
REFUND_STATUS = {"DRAFT": "자동 생성(신청 전)", "REQUESTED": "결재 대기", "APPROVED": "결재 완료(지급 전)", "REJECTED": "반려", "PAID": "지급 완료", "VOID": "해소·취소"}
REFUND_CAUSE = {"CANCELLED": "납부 뒤 취소", "OVERPAID": "과납", "PARTIAL": "일부 수거 차액", "MANUAL": "기타(직접 신청)"}
RECON_LABEL = {"MATCH": "일치", "AMOUNT_DIFF": "금액 다름", "UNMATCHED": "부과번호 없음", "DUPLICATE": "파일 안 중복", "ALREADY": "이미 반영",
               "AMOUNT_PENDING": "금액 미확정", "CANCELLED": "취소된 접수", "BAD": "형식 오류"}


# ------------------------------------------------------------------ 감면
def reductions(con) -> list[dict]:
    return C.get_setting(con, "reductions") or [dict(x) for x in DEFAULT_REDUCTIONS]


@SR.contribute("reductions")
def _settings_part(con) -> dict:
    return {"reductions": reductions(con), "reduction_proofs": list(PROOF_METHODS)}


def save_reductions(con, items: list[dict]):
    """감면 사유 목록 저장(호출하는 쪽이 트랜잭션). 이미 쓰인 코드는 지우지 말고 '사용 안 함'으로 둔다."""
    out, seen = [], set()
    for x in items or []:
        label = (x.get("label") or "").strip()[:30]
        if not label:
            continue
        code = (x.get("code") or "").strip().upper() or re.sub(r"[^A-Z0-9]", "", label.upper()) or f"R{len(out) + 1}"
        if not re.fullmatch(r"[A-Z0-9_]{1,20}", code):
            raise C.UserError("감면 코드는 영문 대문자·숫자 20자 이내로 적어 주세요.")
        if code in seen:
            raise C.UserError(f"같은 감면 코드가 두 번 있습니다({code}).")
        try:
            rate = int(x.get("rate"))
        except (TypeError, ValueError):
            raise C.UserError(f"{label}: 감면율을 숫자(%)로 적어 주세요.")
        if not 1 <= rate <= 100:
            raise C.UserError(f"{label}: 감면율은 1~100% 사이입니다.")
        seen.add(code)
        out.append({"code": code, "label": label, "rate": rate, "note": (x.get("note") or "").strip()[:60], "active": bool(x.get("active", True))})
    C.set_setting(con, "reductions", out)
    return out


def _check_reduction(con, code: str, proof: str, checker: str) -> dict:
    item = next((x for x in reductions(con) if x["code"] == code), None)
    if not item:
        raise C.UserError("감면 사유를 골라 주세요.")
    if not item.get("active", True):
        raise C.UserError("사용하지 않는 감면 사유입니다.")
    if proof not in PROOF_METHODS:
        raise C.UserError("증빙 확인 방법을 골라 주세요 (" + ", ".join(PROOF_METHODS) + ").")
    if not (checker or "").strip():
        raise C.UserError("증빙을 확인한 사람(확인자)을 적어 주세요.")
    if re.search(r"\d{6}\s*-?\s*\d{7}", checker):
        raise C.UserError("주민등록번호 같은 식별번호는 적지 마세요.")
    return item


def apply_reduction_fields(con, data: dict) -> dict | None:
    """접수 등록 자료의 감면 칸 → 저장할 값(없으면 None)."""
    code = (data.get("reduction_code") or "").strip()
    if not code:
        return None
    item = _check_reduction(con, code, data.get("reduction_proof") or "", data.get("reduction_checker") or "")
    return {"reduction_code": code, "reduction_rate": item["rate"], "reduction_label": item["label"], "reduction_proof": data.get("reduction_proof"),
            "reduction_checker": (data.get("reduction_checker") or "").strip()[:30], "reduction_at": C.now(),
            # 끝수 단위는 감면을 적용·바꿀 때의 설정값을 접수에 남긴다(나중에 설정을 바꿔도 이 접수의 부과 금액은 그대로)
            "reduction_round_unit": D.reduction_round_unit(con)}


def set_reduction(con, rid: str, data: dict) -> dict:
    r = C.one(con, "SELECT * FROM request WHERE id=?", (rid,))
    if not r:
        raise C.UserError("접수를 찾을 수 없습니다.")
    flag = C._after_close(con, rid)
    why = (data.get("reason") or "").strip()
    if flag and not why:
        raise C.UserError(f"마감한 날({flag['after_close']})의 접수입니다. 감면 변경 사유를 적어 주세요.")
    vals = apply_reduction_fields(con, data)
    if not vals and not r["reduction_code"]:
        raise C.UserError("감면 사유를 골라 주세요.")
    with C.tx(con):
        if data.get("req_ver") not in (None, ""):  # 화면이 연 버전과 같을 때만(다르면 409)
            C.check_req_ver(con, rid, data.get("req_ver"))
        if vals:
            con.execute("""UPDATE request SET reduction_code=?, reduction_rate=?, reduction_label=?, reduction_proof=?, reduction_checker=?, reduction_at=?,
                reduction_round_unit=? WHERE id=?""",
                        (*vals.values(), rid))
        else:
            con.execute("UPDATE request SET reduction_code=NULL, reduction_rate=NULL, reduction_label=NULL, reduction_proof=NULL, reduction_checker=NULL, reduction_at=?, reduction_round_unit=NULL WHERE id=?",
                        (C.now(), rid))
        con.execute("UPDATE request SET updated_at=? WHERE id=?", (C.now(), rid))  # 목록 전송 뒤 바뀌면 '재전송 필요'
        C.audit(con, "request", rid, "REDUCTION" if vals else "REDUCTION_CLEAR",
                {**({"code": vals["reduction_code"], "rate": vals["reduction_rate"], "proof": vals["reduction_proof"], "checker": vals["reduction_checker"],
                     "round_unit": vals["reduction_round_unit"]} if vals else {}),
                 **({"reason": why[:200]} if why else {}), **flag})
    return D.payment_status(con, rid)


# ------------------------------------------------------------------ 세입 일계표·월계표
def _period(d: str, unit: str) -> str:
    return d[:7] if unit == "month" else d


def revenue(con, start: str, end: str, unit: str = "day") -> dict:
    for d in (start, end):
        if not re.fullmatch(r"\d{4}-\d\d-\d\d", d or ""):
            raise C.UserError("기간을 날짜로 골라 주세요.")
    if start > end:
        raise C.UserError("시작일이 끝일보다 늦습니다.")
    unit = "month" if unit == "month" else "day"
    pays = C.rows(con, """SELECT p.*, r.dong, r.levy_no, r.receipt_no FROM payment p JOIN request r ON r.id=p.request_id
        WHERE p.void_reason IS NULL AND p.paid_on BETWEEN ? AND ? ORDER BY p.paid_on, p.recorded_at""", (start, end))
    by_method: dict[tuple, dict] = {}
    by_dong: dict[tuple, dict] = {}
    tot = {"pay_n": 0, "pay": 0, "refund_n": 0, "refund": 0}
    def add(dct, key, base, p):
        x = dct.setdefault(key, {**base, "pay_n": 0, "pay": 0, "refund_n": 0, "refund": 0})
        if p["kind"] == "PAY":
            x["pay_n"] += 1; x["pay"] += p["amount"]
        else:
            x["refund_n"] += 1; x["refund"] += p["amount"]
        x["net"] = x["pay"] - x["refund"]
    for p in pays:
        per = _period(p["paid_on"], unit)
        add(by_method, (per, p["method"]), {"period": per, "method": p["method"]}, p)
        add(by_dong, (per, p["dong"] or ""), {"period": per, "dong": p["dong"] or ""}, p)
        if p["kind"] == "PAY":
            tot["pay_n"] += 1; tot["pay"] += p["amount"]
        else:
            tot["refund_n"] += 1; tot["refund"] += p["amount"]
    tot["net"] = tot["pay"] - tot["refund"]
    methods: dict[str, dict] = {}
    for x in by_method.values():
        m = methods.setdefault(x["method"], {"method": x["method"], "pay_n": 0, "pay": 0, "refund_n": 0, "refund": 0})
        for k in ("pay_n", "pay", "refund_n", "refund"):
            m[k] += x[k]
        m["net"] = m["pay"] - m["refund"]
    return {"start": start, "end": end, "unit": unit, "by_method": sorted(by_method.values(), key=lambda x: (x["period"], x["method"])),
            "by_dong": sorted(by_dong.values(), key=lambda x: (x["period"], x["dong"] == "", x["dong"])),
            "methods": sorted(methods.values(), key=lambda x: -x["pay"]), "totals": tot, "count": len(pays)}


def revenue_csv(con, start: str, end: str, unit: str = "day", kind: str = "method") -> bytes:
    """세외수입 담당자용 CSV(엑셀 BOM). 이름·연락처·주소 없음."""
    buf = io.StringIO()
    w = C.safe_csv_writer(buf)
    per = "월" if unit == "month" else "납부일"
    if kind == "detail":
        w.writerow(["납부일", "부과번호", "접수번호", "행정동", "구분", "납부 방법", "금액(원)", "영수번호·거래번호", "기록 출처", "기록 시각"])
        for p in C.rows(con, """SELECT p.*, r.dong, r.levy_no, r.receipt_no FROM payment p JOIN request r ON r.id=p.request_id
                WHERE p.void_reason IS NULL AND p.paid_on BETWEEN ? AND ? ORDER BY p.paid_on, r.levy_no""", (start, end)):
            w.writerow([p["paid_on"], p["levy_no"] or "", p["receipt_no"], p["dong"] or "", "납부" if p["kind"] == "PAY" else "환불", p["method"],
                        p["amount"] if p["kind"] == "PAY" else -p["amount"], p["receipt_ref"] or "", p["source"] or "수기", p["recorded_at"]])
    else:
        rep = revenue(con, start, end, unit)
        key = "dong" if kind == "dong" else "method"
        w.writerow([per, "행정동" if key == "dong" else "납부 방법", "납부 건수", "납부액(원)", "환불 건수", "환불액(원)", "순수입(원)"])
        for x in rep["by_dong" if key == "dong" else "by_method"]:
            w.writerow([x["period"], (x[key] or "(동 미지정)") if key == "dong" else x[key], x["pay_n"], x["pay"], x["refund_n"], x["refund"], x["net"]])
        t = rep["totals"]
        w.writerow(["합계", "", t["pay_n"], t["pay"], t["refund_n"], t["refund"], t["net"]])
    with C.tx(con):
        C.audit(con, "report", "revenue", "EXPORT", {"start": start, "end": end, "unit": unit, "kind": kind})
    return ("﻿" + buf.getvalue()).encode("utf-8")


# ------------------------------------------------------------------ 대사 (세외수입 납부 자료 CSV: 부과번호 또는 PC 접수번호, 금액, 납부일)
RECON_EXCEPTION_KINDS = frozenset(('AMOUNT_DIFF', 'UNMATCHED', 'CANCELLED', 'AMOUNT_PENDING', 'DUPLICATE', 'BAD'))
RECON_REVIEW_STATUS = {'OPEN': '미해결', 'IN_REVIEW': '검토 중', 'RESOLVED': '해결 완료'}
RECON_REVIEW_BASIS = {
    'LEVY_CHECKED': '부과·고지 자료 대조',
    'LEDGER_CHECKED': '수납 원장 대조',
    'CANCELLATION_CHECKED': '접수 취소 기록 확인',
    'REFUND_CHECKED': '환불 결재 이력 확인',
    'CORRECTION_CHECKED': '정정 자료 확인',
    'DUPLICATE_CHECKED': '중복 자료 확인',
    'PAYMENT_RECHECK': '납부 자료 재확인 필요',
}


def recon_template() -> bytes:
    buf = io.StringIO()
    w = C.safe_csv_writer(buf)
    w.writerow(["부과번호", "금액", "납부일", "영수번호", "납부방법", "PC 접수번호"])
    w.writerow(["2026-00-00001", "12000", "2026-11-03", "가상-0001", "가상계좌", ""])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def _recon_method(method: str) -> str:
    """대사 파일의 납부방법 → 수납 기록의 방법. 빈 칸은 세외수입 기본인 가상계좌, 목록에 없는 글은 '기타'
    (가상계좌로 바꿔 적으면 방법별 세입 합계가 틀어진다. 원래 글은 수납 메모에 남긴다)."""
    if not method:
        return "가상계좌"
    return method if method in PAY.PAY_METHODS else "기타"


def _recon_request(con, levy: str, receipt: str):
    select = "SELECT id, receipt_no, levy_no, dong, status FROM request WHERE "

    def matches(row):
        printed = row["receipt_no"]
        return printed == receipt or (printed.startswith(receipt + "-M") and
                                      printed == peer_numbers.mobile_receipt(receipt, row["id"]))

    if levy:
        row = C.one(con, select + "levy_no=?", (levy,))
        if receipt:
            return row if row and matches(row) else None, "부과번호와 PC 접수번호가 같은 접수에 연결되지 않음"
        return row, "PC에 없는 부과번호"
    # 구형 휴대폰 출력물에 발행처가 없다. 같은 짧은 번호를 쓰는 원본이 여럿이면 어느 쪽에도 납부하지 않는다.
    candidates = C.rows(con, select + "receipt_no=? OR (receipt_no>=? AND receipt_no<?)",
                        (receipt, receipt + "-M", receipt + "-N"))
    found = [r for r in candidates if matches(r)]
    if len(found) > 1:
        return None, "같은 접수번호가 여러 건입니다. 부과번호 또는 PC 접수번호 전체를 확인하세요."
    return (found[0] if found else None), "PC에 없는 접수번호"


def parse_recon(con, raw: bytes) -> dict:
    text = geo.decode(raw)
    reader = csv.reader(io.StringIO(text))
    rd = []
    line = 1
    for row in reader:
        if any(c.strip() for c in row):
            rd.append((line, row))
        line = reader.line_num + 1
    if not rd:
        raise C.UserError("빈 파일입니다.")
    head = [c.strip().replace(" ", "") for c in rd[0][1]]
    def col(*names):
        return next((head.index(n) for n in names if n in head), None)
    ci = {"levy": col("부과번호", "고지번호"), "receipt": col("PC접수번호"),
          "amount": col("금액", "납부금액", "수납금액"), "date": col("납부일", "수납일", "납부일자"),
          "ref": col("영수번호", "거래번호", "수납번호"), "method": col("납부방법", "수납방법")}
    if (ci["levy"] is None and ci["receipt"] is None) or ci["amount"] is None or ci["date"] is None:
        raise C.UserError("머리줄에 부과번호 또는 PC 접수번호와 금액, 납부일 열이 있어야 합니다. [서식 내려받기]를 참고하세요.")
    if head.count("PC접수번호") > 1:
        raise C.UserError("PC 접수번호 열을 하나만 넣어 주세요.")
    if len(rd) > 5001:
        raise C.UserError("한 번에 5,000행까지 넣을 수 있습니다.")
    get = lambda r, k: (r[ci[k]].strip() if ci[k] is not None and ci[k] < len(r) else "")
    out, seen = [], {}
    for n, r in rd[1:]:
        levy, receipt = get(r, "levy"), get(r, "receipt")
        ref, method = get(r, "ref")[:40], get(r, "method")[:20]
        date = get(r, "date").replace(".", "-").replace("/", "-")
        if re.fullmatch(r"\d{8}", date):
            date = f"{date[:4]}-{date[4:6]}-{date[6:]}"
        try:
            amount = int(re.sub(r"[,\s]|원$", "", get(r, "amount")))  # '15,000원'·'15 000'도 받는다
        except ValueError:
            amount = None
        row = {"line": n, "levy_no": levy, "amount": amount, "paid_on": date, "ref": ref, "method": method}
        if receipt:
            row["input_receipt_no"] = receipt
        if not (levy or receipt) or amount is None or not 0 < amount < 2**63 or not C._date_ok(date):
            row.update(status="BAD", note="접수 식별 번호·금액·납부일 형식 확인")
            out.append(row); continue
        q, missing = _recon_request(con, levy, receipt)
        if not q:
            row.update(status="UNMATCHED", note=missing)
            out.append(row); continue
        row.update(request_id=q["id"], receipt_no=q["receipt_no"], levy_no=q["levy_no"] or "", dong=q["dong"])
        if q["id"] in seen:
            row.update(status="DUPLICATE", note=f"파일 {seen[q['id']]}행과 같은 접수")
            out.append(row); continue
        seen[q["id"]] = n
        dup = C.one(con, """SELECT 1 AS x FROM payment WHERE request_id=? AND void_reason IS NULL AND kind='PAY' AND source='대사'
            AND ((receipt_ref IS NOT NULL AND receipt_ref!='' AND receipt_ref=?)
                 OR (amount=? AND paid_on=? AND (?='' OR receipt_ref IS NULL OR receipt_ref='')))""", (q["id"], ref, amount, date, ref))
        # 영수번호가 서로 다르면 금액·날짜가 같아도 다른 납부로 본다(같은 날 같은 금액을 두 번 낸 경우)
        ps = D.payment_status(con, q["id"])
        row.update(levied=ps["levied"], paid=ps["paid"])
        if dup:
            row.update(status="ALREADY", note="같은 납부를 이미 반영함")
        elif q["status"] == "CANCELLED":
            row.update(status="CANCELLED", note="취소된 접수의 납부 → 환불 검토")
        elif ps["levied"] is None:
            row.update(status="AMOUNT_PENDING", note="부과 금액 미확정(금액 확인 대기 품목)")
        elif ps["levied"] - ps["paid"] == amount:
            row.update(status="MATCH", note=f"납부방법 '{method}'은(는) 목록에 없어 '기타'로 기록" if _recon_method(method) == "기타" else "")
        else:
            row.update(status="AMOUNT_DIFF", note=f"남은 부과 금액 {ps['levied'] - ps['paid']:,}원 ≠ 납부 {amount:,}원")
        out.append(row)
    counts: dict[str, int] = {}
    for x in out:
        counts[x["status"]] = counts.get(x["status"], 0) + 1
    return {"rows": out, "counts": counts, "total": len(out),
            "exception_count": sum(counts.get(kind, 0) for kind in RECON_EXCEPTION_KINDS)}


def _record_recon_exception(con, iid, row):
    # 확인된 형식의 정산 필드만 남긴다. 원본 셀·영수번호·납부방법·설명은 미리보기 자료다.
    levy = row['levy_no']
    amount = row['amount']
    date = row['paid_on']
    con.execute("""INSERT INTO recon_exception (id, import_id, file_line, kind, levy_no, amount, paid_on, request_id, levied, paid)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (str(uuid.uuid4()), iid, row['line'], row['status'],
                 levy if peer_numbers.valid_levy_no(levy) else None,
                 amount if amount is not None and 0 < amount < 2**63 else None,
                 date if C._date_ok(date) else None, row.get('request_id'), row.get('levied'), row.get('paid')))


def _recon_preview_token(sha: str, result: dict) -> str:
    plan = json.dumps(result['rows'], ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256((sha + plan).encode('utf-8')).hexdigest()


def import_recon(con, raw: bytes, preview: bool = True, *, preview_token: str = '') -> dict:
    """확정할 때 파일·일치 납부·불일치 검토 건을 한 트랜잭션에 기록한다."""
    sha = hashlib.sha256(raw).hexdigest()
    prior = "SELECT id, at, matched, exception_count FROM recon_import WHERE sha256=?"
    if preview:
        res = parse_recon(con, raw)
        return {**res, "already_imported": C.one(con, prior, (sha,)), "preview_token": _recon_preview_token(sha, res)}
    with C.tx(con):
        prev = C.one(con, prior, (sha,))
        if prev:
            raise C.UserError(f"이미 반영한 파일입니다({C._kst_date(prev['at'])}, {prev['matched']}건).")
        res = parse_recon(con, raw)
        if preview_token and preview_token != _recon_preview_token(sha, res):
            raise C.StaleError('미리보기 이후 대사 판정이 바뀌었습니다. 미리보기를 다시 실행해 주세요.')
        matched = [x for x in res["rows"] if x["status"] == "MATCH"]
        iid = str(uuid.uuid4())
        con.execute("""INSERT INTO recon_import (id, sha256, at, actor, rows, matched, summary_json, exception_count)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (iid, sha, C.now(), C.ACTOR.get(), res["total"], len(matched),
                     json.dumps(res["counts"], ensure_ascii=False), res["exception_count"]))
        for row in res["rows"]:
            if row["status"] in RECON_EXCEPTION_KINDS:
                _record_recon_exception(con, iid, row)
        for x in matched:
            pid = str(uuid.uuid4())
            method = _recon_method(x["method"])
            note = f"대사 파일의 납부방법: {x['method']}" if method != x["method"] and x["method"] else ""
            con.execute("""INSERT INTO payment (id, request_id, kind, amount, method, paid_on, note, recorded_at, receipt_ref, source)
                VALUES (?,?,?,?,?,?,?,?,?,'대사')""", (pid, x["request_id"], "PAY", x["amount"], method, x["paid_on"], note, C.now(), x["ref"] or None))
            C.audit(con, "payment", pid, "PAY", {"request": x["request_id"], "amount": x["amount"], "method": method, "source": "대사",
                                                 **C._after_close(con, x["request_id"])})
        C.audit(con, "revenue", iid, "RECON", {"rows": res["total"], "matched": len(matched), **res["counts"]})
    return {**res, "recorded": len(matched), "import_id": iid, "already_imported": None}


def recon_history(con) -> list[dict]:
    out = C.rows(con, "SELECT id, at, actor, rows, matched, summary_json, exception_count FROM recon_import ORDER BY at DESC, rowid DESC LIMIT 50")
    for r in out:
        r["counts"] = json.loads(r.pop("summary_json"))
    return out


_RECON_EXCEPTION_SELECT = """SELECT e.id, e.import_id, e.file_line, e.kind, e.levy_no, e.amount, e.paid_on,
    e.request_id, e.levied, e.paid, e.status, e.basis, e.version, i.at AS import_at, q.receipt_no FROM recon_exception e
    JOIN recon_import i ON i.id=e.import_id LEFT JOIN request q ON q.id=e.request_id"""
_RECON_PAGE_SIZE = 50


def recon_exceptions(con, import_id: str = '', status: str = 'pending', page: str = '1') -> dict:
    if status not in ('pending', 'all', *RECON_REVIEW_STATUS) or not re.fullmatch(r'[1-9][0-9]{0,7}', page):
        raise C.UserError('조회할 상태와 쪽 번호를 확인해 주세요.')
    clauses, args = [], []
    if import_id:
        clauses.append('e.import_id=?')
        args.append(import_id)
    if status == 'pending':
        clauses.append("e.status IN ('OPEN','IN_REVIEW')")
    elif status != 'all':
        clauses.append('e.status=?')
        args.append(status)
    where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
    total = C.one(con, 'SELECT COUNT(*) AS n FROM recon_exception e' + where, args)['n']
    pages = max(1, (total + _RECON_PAGE_SIZE - 1) // _RECON_PAGE_SIZE)
    current = min(int(page), pages)
    rows = C.rows(con, _RECON_EXCEPTION_SELECT + where + ' ORDER BY i.at DESC, i.rowid DESC, e.file_line LIMIT ? OFFSET ?',
                  (*args, _RECON_PAGE_SIZE, (current - 1) * _RECON_PAGE_SIZE))
    return {'rows': rows, 'total': total, 'page': current, 'pages': pages, 'statuses': RECON_REVIEW_STATUS}


def recon_exception(con, case_id: str) -> dict:
    case = C.one(con, _RECON_EXCEPTION_SELECT + ' WHERE e.id=?', (case_id,))
    if not case:
        raise C.UserError('대사 불일치 건을 찾을 수 없습니다.')
    history = C.rows(con, """SELECT at, actor, detail FROM audit_log
        WHERE entity='recon_exception' AND entity_id=? AND action='REVIEW' ORDER BY id DESC""", (case_id,))
    for event in history:
        event.update(json.loads(event.pop('detail')))
    return {'case': case, 'history': history, 'statuses': RECON_REVIEW_STATUS, 'bases': RECON_REVIEW_BASIS}


def review_recon_exception(con, case_id: str, data: dict) -> dict:
    if not isinstance(data, dict):
        raise C.UserError('처리 상태와 근거를 골라 주세요.')
    status, basis, version = data.get('status'), data.get('basis'), data.get('version')
    if (not isinstance(status, str) or status not in RECON_REVIEW_STATUS
            or not isinstance(basis, str) or basis not in RECON_REVIEW_BASIS or type(version) is not int or version < 1):
        raise C.UserError('처리 상태와 근거를 골라 주세요.')
    with C.tx(con):
        case = C.one(con, 'SELECT status, basis, version FROM recon_exception WHERE id=?', (case_id,))
        if not case:
            raise C.UserError('대사 불일치 건을 찾을 수 없습니다.')
        same = case['status'] == status and case['basis'] == basis
        if same and version in (case['version'], case['version'] - 1):
            return {'version': case['version']}
        if version != case['version']:
            raise C.StaleError('불일치 건의 처리 상태가 바뀌었습니다. 다시 열어 확인해 주세요.')
        con.execute('UPDATE recon_exception SET status=?, basis=?, version=version+1 WHERE id=?', (status, basis, case_id))
        C.audit(con, 'recon_exception', case_id, 'REVIEW', {'from': case['status'], 'to': status, 'basis': basis})
        return {'version': version + 1}


# ------------------------------------------------------------------ 환불
def _partial_quotes(con, rid=None) -> dict:
    """실제 수거 금액을 기준으로 신청·결재·지급과 목록에 같은 차액을 적용한다."""
    sql = """SELECT id, receipt_no, levy_no, dong, status, reduction_code, reduction_label, reduction_rate,
        reduction_round_unit, EXISTS (SELECT 1 FROM refund_case f WHERE f.request_id=r.id
            AND f.status IN ('DRAFT','REQUESTED','APPROVED')) AS has_case
        FROM request r WHERE r.status='PARTIAL'
        AND EXISTS (SELECT 1 FROM payment p WHERE p.request_id=r.id AND p.void_reason IS NULL)"""
    reqs = C.rows(con, sql + " AND r.id=?", (rid,)) if rid is not None else C.rows(con, sql)
    quotes = {}
    for chunk in C._chunks(reqs):
        pre = D.prefetch(con, [r["id"] for r in chunk], ("items", "events", "links", "payments", "partial"))
        for r in chunk:
            key = r["id"]
            state = D.derive(con, r, pre)
            ps = D.payment_core(r, state["fee"]["final"], pre["payments"][key], pre["partial"][key], state=state)
            due = ps["partial_due"]
            if due > 0:
                quotes[key] = {"request_id": key, "receipt_no": r["receipt_no"], "levy_no": r["levy_no"], "dong": r["dong"],
                               "paid": ps["paid"], "levied": ps["levied"], "due": due, "has_case": r["has_case"]}
    return quotes


def _partial_warning(quote, amount):
    if not quote:
        return "현재 일부 수거 차액이 없습니다. 수거 결과와 수납 기록을 확인하고 기존 신청은 취소해 주세요."
    if quote["due"] != amount:
        return f"일부 수거 차액이 {quote['due']:,}원으로 바뀌었습니다. 기존 신청은 취소하고 현재 차액으로 다시 신청하세요."
    return ""


def _check_partial(con, rid, amount):
    message = _partial_warning(_partial_quotes(con, rid).get(rid), amount)
    if message:
        raise C.UserError(message)


def _payment_states(con, rids) -> dict:
    """여러 접수의 수납 상태를 묶어서 계산한다(환불 목록이 건마다 따로 읽지 않게)."""
    out = {}
    for ch in C._chunks(dict.fromkeys(rids)):
        reqs = C.rows(con, f"SELECT * FROM request WHERE id IN ({','.join('?' * len(ch))})", ch)
        pre = D.prefetch(con, [r["id"] for r in reqs], ("items", "events", "links", "payments", "partial"))
        for r in reqs:
            out[r["id"]] = D.payment_status(con, r["id"], pre, r)
    return out


def _paid_warning(cause, ps, amount):
    """납부 뒤 취소·과납·기타 환불을 신청·결재한 뒤 부과·수납 기록이 바뀌어 그 금액을 돌려줄 수 없게 됐으면 안내 문구, 아니면 빈 글자.
    목록의 안내와 결재·지급의 거절이 이 함수 하나를 쓴다(일부 수거 차액은 _partial_warning)."""
    if not ps:
        return ""
    if amount > ps["paid"]:
        return (f"남은 납부 확인 금액({ps['paid']:,}원)이 환불액({amount:,}원)보다 적습니다(수납 기록이 바뀜). "
                "이 환불 건을 취소하고 다시 신청하세요.")
    if cause != "OVERPAID":
        return ""
    over = ps["paid"] - ps["levied"] if ps["status"] == "OVERPAID_REVIEW" else 0
    if over <= 0:
        return "현재 과납 금액이 없습니다. 부과·수납 기록을 확인하고 기존 신청은 취소해 주세요."
    if amount > over:  # 부과 금액이 올라 과납이 줄었다. 그대로 지급하면 미납이 생긴다.
        return f"과납 금액이 {over:,}원으로 줄었습니다. 기존 신청은 취소하고 현재 금액으로 다시 신청하세요."
    return ""


def _check_paid(con, c):
    message = _paid_warning(c["cause"], D.payment_status(con, c["request_id"]), c["amount"])
    if message:
        raise C.UserError(message)


def sync_refunds(con, rids=None, progress=None) -> dict:
    """환불 필요(취소 뒤 납부 남음)·과납 건에 자동 환불 건(신청 전)을 만들고, 해소된 자동 건은 '해소'로 닫는다.
    rids: 바뀐 접수만(쓰기 경로의 트랜잭션 끝에서 자동). None = 전체 점검(야간 예약 작업·관리자 단추에서만)."""
    if C.is_readonly(con):
        return {"created": 0, "closed": 0}
    made = closed = 0
    if rids is None:
        rids = sorted({x["request_id"] for x in C.rows(con, "SELECT DISTINCT request_id FROM payment WHERE void_reason IS NULL")}
                      | {x["request_id"] for x in C.rows(con, "SELECT DISTINCT request_id FROM refund_case WHERE status IN ('DRAFT','REQUESTED','APPROVED')")})
    else:
        rids = [r for r in dict.fromkeys(rids) if r]
    if not rids:
        return {"created": 0, "closed": 0}
    with C.tx(con):
        for ch in C._chunks(rids):
            q = ",".join("?" * len(ch))
            open_by: dict[str, list] = {}
            for c in C.rows(con, f"SELECT * FROM refund_case WHERE status IN ('DRAFT','REQUESTED','APPROVED') AND request_id IN ({q})", ch):
                open_by.setdefault(c["request_id"], []).append(c)
            has_pay = {x["request_id"] for x in C.rows(con, f"SELECT DISTINCT request_id FROM payment WHERE request_id IN ({q})", ch)}
            todo = [r for r in ch if r in has_pay or r in open_by]
            if not todo:
                continue
            reqs = {r["id"]: r for r in C.rows(con, f"SELECT * FROM request WHERE id IN ({','.join('?' * len(todo))})", todo)}
            pre = D.prefetch(con, list(reqs), ("items", "events", "links", "payments", "partial"))
            for rid, r in reqs.items():
                state = D.derive(con, r, pre)
                ps = D.payment_core(r, state["fee"]["final"], pre["payments"][rid], pre["partial"][rid], state=state)
                need, cause = 0, None
                if ps["status"] == "REFUND_NEEDED":
                    need, cause = ps["paid"], "CANCELLED"
                elif ps["status"] == "OVERPAID_REVIEW":
                    need, cause = ps["paid"] - ps["levied"], "OVERPAID"
                cases = open_by.get(rid, [])
                autos = [c for c in cases if c["auto"] and c["status"] == "DRAFT"]
                if need > 0 and not cases:
                    con.execute("INSERT INTO refund_case (id, request_id, cause, amount, status, auto, created_at) VALUES (?,?,?,?,'DRAFT',1,?)",
                                (str(uuid.uuid4()), rid, cause, need, C.now()))
                    made += 1
                elif need > 0:
                    for c in autos:
                        if c["amount"] != need or c["cause"] != cause:
                            con.execute("UPDATE refund_case SET amount=?, cause=? WHERE id=?", (need, cause, c["id"]))
                elif need <= 0:
                    for c in autos:
                        con.execute("UPDATE refund_case SET status='VOID', void_reason='환불 필요 해소(수납 기록 변경)' WHERE id=?", (c["id"],))
                        closed += 1
            if progress:
                progress(len(ch))
    return {"created": made, "closed": closed}


def partial_candidates(con, *, quotes=None) -> list[dict]:
    if quotes is None:
        quotes = _partial_quotes(con)
    return [{k: v for k, v in q.items() if k != "has_case"} for q in quotes.values() if not q["has_case"]]


def list_refunds(con, status: str = "") -> dict:
    sql = f"""SELECT f.*, r.receipt_no, r.levy_no, r.dong, r.status AS request_status FROM {D.REFUND_LEDGER} f JOIN request r ON r.id=f.request_id"""
    args: list = []
    if status == "OPEN":
        sql += " WHERE f.status IN ('DRAFT','REQUESTED','APPROVED')"
    elif status:
        sql += " WHERE f.status=?"; args.append(status)
    out = C.rows(con, sql + " ORDER BY f.created_at DESC LIMIT 1000", args)
    counts = {k: 0 for k in REFUND_STATUS}
    for c in C.rows(con, f"SELECT status, COUNT(*) AS n FROM {D.REFUND_LEDGER} GROUP BY status"):
        counts[c["status"]] = c["n"]
    quotes = _partial_quotes(con)
    waiting = [c for c in out if c["status"] in ("REQUESTED", "APPROVED")]
    states = _payment_states(con, [c["request_id"] for c in waiting if c["cause"] != "PARTIAL"])
    for c in waiting:
        if c["cause"] == "PARTIAL":
            c["review_required"] = _partial_warning(quotes.get(c["request_id"]), c["amount"])
        else:
            c["review_required"] = _paid_warning(c["cause"], states.get(c["request_id"]), c["amount"])
    return {"rows": out, "counts": counts, "partial": partial_candidates(con, quotes=quotes)}


def request_refund(con, data: dict) -> str:
    """환불 신청: 자동 건(case_id)을 신청하거나, 접수에 새로 신청(일부 수거 차액·기타)."""
    note = (data.get("note") or "").strip()[:200]
    if data.get("case_id"):
        c = C.one(con, "SELECT * FROM refund_case WHERE id=?", (data["case_id"],))
        if not c or c["status"] != "DRAFT":
            raise C.UserError("신청할 환불 건이 없습니다.")
        amt = int(data.get("amount") or c["amount"])
        if not 0 < amt <= c["amount"]:
            raise C.UserError(f"환불 금액은 1원 이상 {c['amount']:,}원 이하입니다.")
        with C.tx(con):
            con.execute("UPDATE refund_case SET status='REQUESTED', amount=?, requested_by=?, requested_at=?, note=? WHERE id=?",
                        (amt, C.ACTOR.get(), C.now(), note, c["id"]))
            C.audit(con, "refund", c["id"], "REQUEST", {"request": c["request_id"], "amount": amt, "cause": c["cause"]})
        return c["id"]
    rid = data.get("request_id") or ""
    r = C.one(con, "SELECT * FROM request WHERE id=?", (rid,))
    if not r:
        raise C.UserError("접수를 찾을 수 없습니다.")
    cause = data.get("cause") or "MANUAL"
    if cause not in ("PARTIAL", "MANUAL"):
        raise C.UserError("환불 사유를 골라 주세요.")
    try:
        amt = int(data.get("amount") or 0)
    except (TypeError, ValueError):
        amt = 0
    cid = str(uuid.uuid4())
    with C.tx(con):
        if C.one(con, "SELECT 1 AS x FROM refund_case WHERE request_id=? AND status IN ('DRAFT','REQUESTED','APPROVED')", (rid,)):
            raise C.UserError("이미 진행 중인 환불 건이 있습니다. 환불 목록에서 확인하세요.")
        if cause == "PARTIAL":
            _check_partial(con, rid, amt)
        else:
            ps = D.payment_status(con, rid)
            if amt <= 0 or amt > ps["paid"]:
                raise C.UserError(f"환불 금액은 1원 이상, 납부 확인 금액({ps['paid']:,}원) 이하로 적어 주세요.")
            if not note:
                raise C.UserError("환불 사유(메모)를 적어 주세요.")
        con.execute("""INSERT INTO refund_case (id, request_id, cause, amount, status, auto, created_at, requested_by, requested_at, note)
            VALUES (?,?,?,?,'REQUESTED',0,?,?,?,?)""", (cid, rid, cause, amt, C.now(), C.ACTOR.get(), C.now(), note))
        C.audit(con, "refund", cid, "REQUEST", {"request": rid, "amount": amt, "cause": cause})
    return cid


def approve_refund(con, cid: str, approve: bool, note: str = ""):
    with C.tx(con):
        c = C.one(con, "SELECT * FROM refund_case WHERE id=?", (cid,))
        if not c or c["status"] != "REQUESTED":
            raise C.UserError("결재할 환불 신청이 없습니다.")
        if c["requested_by"] == C.ACTOR.get():
            raise C.UserError("신청한 사람은 결재할 수 없습니다. 팀장(검토자)·관리자 중 다른 사람이 결재하세요.")
        if not approve and not (note or "").strip():
            raise C.UserError("반려 사유를 적어 주세요.")
        if approve and c["cause"] == "PARTIAL":
            _check_partial(con, c["request_id"], c["amount"])
        elif approve:
            _check_paid(con, c)
        con.execute("UPDATE refund_case SET status=?, approved_by=?, approved_at=?, approve_note=? WHERE id=?",
                    ("APPROVED" if approve else "REJECTED", C.ACTOR.get(), C.now(), (note or "").strip()[:200], cid))
        C.audit(con, "refund", cid, "APPROVE" if approve else "REJECT", {"request": c["request_id"], "amount": c["amount"]})
        if not approve:
            sync_refunds(con, [c["request_id"]])  # 돌려줄 돈이 남아 있으면 지금 금액의 '신청 전' 건을 바로 다시 만든다


def pay_refund(con, cid: str, data: dict) -> dict:
    """지급 기록: 지급일·방법. 계좌번호는 받지 않는다(계좌 확인 여부와 끝 4자리만)."""
    with C.tx(con):
        c = C.one(con, "SELECT * FROM refund_case WHERE id=?", (cid,))
        if not c or c["status"] != "APPROVED":
            raise C.UserError("결재가 끝난 환불 건만 지급 기록을 남길 수 있습니다.")
        paid_on = data.get("paid_on") or C.today_kst()
        method = data.get("method") or ""
        if not re.fullmatch(r"\d{4}-\d\d-\d\d", paid_on):
            raise C.UserError("지급일을 날짜로 골라 주세요.")
        if method not in REFUND_METHODS:
            raise C.UserError("지급 방법을 골라 주세요.")
        checked = bool(data.get("account_checked"))
        last4 = (data.get("account_last4") or "").strip()
        if last4 and not re.fullmatch(r"\d{4}", last4):
            raise C.UserError("계좌 끝 4자리만 숫자로 적어 주세요 (전체 계좌번호는 저장하지 않습니다).")
        if method == "계좌 이체" and not checked:
            raise C.UserError("계좌 이체는 예금주·계좌를 확인했는지 '계좌 확인함'을 표시해 주세요.")
        if c["cause"] == "PARTIAL":
            _check_partial(con, c["request_id"], c["amount"])
        else:
            _check_paid(con, c)
        pid = str(uuid.uuid4())
        con.execute("""INSERT INTO payment (id, request_id, kind, amount, method, paid_on, note, recorded_at, source) VALUES (?,?,?,?,?,?,?,?,'환불 결재')""",
                    (pid, c["request_id"], "REFUND", c["amount"], method, paid_on, "환불 결재 지급", C.now()))
        con.execute("""UPDATE refund_case SET status='PAID', paid_on=?, pay_method=?, account_checked=?, account_last4=?, paid_by=?, paid_at=?, payment_id=? WHERE id=?""",
                    (paid_on, method, 1 if checked else 0, last4 or None, C.ACTOR.get(), C.now(), pid, cid))
        if c["cause"] == "PARTIAL" and "settled_visit_id" in c:
            con.execute("UPDATE refund_case SET settled_visit_id=? WHERE id=?", (D.latest_applied_visit(con, c["request_id"]), cid))
        # 예정일이나 지급일이 마감한 날이면 그날 마감 화면 '마감 후 수정'에
        PAY.audit_closed(con, "refund", cid, "PAY", {"request": c["request_id"], "amount": c["amount"], "method": method, "account_checked": checked},
                         PAY.closed_days(con, c["request_id"], paid_on))
    return D.payment_status(con, c["request_id"])


def cancel_refund(con, cid: str, reason: str):
    c = C.one(con, "SELECT * FROM refund_case WHERE id=?", (cid,))
    if not c or c["status"] not in ("DRAFT", "REQUESTED", "APPROVED"):
        raise C.UserError("취소할 환불 건이 없습니다.")
    if not (reason or "").strip():
        raise C.UserError("취소 사유를 적어 주세요.")
    with C.tx(con):
        con.execute("UPDATE refund_case SET status='VOID', void_reason=? WHERE id=?", (reason.strip()[:200], cid))
        C.audit(con, "refund", cid, "VOID", {"request": c["request_id"], "reason": reason.strip()[:200]})
        if c["status"] != "DRAFT":  # 신청·결재한 건을 취소: 다시 신청할 수 있게 지금 금액의 '신청 전' 건을 바로 만든다(밤 점검을 기다리지 않게)
            sync_refunds(con, [c["request_id"]])


C.on_dirty("refunds", sync_refunds)
