"""임시 PC와 휴대폰 브라우저로 보호 인쇄 QR을 읽고 한 건씩 가져온다."""
import argparse
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from device_approval_fixture import ApprovalApp

from test_dong_work_e2e import api
from test_osrm_runtime import loopback
from support.servers import ROOT, mobile_server, pc_server
from test_workflow_mobile import open_mobile, seed


def check_field_fees(browser, sheet, app, mobile_url, fee):
    block = sheet.get_by_role('region', name='현장 추가품목 계산', exact=True)
    expect(block).to_be_visible()
    expect(block.get_by_role('columnheader')).to_have_text([
        '방문번호', '추가 품목', '규격', '수량', '단가(원)', '금액(원)', '방문별 합계(원)'])
    assert block.locator('tbody tr').count() >= 3
    sheet.emulate_media(media='print')
    image = block.get_by_role('img', name='현장 추가품목 계산기 QR', exact=True)
    expect(image).to_be_visible()
    contents = app.evaluate("""async src => {
        const im = new Image(); im.src = src; await im.decode();
        const canvas = document.createElement('canvas'); canvas.width = im.width; canvas.height = im.height;
        const ctx = canvas.getContext('2d'); ctx.drawImage(im, 0, 0);
        return jsQR(ctx.getImageData(0, 0, im.width, im.height).data, im.width, im.height).data;
    }""", image.get_attribute('src'))
    public = urlsplit(contents)
    version = json.loads((ROOT / 'data/fee_table.json').read_text(encoding='utf-8'))['version_id']
    assert contents == 'https://lanian.github.io/donggu-waste/paper-fees.html#' + version
    assert block.get_by_role('link').get_attribute('href') == contents
    pdf = sheet.pdf(prefer_css_page_size=True)
    assert pdf.startswith(b'%PDF')
    if target := os.environ.get('DG_TEST_DIR'):
        Path(target).mkdir(parents=True, exist_ok=True)
        (Path(target) / 'dispatch-field-fees.pdf').write_bytes(pdf)
    sheet.emulate_media(media='screen')
    personal = browser.new_context(viewport={'width': 360, 'height': 640})
    try:
        page = personal.new_page()
        page.goto(mobile_url + 'paper-fees.html#' + public.fragment)
        expect(page.get_by_role('heading', name='현장 추가품목 계산')).to_be_visible()
        page.get_by_label('수수료 계산 검색').fill(fee['name'])
        page.get_by_label('담을 수량', exact=True).fill('3')
        page.get_by_role('button', name=f'계산에 추가: {fee["name"]} {fee["spec"]}', exact=True).click()
        expect(page.get_by_label('계산 합계')).to_have_text(f'{fee["price"] * 3:,}원')
        assert not page.evaluate('indexedDB.databases().then(d => d.length)')
        assert page.evaluate("""() => !!navigator.serviceWorker.controller || Promise.race([
            new Promise(resolve => navigator.serviceWorker.addEventListener('controllerchange', () => resolve(true), {once:true})),
            new Promise(resolve => setTimeout(() => resolve(false), 15000))
        ])""")
        personal.set_offline(True)
        page.reload()
        expect(page.get_by_label('수수료 계산 검색')).to_be_visible()
        page.goto(mobile_url + 'paper-fees.html#' + version + '-r1')
        expect(page.get_by_role('alert')).to_contain_text('요금표가 다릅니다')
        expect(page.get_by_label('수수료 계산 검색')).to_have_count(0)
    finally:
        personal.close()
    return contents


