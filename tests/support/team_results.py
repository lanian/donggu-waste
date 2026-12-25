"""팀 휴대폰의 가상 목록·결과로 실제 PC 가져오기를 돌리는 시험 도우미(self.con·self.request가 있는 UsageHTTPCase와 함께 쓴다)."""
import uuid
from unittest.mock import patch

from test_pc import Phone  # pc/ 경로를 먼저 연다
from dgpc import service as S
from dgpc.pc_collection import save as save_pc_collection
import dgproto as P

DAY = "2026-01-05"
NEXT = "2026-01-06"


class TeamResults:
    def team(self, name):
        phone = Phone(S.registration_text(self.con))
        dev = S.register_device(self.con, phone.code(), name, confirm=True)["device_id"]
        return S.save_crew(self.con, {"name": name, "device_id": dev}), phone

    def plan(self, day, crew, *receipts, at="00:10"):
        with patch("dgpc.assign.now", return_value=f"{day}T{at}:00Z"):
            return S.confirm_plan(self.con, day, {crew: [{"request_id": r["id"]} for r in receipts]})[0]

    def send(self, day, batch, phone, confirmed=True, at="00:15"):
        with patch("dgpc.assign.now", return_value=f"{day}T{at}:00Z"):
            transfer = S.make_bundle(self.con, batch["batch_id"])
            _, payload, receipt = phone.receive(transfer["frames"])
            if confirmed:
                S.confirm_receipt(self.con, transfer["bundle_id"], receipt)
        for stop in payload["stops"]:  # 휴대폰처럼 그날 이 목록을 받은 때까지의 순번을 기억한다(field.js since_seq)
            phone.__dict__.setdefault("since", {}).setdefault((day, stop["request_id"]), phone.seq)
        return transfer, payload["stops"], receipt

    def event(self, day, phone, stop, kind="ATTEMPT", body=None, at="00:40"):
        event = phone.ev(stop, kind, body if body is not None else {"outcome": "DONE"})
        event["device_ts"] = f"{day}T{at}:00Z"
        return event

    def upload(self, day, phone, *events, stamp=None, channel="MAIL"):
        data = phone.seal({"schema": "dg.result/1", "work_date": day, "events": list(events)}, P.TYPE_RESULT)
        with patch("dgpc.results.now", return_value=stamp or f"{day}T01:00:00Z"):
            return data, S.import_result(self.con, data, channel)

    def item(self, day, phone, stop, line, got, confirmed=3, at="00:39", old_app=False, **extra):
        """0.14.82 휴대폰은 이 수량을 몇 개부터·어느 순번 다음부터 셌는지 함께 적는다(web/field.js countedFrom)."""
        prior = next((i.get("prior_collected") or 0 for i in stop.get("items", []) if i["line_id"] == line), 0)
        start = {} if old_app else {"counted_from": {"qty": prior, "seq": getattr(phone, "since", {}).get((day, stop["request_id"]), 0)}}
        return self.event(day, phone, stop, "ITEM_RESULT", {"line_id": line, "qty_confirmed": confirmed, "qty_collected": got, **start, **extra}, at=at)

    def visit(self, day, phone, stop, line, got, outcome, at="00:40", confirmed=3, **extra):
        return [self.item(day, phone, stop, line, got, confirmed, at=at, **extra),
                self.event(day, phone, stop, body={"outcome": outcome, "labels_checked": True, "labels_from": {line: 0}}, at=at)]

    def state(self, r):
        now = S.get_request(self.con, r["id"])
        return now["status"], now["collection"]["previous_total"], now["state"]["remaining_total"]

    def reasons(self, r):
        return [c["conflict_reason"] for c in S.list_conflicts(self.con) if c["request_id"] == r["id"]]

    def link(self, crew, name, device):
        S.save_crew(self.con, {"id": crew, "name": name, "device_id": device})

    def enter(self, r, line, qty, day, stamp=None, **extra):
        """담당자가 [수거 처리]에 이번 수거분을 입력한다. 그 뒤에 파일을 더 가져오는 시험은 stamp로 입력한 때를 맞춘다."""
        now = S.get_request(self.con, r["id"])
        with patch("dgpc.core.now", return_value=stamp or S.now()):
            return save_pc_collection(self.con, r["id"], {"req_ver": now["req_ver"], "basis": now["collection"]["basis"], "labels_checked": True, "collected_on": day,
                                      "items": [{"line_id": line, "qty": qty, **extra}], "reason": "가상 실제 수거", "client_req_id": str(uuid.uuid4())})

    def two_teams(self, count=1):
        """어제 앞 팀, 오늘 다음 팀에 배차하고 두 휴대폰에 목록을 보냈다. 앞 팀 결과는 아직 가져오지 않았다."""
        self.receive_collection_stock()
        first, first_phone = self.team("가상 앞 팀")
        second, second_phone = self.team("가상 다음 팀")
        lines = [self.request() for _ in range(count)]
        _, stops, _ = self.send(DAY, self.plan(DAY, first, *[r for r, _ in lines]), first_phone)
        S.close_day(self.con, DAY)
        batch = self.plan(NEXT, second, *[r for r, _ in lines])
        _, listed, _ = self.send(NEXT, batch, second_phone)
        return first_phone, second_phone, lines, stops, listed, batch
