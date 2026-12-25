"""인쇄 HTML 조립: 접수증·배출 표지·월보·접수 목록·배차표.

자료(dict·목록)만 받아 문자열을 돌려준다. DB·세션·권한·잠금·출력 기록은 server.py가 맡는다.
그래서 어느 인쇄물에 개인정보(이름·연락처·주소)가 들어가는지와 빈값 처리를 서버 없이 시험할 수 있다(tests/test_print_html.py).
QR 그림처럼 다른 모듈이 만드는 것은 함수로 넘겨받는다.
"""
from __future__ import annotations

from html import escape

DONE_NOTE = {"DONE": "수거 완료", "PARTIAL": "일부 수거 (남은 품목)", "NOT_COLLECTED": "미수거 (재방문)", "ON_HOLD": "보류"}
HISTORY_NOTE = {
    'CURRENT': '확정 당시 노선', 'ROAD_CHANGED': '확정 당시 노선 · 현재 도로망이 변경되어 운행에 사용하지 마세요.',
    'UNVERIFIED': '확정 당시 노선 · 현재 도로망 버전을 확인할 수 없어 운행에 사용하지 마세요.',
    'VISITS_CHANGED': '확정 뒤 방문 위치나 순서가 바뀌어 현재 방문 순서를 표시합니다. 도착 시각은 확정 당시 기준입니다.',
}
PLAIN_CHOICE = ('<span><a href="?mode=plain" aria-describedby="plain-fields">일반 인쇄</a> '
                '<small id="plain-fields">신청인 이름·연락처·주소 포함</small></span>')
LABEL_BATCH = 120  # 배출 표지는 A4 20쪽(120장)씩 미리 본다


def text(value) -> str:
    """빈값(None)은 빈 글자로. 인쇄물에 None·null 이 찍히지 않게 한다."""
    return "" if value is None else str(value)


def e(value) -> str:
    return escape(text(value))


def won(value) -> str:
    return "미확정" if value is None else f"{value:,}원"


def phone_text(phone) -> str:
    phone = text(phone)
    return f"{phone[:3]}-{phone[3:-4]}-{phone[-4:]}" if len(phone) >= 9 else phone


def doc(title: str, body: str, cls: str = "") -> str:
    return (f'<!doctype html><html lang="ko"><head><meta charset="utf-8"><title>{escape(title)}</title>'
            f'<link rel="stylesheet" href="/doc.css"><script src="/print.js" defer></script></head><body class="{cls}">'
            f'<div class="tools"><button type="button" id="print">인쇄</button></div>{body}</body></html>')


