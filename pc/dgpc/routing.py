"""수거 방문 순서 추천 (OR-Tools 차량 경로 + 시간창).

- 이동시간 행렬(설정 "이동시간 계산 방식"):
  · 직선거리 추정(기본): 직선거리 × 1.4 ÷ 시속 20km, 결과에 "직선거리 추정(도로 아님)"을 표시한다.
  · 로컬 OSRM: 이 PC 안 OSRM(http://127.0.0.1:포트)의 실제 도로 시간. 경로가 없다고 응답한 방향은 금지한다.
  · 카카오모빌리티: 다중 목적지 길찾기 API로 출발지 하나씩 행을 채운다(좌표만 보냄). 받은 시간은 이 PC에 저장하지 않고
    노선을 계산할 때마다 새로 묻는다. 시간 초과·한도·반경(10km) 밖·실패한 쌍은 그 쌍만 직선거리 추정으로
    채우고 화면에 "도로 시간: 카카오모빌리티 (일부 직선 추정 N쌍)"처럼 몇 쌍을 추정했는지 보인다.
- 최적화 엔진에는 좌표·작업시간·적재 추정치·시간창·우선순위만 넘긴다. 이름·연락처는 넘기지 않는다.
- 오늘 반드시 포함(must_today)은 빠질 수 없는 지점, 나머지는 우선순위가 높을수록 빠지기 어렵게(벌점) 한다.
- 가까운 접수라도 한 팀이 이동·작업·복귀를 시간 안에 끝낼 수 있을 때만 묶는다. 필수와 일반 접수는 나눠 계산한다.
- "먼저 방문"(오전 등)은 벌점이 아니라 시간창으로만 표현한다.
- 반입지 좌표가 있으면 적재량과 운영·근무시간에 맞춰 수거 중 여러 차례 하차할 수 있다. 차량별 횟수를 직접 제한할 수도 있다.
- 필수 방문, 전체 배정 건수, 이동 비용 순으로 비교한다. 긴급도·대기일·적재 선호는 동률을 가르는 비용이다.
- 직접 넘겨 준 팀 선호(crew_pref)는 이동 분에 벌점을 더한다. 자동 배정의 담당팀 제한(crew_required)은 별도 제약이다.
- 품목별 적재 기준(data/item_handling.json, PC·휴대폰 공용)으로 접수마다 부피·무게·작업 시간·취급 표시를 낸다.
  차량에 최대 적재 중량(kg)을 넣으면 무게도 제약으로 쓴다(반입지에서 부피·무게 모두 비움).
- "먼저·바닥" 품목(장롱·침대·대형 냉장고 등)은 적재함이 40% 넘게 찬 뒤 싣지 않도록 약한 벌점을 둔다(설정에서 끌 수 있음).
- 반입지 받는 시간·쉬는(점심) 시간 창을 설정하면 그 안에서 하차하고, 그 창 안에 쉬는 시간을 넣는다.
- 오늘 필수가 모두 들어가지 않으면 전체를 실패로 내지 않고, 넣지 못한 필수 건을 사유와 함께 따로 알린다.
- 결과는 추천안이다. 담당자가 순서를 바꾸고 확정한다.
"""
from __future__ import annotations

import json
from decimal import Decimal, ROUND_HALF_UP
from itertools import product
import math
import re
import time
from pathlib import Path

from ortools.constraint_solver import pywrapcp, routing_enums_pb2

from dgpc import external as X, geo, osrm
from dgpc.core import UserError
from dgpc.paths import resource_root

# 품목별 적재 기준(1단위당 부피 m³·무게 kg·작업 분·취급 표시): data/item_handling.json 을 PC·휴대폰이 함께 쓴다.
# 담당자가 실측한 규격은 부피와 무게를 각각 보정할 수 있다.
HANDLING = json.loads((resource_root() / "data" / "item_handling.json").read_text(encoding="utf8"))
TAG_LABEL = {k: v["label"] for k, v in HANDLING["tags"].items()}
DEFAULT_VOLUME = HANDLING["default"][0]
TAG_ORDER = ("EQUIP", "TWO", "BASE", "UPRIGHT", "DRAIN", "FRAGILE")


def handling_of(item: dict) -> dict:
    """품목 1단위의 적재 기준. 이름에 낱말이 들어 있고(규격 조건이 있으면 규격이나 이름에 그 말이 있으면) 처음 맞는 규칙."""
    name, spec = str(item.get("name") or ""), str(item.get("spec") or "")
    for key, sk, m3, kg, mins, tags in HANDLING["rules"]:
        if key in name and (not sk or sk in spec or sk in name):
            return {"m3": m3, "kg": kg, "min": mins, "tags": list(tags), "rule": key + (f" | {sk}" if sk else "")}
    m3, kg, mins, tags = HANDLING["default"]
    return {"m3": m3, "kg": kg, "min": mins, "tags": list(tags), "rule": ""}


def _qty(item: dict) -> int:
    q = item.get("qty")
    if q is None or q == "":
        return 1
    try:
        return max(0, int(q))
    except (TypeError, ValueError):
        return 1


def _unit_load(item, overrides, field):
    return (overrides or {}).get(item.get("fee_rate_id")) or handling_of(item)[field]


def _volume(item, overrides):
    return Decimal(str(_unit_load(item, overrides, "m3"))) * _qty(item)


def volume_of(item: dict, overrides: dict | None = None) -> float:
    """한 단위의 기준 또는 보정 부피 × 해당 규격의 수량(m³)."""
    return float(_volume(item, overrides))


GRAMS_PER_KG = 1000
MILLILITRES_PER_M3 = 1_000_000


def weight_of(item: dict, overrides: dict | None = None) -> float:
    """한 단위의 기준 또는 보정 무게 × 해당 규격의 수량(kg)."""
    return round(_unit_load(item, overrides, "kg") * _qty(item), 3)


def _item_load(items, volume_overrides, weight_overrides):
    volume, grams = Decimal(0), 0
    for item in items:
        volume += _volume(item, volume_overrides)
        grams += round(weight_of(item, weight_overrides) * GRAMS_PER_KG)
    # 이전 보정값은 1mL보다 미세할 수 있다. 접수 안에서 모두 합친 뒤 적재 제약 단위로 올린다.
    return math.ceil(volume * MILLILITRES_PER_M3), grams / GRAMS_PER_KG


def _display_volume(volume):
    return float(volume.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))


def load_totals(items, volume_overrides=None, weight_overrides=None, *, with_units=False):
    """배차 화면의 접수 합계. 순서 변경 시에는 mL를 더하고 회차 전체를 표시할 때 반올림한다."""
    volume_ml, kg = _item_load(items, volume_overrides, weight_overrides)
    totals = {"m3": _display_volume(Decimal(volume_ml) / MILLILITRES_PER_M3), "kg": kg}
    if with_units:
        totals["volume_ml"] = volume_ml
    return totals


def _load_text(amount):
    return f"{amount:,.6f}".rstrip("0").rstrip(".")


def tags_of(items: list[dict]) -> list[str]:
    """여러 품목의 취급 표시(중복 없이, 정해진 순서)."""
    got = {t for i in items if _qty(i) for t in handling_of(i)["tags"]}
    if "EQUIP" in got:
        got.discard("TWO")
    return [t for t in TAG_ORDER if t in got]


def work_min(items: list[dict], base: int = 5, per_item: int = 3) -> int:
    """한 접수의 현장 작업 시간(분): 지점 기본 + 품목별 기준 분(품목당 설정값 3분 기준으로 비례)."""
    units = sum(handling_of(i)["min"] * _qty(i) for i in items)
    return int(base + round(units * per_item / 3))


SAME_PLACE_KM = 0.025  # 25m 안의 접수는 한 번에 방문(접수·수수료·완료는 건별 유지)
SAME_PLACE_TRAVEL_MIN = 1  # 1분을 넘는 도로 우회는 독립 방문으로 계산한다.


def _pickup_location(request) -> tuple[str, str, bool] | None:
    """비교할 주소·상세 위치와 수거장 식별 여부. 단지 출입구만 알면 묶을 수 없다."""
    address = ' '.join((request.get('address') or '').split()).casefold()
    spot = ' '.join((request.get('spot_note') or '').split()).casefold()
    facility = re.search(r'수거장|집하장|분리수거|배출장|경비실|관리사무소', spot)
    building = re.search(r'\d+\s*동(?:\s|$)', address)
    landmark = re.search(r'(?:놀이터|경로당|관리사무소|\d+\s*번\s*출입구|단지\s*(?:정문|후문))\s*(?:앞|옆|뒤|입구)?$', spot)
    named_spot = landmark or (facility and (building or re.search(r'\d+\s*(?:동|호|번)|단지|중앙|정문|후문|동문|서문|남문|북문|관리사무소', spot)))
    # 특정 공동 수거장을 명시한 경우에만 세대 번호를 제외하고 비교한다.
    if named_spot:
        address = re.sub(r'(?<=동)\s*제?\d+호$|\s+제?\d+호$', '', address)
        if re.search(r'단지\s*(?:공[동용]|중앙|정문|후문)|\d+\s*동', spot):
            address = re.sub(r'\s+제?\d+동$', '', address)
    shared_entrance = request.get('geo_source') == 'ADDR' or bool(re.search(r'아파트|단지|공동주택|맨션|\d+동(?:\s|$)', address))
    if shared_entrance and not named_spot:
        return None
    return address, spot, bool(address and named_spot)


NO_LOCATION_REASON = "배출 위치 좌표가 없음 (위치 지정 필요)"
BAD_LOCATION_REASON = "배출 위치 좌표가 불완전함 — 위도·경도 한쪽이 없거나 범위 밖 (위치 확인 필요)"


def _located(request) -> bool:
    """배차 계산에 쓸 수 있는 위치인지: 위도·경도가 둘 다 있고 범위 안."""
    return geo.valid_point(request.get("lat"), request.get("lon"))


def _no_location(request) -> bool:
    """위치를 아직 지정하지 않은 정상 접수(두 좌표가 모두 없음)."""
    return request.get("lat") is None and request.get("lon") is None


def hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def to_min(s: str | None, default: int) -> int:
    if not s:
        return default
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def haversine_km(a, b) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    d = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(d))


def _estimate_min(a, b) -> int:
    return int(math.ceil(haversine_km(a, b) * 1.4 / 20 * 60))


def estimate_matrix(points) -> list[list[int]]:
    return [[0 if i == j else _estimate_min(a, b) for j, b in enumerate(points)] for i, a in enumerate(points)]


