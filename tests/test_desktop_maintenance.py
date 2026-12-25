"""실행 앱의 관리 명령(백업 복원·자동 백업 복원·관리자 비밀번호 재설정). 임시 폴더와 가상 자료만 쓴다.

실행 앱만 설치한 PC에서는 `pc_tool.py`가 없고, 있어도 실행 앱이 고른 자료 폴더가 아닌 소스 폴더의 장부를 고쳤다.
`Donggu-PC.exe restore …`는 실행 앱의 설정(desktop.json)이 가리키는 자료 폴더와 같은 DB 키로 같은 일을 해야 한다.

실행: python tests/test_desktop_maintenance.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pc"))

import desktop  # noqa: E402
import desktop_maintenance as M  # noqa: E402
from dgpc import area, backup, core as C, store, users  # noqa: E402

KEY = "maintenance-test-key-not-for-production"
BACKUP_PASS = "virtual-backup-pass-01"
KEY_PASS = "virtual-key-pass-01"
ADMIN_PASS = "Virtual-Admin-2026!"
NEW_PASS = "Virtual-Reset-2026!"
BEFORE, AFTER = "가상복원동", "가상나중동"


class FakeUI:
    """대화 상자 대신: 물음에 정해 둔 답을 주고 무엇을 물었는지 적어 둔다."""

    def __init__(self, *secrets, confirm=True):
        self.secrets, self.answer, self.asked, self.confirms = list(secrets), confirm, [], []

    def confirm(self, text):
        self.confirms.append(text)
        return self.answer

    def secret(self, label, twice=False):
        self.asked.append(label)
        return self.secrets.pop(0) if self.secrets else None

    def busy(self, text):
        pass


class Maintenance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.TemporaryDirectory(prefix="dg-maintenance-")
        root = Path(cls.base.name)
        cls.seed = root / "seed-state"
        with patch.dict(os.environ, {"DG_STATE": str(cls.seed), "DG_OUT": str(root / "out"), "DG_DB_KEY": KEY}):
            con = store.connect(create=True)
            token = C.ACTOR.set("maintenance_fixture")
            try:
                users.create_user(con, "virtual.admin", "가상 관리자", "ADMIN", ADMIN_PASS)
                area.save_dong(con, {"name": BEFORE})
                made = backup.make_backup(con, BACKUP_PASS)
                cls.manual = root / "manual.dgbak"
                shutil.copyfile(made["file"], cls.manual)
                pem, _ = backup.generate_key(con, KEY_PASS)
                cls.pem = root / "backup-key.pem"
                cls.pem.write_bytes(pem)
                auto = backup.make_auto(con, "TEST")
                assert auto["ok"], auto
                cls.auto = root / "auto.dgabk"
                shutil.copyfile(backup.backup_dir(con) / auto["file"], cls.auto)
                area.save_dong(con, {"name": AFTER})  # 백업 뒤에 생긴 자료: 복원하면 없어져야 한다
            finally:
                C.ACTOR.reset(token)
                con.close()

    @classmethod
    def tearDownClass(cls):
        cls.base.cleanup()

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="dg-maintenance-case-")
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name).resolve()  # Windows 임시 폴더의 짧은 이름(RUNNER~1)을 긴 이름으로
        self.state = root / "선택한 자료 폴더"
        shutil.copytree(self.seed, self.state)
        shutil.rmtree(self.state / "backups", ignore_errors=True)
        # 실행 앱이 고른 자료 폴더는 설정 파일에만 있다. DG_STATE는 없다(실행 앱만 설치한 PC와 같다).
        (root / "appdata" / "DongguWaste").mkdir(parents=True)
        (root / "appdata" / "DongguWaste" / "desktop.json").write_text(json.dumps({"state": str(self.state)}), encoding="utf-8")
        environment = patch.dict(os.environ, {"LOCALAPPDATA": str(root / "appdata"), "DG_DB_KEY": KEY})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("DG_STATE", "DG_OUT", "DG_BACKUP_PASS", "DG_NEW_PASS"):
            os.environ.pop(name, None)
        # 명령은 한 번 쓰고 끝나는 프로세스라 store의 키 함수를 바꿔 둔다. 시험에서는 되돌린다.
        for name in ("db_key", "_keyring_get"):
            patcher = patch.object(store, name, getattr(store, name))
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_command(self, *argv, ui=None, running=lambda port: False):
        return M.run([str(a) for a in argv], ui or FakeUI(), running=running)

    def dongs(self):
        with patch.dict(os.environ, {"DG_STATE": str(self.state), "DG_DB_KEY": KEY}):
            con = store.connect()
            try:
                return {row["name"] for row in C.rows(con, "SELECT name FROM dong")}
            finally:
                con.close()

    def kept(self):
        """복원 전 DB를 보관한 파일(SQLite 곁 파일·도로 자료 보관 폴더 제외)."""
        return sorted(path.name for path in self.state.glob("pc.db.before-restore-*") if not path.name.endswith(("-wal", "-shm", ".road-rules")))

    def test_restore_uses_the_folder_the_app_selected(self):
        ui = FakeUI(BACKUP_PASS)
        code, message = self.run_command("restore", self.manual, ui=ui)
        self.assertEqual(code, M.OK, message)
        self.assertIn("복원 완료", message)
        for guide in ("번호를 1,000개 넘게 건너뜁니다", "배정을 다시 확정", ".dgr", ".dgp", "현장 업무 QR"):
            self.assertIn(guide, message)
        self.assertEqual(self.dongs() & {BEFORE, AFTER}, {BEFORE})
        self.assertEqual(len(self.kept()), 1, "기존 DB는 지우지 않고 옆에 보관")
        self.assertIn(str(self.state), ui.confirms[0])
        self.assertEqual(ui.asked, ["백업 비밀번호"])

    def test_restore_into_a_folder_without_a_ledger_like_a_new_pc(self):
        for path in self.state.iterdir():
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        code, message = self.run_command("restore", self.manual, "--yes", ui=FakeUI(BACKUP_PASS))
        self.assertEqual(code, M.OK, message)
        self.assertEqual(self.dongs() & {BEFORE, AFTER}, {BEFORE})
        self.assertEqual(self.kept(), [], "보관할 이전 DB가 없다")

    def test_restore_does_nothing_when_the_user_declines(self):
        ui = FakeUI(BACKUP_PASS, confirm=False)
        code, _ = self.run_command("restore", self.manual, ui=ui)
        self.assertEqual(code, M.CANCELLED)
        self.assertEqual(ui.asked, [], "그만두면 비밀번호를 묻지 않는다")
        self.assertEqual(self.dongs() & {BEFORE, AFTER}, {BEFORE, AFTER})
        self.assertEqual(self.kept(), [])

    def test_restore_reports_a_wrong_backup_password_and_keeps_the_ledger(self):
        code, message = self.run_command("restore", self.manual, "--yes", ui=FakeUI("wrong-backup-pass-01"))
        self.assertEqual(code, M.FAILED)
        self.assertNotIn("wrong-backup-pass-01", message)
        self.assertEqual(self.dongs() & {BEFORE, AFTER}, {BEFORE, AFTER})
        self.assertEqual(self.kept(), [])

    def test_restore_is_refused_while_the_app_window_is_open(self):
        ui = FakeUI(BACKUP_PASS)
        code, message = self.run_command("restore", self.manual, "--yes", ui=ui, running=lambda port: True)
        self.assertEqual(code, M.FAILED)
        self.assertIn("종료", message)
        self.assertEqual(ui.asked, [])
        self.assertEqual(self.kept(), [])

    def test_restore_auto_reads_the_key_file_and_password(self):
        ui = FakeUI(KEY_PASS)
        code, message = self.run_command("restore-auto", self.auto, "--key", self.pem, "--yes", ui=ui)
        self.assertEqual(code, M.OK, message)
        self.assertEqual(self.dongs() & {BEFORE, AFTER}, {BEFORE})
        self.assertEqual(ui.asked, ["백업 개인키 보호 비밀번호"])
        with patch.dict(os.environ, {"DG_STATE": str(self.state), "DG_DB_KEY": KEY}):
            con = store.connect()
            try:
                detail = json.loads(C.one(con, "SELECT detail FROM audit_log WHERE entity='backup' AND action='RESTORE' ORDER BY id DESC LIMIT 1")["detail"])
            finally:
                con.close()
        self.assertEqual(set(detail), {"file", "requests", "auto", "receipt_skip", "levy_skip", "list_skip"})
        self.assertTrue(all(detail[k] >= 1000 for k in ("receipt_skip", "levy_skip", "list_skip")), detail)

    def test_missing_file_is_reported_before_any_question(self):
        ui = FakeUI(BACKUP_PASS)
        code, message = self.run_command("restore", Path(self.directory.name) / "없는 백업.dgbak", ui=ui)
        self.assertEqual(code, M.FAILED)
        self.assertIn("찾을 수 없습니다", message)
        self.assertEqual((ui.confirms, ui.asked), ([], []))

    def test_database_key_is_asked_when_no_saved_key_exists(self):
        os.environ.pop("DG_DB_KEY")
        with patch.object(store, "_keyring_get", lambda: None):
            ui = FakeUI(KEY, BACKUP_PASS)
            code, message = self.run_command("restore", self.manual, "--yes", ui=ui)
            self.assertEqual(code, M.OK, message)
            self.assertEqual(ui.asked, ["DB 키(비밀번호)", "백업 비밀번호"])
            self.assertEqual(self.run_command("restore", self.manual, "--yes", ui=FakeUI())[0], M.CANCELLED)
        self.assertNotIn("DG_DB_KEY", os.environ, "입력받은 키를 환경 변수로 남기지 않는다")

    def test_reset_admin_sets_a_temporary_password_in_the_selected_folder(self):
        ui = FakeUI(NEW_PASS)
        code, message = self.run_command("reset-admin", "--username", "virtual.admin", ui=ui)
        self.assertEqual(code, M.OK, message)
        self.assertEqual(ui.asked, ["새 임시 비밀번호(10자 이상)"])
        with patch.dict(os.environ, {"DG_STATE": str(self.state), "DG_DB_KEY": KEY}):
            con = store.connect()
            try:
                self.assertIsNone(users.verify_login(con, "virtual.admin", ADMIN_PASS))
                self.assertEqual(users.verify_login(con, "virtual.admin", NEW_PASS)["must_change"], 1)
            finally:
                con.close()

    def test_reset_admin_reports_unknown_account_and_short_password(self):
        code, message = self.run_command("reset-admin", "--username", "virtual.nobody", ui=FakeUI(NEW_PASS))
        self.assertEqual(code, M.FAILED)
        self.assertIn("관리자 아이디", message)
        code, message = self.run_command("reset-admin", "--username", "virtual.admin", ui=FakeUI("short"))
        self.assertEqual(code, M.FAILED)
        self.assertNotIn("short", message)

    def test_usage_error_explains_the_commands(self):
        for argv in (["restore"], ["restore-auto", str(self.auto)], ["unknown"]):
            code, message = M.run(argv, FakeUI())
            self.assertEqual(code, M.USAGE, argv)
            self.assertIn("Donggu-PC.exe restore", message)

    def test_report_mode_never_opens_a_dialog_and_writes_the_result(self):
        report = Path(self.directory.name) / "report.json"
        with patch.object(M, "Dialogs", side_effect=AssertionError("대화 상자를 열면 안 됨")), patch.object(M, "app_running", lambda port: False):
            self.assertEqual(M.main(["restore", str(self.manual), "--report", str(report)]), M.CANCELLED)
            self.assertEqual(json.loads(report.read_text(encoding="utf-8"))["code"], "cancelled")
            self.assertEqual(self.kept(), [])
            os.environ["DG_BACKUP_PASS"] = BACKUP_PASS
            self.assertEqual(M.main(["restore", str(self.manual), "--yes", "--report", str(report)]), M.OK)
        result = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual((result["ok"], result["code"]), (True, "done"))
        self.assertIn("복원 완료", result["message"])
        self.assertNotIn(BACKUP_PASS, report.read_text(encoding="utf-8"))
        self.assertEqual(self.dongs() & {BEFORE, AFTER}, {BEFORE})

    def test_app_entry_point_hands_maintenance_commands_over_before_opening_a_window(self):
        with patch.object(sys, "argv", ["Donggu-PC.exe", "reset-admin", "--username", "virtual.admin"]), \
                patch.object(M, "main", return_value=7) as handed, patch.dict(sys.modules, {"tkinter": None}):  # 창을 열려 하면 ImportError
            self.assertEqual(desktop.main(), 7)
        handed.assert_called_once_with(["reset-admin", "--username", "virtual.admin"])

    @unittest.skipUnless(os.name == "nt", "실행 앱 창의 이름 붙은 뮤텍스는 Windows에만 있다")
    def test_running_window_is_detected_by_its_mutex(self):
        import ctypes
        from ctypes import wintypes
        from desktop_runtime import instance_mutex_name
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.assertFalse(M.app_running(59999))
        handle = kernel.CreateMutexW(None, False, instance_mutex_name(59999))
        try:
            self.assertTrue(M.app_running(59999))
        finally:
            kernel.CloseHandle(handle)
        self.assertFalse(M.app_running(59999))


if __name__ == "__main__":
    unittest.main()