def receipt_body(r: dict, cfg: dict, *, received_date: str, printed_at: str) -> str:
    """접수증(신청인 보관용): 접수번호·부과번호·품목·금액(계산→감면→부과)·납부 기록·배출일·배출 장소 안내·문의처. 이름·연락처·주소는 담지 않는다."""
    st, ps = r["state"], r["payment"]
    items = "".join(f'<tr><td>{e(l["name"])} {e(l["spec"])}</td><td class="r">{l["qty_confirmed"]}{e(l["unit_label"])}</td>'
                    f'<td class="r">{won(l["price"] * l["qty_confirmed"]) if l["price"] is not None else "금액 확인 대기"}</td></tr>' for l in st["lines"] if l["qty_confirmed"])
    appt = f' {r["appt_start"]}~{r["appt_end"] or ""}' if r["appt_start"] else ""
    paid, levied = ps.get("paid") or 0, ps["levied"]
    pay = ((f'<tr><th>납부 기록</th><td>{won(paid)}</td></tr>' if paid else "")
           + f'<tr><th>납부 안내</th><td>{"더 내실 금액 없음" if levied is not None and paid >= levied else e(cfg["payment_guide"])}</td></tr>')
    red = (f'<tr><th>감면</th><td>{e(ps["reduction_label"] or "")} {ps["reduction_rate"]}% · −{won(ps["reduction"])}</td></tr>') if ps["reduction_rate"] else ""
    return f"""<section class="receipt"><h1>대형폐기물 배출 접수증 <small>(신청인 보관용)</small></h1>
<table class="kv"><tr><th>접수번호</th><td class="big">{e(r["receipt_no"])}</td></tr><tr><th>부과번호</th><td>{e(r.get("levy_no") or "")}</td></tr>
<tr><th>접수일</th><td>{e(received_date or "")}</td></tr><tr><th>배출일(수거 예정일)</th><td class="big">{e(r["planned_date"] or "미정 (정해지면 안내)")}{e(appt)}</td></tr>
<tr><th>행정동</th><td>{e(r["dong"] or "")}</td></tr><tr><th>배출 위치</th><td>{e(r["spot_note"] or "")}</td></tr></table>
<h2>품목</h2><table><thead><tr><th>품목·규격</th><th>수량</th><th>금액</th></tr></thead><tbody>{items}</tbody></table>
<table class="kv"><tr><th>계산 금액</th><td>{won(ps["calculated"])}</td></tr>{red}<tr><th>부과 금액</th><td class="big">{won(levied)}</td></tr>{pay}</table>
<h2>배출 장소 안내</h2><p>{e(cfg["disposal_guide"])}</p><h2>문의처</h2><p>{e(cfg["contact_info"])}</p>
<p class="foot">출력 {printed_at} · 금액 확인 대기 품목이 있으면 확정 뒤 안내합니다. 이 접수증은 납부 영수증이 아닙니다.</p></section>"""


def label_pages(entries: list[dict], batch_size: int = LABEL_BATCH) -> tuple[str, int]:
    """배출 표지(물건 부착용, A4 한 장에 6개): 접수번호·동·배출일·품목, 접수번호만 담은 QR. (쪽 HTML, 전체 장수)를 돌려준다.

    entries: [{"receipt_no", "planned_date", "dong", "qr"(그림 주소), "lines": [{"name", "spec", "count"}]}] — 장수가 0인 줄은 넘기지 않는다.
    전체가 batch_size 를 넘으면 첫 묶음만 그려 두고, 나머지는 <template>으로 실어 화면에서 묶음을 넘긴다.
    """
    labels, templates = [], []
    label_count = 0
    for entry in entries:
        total = sum(line["count"] for line in entry["lines"])
        day = entry["planned_date"]
        day_label = day[5:].replace("-", "월 ") + "일" if day else "배출일 미정"
        first = 1
        for line in entry["lines"]:
            count = line["count"]
            head = f'<div class="label"><div class="lh"><b class="rno">{e(entry["receipt_no"])}</b><span>'
            tail = (f'/{total}</span></div><div class="lday">{e(day_label)}</div>'
                    f'<div class="ldong">{e(entry["dong"] or "")}</div><div class="litem">{e(line["name"])} <small>{e(line["spec"])}</small></div>'
                    f'<img class="lqr" src="{entry["qr"]}" alt="접수번호 QR"><div class="lnote">대형폐기물 배출 표지 · 물건에 붙여 주세요</div></div>')
            visible = min(count, batch_size - len(labels))
            labels.extend(f'{head}{n}{tail}' for n in range(first, first + visible))
            templates.append(f'<template data-count="{count}" data-first="{first}" data-total="{total}">{head}{first}{tail}</template>')
            first += count
        label_count += total
    pages = "".join(f'<div class="sheet">{"".join(labels[i:i + 6])}</div>' for i in range(0, len(labels), 6))
    if label_count > batch_size:
        pages = (f'<div class="tools" id="label-batches" data-size="{batch_size}" data-count="{label_count}">'
                 f'<button type="button" id="label-prev" disabled>이전 묶음</button> '
                 f'<span id="label-range" aria-live="polite">전체 {label_count:,}장 중 1~{batch_size}장</span> '
                 '<button type="button" id="label-next">다음 묶음</button> · 현재 묶음만 인쇄합니다.</div>'
                 f'{"".join(templates)}<div id="label-sheets">{pages}</div>')
    return pages, label_count


