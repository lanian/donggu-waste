"""PC 업무 모듈 계층 검사: 모듈 맨 위 import 는 아래 계층만, 위 계층은 등록된 늦은 import(함수 안)로만 부른다.

계층의 정본은 pc/dgpc/service.py docstring 이다. 모듈을 새로 만들거나 import 를 바꾸면 이 표(LAYERS)와
docstring 을 함께 고친다. 등록되지 않은 모듈이 있거나 위 계층을 부르면 실패한다.
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "pc" / "dgpc"

# 아래 → 위. 같은 단계끼리는 맨 위 import 로 서로 부르지 않는다.
LAYERS = [
    ["settings", "paths", "geo", "dong_defaults", "dispatch_print_map", "print_html", "osrm", "peer_numbers", "peer_transport"],
    ["store", "peer_network", "peer_pair_wire"],
    ["core"],
    ["close_receipt_store", "peer_introductions", "dispatch_review"],
    ["close_receipt_recovery"],
    ["close_receipt_sync"],
    ["close_receipt_view"],
    ["fees", "external", "peer_close"],
    ["derive", "routing"],
    ["collection", "payments", "devices", "users", "auditlog", "addresses", "peer_records"],
    ["area", "finance", "label_auto", "photos", "dong_centers", "route_depots", "form_files", "device_approval", "dong_workload"],
    ["numbered_labels", "official_forms"],
    ["intake"],
    ["results"],
    ["privacy", "pc_collection"],
    ["assign", "backup"],
    ["close", "reports", "guest_list"],
    ["config", "guest_work", "operation_print"],
    ["addrsearch", "vworld", "field_intake_file"],
    ["dong_work"],
    ["followups", "dong_performance"],
    ["peer_actions"],
    ["peer_sync"],
    ["peer_pairing"],
    ["service"],
    ["ops"],
    ["server"],
]

# 위 계층을 함수 안에서 늦게 부르는 허용 목록 (모듈 → 부르는 모듈). 순환을 피하려는 것이므로 늘릴 때 이유를 적는다.
LAZY_UP = {
    "store": {"derive", "dong_defaults", "peer_records", "peer_sync", "privacy", "core", "peer_introductions",
              "finance",  # v23에서 과거 정정된 환불·수납 대기액을 한 번 재집계
              "dispatch_review",  # v23에서 기존 배차 확정 뒤 변경된 방문을 한 번 대조
              "close_receipt_recovery", "close_receipt_store", "close_receipt_sync"},  # 구조 이전과 복원 시 장부·확인증 대조
    "peer_transport": {"peer_pair_wire"},  # 번호로 연결할 때만 전용 메시지 형식 사용
    "close_receipt_store": {"peer_close"},  # 동 마감 원본을 읽어 서명할 때만 필요
    "close_receipt_sync": {"peer_close"},  # 확인증을 동기화할 때 마감 담당 범위 대조
    "close_receipt_view": {"peer_close"},  # 조회 시 현재 공유 동과 집계 확인
    "peer_sync": {"peer_pairing"},  # 동기화 수신기에서 첫 연결 요청도 처리
    "derive": {"collection"},  # 이벤트 순서(event_order)
    "area": {"dong_centers", "route_depots", "routing"},  # 동 변경 때 센터·차고지·노선 갱신
    "dong_centers": {"area"},
    "route_depots": {"area"},
    "label_auto": {"numbered_labels"},  # 배출표 자동 배정 ⇄ 번호 재고
    "form_files": {"official_forms"},  # 원본 서식 ⇄ 번호 구간
    "intake": {"pc_collection"},  # 접수 상세의 PC 직접 수거 표시
    "assign": {"area", "pc_collection", "routing"},
    "pc_collection": {"intake", "results"},
    "config": {"vworld"},
    "vworld": {"addrsearch"},
    "ops": {"server"},
}

passed = 0


def ok(cond, msg):
    global passed
    if not cond:
        raise SystemExit(f"  ✗ {msg}")
    passed += 1
    print(f"  ✓ {msg}")


def module_imports(source):
    """절대·상대 경로 모두 검사한다. 맨 위 if·try·클래스의 들여쓰기는 지연 호출이 아니다."""
    top, lazy = set(), set()

    def visit(node, inside=False):
        names = []
        if isinstance(node, ast.ImportFrom):
            if node.level == 1:
                names = [node.module.split(".")[0]] if node.module else [a.name for a in node.names]
            elif node.module == "dgpc":
                names = [a.name for a in node.names]
            elif (node.module or "").startswith("dgpc."):
                names = [node.module.split(".")[1]]
        elif isinstance(node, ast.Import):
            names = [a.name.split(".")[1] for a in node.names if a.name.startswith("dgpc.")]
        (lazy if inside else top).update(names)
        inside = inside or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for child in ast.iter_child_nodes(node):
            visit(child, inside)

    visit(ast.parse(source))
    return top, lazy


def imports(path: Path):
    return module_imports(path.read_text(encoding="utf-8"))


ok(module_imports("if True:\n from . import core as C\nasync def run():\n from .reports import STATUS_LABEL")
   == ({"core"}, {"reports"}), "상대 참조와 함수 내부 지연 호출을 구분")


rank = {m: i for i, layer in enumerate(LAYERS) for m in layer}
modules = {p.stem for p in PKG.glob("*.py") if p.stem != "__init__"}
ok(len(rank) == sum(map(len, LAYERS)), "한 모듈은 한 계층에만 등록")
ok(not (modules - rank.keys()), f"모든 업무 모듈이 계층표에 있음 (빠짐: {sorted(modules - rank.keys())})")
ok(not (rank.keys() - modules), f"계층표에 없는 모듈 이름 없음 (남음: {sorted(rank.keys() - modules)})")

for m in sorted(modules):
    top, lazy = imports(PKG / f"{m}.py")
    top &= modules
    lazy = (lazy & modules) - top
    if m != "service":  # 겉면은 모든 하위 모듈을 다시 내보낸다
        bad = sorted(t for t in top if rank[t] >= rank[m])
        ok(not bad, f"{m}: 맨 위 import 는 아래 계층만 ({bad})")
    up = sorted(t for t in lazy if rank[t] >= rank[m] and t not in LAZY_UP.get(m, set()))
    ok(not up, f"{m}: 위 계층 늦은 import 는 허용 목록만 ({up})")

print(f"\n통과 {passed}개")
