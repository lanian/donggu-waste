"""동별 업무량은 한국시간 방문일과 확정된 수거 증가분에 따른다."""
import unittest
from unittest.mock import patch

import test_label_usage as fixture
from dgpc import collection, core as C, fees


class DongWorkloadTests(unittest.TestCase):
    setUp = fixture.LabelUsageTests.setUp
    tearDown = fixture.LabelUsageTests.tearDown
    request = fixture.LabelUsageTests.request
    events = fixture.LabelUsageTests.events

    def visit(self, request, line, total, when, outcome="PARTIAL", *, imported=None, applied="APPLIED"):
        self.events(request, [
            ("ITEM_RESULT", {"line_id": line, "qty_confirmed": 5, "qty_collected": total}),
            ("ATTEMPT", {"outcome": outcome}),
        ], applied=applied)
        batch = f"usage-import-{self.import_seq}"
        self.con.execute("UPDATE result_event SET device_ts=? WHERE import_id=?", (when, batch))
        self.con.execute("UPDATE result_import SET imported_at=? WHERE id=?", (imported or when, batch))

    def measure(self, *requests):
        from dgpc import dong_workload
        periods = [("2026-07-01", "2026-07-31"), ("2026-06-01", "2026-06-30")]
        keys = ("visits", "units", "work_min", "extra_min", "volume_m3", "heavy_visits")
        groups = [{r["dong"] or "": dict.fromkeys(keys, 0) for r in requests} for _ in periods]
        dong_workload.add_workload(self.con, requests, periods, groups)
        return groups

    def test_corrected_collection_and_revisit_each_use_their_own_period(self):
        request, line = self.request(qty=5)
        request["extra_work_min"] = 20
        self.con.execute("UPDATE request_item SET name='냉장고',spec='' WHERE line_id=?", (line,))
        fees.save_volume_override(self.con, self.fee, 1.25)
        self.visit(request, line, 2, "2026-06-30T01:00:00Z")
        self.visit(request, line, 1, "2026-06-30T02:00:00Z")
        self.visit(request, line, 3, "2026-06-30T15:00:00Z")
        self.visit(request, line, 3, "2026-07-02T01:00:00Z", "ON_HOLD")
        july, june = (period["충장동"] for period in self.measure(request))
        self.assertEqual(june, dict(visits=1, units=1, work_min=30, extra_min=20, volume_m3=1.25, heavy_visits=1))
        self.assertEqual(july, dict(visits=2, units=2, work_min=20, extra_min=0, volume_m3=2.5, heavy_visits=1))

    def test_earlier_positive_visit_and_field_added_item(self):
        request, line = self.request(qty=5)
        request["extra_work_min"] = 15
        C.set_setting(self.con, "service_min_base", 7)
        C.set_setting(self.con, "service_min_per_item", 6)
        self.visit(request, line, 1, "2026-05-30T00:00:00Z")
        self.events(request, [
            ("FIELD_ITEM_ADD", {"line_id": "field-heavy", "name": "김치냉장고"}),
            ("ITEM_RESULT", {"line_id": "field-heavy", "qty_confirmed": 2, "qty_collected": 2}),
            ("ATTEMPT", {"outcome": "DONE"}),
        ])
        batch = f"usage-import-{self.import_seq}"
        self.con.execute("UPDATE result_event SET device_ts='2026-07-01T03:00:00+09:00' WHERE import_id=?", (batch,))
        self.con.execute("UPDATE result_import SET imported_at='2026-08-20T03:00:00Z' WHERE id=?", (batch,))
        july, june = (period["충장동"] for period in self.measure(request))
        self.assertEqual(july, dict(visits=1, units=2, work_min=27, extra_min=0, volume_m3=1.2, heavy_visits=1))
        self.assertEqual(june["visits"], 0)

    def test_later_zero_correction_retires_prior_load_and_moves_one_time_extra(self):
        request, line = self.request(qty=5)
        request.update(dong=None, extra_work_min=20)
        self.con.execute("UPDATE request_item SET name='냉장고',spec='' WHERE line_id=?", (line,))
        self.visit(request, line, 1, "2026-06-30T01:00:00Z")
        self.visit(request, line, 0, "2026-07-01T02:00:00Z", "NOT_COLLECTED")
        self.visit(request, line, 2, "2026-07-02T03:00:00Z")
        july, june = (period[""] for period in self.measure(request))
        self.assertEqual(june, dict(visits=1, units=0, work_min=5, extra_min=0, volume_m3=0, heavy_visits=0))
        self.assertEqual(july, dict(visits=2, units=2, work_min=40, extra_min=20, volume_m3=1.8, heavy_visits=1))

    def test_valid_scoped_attempt_only_and_future_device_clock_falls_back(self):
        request, line = self.request()
        request["extra_work_min"] = 30
        stale, stale_line = self.request()
        outside, outside_line = self.request(dong="동명동")
        self.visit(stale, stale_line, 1, "2026-03-03T00:00:00Z")
        self.visit(outside, outside_line, 2, "2026-06-01T00:00:00Z")
        self.visit(request, line, 0, "2030-07-01T00:00:00Z", "NOT_COLLECTED", imported="2026-07-01T01:00:00Z")
        self.visit(request, line, 2, "2026-07-07T00:00:00Z", applied="CONFLICT")
        self.visit(request, line, 0, "2026-07-08T00:00:00Z", outcome="BAD")
        with patch.object(collection, "read_traces", wraps=collection.read_traces) as read:
            july, june = (period["충장동"] for period in self.measure(request, stale))
        traced = {r["id"] for call in read.call_args_list for r in call.args[1]}
        self.assertEqual(traced, {request["id"]})
        self.assertEqual(july, dict(visits=1, units=0, work_min=5, extra_min=0, volume_m3=0, heavy_visits=0))
        self.assertEqual(june["visits"], 0)


if __name__ == "__main__":
    unittest.main()
