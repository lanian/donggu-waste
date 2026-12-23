"""시험용 서버와 잠금 풀기: 휴대폰 앱 정적 서버, 임시 자료 폴더의 PC 서버, PIN 잠금 해제 (가상 자료).

  with mobile_server() as url: ...        # web/ 을 그대로 내주는 서버
  with pc_server() as url: ...            # 임시 암호화 DB로 띄운 PC 서버(끝나면 프로세스·폴더 정리)
  with frozen_server(exe) as url: ...     # 빌드한 배포 EXE 로 띄운 PC 서버(Windows, 출시 전 점검용)
  unlock(page)                            # PIN 입력 화면을 PIN 으로 연다
ROOT 를 바꾸면 그 뒤에 띄우는 서버가 그 폴더의 web/·pc/ 를 쓴다(배포본 확인용).
"""
from __future__ import annotations

import contextlib
import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from functools import partial
from pathlib import Path

from playwright.sync_api import expect

ROOT = Path(__file__).resolve().parent.parent.parent
PIN = "246810"


@contextlib.contextmanager
def mobile_server():
    class Quiet(http.server.SimpleHTTPRequestHandler):
        # Windows MIME 등록값(.js=text/plain)에 좌우되지 않게 한다.
        extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                          ".js": "text/javascript", ".mjs": "text/javascript"}

        def log_message(self, *args):
            pass

    class MobileHTTPServer(http.server.ThreadingHTTPServer):
        # 초기 ES 모듈의 동시 연결을 받는다. Windows에서는 기본 대기열 5개가 차면
        # 서버가 살아 있어도 연결이 거부되어 정적 import가 중단될 수 있다.
        request_queue_size = 128

    srv = MobileHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(ROOT / "web")))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join()


def unlock(page):
    page.get_by_placeholder("PIN", exact=True).fill(PIN)
    page.get_by_role("button", name="잠금 해제", exact=True).click()
    expect(page.get_by_placeholder("PIN", exact=True)).to_have_count(0)


def cleanup_workdir(directory):
    """종료 직후의 Windows 공유 위반만 짧게 다시 시도한다. 다른 오류는 숨기지 않는다."""
    expected = Path(directory.name).absolute()
    if expected.resolve() != expected or expected.parent != Path(tempfile.gettempdir()).resolve() or not expected.name.startswith('dg-review-ui-'):
        raise AssertionError('시험 작업 폴더의 정리 경로가 바뀌었습니다')
    for attempt in range(5):
        try:
            directory.cleanup()
            return
        except PermissionError as e:
            if os.name != 'nt' or getattr(e, 'winerror', None) != 32 or attempt == 4:
                raise
            time.sleep(0.05 * 2 ** attempt)  # 50+100+200+400ms, 최대 0.75초


@contextlib.contextmanager
def review_workdir():
    directory = tempfile.TemporaryDirectory(prefix='dg-review-ui-')
    try:
        yield directory.name
    except BaseException as original:
        try:
            cleanup_workdir(directory)
        except BaseException as cleanup:
            raise BaseExceptionGroup('회귀 시험과 작업 폴더 정리가 모두 실패했습니다', [original, cleanup]) from None
        raise
    else:
        cleanup_workdir(directory)


def stop_pc_server(process):
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        # venv 실행기와 실제 Python을 종료 전에 찾아 핸들을 잡는다. PID 재사용과 종료 지연을 구별할 수 있다.
        script = f"""$ErrorActionPreference = 'Stop'
        [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
        $owned = @({process.pid}); $frontier = @({process.pid})
        while ($frontier.Count) {{
            $next = @()
            foreach ($serverParent in $frontier) {{
                $next += @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$serverParent" | ForEach-Object {{ [int]$_.ProcessId }})
            }}
            $frontier = @($next | Where-Object {{ $_ -notin $owned }})
            $owned += $frontier
        }}
        ConvertTo-Json -InputObject @($owned) -Compress"""
        result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
                                check=True, capture_output=True, text=True, encoding='utf8', timeout=10)
        owned = json.loads(result.stdout)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel.TerminateProcess.restype = wintypes.BOOL
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handles = []
        try:
            for pid in owned:
                handle = kernel.OpenProcess(0x00100001, False, pid)  # SYNCHRONIZE | PROCESS_TERMINATE
                if not handle:
                    error = ctypes.get_last_error()
                    if error == 87:  # 열기 전에 이미 종료된 프로세스
                        continue
                    raise ctypes.WinError(error)
                handles.append((pid, handle))
            for pid, handle in reversed(handles):
                if kernel.WaitForSingleObject(handle, 0) == 0x102 and not kernel.TerminateProcess(handle, 1):
                    error = ctypes.get_last_error()
                    # 자식 종료를 따라 실행기가 막 끝난 경우는 아래 핸들 대기에서 확인한다.
                    if kernel.WaitForSingleObject(handle, 0) != 0:
                        raise ctypes.WinError(error)
            deadline = time.monotonic() + 5
            for pid, handle in handles:
                result = kernel.WaitForSingleObject(handle, max(0, int((deadline - time.monotonic()) * 1000)))
                if result != 0:
                    raise AssertionError(f'회귀 시험 PC 프로세스 {pid}의 종료를 확인하지 못했습니다 (대기 결과 {result})')
        finally:
            for _, handle in handles:
                kernel.CloseHandle(handle)
    elif process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


