"""운영 보조 (v0.13): 백그라운드 작업 실행기, 처리할 일(대시보드), 운영 준비 점검, 진단, 예약 작업 상태, 최근 가져오기.

- 백그라운드 작업: 작업자 스레드 하나가 차례로 실행한다(수동 백업·개인정보 파기·사진 정리·전체 무결성 검사·백업 보관 정리·환불 전체 점검).
  API는 작업 번호를 바로 돌려주고, 화면은 GET /api/jobs/{id} 로 진행률·결과를 본다. 작업은 DB 잠금을 짧게 여러 번 잡는다.
- 예약 작업(서버 scheduler): 하루 한 번 개인정보 자동 파기(묶음 500건)·사진 보관 기간 정리·환불 전체 점검·재전송 기록 정리·빠른 무결성 검사,
  주 1회 전체 무결성 검사. 이틀 넘게 돌지 않았으면 대시보드에 경고(ops_status).
"""
from __future__ import annotations

import datetime as dt
import json
import queue
import threading
import time
import traceback
import uuid
from contextlib import nullcontext
from pathlib import Path

from dgpc import area as A, backup as BK, close as CLOSE, finance as FN, peer_actions, privacy as PV, service as S, store
from dgpc.devices import crew_at_import

# ------------------------------------------------------------------ 백그라운드 작업 실행기 (작업자 1개)
JOB_KINDS = {"backup": "수동 백업", "backup_auto": "자동 백업(지금)", "backup_retention": "백업 보관 정리", "pii_purge": "개인정보 파기",
             "photo_purge": "사진 보관 기간 정리", "verify_full": "전체 무결성 검사", "refund_sync": "환불 전체 점검",
             "road_rule_preview": "도로 방향 미리보기", "road_rule_apply": "도로 통행 정보 적용", "road_rule_rollback": "이전 도로망 복원"}


class JobRunner:
    def __init__(self):
        self.jobs: dict[str, dict] = {}
        self.q: queue.Queue = queue.Queue()
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._loop, name="dg-jobs", daemon=True)
        self.thread.start()

    def submit(self, kind: str, fn, actor: str = "system", client: str = "local") -> str:
        """fn(job) → 결과(dict). job["progress"]·job["total"]을 바꿔 진행률을 알린다."""
        jid = uuid.uuid4().hex[:16]
        job = {"id": jid, "kind": kind, "label": JOB_KINDS.get(kind, kind), "status": "QUEUED", "progress": 0, "total": None, "result": None,
               "error": None, "actor": actor, "client": client, "created_at": S.now(), "started_at": None, "finished_at": None}
        with self.lock:
            for k in [k for k, v in self.jobs.items() if v["finished_at"] and time.time() - v.get("_done", 0) > 6 * 3600]:
                self.jobs.pop(k, None)  # 끝난 지 6시간 넘은 작업 기록 정리(메모리)
            self.jobs[jid] = job
        self.q.put((job, fn))
        self.start()
        return jid

    def get(self, jid: str) -> dict | None:
        with self.lock:
            j = self.jobs.get(jid)
            return {k: v for k, v in j.items() if not k.startswith("_")} if j else None

    def run_now(self, job: dict, fn):
        """작업 하나 실행(작업자 스레드에서, 시험에서는 직접)."""
        job.update(status="RUNNING", started_at=S.now())
        tok, tok2 = S.ACTOR.set(job["actor"]), PV.CLIENT.set(job["client"])
        try:
            job["result"] = fn(job)
            job["status"] = "DONE"
        except S.UserError as e:
            job.update(status="FAILED", error=str(e))
        except Exception as e:  # noqa: BLE001 — 내용(개인정보 가능)은 화면에 내지 않음
            job.update(status="FAILED", error=f"작업 실패({e.__class__.__name__})")
            try:
                from dgpc import server as SV
                SV.LOG.error("작업 오류 %s\n%s", job["kind"], SV.scrub(traceback.format_exc()))
            except Exception:  # noqa: BLE001
                pass
        finally:
            S.ACTOR.reset(tok); PV.CLIENT.reset(tok2)
            job["finished_at"] = S.now()
            job["_done"] = time.time()
        return job

    def _loop(self):
        while True:
            job, fn = self.q.get()
            self.run_now(job, fn)


JOBS = JobRunner()


