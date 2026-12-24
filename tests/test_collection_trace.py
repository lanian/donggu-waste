"""확정 수거 누적값을 실제 수거일별 증가분으로 재구성한다."""
import importlib.util
import json
from pathlib import Path
import sys
import unittest
import datetime as dt
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pc"))


class CollectionTraceTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("dgpc.collection"), "실제 수거일별 수량 재구성이 필요합니다")
        from dgpc import collection
        self.C = collection
        self.items = [{"line_id": "chair", "name": "가상 의자", "spec": "고정식", "unit": "EA", "unit_label": "개",
                       "unit_price": 2000, "price_status": "CONFIRMED", "fee_rate_id": "fixture-chair", "qty": 3}]
        self.events = []

    def add(self, seq, kind, body, day="2026-06-01", device="phone-a", gen="g-a", stamp=None):
        self.events.append({"event_id": f"{device}-{gen}-{seq}", "device_id": device, "gen": gen, "device_seq": seq,
                            "kind": kind, "body_json": json.dumps(body), "device_ts": stamp or day + "T01:00:00Z",
                            "imported_at": "2026-07-01T01:00:00Z"})

    def result(self, seq, qty, day="2026-06-01", **kw):
        self.add(seq, "ITEM_RESULT", {"line_id": "chair", "qty_confirmed": 3, "qty_collected": qty}, day, **kw)
        self.add(seq + 1, "ATTEMPT", {"outcome": "DONE" if qty == 3 else "PARTIAL"}, day, **kw)

    def trace(self):
        return self.C.trace_pure(self.items, self.events)

    def test_partial_revisit_is_two_then_one_on_actual_days(self):
        self.result(1, 2)
        self.result(3, 3, "2026-06-30")
        t = self.trace()
        self.assertEqual(t["total"], 3)
        self.assertEqual([(s["date"], s["qty"], s["start"], s["end"]) for s in t["segments"]],
                         [("2026-06-01", 2, 0, 2), ("2026-06-30", 1, 2, 3)])

    def test_unfinalized_change_and_repeated_final_are_not_new_usage(self):
        self.result(1, 1)
        self.add(3, "ITEM_RESULT", {"line_id": "chair", "qty_confirmed": 3, "qty_collected": 3})
        self.assertEqual(self.trace()["total"], 1)
        self.add(4, "ATTEMPT", {"outcome": "DONE"})
        self.add(5, "ATTEMPT", {"outcome": "DONE"})
        self.assertEqual(self.trace()["total"], 3)
        self.assertEqual(len(self.trace()["segments"]), 2)

    def test_correction_trims_latest_units_without_negative_collection_rows(self):
        self.result(1, 2)
        self.result(3, 3, "2026-06-02")
        self.result(5, 1, "2026-06-03")
        self.assertEqual([(s["date"], s["qty"]) for s in self.trace()["segments"]], [("2026-06-01", 1)])
        self.result(7, 2, "2026-06-04")
        self.assertEqual([(s["date"], s["qty"]) for s in self.trace()["segments"]], [("2026-06-01", 1), ("2026-06-04", 1)])

    def mobile(self, *, checked=False, qty=None, day="2026-06-01", line="chair", sticker=None, start=0, **kw):
        """휴대폰이 저장한 결과 한 번. qty를 주면 수량도 함께 저장한다. start=이번 수거가 시작한 개수(이전 수거분), None=범위를 싣지 않던 옛 앱."""
        seq = len(self.events) + 1
        if qty is not None:
            self.add(seq, "ITEM_RESULT", {"line_id": line, "qty_confirmed": 3, "qty_collected": qty}, day, **kw)
            seq += 1
        if sticker:
            self.add(seq, "STICKER_CHECK", {"line_id": line, "result": sticker}, day, **kw)
            seq += 1
        self.add(seq, "ATTEMPT", {"outcome": "PARTIAL", **({"labels_checked": True} if checked else {}),
                                  **({"labels_from": {line: start}} if start is not None and (checked or sticker) else {})}, day, **kw)
        for event in self.events:
            event["mobile"] = 1

    def unchecked(self):
        return [s["qty"] for s in self.trace()["segments"] if s.get("unchecked")]

    def test_saving_again_with_the_label_check_settles_the_same_collection(self):
        self.mobile(qty=2)
        self.assertEqual(self.unchecked(), [2])
        self.mobile(checked=True)
        self.assertEqual(self.unchecked(), [], "빠뜨린 실물 확인을 표시해 다시 저장했다")
        self.assertEqual([(s["date"], s["qty"]) for s in self.trace()["segments"]], [("2026-06-01", 2)], "수량·수거일은 그대로")

    def test_saving_again_without_the_check_keeps_the_hold(self):
        self.mobile(qty=2)
        self.mobile()
        self.assertEqual(self.unchecked(), [2])

    def test_lowering_the_quantity_with_the_check_settles_what_is_left(self):
        self.mobile(qty=3)
        self.mobile(checked=True, qty=2)
        self.assertEqual((self.unchecked(), self.trace()["total"]), ([], 2))

    def test_check_of_another_day_phone_or_addition_does_not_settle_the_earlier_collection(self):
        for later in ({"day": "2026-06-02"}, {"device": "phone-b", "gen": "g-b"}, {"qty": 3, "start": 2}, {"start": 2}, {"start": None}, {"start": "0"}, {"start": -1}):
            with self.subTest(later=later):
                self.events = []
                self.mobile(qty=2)
                self.mobile(checked=True, **later)
                self.assertEqual(self.unchecked(), [2])

    def test_check_does_not_settle_quantity_left_unfinalized_before_its_range(self):
        """전날 수량만 적고 결과를 저장하지 않은 1개는 다음 날 결과와 한 구간이 된다. 휴대폰이 2개째부터 확인했다고 했으면 보류한다."""
        for check in ({"checked": True}, {"sticker": "OK"}):
            for start, held in ((1, [2]), (-1, [2]), ("0", [2]), (0, []), (None, [])):
                with self.subTest(check=check, start=start):
                    self.events = []
                    self.add(1, "ITEM_RESULT", {"line_id": "chair", "qty_confirmed": 3, "qty_collected": 1})
                    self.mobile(qty=2, day="2026-06-02", start=start, **check)
                    self.assertEqual((self.unchecked(), self.trace()["total"]), (held, 2))

    def test_check_does_not_settle_an_item_outside_its_range(self):
        self.items.append({**self.items[0], "line_id": "desk", "name": "가상 책상"})
        self.add(1, "ITEM_RESULT", {"line_id": "chair", "qty_confirmed": 3, "qty_collected": 1})
        self.mobile(checked=True, qty=2, line="desk", day="2026-06-02")
        self.assertEqual([(s["line_id"], bool(s.get("unchecked"))) for s in self.trace()["segments"]], [("chair", True), ("desk", False)])

    def test_check_after_loading_more_in_the_same_visit_covers_the_whole_visit(self):
        """휴대폰의 '이번 수거 수량'은 그 목록에서 실은 전체다. 1개 저장 → 2개로 늘리고 확인하면 2개를 확인한 것이다."""
        self.mobile(qty=1)
        self.mobile(checked=True, qty=2)
        self.assertEqual((self.unchecked(), self.trace()["total"]), ([], 2))

    def test_general_check_does_not_settle_an_item_recorded_as_missing_its_sticker(self):
        for result in ("MISSING", "MISMATCH"):
            with self.subTest(result=result):
                self.events = []
                self.mobile(checked=True, qty=2, sticker=result)
                self.assertEqual(self.unchecked(), [2])
                self.mobile(checked=True)
                self.assertEqual(self.unchecked(), [2], "없음·불일치로 적은 품목은 그 품목을 다시 확인해야 한다")
                self.mobile(sticker="OK")
                self.assertEqual(self.unchecked(), [])

    def test_item_without_its_sticker_stays_held_when_loaded_later_the_same_day(self):
        self.mobile(qty=0, sticker="MISSING")
        self.mobile(checked=True, qty=2)
        self.assertEqual(self.unchecked(), [2], "없음으로 두고 갔다가 나중에 실은 것도 그 품목을 다시 확인해야 한다")
        self.mobile(checked=True, qty=3)
        self.assertEqual(self.unchecked(), [2, 1])
        self.mobile(sticker="OK")
        self.assertEqual(self.unchecked(), [])
        self.events = []
        self.mobile(qty=0, sticker="MISSING")
        self.mobile(checked=True, qty=2, day="2026-06-02")
        self.assertEqual(self.unchecked(), [], "다음 방문에는 앞 방문의 기록이 이어지지 않는다")

    def test_missing_sticker_found_after_the_check_holds_that_days_collection_again(self):
        """확인해 저장한 뒤 배출표가 없는 것을 알고 '없음'으로 바꾸면 결과를 다시 저장하지 않아도 보류하고, 잘못 눌러 '확인'으로 되돌리면 푼다."""
        def note(result, **kw):
            self.add(len(self.events) + 1, "STICKER_CHECK", {"line_id": "chair", "result": result}, **kw)
            self.events[-1]["mobile"] = 1
        self.mobile(checked=True, qty=2)
        self.assertEqual(self.unchecked(), [])
        note("MISSING", day="2026-06-02")
        note("MISSING", device="phone-b", gen="g-b")
        self.assertEqual(self.unchecked(), [], "다른 날·다른 휴대폰의 기록은 그날 확인한 것을 되돌리지 않는다")
        self.events = self.events[:2]
        note("MISMATCH")
        self.assertEqual(self.unchecked(), [2])
        note("OK")
        self.assertEqual(self.unchecked(), [])
        note("MISSING")
        self.mobile(checked=True)
        self.assertEqual(self.unchecked(), [2], "전체 확인을 다시 저장해도 풀리지 않는다")
        self.mobile(sticker="OK")
        self.assertEqual(self.unchecked(), [])

    def test_sticker_ok_does_not_settle_quantity_never_confirmed(self):
        self.mobile(qty=2)
        for result in ("MISSING", "OK"):
            self.add(len(self.events) + 1, "STICKER_CHECK", {"line_id": "chair", "result": result})
            self.events[-1]["mobile"] = 1
            self.assertEqual(self.unchecked(), [2], "확인해 저장한 적이 없으면 결과를 다시 저장할 때까지 보류한다")

    def test_sticker_noted_on_an_earlier_day_does_not_judge_todays_collection(self):
        """전날 스티커만 적고 결과를 저장하지 않았다. 휴대폰은 새 날짜 목록에서 그 기록을 보지 않으므로 PC도 오늘 수거분에 쓰지 않는다."""
        for result, checked, held in (("OK", False, [1]), ("MISSING", True, [])):
            with self.subTest(result=result):
                self.events = []
                self.add(1, "STICKER_CHECK", {"line_id": "chair", "result": result})
                self.mobile(qty=1, day="2026-06-02", checked=checked)
                self.assertEqual((self.unchecked(), self.trace()["total"]), (held, 1))

    def test_old_app_missing_sticker_still_holds_after_midnight(self):
        """확인 범위를 싣지 않던 옛 앱은 '없음' 품목을 알려 주지 못한다. 자정을 넘겨 저장했어도 그 품목은 보류한다."""
        for result, held in (("MISSING", [2]), ("MISMATCH", [2]), ("OK", [])):
            with self.subTest(result=result):
                self.events = []
                self.add(1, "STICKER_CHECK", {"line_id": "chair", "result": result})
                self.mobile(checked=True, qty=2, day="2026-06-02", start=None)
                self.assertEqual((self.unchecked(), self.trace()["total"]), (held, 2))
        self.events = []
        self.add(1, "STICKER_CHECK", {"line_id": "chair", "result": "MISSING"}, device="phone-b", gen="g-b")
        self.mobile(checked=True, qty=2, day="2026-06-02", start=None)
        self.assertEqual(self.unchecked(), [], "다른 휴대폰의 기록은 쓰지 않는다")

    def test_old_app_missing_sticker_is_used_once_and_the_last_note_counts(self):
        def note(seq, result, day):
            self.add(seq, "STICKER_CHECK", {"line_id": "chair", "result": result}, day)
        note(1, "MISSING", "2026-06-01")
        self.mobile(checked=True, qty=1, day="2026-06-02", start=None)
        self.mobile(checked=True, qty=2, day="2026-06-03", start=None)
        self.assertEqual([(s["date"], bool(s.get("unchecked"))) for s in self.trace()["segments"]], [("2026-06-02", True), ("2026-06-03", False)],
                         "이미 결과를 저장한 뒤의 수거까지 보류하지 않는다")
        for later in ("2026-06-02", "2026-06-03"):  # 적은 날과 같은 날 저장, 하루 지나 저장
            with self.subTest(later=later):
                self.events = []
                note(1, "MISSING", "2026-06-01")
                note(2, "OK", "2026-06-02")
                self.mobile(checked=True, qty=1, day=later, start=None)
                self.assertEqual(self.unchecked(), [], "나중에 확인으로 바꿨으면 보류하지 않는다")

    def test_out_of_order_import_reconstructs_phone_sequence(self):
        self.result(1, 1)
        self.result(3, 3, "2026-06-02")
        self.events = self.events[2:] + self.events[:2]
        self.assertEqual([(s["date"], s["qty"]) for s in self.trace()["segments"]], [("2026-06-01", 1), ("2026-06-02", 2)])

    def test_new_phone_or_generation_reset_is_independent(self):
        self.result(100, 3)
        self.result(1, 1, "2026-06-02", gen="g-b")
        self.assertEqual(self.trace()["total"], 1)
        self.result(1, 2, "2026-06-03", device="phone-b", gen="g-b")
        self.assertEqual(self.trace()["total"], 2)

    def test_field_item_pending_price_and_later_link_are_preserved(self):
        self.add(1, "FIELD_ITEM_ADD", {"line_id": "field", "name": "가상 현장 품목", "qty": 2, "price_status": "PENDING"})
        self.add(2, "ITEM_RESULT", {"line_id": "field", "qty_confirmed": 2, "qty_collected": 2})
        self.add(3, "ATTEMPT", {"outcome": "DONE"})
        self.assertEqual(self.trace()["total"], 2)
        field = next(x for x in self.trace()["lines"] if x["line_id"] == "field")
        self.assertIsNone(field["price"])
        linked = self.C.trace_pure(self.items, self.events, [{"line_id": "field", "unit_price": 4000, "fee_rate_id": "fixture-link"}])
        self.assertEqual(next(x for x in linked["lines"] if x["line_id"] == "field")["price"], 4000)

    def test_bad_timestamp_uses_import_time_and_kst_day(self):
        self.add(1, "ITEM_RESULT", {"line_id": "chair", "qty_confirmed": 3, "qty_collected": 1})
        self.add(2, "ATTEMPT", {"outcome": "PARTIAL"}, stamp="2099-01-01T00:00:00Z")
        self.assertEqual(self.trace()["segments"][0]["date"], "2026-07-01")
        self.events[-1]["device_ts"] = "2026-06-01T15:00:00Z"
        self.assertEqual(self.trace()["segments"][0]["date"], "2026-06-02")

    def test_invalid_events_do_not_crash_or_invent_quantities(self):
        self.add(1, "ITEM_RESULT", {"line_id": "unknown", "qty_confirmed": 3, "qty_collected": 3})
        self.add(2, "ATTEMPT", {"outcome": []})
        self.add(3, "ITEM_RESULT", [])
        self.add(4, "ATTEMPT", {"outcome": "DONE"})
        self.assertEqual(self.trace()["total"], 0)

    def test_future_device_clock_is_checked_against_receipt_time_not_today(self):
        self.result(1, 1, "2026-06-02")
        for event in self.events:
            event["imported_at"] = "2026-06-01T01:00:00Z"
        class Clock(dt.datetime):
            day = 1
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 6, cls.day, 2, tzinfo=dt.timezone.utc).astimezone(tz) if tz else cls(2026, 6, cls.day, 2)
        with patch("dgpc.core.dt.datetime", Clock):
            first = self.trace()["segments"][0]["date"]
            Clock.day = 3
            second = self.trace()["segments"][0]["date"]
        self.assertEqual((first, second), ("2026-06-01", "2026-06-01"))


if __name__ == "__main__":
    unittest.main()