def monthly_body(d: dict, title: str, *, start: str, end: str, printed_at: str) -> str:
    """월보(통계 인쇄): 집계만 담는다. 이름·연락처·주소 없음."""
    T, bs = d["totals"], d["totals"]["by_status"]
    num = lambda v: f"{v:,}"

    def tbl(head, rows_):
        return "<table><thead><tr>" + "".join(f"<th>{e(h)}</th>" for h in head) + "</tr></thead><tbody>" + "".join(
            "<tr>" + "".join(f'<td class="{"r" if isinstance(v, (int, float)) else ""}">{e(num(v) if isinstance(v, int) else text(v))}</td>' for v in r_) + "</tr>" for r_ in rows_) + "</tbody></table>"
    return f"""<section class="report"><h1>{e(title)}</h1><p>기간 {e(start)} ~ {e(end)} · 집계 기준 {e(d["basis_label"])} · 출력 {printed_at}</p>
<h2>요약</h2>{tbl(["건수", "수거 완료", "재방문·보류", "취소", "계산 금액", "감면액", "부과 금액", "납부 기록", "하차(m³)"],
                 [[T["requests"], bs.get("DONE", 0), bs.get("PARTIAL", 0) + bs.get("NOT_COLLECTED", 0) + bs.get("ON_HOLD", 0), bs.get("CANCELLED", 0), T["calculated"], T["reduction"], T["levied"], T["paid"], T["unload_m3"]]])}
<h2>월별 추이</h2>{tbl(["월", "건수", "완료", "재방문·보류", "취소", "부과 금액", "납부 기록"], [[m["month"], m["count"], m["done"], m["revisit"], m["cancelled"], m["levied"], m["paid"]] for m in d["months"]])}
<h2>행정동별</h2>{tbl(["행정동", "건수", "완료", "재방문·보류", "취소", "부과 금액"], [[x["dong"] or "(동 미지정)", x["planned"], x["done"], x["revisit"], x["cancelled"], x["levied"]] for x in d["dongs"]])}
<h2>품목 분류별</h2>{tbl(["분류", "확인 수량", "수거 수량", "계산 금액"], [[x["category"], x["requested"], x["collected"], x["amount"]] for x in d["categories"]])}
<h2>세입(납부 방법별, 납부일 기준)</h2>{tbl(["납부 방법", "납부 건수", "납부액", "환불액", "순수입"], [[x["method"], x["pay_n"], x["pay"], x["refund"], x["net"]] for x in d["revenue"]["methods"]])}
<h2>감면</h2>{tbl(["감면 사유", "감면율(%)", "건수", "감면액"], [[x["label"], x["rate"], x["count"], x["amount"]] for x in d["reductions"]])}
<h2>접수 경로별</h2>{tbl(["경로", "건수", "완료", "취소"], [[x["channel"], x["planned"], x["done"], x["cancelled"]] for x in d["channels"]])}
<h2>품목별 (전체)</h2>{tbl(["품목", "규격", "확인 수량", "수거 수량"], [[x["name"], x["spec"], f'{x["requested"]}{text(x["unit_label"])}', f'{x["collected"]}{text(x["unit_label"])}'] for x in d["items"]])}
<p class="foot">이름·연락처·주소는 담지 않았습니다. 금액 단위: 원.</p></section>"""