def job_fn(kind: str, con, lock, read_con_factory=None, **kw):
    """작업 종류 → 실행 함수. con = 쓰기 연결, lock = 서버 DB 잠금(묶음마다 잡음)."""
    guard = lock if lock is not None else nullcontext()

    def prog(job):
        def p(n, total=None):
            job["progress"] = n
            if total is not None:
                job["total"] = total
        return p

    if kind == "backup":
        def f(job):
            with guard:
                r = S.make_backup(con, kw.get("passphrase", ""))
            return {k: r[k] for k in ("name", "bytes", "sha256")}
        return f
    if kind == "backup_auto":
        return lambda job: BK.make_auto(con, "MANUAL", lock=lock)
    if kind == "backup_retention":
        def f(job):
            with guard:
                return {"deleted": BK.run_retention(con)}
        return f
    if kind == "pii_purge":
        return lambda job: PV.purge_pii(con, trigger=kw.get("trigger", "MANUAL"), lock=lock, progress=prog(job))
    if kind == "photo_purge":
        return lambda job: S.purge_photos(con, lock=lock, trigger=kw.get("trigger", "MANUAL"), progress=prog(job))
    if kind == "verify_full":
        def f(job):
            rc = read_con_factory() if read_con_factory else None
            try:
                c = rc or con
                g = nullcontext() if rc else guard
                with g:
                    res = PV.verify_all(c, full=True, progress=prog(job), save=False)
                with guard:
                    PV.save_checkpoints(con, res)
                    with S.tx(con):
                        S.audit(con, "access", "verify", "VERIFY_FULL", {"ok": res["ok"], "access_rows": res["access"]["checked"], "audit_rows": res["audit"]["checked"]})
                return res
            finally:
                if rc is not None:
                    rc.close()
        return f
    if kind == "refund_sync":
        def f(job):
            with guard:
                ids = sorted({x["request_id"] for x in S.rows(con, "SELECT DISTINCT request_id FROM payment WHERE void_reason IS NULL")}
                             | {x["request_id"] for x in S.rows(con, "SELECT DISTINCT request_id FROM refund_case WHERE status IN ('DRAFT','REQUESTED','APPROVED')")})
            job["total"] = len(ids)
            made = closed = 0
            for i in range(0, len(ids), 500):
                with guard:
                    r = FN.sync_refunds(con, ids[i:i + 500])
                made += r["created"]; closed += r["closed"]
                job["progress"] = min(len(ids), i + 500)
            with guard:
                with S.tx(con):
                    S.set_setting(con, "last_refund_sync", {"at": S.now(), "created": made, "closed": closed})
            return {"created": made, "closed": closed, "checked": len(ids)}
        return f
    raise S.UserError("알 수 없는 작업입니다.")


# ------------------------------------------------------------------ 예약 작업 (하루 1회·주 1회)
def _job_out(job: dict, key: str | None = None):
    """run_now 로 돌린 작업의 결과. 실패했으면 작업이 남긴 오류 문구를 그대로 기록한다(원인이 KeyError·TypeError 로 바뀌지 않게)."""
    if job.get("status") != "DONE":
        return {"error": job.get("error") or "작업 실패"}
    r = job.get("result")
    return r[key] if key and isinstance(r, dict) else r


def daily_tasks(con, lock=None, read_con_factory=None, today: str | None = None) -> dict:
    """서버 예약 작업이 하루 한 번 부른다(시험에서는 직접). 실패해도 다음 일은 계속한다."""
    guard = lock if lock is not None else nullcontext()
    out: dict = {}
    tok = S.ACTOR.set("system")
    try:
        for name, fn in (("pii_purge", lambda: PV.purge_pii(con, today=today, trigger="SCHEDULE", lock=lock)["count"]),
                         ("photo_purge", lambda: S.purge_photos(con, today=today, lock=lock, trigger="SCHEDULE")["count"]),
                         ("refund_sync", lambda: _job_out(JOBS.run_now({"actor": "system", "client": "local", "kind": "refund_sync", "progress": 0},
                                                                       job_fn("refund_sync", con, lock)))),
                         ("idem", lambda: _locked(guard, lambda: S.purge_idem(con))),
                         ("access_retention", lambda: _locked(guard, lambda: PV.purge_old_access(con))),
                         ("backup_retention", lambda: len(_locked(guard, lambda: BK.run_retention(con)))),
                         ("pre_migration_retention", lambda: _pre_migration_retention(con, guard)),
                         ("restore_copy_retention", lambda: _restore_copy_retention(con, guard)),
                         ("verify_quick", lambda: _verify_quick(con, lock, read_con_factory))):
            try:
                out[name] = fn()
            except Exception as e:  # noqa: BLE001
                out[name] = {"error": e.__class__.__name__}
        weekday = dt.date.fromisoformat(today or S.today_kst()).weekday()
        last_full = (S.get_setting(con, "last_full_verify") or {}).get("at")
        if weekday == 6 or not last_full or _age_days(last_full) >= 7:  # 일요일 또는 7일 넘게 전체 검사가 없었으면
            try:
                out["verify_full"] = _job_out(JOBS.run_now({"actor": "system", "client": "local", "kind": "verify_full", "progress": 0},
                                                           job_fn("verify_full", con, lock, read_con_factory)), "ok")
            except Exception as e:  # noqa: BLE001
                out["verify_full"] = {"error": e.__class__.__name__}
        with guard:
            with S.tx(con):
                S.set_setting(con, "last_daily_tasks", {"at": S.now(), "result": {k: v if isinstance(v, (int, bool, dict)) else str(v) for k, v in out.items()}})
    finally:
        S.ACTOR.reset(tok)
    return out


