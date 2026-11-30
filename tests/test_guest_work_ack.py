"""실제 PC 응답을 휴대폰 검증기로 읽어 분할 전송과 구 배차 복구를 검사한다."""
import base64
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import test_guest_work as guest
import test_label_usage_api as fixtures
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from dgpc import core, guest_work, service


class WorkAckTests(fixtures.UsageHTTPCase):
    assign = guest.GuestWorkTests.assign
    open = guest.GuestWorkTests.open
    post_ok = guest.GuestWorkTests.post_ok
    entry = guest.GuestWorkTests.entry

    def setUp(self):
        super().setUp()
        self.day = core.today_kst()
        self.team = service.save_crew(self.con, {"name": "가상 확인팀"})
        self.batch = self.assign(self.request()[0])

    def pack(self):
        return self.open(self.post_ok("guest-work-lists", {"batch_id": self.batch}))

    def work(self, pack, entries):
        iv = os.urandom(12)
        key = base64.urlsafe_b64decode(pack["return_key"] + "=")
        plain = json.dumps({"entries": entries}, ensure_ascii=False, separators=(",", ":")).encode()
        cipher = AESGCM(key).encrypt(iv, plain, pack["ticket"].encode())
        return {"request_ack": True, "file": {"schema": "dg.guest-return/1", "ticket": pack["ticket"],
                "iv": guest.encode(iv), "ciphertext": guest.encode(cipher)}}

    def run_ack(self, legacy=False):
        pack = self.pack()
        entries = [self.entry("unload", site="가상 반입지", weight_kg=x) for x in (20, 22, 24)]
        body = self.work(pack, entries[:2])
        preview = self.post_ok("guest-work-preview", body)
        self.assertNotIn("ack", preview)
        saved = self.post_ok("guest-work-apply", {**body, "preview_token": preview["preview_token"]})
        retry = self.post_ok("guest-work-preview", self.work(pack, entries[:2]))
        self.assertEqual(len(retry["rows"]), 2)
        self.assertTrue(all(r["duplicate"] for r in retry["rows"]))
        mixed = self.work(pack, entries[1:])
        review = self.post_ok("guest-work-preview", mixed)
        self.assertNotIn("ack", review)
        remaining = self.post_ok("guest-work-apply", {**mixed, "preview_token": review["preview_token"]})
        self.assertEqual((remaining["applied"], remaining["duplicates"]), (1, 1))
        repacked = self.post_ok("guest-work-preview", self.work(pack, entries[-1:]))
        data = {"pack": pack, "entries": entries, "ack": saved["ack"], "retry": retry["ack"], "tail": remaining["ack"], "repacked": repacked["ack"],
                "other": self.pack()["ticket"], "pc": saved.get("ack_pc")}
        run = subprocess.run(["node", "tests/check_guest_work_ack.mjs"], cwd=Path(__file__).resolve().parents[1],
                             input=json.dumps(data), capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(bool(saved.get("ack_pc")), legacy)

    def test_signed_ack(self):
        self.run_ack()

    def test_legacy_recovery(self):
        with patch.object(guest_work, "_ticket_header", return_value=b""):
            self.run_ack(legacy=True)

    def test_held_result_cannot_authorize_cleanup(self):
        pack = self.pack()
        entries = [self.entry("collection", seq=1, qty=[1], reason="부분 수거", additions=[]),
                   self.entry("unload", site="가상 반입지", weight_kg=12)]
        body = self.work(pack, entries)
        review = self.post_ok("guest-work-preview", body)
        self.assertNotIn("ack", review)
        result = self.post_ok("guest-work-apply", {**body, "preview_token": review["preview_token"]})
        self.assertEqual((result["applied"], result["held"]), (1, 1))
        self.assertNotIn("ack", result)
        retry = self.post_ok("guest-work-preview", body)
        self.assertTrue(retry["rows"][1]["duplicate"])
        self.assertNotIn("ack", retry)


if __name__ == "__main__":
    unittest.main()
