"""합성 배차를 실제 지도에서 탐색하고 좌표 누락·오프라인·작은 화면을 확인한다."""
import os
from pathlib import Path

from playwright.sync_api import expect

from test_workflow_mobile import daylist, open_mobile, route, seed, stop


def check_qr_map(phone, work):
    route_nodes = [
        {'kind': 'stop', 'seq': 1, 'point': [35.147, 126.92]},
        {'kind': 'mid', 'label': '시험 반입장', 'point': [35.16, 126.94]},
        {'kind': 'stop', 'seq': 2},
        {'kind': 'mid', 'label': '시험 반입장', 'point': [35.16, 126.94]},
        {'kind': 'final', 'label': '시험 반입장', 'point': [35.16, 126.94]},
        {'kind': 'depot', 'label': '시험 차고지', 'point': [35.14, 126.91]},
    ]
    phone.evaluate("async x => (await import('./store.js')).putSecure('guestList', x)", {**work, 'route': route_nodes})
    route(phone, '#/guest-list')
    entry = phone.get_by_role('button', name='배차 지도', exact=True)
    expect(entry).to_be_visible(timeout=3000)
    entry.click()
    select = phone.get_by_label('방문 지점 선택')
    expect(select.get_by_role('option')).to_have_count(6)
    for option, name in zip(select.locator('option').all_text_contents(),
                            ['1번 수거지', '중간 하차', '2번 수거지', '중간 하차', '최종 하차', '차고지 복귀']):
        assert name in option, option
    expect(phone.locator('#map .pin')).to_have_count(5)
    phone.evaluate("import('./core.js').then(c => window.mapChecks = c)")
    phone.wait_for_function("!!mapChecks.liveMap?.getSource('visit-order')")
    geometry = phone.evaluate("mapChecks.liveMap.getSource('visit-order').serialize().data.geometry")
    assert geometry == {'type': 'MultiLineString', 'coordinates': [
        [[126.92, 35.147], [126.94, 35.16]], [[126.94, 35.16], [126.91, 35.14]]]}, geometry
    before = phone.locator('#map').bounding_box()
    expand = phone.get_by_role('button', name='지도 크게 보기', exact=True)
    expand.click()
    dialog = phone.get_by_role('dialog', name='큰 배차 지도')
    expect(dialog).to_be_visible()
    assert dialog.locator('#map').bounding_box()['height'] > before['height']
    # 오른쪽 위 끝점의 핀도 확대·축소 단추에 덮이지 않아야 한다.
    last_unload = dialog.locator('.pin.visit-site-final')
    assert last_unload.evaluate("""el => {
        const r = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
    }"""), '전체 보기의 최종 하차 핀이 확대 단추에 가려졌습니다.'
    if folder := os.environ.get('DG_MAP_QA_SHOTS'):
        phone.screenshot(path=Path(folder) / '배차지도-전체.png')
    prev = dialog.get_by_role('button', name='이전 지점', exact=True)
    nxt = dialog.get_by_role('button', name='다음 지점', exact=True)
    expect(prev).to_be_disabled()
    nxt.click()
    expect(select).to_have_value('1')
    expect(dialog.locator('.pin[aria-current="step"]')).to_have_count(1)
    nxt.click()
    expect(select).to_have_value('2')
    expect(dialog).to_contain_text('가상로 2')
    expect(dialog).to_contain_text('좌표 없음')
    expect(dialog.locator('.pin[aria-current="step"]')).to_have_count(0)
    expect(dialog.get_by_role('button', name='선택 지점으로', exact=True)).to_be_disabled()
    select.select_option('5')
    expect(nxt).to_be_disabled()
    expect(dialog.locator('.pin[aria-current="step"]')).to_have_text('복귀')
    phone.context.grant_permissions(['geolocation'])
    phone.context.set_geolocation({'latitude': 35.17, 'longitude': 126.95})
    for _ in range(2):
        locate = dialog.get_by_role('button', name='내 위치로', exact=True)
        locate.click()
        expect(dialog.locator('.pin.me')).to_have_count(1)
        expect(locate).to_be_enabled()
        assert abs(phone.evaluate("mapChecks.liveMap.getCenter().lng") - 126.95) < 0.00001
    expect(dialog.locator('.pin.me')).to_have_count(1)
    dialog.get_by_role('button', name='선택 지점으로', exact=True).click()
    assert abs(phone.evaluate("mapChecks.liveMap.getCenter().lng") - 126.91) < 0.00001
    assert select.input_value() == '5'
    phone.evaluate("document.documentElement.classList.add('fs-xl', 'text-big')")
    for width, height in [(320, 568), (640, 320)]:
        phone.set_viewport_size({'width': width, 'height': height})
        for button in [prev, nxt, dialog.get_by_role('button', name='큰 지도 닫기')]:
            expect(button).to_be_in_viewport(ratio=1)
        assert dialog.evaluate("el => el.scrollWidth <= innerWidth && document.documentElement.scrollWidth <= innerWidth")
        if folder := os.environ.get('DG_MAP_QA_SHOTS'):
            phone.screenshot(path=Path(folder) / f'배차지도-{width}x{height}.png')
    phone.keyboard.press('Escape')
    expect(dialog).to_have_count(0)
    expect(expand).to_be_focused()
    expect(select).to_have_value('5')
    phone.evaluate("document.documentElement.classList.remove('fs-xl', 'text-big')")
    phone.set_viewport_size({'width': 360, 'height': 740})
    select.select_option('2')
    phone.get_by_role('button', name='수거지 열기', exact=True).click()
    expect(phone.get_by_role('heading', name='2번 · 가상로 2')).to_be_focused()


