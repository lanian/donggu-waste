"""동구 PC 실행 앱: 준비 상태·자료 위치·업무 화면·정상 종료를 하나의 창에서 관리."""
from __future__ import annotations

import argparse
import ctypes
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import webbrowser

from desktop_runtime import (APP_TITLE, ChildStartError, DesktopController, DesktopError, child_exit_code, child_main,
                             create_shortcut, has_saved_configuration, instance_mutex_name, load_state_choice,
                             report_child_failure, resolve_db_key, save_state_choice)

# 실행 앱이 띄우지 않은 기존 서버의 주기 점검 간격. 점검은 /api/state 하나만 GET 하며(업무 화면 파일 전체는 시작·수동
# 재연결 확인 때만), 서버 접속 기록이 점검 요청으로 넘치지 않게 15초 이상으로 둔다.
EXISTING_CHECK_SECONDS = 15.0
NEW_DATABASE_DECLINED = ("새 DB를 만들지 않았습니다. 기존 자료 폴더를 옮겼거나 외장 드라이브가 빠졌다면 ‘자료 폴더 선택’에서 "
                         "기존 자료 폴더를 고르세요. 기존 자료는 바꾸지 않았습니다.")


def new_database_allowed(ask, *, directory=None):
    """pc.db가 없는 폴더에 새 DB를 만들어도 되는지. 첫 설치(실행 앱 설정 파일 없음)는 그대로 허용하고,
    이미 설정이 저장된 PC면 사용자 확인(ask)을 받아야 한다. 폴더를 옮긴 뒤 빈 새 DB로 조용히 시작하지 않게 한다."""
    return not has_saved_configuration(directory) or bool(ask())


def launcher_command(state, profile):
    from desktop_connection import profile_arguments
    if getattr(sys, "frozen", False):
        command = [sys.executable]
    else:
        interpreter = Path(sys.executable)
        windowed = interpreter.with_name("pythonw.exe")
        command = [str(windowed if os.name == "nt" and windowed.is_file() else interpreter), str(Path(__file__).resolve())]
    return command + ["--state", str(state)] + profile_arguments(profile)


def open_browser(url, on_error):
    try:
        if webbrowser.open(url):
            return True
    except Exception:
        pass
    on_error("브라우저를 열지 못했습니다. 접속 주소를 복사해 브라우저에 붙여 넣거나 ‘업무 시작’을 다시 누르세요.\n" + url)
    return False


def resolve_initial_profile(options):
    from desktop_connection import ConnectionProfile, normalize_url, resolve_profile
    try:
        profile = resolve_profile(options)
        if profile.mode not in {"local", "lan"} or type(profile.port) is not int or not 1 <= profile.port <= 65535:
            raise ValueError("invalid profile")
        normalize_url(profile.url)
        return profile, None
    except (ValueError, TypeError):
        explicit_port = getattr(options, "port", None)
        port = explicit_port if type(explicit_port) is int and 1 <= explicit_port <= 65535 else 8765
        return ConnectionProfile(port=port), "저장된 접속 설정을 읽지 못했습니다. 서버를 시작하지 않았습니다. ‘접속 설정’에서 확인 후 저장하세요."