def _pre_migration_retention(con, guard, state_dir: Path | None = None, now: float | None = None) -> int:
    """업데이트 때 생긴 DB 사전 사본(state/pre-migration/, 개인정보 포함) 보관 규칙 적용: 가장 새 1개는 늘 남기고,
    나머지는 새것부터 3개 안·30일 이내만 남긴다. 지웠으면 변경 이력에 한 줄. 지운 개수."""
    gone = store.pre_migration_retention(state_dir, now=now)
    if gone:
        with guard:
            with S.tx(con):
                S.audit(con, "backup", "pre-migration", "PURGE", {"count": len(gone), "files": ",".join(gone)[:500],
                                                                  "keep": store.PRE_MIGRATION_KEEP, "days": store.PRE_MIGRATION_DAYS})
    return len(gone)


def _restore_copy_retention(con, guard, state_dir: Path | None = None, now: float | None = None) -> int:
    """복원 때 옆에 남긴 이전 업무 DB(state/pc.db.before-restore-*, 개인정보 포함)에 사전 사본과 같은 보관 규칙 적용. 지운 개수."""
    gone = store.restore_copy_retention(state_dir, now=now)
    if gone:
        with guard:
            with S.tx(con):
                S.audit(con, "backup", "before-restore", "PURGE", {"count": len(gone), "files": ",".join(gone)[:500],
                                                                   "keep": store.PRE_MIGRATION_KEEP, "days": store.PRE_MIGRATION_DAYS})
    return len(gone)


def _locked(guard, fn):
    with guard:
        return fn()


def _verify_quick(con, lock, read_con_factory):
    guard = lock if lock is not None else nullcontext()
    with guard:
        res = PV.verify_all(con, full=False)
    return res["ok"]


def _age_days(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt.datetime.now(dt.timezone.utc) - t).total_seconds() / 86400


def ops_status(con) -> dict:
    """대시보드 경고용: 예약 작업(자동 파기·사진 정리·무결성 검사·백업)이 언제 마지막으로 돌았는지. 2일 넘으면 stale."""
    items = []
    for key, label, setting, limit in (("pii_purge", "개인정보 자동 파기", "last_pii_purge_run", 2), ("photo_purge", "사진 보관 기간 정리", "last_photo_purge_run", 2),
                                       ("daily", "하루 예약 작업", "last_daily_tasks", 2), ("verify_quick", "무결성 빠른 검사", "last_quick_verify", 2),
                                       ("verify_full", "무결성 전체 검사", "last_full_verify", 8)):
        v = S.get_setting(con, setting) or {}
        age = _age_days(v.get("at"))
        items.append({"key": key, "label": label, "last_at": v.get("at"), "age_days": round(age, 1) if age is not None else None,
                      "stale": age is None or age > limit, **({"ok": v.get("ok")} if "ok" in v else {}), **({"count": v.get("count")} if "count" in v else {})})
    b = BK.status(con)
    items.append({"key": "backup", "label": "백업", "last_at": b["last_at"], "age_days": round(b["age_hours"] / 24, 1) if b["age_hours"] is not None else None,
                  "stale": b["stale"], "no_key": b["key"] is None})
    ast = S.addr_stats(con)
    addr = {"count": ast["count"], "imported_at": ast["imported_at"], "age_days": ast["age_days"], "stale": ast["stale"], "stale_days": ast["stale_days"]}
    # 주소 위치 자료가 오래됨(행안부는 매월 갱신): 새 주소는 찾지 못하므로 갱신 안내 (자료가 없으면 운영 준비 점검이 알림)
    addr_warn = ("주소 위치 자료를 " + (f"{int(ast['age_days'])}일 전에 가져왔습니다" if ast["age_days"] is not None else "가져온 날짜를 모릅니다")
                 + f"({ast['stale_days']}일 넘음). 새로 생긴 주소는 찾지 못하니 행안부 위치정보요약DB를 새로 받아 가져오세요.") if ast["stale"] else ""

    def warning(x):
        last = None if x["last_at"] is None else f"{x['age_days']}일 전"
        if x.get("no_key"):  # 작업이 실패한 것이 아니라 아직 켜지 않은 것
            return f"{x['label']}: 백업 키가 없어 자동 백업을 하지 않음" + (f" (마지막 백업 {last})" if last else "")
        return f"{x['label']}: " + (last or "기록 없음")
    return {"items": items, "warnings": [warning(x) for x in items if x["stale"]],
            "addr": addr, "addr_warning": addr_warn}