def check_other_maps(browser, site):
    ctx, phone = open_mobile(browser, site)
    try:
        phone.route('https://tiles.openfreemap.org/**', lambda request: request.abort())
        day = seed(phone)['today']
        unload = dict(label='시험 반입장', lat=35.16, lon=126.94, eta='10:00', minutes=10, volume_m3=2)
        a = stop(1, day, lat=35.15, lon=126.92, unload_after=unload)
        b = stop(2, day, lat=35.17, lon=126.93, unload_after={
            **unload, 'final': True, 'stop_count': 2, 'depot': {'lat': 35.145, 'lon': 126.918}})
        seed(phone, {'mapEnabled': True, 'daylist': daylist(day, [a, b]), 'events': [
            {'request_id': a['request_id'], 'kind': 'LOCATION_FIX', 'body': {'lat': 35.1495, 'lon': 126.9251}}]})
        route(phone, '#/map')
        select = phone.get_by_label('방문 지점 선택')
        expect(select.get_by_role('option')).to_have_count(5)
        assert '차고지 복귀' in select.locator('option').last.inner_text()
        expect(phone.locator('.pin')).to_have_count(5)
        phone.evaluate("import('./core.js').then(c => window.mapChecks = c)")
        phone.wait_for_function("() => !!mapChecks.liveMap?.getSource('visit-order')")
        coords = phone.evaluate("mapChecks.liveMap.getSource('visit-order').serialize().data.geometry.coordinates")
        assert len(coords) == 4 and coords[0][0] == [126.9251, 35.1495], coords
        # PC 수신 목록과 별도로 QR에서 연 지도는 QR 업무만 조회한다.
        route(phone, '#/map/dispatch')
        expect(phone.get_by_text('받은 배차 목록이 없습니다.', exact=True)).to_be_visible()
        expect(phone.locator('.pin')).to_have_count(0)
        seed(phone, {'mapEnabled': True, 'daylist': {**daylist(day, []), 'final_unload': b['unload_after']}})
        route(phone, '#/map')
        expect(select.get_by_role('option')).to_have_count(2)
        assert '최종 하차' in select.locator('option').first.inner_text()
        seed(phone, {'mode': 'SOLO', 'mapEnabled': True, 'requests': [b, a]})
        route(phone, '#/map/workflow-2')
        expect(select.get_by_role('option')).to_have_count(2)
        expect(select).to_have_value('1')
        assert '1번 수거지' in select.locator('option').first.inner_text()
        expect(phone.locator('.pin.focus')).to_have_count(1)
    finally:
        ctx.close()


def check_cached_map(phone, work):
    # 미리 받은 지도 양식은 오프라인에서도 사용하고, 잠그면 열린 큰 지도도 닫힌다.
    phone.evaluate("""async () => {
        const c = await import('./core.js'), m = await import('./map.js');
        c.st.mapEnabled = true;
        await c.commit();
        const cache = await caches.open(m.TILE_CACHE);
        await cache.put(m.MAP_HOST + 'styles/liberty', new Response(JSON.stringify({
            version: 8, sources: {}, layers: [{id:'saved-base',type:'background',paint:{'background-color':'#dfebdf'}}]
        }), {headers:{'Content-Type':'application/json'}}));
    }""")
    phone.evaluate("async x => (await import('./store.js')).putSecure('guestList', x)", work)
    route(phone, '#/map')
    expect(phone.locator('#map .pin')).to_have_count(2)
    phone.wait_for_function("() => !!mapChecks.liveMap?.getLayer('saved-base')", timeout=6500)
    phone.get_by_role('button', name='지도 크게 보기', exact=True).click()
    dialog = phone.get_by_role('dialog', name='큰 배차 지도')
    expect(dialog).to_be_visible()
    phone.evaluate("document.documentElement.classList.add('veil')")
    expect(dialog).to_be_hidden()
    phone.evaluate("document.documentElement.classList.remove('veil')")
    phone.evaluate("import('./core.js').then(c => c.lockNow())")
    expect(phone.get_by_placeholder('PIN', exact=True)).to_be_visible()
    expect(phone.locator('.visit-map-dialog')).to_have_count(0)
