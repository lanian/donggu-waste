"""인쇄 HTML 조립(pc/dgpc/print_html.py): 어느 인쇄물에 개인정보가 들어가는지와 빈값 처리를 서버·DB 없이 확인한다 (가상 자료)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pc"))
from dgpc import print_html as PH  # noqa: E402
from dgpc.settings import SETTINGS  # noqa: E402
from support.checks import ok, passed


NAME, PHONE, ADDRESS, SPOT = "가상개인이름", "01000001234", "가상시 동구 가상길 12 301호", "가상 현관 앞"
PRIVATE = [NAME, PHONE, "010-0000-1234", ADDRESS]
QR = lambda frame: "data:image/png;base64,QR-" + str(len(frame))
KNOWN = lambda fee_rate_id: fee_rate_id == "fee-chair"
NO_TAGS = lambda stop: []


def clean(html: str) -> bool:
    """빈값이 글자로 찍히지 않았는가."""
    return "None" not in html and "null" not in html and "undefined" not in html


# ---- 접수증 ----
def request(**over):
    r = {"receipt_no": "R-0001", "levy_no": "2026-00001", "received_at": "2026-12-01T00:10:00Z", "planned_date": "2026-12-03",
         "appt_start": "14:00", "appt_end": "16:00", "dong": "가상1동", "spot_note": SPOT, "name": NAME, "phone": PHONE, "address": ADDRESS,
         "state": {"lines": [
             {"name": "의자", "spec": "회전식 의자", "qty_confirmed": 2, "unit_label": "개", "price": 3000},
             {"name": "가상 직접 품목", "spec": "", "qty_confirmed": 1, "unit_label": "단위 미확인", "price": None},
             {"name": "취소된 품목", "spec": "빼는 규격", "qty_confirmed": 0, "unit_label": "개", "price": 1000}]},
         "payment": {"calculated": 6000, "reduction_label": "가상 감면", "reduction_rate": 50, "reduction": 3000, "levied": 3000}}
    r.update(over)
    return r


CFG = {"payment_guide": "가상 납부 안내", "disposal_guide": "가상 배출 안내", "contact_info": "가상 문의처 000-0000"}
receipt = PH.receipt_body(request(), CFG, received_date="2026-12-01", printed_at="2026-12-02 09:00")
ok("R-0001" in receipt and "2026-00001" in receipt and "2026-12-03 14:00~16:00" in receipt and "의자 회전식 의자" in receipt and "6,000원" in receipt,
   "접수증: 접수번호·부과번호·배출일과 약속 시간·품목·금액")
ok("가상 감면 50% · −3,000원" in receipt and '<td class="big">3,000원</td>' in receipt and "금액 확인 대기" in receipt, "접수증: 감면과 부과 금액, 단가 미확정 품목은 금액 확인 대기")
ok("가상 납부 안내" in receipt and "납부 기록" not in receipt, "접수증: 납부 기록이 없으면 납부 안내")
paid = {n: PH.receipt_body(request(payment={**request()["payment"], "paid": n}), CFG, received_date="", printed_at="") for n in (0, 1000, 3000, 5000)}
ok(paid[0] == PH.receipt_body(request(), CFG, received_date="", printed_at="") and "납부 기록</th><td>1,000원" in paid[1000] and "가상 납부 안내" in paid[1000],
   "접수증: 일부만 냈으면 납부 기록과 납부 안내를 함께")
ok(all("더 내실 금액 없음" in paid[n] and "가상 납부 안내" not in paid[n] and "납부 영수증이 아닙니다" in paid[n] for n in (3000, 5000)), "접수증: 다 냈으면 납부 안내 대신 더 내실 금액 없음")
free = PH.receipt_body(request(payment={**request()["payment"], "levied": 0}), CFG, received_date="", printed_at="")
ok("더 내실 금액 없음" in free and "납부 기록" not in free, "접수증: 전액 감면이면 낼 금액이 없다고 적음")
pending = PH.receipt_body(request(payment={"calculated": None, "reduction_label": None, "reduction_rate": 0, "reduction": 0, "levied": None, "paid": 3000}), CFG, received_date="", printed_at="")
ok("납부 기록</th><td>3,000원" in pending and "가상 납부 안내" in pending and "더 내실" not in pending, "접수증: 금액이 확정되지 않았으면 다 냈다고 적지 않음")
ok("이 표지" not in SETTINGS["disposal_guide"].default and "배출 표지를 물건에" in SETTINGS["disposal_guide"].default, "배출 안내 기본 문구: 접수증·문자에서도 무엇을 붙일지 알 수 있게")
ok("취소된 품목" not in receipt, "접수증: 확인 수량이 0인 품목은 뺀다")
ok(not any(p in receipt for p in (NAME, PHONE, ADDRESS)) and SPOT in receipt, "접수증: 이름·연락처·주소는 담지 않고 배출 위치 안내만")
bare = request(levy_no=None, planned_date=None, appt_start=None, appt_end=None, dong=None, spot_note=None,
               payment={"calculated": None, "reduction_label": None, "reduction_rate": 0, "reduction": 0, "levied": None})
bare["state"]["lines"][0].update(spec=None, unit_label=None)
receipt2 = PH.receipt_body(bare, CFG, received_date="", printed_at="2026-12-02 09:00")
ok(clean(receipt2) and "미정 (정해지면 안내)" in receipt2 and "미확정" in receipt2 and "<th>감면</th>" not in receipt2,
   "접수증: 규격·단위·부과번호·예정일·동이 비어도 인쇄되고 None 이 찍히지 않음")
ok("&lt;b&gt;" in PH.receipt_body(request(spot_note="<b>굵게</b>"), CFG, received_date="", printed_at="") and "<b>굵게</b>" not in
   PH.receipt_body(request(spot_note="<b>굵게</b>"), CFG, received_date="", printed_at=""), "접수증: 입력한 글자의 HTML 은 그대로 보이게 바꿈")
ok(PH.doc("접수증 <1>", "<p>본문</p>", "labels").startswith('<!doctype html><html lang="ko">') and "<title>접수증 &lt;1&gt;</title>" in PH.doc("접수증 <1>", "")
   and 'class="labels"' in PH.doc("t", "", "labels") and 'id="print"' in PH.doc("t", ""), "문서 틀: 제목은 바꿔 넣고 인쇄 단추와 본문 종류를 붙임")

# ---- 배출 표지 ----
entry = {"receipt_no": "R-0001", "planned_date": "2026-12-03", "dong": "가상1동", "qr": "data:qr1",
         "lines": [{"name": "의자", "spec": "회전식 의자", "count": 2}, {"name": "가상 선반", "spec": None, "count": 1}]}
pages, count = PH.label_pages([entry])
ok(count == 3 and pages.count('<div class="label">') == 3 and pages.count('<div class="sheet">') == 1 and "<template" not in pages, "배출 표지: 수량만큼 한 장씩, 6장이 한 쪽")
ok("<span>1/3</span>" in pages and "<span>3/3</span>" in pages and "12월 03일" in pages and 'src="data:qr1"' in pages and clean(pages),
   "배출 표지: 접수 안 순번/전체, 배출일, 접수번호 QR, 규격이 비어도 None 없음")
ok("배출일 미정" in PH.label_pages([{**entry, "planned_date": None, "dong": None}])[0], "배출 표지: 예정일이 없으면 '배출일 미정'")
big, big_count = PH.label_pages([{**entry, "lines": [{"name": "가상 상자", "spec": "소형", "count": 130}]}])
ok(big_count == 130 and big.count('<div class="label">') == 120 + 1 and 'data-count="130"' in big and "전체 130장 중 1~120장" in big and big.count('<div class="sheet">') == 20,
   "배출 표지: 120장을 넘으면 첫 묶음 20쪽만 그리고 나머지는 묶음 넘기기로")
ok(PH.label_pages([]) == ("", 0), "배출 표지: 뽑을 것이 없으면 빈 쪽과 0장")

# ---- 월보 ----
stats = {"basis_label": "수거 예정일", "totals": {"requests": 1200, "by_status": {"DONE": 900, "PARTIAL": 10, "NOT_COLLECTED": 5, "ON_HOLD": 2, "CANCELLED": 3},
                                               "calculated": 3600000, "reduction": 100000, "levied": 3500000, "paid": 3400000, "unload_m3": 12.5},
         "months": [{"month": "2026-12", "count": 1200, "done": 900, "revisit": 17, "cancelled": 3, "levied": 3500000, "paid": 3400000}],
         "dongs": [{"dong": None, "planned": 4, "done": 1, "revisit": 0, "cancelled": 0, "levied": 8000}],
         "categories": [{"category": "가구류", "requested": 30, "collected": 28, "amount": 90000}],
         "revenue": {"methods": [{"method": "계좌", "pay_n": 3, "pay": 9000, "refund": 0, "net": 9000}]},
         "reductions": [{"label": "가상 감면", "rate": 50, "count": 2, "amount": 3000}],
         "channels": [{"channel": "전화", "planned": 4, "done": 1, "cancelled": 0}],
         "items": [{"name": "의자", "spec": "회전식 의자", "requested": 5, "collected": 4, "unit_label": "개"},
                   {"name": "가상 직접 품목", "spec": None, "requested": 1, "collected": 0, "unit_label": None}]}
monthly = PH.monthly_body(stats, "가상 월보 <12월>", start="2026-12-01", end="2026-12-31", printed_at="2026-12-31 18:00")
ok("가상 월보 &lt;12월&gt;" in monthly and "기간 2026-12-01 ~ 2026-12-31 · 집계 기준 수거 예정일" in monthly and '<td class="r">3,600,000</td>' in monthly
   and '<td class="r">12.5</td>' in monthly, "월보: 제목·기간·집계 기준, 금액은 천 단위 구분, 소수는 그대로")
ok("(동 미지정)" in monthly and "<td class=\"\">5개</td>" in monthly and '<td class="">1</td><td class="">0</td>' in monthly and clean(monthly),
   "월보: 동 없는 접수는 '(동 미지정)', 규격·단위가 비어도 None 없음")
ok("이름·연락처·주소는 담지 않았습니다" in monthly, "월보: 개인정보를 담지 않았다는 안내")

# ---- 접수 목록 ----
listing = PH.requests_page({"printed_at": "2026-12-02 09:00", "rows": [
    {"receipt_no": "R-0001", "status": "DONE", "planned_date": "2026-12-03", "dong": "가상1동", "name": NAME, "phone": PHONE, "address": ADDRESS, "spot_note": SPOT,
     "items": [{"name": "의자", "spec": "회전식 의자", "qty": 2, "unit_label": "개"}], "assigned": {"name": "가상 1팀", "work_date": "2026-12-03"}},
    {"receipt_no": "R-0002", "status": "RECEIVED", "planned_date": None, "dong": None, "name": "가상둘", "phone": "0621234", "address": "가상시 동구 가상길 13", "spot_note": None,
     "items": [{"name": "가상 선반", "spec": None, "qty": 1, "unit_label": None}]}]})
ok(NAME in listing and "010-0000-1234" in listing and ADDRESS in listing and "업무가 끝나면 파쇄하세요" in listing and "접수 목록 2건" in listing,
   "접수 목록: 이름·연락처(구분선)·주소를 담고 파쇄 안내를 함께 찍음")
ok("0621234" in listing and "가상 1팀 2026-12-03" in listing and "수거 완료" in listing and clean(listing), "접수 목록: 짧은 번호는 그대로, 배정·상태 표시, 빈값에 None 없음")

# ---- 배차표 ----
sheet = {"work_date": "2026-12-03", "crew": "가상 1팀", "assign_ver": 2, "fee_version": "v-test", "printed_at": "2026-12-02 09:00", "device_qr": True,
         "stops": [
             {"seq": 1, "status": "ASSIGNED", "revisit": False, "eta": "09:10", "appt": ["14:00", "16:00"], "dong": "가상1동", "name": NAME, "phone": PHONE,
              "address": ADDRESS, "spot_note": SPOT, "qr_frames": ["frame-a", "frame-bb"],
              "items": [{"name": "의자", "spec": "회전식 의자", "qty": 3, "prior_collected": 1, "unit_label": "개", "fee_rate_id": "fee-chair", "line_kind": "RECEIVED",
                         "price_status": "CONFIRMED", "unit_price": 3000},
                        {"name": "가상 비공개 품목", "spec": "가상 비공개 규격", "qty": 2, "prior_collected": 0, "unit_label": "가상단위", "fee_rate_id": None, "line_kind": "FIELD",
                         "price_status": "PENDING", "unit_price": None}],
              "unload_after": {"label": "가상 반입지", "eta": "10:00", "minutes": 10, "volume_m3": 1.5}},
             {"seq": 2, "status": "PARTIAL", "revisit": True, "eta": None, "appt": None, "dong": None, "name": "가상둘", "phone": "0621234", "address": "가상시 동구 가상길 13",
              "spot_note": None, "qr_frames": [], "items": [{"name": "가상 선반", "spec": None, "qty": 1, "prior_collected": 0, "unit_label": None, "fee_rate_id": "fee-chair",
                                                            "line_kind": "RECEIVED", "price_status": "CONFIRMED", "unit_price": 1000}]}]}
common = dict(options="<nav>방식</nav>", route="<figure>노선</figure>", qr=QR, known_fee=KNOWN, tag_labels=NO_TAGS)
protected = PH.dispatch_page(sheet, protected=True, positions=False, can_issue=False, **common)
ok(not any(p in protected for p in PRIVATE + [SPOT, "가상둘", "0621234", "가상길 13"]), "보호 배차표: 신청인 이름·연락처·주소·배출 위치가 없음")
ok("가상 비공개 품목" not in protected and "가상 비공개 규격" not in protected and "가상단위" not in protected and "직접 입력 품목 · 수량 2 · 현장 추가" in protected,
   "보호 배차표: 수수료표에 없는 직접 입력 품목은 이름·규격·단위를 가리고 수량만")
ok("의자 회전식 의자 2개" in protected and "<th>건별 수신 QR</th>" in protected and 'alt="1번 수거 건 QR 1/2"' in protected and "<span>2/2</span>" in protected
   and "<th>신청인</th>" not in protected and "수수료 (감면 전)" not in protected, "보호 배차표: 남은 수량(3−1), 건별 QR 여러 장, 신청인·수수료 칸 없음")
ok('colspan="5">가상 반입지 하차 · 약 1.5m³ · 10분' in protected and "일부 수거 (남은 품목)" in protected and "(재방문 남은 수량)" in protected and clean(protected),
   "보호 배차표: 하차 줄은 방문 칸 전체 폭, 재방문 표시, 빈값에 None 없음")
ok("해당 행의 QR을 읽으세요" in protected and "노선도에는 수거 위치가 표시되므로" not in protected
   and "노선도에는 수거 위치가 표시되므로" in PH.dispatch_page(sheet, protected=True, positions=True, can_issue=False, **common),
   "보호 배차표: 건별 QR 안내, 방문 위치를 노선도에 넣을 때만 업무용 주의")
paper = PH.dispatch_page({**sheet, "device_qr": False}, protected=True, positions=False, can_issue=True, **common)
ok("<th>건별 수신 QR</th>" not in paper and "visit-qr" not in paper and "팀 목록 QR을 첨부하세요" in paper and 'colspan="4"' in paper,
   "보호 배차표(등록 기기 없음): QR 칸 없이 방문번호 안내, 발급할 수 있으면 팀 목록 QR 안내")
plain = PH.dispatch_page(sheet, protected=False, positions=True, can_issue=False, **common)
ok(all(p in plain for p in (NAME, "010-0000-1234", ADDRESS, SPOT)) and "업무가 끝나면 파쇄하세요" in plain and "가상 비공개 품목 가상 비공개 규격 2가상단위 · 현장 추가" in plain,
   "일반 배차표: 이름·연락처·주소·직접 입력 품목을 담고 파쇄 안내")
ok("확정 소계 6,000원<br>단가 확인 대기" in plain and '<td class="r">1,000원</td>' in plain and 'colspan="7"' in plain and "visit-qr" not in plain and clean(plain),
   "일반 배차표: 확정 소계와 단가 확인 대기, 하차 줄 폭, 건별 QR 없음")
final = PH.dispatch_page({**sheet, "final_unload": {"label": "가상 반입지", "eta": "16:00", "minutes": 20, "volume_m3": 3}, "unload_qr_frames": ["u1"]},
                         protected=True, positions=False, can_issue=False, **common)
ok("가상 반입지 최종 하차 후 차고지 복귀 · 약 3m³ · 20분" in final and 'alt="최종 하차 QR 1/1"' in final and "최종 하차 QR을 읽으세요" in final,
   "배차표: 따로 떨어진 최종 하차 줄과 그 QR, 안내 문구")
tagged = PH.dispatch_page(sheet, protected=True, positions=False, can_issue=False, **{**common, "tag_labels": lambda stop: ["무거움", "2인"] if stop["seq"] == 1 else []})
ok(tagged.count("취급: 무거움 · 2인") == 1, "배차표: 취급 표시는 해당 방문에만")
ok(PH.dispatch_page(sheet, protected=True, positions=False, can_issue=False, history_note="확정 당시 노선 · 전체 운행 거리 12.34 km", attachment="<section>첨부</section>",
                    field_fees="<section>계산</section>", **common).count("전체 배차 기준 · 확정 당시 노선") == 1
   and "print-route-note" not in protected, "배차표: 노선 안내 줄은 기록이 있을 때만")

# ---- 배차표 주변 조각 ----
ok(PH.dispatch_history_note(None) == "" and PH.dispatch_history_note({"state": "CURRENT", "path": {"distance_km": 12.5, "source": "OSRM"}, "matrix_note": "도로",
                                                                        "estimated_legs": ["1→2", "3→4"]})
   == "확정 당시 노선 · 전체 운행 거리 12.50 km · 계산 기준 도로 · 이동시간 직선 추정 구간 1→2, 3→4", "노선 안내: 상태·거리·계산 기준·직선 추정 구간")
ok("전체 운행 추정 거리 3.00 km" in PH.dispatch_history_note({"state": "ROAD_CHANGED", "path": {"distance_km": 3, "source": "ESTIMATE"}})
   and "운행에 사용하지 마세요" in PH.dispatch_history_note({"state": "UNVERIFIED"})
   and "km" not in PH.dispatch_history_note({"state": "CURRENT", "path": {"distance_km": True}}), "노선 안내: 추정 거리 구분, 숫자가 아닌 거리는 찍지 않음")
opts = PH.dispatch_options(protected=True, positions=False, can_issue=True)
ok('aria-current="page">개인정보 보호 인쇄' in opts and "신청인 이름·연락처·주소 포함" in opts and "route=positions" in opts and "?mode=team" in opts
   and 'aria-current="page">일반 인쇄' in PH.dispatch_options(protected=False, positions=True, can_issue=False)
   and "?mode=team" not in PH.dispatch_options(protected=False, positions=True, can_issue=False), "인쇄 방식: 현재 방식 표시, 일반 인쇄에 담기는 항목 안내, 팀 목록은 발급할 수 있을 때만")
ok('data-batch="b&lt;1&gt;"' in PH.team_controls("b<1>") and "발급할 수 있습니다" in PH.team_controls(None) and 'id="issue"' not in PH.team_controls(None)
   and 'data-stamp="s1"' in PH.team_attachment("b1", "s1"), "팀 목록 QR: 발급 단추는 배차가 있을 때만, 값은 바꿔 넣음")
ok("가상 1팀 · 2026-12-03" in PH.team_page(crew="가상 1팀", work_date="2026-12-03", controls="<p>c</p>")
   and "&lt;확인&gt;" in PH.review_needed_page("<확인>", "<a>열기</a>") and "<a>열기</a>" in PH.review_needed_page("x", "<a>열기</a>")
   and 'role="alert">오류 &amp; 안내' in PH.dispatch_error_page("<nav></nav>", "오류 & 안내"), "팀 목록·재확인·오류 화면: 안내 글자는 바꿔 넣고 만든 링크는 그대로")
fees = PH.field_fees_section(sheet, calculator_url="https://example.invalid/calc#v", calculator_qr="data:calc")
ok(fees.count("<td></td>") == 28 and 'href="https://example.invalid/calc#v"' in fees and "가상 1팀 · 갱신본 2" in fees, "현장 추가품목 표: 빈 줄 4개와 계산기 QR")
ok(PH.phone_text("01000001234") == "010-0000-1234" and PH.phone_text("0621234") == "0621234" and PH.phone_text(None) == "" and PH.won(None) == "미확정" and PH.won(0) == "0원",
   "연락처 구분선과 금액 표기")
print(f"\n통과 {passed()}개")
