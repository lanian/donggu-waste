"""가상 업무 PC에서 재계산 대상과 취소 후 빈 목록 교체 안내를 확인한다."""
import os
import re

from playwright.sync_api import expect, sync_playwright
import test_dispatch_revalidation as fixture
from dgpc import service


def main():
    app = fixture.DispatchRevalidationTest()
    app.setUp()
    try:
        batch = app.confirm()
        assert app.issue(batch) == 1
        app.edit(qty=2)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get('CHROME') or pw.chromium.executable_path)
            try:
                context = browser.new_context(service_workers='block')
                origin = f'http://127.0.0.1:{app.port}/'
                context.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin) else r.abort())
                name, value = app.admin_cookie.split('=', 1)
                context.add_cookies([{'name': name, 'value': value, 'url': origin}])
                page = context.new_page()
                page.goto(origin + '#/home')
                next_step = page.locator('.workflow-next')
                expect(next_step).to_contain_text('노선 다시 계산', timeout=15000)
                page.goto(origin + '#/send?date=' + app.day)
                team = page.locator('.card').filter(has=page.get_by_role('heading', name=re.compile('가상 첫팀')))
                expect(team).to_be_visible()
                expect(team.get_by_role('alert')).to_contain_text('다시 계산')
                expect(team.get_by_role('link', name='배정·노선 열기')).to_have_attribute('href', '#/dispatch?date=' + app.day)
                for label in ('현장 업무 QR', '팀 목록 QR 인쇄', '배차표 인쇄', '미등록폰 조회용 QR'):
                    expect(team.get_by_role('button', name=label, exact=True)).to_have_count(0)
                # 인쇄 주소를 즐겨찾기나 이전 창에서 다시 열어도 옛 배차를 발급할 수 있는 것처럼 보이면 안 된다.
                printed = context.new_page()
                for mode in ('protected', 'plain', 'team'):
                    response = printed.goto(origin + 'print/batch/' + batch[:8] + '?mode=' + mode)
                    expect(printed.get_by_role('alert')).to_contain_text('다시 계산', timeout=3000)
                    expect(printed.locator('button, table, img, script')).to_have_count(0)
                    expect(printed.get_by_role('link')).to_have_count(1)
                    expect(printed.get_by_role('link', name='배정·노선 열기')).to_have_attribute('href', '/#/dispatch?date=' + app.day)
                    assert response.status == 409
                printed.close()
                service.cancel_request(app.con, app.rid, '가상 취소')
                page.goto(origin + '#/home')
                expect(next_step).to_contain_text('재전송 1팀', timeout=15000)
                page.goto(origin + '#/send?date=' + app.day)
                expect(team).to_be_visible()
                expect(team.get_by_role('heading')).to_contain_text('0곳')
                expect(team.get_by_text(re.compile('빈 목록'))).to_be_visible()
                expect(team.get_by_role('button', name='현장 업무 QR', exact=True)).to_be_enabled()
                expect(team.get_by_text('휴대폰 수신 확인됨')).to_have_count(0)
                assert app.issue(batch) == 0
                page.reload()
                expect(page.get_by_text('이 날짜에 전송할 배차가 없습니다.', exact=True)).to_be_visible()
            finally:
                browser.close()
    finally:
        app.tearDown()
    print('접수 정정 후 재계산 안내와 마지막 취소 후 현장 업무 QR 교체 확인 통과')


if __name__ == '__main__':
    main()