def _osrm_matrix(points, url, counts, pairs, *, managed=False):
    original = [tuple(p) for p in points]
    points = list(counts) if managed else original
    size = len(points)
    if size <= 1 or not url:
        return estimate_matrix(original), 0, 0, None, None
    # 한 블록에 출발·도착 좌표를 모두 보내야 하므로 서로 다른 두 블록의 합도 한도 이하여야 한다.
    width = osrm.MAX_PACK_TABLE_POINTS // 2 if managed and size > osrm.MAX_PACK_TABLE_POINTS else size
    blocks = [range(i, min(i + width, size)) for i in range(0, size, width)]
    weights = [counts[p] if managed else 1 for p in points]
    unresolved = -1  # 도로에서 확정한 0분·연결 불가(None)와 구분한다.
    matrix = [[unresolved] * size for _ in points]
    for i, row in enumerate(matrix):
        row[i] = 0
    deadline = time.monotonic() + osrm.TABLE_TIMEOUT
    road, unreachable, calls = 0, 0, 0
    status, skipped = None, set()
    for source_block, destination_block in product(blocks, repeat=2):
        while True:
            sources = [i for i in source_block if i not in skipped]
            destinations = [i for i in destination_block if i not in skipped]
            indices = list(dict.fromkeys([*sources, *destinations]))
            if not sources or not destinations or len(indices) < 2:
                break
            timeout = deadline - time.monotonic() if managed else osrm.TABLE_TIMEOUT
            if timeout <= 0 or calls >= osrm.MAX_PACK_TABLE_CALLS:
                status = 'TABLE_BUDGET'
                break
            local = {i: n for n, i in enumerate(indices)}
            data, code = osrm.table(url, [points[i] for i in indices], [local[i] for i in sources],
                                    [local[j] for j in destinations], timeout=timeout)
            calls += 1
            if code == osrm.TOLL_EXCLUSION_UNAVAILABLE:
                status = code
                break
            # 실패 사유는 이후 성공/연결없음 응답으로 덮지 않는다.
            if isinstance(code, str) and (status is None or (status in ('Ok', 'NoTable') and code != 'Ok')):
                status = code
            if managed and code == 'NoSegment':
                index = osrm.missing_segment_index(data, len(indices))
                if index is not None:
                    skipped.add(indices[index])
                    continue
            durations = data.get('durations')
            if code == 'NoTable':
                # 응답으로 연결 없음이 확인된 방향은 추정하지 않는다.
                durations = [[None] * len(destinations) for _ in sources]
            elif (code != 'Ok' or not isinstance(durations, list) or len(durations) != len(sources)
                    or any(not isinstance(row, list) or len(row) != len(destinations) for row in durations)):
                break
            for i, row in zip(sources, durations):
                for j, seconds in zip(destinations, row):
                    if points[i] == points[j]:
                        matrix[i][j] = 0
                        continue
                    if seconds is None:
                        matrix[i][j] = None
                        unreachable += weights[i] * weights[j]
                    elif type(seconds) in (float, int) and 0 <= seconds < 10**9:
                        matrix[i][j] = math.ceil(seconds / 60)
                        road += weights[i] * weights[j]
            break
        if status in ('TABLE_BUDGET', osrm.TOLL_EXCLUSION_UNAVAILABLE):
            break
    if len(original) != size:
        lookup = {p: i for i, p in enumerate(points)}
        slots = [lookup[p] for p in original]
        matrix = [[matrix[i][j] for j in slots] for i in slots]
    estimate_mask = None
    if road + unreachable < pairs:
        original_size = len(original)
        if road or unreachable:
            estimate_mask = bytearray((original_size**2 + 7) // 8)
        for i, row in enumerate(matrix):
            for j, minutes in enumerate(row):
                if minutes == unresolved:
                    row[j] = _estimate_min(original[i], original[j])
                    if estimate_mask is not None and original[i] != original[j]:
                        index = i * original_size + j
                        estimate_mask[index // 8] |= 1 << (index % 8)
    return matrix, road, unreachable, status, estimate_mask


def matrix(points: list[tuple[float, float]], osrm_url: str = '') -> tuple[list[list[int | None]], str]:
    """분 단위 이동시간 행렬과 기존 호출자가 쓰는 출처."""
    mat, source, _ = build_matrix(points, osrm_url)
    return mat, source


def _lonlat(point):
    return (isinstance(point, list) and len(point) == 2 and all(type(v) in (int, float) for v in point)
            and -180 <= point[0] <= 180 and -90 <= point[1] <= 90)


def route_points(points):
    """브라우저가 이미 표시하는 WGS84 지점. 서버 주소나 임의 URL은 받지 않는다."""
    if not isinstance(points, list) or not 2 <= len(points) <= 500 or not all(_lonlat(p) for p in points):
        raise UserError('도로 경로에 사용할 지도 좌표는 2~500개여야 합니다.')
    return [(lat, lon) for lon, lat in points]


def road_path(points, url, *, include_times=False):
    """방문 순서 그대로 그릴 도로 형상과 km. 노선 확정 검토에는 같은 응답의 구간 시간도 쓴다."""
    coords = osrm.coordinate_path(points)
    radiuses = ';'.join(['200'] * len(points))
    path = f'/route/v1/driving/{coords}'
    query = f'overview=simplified&geometries=geojson&steps=false&radiuses={radiuses}'
    data, code = osrm.fetch_road(url, path, query, timeout=4)
    routes = data.get('routes')
    if code == 'Ok' and isinstance(routes, list) and routes and isinstance(routes[0], dict):
        route = routes[0]
        distance, geometry = route.get('distance'), route.get('geometry')
        if isinstance(geometry, dict) and geometry.get('type') == 'LineString' and type(distance) in (int, float) and 0 <= distance < 10**9:
            line = geometry.get('coordinates')
            if isinstance(line, list) and 2 <= len(line) <= 100_000 and all(_lonlat(p) for p in line):
                path = {'source': 'OSRM', 'toll_excluded': True, 'distance_km': round(distance / 1000, 2),
                        'geometry': {'type': 'LineString', 'coordinates': line}}
                if include_times:
                    legs = route.get('legs')
                    valid = (isinstance(legs, list) and len(legs) == len(points) - 1 and
                             all(isinstance(leg, dict) and type(leg.get('duration')) in (int, float)
                                 and 0 <= leg['duration'] < 10**9 for leg in legs))
                    path['leg_minutes'] = [math.ceil(leg['duration'] / 60) for leg in legs] if valid else None
                return path
    reasons = ('NoRoute', 'NoSegment', 'TooBig', osrm.TOLL_EXCLUSION_UNAVAILABLE)
    return {'source': 'ESTIMATE', 'reason': code if code in reasons else 'UNAVAILABLE'}


def check_road_schedule(route, requests, legs, shift_start, shift_end, unload_hours):
    """방문 순서를 유지해 경유 경로의 이동 분으로 시간을 다시 계산하고 첫 위반을 돌려준다."""
    if legs is None:
        return '최종 도로 경로의 구간별 이동시간을 확인할 수 없습니다. 노선을 다시 계산하세요.'
    start = to_min(route['start'], 0)
    lunch = route.get('lunch') or {}
    rest_start = to_min(lunch.get('start'), 0)
    rest_end = rest_start + lunch.get('minutes', 0)
    opening, closing = unload_hours or (0, 24 * 60)
    travel = iter(legs)

    def arrive(clock):
        minutes = next(travel)
        # 운행은 휴식 전후로 나눌 수 있다. 대기 중에 쉰 시간은 다시 더하지 않는다.
        if clock < rest_end and clock + minutes > rest_start:
            minutes += rest_end - max(clock, rest_start)
        return clock + minutes

    def visit(clock, entry, duration, earliest):
        at = max(arrive(clock), earliest)
        # 현장 작업과 하차는 휴식 구간과 겹치지 않게 한 번에 마친다.
        if at < rest_end and at + duration > rest_start:
            at = rest_end
        entry['eta'] = hhmm(at)
        return at + duration

    clock, issue = start, None
    for number, stop in enumerate(route['stops'], 1):
        request = requests[stop['request_id']]
        clock = visit(clock, stop, stop['service_min'], to_min(request.get('appt_start'), 0))
        if not issue and request.get('appt_end') and clock > to_min(request['appt_end'], 0):
            issue = f"{number}번 수거 작업이 약속 시간({request['appt_end']})을 넘겨 {hhmm(clock)}에 끝납니다."
        if site := stop.get('unload_after'):
            clock = visit(clock, site, site['minutes'], opening)
            if not issue and clock > closing:
                issue = f"{number}번 뒤 하차가 반입 마감({hhmm(closing)})을 넘겨 {hhmm(clock)}에 끝납니다."
    if final := route.get('final_unload'):
        clock = visit(clock, final, final['minutes'], opening)
        if not issue and clock > closing:
            issue = f"최종 하차가 반입 마감({hhmm(closing)})을 넘겨 {hhmm(clock)}에 끝납니다."
    clock = arrive(clock)
    route.update(end=hhmm(clock), drive_min=sum(legs), duration_min=clock - start)
    route.pop('estimated_legs', None)
    if not issue and clock > shift_end:
        issue = f"근무 종료({hhmm(shift_end)})를 넘겨 {hhmm(clock)}에 도착합니다."
    if issue and start > shift_start:
        # 행렬 해가 대기 시간을 출발 전에 두었다면 허용된 가장 이른 출발로 한 번 더 확인한다.
        # 현장 재계산 때는 담당자가 지정한 재출발 시각이 이미 shift_start에 반영되어 있다.
        route['start'] = hhmm(shift_start)
        return check_road_schedule(route, requests, legs, shift_start, shift_end, unload_hours)
    return f'최종 도로 경로에서 {issue} 시간이나 순서를 조정해 다시 계산하세요.' if issue else None


# ------------------------------------------------------------------ 카카오모빌리티 이동시간 (보관 없음 + 쌍별 직선 추정 대체)
def _ck(p) -> str:
    return f"{p[0]:.5f},{p[1]:.5f}"


def kakao_matrix(points: list[tuple[float, float]], key: str, *, max_calls: int = 300,
                 deadline_s: float = 30.0, min_interval_s: float = 0.05, timeout_s: float = 5.0) -> tuple[list[list[int]], dict]:
    """N×N 분 단위 행렬. 출발지마다 다중 목적지 API(30곳씩, 반경 10km 안)로 한 행씩 채우고, 반경 밖은 1:1 길찾기로 묻는다.
    받은 시간은 이 계산 안에서만 쓰고 어디에도 저장하지 않는다(다음 계산은 다시 묻는다). 같은 좌표(소수 5자리)는 한 번만 묻는다.
    호출 수·전체 시간 한도를 넘거나 인증 실패·연결 실패가 나면 더 묻지 않고, 못 구한 쌍은 직선거리 추정으로 채운다.
    돌려주는 info: api_calls, road_pairs, fallback_pairs, error"""
    uniq: list[str] = []
    pos: dict[str, tuple[float, float]] = {}
    for p in points:
        k = _ck(p)
        if k not in pos:
            pos[k] = (round(p[0], 5), round(p[1], 5))
            uniq.append(k)
    need = [(a, b) for a in uniq for b in uniq if a != b]
    secs: dict[tuple[str, str], int] = {}
    info = {"api_calls": 0, "road_pairs": 0, "fallback_pairs": 0, "error": ""}
    t0, last, stop = time.monotonic(), 0.0, False

    def call(fn, *args):
        nonlocal last, stop
        if stop:
            return None
        if info["api_calls"] >= max_calls or time.monotonic() - t0 > deadline_s:
            stop = True
            info["error"] = info["error"] or "호출 한도·시간 한도에 닿아 나머지는 직선거리로 추정"
            return None
        # 초당 호출 수 제한. Windows의 sleep은 타이머 해상도 때문에 조금 일찍 깰 수 있어 간격이 찰 때까지 다시 잔다.
        while (wait := min_interval_s - (time.monotonic() - last)) > 0:
            time.sleep(wait)
        last = time.monotonic()
        info["api_calls"] += 1
        try:
            return fn(*args, timeout=timeout_s)
        except X.ExternalError as e:
            info["error"] = str(e)
            if e.code in ("AUTH", "NETWORK", "TIMEOUT", "HTTP_429") or e.code.startswith("HTTP_5"):
                stop = True  # 같은 실패가 반복될 것이므로 더 묻지 않는다
            return None

    for a in uniq:
        if stop:
            break
        todo = [b for b in uniq if b != a and (a, b) not in secs]
        near = [b for b in todo if haversine_km(pos[a], pos[b]) * 1000 <= X.KAKAO_RADIUS_M * 0.98]
        far = [b for b in todo if b not in near]
        for i in range(0, len(near), X.KAKAO_MAX_DEST):
            chunk = near[i:i + X.KAKAO_MAX_DEST]
            idx = {str(n): b for n, b in enumerate(chunk)}
            got = call(X.kakao_destinations, key, pos[a], [(n, *pos[b]) for n, b in idx.items()])
            for n, sec in (got or {}).items():
                if n in idx:
                    secs[(a, idx[n])] = sec
        for b in far:
            sec = call(X.kakao_direction, key, pos[a], pos[b])
            if sec is not None:
                secs[(a, b)] = sec
    info["road_pairs"] = sum(1 for p in need if p in secs)
    info["fallback_pairs"] = len(need) - info["road_pairs"]
    mat = []
    for i, pa in enumerate(points):
        row = []
        for j, pb in enumerate(points):
            ka, kb = _ck(pa), _ck(pb)
            if i == j or ka == kb:
                row.append(0)
            elif (ka, kb) in secs:
                row.append(int(math.ceil(secs[(ka, kb)] / 60)))
            else:
                row.append(_estimate_min(pa, pb))
        mat.append(row)
    return mat, info


METHODS = {"ESTIMATE": "직선거리 추정", "OSRM": "로컬 OSRM", "KAKAO": "카카오모빌리티 API"}
OSRM_STATUS = {
    'STARTING': '동봉 도로 자료 준비 중',
    'MISSING': '연결 주소와 동봉 도로 자료 없음',
    'INVALID_PACK': '동봉 도로 자료 또는 실행 파일 확인 필요',
    'FAILED': '동봉 OSRM을 시작하지 못함',
    'TABLE_BUDGET': '동봉 OSRM 분할 조회 한도에 도달함',
    'TooBig': '로컬 OSRM 한 번에 조회할 수 있는 지점 수 초과',
    'NoSegment': '도로 자료 범위 또는 도로와의 거리 확인 필요',
    'NoTable': '지점 사이에 도로 연결 없음',
    'Ok': '도로에서 이동시간을 구하지 못한 지점 쌍이 있음',
    osrm.TOLL_EXCLUSION_UNAVAILABLE: '로컬 OSRM이 유료도로 제외를 지원하지 않음',
}


def build_matrix(points, osrm_url: str = "", method: str | None = None, kakao_key: str = "", osrm_status: str = '') -> tuple[list[list[int | None]], str, dict]:
    """(분 단위 이동시간, 출처, 정보)를 반환한다. None인 칸은 그 방향의 도로 연결 없음이다."""
    m = method or ("OSRM" if osrm_url else "ESTIMATE")
    if m == "KAKAO" and kakao_key:
        mat, info = kakao_matrix(points, kakao_key)
        if info["road_pairs"] == 0 and info["fallback_pairs"] > 0:
            return mat, "ESTIMATE", {**info, "requested": "KAKAO"}
        return mat, "KAKAO", info
    counts = {}
    for p in points:
        counts[tuple(p)] = counts.get(tuple(p), 0) + 1
    pairs = len(points)**2 - sum(n*n for n in counts.values())
    if m == "OSRM":
        mat, road, unreachable, code, estimate_mask = _osrm_matrix(
            points, osrm_url, counts, pairs, managed=osrm_status == 'READY')
        status = code if isinstance(code, str) and code in OSRM_STATUS else osrm_status
        info = {
            'requested': 'OSRM', 'road_pairs': road, 'unreachable_pairs': unreachable,
            'fallback_pairs': pairs - road - unreachable, 'status': status,
        }
        if estimate_mask is not None:
            # 계산에서 사용한 방향만 표시하는 내부 자료. API의 matrix_info에서는 제외한다.
            info['_osrm_estimate_mask'] = estimate_mask
        return mat, 'OSRM' if road or unreachable else 'ESTIMATE', info
    info = {'road_pairs': 0, 'fallback_pairs': pairs}
    if m == "KAKAO":
        info.update(requested='KAKAO', error='카카오모빌리티 REST 키가 없음')
    return estimate_matrix(points), 'ESTIMATE', info


def matrix_note(source: str | None, info: dict | None) -> str:
    info = info or {}
    n = info.get("fallback_pairs") or 0
    if source == "KAKAO":
        return "도로 시간: 카카오모빌리티 · 유료도로 제외" + (f" (일부 직선 추정 {n}쌍)" if n else "")
    if source == "OSRM":
        road_note = '(로컬 OSRM, 유료도로 제외)'
        fallback_note = ''
        if n:
            fallback_note = f" · 직선 대체 {n}쌍"
            status = info.get('status')
            if status not in ('Ok', 'NoTable') and (reason := OSRM_STATUS.get(status)):
                fallback_note += f" · {reason}"
        if blocked := info.get('unreachable_pairs'):
            if info.get('road_pairs'):
                label = '도로·직선 혼합' if n else '도로 이동시간'
            else:
                label = '도로 이동시간 없음' if n else '이동 가능한 도로 연결 없음'
            return f"{label}{road_note} · 도로 연결 불가 {blocked}쌍(방향별)" + fallback_note
        return f"도로·직선 혼합{road_note}{fallback_note}" if n else f"전체 실제 도로 이동시간{road_note}"
    if info.get("requested") == "KAKAO":
        return "직선거리 추정(도로 아님) — 카카오모빌리티로 구하지 못함" + (f": {info['error']}" if info.get("error") else "")
    if info.get("requested") == "OSRM":
        reason = OSRM_STATUS.get(info.get('status'), '로컬 OSRM에서 이동시간을 구하지 못함')
        return f"전체 직선거리 추정(도로 아님) · 직선 대체 {n}쌍 · {reason}"
    return f"전체 직선거리 추정(도로 아님) · 추정 {n}쌍"


def day_summary(info: dict, crews: list[dict], use_unload: bool, max_unloads: int | str, brk, use_kg: bool) -> dict:
    """하루 물량 점검: 고른 접수의 적재·무게·작업시간 합과 고른 팀이 하루에 감당할 수 있는 양(하차 횟수 포함)."""
    automatic = use_unload and max_unloads == "auto"
    trips = 1 + (max_unloads if use_unload and not automatic else 0)
    m3 = sum((Decimal(str(x["m3"])) for x in info.values()), Decimal(0))
    kg = round(math.fsum(x["kg"] for x in info.values()), 3)
    work = sum(x["svc"] for x in info.values())
    cap_m3 = sum((Decimal(str(c.get("capacity_m3", 8))) for c in crews), Decimal(0)) * trips
    weight_limits = [float(c.get("capacity_kg") or 0) for c in crews]
    cap_kg = round(math.fsum(weight_limits) * trips, 3) if use_kg and all(weight_limits) else 0
    shift = sum(max(0, to_min(c.get("shift_end"), 1020) - to_min(c.get("shift_start"), 540) - (brk[2] if brk else 0)) for c in crews)
    count = {t: sum(1 for x in info.values() if t in x["tags"]) for t in TAG_ORDER}
    warn = []
    if not automatic and m3 > cap_m3:
        warn.append(f"적재 추정 합계 {_load_text(m3)}m³가 고른 팀이 하루에 실을 수 있는 양({_load_text(cap_m3)}m³{', 하차 포함' if use_unload else ''})보다 많습니다.")
    if not automatic and cap_kg and kg > cap_kg:
        warn.append(f"무게 추정 합계 {_load_text(kg)}kg가 고른 팀의 하루 최대 적재 중량({_load_text(cap_kg)}kg)보다 많습니다.")
    if work > shift * 0.7:
        warn.append(f"현장 작업만 약 {work}분으로 근무시간 합({shift}분)의 70%를 넘어 이동시간이 모자랄 수 있습니다.")
    if count["EQUIP"]:
        warn.append(f"4인·장비가 필요한 품목이 있는 곳 {count['EQUIP']}곳: 그 팀의 인원·운반 장비를 확인하세요.")
    return {"requests": len(info), "m3": _display_volume(m3), "kg": kg, "work_min": int(work), "cap_m3": _display_volume(cap_m3),
            "cap_kg": cap_kg, "shift_min": int(shift), "trips_per_crew": trips, "auto_unloads": automatic,
            "tags": {k: v for k, v in count.items() if v}, "warnings": warn}


COST = 10            # 하차 시간과 적재 벌점 비교 단위
BASE_FIRST_SHARE = 0.4  # "먼저·바닥" 품목을 실으러 갈 때 적재함이 40% 넘으면 동률 비용을 더한다.


def _break_window(lunch: dict | None):
    """점심(쉬는) 시간: start~end 사이 어딘가에 minutes 분. 설정이 없거나 잘못되면 None."""
    if not lunch or not lunch.get("start") or not lunch.get("end"):
        return None
    lo, hi, d = to_min(lunch["start"], 0), to_min(lunch["end"], 0), int(lunch.get("minutes") or 0)
    if d <= 0 or hi - lo < d:
        return None
    return lo, hi, d


MAX_TIME_LIMIT_S = 60  # 노선 계산 한 번의 최대 시간(초). 요청 스레드·CPU를 오래 붙잡지 않게


def clamp_time_limit(v, default: int = 5) -> int:
    """화면·API에서 온 계산 시간(초)을 1~MAX_TIME_LIMIT_S 정수로. 숫자가 아니면 기본값."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(1, min(MAX_TIME_LIMIT_S, n))


def plan(requests: list[dict], crews: list[dict], depot: dict, *, osrm_url: str = "", service_base: int = 5,
         service_per_item: int = 3, time_limit_s: int = 5, today: str = "", volume_overrides: dict | None = None,
         weight_overrides: dict | None = None,
         unload_site: dict | None = None, unload_min: int = 20, max_unloads: int | str = "auto", end_site: dict | None = None,
         crew_pref: dict | None = None, pref_penalty: int = 30, travel_method: str | None = None, kakao_key: str = "",
         unload_hours: dict | None = None, lunch: dict | None = None,
         base_first: bool = True, crew_depots: dict | None = None, crew_required: dict[str, str | None] | None = None,
         fixed_plan: dict | None = None, osrm_status: str = '', final_unload_return: bool = False,
         live_state: dict | None = None) -> dict:
    """requests: id, lat, lon, items, appt_start/end, must_today, urgent, priority, waiting_days
    crews: id, name, capacity_m3, capacity_kg(0·없음 = 무게 안 따짐), shift_start, shift_end
    crew_pref: {request_id: 선호 팀 id} (행정동 기본 담당 팀, 약한 선호)
    crew_required: {request_id: 담당 팀 id}, 등록 동의 담당팀 미연결은 None (자동 추천에서 미배정)
    unload_hours: {"start","end"} 반입지가 받는 시간 / lunch: {"start","end","minutes"} 그 사이에 쉬는 시간
    final_unload_return: 종료지 대신 반입지에서 최종 하차한 뒤 팀별 차고지로 복귀
    live_state: 검증된 팀별 현재 위치 및 적재량. 확정 배정의 남은 방문을 고정 순서로 계산할 때 사용."""
    live_state = live_state or {}
    fixed_crews = {}
    excluded = []
    required_crew = crew_required or {}
    if fixed_plan is not None:
        by_id = {r['id']: r for r in requests}
        crew_ids = {c['id'] for c in crews}
        if not isinstance(fixed_plan, dict) or not fixed_plan:
            raise UserError('순서 재계산에 사용할 팀과 접수를 확인하세요.')
        for cid, ids in fixed_plan.items():
            if cid not in crew_ids or not isinstance(ids, list):
                raise UserError('선택한 수거팀과 접수 순서를 확인하세요.')
            for rid in ids:
                if not isinstance(rid, str) or rid not in by_id or rid in fixed_crews:
                    raise UserError('없는 접수 또는 중복 접수가 포함되어 있습니다. 목록을 다시 확인하세요.')
                if not _located(by_id[rid]):
                    raise UserError('위치 없는 접수는 먼저 배출 위치를 지정하세요.' if _no_location(by_id[rid])
                                    else '배출 위치 좌표가 불완전한 접수가 있습니다. 접수 상세에서 위치를 다시 지정하세요.')
                if required_crew.get(rid) not in (None, cid):
                    raise UserError('이 동의 고정 담당 수거팀으로 배정하세요.')
                fixed_crews[rid] = cid
        if not fixed_crews and not live_state:
            raise UserError('재계산할 접수를 하나 이상 배정하세요.')
        excluded = [{'request_id': r['id'], 'reason': '담당자가 이번 추천안에서 제외', 'must_today': bool(r.get('must_today'))} for r in requests if r['id'] not in fixed_crews]
        requests = [r for r in requests if r['id'] in fixed_crews]
    # 위치가 없거나(둘 다 없음) 불완전한(한쪽만 있음·범위 밖) 접수는 그 건만 미배정으로 남기고 나머지는 끝까지 계산한다
    unassigned = excluded + [{"request_id": r["id"], "reason": NO_LOCATION_REASON if _no_location(r) else BAD_LOCATION_REASON,
                              **({"must_today": True} if r.get("must_today") else {})} for r in requests if not _located(r)]
    selected = {c['id'] for c in crews}
    unavailable = {}
    for r in requests:
        rid = r['id']
        if rid not in required_crew:
            continue
        team = required_crew[rid]
        if team is None and fixed_plan is None:
            unavailable[rid] = '이 동에 담당 수거팀이 연결되어 있지 않습니다. 행정동 설정에서 담당팀을 지정하세요.'
        elif team is not None and team not in selected:
            unavailable[rid] = '이 동의 담당 수거팀이 선택되지 않았거나 사용 중지 상태입니다.'
    unassigned.extend({'request_id': r['id'], 'reason': unavailable[r['id']],
                       **({'must_today': True} if r.get('must_today') else {})} for r in requests if r['id'] in unavailable and _located(r))
    reqs = [r for r in requests if _located(r) and r['id'] not in unavailable]
    depots = {c['id']: dict((crew_depots or {}).get(c['id']) or depot) for c in crews}
    if not crews:
        return {"routes": [], "unassigned": unassigned + [{"request_id": r["id"], "reason": "선택한 팀이 없음"} for r in reqs],
                "matrix_source": None}
    if not reqs and not live_state:
        return {"routes": [{"crew_id": c["id"], "crew_name": c["name"], "stops": [], "end": None, "depot": depots[c['id']]} for c in crews],
                "unassigned": unassigned, "matrix_source": None}
    starts = [to_min(c.get("shift_start"), 540) for c in crews]
    ends = [to_min(c.get("shift_end"), 1020) for c in crews]
    info = {}  # request_id → 부피·무게·작업분·취급 표시 (하루 물량 점검은 위치 없는 건까지 셈)
    for r in requests:
        its = r.get("items", [])
        volume_ml, kg = _item_load(its, volume_overrides, weight_overrides)
        info[r["id"]] = {"m3": Decimal(volume_ml) / MILLILITRES_PER_M3, "kg": kg,
                         "svc": work_min(its, service_base, service_per_item) + r.get("extra_work_min", 0), "tags": tags_of(its)}
    # 정수 제약에서 각 지점의 소수 부분이 사라지지 않게 한다. 부피는 필요한 자리만 사용해
    # 기존 0.01m³ 적재 비용을 유지한다. 1mL보다 미세한 값은 수요를 올림, 용량을 내림한다.
    volume_caps = [Decimal(str(c.get('capacity_m3', 8))) for c in crews]
    initial_volumes = [Decimal(str(live_state.get(c['id'], {}).get('volume_m3', 0))) for c in crews]
    volumes = [x['m3'] for x in info.values()]
    places = max(-v.normalize().as_tuple().exponent for v in (*volumes, *volume_caps, *initial_volumes))
    scale = 10 ** min(6, max(2, places))
    caps = [int(v * scale) for v in volume_caps]
    loaded_m3 = [math.ceil(v * scale) for v in initial_volumes]
    kg_caps = [float(c.get("capacity_kg") or 0) for c in crews]
    use_kg = any(kg_caps)
    loaded_grams = [round(live_state.get(c['id'], {}).get('weight_kg', 0) * GRAMS_PER_KG) for c in crews]
    # 중량 한도가 없는 차에는 현재 적재품과 이번 계산의 전체 물량이 들어가는 상한을 준다.
    total_grams = sum(round(x['kg'] * GRAMS_PER_KG) for x in info.values())
    unrestricted_weight = max(loaded_grams) + total_grams
    kcaps = [int(Decimal(str(limit)) * GRAMS_PER_KG) if limit else unrestricted_weight for limit in kg_caps]
    vehicle_limits = {c['id']: (cap, kg) for c, cap, kg in zip(crews, caps, kcaps)}
    common_limits = (min(caps), min(kcaps) if all(kg_caps) else unrestricted_weight)
    by_crew = {c['id']: c for c in crews}
    visits = []
    for r in reqs:
        lo, hi = to_min(r.get("appt_start"), min(starts)), to_min(r.get("appt_end"), max(ends))
        x = info[r["id"]]
        required = fixed_crews.get(r['id']) if fixed_plan is not None else required_crew.get(r['id'])
        point = (r["lat"], r["lon"])
        visits.append({"point": point, "last_point": point, "inside_min": 0, "pickup": _pickup_location(r), "required": required, "members": [(r, x["svc"])], "lo": lo, "hi": hi,
                       "service": x["svc"], "volume": math.ceil(x["m3"] * scale), "grams": round(x["kg"] * GRAMS_PER_KG),
                       "must": bool(r.get("must_today")), "base": "BASE" in x["tags"]})
    invalid_ids = {v['members'][0][0]['id'] for v in visits if v['hi'] - v['lo'] < v['service']}
    if invalid_ids:
        unassigned += [{'request_id': r['id'], 'reason': '방문 약속 시간보다 작업 시간이 깁니다. 시간을 조정하세요.', 'must_today': bool(r.get('must_today'))} for r in reqs if r['id'] in invalid_ids]
        if fixed_plan is not None:
            return {'routes': [], 'infeasible': True, 'matrix_source': None, 'unassigned': unassigned}
        visits = [v for v in visits if v['members'][0][0]['id'] not in invalid_ids]
        reqs = [r for r in reqs if r['id'] not in invalid_ids]
        if not visits:
            return {'routes': [], 'matrix_source': None, 'unassigned': unassigned}

    has_unload_site = bool(unload_site and unload_site.get("lat") is not None and unload_site.get("lon") is not None)
    use_end = bool(end_site and end_site.get("lat") is not None and end_site.get("lon") is not None)
    auto_unloads = max_unloads == "auto"
    use_unload = has_unload_site and (auto_unloads or max_unloads > 0)
    final_unload = has_unload_site and final_unload_return and not use_end
    unload_only = {k for k, crew in enumerate(crews)
                   if fixed_plan is not None and not fixed_plan.get(crew['id']) and (loaded_m3[k] or loaded_grams[k])}
    if unload_only and not final_unload:
        return {'routes': [], 'infeasible': True, 'matrix_source': None, 'unassigned': unassigned,
                'route_issues': [{'crew_name': crews[k]['name'], 'message':
                                  '남은 방문이 없는 적재 차량에 최종 하차 노선을 만들려면 반입지를 지정하고 별도 종료지를 비워 주세요.'}
                                 for k in sorted(unload_only)]}
    unload_duration = int(unload_min)
    uh = (to_min((unload_hours or {}).get("start"), 0), to_min((unload_hours or {}).get("end"), 24 * 60)) if unload_hours else None
    # 자동 모드의 후보는 모든 차량이 함께 사용한다. 수거와 다음 수거 사이에만 하차가 필요하다.
    # 차량 수 × 전체 방문 수만큼 복제하지 않고, 실제 하차 가능한 시간으로도 후보 수를 줄인다.
    mid_limit = 0
    if use_unload:
        if auto_unloads:
            # 남은 모든 수거량을 한 번에 실을 수 있는 날은 중간 하차 노드를 만들 필요가 없다.
            total_m3 = sum(v['volume'] for v in visits)
            visit_weight = sum(v['grams'] for v in visits)
            may_need_unload = any(total_m3 + loaded_m3[k] > caps[k] or
                                  visit_weight + loaded_grams[k] > kcaps[k] for k in range(len(crews)))
            mid_limit = max(0, len(visits) - 1) if may_need_unload else 0
            if unload_duration:
                opening, closing = uh or (0, 24 * 60)
                slots = sum(max(0, min(end, closing) - max(start, opening)) // unload_duration for start, end in zip(starts, ends))
                mid_limit = min(mid_limit, slots)
        else:
            mid_limit = len(crews) * max_unloads
    garage_points = [(depots[c['id']]['lat'], depots[c['id']]['lon']) for c in crews]
    departures = {**depots, **{cid: state['point'] for cid, state in live_state.items()}}
    start_points = [(departures[c['id']]['lat'], departures[c['id']]['lon']) for c in crews]
    unload_point = (float(unload_site['lat']), float(unload_site['lon'])) if use_unload or final_unload else None
    end_point = (float(end_site['lat']), float(end_site['lon'])) if use_end else None
    sites = [p for p in (unload_point, end_point) if p is not None]
    # 같은 좌표의 방문·하차 노드는 이동시간을 한 번만 조회한다.
    return_points = garage_points if not use_end else []
    matrix_points = list(dict.fromkeys([start_points[0], *(v['point'] for v in visits), *sites, *start_points[1:], *return_points]))
    matrix_index = {p: i for i, p in enumerate(matrix_points)}
    travel_minutes, source, minfo = build_matrix(matrix_points, osrm_url, travel_method, kakao_key, osrm_status)
    matrix_info = {k: v for k, v in minfo.items() if k in ('api_calls', 'road_pairs', 'unreachable_pairs', 'fallback_pairs', 'requested', 'status')}
    has_unreachable = bool(matrix_info.get('unreachable_pairs'))
    # 공급자별 행렬 조회는 한 번이며, 아래 모든 탐색은 같은 마감 시각을 공유한다.
    deadline = time.monotonic() + clamp_time_limit(time_limit_s)

    def finish_unload(clock, to_site, to_garage):
        if to_site is None or to_garage is None:
            return None
        arrival = max(clock + to_site, uh[0] if uh else 0)
        unloaded = arrival + unload_duration
        return unloaded + to_garage if not uh or unloaded <= uh[1] else None

    if unload_only:
        site = matrix_index[unload_point]
        issues = []
        for k in sorted(unload_only):
            incoming = travel_minutes[matrix_index[start_points[k]]][site]
            returning = travel_minutes[site][matrix_index[garage_points[k]]]
            finish = finish_unload(starts[k], incoming, returning)
            if finish is None or finish > ends[k]:
                message = ('현재 위치에서 반입지를 거쳐 차고지로 갈 수 있는 도로 경로가 없습니다.'
                           if incoming is None or returning is None else '반입지 운영시간과 팀 근무시간 안에 하차·복귀할 수 없습니다.')
                issues.append({'crew_name': crews[k]['name'], 'message': message})
        if issues:
            return {'routes': [], 'infeasible': True, 'matrix_source': source, 'matrix_info': matrix_info,
                    'matrix_note': matrix_note(source, minfo), 'unassigned': unassigned, 'route_issues': issues}

    def can_group(group, visit, group_cap, group_kg):
        if group['required'] != visit['required'] or group['must'] != visit['must']:
            return False
        if visit['pickup'] is None or visit['pickup'] != group['pickup']:
            return False
        if haversine_km(group['point'], visit['point']) > SAME_PLACE_KM:
            return False
        a = matrix_index[group['last_point']]
        b = matrix_index[visit['point']]
        if any(minutes is None or minutes > SAME_PLACE_TRAVEL_MIN for minutes in (travel_minutes[a][b], travel_minutes[b][a])):
            return False
        weight = group['grams'] + visit['grams']
        if group['volume'] + visit['volume'] > group_cap or weight > group_kg:
            return False
        lo, hi = max(group['lo'], visit['lo']), min(group['hi'], visit['hi'])
        duration = group['service'] + group['inside_min'] + travel_minutes[a][b] + visit['service']
        node = matrix_index[group['point']]
        # 묶은 뒤 이용 가능한 출구가 달라지는 경우에는 개별 방문 순서를 탐색한다.
        if has_unreachable and any((x is None) != (y is None) for x, y in zip(travel_minutes[node], travel_minutes[b])):
            return False
        # 한 팀이 차고지에서 나와 묶음 작업과 복귀를 모두 끝낼 수 있는 경우에만 묶는다.
        for k, crew in enumerate(crews):
            if group['required'] not in (None, crew['id']) or weight > kcaps[k]:
                continue
            departure = matrix_index[start_points[k]]
            return_to = matrix_index[end_point] if use_end else matrix_index[garage_points[k]]
            outgoing = travel_minutes[departure][node]
            if outgoing is None:
                continue
            worked = max(lo, starts[k] + outgoing) + duration
            if worked > hi:
                continue
            if final_unload:
                site = matrix_index[unload_point]
                finish = finish_unload(worked, travel_minutes[b][site], travel_minutes[site][return_to])
            else:
                returning = travel_minutes[b][return_to]
                finish = worked + returning if returning is not None else None
            if finish is not None and finish <= ends[k]:
                return True
        return False

    # 자동 추천만 가까운 접수를 묶는다. 필수 건은 일반 접수의 배정 가능 여부와 분리한다.
    groups = []
    for visit in visits:
        group_cap, group_kg = vehicle_limits.get(visit['required'], common_limits)
        group = next((g for g in groups if can_group(g, visit, group_cap, group_kg)), None) if fixed_plan is None else None
        if group is None:
            groups.append({**visit, 'members': visit['members'].copy()})
            continue
        group['members'].extend(visit['members'])
        group['inside_min'] += travel_minutes[matrix_index[group['last_point']]][matrix_index[visit['point']]]
        group['last_point'] = visit['point']
        group['lo'], group['hi'] = max(group['lo'], visit['lo']), min(group['hi'], visit['hi'])
        group['service'] += visit['service']
        group['volume'] += visit['volume']
        group['grams'] += visit['grams']
        group['base'] = group['base'] or visit['base']

    def nodes_for(groups):
        points = [start_points[0], *(g['point'] for g in groups)]
        n_groups = len(groups)
        mid_count = min(mid_limit, max(0, n_groups - 1)) if auto_unloads else mid_limit
        n_unloads = mid_count + (len(crews) if final_unload else 0)
        first_unload = 1 + n_groups
        unload_nodes = list(range(first_unload, first_unload + mid_count))
        final_nodes = list(range(first_unload + mid_count, first_unload + n_unloads))
        points.extend([unload_point] * n_unloads)
        end_node = len(points)
        if use_end:
            points.append(end_point)
        tail = [0] if use_end else []
        service = [0] + [g['service'] + g['inside_min'] for g in groups] + [unload_duration] * n_unloads + tail
        demand = [0] + [g['volume'] for g in groups] + [-max(caps)] * n_unloads + tail
        kdemand = [0] + [g['grams'] for g in groups] + [-max(kcaps)] * n_unloads + tail
        depot_nodes = {points[0]: 0}
        for coords in (*start_points, *return_points):
            if coords not in depot_nodes:
                depot_nodes[coords] = len(points)
                points.append(coords)
                service.append(0); demand.append(0); kdemand.append(0)
        start_nodes = [depot_nodes[coords] for coords in start_points]
        end_nodes = [end_node] * len(crews) if use_end else [depot_nodes[coords] for coords in garage_points]
        indices = [matrix_index[p] for p in points]
        exits = indices.copy()
        exits[1:1 + n_groups] = [matrix_index[g['last_point']] for g in groups]
        tmat = [[0 if a == b else travel_minutes[i][j] for b, j in enumerate(indices)] for a, i in enumerate(exits)]
        return points, unload_nodes, final_nodes, service, demand, kdemand, start_nodes, end_nodes, tmat

    brk = _break_window(lunch)
    n_requests = len(reqs)
    must_count = sum(v['must'] for v in visits)
    soft_scores = {r['id']: 3_000 * int(r.get('priority') or 0) + 300 * int(r.get('waiting_days') or 0)
                   + (20_000 if r.get('urgent') else 0) for r in reqs}
    soft_min = min(soft_scores.values(), default=0)
    # 부피 정밀도가 달라져도 큰 짐 우선 비용과 업무 우선순위·하차 비용의 상대 비율을 보존한다.
    cost_scale = scale // 100
    soft_scores = {rid: (score - soft_min) * cost_scale for rid, score in soft_scores.items()}
    unload_cost = max(1, COST * unload_duration) * cost_scale if use_unload else 0
    base_cost_limit = sum(v['base'] for v in visits) * max(caps) if base_first else 0
    soft_limit = sum(soft_scores.values()) + mid_limit * unload_cost + base_cost_limit
    drive_limit = sum(max(0, end - start) for start, end in zip(starts, ends))
    # 이 한도보다 큰 벌점은 어떤 이동시간 차이보다 크므로 순위를 유지하며 줄일 수 있다.
    pref_minutes = min(max(0, int(pref_penalty)), drive_limit + 1) if len(crews) > 1 and crew_pref else 0
    route_cost_limit = drive_limit + n_requests * pref_minutes
    # 하위 비용의 합보다 상위 단위가 크게 한다. 두 묶음 모델에 같은 가중치를 쓴다.
    drop_units = n_requests + (n_requests + 1) * must_count
    max_soft = max(1, (1 << 60) // ((drop_units + 1) * (route_cost_limit + 1)) - 1)
    # 큰 업무 점수는 동률 비용만 축소해 OR-Tools의 64비트 비용 범위를 확보한다.
    divisor = max(1, (soft_limit + max_soft - 1) // max_soft)
    route_weight = soft_limit // divisor + 1
    drop_weight = (route_cost_limit + 1) * route_weight
    must_weight = (n_requests + 1) * drop_weight

    def set_limit(params, until):
        remaining_ms = int((until - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            return False
        params.time_limit.FromMilliseconds(remaining_ms)
        return True

    def search(model, params, until, seed=None):
        if not set_limit(params, until):
            return None
        if seed is not None:
            return model.SolveFromAssignmentWithParameters(seed, params)
        return model.SolveWithParameters(params)

    def solve(groups, nodes, must_hard, until):
        points, unload_nodes, final_nodes, service, demand, kdemand, start_nodes, end_nodes, tmat = nodes
        n_groups, unload_set = len(groups), set(unload_nodes)
        n, v = len(points), len(crews)
        mgr = pywrapcp.RoutingIndexManager(n, v, start_nodes, end_nodes)
        model = pywrapcp.RoutingModel(mgr)
        index_nodes = [mgr.IndexToNode(idx) for idx in range(mgr.GetNumberOfIndices())]
        empty_ends = {model.Start(k): model.End(k) for k in range(v)}
        final_indices = [mgr.NodeToIndex(node) for node in final_nodes]
        final_ends = {idx: model.End(k) for k, idx in enumerate(final_indices)}
        final_returns = {idx: tmat[node][end_nodes[k]] for k, (idx, node) in enumerate(zip(final_indices, final_nodes))}
        idle_steps = {model.Start(k): idx for k, idx in enumerate(final_indices) if k not in unload_only}
        # 빈 팀도 수거지를 독립적으로 삽입할 수 있게 종료 전 노드를 둔다.
        # 수거지가 없는 차량에 대해서는 이 노드의 가상 시각과 가상 거리를 결과에 쓰지 않는다.
        clock_limit = 24 * 60 + (max((leg or 0) for leg in final_returns.values()) + unload_duration if final_indices else 0)
        if has_unreachable:
            # 같은 좌표의 종료지라도 차량마다 인덱스가 다르다. 빈 차량과 미배정 노드는 살린다.
            for idx in range(model.Size()):
                row = tmat[index_nodes[idx]]
                model.NextVar(idx).RemoveValues([nxt for nxt, node in enumerate(index_nodes)
                                                 if row[node] is None and nxt != idx and nxt != empty_ends.get(idx)
                                                 and nxt != idle_steps.get(idx) and nxt != final_ends.get(idx)])

        def drive(i, j):
            if empty_ends.get(i) == j or idle_steps.get(i) == j:
                return 0
            if final_ends.get(i) == j:
                return final_returns[i] or 0
            minutes = tmat[index_nodes[i]][index_nodes[j]]
            # 검색 중의 콜백은 이미 제외한 간선에서도 정수를 반환해야 한다.
            return minutes if minutes is not None else clock_limit + 1

        def transit(i, j):
            return drive(i, j) + service[index_nodes[i]]
        tcb = model.RegisterTransitCallback(transit)
        # 행정동 기본 담당 팀: 지점(묶음)마다 구성원 다수의 선호 팀 → 다른 팀이 들어오면 벌점
        crew_idx = {c["id"]: k for k, c in enumerate(crews)}
        node_pref: list[int | None] = [None] * n
        for node, g in enumerate(groups, start=1):
            if g['required'] is not None:
                model.VehicleVar(mgr.NodeToIndex(node)).SetValues([-1, crew_idx[g['required']]])
            prefs = [crew_idx[(crew_pref or {}).get(r["id"])] for r, _ in g["members"] if (crew_pref or {}).get(r["id"]) in crew_idx]
            if prefs:
                node_pref[node] = max(set(prefs), key=prefs.count)
        keep = []  # 콜백이 가비지 컬렉션되지 않게
        use_pref = bool(pref_minutes) and any(x is not None for x in node_pref)
        for k in range(v):
            def cost(i, j, k=k):
                a, b = index_nodes[i], index_nodes[j]
                if final_ends.get(i) == j:
                    return 0
                # 하차지→차고지 비용은 마지막 수거지에서 들어올 때만 낸다.
                tail = (final_returns.get(j) or 0) if idle_steps.get(i) != j else 0
                inside = groups[a - 1]['inside_min'] if 1 <= a <= n_groups and i != j else 0
                minutes = min(drive(i, j) + inside + tail, drive_limit + 1)
                if use_pref and node_pref[b] not in (None, k):
                    minutes += pref_minutes
                side_cost = unload_cost if a in unload_set else 0
                return minutes * route_weight + side_cost // divisor
            keep.append(cost)
            model.SetArcCostEvaluatorOfVehicle(model.RegisterTransitCallback(cost), k)
        model.AddDimension(tcb, 600, clock_limit, False, "Time")
        tdim = model.GetDimensionOrDie("Time")
        if fixed_plan is not None:
            model.AddConstantDimension(1, len(points) + 1, True, 'VisitOrder')
            rank = model.GetDimensionOrDie('VisitOrder')
            indices = {g['members'][0][0]['id']: mgr.NodeToIndex(node) for node, g in enumerate(groups, start=1)}
            for ids in fixed_plan.values():
                for first, second in zip(ids, ids[1:]):
                    model.solver().Add(rank.CumulVar(indices[first]) < rank.CumulVar(indices[second]))
        for k in range(v):
            tdim.CumulVar(model.Start(k)).SetRange(starts[k], ends[k])
            tdim.CumulVar(model.End(k)).SetRange(starts[k], clock_limit if final_indices else ends[k])
            if crews[k]['id'] in live_state:
                # 첫 방문 전 하차는 저장·휴대폰 목록에 표현할 수 없다. 하차 후 다시 계산한다.
                model.NextVar(model.Start(k)).RemoveValues([mgr.NodeToIndex(node) for node in unload_nodes])
        solver = model.solver()
        last_unload_start = uh[1] - unload_duration if uh else None
        for k, idx in enumerate(final_indices):
            model.VehicleVar(idx).SetValue(k)
            model.NextVar(idx).SetValue(model.End(k))
            active = solver.IntConst(1) if k in unload_only else solver.IsDifferentCstVar(model.NextVar(model.Start(k)), idx)
            if final_returns[idx] is None or (uh and last_unload_start < uh[0]):
                active.SetValue(0)
            solver.Add(tdim.CumulVar(model.End(k)) <= ends[k] + clock_limit * (1 - active))
            if uh and last_unload_start >= uh[0]:
                solver.Add(tdim.CumulVar(idx) >= uh[0] * active)
                solver.Add(tdim.CumulVar(idx) <= last_unload_start + clock_limit * (1 - active))
        for node, g in enumerate(groups, start=1):
            tdim.CumulVar(mgr.NodeToIndex(node)).SetRange(g["lo"], max(g["lo"], g["hi"] - service[node]))
        if uh:  # 반입지가 받는 시간 안에 도착·하차를 마치도록
            for node in unload_nodes:
                if uh[1] - uh[0] < unload_duration:
                    model.ActiveVar(mgr.NodeToIndex(node)).SetValue(0)
                else:
                    tdim.CumulVar(mgr.NodeToIndex(node)).SetRange(uh[0], uh[1] - unload_duration)
        breaks = []
        if brk:
            visit = [0] * model.Size()
            for idx in range(model.Size()):
                visit[idx] = service[mgr.IndexToNode(idx)]
            for k in range(v):
                first = max(brk[0], starts[k])
                last = min(brk[1], ends[k]) - brk[2]
                if first <= last:
                    iv = model.solver().FixedDurationIntervalVar(first, last, brk[2], False, f"lunch{k}")
                    tdim.SetBreakIntervalsOfVehicle([iv], k, visit)
                    breaks.append((k, iv))
        dims = [("Load", demand, caps, max(caps), loaded_m3)]
        if use_kg:
            dims.append(("Weight", kdemand, kcaps, max(kcaps), loaded_grams))
        for name, dem, cp, mx, initial in dims:
            cb = model.RegisterUnaryTransitCallback(lambda i, dem=dem: dem[mgr.IndexToNode(i)])
            keep.append(cb)
            # 반입지에서는 적재량을 0으로 되돌릴 수 있게 여유(slack)를 둔다. 일반 지점은 여유 0.
            model.AddDimensionWithVehicleCapacity(cb, mx if use_unload or final_unload else 0, cp, not live_state, name)
            dim = model.GetDimensionOrDie(name)
            if live_state:
                for k, load in enumerate(initial):
                    dim.CumulVar(model.Start(k)).SetValue(load)
            if use_unload or final_unload:
                for node in range(1, 1 + n_groups):
                    dim.SlackVar(mgr.NodeToIndex(node)).SetValue(0)
                for k in range(v):
                    dim.SlackVar(model.Start(k)).SetValue(0)
                for node in unload_nodes + final_nodes:
                    idx = mgr.NodeToIndex(node)
                    model.solver().Add(dim.CumulVar(idx) + dim.SlackVar(idx) == mx)
        ldim = model.GetDimensionOrDie("Load")
        if use_unload:
            for i, node in enumerate(unload_nodes):
                idx = mgr.NodeToIndex(node)
                model.AddDisjunction([idx], 0)  # 필요할 때만 들른다
                # 직접 횟수를 지정하면 한 팀이 다른 팀 몫의 하차 후보를 쓰지 않게 한다.
                # (-1 = 들르지 않음. SetAllowedVehiclesForIndex 는 OR-Tools 9.15 파이썬 바인딩에서 목록을 받지 못해 VehicleVar 로 건다)
                if not auto_unloads:
                    model.VehicleVar(idx).SetValues([-1, i // max_unloads])
                if final_indices:
                    model.NextVar(idx).RemoveValues(final_indices)
                # 실제로 실은 물량이 있을 때만 반입지에 들를 수 있다.
                load_before = ldim.CumulVar(idx)
                if use_kg:
                    load_before += model.GetDimensionOrDie('Weight').CumulVar(idx)
                model.solver().Add(load_before >= model.ActiveVar(idx))
        if base_first and divisor == 1:  # 이동 비용이 같으면 해당 품목을 적재함이 비어 있을 때 싣기를 선호
            ub = int(min(caps) * BASE_FIRST_SHARE)
            for node, g in enumerate(groups, start=1):
                if g["base"]:
                    ldim.SetCumulVarSoftUpperBound(mgr.NodeToIndex(node), ub, 1)
        for node, g in enumerate(groups, start=1):
            if fixed_plan is not None:
                continue  # 수동으로 넣은 접수를 적재·시간 때문에 조용히 누락하지 않는다.
            if g["must"] and must_hard:
                continue
            weight = drop_weight + (must_weight if g['must'] else 0)
            penalty = len(g['members']) * weight + sum(soft_scores[r['id']] // divisor for r, _ in g['members'])
            model.AddDisjunction([mgr.NodeToIndex(node)], penalty)
        for k in range(v):
            model.AddVariableMinimizedByFinalizer(tdim.CumulVar(model.End(k)))
        params = pywrapcp.DefaultRoutingSearchParameters()
        if has_unreachable and fixed_plan is None:
            # 단독 왕복이 막혀도 여러 방문을 이어 운행할 수 있다. 간선을 먼저 잇는 방식으로 시작한다.
            params.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.LOCAL_CHEAPEST_ARC
        elif use_unload or final_unload or brk:
            params.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PARALLEL_CHEAPEST_INSERTION
        else:
            params.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
        params.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
        result = (mgr, model, tdim, breaks, params)
        if unload_nodes and fixed_plan is None:
            # 한 건만 실을 수 있는 차량은 '하차 + 다음 수거'를 함께 넣어야 한다.
            # 두 노드 중 하나만 먼저 넣는 기본 탐색이 놓칠 수 있어, 복귀까지 가능한 시작 해도 검사한다.
            paths = [[] for _ in crews]
            last = start_nodes.copy()
            clocks, volumes, weights = starts.copy(), loaded_m3.copy(), loaded_grams.copy()
            used_sites = 0
            crew_unloads = [0] * len(crews)
            order = sorted(range(1, n_groups + 1), key=lambda node: (not groups[node - 1]['must'], groups[node - 1]['hi'], groups[node - 1]['lo']))
            for node in order:
                g = groups[node - 1]
                best = None
                for k, crew in enumerate(crews):
                    if g['required'] not in (None, crew['id']) or demand[node] > caps[k] or kdemand[node] > kcaps[k]:
                        continue
                    clock, prev = clocks[k], last[k]
                    needs_site = volumes[k] + demand[node] > caps[k] or weights[k] + kdemand[node] > kcaps[k]
                    site = None
                    if needs_site:
                        if not paths[k] or used_sites >= len(unload_nodes) or (not auto_unloads and crew_unloads[k] >= max_unloads):
                            continue
                        site = unload_nodes[used_sites if auto_unloads else k * max_unloads + crew_unloads[k]]
                        leg = tmat[prev][site]
                        if leg is None:
                            continue
                        clock = max(clock + leg, uh[0] if uh else 0) + unload_duration
                        if uh and clock > uh[1]:
                            continue
                        prev = site
                    leg = tmat[prev][node]
                    if leg is None:
                        continue
                    done = max(clock + leg, g['lo']) + service[node]
                    if done > g['hi']:
                        continue
                    if final_nodes:
                        final = final_nodes[k]
                        back = finish_unload(done, tmat[node][final], tmat[final][end_nodes[k]])
                    else:
                        leg_home = tmat[node][end_nodes[k]]
                        back = done + leg_home if leg_home is not None else None
                    if back is not None and back <= ends[k]:
                        choice = (back, k, done, site)
                        if best is None or choice < best:
                            best = choice
                if best:
                    _, k, clocks[k], site = best
                    if site is not None:
                        paths[k].append(site)
                        crew_unloads[k] += 1
                        used_sites += 1
                        volumes[k] = weights[k] = 0
                    paths[k].append(node)
                    last[k] = node
                    volumes[k] += demand[node]
                    weights[k] += kdemand[node]
                if time.monotonic() >= until:
                    break
            for k, final in enumerate(final_nodes):
                paths[k].append(final)
            if set_limit(params, until):
                model.CloseModelWithParameters(params)
                seed = model.ReadAssignmentFromRoutes(paths, True)
                if seed:
                    # 같은 시간 예산 안에서 기본 탐색도 비교해 시작 순서에 대한 의존성을 줄인다.
                    midpoint = (time.monotonic() + until) / 2
                    other = search(model, params, midpoint)
                    if other and other.ObjectiveValue() < seed.ObjectiveValue():
                        seed = other
                    return search(model, params, until, seed) or seed, *result
        if fixed_plan is not None and (use_unload or final_unload):
            # 고정 순서·용량 조건에서 일반 삽입 휴리스틱은 필수 하차를 먼저 넣지 못할 수 있다.
            # 가능한 방문·하차 순서를 시작 해로 주고 같은 시간·운영 제약으로 검사한다.
            node_for = {g["members"][0][0]["id"]: node for node, g in enumerate(groups, start=1)}
            seed = []
            shared_unloads = iter(unload_nodes)
            for k, crew in enumerate(crews):
                path, load, kg, count = [], loaded_m3[k], loaded_grams[k], 0
                for rid in fixed_plan.get(crew["id"], []):
                    node = node_for[rid]
                    if load + demand[node] > caps[k] or kg + kdemand[node] > kcaps[k]:
                        if not path or not unload_nodes or demand[node] > caps[k] or kdemand[node] > kcaps[k]:
                            break
                        if auto_unloads:
                            site_node = next(shared_unloads, None)
                            if site_node is None:
                                break
                        else:
                            if count >= max_unloads:
                                break
                            site_node = unload_nodes[k * max_unloads + count]
                        path.append(site_node)
                        load, kg, count = 0, 0, count + 1
                    path.append(node)
                    load += demand[node]
                    kg += kdemand[node]
                else:
                    route = path + ([final_nodes[k]] if final_nodes else [])
                    if not path or all(tmat[a][b] is not None for a, b in zip([start_nodes[k], *route], [*route, end_nodes[k]])):
                        seed.append(route)
            if len(seed) == len(crews) and set_limit(params, until):
                model.CloseModelWithParameters(params)
                start = model.ReadAssignmentFromRoutes(seed, True)
                if start:
                    solution = search(model, params, until, start)
                    if solution:
                        return solution, *result
        return search(model, params, until), *result

    def assigned_count(answer, candidates):
        assignment, manager, model, *_ = answer
        return sum(len(candidates[node - 1]['members']) for node in range(1, len(candidates) + 1)
                   if (idx := manager.NodeToIndex(node)) != assignment.Value(model.NextVar(idx)))

    candidates = groups
    grouped_nodes = nodes_for(candidates)
    compare_split = len(candidates) < len(visits)
    chosen_nodes = grouped_nodes
    split_nodes = None
    can_relax = must_count and fixed_plan is None
    for must_hard in ((True, False) if can_relax else (True,)):
        now = time.monotonic()
        if not must_hard and now >= deadline:
            break
        # 필수 전부를 넣지 못하면 일부를 살릴 시간을 남긴다. 묶음 비교도 같은 예산을 나눠 사용한다.
        round_end = now + (deadline - now) * 2 / 3 if can_relax and must_hard else deadline
        first_end = (now + round_end) / 2 if compare_split else round_end
        chosen = solve(candidates, grouped_nodes, must_hard, first_end)
        if compare_split and (not chosen[0] or assigned_count(chosen, candidates) < n_requests) and time.monotonic() < round_end:
            if split_nodes is None:
                split_nodes = nodes_for(visits)
            split = solve(visits, split_nodes, must_hard, deadline if chosen[0] else round_end)
            if split[0] and (not chosen[0] or split[0].ObjectiveValue() < chosen[0].ObjectiveValue()):
                chosen, chosen_nodes, groups = split, split_nodes, visits
        if chosen[0]:
            break

    sol, mgr, model, tdim, breaks, params = chosen
    if sol and (compare_split or can_relax and must_hard):
        refined = search(model, params, deadline, sol)
        if refined and refined.ObjectiveValue() <= sol.ObjectiveValue():
            sol = refined
    points, unload_nodes, final_nodes, service, demand, kdemand, start_nodes, end_nodes, tmat = chosen_nodes
    n_groups, unload_set, final_set = len(groups), set(unload_nodes), set(final_nodes)
    if not sol:
        issues = []
        if fixed_plan is not None:
            by_request = {g["members"][0][0]["id"]: (node, g) for node, g in enumerate(groups, start=1)}
            for k, crew in enumerate(crews):
                clock, prev, volume, weight, unloads = starts[k], start_nodes[k], loaded_m3[k], loaded_grams[k], 0
                ids = fixed_plan.get(crew["id"], [])
                for rid in ids:
                    node, group = by_request[rid]
                    too_big = demand[node] > caps[k] or kdemand[node] > kcaps[k]
                    exceeds = volume + demand[node] > caps[k] or weight + kdemand[node] > kcaps[k]
                    reason = None
                    if too_big:
                        reason = "이 접수의 부피 또는 중량이 차량 적재한도를 넘습니다."
                    elif exceeds:
                        if prev == start_nodes[k] and crew['id'] in live_state:
                            issues.append({"request_id": rid, "reason": "현재 적재량으로 첫 방문의 물량을 실을 수 없습니다. 먼저 반입지에서 하차한 뒤 차량의 위치와 적재량을 갱신해 다시 계산하세요."})
                            break
                        if not unload_nodes or (not auto_unloads and unloads >= max_unloads):
                            reason = "누적 적재한도를 넘습니다. 반입지 설정과 하차 횟수를 확인하세요."
                        else:
                            site = unload_nodes[0]
                            leg = tmat[prev][site]
                            if leg is None:
                                issues.append({"request_id": rid, "reason": "하차가 필요한 지점에서 반입지까지 도로 연결 불가"})
                                break
                            arrive = max(clock + leg, uh[0] if uh else 0)
                            if uh and arrive + unload_min > uh[1]:
                                reason = "적재한도 전에 필요한 하차를 반입지 운영시간 안에 마칠 수 없습니다."
                            else:
                                clock, prev, volume, weight = arrive + unload_min, site, 0, 0
                                unloads += 1
                    if reason:
                        issues.append({"request_id": rid, "reason": reason})
                    leg = tmat[prev][node]
                    if leg is None:
                        origin = '반입지' if prev in unload_set else '출발지' if prev == start_nodes[k] else '이전 방문지'
                        issues.append({"request_id": rid, "reason": f"현재 순서에서 {origin}부터 이 방문지까지 도로 연결 불가"})
                        break
                    clock = max(clock + leg, group["lo"]) + service[node]
                    prev, volume, weight = node, volume + demand[node], weight + kdemand[node]
                    if clock > group["hi"]:
                        r = group["members"][0][0]
                        if r.get("appt_end") or r.get("appt_start"):
                            issues.append({"request_id": rid, "reason": "이 순서에서 방문 약속 시간 안에 작업을 마칠 수 없습니다."})
                else:
                    if ids:
                        if final_nodes:
                            site = final_nodes[k]
                            to_site, to_garage = tmat[prev][site], tmat[site][end_nodes[k]]
                            finish = finish_unload(clock, to_site, to_garage)
                            if to_site is None:
                                reason = "마지막 방문지에서 반입지까지 도로 연결 불가"
                            elif to_garage is None:
                                reason = "반입지에서 차고지까지 도로 연결 불가"
                            elif finish is None:
                                reason = "최종 하차를 반입지 운영시간 안에 마칠 수 없습니다."
                            else:
                                reason = "최종 하차와 차고지 복귀가 팀 근무 종료 시각을 넘습니다." if finish > ends[k] else None
                        else:
                            leg = tmat[prev][end_nodes[k]]
                            destination = '종료지' if use_end else '차고지'
                            reason = (f"마지막 방문지에서 {destination}까지 도로 연결 불가" if leg is None
                                      else "마지막 방문과 복귀가 팀 근무 종료 시각을 넘습니다." if clock + leg > ends[k] else None)
                        if reason:
                            issues.append({"request_id": ids[-1], "reason": reason})
        default_issue = ("도로 연결·근무시간·쉬는 시간·반입지 조건을 함께 만족하는 노선을 찾지 못했습니다."
                         if has_unreachable else "해를 찾지 못함: 근무시간·쉬는 시간·반입지 시간을 확인하세요")
        return {"routes": [], "matrix_source": source, "infeasible": True, "matrix_note": matrix_note(source, minfo), "matrix_info": matrix_info,
                "unassigned": unassigned + (issues or [{"request_id": r["id"], "reason": default_issue} for r in reqs]),
                **({'route_issues': [{'crew_name': crews[k]['name'], 'message': default_issue}
                                     for k in sorted(unload_only)]} if unload_only else {})}
    routes, visited = [], set()
    estimated_pairs = minfo.get('_osrm_estimate_mask')
    lunch_by = {}  # 쉬는 시간 시작(분): 해의 구간 변수에서 이름으로 찾는다
    if breaks:
        ivc = sol.IntervalVarContainer()
        for i in range(ivc.Size()):
            el = ivc.Element(i)
            nm = el.Var().Name()
            if nm.startswith("lunch"):
                lunch_by[int(nm[5:])] = el.StartValue()
    for k, c in enumerate(crews):
        idx, stops, load, grams, unloads = model.Start(k), [], loaded_m3[k], loaded_grams[k], 0
        start_min = sol.Min(tdim.CumulVar(idx))
        drive_min, distance_km, work_minutes = 0, 0.0, 0
        estimated_legs, from_label = [], '출발'
        detached_unload = None
        idle = final_nodes and k not in unload_only and mgr.IndexToNode(sol.Value(model.NextVar(idx))) == final_nodes[k]
        if idle:
            idx = model.End(k)
            start_min = starts[k]
        while not model.IsEnd(idx):
            node = mgr.IndexToNode(idx)
            if node in unload_set or node in final_set:
                if stops or k in unload_only:
                    t = sol.Min(tdim.CumulVar(idx))
                    unload_after = {"eta": hhmm(t), "label": unload_site.get("label") or "반입지",
                                    "volume_m3": _display_volume(Decimal(load) / scale), "minutes": unload_duration}
                    if node in final_set:
                        unload_after["final"] = True
                    if stops:
                        stops[-1]["unload_after"] = unload_after
                        stops[-1]["unload_kg"] = grams / GRAMS_PER_KG
                    else:
                        detached_unload = {**unload_after, 'weight_kg': grams / GRAMS_PER_KG,
                                           'lat': unload_point[0], 'lon': unload_point[1]}
                    unloads += 1
                    from_label = '최종 하차' if node in final_set else f'{len(stops)}번 뒤 하차'
                load, grams = 0, 0
            elif 1 <= node <= n_groups:
                g = groups[node - 1]
                work_minutes += g['service']
                t = sol.Min(tdim.CumulVar(idx))
                previous_point = g['point']
                for r, svc in g["members"]:
                    point = (r['lat'], r['lon'])
                    a, b = matrix_index[previous_point], matrix_index[point]
                    leg = travel_minutes[a][b]
                    t += leg
                    drive_min += leg
                    distance_km += haversine_km(previous_point, point)
                    if estimated_pairs and a != b:
                        cell = a * len(matrix_points) + b
                        if estimated_pairs[cell // 8] & (1 << (cell % 8)):
                            estimated_legs.append(f'{len(stops)}번 → {len(stops) + 1}번')
                    previous_point = point
                    x = info[r["id"]]
                    load += math.ceil(x["m3"] * scale)
                    grams += round(x["kg"] * GRAMS_PER_KG)
                    pc = (crew_pref or {}).get(r["id"])
                    stops.append({"request_id": r["id"], "eta": hhmm(t), "service_min": svc, "load_m3": _display_volume(Decimal(load) / scale),
                                  "load_kg": grams / GRAMS_PER_KG, "m3": _display_volume(x["m3"]), "kg": x["kg"], "tags": x["tags"],
                                  "same_place": len(g["members"]),
                                  **({"same_pickup": len(g["members"])} if len(g['members']) > 1 and g['pickup'][2] else {}),
                                  **({"extra_work_min": r["extra_work_min"]} if r.get("extra_work_min") else {}),
                                  **({"pref_crew_id": pc, "off_pref": pc != c["id"]} if pc else {})})
                    visited.add(r["id"])
                    t += svc
                from_label = f'{len(stops)}번'
            next_idx = sol.Value(model.NextVar(idx))
            next_node = mgr.IndexToNode(next_idx)
            if not (idx == model.Start(k) and next_idx == model.End(k)):
                drive_min += tmat[node][next_node]
                exit_point = groups[node - 1]['last_point'] if 1 <= node <= n_groups else points[node]
                distance_km += haversine_km(exit_point, points[next_node])
                if estimated_pairs:
                    a, b = matrix_index[exit_point], matrix_index[points[next_node]]
                    cell = a * len(matrix_points) + b
                    if estimated_pairs[cell // 8] & (1 << (cell % 8)):
                        to_label = ('최종 하차' if next_node in final_set else f'{len(stops)}번 뒤 하차' if next_node in unload_set
                                    else ('종료' if use_end else '차고지 복귀') if model.IsEnd(next_idx) else f'{len(stops) + 1}번')
                        estimated_legs.append(f'{from_label} → {to_label}')
            idx = next_idx
        lunch_at = hhmm(lunch_by[k]) if k in lunch_by and not idle else None
        finish = start_min if idle else sol.Min(tdim.CumulVar(idx))
        actual = live_state.get(c['id'])
        routes.append({"crew_id": c["id"], "crew_name": c["name"], "stops": stops, "end": hhmm(finish), "depot": departures[c['id']],
                       **({'_road_limits': (starts[k], ends[k], uh)} if osrm_url and (stops or detached_unload) else {}),
                       **({'garage': depots[c['id']], 'initial_load': {'volume_m3': actual['volume_m3'], 'weight_kg': actual['weight_kg']}} if actual else {}),
                       **({'final_unload': detached_unload} if detached_unload else {}),
                       'start': hhmm(start_min), 'drive_min': drive_min, 'work_min': work_minutes,
                       **({'estimated_legs': estimated_legs} if estimated_legs else {}),
                       'duration_min': finish - start_min, 'distance_km': round(distance_km, 2),
                       "capacity_m3": c.get("capacity_m3", 8), "capacity_kg": kg_caps[k], "unloads": unloads,
                       "end_load_m3": _display_volume(Decimal(load) / scale), "end_load_kg": grams / GRAMS_PER_KG,
                       **({"lunch": {"start": lunch_at, "minutes": brk[2]}} if lunch_at else {})})

    road_reachable = set()
    if has_unreachable and len(visited) < len(reqs):
        def reachable(origin, candidates, reverse=False):
            remaining, frontier = set(candidates), [origin]
            while remaining and frontier:
                node = frontier.pop()
                neighbors = {other for other in remaining if (tmat[other][node] if reverse else tmat[node][other]) is not None}
                remaining.difference_update(neighbors)
                frontier.extend(neighbors)
            return candidates - remaining

        # 시간·적재를 빼고도 해당 팀이 들어가거나 나올 수 없는 방문을 찾는다.
        for k, crew in enumerate(crews):
            eligible = {node for node, g in enumerate(groups, 1) if g['required'] in (None, crew['id'])}
            if unload_nodes:
                eligible.add(unload_nodes[0])
            terminal = end_nodes[k]
            if final_nodes:
                terminal = final_nodes[k]
                if tmat[terminal][end_nodes[k]] is None:
                    continue
            between = reachable(start_nodes[k], eligible) & reachable(terminal, eligible, reverse=True)
            road_reachable.update(r['id'] for node in between if node <= n_groups for r, _ in groups[node - 1]['members'])

    cap_max = max(float(c.get("capacity_m3", 8)) for c in crews)
    kcap_max = max(float(c.get("capacity_kg") or 0) for c in crews) if use_kg and all(float(c.get("capacity_kg") or 0) > 0 for c in crews) else 0
    for r in reqs:
        if r["id"] not in visited:
            vol, wkg = info[r["id"]]["m3"], info[r["id"]]["kg"]
            vehicle = by_crew.get(required_crew.get(r['id']))
            max_m3 = Decimal(str(vehicle.get('capacity_m3', 8) if vehicle else cap_max))
            max_kg = float(vehicle.get('capacity_kg') or 0) if vehicle else kcap_max
            disconnected = has_unreachable and r['id'] not in road_reachable
            oversize = vol > max_m3 or bool(max_kg and wkg > max_kg)  # 팀을 더하거나 미뤄도 들어가지 않아 날마다 이월된다
            reason = (f"적재 추정치({_load_text(vol)}m³)가 차량 1대 용량({_load_text(max_m3)}m³)보다 큼" if vol > max_m3
                      else f"무게 추정치({_load_text(wkg)}kg)가 차량 최대 적재 중량({_load_text(max_kg)}kg)보다 큼" if max_kg and wkg > max_kg
                      else ("도로 연결 불가: 마지막 수거 뒤 반입지 하차와 차고지 복귀를 마칠 수 없음" if final_nodes else
                            "도로 연결 불가: 가능한 수거팀의 출발지에서 방문한 뒤 종료지까지 운행할 수 없음") if disconnected
                      else f"적재 추정치({_load_text(vol)}m³)가 남은 차량 용량을 넘음" if vol > min(volume_caps) / 2 and not use_unload
                      else "도로 연결·근무시간·방문 약속 등 배정 조건을 함께 만족하는 노선을 찾지 못함" if has_unreachable
                      else "근무시간·방문 약속 시간 안에 들어가지 않음 (우선순위가 낮아 제외)")
            if r.get("must_today"):
                reason = "오늘 필수였지만 넣지 못함: " + reason.replace(" (우선순위가 낮아 제외)", "")
                if not disconnected and not oversize:
                    reason += " — 팀을 더하거나 다른 건을 미루세요"
            if oversize:
                reason += " — 이대로 두면 날마다 미배정으로 남습니다. 수량을 줄이고 나머지는 새 접수로 나누거나, 적재 용량이 더 큰 팀에 배정하세요"
            unassigned.append({"request_id": r["id"], "reason": reason, **({"must_today": True} if r.get("must_today") else {})})
    relaxed = not must_hard and any(v['must'] and v['members'][0][0]['id'] not in visited for v in visits)
    return {"routes": routes, "unassigned": unassigned, "matrix_source": source, "must_relaxed": relaxed,
            "summary": day_summary(info, crews, use_unload, max_unloads, brk, use_kg),
            "unload_site": unload_site if use_unload or final_unload else None, "end_site": end_site if use_end else None,
            **({"final_unload_return": True} if final_unload else {}),
            "uses_weight": use_kg, "tag_labels": TAG_LABEL,
            "matrix_info": matrix_info,
            "matrix_note": matrix_note(source, minfo)}
