"""미등록 휴대폰에서 오프라인 방문 순서, 수거지·하차 지도, 구형 QR 주소 복사를 확인한다."""
import os

from playwright.sync_api import expect, sync_playwright

from test_review_ui import PIN, mobile_server
from test_workflow_mobile import route, seed


def main():
    with mobile_server() as site, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv('CHROME') or pw.chromium.executable_path)
        ctx = browser.new_context(viewport={'width':360,'height':740})
        phone = ctx.new_page()
        requests = []
        try:
            phone.goto(site)
            phone.get_by_placeholder('숫자 6자리 이상').fill(PIN)
            phone.get_by_placeholder('한 번 더',exact=True).fill(PIN)
            phone.get_by_role('button',name='PIN 설정',exact=True).click()
            expect(phone.get_by_role('button',name='이 휴대폰만으로 사용')).to_be_visible()
            today = seed(phone, registered=False)['today']
            phone.wait_for_function('!!navigator.serviceWorker.controller')
            ctx.set_offline(True)
            work = dict(schema='dg.guest-work/3', work_date=today, crew='가상팀', crew_id='fixture', assign_ver=1,
                        issue_no=19, ticket='fixture-ticket', return_key='A'*43,
                        stops=[{'seq':i,'dong':'시험동','address':'가상로 '+str(i),'items':[]}
                               for i in (1, 2)],
                        route=[{'kind':'stop','seq':1,'point':[35.147,126.92]}, {'kind':'mid','label':'시험 반입장'},
                               {'kind':'stop','seq':2}, {'kind':'final','label':'시험 반입장'},
                               {'kind':'depot','label':'시험 차고지','point':[35.14,126.91]}])
            phone.on('request', lambda req: requests.append(req.url))
            phone.evaluate("async x => (await import('./store.js')).putSecure('guestList',x)", work)
            route(phone, '#/guest-list')
            expect(phone.get_by_label('방문 순서').get_by_role('heading')).to_have_text(
                ['1번 · 가상로 1','중간 하차 · 시험 반입장','2번 · 가상로 2','최종 하차 · 시험 반입장','차고지 복귀 · 시험 차고지'])
            phone.get_by_role('button',name='다음 수거지 · 1번 지도 보기').click()
            expect(phone.get_by_role('region',name='목적지 지도')).to_contain_text('위도 35.147 · 경도 126.92')
            expect(phone.get_by_role('button',name='1번 수거지',exact=True)).to_be_visible()
            phone.get_by_role('button',name='배차로 돌아가기').click()
            expect(phone.get_by_role('button',name='다음 수거지 · 1번 지도 보기')).to_be_focused()
            phone.get_by_role('button',name='차고지 복귀 · 시험 차고지 지도 보기').click()
            expect(phone.get_by_role('button',name='차고지 복귀 · 시험 차고지',exact=True)).to_be_visible()
            phone.get_by_role('button',name='배차로 돌아가기').click()
            assert not any(u.startswith(('https://', 'http://')) and not u.startswith(site) for u in requests), requests
            ctx.grant_permissions(['clipboard-read','clipboard-write'])
            phone.get_by_role('button',name='주소 복사',exact=True).click()
            assert phone.evaluate('() => navigator.clipboard.readText()') == '가상로 2'
            work['route'][-1] = {'kind':'end','label':'시험 집결지','point':[35.14,126.91]}
            phone.evaluate("async x => (await import('./store.js')).putSecure('guestList',x)", work)
            route(phone,'#/guest-list')
            phone.get_by_role('button',name='종료지 · 시험 집결지 지도 보기').click()
            expect(phone.get_by_role('button',name='종료지 · 시험 집결지',exact=True)).to_have_text('종료')
            phone.get_by_role('button',name='배차로 돌아가기').click()
            work.pop('route')
            work['schema'] = 'dg.guest-work/1'
            phone.evaluate("async x => (await import('./store.js')).putSecure('guestList',x)", work)
            route(phone,'#/guest-list')
            expect(phone.get_by_role('button',name='주소 복사')).to_have_count(2)
            expect(phone.get_by_role('button',name='지도 보기',exact=False)).to_have_count(0)
            print('PASS 통신 차단 미등록 배차 순서·로컬 지도 핀·주소 복사·구형 업무 QR')
        finally:
            ctx.close()
            browser.close()


if __name__ == '__main__':
    main()
