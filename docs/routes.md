# PC 서버 API 경로 (역할 × 경로)

> 이 파일은 `python3 tools/gen_routes_doc.py` 가 `pc/dgpc/server.py` 의 경로 표(`@endpoint`)에서 만든다. 손으로 고치지 말 것.

- 주소 앞에 `/api/` 가 붙는다. 모든 API 요청에는 `X-DG-CSRF: 1` 머리글이 있어야 한다.
- **잠금**: `read` = 조회 전용 연결(잠금 없음, 쓰기 필요 시 잠금 잡고 다시) · `write` = DB 잠금 + 쓰기 연결 · `none` = 처리 함수가 스스로(잠금 밖 검증·계산, 반영만 잠금).
- **임시 비번**: ✓ 인 경로만 임시 비밀번호 상태(비밀번호 변경 전)에서 쓸 수 있다.
- **접속기록**: 경로에서 남기는 접속기록 동작(건수·메모만). 내보내기·인쇄·배차표·주소 검색은 업무 함수 안에서 남긴다.
- 경로 표에 없는 주소: 관리자, 또는 같은 방법·같은 첫 마디의 경로를 쓸 수 있는 역할은 404, 그 밖은 403.
- 새 경로 추가: `server.py` 의 `Handler` 안에 `@endpoint(방법, 경로, 역할 묶음, lock=…, access=…)` 처리 함수 하나 → 이 문서를 다시 만든다.
  역할 묶음: `ALL`=ADMIN·FIELD·INTAKE·LEAD, `VIEW`=ADMIN·INTAKE·LEAD, `WORK`=ADMIN·INTAKE, `CREW`=ADMIN·FIELD·INTAKE, `REVIEW`=ADMIN·LEAD, `ADMIN`=ADMIN, `SELF`=ADMIN·DONG·FIELD·INTAKE·LEAD.

## 로그인 전

| 방법 | 경로 | 설명 |
|---|---|---|
| GET | `state` | 설정 필요 여부·로그인 여부 |
| POST | `setup` | 첫 관리자 만들기(사용자가 없을 때만, 서버 PC 본체에서 접속했을 때만) |
| POST | `login` | 로그인(아이디별·PC별 실패 잠금) |
| POST | `logout` | 로그아웃(세션만 있으면) |

## GET