def requests_page(d: dict) -> str:
    """고른 접수 목록 인쇄. 개인정보(이름·연락처·주소)가 들어가므로 파쇄 안내를 함께 찍는다."""
    trs = []
    for i, r in enumerate(d["rows"], 1):
        items = "<br>".join(e(f'{text(x["name"])} {text(x["spec"])} {x["qty"]}{text(x["unit_label"])}') for x in r["items"])
        asg = f'{r["assigned"]["name"]} {r["assigned"]["work_date"]}' if r.get("assigned") else ""
        st = {"CANCELLED": "취소", "DONE": "수거 완료"}.get(r["status"], "")
        trs.append(f'<tr><td class="n">{i}</td><td>{e(r["receipt_no"])}<br><small>{e(st)}</small></td><td>{e(r["planned_date"] or "")}</td><td>{e(r["dong"] or "")}</td>'
                   f'<td><b>{e(r["name"])}</b><br>{e(phone_text(r["phone"]))}</td><td>{e(r["address"])}<br><small>{e(r["spot_note"] or "")}</small></td><td>{items}</td>'
                   f'<td>{e(asg)}</td><td class="chk"></td></tr>')
    return f"""<!doctype html><html lang="ko"><head><meta charset="utf-8"><title>접수 목록 {len(d['rows'])}건</title>
<link rel="stylesheet" href="/print.css"><script src="/print.js" defer></script></head><body>
<header><h1>대형폐기물 접수 목록</h1><p>{len(d['rows'])}건 · 출력 {e(d['printed_at'])}</p><button type="button" id="print">인쇄</button></header>
<p class="warn">개인정보(이름·연락처·주소)가 들어 있습니다. 업무가 끝나면 파쇄하세요. 출력 기록은 건마다 변경 이력에 남습니다.</p>
<table><thead><tr><th>번호</th><th>접수번호</th><th>예정일</th><th>행정동</th><th>신청인</th><th>배출 위치</th><th>품목</th><th>배정</th><th>확인</th></tr></thead>
<tbody>{''.join(trs)}</tbody></table>
<footer>출력 {e(d['printed_at'])}</footer></body></html>"""


# ---- 배차표 -------------------------------------------------------------------

def dispatch_options(*, protected: bool, positions: bool, can_issue: bool) -> str:
    """배차표 위의 인쇄 방식 고르기(보호·일반·방문 위치·팀 목록 QR)."""
    modes = ('<strong aria-current="page">개인정보 보호 인쇄</strong>' + PLAIN_CHOICE if protected
             else '<a href="?mode=protected">개인정보 보호 인쇄</a><strong aria-current="page">일반 인쇄</strong>')
    if protected:
        modes += ('<a href="?mode=protected">방문 위치 숨기기</a>' if positions else
                  '<a href="?mode=protected&amp;route=positions">노선도에 방문 위치 표시</a>')
    if can_issue:
        modes += '<a href="?mode=team">팀 목록 QR 인쇄</a>'
    return f'<nav class="print-options" aria-label="배차표 인쇄 방식">{modes}</nav>'


def team_page(*, crew: str, work_date: str, controls: str) -> str:
    """팀 목록 QR 인쇄 화면(쪽지와 목록은 화면 스크립트가 채운다)."""
    return f'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><title>팀 목록 QR 인쇄</title>
<link rel="stylesheet" href="/print.css"></head><body>
<main><section class="paper-tools"><h1>팀 목록 QR 인쇄</h1><p>{e(crew)} · {e(work_date)}</p>
{controls}<a href="?mode=protected">개인정보 보호 배차표</a> · {PLAIN_CHOICE}</section>
<div id="team-sheets"></div></main></body></html>'''


def team_controls(batch_id: str | None) -> str:
    """팀 목록 QR 발급 단추. 발급할 수 없는 배차(batch_id 없음)는 안내만."""
    if not batch_id:
        return '<p>팀 목록 QR은 마감 전인 오늘 또는 이후 날짜의 최신 배차에서 발급할 수 있습니다.</p>'
    return f'''<p>열쇠 쪽지와 팀 목록을 별도 용지로 인쇄합니다. 두 장을 함께 가진 사람은 배출 주소를 열고 현장 결과를 기록할 수 있습니다. 담당 수거원에게 직접 건네세요.</p>
