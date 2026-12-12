"""같은 두 번째 보관 위치를 쓰는 가상 업무 PC의 사본·복구·보관 기한."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import ContextVar
import datetime as dt
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pc"))
from dgpc import backup, core, store


PASSWORD = "test-only-backup-pass"
CURRENT = ContextVar("synthetic_pc")
BASE = dt.datetime.now(core.KST).replace(hour=10, minute=0, second=0, microsecond=0)


class FixedTime(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return BASE.astimezone(tz) if tz else BASE.replace(tzinfo=None)


def age(f):
    old = time.time() - 7200
    os.utime(f, (old, old))


class SharedBackups(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="dg-backups-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.shared = self.base / "동별 보관"
        self.shared.mkdir()
        self.enterContext(patch.dict(os.environ, DG_DB_KEY="test-only-shared-backups"))
        self.enterContext(patch.object(store, "state_dir", side_effect=CURRENT.get))
        self.enterContext(patch.object(backup.dt, "datetime", FixedTime))

    def copy(self, name):
        CURRENT.set(self.base / name)
        with closing(store.connect(create=True)) as con:
            if not backup.key_info(con):
                pem, _ = backup.generate_key(con, PASSWORD)
                with core.tx(con):
                    backup.save_settings(con, {"backup_dest2": str(self.shared), "backup_keep_monthly": 0})
            else:
                pem = None
            r = backup.make_auto(con)
            self.assertTrue(r["ok"] and r["dest2"]["ok"], r)
            part = r["dest2"]
            second = Path(part["path"]) / part.get("file", r["file"])
            primary = backup.backup_dir(con) / r["file"]
            self.assertEqual(second.read_bytes(), primary.read_bytes())
            self.assertEqual(hashlib.sha256(second.read_bytes()).hexdigest(), r["sha256"])
            return second, pem

    def test_four_offices_same_second_can_recover_without_rotating_another_pc(self):
        old = self.shared / "donggu-auto-20000101-100000.dgabk"
        old.write_bytes(b"legacy")
        age(old)
        first, key = self.copy("a")
        age(first)
        with ThreadPoolExecutor(3) as pool:
            results = [(first, key), *pool.map(self.copy, ["b", "c", "d"])]
        self.assertEqual(len({f.parent for f, _ in results}), 4)
        self.assertEqual(len({f.name for f, _ in results}), 4)
        self.assertEqual(old.read_bytes(), b"legacy")
        for n, (f, pem) in enumerate(results):
            self.assertEqual(f.parent.parent, self.shared)
            self.assertTrue(backup.BACKUP_NAME_RE.fullmatch(f.name))
            recovered = self.base / f"verify-{n}.db"
            secret = backup.decrypt_to(f.read_bytes(), pem, PASSWORD, recovered)
            check, _ = store.open_backup(recovered, secret)
            with closing(check):
                self.assertEqual(check.execute("PRAGMA quick_check").fetchone()[0], "ok")

    def test_retention_in_same_folder_only_touches_owned_copies(self):
        f, _ = self.copy("local")
        unknown = f.parent / "donggu-auto-20000101-100000.dgabk"
        unknown.write_bytes(b"legacy copy")
        age(unknown)
        same, _ = self.copy("local")
        self.assertNotEqual(f, same)
        self.assertEqual(f.parent, same.parent)
        self.assertTrue(f.exists())
        self.assertTrue(unknown.exists())
        for x in (f, same):
            age(x)
        with closing(store.connect()) as con:
            backup.run_retention(con)
        self.assertEqual(sum(x.exists() for x in (f, same)), 1)
        self.assertTrue(unknown.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
