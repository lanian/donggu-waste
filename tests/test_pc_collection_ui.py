"""실제 서버/배포 EXE에서 PC 수거 입력·부모 초안·번호·서식을 확인한다."""
import argparse
import json
import os
from pathlib import Path
import tempfile
from playwright.sync_api import expect, sync_playwright
from support.servers import pc_server


def main(exe=None):
    if exe:
        from test_reports_labels_bundle import frozen_server
        server = frozen_server(exe)
    else:
        server = pc_server()
    output = Path(os.environ.get('DG_TEST_DIR') or tempfile.mkdtemp(prefix='dg-pc-collection-ui-'))
    (output / 'shots').mkdir(parents=True, exist_ok=True)
    with server as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('CHROME') or pw.chromium.executable_path, headless=True)
        context = browser.new_context(service_workers='block', viewport={'width': 1440, 'height': 1000}, accept_downloads=True)
        page = context.new_page()
        page.set_default_timeout(15000)
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        def api(path, body=None):
            opts = {'headers': {'X-DG-CSRF': '1'}}
            result = context.request.get(url + 'api/' + path, **opts) if body is None else context.request.post(url + 'api/' + path, data=body, **opts)
            assert result.ok, (path, result.status, result.text())
            return result.json()
        try:
            api('setup', {'username': 'collection_admin', 'display_name': '가상 수거 담당', 'password': 'collection-ui-test-123'})
            boot = api('bootstrap')
            dong = next(d for d in boot['dongs'] if d['name'] == '충장동')
            fee = next(r['id'] for r in json.loads((Path(__file__).resolve().parent.parent / 'data/fee_table.json').read_text(encoding='utf-8'))['rows'] if r['status'] == 'CONFIRMED' and r.get('price', 0) > 0)
            r = api('requests', {'name': '가상 수거 주민', 'phone': '01000000000', 'address': '가상구 예시로 1', 'dong': dong['name'], 'planned_date': boot['today'], 'items': [{'fee_rate_id': fee, 'qty': 3}]})
            api('numbered-labels/receive', {'start': '000101', 'end': '000110', 'dong_id': dong['id'], 'received_on': boot['today']})
            page.goto(url + '#/request/' + r['id'])
            page.get_by_label('요청 메모', exact=True).fill('수거 중에도 보존할 가상 수정 초안')
            opening = page.get_by_role('button', name='수거 처리', exact=True)
            expect(opening).to_be_visible(timeout=10000)
            page.evaluate("""() => { const native=window.fetch;let hold=true;window.fetch=(path,options)=>{
                if(hold && String(path).includes('/api/requests/') && (!options?.method || options.method==='GET')){
                  hold=false;return new Promise((resolve,reject)=>{window.__releaseCollectionDetail=()=>native(path,options).then(resolve,reject);});}
                return native(path,options);};}""")
            opening.click()
            page.wait_for_function("typeof window.__releaseCollectionDetail==='function'")
            quantity = page.locator('.it input[type=number]').first
            quantity.fill('4')
            quantity.press('Tab')
            with page.expect_response(lambda reply: '/api/requests/' + r['id'] in reply.url and reply.request.method == 'GET') as details:
                page.evaluate('window.__releaseCollectionDetail()')
            assert details.value.ok, details.value.text()
            expect(page.locator('.toast.bad')).to_contain_text('품목 수정 내용을 먼저 저장한 뒤 수거 처리하세요.')
            expect(page.get_by_role('region', name='PC 수거 처리', exact=True)).to_have_count(0)
            quantity.fill('3')
            quantity.press('Tab')
            opening.click()
            dialog = page.get_by_role('region', name='PC 수거 처리', exact=True)
            expect(dialog.get_by_label('실제 수거일', exact=True)).to_have_value(boot['today'])
            balance = dialog.get_by_label('배출표 잔여 재고', exact=True)
            expect(balance).to_contain_text('미사용 배출표 10장 · 000101~000110')
            dialog.get_by_label('실제 수거일', exact=True).fill('2020-01-01')
            expect(balance).to_contain_text('미사용 배출표 0장')
            qty = dialog.get_by_label('1번 이번 수거 개수', exact=True)
            checked = dialog.get_by_role('checkbox', name='이번 수거 수량만큼 실물 배출표를 확인했습니다')
            qty.fill('1')
            expect(balance).to_contain_text('1장 부족')
            dialog.get_by_label('일부 수거·미수거 사유', exact=True).fill('가상 재고 시험')
            checked.check()
            dialog.get_by_role('button', name='수거 결과 저장', exact=True).click()
            expect(dialog.get_by_role('alert')).to_contain_text('배출표가 1장 부족')
            expect(qty).to_have_value('1')
            dialog.get_by_label('실제 수거일', exact=True).fill(boot['today'])
            expect(balance).to_contain_text('미사용 배출표 10장')
            expect(checked).not_to_be_checked()
            qty.fill('0')
            dialog.get_by_label('일부 수거·미수거 사유', exact=True).fill('')
            dialog.get_by_role('button', name='입력 접기', exact=True).click()
            expect(opening).to_be_focused()
            assert not api('requests/' + r['id'])['state']['outcome']
            opening.click()
            dialog.get_by_label('1번 이번 수거 개수', exact=True).fill('4')
            dialog.get_by_label('1번 이번 수거 개수', exact=True).press('Control+Enter')
            expect(dialog.get_by_text('이번 수거 개수가 남은 수량을 넘습니다.', exact=True)).to_be_visible()
            dialog.get_by_label('1번 이번 수거 개수', exact=True).fill('1')
            dialog.get_by_role('button', name='입력 접기', exact=True).click()
            expect(opening).to_be_focused()
            opening.click()
            expect(dialog.get_by_label('1번 이번 수거 개수', exact=True)).to_have_value('1')
            expect(page.get_by_role('dialog')).to_have_count(0)
            dialog.get_by_role('button', name='수거 결과 저장', exact=True).click()
            expect(dialog.get_by_text('일부 수거·미수거 사유를 입력하세요.', exact=True)).to_be_visible()
            dialog.get_by_label('일부 수거·미수거 사유', exact=True).fill('가상 현장 전달: 한 개 수거')
            page.route('**/api/requests/' + r['id'], lambda route: route.fulfill(status=503, content_type='application/json', body='{"error":"가상 최신 내용 조회 실패"}'), times=1)
            page.screenshot(path=str(output / 'shots' / 'pc-collection-entry.png'), full_page=True)
            dialog.get_by_role('button', name='수거 결과 저장', exact=True).click()
            expect(dialog.get_by_role('alert')).to_contain_text('실물 배출표를 확인해')
            dialog.get_by_role('checkbox', name='이번 수거 수량만큼 실물 배출표를 확인했습니다').check()
            dialog.get_by_role('button', name='수거 결과 저장', exact=True).click()
            expect(dialog).to_have_count(0)
            refresh = page.get_by_role('button', name='최신 내용 다시 불러오기', exact=True)
            expect(refresh).to_be_visible()
            expect(page.get_by_role('button', name='수거 처리', exact=True)).to_be_disabled()
            refresh.click()
            expect(page.get_by_label('요청 메모', exact=True)).to_have_value('수거 중에도 보존할 가상 수정 초안')
            expect(page.get_by_text('저장된 결과: 일부 수거', exact=True)).to_be_visible()
            assert api('requests/' + r['id'])['state']['lines'][0]['qty_collected'] == 1
            assert api('label-auto?dong_id=' + dong['id'])['assigned'] == 1
            page.get_by_placeholder('수정 사유').fill('가상 메모 보존 확인')
            with page.expect_response(lambda reply: reply.url.endswith('/api/requests/' + r['id']) and reply.request.method == 'POST') as saving:
                page.get_by_role('button', name='수정 저장', exact=True).click()
            assert saving.value.ok, saving.value.text()
            expect(page.get_by_label('요청 메모', exact=True)).to_have_value('수거 중에도 보존할 가상 수정 초안')
            assert api('requests/' + r['id'])['memo'] == '수거 중에도 보존할 가상 수정 초안'
            page.goto(url + '#/dongs')
            expect(page.locator('.toast.bad').filter(has_text='관할 구역')).to_have_count(0)
            page.get_by_label('행정동 범위', exact=True).select_option(dong['id'])
            page.get_by_label('접수 검색어', exact=True).fill(r['receipt_no'])
            page.get_by_role('button', name='조회', exact=True).click()
            page.get_by_role('button', name=r['receipt_no'], exact=True).click()
            outer = page.get_by_role('region', name='동별 접수 상세', exact=True)
            expect(page).to_have_url(url + '#/dongs/' + r['id'])
            expect(page.get_by_role('dialog')).to_have_count(0)
            outer.get_by_label('요청 메모', exact=True).fill('동별 수거 중 보관할 수정 초안')
            outer.get_by_role('button', name='수거 처리', exact=True).click()
            expect(dialog.get_by_label('수거 입력 요약', exact=True)).to_contain_text('이전 수거 1개')
            dialog.get_by_role('button', name='남은 수량 전부', exact=True).click()
            expect(dialog.get_by_label('1번 이번 수거 개수', exact=True)).to_have_value('2')
            dialog.get_by_role('checkbox', name='이번 수거 수량만큼 실물 배출표를 확인했습니다').check()
            dialog.get_by_role('button', name='수거 결과 저장', exact=True).click()
            expect(dialog).to_have_count(0)
            assert api('requests/' + r['id'])['status'] == 'DONE'
            assert api('label-auto?dong_id=' + dong['id'])['assigned'] == 3
            expect(outer).to_be_visible()
            expect(outer.get_by_label('요청 메모', exact=True)).to_have_value('동별 수거 중 보관할 수정 초안')
            page.screenshot(path=str(output / 'shots' / 'pc-collection.png'), full_page=True)
            page.get_by_role('button', name='목록으로 · 초안 보관', exact=True).click()
            expect(page.get_by_label('행정동 범위', exact=True)).to_have_value(dong['id'])
            expect(page.get_by_label('접수 검색어', exact=True)).to_have_value(r['receipt_no'])
            expect(page.get_by_role('button', name=r['receipt_no'], exact=True)).to_be_focused()
            page.get_by_role('button', name=r['receipt_no'], exact=True).click()
            expect(outer.get_by_label('요청 메모', exact=True)).to_have_value('동별 수거 중 보관할 수정 초안')
            retry = api('requests', {'name': '가상 재시도 주민', 'phone': '01000000001', 'address': '가상구 재시도로 1', 'dong': dong['name'], 'planned_date': boot['today'], 'items': [{'fee_rate_id': fee, 'qty': 2}]})
            page.goto(url + '#/request/' + retry['id'])
            page.get_by_role('button', name='수거 처리', exact=True).click()
            dialog.get_by_label('1번 이번 수거 개수', exact=True).fill('1')
            dialog.get_by_label('일부 수거·미수거 사유', exact=True).fill('가상 응답 유실 재시도')
            def lose_response(route):
                assert route.fetch().ok
                route.abort()
            page.route('**/api/requests/' + retry['id'] + '/collection', lose_response, times=1)
            dialog.get_by_role('checkbox', name='이번 수거 수량만큼 실물 배출표를 확인했습니다').check()
            dialog.get_by_role('button', name='수거 결과 저장', exact=True).click()
            expect(dialog).to_contain_text('같은 저장 버튼을 누르면 동일한 요청의 반영 여부를 확인합니다.')
            expect(dialog.get_by_label('1번 이번 수거 개수', exact=True)).to_be_disabled()
            dialog.get_by_role('button', name='입력 접기', exact=True).click()
            page.get_by_role('button', name='수거 처리', exact=True).click()
            expect(dialog.get_by_label('1번 이번 수거 개수', exact=True)).to_have_value('1')
            dialog.get_by_role('button', name='저장 여부 다시 확인', exact=True).click()
            expect(dialog).to_have_count(0)
            assert api('requests/' + retry['id'])['state']['lines'][0]['qty_collected'] == 1
            assert api('label-auto?dong_id=' + dong['id'])['assigned'] == 4
            page.goto(url + '#/dongs/' + retry['id'])
            outer.get_by_role('button', name='수거 처리', exact=True).click()
            confirmed = dialog.get_by_label('1번 현장 확인 수량', exact=True)
            expect(confirmed).to_have_value('2')
            confirmed.fill('0')
            dialog.get_by_role('button', name='수거 결과 저장', exact=True).click()
            expect(dialog.get_by_role('alert').filter(has_text='이전 수거')).to_be_visible()
            confirmed.fill('3')
            dialog.get_by_label('1번 이번 수거 개수', exact=True).fill('1')
            dialog.get_by_label('품목·수량 변경 사유', exact=True).fill('현장에서 수량 세 개 확인')
            dialog.get_by_role('checkbox', name='이번 수거 수량만큼 실물 배출표를 확인했습니다').check()
            dialog.get_by_role('button', name='수거 결과 저장', exact=True).click()
            expect(dialog).to_have_count(0)
            updated = api('requests/' + retry['id'])
            assert (updated['items'][0]['qty'], updated['state']['lines'][0]['qty_confirmed'], updated['state']['lines'][0]['qty_collected']) == (2, 3, 2)

            page.goto(url + '#/request/' + retry['id'])
            expect(outer).to_have_count(0)
            opening.click()
            confirmed.fill('2')
            dialog.get_by_text('현장 품목 추가', exact=True).click()
            picker = dialog.get_by_role('region', name='버릴 물건 선택', exact=True)
            rate = next(x for x in json.loads((Path(__file__).resolve().parent.parent / 'data/fee_table.json').read_text(encoding='utf-8'))['rows']
                        if x['id'] != fee and x['status'] == 'CONFIRMED' and x.get('price', 0) > 0)
            picker.get_by_label('품목명·규격 검색', exact=True).fill(rate['name'])
            picker.locator(f'button[data-fee-id="{rate["id"]}"]').click()
            picker.get_by_role('button', name='품목 추가', exact=True).click()
            picker.get_by_text('목록에 없는 품목 넣기 (금액 확인 대기)', exact=True).click()
            picker.get_by_placeholder('목록에 없는 품목 이름').fill('가상 현장 대체품')
            picker.get_by_role('button', name='확인 대기로 추가', exact=True).click()
            third = dialog.get_by_role('row').filter(has_text='가상 현장 대체품')
            expect(third).to_contain_text('금액 확인 대기')
            dialog.get_by_role('button', name='남은 수량 전부', exact=True).click()
            expect(dialog.get_by_label('수거 입력 요약', exact=True)).to_contain_text('수거 완료')
            expect(dialog.get_by_label('변경 후 예상 수수료', exact=True)).to_contain_text('금액 확인 대기')
            dialog.get_by_role('button', name='수거 결과 저장', exact=True).click()
            expect(dialog.get_by_text('품목·수량 변경 사유를 입력하세요.', exact=True)).to_be_visible()
            dialog.get_by_label('품목·수량 변경 사유', exact=True).fill('실제 규격과 추가 물건 확인')
            payloads = []
            endpoint = url + 'api/requests/' + retry['id'] + '/collection'
            page.on('request', lambda req: payloads.append(req.post_data_json) if req.url == endpoint and req.method == 'POST' else None)
            page.route(endpoint, lose_response, times=1)
            dialog.get_by_role('checkbox', name='이번 수거 수량만큼 실물 배출표를 확인했습니다').check()
            dialog.get_by_role('button', name='수거 결과 저장', exact=True).click()
            expect(dialog.get_by_role('button', name='저장 여부 다시 확인', exact=True)).to_be_enabled()
            expect(confirmed).to_be_disabled()
            expect(picker.get_by_placeholder('목록에 없는 품목 이름')).to_be_disabled()
            page.get_by_role('button', name='수정 저장', exact=True).click()
            expect(page.get_by_text('수거 결과 저장 여부를 먼저 확인하세요.', exact=True)).to_be_visible()
            dialog.get_by_role('button', name='저장 여부 다시 확인', exact=True).click()
            expect(dialog).to_have_count(0)
            saved = api('requests/' + retry['id'])
            assert len(payloads) == 2 and payloads[0] == payloads[1]
            assert saved['status'] == 'DONE' and saved['items'][0]['qty'] == 2
            assert [(line['kind'], line['qty_confirmed'], line['qty_collected']) for line in saved['state']['lines']] == [
                ('RECEIVED', 2, 2), ('FIELD', 1, 1), ('FIELD', 1, 1)]
            assert saved['state']['fee']['pending_count'] == 1 and saved['state']['fee']['final'] is None and saved['payment']['paid'] == 0
            absent = api('requests', {'name': '가상 미배출 주민', 'phone': '01000000002', 'address': '가상구 검증길 1',
                                      'dong': dong['name'], 'planned_date': boot['today'], 'items': [{'fee_rate_id': fee, 'qty': 1}]})
            page.goto(url + '#/dongs/' + absent['id'])
            outer.get_by_role('button', name='수거 처리', exact=True).click()
            confirmed.fill('0')
            expect(dialog.get_by_label('수거 입력 요약', exact=True)).to_contain_text('미수거')
            dialog.get_by_label('품목·수량 변경 사유', exact=True).fill('현장에 물건이 없음')
            dialog.get_by_role('button', name='수거 결과 저장', exact=True).click()
            expect(dialog).to_have_count(0)
            assert api('requests/' + absent['id'])['status'] == 'NOT_COLLECTED'
            outer.get_by_role('button', name='수거 처리', exact=True).click()
            expect(confirmed).to_have_value('0')
            dialog.get_by_text('현장 품목 추가', exact=True).click()
            expect(picker.get_by_label('추가 수량', exact=True)).to_be_disabled()
            outer.get_by_label('요청 메모', exact=True).fill('가상 연락처 메모 변경')
            outer.get_by_label('수정 사유', exact=True).fill('가상 메모 확인')
            with page.expect_response(lambda reply: reply.url.endswith('/api/dong-work/requests/' + absent['id']) and reply.request.method == 'POST') as editing:
                outer.get_by_role('button', name='수정 저장', exact=True).click()
            assert editing.value.ok, editing.value.text()
            assert not errors, errors
            print('PC 수거 처리: 기존 수량 입력·동별 재수거·현장 수량 증감·품목 대체/추가·미확정 금액·기존 접수 보존·미배출 후 재입력·응답 유실 복구 통과')
        finally:
            context.close()
            browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--exe', type=Path)
    main(parser.parse_args().exe)