<button id="issue" data-batch="{e(batch_id)}">팀 목록 QR 발급</button> <button id="print" disabled>인쇄</button>
<p role="status" id="paper-status"></p><script type="module" src="/screens/team-print.js"></script>'''


def review_needed_page(message: str, action: str) -> str:
    """배차 재확인이 필요해 인쇄를 보류할 때. action 은 이미 만든 HTML(링크 또는 안내 문구)."""
    return f'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><title>배차 재확인</title>
<link rel="stylesheet" href="/print.css"></head><body><main><h1>배차표 인쇄와 QR 발급을 보류했습니다</h1>
<p class="warn" role="alert">{e(message)}</p><p>{action}</p></main></body></html>'''


def dispatch_error_page(options: str, message: str) -> str:
    return f'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><title>배차표 인쇄</title>
<link rel="stylesheet" href="/print.css"></head><body><header><h1>대형폐기물 수거 배차표</h1></header>
{options}<p class="warn" role="alert">{e(message)}</p></body></html>'''


def dispatch_history_note(history: dict | None) -> str:
    """노선도 아래 한 줄: 확정 당시 노선의 상태·거리·계산 기준."""
    if not history:
        return ""
    note = HISTORY_NOTE[history['state']]
    trip_path = history.get('path', {})
    distance = trip_path.get('distance_km')
    if type(distance) in (float, int) and 0 <= distance < float('inf'):
        distance_label = '전체 운행 거리' if trip_path.get('source') == 'OSRM' else '전체 운행 추정 거리'
        note += f' · {distance_label} {distance:.2f} km'
    if history.get('matrix_note'):
        note += ' · 계산 기준 ' + history['matrix_note']
    if history.get('estimated_legs'):
        note += ' · 이동시간 직선 추정 구간 ' + ', '.join(history['estimated_legs'])
    return note


def dispatch_rows(d: dict, *, protected: bool, qr, known_fee, tag_labels) -> tuple[list[str], list[str]]:
    """배차표의 방문 줄. (줄 HTML 목록, 방문 칸 제목 목록)을 돌려준다.

    protected(개인정보 보호 인쇄)면 신청인 이름·연락처·주소·배출 위치를 쓰지 않고, 수수료표에 없는 직접 입력 품목은 이름도 가린다.
    qr(글자) → 그림 주소, known_fee(fee_rate_id) → 수수료표 품목 여부, tag_labels(방문) → 취급 표시 이름 목록.
    """
    rows_html = []
    device_qr = d.get('device_qr', False)
    if protected:
        visit_columns = ['행정동', '품목']
        if device_qr:
            visit_columns.append('건별 수신 QR')
    else:
        visit_columns = ['신청인', '행정동', '배출 위치', '품목', '이번 방문 수수료 (감면 전)']
    unload_colspan = len(visit_columns) + 2  # 연락·수거 확인 칸까지 합친다.
    for s in d["stops"]:
        done_note = DONE_NOTE.get(s.get("status"), "")
        item_texts = []
        subtotal = pending = 0
        for item in s["items"]:
            qty = item["qty"] - item["prior_collected"]
            if protected and not known_fee(item["fee_rate_id"]):
                line = f"직접 입력 품목 · 수량 {qty}"
            else:
                line = f'{text(item["name"])} {text(item["spec"])} {qty}{text(item["unit_label"])}'
            if s["revisit"]:
                line += " (재방문 남은 수량)"
            if item["line_kind"] == "FIELD":
                line += " · 현장 추가"
            item_texts.append(e(line))
            if not protected:
                if item["price_status"] == "CONFIRMED":
                    subtotal += item["unit_price"] * qty
                else:
                    pending += 1
        items = (f"<b>{e(done_note)}</b><br>" if done_note else "") + "<br>".join(item_texts)
        tg = tag_labels(s)
        if tg:
            items += f'<br><small class="tags">취급: {e(" · ".join(tg))}</small>'
        appt = f'{s["appt"][0] or ""}~{s["appt"][1] or ""}' if s.get("appt") else ""
        lead = f'<tr><td class="n">{s["seq"]}</td><td>{e(s.get("eta") or "")}<br><small>{e(appt)}</small></td>'
        checks = '<td class="chk"></td><td class="chk"></td></tr>'
        dong = f'<td>{e(s.get("dong") or "")}</td>'
        if protected:
            frames = s.get("qr_frames", [])
            qrs = []
            for i, frame in enumerate(frames, 1):
                part = f'<span>{i}/{len(frames)}</span>' if len(frames) > 1 else ''
                qrs.append(f'<div class="visit-qr-part"><img class="visit-qr" src="{qr(frame)}" alt="{s["seq"]}번 수거 건 QR {i}/{len(frames)}">{part}</div>')
            qr_cell = f'<td class="visit-qr-cell">{"".join(qrs)}</td>' if device_qr else ''
            rows_html.append(f'{lead}{dong}<td>{items}</td>{qr_cell}{checks}')
        else:
            amount = f"{subtotal:,}원" if item_texts else "—"
            if pending:
                amount = (f"확정 소계 {subtotal:,}원<br>" if len(item_texts) > pending else "") + "단가 확인 대기"
            rows_html.append(f'{lead}<td><b>{e(s["name"])}</b><br>{e(phone_text(s["phone"]))}</td>{dong}'
                             f'<td>{e(s["address"])}<br><small>{e(s.get("spot_note") or "")}</small></td><td>{items}</td>'
                             f'<td class="r">{amount}</td>{checks}')
        if s.get("unload_after"):
            u = s["unload_after"]
            action = "최종 하차 후 차고지 복귀" if u.get("final") is True else "하차"
            rows_html.append(f'<tr class="u"><td class="n">⇩</td><td>{e(u["eta"])}</td><td colspan="{unload_colspan}">{e(u["label"])} {action} · 약 {u["volume_m3"]}m³ · {u["minutes"]}분</td></tr>')
    detached = d.get('final_unload')
    if detached:
        body = f'{e(detached["label"])} 최종 하차 후 차고지 복귀 · 약 {detached["volume_m3"]}m³ · {detached["minutes"]}분'
        frames = d.get('unload_qr_frames') or []
        for i, frame in enumerate(frames, 1):
            part = f'<span>{i}/{len(frames)}</span>' if len(frames) > 1 else ''
            body += f'<div class="visit-qr-part"><img class="visit-qr" src="{qr(frame)}" alt="최종 하차 QR {i}/{len(frames)}">{part}</div>'
        rows_html.append(f'<tr class="u"><td class="n">⇩</td><td>{e(detached["eta"])}</td><td colspan="{unload_colspan}">{body}</td></tr>')
    return rows_html, visit_columns


def dispatch_note(d: dict, *, protected: bool, positions: bool, can_issue: bool) -> str:
    """배차표 맨 위 주의 문구."""
    if not protected:
        return '개인정보(이름·연락처·주소)가 들어 있습니다. 휴대폰 고장 대비 예비본으로만 쓰고, 업무가 끝나면 파쇄하세요. 결과는 휴대폰 앱에 기록합니다.'
    if d.get('device_qr', False):
        note = ('등록된 휴대폰의 [오늘 목록 받기]에서 최종 하차 QR을 읽으세요. QR이 여러 장이면 모두 읽으세요.' if d.get('final_unload') else
                '상세정보는 등록된 휴대폰에서 확인합니다. [오늘 목록 받기]에서 해당 행의 QR을 읽으세요. QR이 여러 개면 모두 읽어야 한 건을 가져옵니다.')
    else:
        note = '방문번호로 수거 순서와 품목·수량을 확인하세요.'
        if can_issue:
            note += ' 휴대폰에서 상세 주소를 확인하려면 팀 목록 QR을 첨부하세요.'
    if positions:
        note += ' 노선도에는 수거 위치가 표시되므로 출력물을 업무용으로만 사용하세요.'
    return note


def field_fees_section(d: dict, *, calculator_url: str, calculator_qr: str) -> str:
    """현장 추가품목을 손으로 적는 표와 휴대폰 수수료 계산기 QR."""
    blank_row = '<tr>' + '<td></td>' * 7 + '</tr>'
    return f'''<section class="field-fees" aria-labelledby="field-fees-title">
