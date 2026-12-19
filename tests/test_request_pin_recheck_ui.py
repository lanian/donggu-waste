"""본청 접수 상세: 지도에서 직접 지정한 위치가 있는 접수의 주소를 바꾸면 위치를 다시 지정하거나 기존 위치 유지를 골라야 저장된다.

실행: python tests/test_request_pin_recheck_ui.py (CHROME=Chromium 실행 파일)
임시 PC 서버·임시 암호화 DB·가상 접수만 쓴다. 외부 요청(지도 조각 포함)은 모두 막는다.
"""
import os

from playwright.sync_api import expect, sync_playwright
from test_dong_work_e2e import api
from support.servers import pc_server

LAT, LON = 35.151234, 126.921234
OLD = '광주광역시 동구 계림1동 가상길 1'


def make(ctx, url, today, name):
    res = api(ctx, url, 'requests', {'name': name, 'phone': '010-0000-7001', 'address': OLD, 'dong': '계림1동', 'planned_date': today,
                                     'lat': LAT, 'lon': LON, 'geo_source': 'MANUAL', 'items': [{'name': '가상 의자', 'qty': 1}]})
    return res['id']


def stored(ctx, url, rid):
    r = api(ctx, url, 'requests/' + rid)
    return r['address'], r['lat'], r['lon'], r['geo_source'], r['req_ver']


def saved(page, ctx, url, rid, version=2):
    """저장이 끝날 때까지 기다린 다음 저장된 값을 돌려준다(앞 사례의 알림과 헷갈리지 않게 접수 버전으로 확인)."""
    for _ in range(200):
        row = stored(ctx, url, rid)
        if row[4] >= version:
            return row
        page.wait_for_timeout(50)
    return stored(ctx, url, rid)


def open_request(page, url, rid):
    page.goto(url + '#/requests')
    page.goto(url + f'#/request/{rid}')
    address = page.get_by_label('배출 주소', exact=True)
    expect(address).to_have_value(OLD)
    return address


def save(page, why):
    page.get_by_placeholder('수정 사유 (필수)').fill(why)
    page.get_by_role('button', name='수정 저장', exact=True).click()


def main():
    with pc_server() as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('CHROME') or pw.chromium.executable_path)
        ctx = browser.new_context(service_workers='block', viewport={'width': 1440, 'height': 1000})
        ctx.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url) else route.abort())
        page = ctx.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            api(ctx, url, 'setup', {'username': 'pin_admin', 'password': 'synthetic-only-123', 'display_name': '가상 접수 담당'})
            today = api(ctx, url, 'bootstrap')['today']
            moved, typo, plain = (make(ctx, url, today, f'가상 주민 {n}') for n in '가나다')
            check = page.get_by_role('group', name='지정한 위치 확인')

            # 1) 다른 장소로 바꾼 사례: 고르기 전에는 저장되지 않고, [위치 다시 지정]은 예전 좌표를 지운다
            address = open_request(page, url, moved)
            expect(check).to_have_count(0)
            new_address = '광주광역시 동구 지산2동 가상길 9'
            address.fill(new_address)
            expect(check).to_be_visible()
            save(page, '가상 주소 변경')
            expect(page.get_by_text('지도에서 지정한 위치를 다시 지정하거나 [기존 위치 유지]를 고른 뒤 저장하세요', exact=False)).to_be_visible()
            assert stored(ctx, url, moved) == (OLD, LAT, LON, 'MANUAL', 1), '고르기 전에는 저장하지 않음'
            check.get_by_role('button', name='위치 다시 지정', exact=True).click()
            expect(check).to_have_count(0)
            expect(page.locator('.reqform input[readonly]').first).to_have_value('')
            expect(page.get_by_text('기존 위치를 지웠습니다', exact=False)).to_be_visible()
            save(page, '가상 주소 변경')
            assert saved(page, ctx, url, moved) == (new_address, None, None, None, 2), stored(ctx, url, moved)
            print('다른 장소로 변경: 확인 전 저장 차단 → 위치 다시 지정 뒤 예전 좌표 없이 저장', flush=True)

            # 2) 같은 장소에서 주소 표기만 고친 사례: [기존 위치 유지]를 골라야 저장되고 좌표는 그대로
            address = open_request(page, url, typo)
            fixed = OLD + ' (가상빌라)'
            address.fill(fixed)
            expect(check).to_be_visible()
            save(page, '가상 주소 표기 정정')
            assert stored(ctx, url, typo) == (OLD, LAT, LON, 'MANUAL', 1)
            check.get_by_role('button', name='기존 위치 유지 (같은 장소)', exact=True).click()
            expect(check).to_have_count(0)
            expect(page.get_by_text('지도에서 지정한 기존 위치를 유지합니다', exact=False)).to_be_visible()
            save(page, '가상 주소 표기 정정')
            assert saved(page, ctx, url, typo) == (fixed, LAT, LON, 'MANUAL', 2), stored(ctx, url, typo)
            # 유지 확인은 그 주소에만 유효하다: 주소를 또 바꾸면 다시 묻고, 원래대로 돌리면 사라진다
            address = page.get_by_label('배출 주소', exact=True)
            expect(address).to_have_value(fixed)
            expect(check).to_have_count(0)
            address.fill(fixed + ' 2층')
            expect(check).to_be_visible()
            address.fill(fixed)
            expect(check).to_have_count(0)
            print('주소 표기만 정정: 기존 위치 유지 선택 뒤 같은 좌표로 저장, 주소를 또 바꾸면 다시 확인', flush=True)

            # 3) 주소를 바꾸지 않은 수정은 묻지 않는다
            open_request(page, url, plain)
            page.locator('.reqform textarea').first.fill('가상 메모')
            expect(check).to_have_count(0)
            save(page, '가상 메모 수정')
            assert saved(page, ctx, url, plain) == (OLD, LAT, LON, 'MANUAL', 2), stored(ctx, url, plain)
            print('주소 변경 없는 수정: 확인 없이 저장', flush=True)
            assert not errors, errors
        finally:
            browser.close()
    print('본청 접수 수동 위치 재확인 통과')


if __name__ == '__main__':
    main()