def main():
    import desktop_maintenance
    if len(sys.argv) > 1 and sys.argv[1] in desktop_maintenance.COMMANDS:
        # 백업 복원·관리자 재설정: 업무 창을 열지 않고 그 일만 하고 끝낸다.
        return desktop_maintenance.main(sys.argv[1:])
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument("--desktop-child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--state")
    parser.add_argument("--port", type=int)
    parser.add_argument("--mode", choices=("local", "lan"))
    for option in ("host", "hostname", "cert", "key", "allow"):
        parser.add_argument("--" + option)
    parser.add_argument("--check-connection", nargs="?", const="", metavar="URL", help="자료를 열지 않고 이 PC에서 접속만 점검")
    parser.add_argument("--check-output", type=Path, metavar="JSON", help="점검 창 대신 안전한 JSON 보고서를 지정 파일에 저장")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if args.check_output is not None and args.check_connection is None:
        parser.error("--check-output은 --check-connection URL과 함께 사용하세요.")
    if args.check_connection is not None:
        if args.check_output is not None:
            from desktop_check import connection_check_report
            try:
                result = connection_check_report(args.check_connection, args.check_output)
                return 0 if result.get("code") == "ready" else 1
            except ValueError:
                return 2
        from desktop_check import connection_check_main
        return connection_check_main(args.check_connection)
    from desktop_connection import ConfigurationDamaged, ConnectionProfile, save_profile, validate_profile
    from desktop_diagnostics import DiagnosticSnapshot, collect_diagnostics, diagnostics_text, save_report
    profile, profile_error = resolve_initial_profile(args)
    args.port = profile.port
    state = load_state_choice(args.state)
    if args.desktop_child:
        if profile_error:
            report_child_failure("profile")
            return child_exit_code("profile")
        try:
            return child_main(state, args.port, connection=profile)
        except ChildStartError as error:
            # 분류는 child_main이 부모의 오류 로그에 남겼다. 부모는 종료 코드로 안내를 고른다.
            return child_exit_code(error.code)

    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog
    from desktop_tray import DesktopTray
    from desktop_view import DesktopView, edit_connection_profile
    from dgpc import __version__

    mutex = None
    if os.name == "nt":
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.CreateMutexW.restype = wintypes.HANDLE
        mutex = kernel.CreateMutexW(None, False, instance_mutex_name(args.port))
        if ctypes.get_last_error() == 183:
            user = ctypes.WinDLL("user32", use_last_error=True)
            user.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
            user.FindWindowW.restype = wintypes.HWND
            user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user.SetForegroundWindow.argtypes = [wintypes.HWND]
            window = user.FindWindowW(None, APP_TITLE)
            if window:
                user.ShowWindow(window, 9)
                user.SetForegroundWindow(window)
            # 창이 아직 만들어지지 않았어도 서버 초기화를 두 번 시작하지 않는다.
            return 0

    root = tk.Tk()
    root.title(APP_TITLE)
    try:
        from dgpc.paths import resource_root
        root.iconphoto(True, tk.PhotoImage(file=str(resource_root() / "web" / "icons" / "icon-192.png")))
    except (ImportError, OSError, tk.TclError):
        pass
    root.geometry("680x480")
    root.minsize(560, 400)
    events = queue.Queue()
    def new_controller(selected):
        # 기존 local 생성자/시험 fixture 계약도 유지한다.
        return (DesktopController(selected, profile.port, connection=profile) if profile.mode == "lan"
                else DesktopController(selected, profile.port))

    controller = new_controller(state)
    busy = False
    closing = False
    prompting = False  # 비밀번호 입력 창을 띄우는 중(창이 아직 입력을 잡기 전 포함)
    stop_requested = False
    operation_epoch = 0
    existing_probe = False
    existing_failures = 0
    next_existing_check = 0.0
    diagnostic_epoch = 0
    diagnostic_running = False
    last_report = None
    last_connection_info = None
    pending_restart = None
    tray = DesktopTray(root, APP_TITLE, on_exit=lambda: stop(True),
                       on_error=lambda detail: messagebox.showerror(APP_TITLE, detail, parent=root))
    view = DesktopView(root, __version__, callbacks={
        "open": lambda: open_work(), "retry": lambda: begin(), "reconnect": lambda: reconnect(), "password": lambda: begin(True),
        "stop": lambda: stop(), "folder": lambda: select_folder(), "shortcut": lambda: shortcut(),
        "minimize": tray.minimize,
        "connection_settings": lambda: connection_settings(), "diagnose": lambda: diagnose(),
        "copy_url": lambda: copy_url(), "open_logs": lambda: open_logs(),
        "save_report": lambda: export_report(), "connection_checker": lambda: connection_checker(),
    })
    view.pack(fill="both", expand=True)
    view.set_path(state)
    open_button, retry_button, password_button = view.primary_button, view.retry_button, view.password_button
    stop_button, folder_button = view.stop_button, view.folder_button

    def refresh_operations():
        nonlocal last_connection_info
        inactive = busy or closing or stop_requested
        reusable = controller.status == "existing"
        connection_info = {
            "mode_label": "같은 기관망 · HTTPS" if profile.mode == "lan" else "이 PC에서만 접속",
            "url": controller.url, "peer_url": profile.advertised_url if profile.mode == "lan" else "",
            "note": ("기존 서버 사용 중: 실제 접속 설정·자료 폴더는 이 창에서 확인하지 못했습니다."
                     if reusable else "다른 PC 접속은 해당 PC에서 별도로 점검해야 합니다."),
        }
        if connection_info != last_connection_info:
            view.set_connection(connection_info)
            last_connection_info = connection_info
        view.set_diagnostic_actions(settings=not inactive and not controller.owned and not reusable and view.state in {"stopped", "error"},
                                    diagnose=not inactive and not diagnostic_running, copy_url=not closing,
                                    open_logs=not closing, save_report=last_report is not None and not inactive,
                                    connection_checker=not inactive)

    def invalidate_diagnostics():
        nonlocal diagnostic_epoch, diagnostic_running, last_report
        diagnostic_epoch += 1
        diagnostic_running = False
        last_report = None
        view.set_diagnostics("‘연결 점검’을 누르면 이 PC의 연결 상태와 저장공간을 확인합니다.")
        refresh_operations()

    def copy_url():
        if not closing:
            root.clipboard_clear()
            root.clipboard_append(controller.url)

    def open_logs():
        directory = controller.state_dir / "logs"
        if not directory.is_dir():
            messagebox.showinfo(APP_TITLE, "선택한 자료 폴더에 logs 폴더가 아직 없습니다.", parent=root)
            return
        try:
            if os.name == "nt":
                os.startfile(str(directory))
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(directory)])
        except OSError:
            messagebox.showerror(APP_TITLE, "선택한 자료 폴더의 logs를 열지 못했습니다.", parent=root)

    def export_report():
        if last_report is None or busy or closing:
            return
        selected_report, checked_controller = last_report, controller
        checked_epoch, checked_diag = operation_epoch, diagnostic_epoch
        destination = filedialog.asksaveasfilename(title="운영 진단 보고서 저장", parent=root,
            defaultextension=".json", initialfile="동구-PC-운영점검.json", filetypes=[("JSON 보고서", "*.json")])
        if (destination and selected_report is last_report and checked_controller is controller
                and checked_epoch == operation_epoch and checked_diag == diagnostic_epoch
                and not busy and not closing and not stop_requested):
            try:
                save_report(destination, selected_report)
            except OSError:
                messagebox.showerror(APP_TITLE, "보고서를 저장하지 못했습니다. 저장 위치와 권한을 확인하세요.", parent=root)

    def diagnose():
        nonlocal diagnostic_running
        if busy or closing or stop_requested or diagnostic_running:
            return
        checked_controller, checked_epoch, checked_diag = controller, operation_epoch, diagnostic_epoch
        snapshot = DiagnosticSnapshot(profile.mode, profile.port, controller.url, controller.state_dir, controller.status)
        diagnostic_running = True
        view.set_diagnostics("연결과 저장공간을 점검하고 있습니다…", running=True)
        refresh_operations()

        def check():
            try:
                result = collect_diagnostics(snapshot)
            except Exception:
                result = None
            events.put(("diagnosed", checked_controller, checked_epoch, checked_diag, result))
        threading.Thread(target=check, daemon=True).start()

    def connection_checker():
        if busy or closing or stop_requested:
            return
        command = launcher_command(controller.state_dir, profile)
        # 점검기에는 상태/프로필 인자를 넘기지 않는다. 별도 기기에서 실행할 때도 DB 초기화가 없다.
        prefix = command[:1] if getattr(sys, "frozen", False) else command[:2]
        try:
            subprocess.Popen(prefix + ["--check-connection", controller.url],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            messagebox.showerror(APP_TITLE, "접속 점검기를 열지 못했습니다. 프로그램 폴더의 ‘PC 접속 점검.cmd’를 실행하세요.", parent=root)

    def connection_settings():
        nonlocal pending_restart
        if (busy or closing or stop_requested or controller.owned or controller.status == "existing"
                or view.state not in {"stopped", "error"}):
            return

        def validate(values):
            try:
                validate_profile(ConnectionProfile.from_dict(values))
            except ValueError as error:
                return str(error)
            except TypeError:
                return "접속 설정 값을 확인하세요."
            return None

        values = edit_connection_profile(root, profile.to_dict(), validate)
        if (values is None or busy or closing or stop_requested or controller.owned or controller.status == "existing"
                or view.state not in {"stopped", "error"}):
            return
        try:
            selected = ConnectionProfile.from_dict(values)
            validate_profile(selected)
            try:
                save_profile(selected)
            except ConfigurationDamaged:
                # 읽지 못한 설정을 조용히 덮어쓰지 않는다. 사용자가 확인하면 손상 파일을 보관하고 새로 저장한다.
                if not messagebox.askyesno(APP_TITLE, "저장된 실행 앱 설정 파일이 손상되어 읽지 못했습니다.\n\n"
                                           "손상된 파일은 그대로 보관하고 지금 입력한 접속 설정으로 새로 저장할까요? "
                                           "자료 폴더 위치는 다시 확인해야 할 수 있습니다.", icon="warning", default="no", parent=root):
                    return
                backup = save_profile(selected, replace_damaged=True)
                messagebox.showinfo(APP_TITLE, f"손상된 설정 파일을 보관했습니다.\n{backup}\n\n다시 실행한 뒤 자료 폴더 위치를 확인하세요.", parent=root)
        except (ValueError, TypeError, OSError):
            messagebox.showerror(APP_TITLE, "접속 설정을 저장하지 못했습니다. 설정 값과 저장 권한을 확인하세요.", parent=root)
            return
        pending_restart = launcher_command(controller.state_dir, selected)
        stop(True)

    def open_work():
        if not busy and not closing and not stop_requested and view.state in {"ready", "existing"}:
            open_browser(controller.url, lambda detail: messagebox.showerror(APP_TITLE, detail, parent=root))

    def shortcut():
        if profile_error:
            messagebox.showerror(APP_TITLE, profile_error, parent=root)
            return
        try:
            if not os.environ.get("DG_STATE"):
                # 바로가기는 자료 폴더를 고정하지 않고 저장된 설정을 따른다. 지금 쓰는 폴더를 저장해 둔다.
                save_state_choice(controller.state_dir)
            created = create_shortcut(controller.state_dir, port=controller.port, connection=profile)
            messagebox.showinfo(APP_TITLE, f"바탕화면 바로가기를 만들었습니다.\n{created}", parent=root)
        except ValueError:
            messagebox.showerror(APP_TITLE, "저장된 실행 앱 설정을 읽지 못해 바로가기를 만들지 않았습니다. ‘접속 설정’에서 확인하세요.", parent=root)
        except (DesktopError, OSError) as error:
            messagebox.showerror(APP_TITLE, str(error), parent=root)

    def confirm_new_database(folder):
        done, result = threading.Event(), []
        events.put(("confirm_create", folder, done, result))
        while not done.wait(0.2):
            if closing:
                return False
        return result[0]

    def key_provider(selected, force_prompt):
        def provide(new):
            if new and not new_database_allowed(lambda: confirm_new_database(selected)):
                raise DesktopError(NEW_DATABASE_DECLINED, code="db_missing")
            return resolve_db_key(new, prompt, force_prompt=force_prompt)
        return provide

    def prompt(new):
        done, result = threading.Event(), []
        events.put(("password", new, done, result))
        while not done.wait(0.2):
            if closing:
                return None
        return result[0]

    def begin(force_prompt=False):
        nonlocal busy, stop_requested, operation_epoch
        if busy or closing or stop_requested or controller.owned or view.state in {"connection_lost", "reconnecting"}:
            return
        if profile_error:
            # 저장된 접속 설정을 못 읽었으면 기본(로컬) 설정으로 서버를 띄우지 않는다. ‘접속 설정’에서 고친 뒤 다시 실행한다.
            view.show_state("error", detail=profile_error)
            refresh_operations()
            return
        busy = True
        stop_requested = False
        operation_epoch += 1
        invalidate_diagnostics()
        view.start_clock()
        view.show_state("checking")
        for button in (retry_button, password_button, stop_button, open_button, folder_button):
            button.configure(state="disabled")
        refresh_operations()

        def start():
            try:
                result = controller.start(key_provider(controller.state_dir, force_prompt),
                                          on_progress=lambda stage: events.put(("progress", stage)))
                events.put(("started", result))
            except Exception as error:
                events.put(("error", str(error)))
        threading.Thread(target=start, daemon=True).start()

    def launch_existing_check(event):
        nonlocal existing_probe
        existing_probe = True
        checked_controller, checked_epoch = controller, operation_epoch

        def check_existing():
            try:
                # 주기 점검은 가볍게(/api/state), 사용자가 누른 재연결 확인만 업무 화면 파일까지 본다.
                healthy = (checked_controller.check_existing(full=True) if event == "reconnected"
                           else checked_controller.check_existing())
            except Exception:
                healthy = False
            events.put((event, checked_controller, checked_epoch, healthy))

        threading.Thread(target=check_existing, daemon=True).start()

    def reconnect():
        nonlocal busy, operation_epoch
        if (busy or closing or stop_requested or existing_probe or controller.owned
                or controller.status != "existing" or view.state != "connection_lost"):
            return
        busy = True
        operation_epoch += 1
        view.show_state("reconnecting")
        launch_existing_check("reconnected")

    def cancel_prompt():
        # 입력 창은 화면에 보인 뒤에야 입력을 잡는다. 종료 요청이 그 전에 처리되면 닫을 창이 아직 없으므로,
        # 입력 창을 띄우는 동안에는 창이 잡힐 때까지 다시 확인한다(종료가 수동 취소를 기다리지 않게).
        if not closing:
            return
        modal = root.grab_current()
        if isinstance(modal, simpledialog.Dialog):
            modal.cancel()
        elif prompting:
            root.after(20, cancel_prompt)

    def stop(close=False):
        nonlocal busy, closing, stop_requested, operation_epoch
        if close:
            closing = True
            cancel_prompt()
        if busy:
            view.show_state("stopping" if stop_requested else "closing_start", owned=controller.owned)
            return
        busy = True
        stop_requested = True
        operation_epoch += 1
        invalidate_diagnostics()
        view.start_clock()
        view.show_state("stopping", owned=controller.owned)
        for button in (retry_button, password_button, stop_button, open_button, folder_button):
            button.configure(state="disabled")
        refresh_operations()

        def finish():
            try:
                controller.stop()
                events.put(("stopped", close))
            except Exception as error:
                events.put(("error", str(error)))
        threading.Thread(target=finish, daemon=True).start()

    def select_folder():
        nonlocal controller
        if busy or closing or stop_requested or controller.owned or controller.status == "existing":
            return
        if profile_error:
            view.show_state("error", detail=profile_error)
            refresh_operations()
            return
        selected = filedialog.askdirectory(title="업무 자료 폴더 선택", initialdir=controller.state_dir, parent=root)
        if not selected:
            return
        try:
            save_state_choice(selected)
        except ValueError:
            messagebox.showerror(APP_TITLE, "저장된 실행 앱 설정을 읽지 못해 자료 위치를 저장하지 않았습니다. 기존 설정은 그대로 두었습니다. ‘접속 설정’에서 확인하세요.", parent=root)
            return
        except OSError as error:
            messagebox.showerror(APP_TITLE, f"자료 위치를 기억하지 못했습니다: {error}", parent=root)
            return
        controller = new_controller(selected)
        invalidate_diagnostics()
        view.set_path(controller.state_dir)
        begin()

    def drain():
        nonlocal busy, closing, stop_requested, existing_probe, existing_failures, next_existing_check
        nonlocal diagnostic_running, last_report, operation_epoch, prompting
        try:
            while True:
                item = events.get_nowait()
                if item[0] == "progress":
                    if not closing:
                        view.show_progress(item[1])
                elif item[0] == "diagnosed":
                    _, checked_controller, checked_epoch, checked_diag, result = item
                    if (checked_controller is controller and checked_epoch == operation_epoch
                            and checked_diag == diagnostic_epoch and not closing and not stop_requested
                            and (controller.child is None or controller.child.poll() is None)):
                        diagnostic_running = False
                        last_report = result
                        view.set_diagnostics(diagnostics_text(result) if result is not None else "점검을 완료하지 못했습니다. 다시 시도하세요.")
                        refresh_operations()
                elif item[0] == "password":
                    _, new, done, result = item
                    value = None
                    if not closing:
                        tray.restore()
                        view.show_state("password")
                        prompting = True
                        try:
                            while True:
                                value = simpledialog.askstring(APP_TITLE, "새 DB 비밀번호 (12자 이상)" if new else "DB 비밀번호",
                                                               show="*", parent=root)
                                if value is None or not new:
                                    break
                                if len(value) < 12:
                                    messagebox.showerror(APP_TITLE, "12자 이상으로 입력하세요.", parent=root)
                                    continue
                                repeated = simpledialog.askstring(APP_TITLE, "새 DB 비밀번호를 한 번 더 입력하세요.", show="*", parent=root)
                                if repeated is None:
                                    value = None
                                    break
                                if repeated == value:
                                    break
                                messagebox.showerror(APP_TITLE, "두 비밀번호가 다릅니다.", parent=root)
                        finally:
                            prompting = False
                    result.append(value)
                    done.set()
                elif item[0] == "confirm_create":
                    _, folder, done, result = item
                    answer = False
                    if not closing:
                        tray.restore()
                        answer = messagebox.askyesno(
                            APP_TITLE, f"선택한 자료 폴더에 업무 DB(pc.db)가 없습니다.\n{folder}\n\n"
                            "자료 폴더를 옮겼거나 외장 드라이브가 빠졌다면 [아니요]를 누르고 ‘자료 폴더 선택’에서 기존 폴더를 고르세요.\n\n"
                            "이 폴더에 빈 새 DB를 만들까요?", icon="warning", default="no", parent=root)
                    result.append(bool(answer))
                    done.set()
                elif item[0] == "started":
                    busy = False
                    existing_failures = 0
                    next_existing_check = time.monotonic() + EXISTING_CHECK_SECONDS
                    if getattr(controller, "created_database", False) and not os.environ.get("DG_STATE"):
                        # 첫 설치로 새 DB를 만들었으면 그 위치를 기억한다. 이후 이 폴더의 pc.db가 사라지면 확인을 묻는다.
                        try:
                            save_state_choice(controller.state_dir)
                        except (OSError, ValueError):
                            pass
                    if closing:
                        stop(True)
                        continue
                    view.show_state("existing" if item[1] == "existing" else "ready", owned=controller.owned)
                    open_button.configure(state="normal")
                    stop_button.configure(state="normal" if controller.owned else "disabled")
                    folder_button.configure(state="disabled" if controller.owned or item[1] == "existing" else "normal")
                    if not args.no_browser:
                        open_work()
                    refresh_operations()
                elif item[0] in {"existing_checked", "reconnected"}:
                    existing_probe = False
                    next_existing_check = time.monotonic() + EXISTING_CHECK_SECONDS
                    _, checked_controller, checked_epoch, healthy = item
                    if item[0] == "reconnected":
                        if checked_controller is controller and checked_epoch == operation_epoch:
                            busy = False
                            if closing:
                                stop(True)
                                continue
                            if not stop_requested and controller.status == "existing" and view.state == "reconnecting":
                                existing_failures = 0 if healthy else existing_failures
                                view.show_state("existing" if healthy else "connection_lost")
                                if healthy and not args.no_browser:
                                    open_work()
                        continue
                    if (checked_controller is controller and checked_epoch == operation_epoch
                            and controller.status == "existing" and view.state == "existing"
                            and not busy and not closing and not stop_requested):
                        existing_failures = 0 if healthy else existing_failures + 1
                        if existing_failures >= 2:
                            view.show_state("connection_lost")
                            invalidate_diagnostics()
                elif item[0] == "stopped":
                    busy = False
                    stop_requested = False
                    if closing or item[1]:
                        root.destroy()
                        return
                    view.show_state("stopped")
                    retry_button.configure(state="normal")
                    password_button.configure(state="normal")
                    folder_button.configure(state="normal")
                    refresh_operations()
                elif item[0] == "error":
                    busy = False
                    operation_epoch += 1
                    invalidate_diagnostics()
                    if closing and not controller.owned:
                        root.destroy()
                        return
                    waiting_for_stop = controller.owned and stop_requested and view.state in {"stopping", "stop_waiting"}
                    if not waiting_for_stop:
                        closing = False
                        stop_requested = False
                    view.show_state("stop_waiting" if waiting_for_stop else "error", detail=item[1], owned=controller.owned)
                    retry_button.configure(state="normal" if not controller.owned else "disabled")
                    password_button.configure(state="normal" if not controller.owned else "disabled")
                    stop_button.configure(state="normal" if controller.owned else "disabled")
                    folder_button.configure(state="normal" if not controller.owned else "disabled")
                    refresh_operations()
        except queue.Empty:
            pass
        if controller.status == "ready" and controller.child and controller.child.poll() is not None and not busy:
            completed_stop = stop_requested and controller.child.poll() == 0
            controller.stop()
            if completed_stop:
                events.put(("stopped", closing))
            else:
                closing = False
                stop_requested = False
                events.put(("error", "업무 서버가 종료되었습니다. 자료 폴더의 logs를 확인한 뒤 다시 시도하세요."))
        if (controller.status == "existing" and view.state == "existing" and not controller.owned
                and not busy and not closing and not stop_requested and not existing_probe
                and time.monotonic() >= next_existing_check):
            launch_existing_check("existing_checked")
        refresh_operations()
        root.after(150, drain)

    refresh_operations()
    root.protocol("WM_DELETE_WINDOW", lambda: stop(True))
    root.after(50, drain)
    if profile_error:
        view.show_state("error", detail=profile_error)
        refresh_operations()
    else:
        root.after(100, begin)
    try:
        root.mainloop()
    finally:
        tray.close()
        if mutex:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(mutex))
    if pending_restart:
        try:
            subprocess.Popen(pending_restart, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            # 이전 인스턴스의 mutex를 해제한 뒤에만 새 실행 앱을 만든다.
            messagebox.showerror(APP_TITLE, "설정은 저장했지만 재실행하지 못했습니다. PC 실행 앱을 다시 실행하세요.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
