"""확정 후 접수 정정·취소 시 배차표와 휴대폰으로 낡은 지시가 나가지 않는지 확인한다."""
import base64
import hashlib
import unittest
import uuid
from unittest.mock import patch

import test_label_usage_api as fixtures
import dgproto as P
from dgpc import area, assign, core, intake, service, store


class DispatchRevalidationTest(fixtures.UsageHTTPCase):
    post_timeout = 30

    def setUp(self):
        super().setUp()
        self.day = core.today_kst()
        depot = {'label': '가상 차고지', 'lat': 35.1462, 'lon': 126.9233}
        service.save_settings(self.con, {'depot': depot, 'unload_site': {**depot, 'label': '가상 반입장'}})
        self.team = service.save_crew(self.con, {'name': '가상 첫팀', 'capacity_m3': 2})
        self.other = service.save_crew(self.con, {'name': '가상 둘팀', 'capacity_m3': 8})
        area.save_dong(self.con, {'name': '가상첫동', 'crew_id': self.team, 'depot': depot})
        area.save_dong(self.con, {'name': '가상둘동', 'crew_id': self.other, 'depot': {**depot, 'lat': 35.1412}})
        self.body = {**self.request_body(), 'lat': 35.1489, 'lon': 126.9175, 'dong': '가상첫동', 'planned_date': self.day}
        self.rid = service.create_request(self.con, self.body)['id']

    def confirm(self, ids=None):
        # 변경 표식이 없는 구형 수기 배정도 같은 기준으로 검사한다.
        batch, = assign.confirm_plan(self.con, self.day, {self.team: [{'request_id': i} for i in ids or [self.rid]]})
        return batch['batch_id']

    def calculate(self):
        status, data, _ = self.post('route', {'date': self.day, 'crew_ids': [self.team, self.other],
                                             'time_limit': 1}, self.admin_cookie)
        self.assertEqual(status, 200, data)
        return data

    def save(self, result):
        plan = {r['crew_id']: r['stops'] for r in result['routes']}
        status, data, _ = self.post('assign', {'date': self.day, 'plan': plan,
                                              'depot_basis': result['depot_basis']}, self.admin_cookie)
        self.assertEqual(status, 200, data)
        return {b['crew_id']: b['batch_id'] for b in data}

    def edit(self, qty=1, **changes):
        req = service.get_request(self.con, self.rid)
        item = {**self.body['items'][0], 'qty': qty, 'line_id': req['items'][0]['line_id']}
        status, data, _ = self.post('requests/' + self.rid, {
            **self.body, 'items': [item], 'req_ver': req['req_ver'], 'reason': '가상 정정', **changes,
        }, self.admin_cookie)
        self.assertEqual(status, 200, data)
        return data

    def send_card(self, batch):
        status, batches = self.get('batches?date=' + self.day + '&for_send=1', self.worker_cookie)
        self.assertEqual(status, 200, batches)
        return next(b for b in batches if b['id'] == batch)

    def issue(self, batch, endpoint='guest-work-lists'):
        status, data, _ = self.post(endpoint, {'batch_id': batch, 'include_route': True}, self.worker_cookie)
        self.assertEqual(status, 200, data)
        return data['count']

    def assert_held(self, batch):
        self.assertTrue(self.send_card(batch).get('route_review_needed'))
        for protected in (False, True):
            with self.assertRaisesRegex(core.UserError, '다시 계산'):
                assign.dispatch_sheet(self.con, batch, protected=protected)
        with self.assertRaisesRegex(core.UserError, '다시 계산'):
            assign.build_daylist(self.con, batch)
        for endpoint in ('guest-work-lists', 'guest-lists', 'bundles'):
            status, data, _ = self.post(endpoint, {'batch_id': batch}, self.worker_cookie)
            self.assertEqual(status, 409, data)
            self.assertIn('다시 계산', data['error'])

    def upgrade_previous_ledger(self):
        # 구조 22의 변경 이력만 남은 가상 장부. 이력은 보존한 채 실제 구조 변경 경로를 거친다.
        self.con.execute('PRAGMA user_version=22')
        self.assertEqual(store.run_migrations(self.con), [23])
        self.assertEqual(store.run_migrations(self.con), [])

    def test_upgrade_detects_changed_load_after_confirm_even_in_same_second(self):
        batch = self.confirm()
        with patch('dgpc.dispatch_review.flag'):
            self.edit(qty=5)
            self.edit(qty=5, memo='연락사항 수정')
        self.upgrade_previous_ledger()
        self.assert_held(batch)

    def test_upgrade_does_not_hold_contact_changes_or_preapproval_edits(self):
        self.edit(qty=2)
        batch = self.confirm()
        self.issue(batch)
        with patch('dgpc.dispatch_review.flag'):
            self.edit(qty=2, phone='01000001001')
        self.upgrade_previous_ledger()
        card = self.send_card(batch)
        self.assertFalse(card['route_review_needed'])
        self.assertTrue(card['guest_resend_needed'])
        self.assertEqual(self.issue(batch), 1)
        self.assertFalse(self.send_card(batch)['resend_needed'])

    def test_upgrade_keeps_last_cancel_visible_until_empty_replacement(self):
        batch = self.confirm()
        self.issue(batch)
        with patch('dgpc.dispatch_review.flag'):
            self.assertEqual(self.post('requests/' + self.rid + '/cancel',
                                       {'reason': '기존판 취소'}, self.worker_cookie)[0], 200)
        self.upgrade_previous_ledger()
        self.assertTrue(self.send_card(batch)['guest_resend_needed'])
        self.assertEqual(self.issue(batch), 0)
        self.assertFalse(self.send_card(batch)['resend_needed'])

    def test_upgrade_respects_already_reissued_contact_update(self):
        batch = self.confirm()
        self.issue(batch)
        with patch('dgpc.dispatch_review.flag'):
            self.edit(phone='01000001001')
        self.issue(batch)
        self.upgrade_previous_ledger()
        self.assertFalse(self.send_card(batch)['resend_needed'])

    def test_quantity_change_keeps_history_but_holds_new_paper_and_qr_until_calculated(self):
        service.save_volume_override(self.con, self.body['items'][0]['fee_rate_id'], 1.6)
        batch = self.save(self.calculate())[self.team]
        self.assertEqual(self.issue(batch), 1)
        saved = self.con.execute('SELECT route_json FROM assignment_batch WHERE id=?', (batch,)).fetchone()[0]
        changed = self.edit(qty=2)
        self.assertTrue(changed.get('route_review_needed'))
        self.assert_held(batch)
        self.assertEqual(saved, self.con.execute('SELECT route_json FROM assignment_batch WHERE id=?', (batch,)).fetchone()[0])
        status, batches = self.get('batches?date=' + self.day + '&route_map=1', self.worker_cookie)
        self.assertEqual(status, 200)
        route = next(b for b in batches if b['id'] == batch)
        self.assertNotEqual(route['map_route']['history']['state'], 'CURRENT')
        result = self.calculate()
        self.assertIn('3.2', result['unassigned'][0]['reason'])
        self.assert_held(batch)
        self.edit(qty=1, dong='가상둘동')
        self.assert_held(batch)
        new = self.save(self.calculate())
        self.assertEqual(self.issue(new[self.other]), 1)
        self.assertEqual(self.issue(new[self.team]), 0)
        self.assertFalse(self.send_card(new[self.other]).get('route_review_needed'))

    def test_dong_correction_on_existing_batch_holds_even_if_quantity_and_coordinates_match(self):
        batch = self.confirm()
        self.edit(dong='가상둘동')
        self.assert_held(batch)

    def test_bulk_change_holds_only_that_batch_and_cancel_releases_hold(self):
        batch = self.confirm()
        bulk = service.set_requests_dong(self.con, [self.rid], '가상둘동')
        self.assertTrue(bulk.get('route_review_needed'))
        self.assert_held(batch)
        service.cancel_request(self.con, self.rid, '가상 취소')
        self.assertFalse(self.send_card(batch).get('route_review_needed'))
        self.assertEqual(self.issue(batch), 0)

    def test_contact_only_change_keeps_route_but_extra_work_requires_review(self):
        batch = self.confirm()
        self.assertEqual(self.issue(batch), 1)
        self.assertEqual(self.issue(batch, 'guest-lists'), 1)
        result = self.edit(phone='01000001001', memo='가상 메모')
        self.assertTrue(result['resend_needed'])
        self.assertFalse(result.get('route_review_needed'))
        card = self.send_card(batch)
        self.assertFalse(card.get('route_review_needed'))
        self.assertTrue(card.get('guest_resend_needed'))
        self.assertEqual(card.get('guest_replacements'), ['guest_work_list'])
        self.assertEqual(self.issue(batch), 1)
        self.assertFalse(self.send_card(batch).get('guest_resend_needed'))
        self.assertEqual(assign.dispatch_sheet(self.con, batch)['stops'][0]['phone'], '01000001001')
        self.edit(extra_work_min=40)
        self.assert_held(batch)

    def test_registered_cancel_and_empty_replacement_within_same_second(self):
        raw = uuid.uuid4().bytes + P.pub_raw(P.gen_key()) + P.pub_raw(P.gen_key())
        code = base64.urlsafe_b64encode(raw + hashlib.sha256(raw).digest()[:4]).decode().rstrip('=')
        phone = service.register_device(self.con, 'DGD1.' + code, confirm=True)
        service.save_crew(self.con, {'id': self.team, 'name': '가상 첫팀', 'device_id': phone['device_id']})
        batch = self.confirm()
        stamp = core.now()
        with patch.object(assign, 'now', return_value=stamp), patch.object(intake, 'now', return_value=stamp):
            bid = assign.make_bundle(self.con, batch)['bundle_id']
            result = service.cancel_request(self.con, self.rid, '가상 취소')
            self.assertTrue(result['field_notice_needed'])
            original = core.one(self.con, 'SELECT frames_json, receipt_code FROM transfer_bundle WHERE id=?', (bid,))
            self.assertIsNone(original['frames_json'])
            self.assertTrue(original['receipt_code'])
            self.assertTrue(self.send_card(batch)['resend_needed'])
            self.assertEqual(assign.make_bundle(self.con, batch)['count'], 0)
            self.assertFalse(self.send_card(batch)['resend_needed'])

    def test_last_cancel_after_guest_qr_needs_phone_notice_and_empty_replacement(self):
        batch = self.confirm()
        self.assertEqual(self.issue(batch), 1)
        status, cancelled, _ = self.post('requests/' + self.rid + '/cancel', {'reason': '가상 취소'}, self.worker_cookie)
        self.assertEqual(status, 200)
        self.assertTrue(cancelled['field_notice_needed'])
        card = self.send_card(batch)
        self.assertEqual(card['stops'], [])
        self.assertTrue(card['resend_needed'])
        self.assertTrue(card.get('guest_resend_needed'))
        self.assertEqual(self.issue(batch), 0)
        self.assertFalse(self.send_card(batch).get('guest_resend_needed'))

    def test_dong_office_gets_same_recalculation_notice(self):
        batch = self.confirm()
        req = service.get_request(self.con, self.rid)
        did = area.get_dong(self.con, '가상첫동')['id']
        status, edited, _ = self.post('dong-work/requests/' + self.rid, {
            **self.body, 'dong_id': did, 'reason': '가상 약속 변경', 'req_ver': req['req_ver'],
            'appt_start': '10:00', 'appt_end': '10:20',
        }, self.worker_cookie)
        self.assertEqual(status, 200, edited)
        self.assertTrue(edited.get('route_review_needed'))
        self.assert_held(batch)

    def test_bulk_cancel_requires_replacement_by_channel_even_with_same_second_issues(self):
        other_id = service.create_request(self.con, self.body)['id']
        batch = self.confirm([self.rid, other_id])
        for endpoint in ('guest-lists', 'guest-work-lists'):
            self.assertEqual(self.issue(batch, endpoint), 2)
        cancel = service.cancel_requests(self.con, [self.rid], 'RESIDENT')
        self.assertEqual(cancel['field_notice_needed'], 1)
        self.assertTrue(self.send_card(batch).get('guest_resend_needed'))
        self.assertEqual(self.issue(batch), 1)
        self.assertTrue(self.send_card(batch).get('guest_resend_needed'))
        self.assertEqual(self.issue(batch, 'guest-lists'), 1)
        self.assertFalse(self.send_card(batch).get('guest_resend_needed'))

    def test_superseded_guest_assignment_still_needs_empty_replacement(self):
        batch = self.confirm()
        self.assertEqual(self.issue(batch), 1)
        empty, = assign.confirm_plan(self.con, self.day, {self.team: []})
        self.assertTrue(self.send_card(empty['batch_id']).get('guest_resend_needed'))
        self.assertEqual(self.issue(empty['batch_id']), 0)
        self.assertFalse(self.send_card(empty['batch_id']).get('guest_resend_needed'))

    def test_unissued_cancel_does_not_show_unnecessary_phone_notice(self):
        batch = self.confirm()
        self.assertFalse(service.cancel_request(self.con, self.rid, '가상 취소')['field_notice_needed'])
        self.assertFalse(self.send_card(batch).get('guest_resend_needed'))


if __name__ == '__main__':
    unittest.main()