<div class="field-fees-grid"><div><h2 id="field-fees-title">현장 추가품목 계산</h2>
<p>{e(d['work_date'])} · {e(d['crew'])} · 갱신본 {d['assign_ver']}</p>
<p>추가로 수거한 품목을 방문번호별로 적으세요. 수량 × 단가로 금액을 계산하고 같은 방문의 마지막 줄에 감면 전 합계를 적으세요.</p>
<p>단가를 확인해야 할 품목은 ‘확인 대기’로 적고 담당자에게 확인하세요.</p></div>
<a href="{e(calculator_url)}"><img src="{calculator_qr}" alt="현장 추가품목 계산기 QR">휴대폰 수수료 계산기</a></div>
<table aria-labelledby="field-fees-title"><thead><tr><th>방문번호</th><th>추가 품목</th><th>규격</th><th>수량</th>
<th>단가(원)</th><th>금액(원)</th><th>방문별 합계(원)</th></tr></thead>
<tbody>{blank_row * 4}</tbody></table></section>'''


def team_attachment(batch_id: str, stamp: str) -> str:
    """배차표에 팀 목록 QR을 붙이는 단추(발급할 수 있는 배차에서만 넣는다)."""
    return f'''<section class="paper-tools"><button id="issue" data-batch="{e(batch_id)}"
