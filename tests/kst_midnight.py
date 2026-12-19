"""한국 시간 자정을 시험 도중에 넘기지 않게 한다 (시험 공용 도우미).

화면 시험은 시작할 때의 '오늘'로 접수·배정·목록을 만들고, PC 서버와 브라우저는 그때그때 실제 시계로 '오늘'을 정한다.
시험이 자정을 걸치면 두 '오늘'이 갈려 "오늘 현황 0건"·"지난 날짜 목록" 같은, 코드와 무관한 실패가 난다
(2026-11-21 23:57에 시작한 CI의 e2e_pc가 00:01에 그렇게 실패했고 다시 돌리자 통과했다).
자정까지 남은 시간이 시험 한 번에 걸리는 시간보다 짧으면 자정이 지날 때까지 기다렸다가 시작한다.

  시험 안에서:  from kst_midnight import wait_past_midnight; wait_past_midnight(10, "PC 화면 시험")
  CI 단계에서:  python tests/kst_midnight.py --margin-min 6
"""
from __future__ import annotations

import argparse
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
SETTLE_S = 5  # 자정이 지난 뒤 조금 더 기다리는 여유(초)


def wait_seconds(now: datetime, margin_min: float) -> float:
    """now(시간대가 있는 시각)에 시작하려 할 때 기다려야 할 초. 자정까지 margin_min분 넘게 남았으면 0."""
    local = now.astimezone(KST)
    midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    left = (midnight - local).total_seconds()
    return left + SETTLE_S if left <= margin_min * 60 else 0.0


def wait_past_midnight(margin_min: float = 6, what: str = "시험", *, now: datetime | None = None, sleep=time.sleep) -> float:
    """자정이 가까우면 알리고 기다린다. 기다린 초를 돌려준다(기다리지 않았으면 0)."""
    seconds = wait_seconds(now or datetime.now(KST), margin_min)
    if seconds:
        print(f"한국 시간 자정까지 {margin_min:g}분이 남지 않았습니다. {what}: 날짜가 바뀐 뒤 시작하려고 {seconds:.0f}초 기다립니다.", flush=True)
        sleep(seconds)
    return seconds


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="한국 시간 자정 직전이면 자정이 지날 때까지 기다린다.")
    parser.add_argument("--margin-min", type=float, default=6, help="자정까지 이 시간(분) 이하로 남았으면 기다린다")
    wait_past_midnight(parser.parse_args().margin_min)
