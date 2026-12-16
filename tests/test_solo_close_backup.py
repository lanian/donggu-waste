"""단독 마감: 마감 성공과 자동 백업 결과를 같은 회차에 남기고, 백업 재시도가 마감·이월을 중복하지 않는다 (임시 SQLCipher)."""
import unittest
from unittest.mock import patch

import test_pc_labels as fixture
from dgpc import core as C, service as S


class SoloCloseBackupTests(unittest.TestCase):
    setUp = fixture.NumberedLabelsTest.setUp
    tearDown = fixture.NumberedLabelsTest.tearDown
    request = fixture.NumberedLabelsTest.request
    day = "2020-01-06"

    def solo(self):
        S.save_settings(self.con, {"close_approval_required": False})

    def rounds(self):
        return S.day_summary(self.con, self.day)["closes"]

    def carried(self):
        return self.con.execute("SELECT COUNT(*) FROM request_version WHERE reason LIKE '%마감 이월%'").fetchone()[0]

    def test_failed_backup_is_kept_with_the_round(self):
        self.solo()
        rid = self.request(planned_date=self.day)["id"]  # 미배정 → 이월 대상 1건
        result = S.close_day(self.con, self.day, "가상 단독 마감")
        self.assertEqual((result["seq"], len(result["carried"])), (1, 1))
        self.assertFalse(result["backup"]["ok"])
        self.assertIn("백업 키", result["backup"]["error"])
        last = self.rounds()[-1]
        self.assertEqual((last["seq"], last["approval_required"]), (1, False))
        self.assertFalse(last["backup"]["ok"])
        self.assertIn("백업 키", last["backup"]["error"], "다시 열어도 그 회차의 백업 실패 사유가 보임")
        self.assertEqual(S.day_summary(self.con, self.day)["closed"]["backup"], last["backup"])
        moved = S.one(self.con, "SELECT planned_date FROM request WHERE id=?", (rid,))["planned_date"]
        self.assertNotEqual(moved, self.day)

        # 백업 재시도(키가 여전히 없음): 실패 사유만 갱신되고 회차·이월은 그대로
        before = (len(self.rounds()), self.carried(), moved)
        again = S.retry_close_backup(self.con, self.day)
        self.assertEqual(again["seq"], 1)
        self.assertFalse(again["backup"]["ok"])
        self.assertEqual((len(self.rounds()), self.carried(), S.one(self.con, "SELECT planned_date FROM request WHERE id=?", (rid,))["planned_date"]), before)

        # 백업이 되는 상태에서 재시도 → 같은 회차에 성공으로 기록, 한 번 더 눌러도 새 백업을 만들지 않음
        calls = []

        def completed(con, reason, *, on_record):
            calls.append(reason)
            res = {"ok": True, "file": "가상-backup.dgabk"}
            with C.tx(con):
                on_record(res)
            return res

        with patch("dgpc.close._bk.make_auto", side_effect=completed):
            done = S.retry_close_backup(self.con, self.day)
            repeat = S.retry_close_backup(self.con, self.day)
        self.assertEqual(done["backup"], {"ok": True, "file": "가상-backup.dgabk"})
        self.assertEqual(repeat["backup"], done["backup"])
        self.assertTrue(repeat["already"])
        self.assertEqual(calls, ["CLOSE_SOLO_RETRY"])
        self.assertEqual(self.rounds()[-1]["backup"], {"ok": True, "file": "가상-backup.dgabk"})
        self.assertEqual((len(self.rounds()), self.carried()), before[:2])

    def test_retry_is_only_for_solo_rounds(self):
        with self.assertRaisesRegex(C.UserError, "마감 기록이 없습니다"):
            S.retry_close_backup(self.con, self.day)
        S.close_day(self.con, self.day)  # 팀장 확인이 필요한 회차
        self.assertIsNone(self.rounds()[-1]["backup"])
        with self.assertRaisesRegex(C.UserError, "팀장 확인"):
            S.retry_close_backup(self.con, self.day)

    def test_successful_backup_is_shown_with_the_round(self):
        self.solo()

        def completed(con, reason, *, on_record):
            res = {"ok": True, "file": "가상-backup.dgabk"}
            with C.tx(con):
                on_record(res)
            return res

        with patch("dgpc.close._bk.make_auto", side_effect=completed):
            S.close_day(self.con, self.day)
        self.assertEqual(self.rounds()[-1]["backup"], {"ok": True, "file": "가상-backup.dgabk"})
        self.assertIsNone(self.rounds()[-1]["pii_purge_error"], "정리가 끝난 회차에는 정리 실패 안내가 없음")

    def test_pii_purge_failure_is_reported_not_swallowed(self):
        """마감 뒤 보유기간 지난 개인정보 정리가 실패하면 마감은 남기되, 응답·회차·로그에 드러낸다(전에는 조용히 None)."""
        self.solo()
        self.request(planned_date=self.day)
        boom = RuntimeError("가상 주민 이름이 섞인 예외 메시지")
        with patch("dgpc.privacy.purge_pii", side_effect=boom), self.assertLogs("dgpc", level="ERROR") as logs:
            result = S.close_day(self.con, self.day, "가상 단독 마감")
        self.assertEqual(result["seq"], 1, "정리가 실패해도 마감 회차는 기록됨")
        self.assertIsNone(result["pii_purge"])
        self.assertIn("개인정보", result["pii_purge_error"])
        self.assertIn("파기 실행", result["pii_purge_error"], "다시 실행할 곳을 알려 줌")
        self.assertEqual(self.rounds()[-1]["pii_purge_error"], result["pii_purge_error"], "다시 열어도 그 회차에 정리 실패가 보임")
        joined = "\n".join(logs.output)
        self.assertIn("RuntimeError", joined)
        self.assertNotIn("가상 주민", joined, "로그에는 예외 종류만 — 메시지에 섞인 접수 내용은 남기지 않음")


if __name__ == "__main__":
    unittest.main()
