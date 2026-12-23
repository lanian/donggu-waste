"""실행 앱의 관리 명령: 백업 복원·자동 백업 복원·관리자 비밀번호 재설정.

    Donggu-PC.exe restore <백업.dgbak>
    Donggu-PC.exe restore-auto <자동백업.dgabk> --key <개인키.pem>
    Donggu-PC.exe reset-admin [--username admin]

실행 앱이 고른 자료 폴더(desktop.json)와 같은 DB 키(Windows 자격 증명 관리자)를 그대로 쓴다. 그래서 실행 앱만 설치한
PC에서도 소스 폴더·Python 환경 없이 복구할 수 있고, 다른 자료 폴더의 장부를 고치는 일이 없다.
실행 앱은 창 없는 프로그램이라 물음과 결과는 대화 상자로 보여 준다. `--report 파일`을 주면 대화 상자를 열지 않고
결과를 JSON으로 남긴다(자동 점검용. 비밀번호는 DG_BACKUP_PASS·DG_NEW_PASS, 확인은 --yes).
실제 일은 명령줄 도구(pc_tool)와 같은 함수가 한다.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from desktop_runtime import APP_TITLE, instance_mutex_name, load_state_choice, resolve_db_key

COMMANDS = ("restore", "restore-auto", "reset-admin")
OK, FAILED, USAGE, CANCELLED = 0, 1, 2, 3
CODES = {OK: "done", FAILED: "failed", USAGE: "usage", CANCELLED: "cancelled"}
TITLE = APP_TITLE + " 관리"
USAGE_TEXT = """사용법 (업무 창을 종료한 뒤 실행하세요)

Donggu-PC.exe restore <백업 파일.dgbak>
Donggu-PC.exe restore-auto <자동 백업 파일.dgabk> --key <백업 개인키.pem>
Donggu-PC.exe reset-admin [--username 관리자아이디]

공통: --state <자료 폴더> (실행 앱이 쓰는 폴더가 아닌 곳을 고칠 때만), --yes (확인 물음 생략)
복원: --osrm-pack <기준 도로 팩 폴더> (주지 않으면 실행 앱에 들어 있는 도로 팩)"""
RUNNING = "실행 앱(업무 창)이 켜져 있습니다. 알림 영역 아이콘까지 완전히 종료한 뒤 다시 실행하세요. 바뀐 것은 없습니다."
NOTHING_CHANGED = "취소했습니다. 바뀐 것은 없습니다."


class _Usage(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # 창 없는 프로그램이라 stderr로 끝내지 않고 안내문으로 돌려준다
        raise _Usage(message)


def _arguments(argv):
    parser = _Parser(prog="Donggu-PC.exe", add_help=False)
    commands = parser.add_subparsers(dest="command", required=True)
    common = _Parser(add_help=False)
    common.add_argument("--state")
    common.add_argument("--yes", action="store_true")
    common.add_argument("--report", type=Path)
    restore = commands.add_parser("restore", parents=[common], add_help=False)
    restore.add_argument("file", type=Path)
    restore.add_argument("--osrm-pack", type=Path)
    auto = commands.add_parser("restore-auto", parents=[common], add_help=False)
    auto.add_argument("file", type=Path)
    auto.add_argument("--key", type=Path, required=True)
    auto.add_argument("--osrm-pack", type=Path)
    reset = commands.add_parser("reset-admin", parents=[common], add_help=False)
    reset.add_argument("--username", default="admin")
    return parser.parse_args(argv)


def app_running(port) -> bool:
    """이 포트의 실행 앱 창이 열려 있는지(창이 잡는 이름 붙은 뮤텍스). Windows가 아니면 알 수 없어 False."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenMutexW(0x00100000, False, instance_mutex_name(port))  # SYNCHRONIZE
    if not handle:
        return False
    kernel.CloseHandle(handle)
    return True


def _port() -> int:
    try:
        from desktop_connection import resolve_profile
        return resolve_profile({}).port
    except Exception:
        return 8765  # 접속 설정을 읽지 못해도 복구 명령은 기본 포트의 창만 확인하고 진행한다