@contextlib.contextmanager
def pc_server():
    with review_workdir() as work:
        env = {**os.environ, "DG_STATE": str(Path(work) / "state"), "DG_OUT": str(Path(work) / "out"),
               "DG_DB_KEY": "test-db-key-not-for-production", "DG_NO_SCHEDULER": "1"}
        subprocess.run([sys.executable, str(ROOT / "pc/pc_tool.py"), "init"], env=env, check=True, capture_output=True)
        with socket.socket() as sk:
            sk.bind(("127.0.0.1", 0))
            port = sk.getsockname()[1]
        url = f"http://127.0.0.1:{port}/"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with (Path(work) / "server.log").open("w", encoding="utf8") as log:
            process = subprocess.Popen([sys.executable, str(ROOT / "pc/pc_tool.py"), "serve", "--port", str(port)],
                                       env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                for _ in range(100):
                    if process.poll() is not None:
                        raise AssertionError("회귀 시험 PC 서버가 종료되었습니다")
                    try:
                        with opener.open(url, timeout=1):
                            break
                    except OSError:
                        time.sleep(0.1)
                else:
                    raise AssertionError("회귀 시험 PC 서버가 시작하지 못했습니다")
                yield url
            except BaseException as original:
                try:
                    stop_pc_server(process)
                except BaseException as shutdown:
                    raise BaseExceptionGroup('회귀 시험과 PC 서버 종료가 모두 실패했습니다', [original, shutdown]) from None
                raise
            else:
                stop_pc_server(process)


@contextlib.contextmanager
def frozen_server(exe):
    """빌드한 배포 EXE 를 Python 없는 PATH·임시 자료 폴더에서 띄운 PC 서버. 새 화면 자산·암호화 DB·정상 종료까지 확인한다."""
    with tempfile.TemporaryDirectory(prefix="dg reports bundle ") as directory:
        state = Path(directory) / "state"
        env = {**os.environ, "DG_STATE": str(state), "DG_OUT": str(Path(directory) / "out"),
               "DG_NO_SCHEDULER": "1", "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
        for name in ("DG_DB_KEY", "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
            env.pop(name, None)
        env["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32") + ";" + os.environ["SystemRoot"]
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        url = f"http://127.0.0.1:{port}/"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with (Path(directory) / "process.log").open("w", encoding="utf-8") as log:
            process = subprocess.Popen([str(exe), "--desktop-child", "--state", str(state), "--port", str(port)],
                env=env, cwd=directory, stdin=subprocess.PIPE, stdout=log, stderr=log, text=True, encoding="utf-8")
            try:
                process.stdin.write(json.dumps({"key": "reports-bundle-test-only-123"}) + "\n")
                process.stdin.flush()
                until = time.monotonic() + 30
                while time.monotonic() < until:
                    assert process.poll() is None, (Path(directory) / "process.log").read_text(encoding="utf-8")
                    try:
                        request = urllib.request.Request(url + "api/state", headers={"X-DG-CSRF": "1"})
                        with opener.open(request, timeout=1) as response:
                            assert json.load(response)["setup_needed"] is True
                        break
                    except OSError:
                        time.sleep(.1)
                else:
                    raise AssertionError("배포 서버 준비 시간 초과")
                for name in ("pc.js", "pc.css", "doc.css", "screens/home.js", "screens/request.js", "screens/reports.js", "screens/numbered_labels.js", "screens/label_usage.js", "screens/label_stock.js", "screens/official_forms.js"):
                    with opener.open(url + name, timeout=10) as response:
                        assert response.read() == (ROOT / "pc/ui" / name).read_bytes(), "과거 배포 자산: " + name
                yield url
                assert (state / "pc.db").read_bytes()[:16] != b"SQLite format 3\0"
            finally:
                if process.poll() is None:
                    process.stdin.write(json.dumps({"command": "stop"}) + "\n")
                    process.stdin.flush()
                process.stdin.close()
                try:
                    code = process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
                    raise
                assert code == 0, f"배포 서버 종료 코드 {code}"
                assert (state / "pc.db").is_file()
