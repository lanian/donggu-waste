"""스크립트형 시험의 확인 한 줄: 조건이 거짓이면 그 자리에서 멈추고, 참이면 통과 수를 센다.

  ok(값 == 기대, "무엇을 확인했는지")   # 실패하면 AssertionError("실패: …")
  print(f"통과 {passed()}개")           # 지금까지 통과한 확인 수
"""
from __future__ import annotations

import sys

_passed = 0


def _mark() -> str:
    """통과 표시. 콘솔 인코딩이 ✓ 를 못 쓰면(PYTHONUTF8 없이 띄운 Windows 콘솔) 글자로 바꿔 출력 오류를 피한다."""
    try:
        "✓".encode(sys.stdout.encoding or "utf-8")
        return "✓"
    except (UnicodeEncodeError, LookupError):
        return "OK"


MARK = _mark()


def ok(condition, message):
    global _passed
    if not condition:
        raise AssertionError("실패: " + str(message))
    _passed += 1
    print(" ", MARK, message, flush=True)


def passed() -> int:
    return _passed