# ------------------------------------------------------------------ 처리할 일 (대시보드)
def pending(con, today: str | None = None) -> dict:
    """처리할 일 건수와 가장 오래된 것: 마감 확인 대기·환불 결재 대기·마감 안 한 지난 날짜·마감 뒤 바뀐 날·다른 PC에서 받은 요청·
    지난 예정일 미처리·예정일 없음·결과 미회수 팀·충돌함."""
    t = today or S.today_kst()
    out = []
    r = S.one(con, """SELECT COUNT(*) AS n, MIN(work_date) AS oldest FROM day_close_log d WHERE status='RECORDED'
        AND approval_required=1 AND ? AND seq=(SELECT MAX(seq) FROM day_close_log x WHERE x.work_date=d.work_date)""",
              (S.get_setting(con, "close_approval_required"),))
    out.append({"key": "close_approve", "label": "마감 확인 대기", "count": r["n"], "oldest": r["oldest"], "link": "close"})
    r = S.one(con, "SELECT COUNT(*) AS n, MIN(requested_at) AS oldest FROM refund_case WHERE status='REQUESTED'")
    out.append({"key": "refund_approve", "label": "환불 결재 대기", "count": r["n"], "oldest": S._kst_date(r["oldest"]), "link": "refunds"})
    since = (dt.date.fromisoformat(t) - dt.timedelta(days=90)).isoformat()
    r = S.one(con, """SELECT COUNT(*) AS n, MIN(planned_date) AS oldest FROM (SELECT DISTINCT planned_date FROM request
        WHERE planned_date >= ? AND planned_date < ? AND status!='CANCELLED' AND planned_date NOT IN (SELECT work_date FROM day_close_log))""", (since, t))
    out.append({"key": "unclosed_days", "label": "마감 안 한 지난 날짜(90일)", "count": r["n"], "oldest": r["oldest"], "link": "close"})
    changed = CLOSE.reclose_days(con, since, t)
    out.append({"key": "reclose_days", "label": "마감 뒤 바뀌어 다시 마감할 날(90일)", "count": len(changed), "oldest": changed[0] if changed else None,
                "link": "close"})
    asked = [S._kst_date(a["created_at"]) for a in peer_actions.list_actions(con) if a["direction"] == "in" and a["status"] == "PENDING"]
    out.append({"key": "peer_requests", "label": "다른 PC에서 받은 업무 요청", "count": len(asked), "oldest": min(asked, default=None), "link": "peer/inbox"})
    qs, qa = S._quick_sql("OVERDUE")
    r = S.one(con, f"SELECT COUNT(*) AS n, MIN(planned_date) AS oldest FROM request WHERE {qs}", qa)
    out.append({"key": "overdue", "label": "지난 예정일 미처리", "count": r["n"], "oldest": r["oldest"], "link": "requests?quick=OVERDUE"})
    qs, qa = S._quick_sql("NODATE")
    r = S.one(con, f"SELECT COUNT(*) AS n, MIN(received_at) AS oldest FROM request WHERE {qs}", qa)
    out.append({"key": "nodate", "label": "예정일 없음", "count": r["n"], "oldest": S._kst_date(r["oldest"]), "link": "requests?quick=NODATE"})
    nr = []
    recent = S.rows(con, """SELECT DISTINCT b.work_date FROM assignment_batch b
        WHERE b.status='ACTIVE' AND b.work_date BETWEEN ? AND ? AND (
            EXISTS (SELECT 1 FROM transfer_bundle t WHERE t.batch_id=b.id AND t.displayed_at IS NOT NULL)
            OR EXISTS (SELECT 1 FROM audit_log g WHERE g.entity_id=b.id AND g.entity='guest_work_list' AND g.action='ISSUE')
        ) ORDER BY b.work_date""", ((dt.date.fromisoformat(t) - dt.timedelta(days=7)).isoformat(), t))
    for day in recent:
        nr += S.crews_without_result(con, day["work_date"])
    out.append({"key": "no_result_crews", "label": "결과 미회수 팀(7일)", "count": len(nr), "oldest": min((x["work_date"] for x in nr), default=None),
                "link": "import", "crews": nr[:20]})
    r = S.one(con, "SELECT COUNT(*) AS n, MIN(device_ts) AS oldest FROM result_event WHERE apply_status='CONFLICT'")
    out.append({"key": "conflicts", "label": "충돌함", "count": r["n"], "oldest": S._kst_date(r["oldest"]), "link": "conflicts"})
    return {"today": t, "items": out, "total": sum(x["count"] for x in out)}


