# 품목별 적재량 보정 구현 계획

**목표**　PC에서 모든 품목 규격을 검색하고, 실측한 부피(m³)와 무게(kg)를 독립적으로 배차 계산에 적용한다.

**구조**　기존 품목 ID 및 부피 설정을 유지하고 같은 방식으로 중량 설정을 추가한다. 설정 화면은 필터와 수량을 브라우저에서 처리한다. 저장과 기준값 복원은 서버에서 검증한다. Python·SQLite·OR-Tools와 기존 PC 자바스크립트 화면을 사용한다.

1. `tests/test_item_load_api.py`에서 미사용 품목 조회, 무게만 저장, 한 항목 복원, 실패 시 전체 취소 및 오래된 화면 저장을 재현한다. `pc/dgpc/fees.py`, `settings.py`, `service.py`, `server.py`의 품목 설정 경로를 수정한다. `GET volumes?all=1`은 품목별 기본값, 보정값, 단위, 분류, 자주 사용 여부를 제공한다. `POST volumes`에서 생략한 값은 유지하고 명시한 null은 복원한다. `python tests/test_item_load_api.py`로 검사한다.
2. `tests/test_item_load_routing.py`에서 소수점 중량이 차량 한도를 넘는 접수, 중간 하차, 기존 부피 보정을 비교한다. `pc/dgpc/routing.py`의 품목 중량, 물량 합계, 초기 적재, 하차·종료 및 차량 한도가 같은 단위를 사용하도록 한다. `python tests/test_item_load_routing.py`와 `python tests/test_auto_unloads.py`를 실행한다.
3. `pc/dgpc/server.py`, `dong_work.py`, `assign.py`에서 본청·동별 노선, 계산 입력 확인, 하차 실적 비교에 두 설정을 전달한다. 임시 장부로 계산한 후 보정값을 바꿔 미리보기와 재계산을 확인한다.
4. `pc/ui/screens/settings.js`의 한도 화면에서 모든 규격 검색, 한 단위의 기준·보정값, 수량별 미리보기, 개별 복원 및 재시도를 구현한다. 기존 PC 화면의 품목과 단위 표기를 사용하고 키보드와 좁은 화면에서도 편집할 수 있도록 한다. `tests/test_item_load_ui.py`와 기존 PC 화면 시험에서 저장 전후 및 재접속을 검사한다.
5. 운영매뉴얼과 생성 문서, 버전 표기를 맞추고 PC 회귀 시험, 별도 시험 장부를 사용한 Windows 실행 파일 및 배포 ZIP의 파일 지문을 확인한다.
