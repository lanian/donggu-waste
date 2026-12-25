"""선택한 날짜에 지점별로 확인한 회차를 표시한다. 업무 마감의 승인 상태와 별개다."""
from __future__ import annotations

import json

from dgpc import close_receipt_store as proof, close_receipt_sync as wire


MAX_RANGES = 64


def round_inventory(sequences):
    """연속 회차를 구간으로 묶는다. 앞부분을 생략했다면 어디까지 알 수 있는지도 보낸다."""
    spans = []
    for n in sorted(sequences):
        if spans and n == spans[-1][1] + 1:
            spans[-1][1] = n
        else:
            spans.append([n, n])
    floor = spans[-MAX_RANGES][0] if len(spans) > MAX_RANGES else 1
    return {"from": floor, "ranges": spans[-MAX_RANGES:]}


def valid_inventory(inv, latest):
    if not isinstance(inv, dict) or inv.keys() != {"from", "ranges"}:
        return False
    floor, spans = inv["from"], inv["ranges"]
    if type(floor) is not int or not 1 <= floor <= latest or not isinstance(spans, list) or len(spans) > MAX_RANGES:
        return False
    last = floor - 1
    for pair in spans:
        if (not isinstance(pair, list) or len(pair) != 2 or any(type(n) is not int for n in pair)
                or not last < pair[0] <= pair[1] <= latest):
            return False
        last = pair[1]
    return True


def _contains(inv, n):
    return any(lo <= n <= hi for lo, hi in inv["ranges"])


def _entry(label, dong, latest):
    return {"label": label, "dong": dong, "local_round": latest, "confirmed_round": 0,
            "confirmed_rounds": [], "pending_rounds": [], "missing_rounds": [], "conflict_rounds": [], "state": "NO_ROUND"}


def _compare(entry, copies, pending, missing, conflicts, *, legacy=False, supported=True):
    by_round = {}
    for copy in copies:
        s = copy["statement"]
        if by_round.setdefault(s["seq"], s) != s:
            conflicts.add(s["seq"])
    confirmed = set(by_round)
    entry.update(confirmed_rounds=sorted(confirmed), confirmed_round=max(confirmed, default=0),
                 pending_rounds=sorted(pending - confirmed), missing_rounds=sorted(missing),
                 conflict_rounds=sorted(conflicts))
    if conflicts:
        entry["state"] = "CONFLICT"
    elif missing:
        entry["state"] = "MISSING"
    elif not supported:
        entry["state"] = "UNSUPPORTED"
    elif entry["pending_rounds"]:
        entry["state"] = "PENDING"
    elif legacy:
        entry["state"] = "LEGACY"
    elif confirmed:
        entry["state"] = "CONFIRMED"


def _local_evidence(con, own, dong, work_date):
    from dgpc import peer_close
    statements = {s["seq"]: s for s in proof.statements_for_day(con, own, dong, work_date)}
    kept = set()
    conflicts = set()
    snapshots = con.execute("""SELECT d.seq,d.closed_at,f.figures_json,f.refs_json FROM day_close_log d
        JOIN peer_close_frozen f ON f.work_date=d.work_date AND f.seq=d.seq
        WHERE d.work_date=? AND (d.office_scope=? OR d.office_scope IS NULL)""", (work_date, dong))
    for seq, closed_at, figures, refs in snapshots:
        if seq in statements:
            kept.add(seq)
            actual = peer_close.receipt_digest(dong, json.loads(figures), json.loads(refs))
            s = statements[seq]
            if s["digest"] != actual or s["closed_at"] != closed_at:
                conflicts.add(seq)
    return statements, statements.keys() - kept, conflicts


def _district(entry, copies, evidence, supported, *, rounds=None, legacy=True):
    statements, absent, disagreements = evidence
    if rounds is not None:
        statements = {n: s for n, s in statements.items() if n in rounds}
        absent = absent & rounds
        disagreements = disagreements & rounds
    missing = absent | {c["statement"]["seq"] for c in copies if c["statement"]["seq"] not in statements}
    conflicts = disagreements.copy()
    for c in copies:
        s = c["statement"]
        if s["seq"] in statements and statements[s["seq"]] != s:
            conflicts.add(s["seq"])
    latest = entry["local_round"]
    _compare(entry, copies, set(statements), missing, conflicts, legacy=bool(legacy and latest and latest not in statements),
             supported=supported)


def _local_round(con, work_date, home):
    return con.execute("""SELECT COALESCE(MAX(seq),0) FROM day_close_log
        WHERE work_date=? AND (office_scope=? OR office_scope IS NULL)""", (work_date, home)).fetchone()[0]


def _history(con, home, work_date, local_round, evidence, entries, active_witnesses, *, offline=False):
    """해제한 본청의 서명은 보존한다. 상대 이름과 연결 권한은 다시 노출하지 않는다."""
    try:
        copies = proof.archived_copies_for_day(con, home, work_date, exclude_witnesses=active_witnesses)
    except ValueError:
        entries.append({**_entry("이전에 확인한 본청", home, local_round), "state": "INVALID"})
        return
    has_partner = bool(entries)
    archived = {c["statement"]["seq"] for c in copies}
    if copies:
        entry = _entry("이전에 확인한 본청", home, local_round)
        if evidence is None:
            entry["state"] = "INVALID"
        else:
            _district(entry, copies, evidence, True, rounds=archived, legacy=False)
        entries.append(entry)
    if has_partner:
        return
    label = "이 PC" if offline else "본청 연결 대기"
    if evidence is None:
        if not copies:
            entries.append({**_entry(label, home, local_round), "state": "INVALID"})
        return
    statements, absent, conflicts = evidence
    pending = statements.keys() - archived
    legacy = bool(local_round and local_round not in statements)
    if pending or (legacy and not offline):
        entry = _entry(label, home, local_round)
        _compare(entry, [], pending, absent & pending, conflicts & pending, legacy=legacy)
        if offline and entry["state"] == "PENDING":
            entry["state"] = "LOCAL_ONLY"
        entries.append(entry)