def main(exe=None):
    if exe:
        from test_reports_labels_bundle import frozen_server
        server = frozen_server(exe.resolve())
    else:
        server = pc_server()
    with server as pc_url, mobile_server() as mobile_url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('CHROME') or pw.chromium.executable_path, headless=True)
        pc = browser.new_context(service_workers='block')
        phone, app = open_mobile(browser, mobile_url)
        try:
            api(pc, pc_url, 'setup', {'username': 'printed_visit', 'display_name': '가상 배차 담당자', 'password': 'printed-visit-fixture-123'})
            day = api(pc, pc_url, 'bootstrap')['today']
            dong = api(pc, pc_url, 'bootstrap')['dongs'][0]
            api(pc, pc_url, 'numbered-labels/receive', {'start':'0001','end':'0002','dong_id':dong['id'],'received_on':day})
            crew = api(pc, pc_url, 'crews', {'name': '가상 인쇄 수거팀', 'capacity_m3': 10})['id']
            fee = next(row for row in json.loads((ROOT / 'data/fee_table.json').read_text(encoding='utf-8'))['rows']
                       if row['status'] == 'CONFIRMED' and row['price'] > 0)
            unlisted = {'name': '가상 현장 직접입력품', 'spec': '가상 비공개 규격 메모', 'qty': 1}
            long_memo = ''.join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(20))
            requests = [api(pc, pc_url, 'requests', {'dong': dong['name'], 'name': f'인쇄검증 주민 {i}', 'address': f'가상구 시험용 상세주소 {i}',
                        'phone': '01000006261', 'memo': f'가상 비공개 메모 {i}' + (long_memo if i else ''), 'spot_note': f'가상 현장 위치 메모 {i}', 'planned_date': day,
                        'lat': 35.146 + i * 0.002, 'lon': 126.922 + i * 0.001,
                        'items': [{'fee_rate_id': fee['id'], 'qty': 4}] if not i else
                                 [{'fee_rate_id': fee['id'], 'qty': 1}, unlisted]}) for i in range(2)]
            requests = [api(pc, pc_url, 'requests/' + r['id']) for r in requests]
            first = requests[0]
            prior = api(pc, pc_url, 'requests/' + first['id'] + '/collection', {
                'req_ver': first['req_ver'], 'basis': first['collection']['basis'], 'labels_checked': True, 'client_req_id': 'printed-partial',
                'collected_on': day, 'items': [{'line_id': first['items'][0]['line_id'], 'confirmed_qty': 3, 'qty': 1}],
                'field_items': [{'fee_rate_id': fee['id'], 'confirmed_qty': 2, 'qty': 1}],
                'reason': '가상 현장 확인 수량 변경과 추가 수거'})
            assert prior['status'] == 'PARTIAL'
            garage = {'lat': 35.147, 'lon': 126.920, 'label': '가상 차고지'}
            unload = {'lat': 35.152, 'lon': 126.926, 'label': '가상 반입지'}
            api(pc, pc_url, 'settings', {'depot': garage, 'unload_site': unload, 'external': {'travel_method': 'ESTIMATE'}})
            stops = [{'request_id': r['id']} for r in requests]
            stops[-1]['unload_after'] = {'label': unload['label'], 'eta': '10:00', 'minutes': 20, 'volume_m3': 1.25, 'final': True}
            batch = api(pc, pc_url, 'assign', {'date': day, 'plan': {crew: stops}})[0]['batch_id']
            address = pc_url + 'print/batch/' + batch[:8]
            sheet = pc.new_page()
            external_print_requests = []

            def local_print_request(request):
                target = urlsplit(request.request.url)
                if target.scheme in ('http', 'https') and target.netloc != urlsplit(pc_url).netloc:
                    external_print_requests.append(request.request.url)
                    request.abort()
                else:
                    request.continue_()

            sheet.route('**/*', local_print_request)
            sheet.goto(address)
            expect(sheet.get_by_text('개인정보 보호 인쇄', exact=True)).to_be_visible()
            expect(sheet.get_by_role('button', name='인쇄', exact=True)).to_be_enabled()
            expect(sheet.locator('.print-route-order li')).to_have_text(['1', '2'])
            expect(sheet.locator('table.dispatch-stops')).to_contain_text(fee['name'])
            expect(sheet.get_by_role('columnheader', name='건별 수신 QR')).to_have_count(0)
            expect(sheet.locator('table.dispatch-stops svg, table.dispatch-stops img, #team-sheets svg')).to_have_count(0)
            expect(sheet.get_by_role('button', name='이 배차표에 팀 목록 QR 첨부')).to_be_enabled()
            for secret in [requests[0]['name'], requests[0]['address'], '01000006261', '010-0000-6261',
                           '가상 비공개 메모', '가상 현장 위치 메모', unlisted['name'], unlisted['spec']]:
                assert secret not in sheet.content()
            sheet.get_by_role('link', name='노선도에 방문 위치 표시', exact=True).click()
            expect(sheet.locator('.print-route-stop')).to_have_text(['1', '2'])
            sheet.get_by_role('link', name='방문 위치 숨기기', exact=True).click()
            plain_option = sheet.get_by_role('link', name='일반 인쇄', exact=True)
            expect(plain_option).to_be_visible()
            expect(plain_option).to_have_accessible_description('신청인 이름·연락처·주소 포함')

            registration = api(pc, pc_url, 'registration-qr')['image']
            code = app.evaluate("""async (src) => {
                const P = await import('./proto.js');
                const image = new Image(); image.src = src; await image.decode();
                const canvas = document.createElement('canvas'); canvas.width = image.width; canvas.height = image.height;
                const ctx = canvas.getContext('2d'); ctx.drawImage(image, 0, 0);
                window.__workflowPc = P.parseRegistration(jsQR(ctx.getImageData(0, 0, image.width, image.height).data, image.width, image.height).data);
                const d = window.__workflowDevice;
                return P.deviceCode(d.id, await P.exportRaw(d.kex.publicKey), await P.exportRaw(d.sign.publicKey));
            }""", registration)
            device = api(pc, pc_url, 'devices/register', {'label': '가상 스캔 휴대폰', 'code': code})['device_id']
            ApprovalApp(pc, pc_url, 'printed-visit-fixture-123').approve(device)
            api(pc, pc_url, 'crews', {'id': crew, 'name': '가상 인쇄 수거팀', 'device_id': device, 'capacity_m3': 10})
            seed(app)
            sheet.reload()
            expect(sheet.locator('.visit-qr-cell')).to_have_count(2)
            protected_html = sheet.content()
            calculator_url = check_field_fees(browser, sheet, app, mobile_url, fee)
            expected_item = f'{fee["name"]} {fee["spec"]} 2{fee["unit_label"]} (재방문 남은 수량)'
            expect(sheet.locator('tbody tr').first).to_contain_text(expected_item)
            expect(sheet.locator('tbody tr').first).to_contain_text(f'1{fee["unit_label"]} (재방문 남은 수량) · 현장 추가')
            assert unlisted['name'] not in protected_html and unlisted['spec'] not in protected_html
            expect(sheet.locator('tbody tr').nth(1)).to_contain_text('직접 입력 품목')
            for request in requests:
                assert request['name'] not in protected_html and request['address'] not in protected_html
            assert '010-0000-6261' not in protected_html and '01000006261' not in protected_html
            assert '가상 비공개 메모' not in protected_html and '가상 현장 위치 메모' not in protected_html
            route = sheet.locator('.print-route')
            expect(route.locator('ol li')).to_have_text(['1', '2'])
            expect(route.get_by_role('heading', name='수거 방문 순서')).to_be_visible()
            expect(route.locator('svg')).to_have_count(0)
            expect(sheet.locator('tbody tr.u')).to_contain_text('최종 하차 후 차고지 복귀')
            assert not any(raw in route.inner_html() for raw in ('126.922', '126.923', '35.146'))
            images = [[img.get_attribute('src') for img in cell.locator('img.visit-qr').all()]
                      for cell in sheet.locator('.visit-qr-cell').all()]
            assert len(images[0]) == 1 and len(images[1]) > 1, [len(parts) for parts in images]
            assert all(src.startswith('data:image/png;base64,') for row in images for src in row)
            sheet.emulate_media(media='print')
            expect(sheet.locator('.print-options')).to_be_hidden()
            expect(sheet.locator('img.visit-qr').first).to_be_visible()
            expect(route.locator('.print-route-order')).to_be_visible()
            sheet.emulate_media(media='screen')
            geometry = {'type': 'LineString', 'coordinates': [[126.922, 35.146], [126.9228, 35.1464], [126.923, 35.148]]}
            pickup_path = '/route/v1/driving/126.922000,35.146000;126.923000,35.148000'
            road_reply = {'code': 'Ok', 'routes': [{'distance': 2750, 'geometry': geometry}]}
            with loopback(lambda _: (200, {}, road_reply)) as (url, calls):
                api(pc, pc_url, 'settings', {'osrm_url': url, 'external': {'travel_method': 'OSRM'}})
                sheet.reload()
                assert not calls, '위치를 제외한 보호 인쇄는 좌표를 조회하지 않는다'
                sheet.get_by_role('link', name='노선도에 방문 위치 표시', exact=True).click()
                expect(route.get_by_role('heading', name='수거지 노선도')).to_be_visible()
                expect(route.locator('svg text.print-route-stop')).to_have_text(['1', '2'])
                expect(route).to_contain_text('2.75')
                expect(sheet.locator('.visit-qr-cell')).to_have_count(2)
                assert [urlsplit(call).path for call in calls] == [pickup_path], calls
                assert all(r['address'] not in sheet.content() for r in requests)
                assert not any(raw in route.inner_html() for raw in ('126.922', '126.923', '35.146'))
                sheet.emulate_media(media='print')
                expect(route.locator('svg')).to_be_visible()
                expect(route.locator('.print-map-base .print-map-street-name').first).to_be_visible()
                base = route.locator('.print-map-base')
                assert base.locator('.print-map-street').count() > 0
                # 실제 인쇄 색상에서 도로 배경이 방문 번호보다 옅게 보이며 번호 아래에 그려진다.
                assert route.evaluate(r"""section => {
                    const street = section.querySelector('.print-map-street');
                    const number = section.querySelector('.print-route-stop');
                    function lightness(node, paint) {
                        const style = getComputedStyle(node);
                        const rgb = style[paint].match(/[\d.]+/g).map(Number);
                        let opacity = Number(style[paint + 'Opacity']);
                        for (let p = node; p && p !== section; p = p.parentElement)
                            opacity *= Number(getComputedStyle(p).opacity);
                        const gray = (rgb[0] * .2126 + rgb[1] * .7152 + rgb[2] * .0722) / 255;
                        return 1 - opacity * (1 - gray);
                    }
                    return Boolean(street.compareDocumentPosition(number) & Node.DOCUMENT_POSITION_FOLLOWING)
                        && lightness(street, 'stroke') > lightness(number, 'fill');
                }""")
                expect(sheet.locator('tbody tr.u')).to_be_visible()
                sheet.emulate_media(media='screen')
                calls.clear()
                sheet.get_by_role('link', name='방문 위치 숨기기', exact=True).click()
                expect(route.get_by_role('heading', name='수거 방문 순서')).to_be_visible()
                assert not calls
                sheet.get_by_role('link', name='일반 인쇄', exact=True).click()
                expect(route).to_contain_text('2.75')
                expect(route.locator('svg text.print-route-stop')).to_have_text(['1', '2'])
                assert [urlsplit(call).path for call in calls] == [pickup_path], calls
            api(pc, pc_url, 'settings', {'external': {'travel_method': 'ESTIMATE'}})
            sheet.reload()
            expect(route).to_contain_text('직선')
            expect(route.locator('.print-map-base .print-map-street-name').first).to_be_visible()
            expect(route.locator('.print-route-credit')).to_contain_text('OpenStreetMap contributors')
            expect(sheet.locator('table.dispatch-stops tbody')).to_contain_text(requests[0]['name'])
            expect(sheet.locator('table.dispatch-stops tbody')).to_contain_text(requests[0]['address'])
            expect(sheet.get_by_role('region', name='현장 추가품목 계산').get_by_role('link')).to_have_attribute('href', calculator_url)
            expect(sheet.locator('tbody tr.u')).to_contain_text('최종 하차 후 차고지 복귀')
            expect(sheet.get_by_role('columnheader', name='이번 방문 수수료 (감면 전)')).to_be_visible()
            expect(sheet.locator('tbody tr').first).to_contain_text(expected_item)
            expect(sheet.locator('tbody tr').first.locator('td.r')).to_have_text(f'{fee["price"] * 3:,}원')
            mixed = sheet.locator('tbody tr').nth(1)
            expect(mixed).to_contain_text(unlisted['name'])
            expect(mixed.locator('td.r')).to_contain_text(f'확정 소계 {fee["price"]:,}원')
            expect(mixed.locator('td.r')).to_contain_text('단가 확인 대기')
            expect(sheet.locator('img.visit-qr')).to_have_count(0)
            assert not external_print_requests, external_print_requests
            assert not api(pc, pc_url, 'batches?date=' + day)[0]['bundles'], '배차표 출력은 팀 목록 전체 수신 확인을 만들지 않는다'

            app.evaluate("""() => {
                const canvas = document.createElement('canvas'); canvas.width = canvas.height = 640;
                const ctx = canvas.getContext('2d'); ctx.imageSmoothingEnabled = false;
                navigator.mediaDevices.getUserMedia = async () => canvas.captureStream(15);
                let timer;
                window.printedQr = async (frames) => {
                    const images = await Promise.all(frames.map(async src => {
                        const img = new Image(); img.src = src; await img.decode(); return img;
                    }));
                    clearInterval(timer);
                    let frame = 0;
                    const draw = () => {
                        ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, 640, 640);
                        ctx.drawImage(images[Math.floor(frame++ / 8) % images.length], 20, 20, 600, 600);
                    };
                    draw(); timer = setInterval(draw, 70);
                    location.hash = '#/scan';
                };
            }""")
            phone.set_offline(True)

            app.evaluate("""async () => {
                const P = await import('./proto.js'), S = await import('./store.js');
                await S.putRaw('device', { id: P.randomBytes(16), ...await P.generateDeviceKeys() });
            }""")
            app.evaluate('(frames) => window.printedQr(frames)', images[0])
            expect(app.get_by_text('다른 휴대폰용 목록입니다.', exact=False)).to_be_visible()
            assert app.evaluate("import('./core.js').then(({ st }) => st.daylist)") is None
            app.evaluate("import('./store.js').then(S => S.putRaw('device', window.__workflowDevice))")
            app.get_by_role('button', name='QR 다시 읽기', exact=True).click()
            expect(app.locator('.who .name')).to_have_text(requests[0]['name'], timeout=20000)

            def scan(index):
                app.evaluate('(src) => window.printedQr(src)', images[index])
                expect(app.locator('.who .name')).to_have_text(requests[index]['name'], timeout=20000)

            app.evaluate("""async () => {
                const C = await import('./core.js');
                await C.addEvent(C.st.daylist.stops[0], 'ATTEMPT', { outcome: 'NOT_COLLECTED', reason: 'NOT_PUT_OUT' });
            }""")
            scan(1)
            scan(0)
            phone_items = app.evaluate("import('./core.js').then(({ st }) => st.daylist.stops.map(s => s.items))")
            received = phone_items[0][0]
            assert (received['qty'], received['prior_collected'], received['qty_received']) == (3, 1, 4)
            added = next(line for line in phone_items[0] if line['line_kind'] == 'FIELD')
            assert (added['qty'], added['prior_collected'], added['qty_received']) == (2, 1, 0)
            pending = next(line for line in phone_items[1] if not line['fee_rate_id'])
            assert (pending['name'], pending['spec'], pending['price_status']) == (unlisted['name'], unlisted['spec'], 'PENDING')
            got = app.evaluate("""async () => {
                const { getSecure } = await import('./store.js');
                const st = await getSecure('state');
                return { ids: st.daylist.stops.map(s => s.request_id), events: st.events.length, receipt: st.lastReceipt,
                         unloads: st.daylist.stops.map(s => s.unload_after) };
            }""")
            assert got == {'ids': [r['id'] for r in requests], 'events': 1, 'receipt': None,
                           'unloads': [None, {**unload, 'eta': '10:00', 'minutes': 20, 'volume_m3': 1.25,
                            'final': True, 'depot': {'lat': garage['lat'], 'lon': garage['lon']}, 'stop_count': 2}]}, got

            updated = api(pc, pc_url, 'assign', {'date': day, 'plan': {crew: [{'request_id': r['id']} for r in requests]}})[0]['batch_id']
            sheet.goto(pc_url + 'print/batch/' + updated[:8])
            newer = [img.get_attribute('src') for img in sheet.locator('.visit-qr-cell').first.locator('img.visit-qr').all()]
            app.evaluate('(frames) => window.printedQr(frames)', newer)
            expect(app.get_by_text('최신 팀 목록 QR을 요청하세요.', exact=False)).to_be_visible()
            assert app.evaluate("import('./core.js').then(({ st }) => st.daylist.assign_ver)") == 1

            bundle = api(pc, pc_url, 'bundles', {'batch_id': updated})
            sheet.goto(pc_url + 'bundle/' + bundle['bundle_id'][:8])
            full_list_images = sheet.evaluate('() => imgs')
            app.evaluate('(frames) => window.printedQr(frames)', full_list_images)
            app.get_by_role('button', name='QR 다시 읽기', exact=True).click()
            expect(app.get_by_role('heading', name='목록 받기 완료')).to_be_visible(timeout=20000)
            full = app.evaluate("""async () => {
                const { getSecure } = await import('./store.js');
                const st = await getSecure('state');
                return { ver: st.daylist.assign_ver, events: st.events.length, code: st.lastReceipt.code };
            }""")
            assert full['ver'] == 2 and full['events'] == 1, full
            api(pc, pc_url, 'bundles/' + bundle['bundle_id'] + '/receipt', {'code': full['code']})
            app.evaluate('(frames) => window.printedQr(frames)', images[0])
            expect(app.get_by_text('이미 받은 것보다 오래된 목록입니다.', exact=False)).to_be_visible()

            # 이미 실은 물량만 반입해야 하는 갱신본에는 수거 행을 만들지 않는다.
            api(pc, pc_url, 'assign', {'date': day, 'plan': {crew: [{'request_id': requests[1]['id']}]}})
            review = api(pc, pc_url, 'route', {'date': day, 'assignment_change': {
                'op': 'remove', 'request_id': requests[1]['id'], 'start_after': '10:00',
                'assign_ver': {crew: 3}, 'expected_order': {crew: [requests[1]['id']]},
                'live_state': {crew: {'lat': 35.149, 'lon': 126.924, 'volume_m3': 0.5, 'weight_kg': 0}},
            }})
            assert review['routes'] and review['routes'][0]['stops'] == [] and review.get('review_basis'), review
            detached = api(pc, pc_url, 'assign/edit', {'date': day, 'review_basis': review['review_basis']})['batches'][0]
            assert detached['count'] == 0
            sheet.goto(pc_url + 'print/batch/' + detached['batch_id'][:8])
            expect(sheet.locator('table.dispatch-stops tbody')).to_contain_text('최종 하차 후 차고지 복귀')
            expect(sheet.locator('.print-route')).to_have_count(0)
            unload_images = [img.get_attribute('src') for img in sheet.get_by_role('img', name='최종 하차 QR', exact=False).all()]
            assert unload_images and not sheet.locator('.visit-qr-cell').count()
            sheet.get_by_role('link', name='일반 인쇄', exact=True).click()
            expect(sheet.locator('.print-route')).to_have_count(0)
            expect(sheet.locator('tbody tr.u')).to_contain_text('최종 하차 후 차고지 복귀')
            app.evaluate('(frames) => window.printedQr(frames)', unload_images)
            app.get_by_role('button', name='QR 다시 읽기', exact=True).click()
            action = app.get_by_role('region', name='지금 할 일')
            expect(action.get_by_role('button', name='최종 하차 기록', exact=True)).to_be_visible(timeout=20000)
            app.get_by_role('button', name='최종 하차 기록', exact=True).click()
            expect(app.get_by_label('반입지', exact=True)).to_have_value(unload['label'])
            app.get_by_label('중량 (kg)', exact=True).fill('10')
            app.get_by_role('button', name='최종 하차 기록', exact=True).click()
            expect(app.get_by_role('button', name='차고지 복귀 길안내', exact=False)).to_be_visible()
            saved = app.evaluate("import('./store.js').then(S => S.getSecure('state'))")
            assert saved['daylist']['final_unload']['stop_count'] == 0 and saved['lastReceipt'] is None
            assert [entry['kind'] for entry in saved['events']] == ['ATTEMPT', 'UNLOAD']
            print('보호 배차표: 오프라인 건별·다중 조각 수신, 다른 기기·이전 갱신본 거부, 수거기록 보존, 방문 없는 하차 QR·복귀 안내 통과')
        finally:
            phone.close()
            pc.close()
            browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--exe', type=Path)
    main(parser.parse_args().exe)
