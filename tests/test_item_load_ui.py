"""가상 업무 PC의 한도 화면에서 부피와 무게를 각각 보정한다."""
import argparse
import json
import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from test_dong_work_e2e import api
from support.servers import pc_server


def check_unload_coverage(page, card):
    # 세 날짜 각각에서 두 측정 항목의 누락·부분 기록·추정량 0을 다르게 만든다.
    report = {
        'start': '2099-02-01', 'end': '2099-02-03', 'm3_pct': 150, 'kg_pct': 90,
        'est_m3': 14, 'rec_m3': 6, 'est_kg': 140, 'rec_kg': 102,
        'days': [
            {'date': '2099-02-01', 'unloads': 2, 'm3_measurements': 1, 'kg_measurements': 2,
             'est_m3': 10, 'rec_m3': 3, 'est_kg': 100, 'rec_kg': 90},
            {'date': '2099-02-02', 'unloads': 1, 'm3_measurements': 1, 'kg_measurements': 0,
             'est_m3': 2, 'rec_m3': 3, 'est_kg': 40, 'rec_kg': None},
            {'date': '2099-02-03', 'unloads': 1, 'm3_measurements': 0, 'kg_measurements': 1,
             'est_m3': 2, 'rec_m3': None, 'est_kg': 0, 'rec_kg': 12},
        ],
    }
    first = True

    def serve_report(route):
        nonlocal first
        if first:
            first = False
            return route.fulfill(status=503, json={'error': '가상 하차 자료 지연'})
        route.fulfill(json=report)

    page.route('**/api/load-check', serve_report)
    page.reload()
    search = card.get_by_role('searchbox', name='품목·규격 검색')
    search.fill('장롱 90cm 이상')
    kg = card.get_by_label('무게 보정값 (kg)', exact=True)
    kg.fill('45.5')
    card.get_by_role('button', name='하차 기록 다시 불러오기').click()
    expect(kg).to_have_value('45.5')
    summary = card.get_by_role('table', name='기간 적재량 비교')
    daily = card.get_by_role('table', name='날짜별 하차 기록')
    volume = summary.get_by_role('rowheader', name='부피').locator('..')
    weight = summary.get_by_role('rowheader', name='무게').locator('..')
    expect(volume).to_contain_text('6 m³ · 일부 기록 · 2/4회')
    expect(volume).to_contain_text('150% · 1/3일')
    expect(weight).to_contain_text('102 kg · 일부 기록 · 3/4회')
    expect(weight).to_contain_text('90% · 1/3일')
    expect(card.get_by_text('해당 항목을 모든 하차에서 측정했고 추정량이 0보다 큰 날', exact=False)).to_be_visible()
    first_day = daily.get_by_text('2099-02-01', exact=True).locator('..')
    second_day = daily.get_by_text('2099-02-02', exact=True).locator('..')
    third_day = daily.get_by_text('2099-02-03', exact=True).locator('..')
    expect(first_day).to_contain_text('3 m³ · 일부 기록 · 1/2회')
    expect(first_day).to_contain_text('90 kg · 비율 포함')
    expect(second_day.get_by_role('cell', name='미기록', exact=True)).to_have_count(1)
    expect(second_day).to_contain_text('3 m³ · 비율 포함')
    expect(third_day.get_by_role('cell', name='미기록', exact=True)).to_have_count(1)
    expect(third_day).to_contain_text('12 kg · 추정량 0')

    # 이전 응답에서 2회 중 몇 회를 측정했는지 모르면 합계는 보여주고 비율의 완전성은 단정하지 않는다.
    for day in report['days']:
        day.pop('m3_measurements')
        day.pop('kg_measurements')
    page.reload()
    expect(first_day).to_contain_text('3 m³ · 기록 횟수 미제공')
    expect(volume).to_contain_text('기록 횟수 미제공')
    expect(volume).not_to_contain_text('150%')

    # 어떤 날에도 부피를 재지 않은 경우, 무게를 재서 실제로 0인 경우를 구분한다.
    report.update(days=[{'date': '2099-02-01', 'unloads': 2, 'm3_measurements': 0, 'kg_measurements': 2,
                         'est_m3': 2, 'rec_m3': None, 'est_kg': 100, 'rec_kg': 0}],
                  est_m3=2, rec_m3=0, est_kg=100, rec_kg=0, m3_pct=None, kg_pct=0)
    page.reload()
    expect(volume.get_by_role('cell', name='미기록', exact=True)).to_have_count(1)
    expect(volume).not_to_contain_text('0 m³')
    expect(weight).to_contain_text('0 kg')
    expect(weight).to_contain_text('0% · 1/1일')