def archive(con, work_date):
    saved = con.execute("SELECT scope FROM peer_local WHERE id=1 AND enabled=0").fetchone()
    if not saved or not saved[0] or saved[0] == "*":
        return None
    home = saved[0]
    latest = _local_round(con, work_date, home)
    try:
        evidence = _local_evidence(con, proof.identity(con), home, work_date)
    except ValueError:
        evidence = None
    entries = []
    _history(con, home, work_date, latest, evidence, entries, set(), offline=True)
    if entries:
        return {"scope": home, "hq": False, "work_date": work_date, "receipt_status": {"local_round": latest, "entries": entries}}
    return None


def _headquarters(con, entry, copies, conflicts, day, source, work_date, current, supported):
    from dgpc import peer_close

    latest = entry["local_round"]
    info = json.loads(day["live_json"]) if day and day["live_json"] else {}
    inv = (info or {}).get("receipt_inventory")
    covered = (source and source["checked_at"] and source["window_from"] and
               source["window_from"] <= work_date <= source["window_to"])
    known = current and bool(day or covered)
    missing = set()
    expected = None
    if day and day["frozen"] and copies:
        expected = peer_close.receipt_digest(entry["dong"], json.loads(day["figures_json"]), info or {})
    for copy in copies:
        s = copy["statement"]
        n = s["seq"]
        if known and (n > latest or (inv and n >= inv["from"] and not _contains(inv, n))):
            missing.add(n)
        if n == latest and expected is not None and (s["digest"] != expected or s["closed_at"] != day["closed_at"]):
            conflicts.add(n)
    if missing:
        # 뒤에 도착한 서명은 최신 확인 회차에 표시하되, 먼저 받은 목록을 복원 누락의 근거로 쓰지 않는다.
        through = (day or source)["receipt_through"]
        missing.intersection_update(wire.witnessed_rounds_through(con, copies[0], through))
    legacy = bool(latest and inv and not _contains(inv, latest))
    pending = {latest} if latest and not legacy else set()
    _compare(entry, copies, pending, missing, conflicts, legacy=legacy, supported=supported)
    # 동에서 먼저 동기화하면 서명은 오지만 본청의 집계 목록은 아직 이전 회차이다.
    # 이미 대조한 과거 누락이나 구버전 지점의 확인증 부재와 구분한다.
    if supported and entry["confirmed_round"] > latest and not (missing or conflicts):
        entry["state"] = "AWAITING_FIGURES"


def status(con, work_date, home, partners, sources, days, *, by_node=None):
    own = proof.identity(con)
    local_round = _local_round(con, work_date, home)
    bindings = {b["node_id"]: b for b in wire.bindings(con)}
    entries = []
    headquarters = home == "*"
    active_witnesses = set()
    evidence = None
    if not headquarters:
        try:
            evidence = _local_evidence(con, own, home, work_date)
        except ValueError:
            pass  # 해당 동의 표시를 INVALID로 돌리고 일반 업무 화면은 열어 둔다.
    for p in partners:
        if p["state"] == "REVOKED" or p["expired"]:
            continue
        node = p["node_id"]
        source, binding = sources.get(node), bindings.get(node)
        remote_home = (binding or {}).get("home") or (source or {}).get("home")
        if not remote_home or (headquarters and remote_home == "*") or (not headquarters and remote_home != "*"):
            continue
        dong = remote_home if headquarters else home
        if p["grant"] not in ("*", dong) or (source and source["scope"] not in ("*", dong)):
            continue
        day = days.get(node)
        received_seq = day["seq"] if day else 0
        latest = received_seq if headquarters else local_round
        entry = _entry(p["label"], dong, latest)
        entries.append(entry)
        if by_node is not None and binding and binding["supported"]:
            by_node[node] = entry  # 표시명이 같은 지점도 내부 연결 ID로만 대조한다.
        if not headquarters and evidence is None:
            entry["state"] = "INVALID"
            continue
        ledger = (binding or {}).get("ledger")
        supported = binding is None or bool(binding["supported"])
        try:
            if headquarters:
                copies = proof.receipts_for_day(con, ledger, own, dong, work_date) if ledger else []
                conflicts = set(proof.witness_conflicts_for_day(con, ledger, dong, work_date)) if ledger else set()
                _headquarters(con, entry, copies, conflicts, day, source, work_date, p["state"] == "OK", supported)
            else:
                if ledger:
                    active_witnesses.add(ledger)
                copies = proof.receipts_for_day(con, own, ledger, dong, work_date) if ledger else []
                _district(entry, copies, evidence, supported)
        except ValueError:
            entry["state"] = "INVALID"
        if headquarters and p["state"] == "WAITING" and entry["state"] == "NO_ROUND":
            entry["state"] = "UNREACHABLE"  # 연결되지 않아 동 PC가 마감했는지 알 수 없다. '확인할 마감 없음'이 아니다
    if not headquarters:
        _history(con, home, work_date, local_round, evidence, entries, active_witnesses)
    return {"local_round": local_round, "entries": entries}
