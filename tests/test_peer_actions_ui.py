"""실제 PC 라우터·DOM에서 변경 요청과 원본 결정을 검증한다. HTTP 응답과 접수는 가상 자료."""
import os
import sys
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_peer_ui import DONGS, FakeApi, NODE_A, TODAY, fixture_server, open_page, record


def action(key, kind='SCHEDULE', **overrides):
    return dict({
        'id': key, 'peer_id': NODE_A, 'direction': 'in', 'request_id': 'r1', 'receipt_no': key,
        'actor': '가상 요청자', 'dong': '가상1동', 'action': kind, 'status': 'PENDING',
        'roles': ['ADMIN', 'INTAKE', 'DONG'], 'auto': not kind.endswith('_FIX'),
        'data': {'planned_date': '2026-12-08', 'code': 'OTHER', 'text': '가상 일정'},
        'current': {'status': 'RECEIVED', 'planned_date': TODAY, 'dong': '가상1동', 'req_ver': 2,
                    'paid_total': 0, 'pay_status': 'UNPAID'},
        'base_req_ver': 2, 'base_revision': 5, 'updated_at': TODAY, 'reason': '', 'stale': False,
    }, **overrides)


class ActionApi(FakeApi):
    def __init__(self):
        super().__init__()
        self.actions = []
        self.records = [record(1, '가상1동', crew_name=None, items=[], refunds=[])]
        self.assigned = DONGS[0]
        self.second_page = threading.Event()

    def allowed_dongs(self):
        return [self.assigned['name']] if self.role == 'DONG' else None

    def answer(self, method, endpoint, qs, body):
        if endpoint == 'peer/records' and qs.get('offset') == '200':
            self.second_page.set()
        if endpoint == 'peer/actions':
            return 200, {'actions': self.actions}
        if endpoint == 'peer/action':
            row = action('보낸-가상', body['action'], direction='out', status='QUEUED', current=None,
                         request_id=body['id'], data=body['data'], dong=self.records[0]['dong'])
            self.actions.append(row)
            return 200, row
        if endpoint == 'peer/decision':
            row = next(r for r in self.actions if r['id'] == body['action_id'])
            row.update(status='APPROVED' if body['approve'] else 'REJECTED', reason=body['reason'])
            return 200, {'id': row['id'], 'status': row['status'], 'reason': row['reason'], 'manual': not row['auto']}
        status, answer = super().answer(method, endpoint, qs, body)
        if endpoint == 'bootstrap' and self.role == 'DONG':
            answer['dongs'] = [self.assigned]
            answer['me']['dong_ids'] = [self.assigned['id']]
        if endpoint == 'peer/record' and status == 200:
            answer['items'] = self.records[0]['items']
        return status, answer


class PeerActionUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.addClassCleanup(cls.pw.stop)
        cls.browser = cls.pw.chromium.launch(executable_path=os.environ.get('CHROME') or cls.pw.chromium.executable_path, headless=True)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.fake = ActionApi()
        self.url = self.enterContext(fixture_server(self.fake))

    def open(self, role, route):
        context, page, errors = open_page(self.browser, self.url, self.fake, role, route)
        self.addCleanup(self.assertEqual, errors, [])
        self.addCleanup(context.close)
        return page

    def compose(self, page, kind):
        page.get_by_role('button', name='변경 요청 작성').click()
        dialog = page.get_by_role('dialog', name='변경 요청 작성')
        dialog.get_by_label('요청 종류').select_option(kind)
        return dialog

    def test_dong_requests_all_business_payloads_and_sees_sent_status(self):
        page = self.open('DONG', '#/dongs')
        page.get_by_role('button', name='다른 PC 접수', exact=True).click()
        page.get_by_role('link', name='DG-20261207-0001').click()
        scenarios = [
            ('SCHEDULE', {'planned_date': '2026-12-08', 'code': 'OTHER', 'text': '가상 일정'}),
            ('DONG', {'dong': '가상2동', 'reason': '가상 관할'}),
            ('CANCEL', {'code': 'OTHER', 'reason': '가상 취소'}),
            ('PAYMENT', {'amount': 1200, 'method': '현장 현금', 'paid_on': TODAY, 'receipt_ref': '가상 영수증'}),
        ]
        for kind, data in scenarios:
            with self.subTest(kind=kind):
                dialog = self.compose(page, kind)
                self.fill_data(dialog, data)
                dialog.get_by_role('button', name='요청 보내기').click()
                expect(dialog).to_have_count(0)
                self.assertEqual(self.fake.posts('peer/action')[-1]['body'], {'peer_id': NODE_A, 'id': 'r1', 'action': kind, 'data': data})
        page.get_by_role('link', name='보낸 요청').click()
        expect(page.get_by_text('전송 대기', exact=True)).to_have_count(4)
        self.assertEqual(self.fake.posts('peer/decision'), [])

    def fill_data(self, dialog, data):
        for field, value in data.items():
            node = dialog.locator(f'[name="{field}"]')
            if field in ('method', 'code'):
                node.select_option(value)
            else:
                node.fill(str(value))

    def test_history_corrections_and_refund_keep_distinct_from_cancellation(self):
        self.fake.records[0].update(status='DONE', paid_total=5000, refunds=[{'status': 'REQUESTED', 'count': 1, 'amount': 1000}])
        page = self.open('INTAKE', '#/peer/' + NODE_A + ',r1')
        for kind in ('DISPATCH_FIX', 'COLLECTION_FIX', 'PAYMENT_FIX', 'REFUND_FIX', 'REFUND', 'CANCEL'):
            with self.subTest(kind=kind):
                dialog = self.compose(page, kind)
                self.assertIn('CANCEL', dialog.locator('select[name=action] option').evaluate_all('(xs) => xs.map(x => x.value)'))
                data = {'note': '가상 ' + kind}
                if kind == 'REFUND':
                    data['amount'] = 1000
                if kind == 'CANCEL':
                    expect(dialog).to_contain_text('환불 여부')
                    expect(dialog).to_contain_text('5,000원')
                    data = {'code': 'OTHER', 'reason': '납부 후 실제 취소'}
                self.fill_data(dialog, data)
                dialog.get_by_role('button', name='요청 보내기').click()
                expect(dialog).to_have_count(0)
                self.assertEqual(self.fake.posts('peer/action')[-1]['body']['data'], data)
        self.fake.records[0].update(status='CANCELLED')
        page.reload()
        dialog = self.compose(page, 'PAYMENT_FIX')
        options = dialog.locator('select[name=action] option').evaluate_all('(xs) => xs.map(x => x.value)')
        self.assertTrue({'CANCEL', 'SCHEDULE', 'PAYMENT'}.isdisjoint(options))
        self.assertTrue({'PAYMENT_FIX', 'COLLECTION_FIX', 'REFUND', 'REFUND_FIX'} <= set(options))

    def test_approval_rejection_manual_and_conflicts(self):
        self.fake.actions = [action('일정1'), action('반려2'), action('정정3', 'COLLECTION_FIX', data={'note': '가상 수거 이력'}),
                             action('충돌4', stale=True), action('종료5', status='CONFLICT', reason='원본 변경'),
                             action('중복6', origin_conflict=True)]
        page = self.open('ADMIN', '#/requests')
        page.get_by_role('button', name='다른 PC 접수', exact=True).click()
        page.get_by_role('link', name='업무 요청함').click()
        def row(key):
            return page.get_by_role('row').filter(has_text=key)
        expect(row('일정1')).to_contain_text(TODAY)
        expect(row('일정1')).to_contain_text('2026-12-08')
        row('일정1').get_by_role('button', name='승인', exact=True).click()
        dialog = page.get_by_role('dialog')
        dialog.get_by_role('button', name='승인', exact=True).click()
        expect(dialog).to_have_count(0)
        expect(row('일정1').locator('.chip')).to_have_text('승인')
        row('반려2').get_by_role('button', name='반려', exact=True).click()
        dialog.get_by_role('button', name='반려', exact=True).click()
        expect(dialog.get_by_role('alert')).to_contain_text('반려 사유')
        dialog.get_by_label('반려 사유').fill('가상 반려')
        dialog.get_by_role('button', name='반려', exact=True).click()
        expect(row('반려2')).to_contain_text('가상 반려')
        row('정정3').get_by_role('button', name='처리 완료 기록').click()
        expect(dialog).to_contain_text('기존 업무 화면')
        dialog.get_by_role('button', name='처리 완료 기록').click()
        expect(row('정정3')).to_contain_text('처리 완료')
        for key in ('충돌4', '중복6', '종료5'):
            self.assertEqual(row(key).get_by_role('button', name='승인', exact=True).count(), 0)
        self.assertEqual([c['body'] for c in self.fake.posts('peer/decision')], [
            {'action_id': '일정1', 'approve': True, 'reason': ''}, {'action_id': '반려2', 'approve': False, 'reason': '가상 반려'},
            {'action_id': '정정3', 'approve': True, 'reason': ''}])

    def test_dong_decides_only_its_own_dong_and_action_roles(self):
        self.fake.actions = [action('내일정'), action('내수납', 'PAYMENT', roles=['ADMIN', 'INTAKE']),
                             action('타동비공개', dong='가상2동'), action('현재동비공개', current={'dong': '가상2동'})]
        page = self.open('DONG', '#/peer/inbox')
        expect(page.get_by_role('row').filter(has_text='내일정').get_by_role('button', name='승인')).to_be_visible()
        self.assertEqual(page.get_by_role('row').filter(has_text='내수납').get_by_role('button').count(), 0)
        self.assertEqual(page.get_by_text('타동비공개').count(), 0)
        self.assertEqual(page.get_by_text('현재동비공개').count(), 0)

    def test_transfer_to_new_dong_is_visible_and_requestable_from_new_dong(self):
        self.fake.records[0]['dong'] = '가상2동'
        self.fake.assigned = DONGS[1]
        page = self.open('DONG', '#/dongs')
        page.get_by_role('button', name='다른 PC 접수', exact=True).click()
        page.get_by_role('link', name='DG-20261207-0001').click()
        dialog = self.compose(page, 'SCHEDULE')
        self.fill_data(dialog, {'planned_date': '2026-12-09', 'code': 'OTHER', 'text': '이관 후 요청'})
        dialog.get_by_role('button', name='요청 보내기').click()
        expect(dialog).to_have_count(0)
        self.assertEqual(self.fake.posts('peer/action')[0]['body']['peer_id'], NODE_A)

    def test_team_lead_reads_status_without_write_controls(self):
        self.fake.actions = [action('읽기전용')]
        page = self.open('LEAD', '#/peer/' + NODE_A + ',r1')
        expect(page.get_by_text('가상 주민1', exact=True)).to_be_visible()
        self.assertEqual(page.get_by_role('button', name='변경 요청 작성').count(), 0)
        page.goto(self.url + '/#/peer/inbox')
        row = page.get_by_role('row').filter(has_text='읽기전용')
        expect(row).to_be_visible()
        self.assertEqual(row.get_by_role('button').count(), 0)

    def test_wrong_keeper_has_no_retirement_control(self):
        self.fake.records[0]['origin_conflict'] = True
        self.fake.retirement.update(eligible=True, keep_peer='c3' * 32)
        page = self.open('ADMIN', '#/peer/' + NODE_A + ',r1')
        expect(page.locator('[data-origin-conflict]')).to_be_visible()
        self.assertEqual(page.get_by_role('button', name='이 PC 사본 정리').count(), 0)
        self.assertEqual(page.get_by_role('button', name='변경 요청 작성').count(), 0)

    def test_failed_submission_keeps_fields_and_late_success_stays_on_old_route(self):
        page = self.open('ADMIN', '#/peer/' + NODE_A + ',r1')
        dialog = self.compose(page, 'SCHEDULE')
        data = {'planned_date': '2026-12-09', 'code': 'OTHER', 'text': '가상 재시도'}
        self.fill_data(dialog, data)
        self.fake.fails['peer/action'] = (400, {'error': '가상 업무 오류'})
        dialog.get_by_role('button', name='요청 보내기').click()
        expect(dialog.get_by_role('alert')).to_have_text('가상 업무 오류')
        expect(dialog.locator('[name=text]')).to_have_value(data['text'])
        self.fake.hold('peer/action')
        with page.expect_request('**/api/peer/action'):
            dialog.get_by_role('button', name='요청 보내기').click()
        expect(dialog.get_by_role('button', name='요청 보내기')).to_be_disabled()
        page.evaluate("location.hash = '#/peer/inbox'")
        expect(page.get_by_role('heading', name='업무 요청함')).to_be_visible()
        self.fake.release('peer/action')
        expect(dialog).to_have_count(0)
        self.assertEqual(len(self.fake.posts('peer/action')), 2)
        self.assertEqual(page.get_by_text('원본 PC로 전송 대기 중입니다.', exact=False).count(), 0)

    def test_out_of_order_page_response_and_explicit_search_reset(self):
        self.fake.records = [record(n, '가상1동', items=[]) for n in range(1, 206)]
        page = self.open('ADMIN', '#/peer')
        next_page = page.get_by_role('button', name='다음 200건')
        expect(next_page).to_be_visible()
        self.fake.hold('peer/records')
        with page.expect_request('**/api/peer/records?**offset=200'):
            next_page.click()
        self.assertTrue(self.fake.second_page.wait(5))
        with self.fake.lock:
            gate = self.fake.holds.pop('peer/records')
        self.addCleanup(gate.set)
        q = page.get_by_label('검색어', exact=True)
        q.fill('0204'); q.press('Enter')
        expect(page.get_by_role('link', name='DG-20261207-0204')).to_be_visible()
        with page.expect_response('**/api/peer/records?**offset=200'):
            gate.set()
        page.get_by_role('button', name='조건 지우기').click()
        expect(q).to_have_value('')
        expect(page.locator('main table.grid tbody tr')).to_have_count(200)

    def test_same_account_session_change_discards_search_and_pending_modal(self):
        page = self.open('ADMIN', '#/peer')
        q = page.get_by_label('검색어', exact=True)
        q.fill('주민1'); q.press('Enter')
        page.get_by_role('link', name='DG-20261207-0001').click()
        self.compose(page, 'SCHEDULE')
        page.evaluate("""async () => {
            const c = await import('/core.js'), b = c.boot;
            c.setBoot(null, {sessionChanged: true}); c.setBoot(b);
        }""")
        expect(page.get_by_role('dialog')).to_have_count(0)
        page.goto(self.url + '/#/peer')
        expect(q).to_have_value('')
        self.assertEqual(self.fake.posts('peer/action'), [])

    def test_two_offices_decide_request_from_new_dong_in_chrome(self):
        from test_peer_offices import Office

        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='peer-ui-offices-')))
        self.enterContext(patch.dict(os.environ, {'DG_PEER_TEST_EXE': ''}))
        origin = Office(root / 'origin', '가상 A 원본 PC', '가상A동')
        receiver = Office(root / 'receiver', '가상 B PC', '가상B동')
        self.enterContext(origin.running())
        self.enterContext(receiver.running())
        origin.approve(receiver, '가상B동')
        receiver.approve(origin, '가상A동')
        receipt = origin.intake('가상 이관 접수', '가상A동')
        self.assertEqual(receiver.pull(origin), 'OK')
        self.assertEqual(receiver.shared(), [])
        origin.api('requests/bulk', {'action': 'dong', 'ids': [receipt['id']], 'dong': '가상B동', 'reason': '가상 동 이관'})
        self.assertEqual(receiver.pull(origin), 'OK')
        dong = next(d for d in receiver.api('bootstrap')['dongs'] if d['name'] == '가상B동')
        account = {'username': 'fixture_dong_b', 'password': 'Synthetic-Initial-B66'}
        receiver.api('users', {**account, 'role': 'DONG', 'display_name': '가상 B 담당자', 'dong_ids': [dong['id']]})

        def office_page(office, login, route, temporary=False):
            url = f'http://127.0.0.1:{office.ui_port}'
            context = self.browser.new_context(service_workers='block')
            self.addCleanup(context.close)
            def post(path, data):
                response = context.request.post(url + '/api/' + path, data=data, headers={'X-DG-CSRF': '1'})
                self.assertEqual(response.status, 200, response.text())
            post('login', login)
            if temporary:
                post('password', {'old': login['password'], 'password': 'Synthetic-Updated-B66'})
            page = context.new_page()
            page.goto(url + '/' + route)
            return page

        b = office_page(receiver, account, '#/dongs', temporary=True)
        b.get_by_role('button', name='다른 PC 접수', exact=True).click()
        b.get_by_role('link', name=receipt['receipt_no'], exact=True).click()
        dialog = self.compose(b, 'SCHEDULE')
        # 다음 주 이후 평일. 고정 날짜가 실제 서버의 달력 정책에 걸리지 않게 한다.
        day = date.today()
        target = (day + timedelta(days=14 - day.weekday())).isoformat()
        self.fill_data(dialog, {'planned_date': target, 'code': 'RESIDENT', 'text': '가상 새 담당 동 요청'})
        dialog.get_by_role('button', name='요청 보내기').click()
        expect(dialog).to_have_count(0)
        self.assertEqual(receiver.pull(origin), 'OK')
        a = office_page(origin, {'username': 'synthetic_office', 'password': 'Synthetic-Office-66-Test'}, '#/requests')
        a.get_by_role('button', name='다른 PC 접수', exact=True).click()
        a.get_by_role('link', name='업무 요청함').click()
        def approve_and_sync(action_label):
            row = a.get_by_role('row').filter(has_text=receipt['receipt_no']).filter(has_text=action_label)
            row.get_by_role('button', name='승인', exact=True).click()
            confirm = a.get_by_role('dialog')
            if action_label == '접수 취소':
                expect(confirm).to_contain_text('환불 여부')
            confirm.get_by_role('button', name='승인', exact=True).click()
            expect(confirm).to_have_count(0)
            expect(row.locator('.chip')).to_have_text('승인')
            self.assertEqual(receiver.pull(origin), 'OK')
            b.get_by_role('link', name='보낸 요청').click()
            sent = b.get_by_role('row').filter(has_text=receipt['receipt_no']).filter(has_text=action_label)
            expect(sent.get_by_text('승인', exact=True)).to_be_visible()
            sent.get_by_role('link', name=receipt['receipt_no']).click()

        expect(a.get_by_role('row').filter(has_text=receipt['receipt_no'])).to_contain_text('가상 새 담당 동 요청')
        approve_and_sync('일정 변경')
        expect(b.locator('main dd').get_by_text(target, exact=True)).to_be_visible()
        for kind, label, data in [
            ('PAYMENT', '수납 기록', {'amount': 1200, 'method': '현장 현금', 'receipt_ref': '가상-66'}),
            ('CANCEL', '접수 취소', {'code': 'RESIDENT', 'reason': '납부 후 실제 취소'}),
        ]:
            dialog = self.compose(b, kind)
            self.fill_data(dialog, data)
            dialog.get_by_role('button', name='요청 보내기').click()
            expect(dialog).to_have_count(0)
            self.assertEqual(receiver.pull(origin), 'OK')
            a.get_by_role('button', name='새로 고침', exact=True).click()
            approve_and_sync(label)
        expect(b.locator('main dd').get_by_text('취소', exact=True)).to_be_visible()
        detail = origin.api('requests/' + receipt['id'])
        self.assertEqual((detail['status'], detail['paid_total']), ('CANCELLED', 1200))


if __name__ == '__main__':
    unittest.main(verbosity=2)