# ------------------------------------------------------------------ 운영 준비 점검
def readiness(con) -> dict:
    """운영 시작 전 확인 목록: ok와 고칠 곳(fix: 화면 키)."""
    items = []

    def add(key, label, ok, fix, note=""):
        items.append({"key": key, "label": label, "ok": bool(ok), "fix": fix, "note": note})
    crews = [c for c in S.list_crews(con) if c["active"]]
    add("crews", "수거팀·차량(적재 용량) 등록", crews and all((c["capacity_m3"] or 0) > 0 for c in crews), "settings/crews",
        f"사용 중 팀 {len(crews)}개")
    devs = {d["id"]: d for d in S.rows(con, "SELECT id, status, confirmed_at FROM device")}
    bad = [c["name"] for c in crews if c["device_id"] and not S.device_ready(devs.get(c["device_id"]))]
    add("devices", "선택한 등록 기기 상태", not bad, "settings/devices",
        ("선택한 기기 확인 필요: " + ", ".join(bad[:5])) if bad else "수거팀은 현장 업무 QR로 시작할 수 있습니다.")
    # 기본값을 None 으로 주어 읽는다 → 담당자가 저장한 적이 있는지(등록표 기본값은 동구청 부근)
    add("depot", "차고지 위치(기본값 아님)", S.get_setting(con, "depot", None) is not None, "settings/route")
    add("unload_site", "반입지 위치", S.get_setting(con, "unload_site") is not None, "settings/route")
    dongs, notes = A.list_dongs(con, active_only=True), []
    # 노선 계산은 동의 담당 팀만 따른다(설정에서 끄면 아무 팀이나). 팀이 없거나 사용 중지한 팀이면 그 동의 접수는 미배정으로 남는다
    adrift = [d for d in dongs if d["crew_id"] not in {c["id"] for c in crews}] if A.capacity_settings(con)["prefer_dong_crew"] else []
    if adrift:
        off = sum(bool(d["crew_id"]) for d in adrift)
        notes.append(f"담당 팀 없는 동 {len(adrift)}곳" + (f"(사용 중지한 팀에 연결된 {off}곳 포함)" if off else "") + " — 노선 계산에서 미배정됩니다")
    today = dt.date.fromisoformat(S.today_kst())
    if not A.list_holidays(con, today.isoformat(), (today + dt.timedelta(days=90)).isoformat()):
        notes.append("앞으로 석 달 안에 등록한 휴무일이 없습니다. 공휴일은 설정 → 휴무일에서 넣으세요")  # 통과 여부에는 넣지 않는다
    add("dongs", "행정동 등록", dongs and not adrift, "settings/dongs", " · ".join(notes))
    ast = S.addr_stats(con)
    addr, key = ast["count"], bool(S.secret(con, "juso_search_key"))
    # 주소 위치 자료(이 PC)가 있으면 됨: 주소 찾기·행안부 결과의 좌표를 모두 이 PC에서 채운다(좌표 승인키는 선택)
    note = (f"주소 위치 자료 {addr:,}곳" + (f" · {ast['imported_at'][:10]} 가져옴" if ast["imported_at"] else "")
            + (f" · {ast['stale_days']}일 넘음, 새 자료로 바꾸세요" if ast["stale"] else "")) if addr else \
        ("주소 위치 자료 없음 — 행안부 검색은 되지만 위치는 지도에서 지정(좌표 승인키가 있으면 좌표 API)" if key else "주소 위치 자료 없음")
    add("address", "주소 위치 자료 또는 승인키", addr > 0 or key, "settings/address", note)
    add("backup_key", "자동 백업 키", BK.key_info(con) is not None, "settings/backup")
    fs = S.fee_state(con)
    add("fee", "수수료표 시행일", bool(fs.get("effective_from")), "fee", f"버전 {fs['version_id']} · 시행 {fs.get('effective_from') or '-'}")
    ci = S.get_setting(con, "contact_info", None)
    add("contact", "문의처(접수증·안내 문구)", bool(ci) and ci != S.CONTACT_PLACEHOLDER and "설정에서" not in ci, "settings/notice")
    adm = S.rows(con, "SELECT username, must_change, last_login_at FROM app_user WHERE role='ADMIN' AND active=1")
    add("admin_password", "관리자 비밀번호 변경(임시 비밀번호 아님)", adm and not any(a["must_change"] for a in adm), "users")
    return {"items": items, "ok": all(x["ok"] for x in items), "done": sum(x["ok"] for x in items), "total": len(items)}