| 경로 | 관리자 | 접수 | 수거팀 | 팀장 | 지정 동 | 잠금 | 임시 비번 | 접속기록 | 설명 |
|---|---|---|---|---|---|---|---|---|---|
| `bootstrap` | ✓ | ✓ | ✓ | ✓ | ✓ | write | ✓ |  | 화면 시작 자료: 설정·팀·기기·오늘·나·수수료표·동·코드 목록. |
| `dong-work/followups` | ✓ | ✓ |  | ✓ | ✓ | write |  |  | 담당 범위의 후속조치 목록과 조회 조건. |
| `dong-work/followups/{id}` | ✓ | ✓ |  | ✓ | ✓ | write |  | VIEW | 접수별 후속조치·현장 결과·민원 및 배정 이력. |
| `dong-work` | ✓ | ✓ |  | ✓ | ✓ | write |  |  | 현재 허용된 동의 기준일 현황과 안전한 배정 정보. |
| `dong-work/performance` | ✓ | ✓ |  | ✓ | ✓ | write |  |  | 담당 범위의 기간별 수거 실적·업무강도와 배출표·수납 비교. |
| `dong-work/requests` | ✓ | ✓ |  | ✓ | ✓ | write |  | LIST | 현재 범위·기준일·처리 종류로 50건씩 접수 조회. |
| `dong-work/requests/{id}` | ✓ | ✓ |  | ✓ | ✓ | write |  | VIEW | 다른 동 접수의 원문을 포함하지 않는 상세 권한 검사. |
| `dong-work/requests/{id}/nearby` | ✓ | ✓ |  | ✓ | ✓ | write |  | LIST |  |
| `dong-work/duplicates` | ✓ | ✓ |  | ✓ | ✓ | write |  | SEARCH | 허용 범위 안의 접수만 중복 후보로 제공(다른 PC에서 받은 접수 포함). |
| `dong-work/dong-detect` | ✓ | ✓ |  | ✓ | ✓ | write |  |  | 주소에서 행정동을 판별하고 담당 범위 안의 후보만 제공. |
| `dong-work/geocode` | ✓ | ✓ |  | ✓ | ✓ | write |  |  | 선택 동을 검사한 뒤 공개 주소 자료의 위치 찾기(외부 호출 없음). |
| `dong-work/assignments` | ✓ | ✓ |  | ✓ | ✓ | write |  |  | 선택 범위의 배정만 표시하고 혼합 배정은 shared로 안내. |
| `dong-work/summary.csv` | ✓ | ✓ |  | ✓ | ✓ | write |  |  | 주민 정보 없는 동별 현황 CSV. |
| `calendar` | ✓ | ✓ |  | ✓ |  | read |  |  | 수거 가능일 달력(수용량·휴무일). |
| `dong-detect` | ✓ | ✓ |  | ✓ |  | read |  |  | 주소로 행정동 찾기 + 주소 경고. |
| `dongs` | ✓ | ✓ |  | ✓ |  | read |  |  | 행정동 목록. |
| `holidays` | ✓ | ✓ |  | ✓ |  | read |  |  | 휴무일 목록. |
| `requests/import-template` | ✓ | ✓ | ✓ | ✓ |  | read |  |  | 접수 일괄 등록 CSV 서식. |
| `audit.csv` | ✓ |  |  | ✓ |  | read |  |  | 변경 이력 CSV. |
| `stats` | ✓ | ✓ |  | ✓ |  | read |  |  | 통계. |
| `reports/daily` | ✓ | ✓ |  | ✓ |  | read |  |  | 일일 작업일지 집계(원자료 변경 없음). |
| `reports/monthly` | ✓ | ✓ |  | ✓ |  | read |  |  | 월보 집계(원자료 변경 없음). |
| `reports/daily.csv` | ✓ | ✓ |  | ✓ |  | read |  | EXPORT | 개인정보 없는 일일 작업일지 전체 집계 CSV. |
| `reports/monthly.csv` | ✓ | ✓ |  | ✓ |  | read |  | EXPORT | 개인정보 없는 월보 전체 집계 CSV. |
| `label-usage` | ✓ | ✓ |  | ✓ |  | read |  |  | 수거 수량 기준 배출표 사용 장수 자동 집계(전체 기간 누적). |
| `reports/forms` | ✓ | ✓ |  | ✓ |  | read |  |  | 동별 원본 서식의 실제 수거·재고 집계 미리보기(개인정보 제외). |
| `label-auto` | ✓ | ✓ |  | ✓ |  | read |  |  | 동별 배출표 자동 배정·부족 장수와 재고 조회. |
| `numbered-labels` | ✓ | ✓ |  | ✓ |  | read |  |  | 숫자 배출표 재고 원장. |
| `numbered-labels/{id}/history` | ✓ | ✓ |  | ✓ |  | read |  |  | 숫자 배출표 최근 변경 이력. |
| `pilot` | ✓ | ✓ |  | ✓ |  | read |  |  | 시범 운영 비교 설정·보고. |
| `pilot.csv` | ✓ | ✓ |  | ✓ |  | read |  |  | 시범 운영 비교 CSV. |
| `stats.csv` | ✓ | ✓ |  | ✓ |  | read |  |  | 통계 CSV(종류별). |
| `geocode` | ✓ | ✓ |  | ✓ |  | read |  |  | 주소 자료로 좌표 찾기. |
| `addr-search` | ✓ | ✓ |  | ✓ |  | read |  |  | PC 주소 자료 검색. |
| `juso-search` | ✓ | ✓ |  |  |  | read |  |  | 행안부 주소 검색(서버가 대신 물음). 검색어는 로그·접속기록에 남기지 않는다. |
| `juso-coord` | ✓ | ✓ |  |  |  | read |  |  | 행안부 검색 결과의 출입구 좌표: 이 PC 주소 위치 자료 먼저(외부 전송 없음), 없고 좌표 승인키가 있으면 행안부 좌표 API. |
| `privacy` | ✓ |  |  | ✓ |  | read |  |  | 개인정보 파기 미리보기·이력·보유기간·백업 상태. |
| `access` | ✓ |  |  | ✓ |  | read |  |  | 접속기록 조회. |
| `access.csv` | ✓ |  |  | ✓ |  | read |  |  | 접속기록 CSV. |
| `access/status` | ✓ |  |  | ✓ |  | read |  |  | 접속기록 월 점검 상태. |
| `integrity` | ✓ |  |  | ✓ |  | read |  |  | 무결성 빠른 검사(검사점부터 새 행만). 전체 검사는 POST integrity/full (백그라운드 작업). |
| `jobs/{id}` | ✓ | ✓ | ✓ | ✓ |  | read |  |  | 백그라운드 작업 상태(본인 작업만, 관리자는 전부). |
| `imports/recent` | ✓ | ✓ | ✓ | ✓ |  | read |  |  | 최근 가져오기(수거팀은 자기 팀 휴대폰만). |
| `imports/{id}/field-review` | ✓ | ✓ |  | ✓ |  | read |  |  | 가져온 현장 접수·추가 품목 확인(사무실 조회 전용, 개인정보 본문 제외). |
| `pending` | ✓ | ✓ |  | ✓ |  | read |  |  | 처리할 일(대시보드). |
| `readiness` | ✓ | ✓ |  | ✓ |  | read |  |  | 운영 준비 점검. |
| `ops-status` | ✓ | ✓ |  | ✓ |  | read |  |  | 예약 작업 마지막 실행. |
| `diag` | ✓ |  |  |  |  | read |  |  | 진단(DB 크기·표 건수·예약 작업). |
| `assign/current` | ✓ | ✓ |  | ✓ |  | read |  |  | 그날 확정 배정. |
| `requests/{id}/notice` | ✓ | ✓ | ✓ | ✓ |  | read |  |  | 주민 안내 글(이름·연락처·주소 없음). |
| `backup-status` | ✓ |  |  | ✓ |  | read |  |  | 자동 백업 상태. |
| `revenue` | ✓ | ✓ |  | ✓ |  | read |  |  | 세입 일계표·월계표. |
| `revenue.csv` | ✓ | ✓ |  | ✓ |  | read |  |  | 세입 CSV. |
| `recon-template` | ✓ | ✓ |  | ✓ |  | read |  |  | 대사(납부 자료) CSV 서식. |
| `recon-history` | ✓ | ✓ |  | ✓ |  | read |  |  | 대사 가져오기 이력. |
| `recon-exceptions` | ✓ | ✓ |  | ✓ |  | read |  |  | 대사 불일치 목록(반입·처리 상태별). |
| `recon-exceptions/{id}` | ✓ | ✓ |  | ✓ |  | read |  |  | 대사 불일치 건과 처리 이력. |
| `refunds` | ✓ | ✓ |  | ✓ |  | read |  |  | 환불 목록. |
| `addr-stats` | ✓ |  |  | ✓ |  | read |  |  | 주소 자료 건수. |
| `fee-table` | ✓ | ✓ | ✓ | ✓ |  | read |  |  | 운영 수수료표 상태·검토 행·개정 목록. |
| `me` | ✓ | ✓ | ✓ | ✓ | ✓ | write | ✓ |  | 나(사용자·역할·화면 설정). |
| `users` | ✓ |  |  | ✓ |  | read |  |  | 사용자 목록. |
| `backups` | ✓ |  |  |  |  | read |  |  | 백업 파일 목록. |
| `photo-purge` | ✓ |  |  |  |  | read |  |  | 사진 정리 대상 미리보기. |
| `audit` | ✓ |  |  | ✓ |  | read |  |  | 변경 이력 조회. |
| `requests` | ✓ | ✓ | ✓ | ✓ |  | read |  | LIST | 접수 검색(수거팀 계정: 자기 팀에 배정된 접수만). |
| `requests/{id}` | ✓ | ✓ | ✓ | ✓ |  | read |  | VIEW | 접수 상세. |
| `requests/{id}/nearby` | ✓ | ✓ | ✓ | ✓ |  | write |  | LIST |  |
| `duplicates` | ✓ | ✓ |  | ✓ |  | read |  | SEARCH | 중복 후보(전화·주소). 다른 PC에서 받은 접수에는 peer_id·source_label이 있다. |
| `batches` | ✓ | ✓ | ✓ | ✓ |  | read |  | LIST | 그날 배정 목록(수거팀은 자기 팀만). |
| `conflicts` | ✓ | ✓ |  | ✓ |  | read |  | LIST | 충돌함(현장 접수·정정 요청 원문 = 개인정보 포함). |
| `field-intakes` | ✓ | ✓ |  | ✓ |  | read |  | SEARCH | 현장 접수 확인 목록. |
| `close` | ✓ | ✓ | ✓ | ✓ |  | read |  | LIST | 마감 점검 요약(수거팀은 자기 팀 범위). |
| `registration-qr` | ✓ |  |  |  |  | read |  |  | 기기 등록 QR 이미지. |
| `unloads` | ✓ | ✓ | ✓ | ✓ |  | read |  |  | 그날 하차 기록(수거팀은 자기 팀만). |
| `volumes` | ✓ | ✓ |  | ✓ |  | read |  |  | 품목별 부피·무게의 기준과 보정값. all=1은 수수료표 전체. |
| `load-check` | ✓ | ✓ |  | ✓ |  | read |  |  | 적재 점검(기간). |
| `fee-usage` | ✓ | ✓ | ✓ | ✓ |  | read |  |  | 자주 쓴 품목. |
| `qrtests` | ✓ | ✓ | ✓ | ✓ |  | read |  |  | QR 실측 목록. |
| `photo/{id}` | ✓ | ✓ | ✓ | ✓ |  | read |  | PHOTO | 현장 사진(수거팀은 자기 팀 접수만). |
| `devices/approval/status` | ✓ |  |  |  |  | read |  |  | 현재 관리자의 새 기기 승인용 인증 앱 설정 여부. |
| `peer/status` | ✓ |  |  |  |  | read |  |  | 기관망 연결 상태와 이 PC의 공개 연결 카드. |
| `peer/pair` | ✓ |  |  |  |  | write |  |  | 이 업무 PC의 현재 관리자에게 번호 연결 진행 상태를 보여준다. |
| `peer/local-addresses` | ✓ |  |  |  |  | read |  |  | 이 PC의 동기화에 사용할 수 있는 기관망 인터페이스 이름과 IPv4 주소. |
| `peer/records` | ✓ | ✓ |  | ✓ | ✓ | write |  | LIST | 계정과 이 PC의 권한 안에서 상대가 보낸 접수를 조회한다. |
| `peer/record` | ✓ | ✓ |  | ✓ | ✓ | write |  | VIEW | 원본 PC·수신 버전이 표시된 접수 상세. |
| `peer/actions` | ✓ | ✓ |  | ✓ | ✓ | write |  | LIST | 담당 범위에 들어오는 업무 요청과 원본 PC의 처리 결과. |
| `road-rules` | ✓ |  |  |  |  | read |  |  | 동봉 도로 정보의 사용 가능 여부, 적용·이전 버전과 미리보기. |
| `road-rules/roads` | ✓ |  |  |  |  | read |  |  | 지도 선택 위치 주변의 등록 가능 도로 구간. |

