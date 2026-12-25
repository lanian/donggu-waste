"""PC 화면의 역할별 기능 표(pc/ui/core.js 의 CAN)가 서버 경로 권한(server.py ROUTES)과 같은지 대조한다.

화면은 쓸 수 없는 단추·카드를 숨기는 데 CAN 을 쓰고 서버가 다시 막는다. 둘이 어긋나면 단추는 보이는데 403 이 나거나
쓸 수 있는 기능이 숨는다. CAN 에 항목을 더하면 아래 CAN_ROUTES 에 대응 경로를 적는다(없으면 실패).
"""
from __future__ import annotations

import ast
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pc"))
os.environ.setdefault("DG_STATE", tempfile.mkdtemp(prefix="dg-ui-roles-"))
os.environ.setdefault("DG_DB_KEY", "test-db-key-not-for-production")

from dgpc import server as SV  # noqa: E402
from support.checks import ok, passed

# 화면 기능 → 그 기능이 부르는 서버 경로(모두 같은 역할이어야 한다)
CAN_ROUTES = {
    "work": [("POST", "requests"), ("POST", "requests/{id}"), ("POST", "requests/bulk"), ("POST", "import/field-intakes")],
    "calendar": [("GET", "calendar")],
    "dongDetect": [("GET", "dong-detect")],
    "unloadWrite": [("POST", "unloads")],
    "feeReview": [("POST", "fee-revisions/{id}/approve"), ("POST", "fee-revisions/{id}/reject")],
    "soloImport": [("POST", "import/solo")],
}
UI_ROLES = {"ADMIN", "INTAKE", "FIELD", "LEAD"}  # 업무 화면을 쓰는 역할(지정 동 DONG 은 동별 화면만 쓴다)


src = (ROOT / "pc" / "ui" / "core.js").read_text(encoding="utf-8")
block = re.search(r"const CAN = \{(.*?)\n\};", src, re.S)
ok(block is not None, "core.js 에 CAN 표가 있음")
can = {k: set(v.split()) for k, v in re.findall(r"^\s*(\w+):\s*'([A-Z ]+)'", block.group(1), re.M)}
ok(can and set(can) == set(CAN_ROUTES), f"CAN 항목과 대조 표가 같음 (화면 {sorted(can)} / 시험 {sorted(CAN_ROUTES)})")

routes = {(r.method, r.pattern): set(r.roles) for r in SV.ROUTES}
for action, targets in CAN_ROUTES.items():
    for target in targets:
        ok(target in routes, f"{action}: 서버 경로 {target[0]} {target[1]} 있음")
        ok(can[action] == routes[target] & UI_ROLES,
           f"{action}: 화면 {sorted(can[action])} = 서버 {target[0]} {target[1]} {sorted(routes[target] & UI_ROLES)}")

# 변경 이력: 서버가 남기는 대상·작업마다 화면에 우리말 이름이 있다(없으면 영문 코드가 그대로 보인다). 작업 이름을 만들어 쓰는 곳은 코드에 적힌 글자만 본다.
def names(table: str) -> set[str]:
    return set(re.findall(r"(?:^|[{,\s])(\w+): '", re.search(rf"const {table} = \{{(.*?)\}};", src, re.S).group(1)))


ENTITIES, ACTIONS = names("ENTITY"), names("ACTION")
used_entities, used_actions = set(), set()
for path in sorted((ROOT / "pc" / "dgpc").glob("*.py")):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "audit" and len(node.args) >= 4:
            entity, action = node.args[1], node.args[3]
            if isinstance(entity, ast.Constant):
                used_entities.add(entity.value)
            if not isinstance(action, ast.BinOp):
                used_actions |= {n.value for n in ast.walk(action) if isinstance(n, ast.Constant) and re.fullmatch(r"[A-Z][A-Z_0-9]+", str(n.value))}
APPROVAL_STATES = {"APPROVED", "REJECTED"}  # peer_actions 가 작업 이름을 고를 때 쓰는 상태 글자(이력에 남지 않음)
missing = sorted(used_entities - ENTITIES - set(SV.S.AUDIT_ENTITIES)) + sorted(used_actions - ACTIONS - APPROVAL_STATES)
ok(len(used_actions) > 50 and not missing, f"변경 이력의 대상·작업에 모두 우리말 이름이 있음 {missing}")

print(f"\n통과 {passed()}개")