# ------------------------------------------------------------------ 진단 (관리자)
DIAG_TABLES = ("request", "request_item", "request_version", "result_event", "result_import", "photo", "payment", "refund_case", "audit_log", "audit_note",
               "access_log", "assignment_batch", "assignment_stop", "transfer_bundle", "contact_log", "addr_point", "idem")


def diag(con, state_dir: Path | None = None) -> dict:
    d = state_dir or store.state_dir()
    size = lambda p: p.stat().st_size if p.exists() else 0
    db = d / "pc.db"
    counts = {}
    for t in DIAG_TABLES:
        try:
            counts[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        except Exception:  # noqa: BLE001
            counts[t] = None
    ph = S.one(con, "SELECT COUNT(*) AS n, COALESCE(SUM(bytes),0) AS b FROM photo WHERE data IS NOT NULL")
    pages = con.execute("PRAGMA page_count").fetchone()[0]
    free = con.execute("PRAGMA freelist_count").fetchone()[0]
    psz = con.execute("PRAGMA page_size").fetchone()[0]
    g = lambda k: (S.get_setting(con, k) or {})
    return {"db_bytes": size(db), "wal_bytes": size(Path(str(db) + "-wal")), "photos": {"count": ph["n"], "bytes": ph["b"]},
            "free_bytes": free * psz, "page_bytes": pages * psz, "auto_vacuum": con.execute("PRAGMA auto_vacuum").fetchone()[0],
            "schema_version": con.execute("PRAGMA user_version").fetchone()[0], "tables": counts,
            "pre_migration": store.pre_migration_info(d),
            "last": {"backup": S.get_setting(con, "last_backup_at"), "verify_quick": g("last_quick_verify").get("at"), "verify_full": g("last_full_verify").get("at"),
                     "pii_purge": g("last_pii_purge_run").get("at"), "photo_purge": g("last_photo_purge_run").get("at"), "daily_tasks": g("last_daily_tasks").get("at"),
                     "refund_sync": g("last_refund_sync").get("at")}}


# ------------------------------------------------------------------ 가져온 현장 접수·추가 품목의 사무실 확인
def import_field_review(con, import_id: str) -> dict | None:
    """기존 가져오기/접수에 연결하는 조회. 새 접수나 이벤트를 만들지 않는다."""
    if not S.one(con, "SELECT id FROM result_import WHERE id=?", (import_id,)):
        return None
    events = S.rows(con, """SELECT event_id,request_id,kind,body_json,apply_status FROM result_event
        WHERE import_id=? AND kind IN ('FIELD_INTAKE','FIELD_ITEM_ADD') ORDER BY rowid""", (import_id,))
    grouped = {}
    for event in events:
        rid = event['request_id']
        if rid not in grouped:
            request = S.one(con, 'SELECT id,receipt_no,status,field_checked_at FROM request WHERE id=?', (rid,))
            pending = S.get_request(con, rid)['state']['fee']['pending_count'] if request else 0
            grouped[rid] = {'request_id': rid, 'receipt_no': request['receipt_no'] if request else None,
                            'status': request['status'] if request else None, 'exists': bool(request),
                            'field_checked_at': request['field_checked_at'] if request else None,
                            'has_field_intake': False, 'added_items': [], 'has_conflict': False,
                            'has_rejected': False, 'price_pending': pending, 'event_ids': []}
        item = grouped[rid]
        item['event_ids'].append(event['event_id'])
        item['has_conflict'] |= event['apply_status'] == 'CONFLICT'
        item['has_rejected'] |= event['apply_status'] == 'REJECTED'
        if event['kind'] == 'FIELD_INTAKE':
            item['has_field_intake'] = True
        else:
            body = json.loads(event['body_json'] or '{}')
            item['added_items'].append({'name': body.get('name') or '', 'spec': body.get('spec') or '',
                                       'qty': body.get('qty'), 'unit_label': body.get('unit_label') or '',
                                       'apply_status': event['apply_status'], 'event_id': event['event_id']})
    items = list(grouped.values())
    return {'import_id': import_id, 'items': items, 'counts': {
        'requests': len(items),
        'field_intakes': len({event['request_id'] for event in events if event['kind'] == 'FIELD_INTAKE'
                              and event['apply_status'] == 'APPLIED' and grouped[event['request_id']]['exists']}),
        'added_items': sum(event['kind'] == 'FIELD_ITEM_ADD' and event['apply_status'] == 'APPLIED' for event in events),
        'conflicts': sum(event['apply_status'] == 'CONFLICT' for event in events),
        'pending_prices': sum(bool(item['price_pending']) for item in items),
    }}


# ------------------------------------------------------------------ 최근 가져오기 (확인 코드 다시 보기)
def recent_imports(con, limit: int = 30, crew_id: str | None = None) -> list[dict]:
    """최근 결과·사진 가져오기: 팀·기기·시각·건수·휴대폰 확인 코드(결과/사진)·휴대폰이 받았는지(phone_confirmed).
    phone_confirmed: 담당자가 '휴대폰에 입력함'을 눌렀거나, 그 뒤 같은 기기로 보낸 목록(받은 순번 포함)을 휴대폰이 수신 확인한 경우."""
    limit = max(1, min(200, int(limit or 30)))
    dev_filter = ""
    args: list = []
    if crew_id is not None:
        dev = (S.one(con, "SELECT device_id FROM crew WHERE id=?", (crew_id,)) or {}).get("device_id") or "-"
        dev_filter = " WHERE device_id=?"; args = [dev]
    # 담당자가 확인한 현장 수거는 직접 수거 이벤트도 만든다. 같은 내용을 아래의 팀별 제출 이력 한 번만 표시한다.
    res = S.rows(con, """SELECT id, 'RESULT' AS kind, channel, device_id, imported_at, summary_json, release_code, phone_confirmed_at
        FROM result_import WHERE json_extract(summary_json,'$.guest_entry') IS NULL"""
        + (" AND device_id=?" if crew_id is not None else "") + " ORDER BY imported_at DESC LIMIT ?", args + [limit])
    phs = S.rows(con, f"""SELECT id, 'PHOTO' AS kind, 'USB' AS channel, device_id, imported_at, summary_json, release_code, phone_confirmed_at FROM photo_import{dev_filter}
        ORDER BY imported_at DESC LIMIT ?""", args + [limit])
    crews = {c["device_id"]: c["name"] for c in S.list_crews(con) if c["device_id"]}
    labels = {d["id"]: d["label"] for d in S.rows(con, "SELECT id, label FROM device")}
    guest = S.rows(con, """SELECT g.entity_id AS id,g.at AS imported_at,b.crew_id,c.name AS crew,
        json_extract(g.detail,'$.kind') AS kind,json_extract(g.detail,'$.record_id') AS record_id
        FROM audit_log g JOIN assignment_batch b ON b.id=json_extract(g.detail,'$.batch_id') JOIN crew c ON c.id=b.crew_id
        WHERE g.entity='guest_work' AND g.action='APPLY'""" + (" AND b.crew_id=?" if crew_id is not None else "")
        + " ORDER BY g.id DESC LIMIT ?", ([crew_id] if crew_id is not None else []) + [limit])
    count_for = {"collection":"applied", "intake":"field_intakes", "unload":"unloads_applied"}
    out = [{"id":r["id"], "kind":"PC", "channel":"FILE", "device_id":None, "imported_at":r["imported_at"],
            "crew":r["crew"], "device_label":None, "release_code":None, "photo_code":None,
            "phone_confirmed":False, "phone_confirmed_by":None,
            "counts":{"guest_entry":r["id"], "record_id":r["record_id"], count_for[r["kind"]]:1}} for r in guest]
    for r in sorted(res + phs, key=lambda x: x["imported_at"], reverse=True)[:limit]:
        counts = json.loads(r.pop("summary_json") or "{}")
        if r["kind"] == "RESULT" and counts.get("source") == "SOLO":
            r["kind"] = "SOLO"
        if r['kind'] == 'RESULT' and counts.get('source') == 'PC':
            r['kind'] = 'PC'
        auto = None
        if r["kind"] == "RESULT":
            auto = _rel_covered(con, r["id"], r["device_id"], r["imported_at"])
        elif r["kind"] == "PHOTO":
            left = S.one(con, """SELECT COUNT(*) AS n FROM photo WHERE device_id=? AND recovery_status='RECOVERED' AND rel_acked_at IS NULL AND recovered_at <= ?""",
                         (r["device_id"], r["imported_at"]))["n"]
            auto = {"t": "목록으로 알림"} if left == 0 and counts.get("recovered") else None
        then = crew_at_import(con, r["device_id"], r["id"])  # 휴대폰을 교체해도 가져온 때의 팀으로
        out.append({**r, "counts": counts, "crew": then["name"] if then else crews.get(r["device_id"]), "device_label": labels.get(r["device_id"]),
                    "release_code": r["release_code"], "photo_code": r["release_code"] if r["kind"] == "PHOTO" else None,
                    "phone_confirmed": bool(r["phone_confirmed_at"] or auto), "phone_confirmed_by": "MANUAL" if r["phone_confirmed_at"] else ("DAYLIST" if auto else None)})
    return sorted(out, key=lambda x: x["imported_at"], reverse=True)[:limit]


def _rel_covered(con, import_id: str, device_id: str, imported_at: str):
    """이 가져오기의 기록을 모두 '받음'으로 알린(rel) 목록을 휴대폰이 받았는지(수신 확인). 세대(gen)별로 본다:
    세대 없는 기록은 rel.seq, 세대 있는 기록은 rel.g 의 그 세대 번호가 가져온 가장 큰 번호 이상이어야 한다.
    가져오기 전에 만든 목록은 보지 않는다(복원 뒤 같은 번호가 다시 쓰인 경우 앞 목록을 확인으로 잘못 보지 않게)."""
    need = {(g or ""): mx for g, mx in con.execute("""SELECT gen, MAX(device_seq) FROM result_event WHERE import_id=? AND device_seq >= 1
        GROUP BY gen""", (import_id,)).fetchall()}
    if not need:
        return None
    for b in S.rows(con, """SELECT receipt_confirmed_at AS t, rel_seq, rel_json FROM transfer_bundle WHERE device_id=? AND displayed_at >= ?
            AND receipt_confirmed_at IS NOT NULL ORDER BY receipt_confirmed_at""", (device_id, imported_at)):
        try:
            rel = json.loads(b["rel_json"] or "{}")
        except ValueError:
            rel = {}
        have = {g: n for g, n in (rel.get("g") or [])}
        have[""] = b["rel_seq"] if b["rel_seq"] is not None else -1
        if all(have.get(g, -1) >= mx for g, mx in need.items()):
            return {"t": b["t"]}
    return None


def confirm_import(con, import_id: str, crew_id: str | None = None) -> dict:
    """담당자가 휴대폰에 확인 코드를 넣었다고 표시. crew_id가 있으면(수거팀 계정) 그 팀 휴대폰의 가져오기만: recent_imports가 보여 주는 범위와 같다.
    범위 밖은 없는 기록과 똑같이 답한다(번호가 있는지 알려 주지 않는다)."""
    scope, args = "", [S.now(), import_id]
    if crew_id is not None:
        scope = " AND device_id=?"
        args.append((S.one(con, "SELECT device_id FROM crew WHERE id=?", (crew_id,)) or {}).get("device_id") or "-")
    with S.tx(con):
        n = con.execute("UPDATE result_import SET phone_confirmed_at=COALESCE(phone_confirmed_at, ?) WHERE id=?" + scope, args).rowcount
        n += con.execute("UPDATE photo_import SET phone_confirmed_at=COALESCE(phone_confirmed_at, ?) WHERE id=?" + scope, args).rowcount
        if not n:
            raise S.UserError("가져오기 기록을 찾을 수 없습니다.")
        S.audit(con, "import", import_id, "PHONE_CONFIRM", None)
    return {"ok": True}