## POST

| 경로 | 관리자 | 접수 | 수거팀 | 팀장 | 지정 동 | 잠금 | 임시 비번 | 접속기록 | 설명 |
|---|---|---|---|---|---|---|---|---|---|
| `dong-work/followups/{id}` | ✓ | ✓ |  |  | ✓ | write |  |  | 접수별 후속조치 저장·담당 변경·완료. |
| `dong-work/followups/{id}/revisit` | ✓ | ✓ |  |  | ✓ | write |  |  | 담당 범위 접수에 기존 재방문 약속 반영. |
| `dong-work/requests` | ✓ | ✓ |  |  | ✓ | write |  |  | 현재 담당 동으로 접수 등록(멱등 재시도도 최신 범위 검사). |
| `dong-work/requests/{id}` | ✓ | ✓ |  |  | ✓ | write |  |  | 원래 동과 이동할 동을 모두 검사한 접수 수정. |
| `dong-work/requests/{id}/cancel` | ✓ | ✓ |  |  | ✓ | write |  |  | 담당 접수만 버전·사유 코드 계약으로 취소. |
| `dong-work/requests/{id}/collection` | ✓ | ✓ |  |  | ✓ | write |  |  | 현재 담당 동 접수의 PC 직접 수거 입력(멱등 재시도 전에도 범위 검사). |
| `dong-work/route` | ✓ | ✓ |  |  | ✓ | none |  |  | 준비만 잠금, 노선 계산은 잠금 밖, 반환 직전 최신 범위 재검사. |
| `dong-work/assign` | ✓ | ✓ |  |  | ✓ | write |  |  | 최신 계정·동·예정일·계산 기준·혼합 배정을 검사한 명시적 확정. |
| `reports/forms/download` | ✓ | ✓ |  |  |  | write |  |  | 개인정보를 포함한 원본 XLSX 월보·ODT 일일 대장 내려받기. |
| `label-auto/sync` | ✓ | ✓ |  |  |  | write |  |  | 확정 수거량을 동별 입고 번호에 자동 배정. |
| `label-auto/confirm` | ✓ | ✓ |  |  |  | write |  |  | 접수·수거일의 실물 배출표 확인 후 같은 수거 기록에 번호를 배정. |
| `numbered-labels/stock-dong` | ✓ | ✓ |  |  |  | write |  |  | 기존 번호 구간의 재고 동·수령일 지정. |
| `numbered-labels/receive` | ✓ | ✓ |  |  |  | write |  |  | 숫자 배출표 구간 입고. |
| `numbered-labels/distribute` | ✓ | ✓ |  |  |  | write |  |  | 숫자 배출표 구간 배부. |
| `numbered-labels/{id}/use` | ✓ | ✓ |  |  |  | write |  |  | 유효 접수·품목에 숫자 배출표 사용. |
| `numbered-labels/{id}/void` | ✓ | ✓ |  |  |  | write |  |  | 사유를 남기고 숫자 배출표 무효. |
| `numbered-labels/{id}/print` | ✓ | ✓ |  | ✓ |  | write |  |  | 번호 확인용 표지 출력. 배출표 상태는 변경하지 않는다. |
| `import/result` | ✓ | ✓ | ✓ |  |  | none |  |  | 휴대폰 결과 파일 가져오기(수거팀은 자기 팀 휴대폰 파일만). |
| `import/photos` | ✓ | ✓ | ✓ |  |  | none |  |  | 휴대폰 사진 묶음 가져오기. |
| `import/solo` | ✓ | ✓ |  |  |  | none |  |  | 단독 휴대폰 백업 옮기기(접수를 만든다). PBKDF2 60만 회는 잠금 밖. |
| `import/field-intakes` | ✓ | ✓ |  |  |  | none |  |  | 배차 없는 휴대폰의 현장 접수 파일을 미리 보거나 확인한 내용만 미배정 접수로 반영. |
| `requests/import` | ✓ | ✓ |  |  |  | none |  |  | 접수 CSV 일괄 등록(preview=1 은 조회 전용 연결에서 미리보기). |
| `recon` | ✓ | ✓ |  |  |  | none |  |  | 세외수입 납부 자료 대사(preview=1 은 미리보기). |
| `recon-exceptions/{id}` | ✓ | ✓ |  |  |  | write |  |  | 대사 불일치 검토 상태·근거 기록. |
| `addr-import` | ✓ |  |  |  |  | none |  |  | 주소 자료 가져오기(큰 파일 읽기는 잠금 밖). |
| `external/test` | ✓ |  |  |  |  | none |  |  | 외부 서비스 연결 시험(잠금 밖). |
| `vworld/locate` | ✓ | ✓ |  |  |  | none |  |  | VWorld 위치 참고 조회. 결과 비저장, 외부 호출은 잠금 밖, 전후 세션 재검사. |
| `route` | ✓ | ✓ |  |  |  | none |  | LIST | 노선 계산과 확정 배정 변경 검토(OR-Tools·카카오 길찾기는 잠금 밖). |
| `route-path` | ✓ | ✓ | ✓ | ✓ |  | none |  |  | 지도 방문 순서의 로컬 OSRM 형상·거리 조회. 동봉과 지정 주소 모두 루프백만 사용. |
| `backup` | ✓ |  |  |  |  | none |  |  | 수동 백업(백그라운드 작업). |
| `backup/auto` | ✓ |  |  |  |  | none |  |  | 자동 백업 지금 실행(백그라운드 작업). |
| `backup/retention` | ✓ |  |  |  |  | none |  |  | 백업 보관 정리(백그라운드 작업). |
| `privacy/purge` | ✓ |  |  |  |  | none |  |  | 개인정보 파기(백그라운드 작업). |
| `photo-purge` | ✓ |  |  |  |  | none |  |  | 사진 보관 기간 정리(백그라운드 작업). |
| `refunds/sync` | ✓ |  |  |  |  | none |  |  | 자동 환불 건 맞추기(백그라운드 작업). |
| `integrity/full` | ✓ |  |  |  |  | none |  |  | 무결성 전체 검사(백그라운드 작업). |
| `requests` | ✓ | ✓ |  |  |  | write |  |  | 접수 등록(client_req_id 로 한 번만). |
| `requests/bulk` | ✓ | ✓ |  |  |  | write |  |  | 일괄 처리: 예정일 변경·취소·동 지정. |
| `requests/export` | ✓ | ✓ |  |  |  | write |  |  | 고른 접수 CSV(개인정보 포함은 접수 담당자·관리자만). |
| `requests/print` | ✓ | ✓ |  |  |  | write |  |  | 고른 접수 인쇄(잠깐 쓰는 인쇄 번호). |
| `requests/{id}/reduction` | ✓ | ✓ |  |  |  | write |  |  | 감면 지정·해제. |
| `requests/{id}/receipt-print` | ✓ | ✓ |  |  |  | write |  |  | 접수증 인쇄. |
| `requests/labels` | ✓ | ✓ |  |  |  | write |  |  | 배출 표지 인쇄. |
| `stats/print` | ✓ | ✓ |  | ✓ |  | write |  |  | 월보 인쇄. |
| `reports/print` | ✓ | ✓ |  | ✓ |  | write |  |  | 일일 작업일지·월보 기본 서식 인쇄. 마감·이월을 수행하지 않는다. |
| `access/check` | ✓ |  |  | ✓ |  | write |  |  | 접속기록 월 점검 기록. |
| `refunds/request` | ✓ | ✓ |  |  |  | write |  |  | 환불 신청. |
| `refunds/{id}/approve` | ✓ |  |  | ✓ |  | write |  |  | 환불 결재(승인). |
| `refunds/{id}/reject` | ✓ |  |  | ✓ |  | write |  |  | 환불 결재(반려). |
| `refunds/{id}/pay` | ✓ | ✓ |  |  |  | write |  |  | 환불 지급 기록. |
| `refunds/{id}/void` | ✓ | ✓ |  |  |  | write |  |  | 환불 취소. |
| `backup-key` | ✓ |  |  |  |  | write |  |  | 자동 백업 키 쌍 만들기(개인키는 한 번만 내려줌). |
| `backups/verify-auto` | ✓ |  |  |  |  | write |  |  | 자동 백업 파일 열어 확인. |
| `requests/{id}` | ✓ | ✓ |  |  |  | write |  |  | 접수 수정(이전 내용은 버전으로). |
| `requests/{id}/field-check` | ✓ | ✓ |  |  |  | write |  |  | 현장 접수 확인. |
| `requests/{id}/collection` | ✓ | ✓ |  |  |  | write |  |  | 실제 수거일·품목별 추가 수거량 입력과 배출표 자동 배정을 함께 저장. |
| `requests/{id}/cancel` | ✓ | ✓ |  |  |  | write |  |  | 접수 취소(사유 코드). |
| `requests/{id}/contacts` | ✓ | ✓ |  |  |  | write |  |  | 민원·통화 기록. |
| `requests/{id}/location` | ✓ | ✓ |  |  |  | write |  |  | 위치 직접 지정. |
| `assign` | ✓ | ✓ |  |  |  | write |  |  | 배정 확정. |
| `assign/edit` | ✓ | ✓ |  |  |  | write |  |  | 순서 유지 재계산으로 검토한 확정 배정 변경 반영. |
| `imports/{id}/confirm` | ✓ | ✓ | ✓ |  |  | write |  |  | 휴대폰 반영 확인(수거팀은 자기 팀 휴대폰만). |
| `conflicts/bulk` | ✓ | ✓ |  |  |  | write |  |  | 충돌 일괄 처리(접수별·가져오기별). |
| `bundles` | ✓ | ✓ |  |  |  | write |  |  | 휴대폰 목록 묶음 만들기. |
| `bundles/{id}/receipt` | ✓ | ✓ |  |  |  | write |  |  | 휴대폰 수신 확인 코드. |
| `guest-lists` | ✓ | ✓ |  |  |  | write |  |  | 등록하지 않은 휴대폰에서 조회할 배차 목록 QR을 발급한다. |
| `guest-work-lists` | ✓ | ✓ |  |  |  | write |  |  | 기기 연결 없이 사용할 팀별 현장 업무 QR을 발급한다. |
| `guest-work-preview` | ✓ | ✓ |  |  |  | write |  |  | 수거팀의 현장 결과 파일과 현재 배차를 대조해 미리 본다. |
| `guest-work-apply` | ✓ | ✓ |  |  |  | write |  |  | 담당자가 검토한 현장 결과를 현재 배차에 한 번 반영한다. |
| `conflicts/{id}` | ✓ | ✓ |  |  |  | write |  |  | 충돌 하나 처리. |
| `pilot` | ✓ | ✓ |  |  |  | write |  |  | 시범 운영 비교 설정 저장. |
| `close` | ✓ | ✓ |  |  |  | write |  |  | 마감 기록(담당자). |
| `close/backup` | ✓ | ✓ |  |  |  | write |  |  | 단독 마감 회차의 자동 백업 다시 시도(마감·이월은 새로 만들지 않음). |
| `close/approve` | ✓ |  |  | ✓ |  | write |  |  | 마감 확인(팀장). |
| `dongs` | ✓ |  |  |  |  | write |  |  | 행정동 저장. |
| `dongs/order` | ✓ |  |  |  |  | write |  |  | 관리자가 전체 행정동의 직제순을 한 번에 저장. 기존 순서와 다르면 충돌 반환. |
| `dongs/centers` | ✓ |  |  |  |  | write |  |  | 관리자가 담당팀이 연결된 동의 비어 있는 차고지만 공식 행정복지센터로 보충. |
| `dongs/{id}/delete` | ✓ |  |  |  |  | write |  |  | 행정동 지우기. |
| `holidays` | ✓ |  |  |  |  | write |  |  | 휴무일 추가. |
| `holidays/{id}/delete` | ✓ |  |  |  |  | write |  |  | 휴무일 지우기. |
| `crews` | ✓ |  |  |  |  | write |  |  | 수거팀 저장. |
| `crews/{id}/delete` | ✓ |  |  |  |  | write |  |  | 수거팀 삭제 및 기존 배차·하차 이력 보존. |
| `devices/register` | ✓ |  |  |  |  | write |  |  | 휴대폰 등록(지문 확인 대기). |
| `devices/approval/setup/start` | ✓ |  |  |  |  | write |  |  | 관리자 비밀번호 확인 후 인증 앱 등록 QR 발급. |
| `devices/approval/setup/finish` | ✓ |  |  |  |  | write |  |  | 인증 앱 연결을 확인하고 일회용 복구코드를 처음 한 번 표시. |
| `devices/pair/start` | ✓ |  |  |  |  | none |  |  | 휴대폰 6자리 등록에 사용할 일회용 QR 만들기. |
| `devices/pair/{id}/confirm` | ✓ |  |  |  |  | none |  |  | 휴대폰의 기기 서명과 등록번호를 대조하고 새 수거폰은 관리자 승인 대기로 등록. |
| `devices/pair/{id}/cancel` | ✓ |  |  |  |  | none |  |  | 간편 등록 QR과 일회용 번호 사용 중단. |
| `devices/{id}/confirm` | ✓ |  |  |  |  | write |  |  | 새 수거폰을 관리자 비밀번호와 인증 앱 번호로 승인. |
| `devices/{id}/status` | ✓ |  |  |  |  | write |  |  | 휴대폰 상태(분실·중지). |
| `requests/{id}/link` | ✓ | ✓ |  |  |  | write |  |  | 유사 품목 연결. |
| `links/{id}/void` | ✓ | ✓ |  |  |  | write |  |  | 유사 품목 연결 취소. |
| `requests/{id}/payments` | ✓ | ✓ |  |  |  | write |  |  | 수납·환불 기록. |
| `payments/{id}/void` | ✓ | ✓ |  |  |  | write |  |  | 수납 기록 취소. |
| `unloads` | ✓ | ✓ | ✓ |  |  | write |  |  | 하차 기록(수거팀은 자기 팀만). |
| `volumes` | ✓ |  |  |  |  | write |  |  | 품목 한 단위의 부피·무게 보정 저장 또는 개별 복원. |
| `qrtest` | ✓ | ✓ | ✓ |  |  | write |  |  | QR 실측 시험 만들기. |
| `qrtest/{id}/result` | ✓ | ✓ | ✓ |  |  | write |  |  | QR 실측 결과 기록. |
| `users` | ✓ |  |  |  |  | write |  |  | 사용자 만들기(임시 비밀번호). |
| `users/{id}/dongs` | ✓ |  |  |  |  | write |  |  | 동 담당자 계정의 한 개·여러 담당 동 지정(기존 세션에도 즉시 적용). |
| `users/{id}/crew` | ✓ |  |  |  |  | write |  |  | 수거팀 계정의 팀 연결(열린 세션에도 바로 반영). |
| `users/{id}/active` | ✓ |  |  |  |  | write |  |  | 사용자 사용·중지(중지하면 세션 끊음). |
| `users/{id}/password` | ✓ |  |  |  |  | write |  |  | 임시 비밀번호 다시 정하기(세션 끊음). |
| `geocode/missing` | ✓ | ✓ |  |  |  | write |  |  | 좌표 없는 접수에 주소 자료로 좌표 채우기. |
| `fee-revisions` | ✓ |  |  |  |  | write |  |  | 수수료표 개정안 작성(관리자). |
| `fee-revisions/{id}/approve` | ✓ | ✓ |  |  |  | write |  |  | 수수료표 개정 승인(작성자 아닌 담당자). |
| `fee-revisions/{id}/reject` | ✓ | ✓ |  |  |  | write |  |  | 수수료표 개정 반려. |
| `backups/verify` | ✓ |  |  |  |  | write |  |  | 수동 백업 파일 열어 확인. |
| `prefs` | ✓ | ✓ | ✓ | ✓ | ✓ | write | ✓ |  | 본인 화면 설정(테마·글자 크기). |
| `password` | ✓ | ✓ | ✓ | ✓ | ✓ | write | ✓ |  | 본인 비밀번호 변경(이 계정의 다른 세션은 끊음). |
| `peer/pair` | ✓ |  |  |  |  | write |  |  | 기관망에서 번호로 PC 연결을 요청·수신하거나 양쪽 번호 대조 후 이 PC의 공유 범위를 승인한다. |
| `peer/config` | ✓ |  |  |  |  | none |  |  | 이 PC의 동기화 수신 주소와 담당 범위를 설정하거나 사용을 중지한다. |
| `peer/auto-introduce` | ✓ |  |  |  |  | write |  |  | 이 PC가 직접 동기화한 지점들의 공개 연결카드 자동 소개를 켜거나 끈다. |
| `peer/introduce` | ✓ |  |  |  |  | write |  |  | 선택한 두 지점에 서로의 공개 연결카드를 소개하거나 소개를 철회한다. |
| `peer/intro-dismiss` | ✓ |  |  |  |  | write |  |  | 이 PC에 도착한 지점 소개를 거절한다. |
| `peer/approve` | ✓ |  |  |  |  | write |  |  | 상대 인증서를 확인하고 공유할 행정동 범위를 지정한다. |
| `peer/remove` | ✓ |  |  |  |  | write |  |  | 상대 PC의 권한을 회수하고 보관하던 상대 사본을 정리한다. |
| `peer/sync` | ✓ |  |  |  |  | none |  |  | 선택한 상대에게서 변경분을 지금 가져온다. |
| `peer/retire` | ✓ |  |  |  |  | write |  |  | 취소·정산된 중복 접수의 원본을 확인하고 이 PC의 동기화 집계에서 제외한다. |
| `peer/action` | ✓ | ✓ |  |  | ✓ | write |  |  | 다른 PC의 접수에 대해 원본 담당자가 검토할 업무 요청을 남긴다. |
| `peer/decision` | ✓ | ✓ |  | ✓ | ✓ | write |  |  | 원본 PC의 담당 권한과 업무 버전을 다시 확인한 뒤 요청을 결정한다. |
| `settings` | ✓ |  |  |  |  | write |  |  | 설정 저장 → 새 설정 묶음. |
| `road-rules/preview` | ✓ |  |  |  |  | none |  |  | 시험 도로망에서 통행 방향의 적용 전후를 비교하는 작업. |
| `road-rules/apply` | ✓ |  |  |  |  | none |  |  | 검증한 도로망으로 전환하는 작업. |
| `road-rules/rollback` | ✓ |  |  |  |  | none |  |  | 이전에 사용한 도로망으로 복원하는 작업. |

경로 214개 (로그인 전 4개 제외).
