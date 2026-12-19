"""자정 넘김 방지 도우미(tests/kst_midnight.py)의 기다림 계산. 실제로 기다리지는 않는다."""
from __future__ import annotations

from datetime import datetime, timezone

from kst_midnight import KST, SETTLE_S, wait_past_midnight, wait_seconds

passed = 0


def ok(cond, name):
    global passed
    if not cond:
        raise AssertionError("실패: " + name)
    passed += 1
    print("  ✓", name)


def kst(hour, minute, second=0):
    return datetime(2026, 11, 21, hour, minute, second, tzinfo=KST)


ok(wait_seconds(kst(14, 0), 6) == 0, "낮에는 기다리지 않음")
ok(wait_seconds(kst(23, 53, 59), 6) == 0, "자정까지 6분 1초: 기다리지 않음")
ok(wait_seconds(kst(23, 54), 6) == 360 + SETTLE_S, "자정까지 꼭 6분: 자정 뒤 여유까지 기다림")
ok(wait_seconds(kst(23, 59, 30), 6) == 30 + SETTLE_S, "자정 30초 전: 30초와 여유만큼 기다림")
ok(wait_seconds(kst(0, 0), 6) == 0 and wait_seconds(kst(0, 0, 1), 6) == 0, "자정이 막 지났으면 기다리지 않음")
# 실제로 실패했던 CI 실행의 시작 시각(협정 세계시 14:57:05 = 한국 23:57:05)
utc = datetime(2026, 11, 21, 14, 57, 5, tzinfo=timezone.utc)
ok(wait_seconds(utc, 6) == 175 + SETTLE_S, "다른 시간대로 받은 시각도 한국 시간으로 계산")
ok(wait_seconds(kst(23, 57), 2) == 0 and wait_seconds(kst(23, 58), 2) == 120 + SETTLE_S, "여유 시간을 바꿀 수 있음")

slept = []
ok(wait_past_midnight(6, "가상 시험", now=kst(23, 58), sleep=slept.append) == 120 + SETTLE_S and slept == [120 + SETTLE_S],
   "자정이 가까우면 계산한 만큼 한 번 기다림")
slept.clear()
ok(wait_past_midnight(6, "가상 시험", now=kst(9, 0), sleep=slept.append) == 0 and slept == [], "멀면 바로 시작")
print(f"\n통과 {passed}개")
