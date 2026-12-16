"""시험 파일이 실제로 어디선가 실행되는지 대조한다 (CI 워크플로 · package.json · 그 둘이 실행하는 시험의 하위 실행).

0.14.44에 추가한 USB 등록 시험 세 파일과 0.14.42의 인쇄 도로명 시험은 어느 목록에도 들어가지 않아 한 번도 자동 실행되지 않았다.
그중 하나는 `if __name__ == "__main__":` 실행 문장도 없어서 손으로 `python tests/x.py`를 해도 시험 0개로 "통과"했다.
이 검사는 두 가지를 실패로 본다.

1. 실행 경로가 없는 시험 파일: tests/test_*.py · tests/e2e*.py · tests/*.test.mjs 가운데
   ci.yml·package.json이 직접 실행하지 않고, 실행되는 다른 시험이 하위 프로세스로 부르지도 않는 파일.
   (다른 시험이 `from test_x import 도우미`로 가져다 쓰는 것은 실행이 아니다 — 그 파일의 시험은 돌지 않는다.)
2. unittest 시험(TestCase)을 담았는데 실행 문장이 없는 파일.

일부러 자동 실행하지 않는 시험은 아래 MANUAL에 이유와 함께 적는다.

실행: python tools/check_test_lists.py   (문제가 없으면 0, 있으면 목록을 보이고 1)
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
CI = ROOT / ".github" / "workflows" / "ci.yml"
PACKAGE = ROOT / "package.json"

# 자동 실행하지 않는 것으로 정한 시험과 그 이유 (docs/배포·운영.md 의 수동 점검 절차)
MANUAL = {
    "test_dong_work_bundle.py": "배포 실행 파일(EXE)이 있어야 함 — 출시 전 수동 점검",
    "test_reports_labels_bundle.py": "배포 실행 파일(EXE)이 있어야 함 — 출시 전 수동 점검 (frozen_server 도우미는 다른 시험이 가져다 씀)",
}


def candidates() -> list[Path]:
    return sorted({*TESTS.glob("test_*.py"), *TESTS.glob("e2e*.py"), *TESTS.glob("*.test.mjs")})


def _mentions(text: str, file_name: str, *, bare_ok: bool) -> bool:
    """text 안에 그 시험 파일을 실행 대상으로 적었는가. bare_ok면 확장자 없는 이름(CI 행렬의 suite 값)도 인정한다."""
    stem = file_name.removesuffix(".py")
    pattern = re.escape(file_name) if not bare_ok or file_name.endswith(".mjs") else rf"{re.escape(stem)}(?:\.py)?"
    return re.search(rf"(?<![\w.]){pattern}(?![\w])", text) is not None


def reachable(files: list[Path]) -> set[str]:
    """ci.yml·package.json에서 출발해 하위 프로세스로 실행되는 시험까지 따라간 이름 집합."""
    roots = CI.read_text(encoding="utf-8"), PACKAGE.read_text(encoding="utf-8")
    names = [f.name for f in files]
    seen = {n for n in names if _mentions(roots[0], n, bare_ok=True) or _mentions(roots[1], n, bare_ok=False)}
    queue = list(seen)
    while queue:
        text = (TESTS / queue.pop()).read_text(encoding="utf-8")
        for n in names:
            if n not in seen and _mentions(text, n, bare_ok=False):  # 하위 실행은 "test_x.py"처럼 파일 이름으로 부른다
                seen.add(n)
                queue.append(n)
    return seen


def missing_entry(path: Path) -> bool:
    """unittest 시험을 담았는데 `python tests/x.py`로 실행하면 아무 시험도 돌지 않는 파일."""
    if path.suffix != ".py":
        return False
    text = path.read_text(encoding="utf-8")
    return "TestCase" in text and "__name__" not in text


def problems() -> list[str]:
    files = candidates()
    run = reachable(files)
    out = [f"실행 경로 없음: tests/{f.name} — ci.yml(단위 시험 단계 또는 e2e 행렬)이나 package.json에 넣으세요"
           for f in files if f.name not in run and f.name not in MANUAL]
    out += [f"실행 문장 없음: tests/{f.name} — 끝에 `if __name__ == \"__main__\": unittest.main()`을 넣으세요 (없으면 시험 0개로 통과)"
            for f in files if missing_entry(f)]
    out += [f"MANUAL에 적혔지만 없는 파일: tests/{n}" for n in MANUAL if not (TESTS / n).exists()]
    return out


def main() -> int:
    found = problems()
    for line in found:
        print(line)
    if found:
        return 1
    print(f"시험 파일 {len(candidates())}개 모두 실행 경로가 있음 (수동 {len(MANUAL)}개 제외)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
