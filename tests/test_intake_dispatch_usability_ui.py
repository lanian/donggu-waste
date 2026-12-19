"""가상 접수와 실제 PC 화면에서 입력, 현장 수량과 확정 지도 진입을 확인한다."""
from contextlib import ExitStack
from datetime import date, timedelta
import json
import os
import re
import unittest
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from test_dong_work_e2e import ROOT, api
from support.servers import pc_server


class IntakeDispatchUsability(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        cls.url = stack.enter_context(pc_server())
        pw = stack.enter_context(sync_playwright())
        browser = pw.chromium.launch(executable_path=os.environ.get('CHROME') or pw.chromium.executable_path)
        stack.callback(browser.close)
        cls.context = browser.new_context(service_workers='block', viewport={'width': 1280, 'height': 800})
        cls.context.route('https://**/*', lambda route: route.abort())
        api(cls.context, cls.url, 'setup', {'username': 'use_admin', 'display_name': '가상 담당', 'password': 'test-intake-usability-123'})
        api(cls.context, cls.url, 'settings', {'external': {'travel_method': 'ESTIMATE'}})
        cls.day = api(cls.context, cls.url, 'bootstrap')['today']
        cls.team = api(cls.context, cls.url, 'crews', {'name': '사용성 가상팀', 'capacity_m3': 8})['id']
        dong = api(cls.context, cls.url, 'dongs', {'name': '사용성가상동'})['id']
        api(cls.context, cls.url, 'numbered-labels/receive', {'start': '0001', 'end': '0009', 'dong_id': dong, 'received_on': cls.day})
        rows = json.loads((ROOT / 'data/fee_table.json').read_text(encoding='utf-8'))['rows']
        cls.fee = next(row for row in rows if row['status'] == 'CONFIRMED' and row['unit_label'] == '개' and row['price'])

    def setUp(self):
        self.page = self.context.new_page()
        self.addCleanup(self.page.close)
        self.page.set_default_timeout(5000)

    def create_request(self, name):
        return api(self.context, self.url, 'requests', {
            'name': name, 'phone': '01000008823', 'address': '가상로 18', 'dong': '사용성가상동',
            'planned_date': self.day, 'items': [{'fee_rate_id': self.fee['id'], 'qty': 2}],
        })

    def test_required_fields_before_optional_date(self):
        p = self.page
        p.goto(self.url + '#/request/new')
        register = p.get_by_role('button', name='접수 등록', exact=True)
        for label, message, value in [
                ('이름', '이름을 적어 주세요.', '테스트 가상'),
                ('연락처', '연락처를 확인해 주세요 (0으로 시작하는 9~11자리).', '02-123-4567'),
                ('배출 주소', '배출 주소를 적어 주세요.', '입력가상길 15'),
                ('품목명·규격 검색', '버릴 물건을 하나 이상 추가해 주세요.', self.fee['name'])]:
            field = p.get_by_label(label, exact=True)
            register.click()
            expect(field).to_be_focused()
            expect(field).to_have_attribute('aria-invalid', 'true')
            expect(field).to_have_accessible_description(message)
            expect(p.get_by_role('dialog')).to_have_count(0)
            field.fill(value)
        p.locator('.waste-picker .results button').first.click()
        p.get_by_role('button', name='품목 추가', exact=True).click()
        expect(p.get_by_label('품목명·규격 검색', exact=True)).not_to_have_attribute('aria-invalid', 'true')
        reduction = p.get_by_text('수수료 감면 (해당자만)', exact=True)
        reduction.click()
        p.get_by_label('감면 사유', exact=True).select_option(index=1)
        reduction.click()
        register.click()
        proof = p.get_by_label('증빙 확인 방법', exact=True)
        expect(proof).to_be_focused()
        expect(proof).to_have_accessible_description('증빙 확인 방법을 골라 주세요.')
        proof.select_option('서류 확인')
        register.click()
        date_choice = p.get_by_role('dialog', name='수거 예정일이 비어 있습니다')
        expect(date_choice).to_be_visible()
        date_choice.get_by_role('button', name='예정일 없이 등록', exact=True).click()
        expect(p.get_by_role('heading', name=re.compile(r'접수 DG-'))).to_be_visible()
        saved = api(self.context, self.url, 'requests/' + p.url.rsplit('/', 1)[-1])
        self.assertEqual((saved['phone'], saved['planned_date']), ('021234567', None))

    def test_collection_entry_from_progress_preserves_draft_and_focus(self):
        p = self.page
        rid = self.create_request('수거입력 가상')['id']
        p.goto(self.url + '#/request/' + rid)
        summary = p.get_by_role('region', name='접수 진행 상황')
        shortcut = summary.get_by_role('button', name='수거 처리 열기', exact=True)
        shortcut.click()
        editor = p.get_by_role('region', name='PC 수거 처리')
        expect(editor.get_by_role('heading')).to_be_focused()
        quantity = editor.get_by_label('1번 이번 수거 개수', exact=True)
        quantity.fill('1')
        shortcut.click()
        expect(editor).to_be_visible()
        expect(quantity).to_have_value('1')
        editor.get_by_role('button', name='입력 접기', exact=True).click()
        expect(shortcut).to_be_focused()
        shortcut.click()
        expect(quantity).to_have_value('1')

    def test_remaining_quantity_uses_each_applied_item_result(self):
        p = self.page
        rid = self.create_request('수량검토 가상')['id']
        path = 'requests/' + rid
        p.goto(self.url + '#/request/' + rid)
        before = p.get_by_text('수거 전 · 남은 2개', exact=True)
        expect(before).to_be_visible()
        info = api(self.context, self.url, path)
        line = info['items'][0]['line_id']
        api(self.context, self.url, path + '/collection', {
            'basis': info['collection']['basis'], 'req_ver': info['req_ver'], 'collected_on': self.day,
            'items': [{'line_id': line, 'qty': 0}], 'reason': '가상 미배출', 'client_req_id': str(uuid4()),
        })
        p.reload()
        expect(p.get_by_text('미수거 2개', exact=True)).to_be_visible()
        info = api(self.context, self.url, path)
        api(self.context, self.url, path + '/collection', {
            'basis': info['collection']['basis'], 'req_ver': info['req_ver'], 'collected_on': self.day,
            'items': [{'line_id': line, 'qty': 1}], 'labels_checked': True,
            'reason': '가상 재방문', 'client_req_id': str(uuid4()),
        })
        info = api(self.context, self.url, path)
        api(self.context, self.url, path, {**info, 'reason': '가상 추가 접수', 'items': [
            *info['items'], {'name': '가상 추가 확인품', 'unit_label': '개', 'qty': 2}]})
        p.reload()
        expect(p.get_by_text('미수거 1개', exact=True)).to_be_visible()
        expect(p.get_by_text('품목 결과 미입력 · 남은 2개', exact=True)).to_be_visible()

    def test_confirmed_map_summary_precedes_calculation_teams(self):
        p = self.page
        rid = self.create_request('지도검토 가상')['id']
        api(self.context, self.url, 'assign', {'date': self.day, 'plan': {self.team: [{'request_id': rid}]}})
        batch_queries = []
        def track_request(req):
            url = urlsplit(req.url)
            if url.path == '/api/batches':
                batch_queries.append(parse_qs(url.query))
        p.on('request', track_request)
        p.goto(self.url + '#/dispatch')
        summary = p.get_by_role('region', name='확정 배차 요약')
        expect(summary).to_contain_text(self.day)
        expect(summary).to_contain_text('사용성 가상팀')
        expect(summary).to_contain_text('1건')
        self.assertTrue(batch_queries)
        self.assertFalse(any('route_map' in query for query in batch_queries))
        options = p.locator('details').filter(has=p.get_by_text('계산할 수거팀', exact=False))
        self.assertFalse(options.evaluate('el => el.open'))
        button = summary.get_by_role('button', name='확정 배차 지도 보기', exact=True)
        self.assertTrue(button.evaluate("el => !!(el.compareDocumentPosition(document.querySelector('.crewpick')) & Node.DOCUMENT_POSITION_FOLLOWING)"))
        button.click()
        panel = p.get_by_role('region', name='확정 배차 지도', exact=True)
        expect(panel.get_by_label('지도 수거팀', exact=True)).to_be_visible()
        self.assertTrue(any('route_map' in query for query in batch_queries))
        next_day = (date.fromisoformat(self.day) + timedelta(days=1)).isoformat()
        p.get_by_label('수거일', exact=True).fill(next_day)
        expect(summary).to_contain_text(next_day)
        expect(summary).not_to_contain_text('사용성 가상팀')
        expect(summary).to_contain_text('확정된 배정이 없습니다')
        self.assertTrue(options.evaluate('el => el.open'))
        summary.get_by_role('button', name='확정 배차 지도 닫기', exact=True).click()
        # 전날의 빈 요약 응답이 늦게 도착해도 현재 날짜의 확정 팀과 건수가 유지된다.
        stale_day = (date.fromisoformat(self.day) - timedelta(days=1)).isoformat()
        p.evaluate("""holdDay => {
            const native = window.fetch;
            window.fetch = async (...args) => {
                const response = await native(...args);
                const url = new URL(args[0], location.href);
                if (url.pathname === '/api/batches' && url.searchParams.get('date') === holdDay) {
                    await response.clone().text();
                    await new Promise(resolve => {
                        window.releaseSummary = resolve;
                        document.documentElement.dataset.summaryHeld = '1';
                    });
                }
                return response;
            };
        }""", stale_day)
        choose_date = p.get_by_label('수거일', exact=True)
        choose_date.fill(stale_day)
        expect(p.locator('html')).to_have_attribute('data-summary-held', '1')
        choose_date.fill(self.day)
        expect(summary).to_contain_text('사용성 가상팀')
        p.evaluate("async () => {window.releaseSummary(); await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));}")
        expect(summary).to_contain_text(self.day)
        expect(summary).to_contain_text('사용성 가상팀')


if __name__ == '__main__':
    unittest.main()