def main(exe=None):
    if exe:
        from test_reports_labels_bundle import frozen_server
        server = frozen_server(exe.resolve())
    else:
        server = pc_server()
    catalog = json.loads((Path(__file__).resolve().parents[1] / 'data/fee_table.json').read_text(encoding='utf-8'))['rows']
    wardrobe = next(r for r in catalog if r['name'] == '장롱' and r['spec'] == '90cm 이상 1쪽당')['id']
    with server as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('CHROME') or pw.chromium.executable_path)
        ctx = browser.new_context(service_workers='block', viewport={'width': 1280, 'height': 850})
        ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith(url) else r.abort())
        try:
            api(ctx, url, 'setup', {'username': 'item_load_admin', 'password': 'synthetic-load-test-123',
                                     'display_name': '가상 물량 담당'})
            page = ctx.new_page()
            failures, posts = {'catalog': True, 'records': True, 'save': False}, []

            def handle_volume(route):
                if route.request.method == 'POST':
                    posts.append(route.request.post_data_json)
                    if failures['save']:
                        failures['save'] = False
                        return route.fulfill(status=503, json={'error': '가상 저장 일시 중단'})
                elif failures['catalog']:
                    failures['catalog'] = False
                    return route.fulfill(status=503, json={'error': '가상 품목 조회 일시 중단'})
                route.fallback()

            def handle_records(route):
                if failures['records']:
                    failures['records'] = False
                    return route.fulfill(status=503, json={'error': '가상 하차 조회 일시 중단'})
                route.fallback()

            page.route('**/api/volumes*', handle_volume)
            page.route('**/api/load-check', handle_records)
            page.goto(url + '#/settings/capacity')
            card = page.get_by_role('region', name='품목별 적재량 보정')
            expect(card.get_by_text('가상 품목 조회 일시 중단', exact=False)).to_be_visible()
            card.get_by_role('button', name='품목 목록 다시 불러오기').click()
            card.get_by_role('button', name='하차 기록 다시 불러오기').click()
            expect(card.get_by_text('최근 30일 하차 기록이', exact=False)).to_be_visible()
            search = card.get_by_role('searchbox', name='품목·규격 검색')
            scope = card.get_by_label('표시 범위', exact=True)
            category = card.get_by_label('품목 분류', exact=True)
            choices = card.get_by_role('listbox', name='규격 선택')
            expect(choices.get_by_role('option')).to_have_count(len(catalog))
            scope.select_option('frequent')
            expect(choices.get_by_role('option')).to_have_count(0)
            scope.select_option('all')
            category.select_option(label='가전제품류')
            assert 0 < choices.get_by_role('option').count() < len(catalog)
            category.select_option('')
            search.fill('장롱 90cm 이상')
            expect(choices).to_have_value(wardrobe)
            m3 = card.get_by_label('부피 보정값 (m³)', exact=True)
            kg = card.get_by_label('무게 보정값 (kg)', exact=True)
            qty = card.get_by_label('미리보기 수량', exact=True)
            preview = card.get_by_role('group', name='수량별 적재량 미리보기')
            save = card.get_by_role('button', name='보정값 저장', exact=True)
            expect(m3).to_have_value('')
            expect(kg).to_have_value('')
            qty.fill('2')
            expect(preview).to_contain_text('2쪽')
            expect(preview).to_contain_text('2.2 m³')
            expect(preview).to_contain_text('110 kg')
            qty.fill('0')
            expect(preview).not_to_contain_text('110 kg')
            qty.fill('2')
            kg.fill('59.125')
            expect(preview).to_contain_text('118.25 kg')
            search.fill('냉장고')
            search.fill('장롱 90cm 이상')
            expect(kg).to_have_value('59.125')
            expect(qty).to_have_value('2')
            failures['save'] = True
            save.click()
            expect(card.get_by_text('가상 저장 일시 중단', exact=False)).to_be_visible()
            expect(kg).to_have_value('59.125')

            def save_ok():
                with page.expect_response(lambda r: r.request.method == 'POST' and r.url == url + 'api/volumes') as result:
                    save.click()
                assert result.value.ok, result.value.text()
                expect(save).to_be_disabled()

            # 동료가 부피만 바꾼 뒤 담당자가 무게만 저장한다. 응답의 새 부피도 즉시 보인다.
            api(ctx, url, 'volumes', {'fee_rate_id': wardrobe, 'm3': 1.4})
            save_ok()
            assert posts[-1] == {'fee_rate_id': wardrobe, 'kg': 59.125, 'expected': {'kg': None}}
            expect(m3).to_have_value('1.4')
            expect(preview).to_contain_text('2.8 m³')
            scope.select_option('adjusted')
            expect(choices.get_by_role('option')).to_have_count(1)
            api(ctx, url, 'volumes', {'fee_rate_id': wardrobe, 'kg': 60})
            kg.fill('61')
            with page.expect_response(lambda r: r.status == 409) as conflict:
                save.click()
            assert conflict.value.url == url + 'api/volumes'
            expect(save).to_be_disabled()
            expect(kg).to_have_value('61')
            card.get_by_role('button', name='현재 보정값 다시 확인').click()
            expect(card.get_by_text('현재 적용 60 kg', exact=False)).to_be_visible()
            expect(kg).to_have_value('61')
            save_ok()
            assert posts[-1]['expected'] == {'kg': 60}
            # 브라우저가 미완성 지수를 빈 문자열로 보고해도 기존 실측값을 복원 요청으로 바꾸지 않는다.
            kg.focus()
            kg.press('Control+a')
            kg.press('e')
            assert kg.evaluate('el => el.validity.badInput')
            expect(save).to_be_disabled()
            search.fill('냉장고')
            search.fill('장롱 90cm 이상')
            expect(kg).to_have_value('61')
            kg.fill('0')
            expect(save).to_be_disabled()
            expect(kg).to_have_attribute('aria-invalid', 'true')
            card.get_by_role('button', name='무게 기준값 복원').click()
            save_ok()
            assert posts[-1] == {'fee_rate_id': wardrobe, 'kg': None, 'expected': {'kg': 61}}
            expect(m3).to_have_value('1.4')
            expect(preview).to_contain_text('110 kg')

            page.reload()
            search.fill('장롱 90cm 이상')
            expect(m3).to_have_value('1.4')
            expect(kg).to_have_value('')
            page.set_viewport_size({'width': 390, 'height': 740})
            expect(search).to_be_visible()
            assert card.evaluate('e => e.scrollWidth <= e.clientWidth + 1')
            choices.focus()
            choices.press('Tab')
            expect(m3).to_be_focused()
            scope.select_option('adjusted')
            card.get_by_role('button', name='부피 기준값 복원').click()
            with page.expect_response(lambda r: r.request.method == 'POST' and r.url == url + 'api/volumes') as result:
                save.click()
            assert result.value.ok
            expect(card.get_by_text('장롱 보정값을 저장했습니다.', exact=True)).to_be_visible()
            expect(choices.get_by_role('option')).to_have_count(0)
            scope.select_option('all')
            search.fill('50ℓ당')
            expect(choices.get_by_role('option')).to_have_count(sum(r['unit_label'] == '50ℓ당' for r in catalog))
            qty.fill('2')
            expect(preview).to_contain_text('50ℓ당 × 2')
            check_unload_coverage(page, card)
            print('통과 · 전체 규격·분류·단위 검색, 수량별 미리보기, 개별 실측·복원, 동시 변경·재시도, 좁은 화면·키보드')
            print('통과 · 하차별 미기록·부분·전체 측정과 0 실측, 비율에 포함한 날짜, 이전 자료와 독립 재조회')
        finally:
            ctx.close()
            browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--exe', type=Path)
    main(parser.parse_args().exe)