def run(argv, ui, *, running=None) -> tuple[int, str]:
    """명령 하나를 실행하고 (종료 코드, 안내문)을 돌려준다. ui는 confirm(문구)·secret(이름, twice=)·busy(문구)를 가진다.
    안내문에는 비밀번호·키·원시 오류 문구를 넣지 않는다."""
    try:
        args = _arguments(list(argv))
    except _Usage:
        return USAGE, USAGE_TEXT
    restoring = args.command != "reset-admin"
    for path, what in ((getattr(args, "file", None), "백업 파일"), (getattr(args, "key", None), "백업 개인키 파일")):
        if path is not None and not path.is_file():
            return FAILED, f"{what}을 찾을 수 없습니다: {path}"
    if restoring and (running or app_running)(_port()):
        return FAILED, RUNNING
    state = Path(load_state_choice(args.state)).resolve()
    database = state / "pc.db"
    if not restoring and not database.exists():
        return FAILED, f"이 자료 폴더에 업무 DB가 없습니다: {state}"
    if restoring and not args.yes and not ui.confirm(
            f"자료 폴더의 업무 DB를 이 백업으로 바꿉니다.\n\n자료 폴더: {state}\n백업 파일: {args.file.name}\n\n"
            "지금 DB는 지우지 않고 같은 폴더에 pc.db.before-restore-… 이름으로 보관합니다. 계속할까요?"):
        return CANCELLED, NOTHING_CHANGED
    os.environ.update(DG_STATE=str(state), DG_OUT=str(state / "out"))
    from dgpc import store
    if not store.ENCRYPTED:
        return FAILED, "이 프로그램에 DB 암호화 구성요소가 없습니다. 배포본을 다시 설치하세요."
    key = resolve_db_key(not database.exists(), lambda new: ui.secret("DB 키(비밀번호)"))
    if not key:
        return CANCELLED, NOTHING_CHANGED
    # 실행 앱의 서버와 같게: 키는 이 프로세스 메모리에만 두고 환경 변수·콘솔 입력을 쓰지 않는다.
    store.db_key = lambda create=False: key
    store._keyring_get = lambda: None
    import pc_tool
    from dgpc.core import UserError
    try:
        if args.command == "reset-admin":
            if not pc_tool.admin_exists(args.username):
                return FAILED, pc_tool.NO_ADMIN
            password = os.environ.get("DG_NEW_PASS") or ui.secret("새 임시 비밀번호(10자 이상)", twice=True)
            if not password:
                return CANCELLED, NOTHING_CHANGED
            return OK, pc_tool.reset_admin(args.username, password) + "\n실행 앱이 켜져 있으면 종료했다가 다시 시작하세요(로그인 잠금이 함께 풀립니다)."
        password = os.environ.get("DG_BACKUP_PASS") or ui.secret("백업 비밀번호" if args.command == "restore" else "백업 개인키 보호 비밀번호")
        if not password:
            return CANCELLED, NOTHING_CHANGED
        pack = args.osrm_pack
        if pack is None:
            from desktop_osrm import bundled_pack_dir
            pack = bundled_pack_dir()
        ui.busy("복원하고 있습니다. 창을 닫지 말고 기다리세요.")
        if args.command == "restore":
            lines = pc_tool.restore_backup(args.file, password, pack)
        else:
            lines = pc_tool.restore_auto_backup(args.file, args.key, password, pack)
        return OK, "\n".join(lines + [f"자료 폴더: {state}", "실행 앱을 다시 시작해 접수 내용을 확인하세요."])
    except (ValueError, UserError) as error:  # 업무 함수가 사용자에게 보여 주려고 쓴 문구
        return FAILED, str(error)
    except OSError as error:
        return FAILED, f"파일을 읽거나 쓰지 못했습니다({type(error).__name__}). 파일 위치와 자료 폴더 권한을 확인하세요."
    except Exception as error:  # 키가 다르거나 DB가 손상된 경우 등. 원시 오류 문구는 보이지 않는다.
        return FAILED, f"업무 DB를 열거나 고치지 못했습니다({type(error).__name__}). DB 키와 자료 폴더를 확인하세요: {state}"


class Dialogs:
    """대화 상자로 묻고 알린다(창 없는 실행 파일용)."""

    def __init__(self):
        import tkinter as tk
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(TITLE)
        self.root.attributes("-topmost", True)
        self.wait = None

    def confirm(self, text):
        from tkinter import messagebox
        return bool(messagebox.askyesno(TITLE, text, default="no", icon="warning", parent=self.root))

    def secret(self, label, twice=False):
        from tkinter import messagebox, simpledialog
        while True:
            value = simpledialog.askstring(TITLE, label, show="*", parent=self.root)
            if not value or not twice:
                return value
            if simpledialog.askstring(TITLE, label + " 한 번 더", show="*", parent=self.root) == value:
                return value
            messagebox.showwarning(TITLE, "두 번 입력한 값이 다릅니다. 다시 입력하세요.", parent=self.root)

    def busy(self, text):
        import tkinter as tk
        self.wait = tk.Toplevel(self.root)
        self.wait.title(TITLE)
        self.wait.attributes("-topmost", True)
        self.wait.protocol("WM_DELETE_WINDOW", lambda: None)
        tk.Label(self.wait, text=text, padx=28, pady=22).pack()
        self.wait.update()

    def show(self, code, message):
        from tkinter import messagebox
        if self.wait is not None:
            self.wait.destroy()
        if code == OK:
            messagebox.showinfo(TITLE, message, parent=self.root)
        elif code != CANCELLED:
            messagebox.showerror(TITLE, message, parent=self.root)
        self.root.destroy()


class Headless:
    """대화 상자 없이: 물음에는 답하지 않는다(확인은 --yes, 비밀번호는 환경 변수로만)."""

    def confirm(self, text):
        return False

    def secret(self, label, twice=False):
        return None

    def busy(self, text):
        pass


def _report_path(argv):
    for index, value in enumerate(argv):
        if value == "--report" and index + 1 < len(argv):
            return Path(argv[index + 1])
        if value.startswith("--report="):
            return Path(value.split("=", 1)[1])
    return None


def main(argv) -> int:
    report = _report_path(argv)
    if report is not None:
        code, message = run(argv, Headless())
        temporary = report.with_name(report.name + ".tmp")
        temporary.write_text(json.dumps({"ok": code == OK, "code": CODES[code], "message": message}, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temporary, report)
        return code
    ui = Dialogs()
    code, message = run(argv, ui)
    ui.show(code, message)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
