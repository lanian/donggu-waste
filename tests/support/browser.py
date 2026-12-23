"""화면 시험용 브라우저 실행: CHROME 환경변수의 브라우저, 없으면 Playwright 가 내려받은 Chromium.

  with sync_playwright() as pw:
      browser = launch_browser(pw)              # 창 없이 실행(기본)
      browser = launch_browser(pw, args=[...])  # 그 밖의 인자는 chromium.launch 에 그대로 넘긴다
      pw.chromium.launch_persistent_context(폴더, executable_path=browser_path(pw), ...)
"""
from __future__ import annotations

import os


def browser_path(pw) -> str:
    """시험이 쓸 브라우저 실행 파일. launch_persistent_context 처럼 직접 넘겨야 하는 곳에서만 쓴다."""
    return os.environ.get("CHROME") or pw.chromium.executable_path


def launch_browser(pw, **options):
    return pw.chromium.launch(executable_path=browser_path(pw), **options)