data-stamp="{e(stamp)}">이 배차표에 팀 목록 QR 첨부</button>
<span>담당 수거원에게 줄 열쇠 쪽지와 팀 목록이 별도 쪽으로 인쇄됩니다.</span><p id="paper-status" role="status"></p></section>
<script type="module" src="/screens/team-print.js"></script>'''


def dispatch_page(d: dict, *, protected: bool, positions: bool, can_issue: bool, options: str, route: str,
                  history_note: str = "", attachment: str = "", field_fees: str = "", qr, known_fee, tag_labels) -> str:
    """배차표 한 장. options·route·attachment·field_fees 는 이미 만든 HTML 조각이다."""
    rows_html, visit_columns = dispatch_rows(d, protected=protected, qr=qr, known_fee=known_fee, tag_labels=tag_labels)
    columns = ''.join(f'<th>{title}</th>' for title in visit_columns)
    note = dispatch_note(d, protected=protected, positions=positions, can_issue=can_issue)
    trip_summary = f'<p class="print-route-note">전체 배차 기준 · {e(history_note)}</p>' if history_note else ''
    return f"""<!doctype html><html lang="ko"><head><meta charset="utf-8"><title>배차표 {e(d['work_date'])} {e(d['crew'])}</title>
<link rel="stylesheet" href="/print.css"><script src="/print.js" defer></script></head><body>
<header><h1>대형폐기물 수거 배차표</h1><p>{e(d['work_date'])} · {e(d['crew'])} · 갱신본 {d['assign_ver']} · 수수료표 {e(d['fee_version'])}</p>
<button type="button" id="print">인쇄</button></header>
{options}{attachment}<p class="warn">{note}</p>
<table class="dispatch-stops"><thead><tr><th>순서</th><th>도착·약속</th>{columns}<th>연락</th><th>수거</th></tr></thead>
<tbody>{''.join(rows_html)}</tbody></table>
{trip_summary}
{route}
{field_fees}
<footer>출력 {e(d['printed_at'])} · 출력 기록은 변경 이력에 남습니다.</footer><div id="team-sheets" class="attached-sheets"></div></body></html>"""
