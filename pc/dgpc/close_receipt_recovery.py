"""동이 보관한 본청 서명을 원래 본청에 돌려주어, 두 장부가 차례로 복원된 경우도 대조한다."""
from __future__ import annotations

import json

from dgpc import close_receipt_store as proof
from dgpc.core import tx


def setup_schema(con):
    """회차 원본과 나중에 돌아온 확인증이 한 발송 순번을 쓰도록 같은 트랜잭션에서 색인한다."""
    with tx(con):
        con.execute("""CREATE TABLE IF NOT EXISTS close_receipt_district_outbox(
            id INTEGER PRIMARY KEY AUTOINCREMENT, origin TEXT NOT NULL, dong TEXT NOT NULL,
            statement_id INTEGER UNIQUE REFERENCES close_receipt_statement(id) ON DELETE CASCADE,
            copy_id INTEGER UNIQUE REFERENCES close_receipt_copy(id) ON DELETE CASCADE,
            CHECK((statement_id IS NULL) <> (copy_id IS NULL)))""")
        con.execute("""CREATE INDEX IF NOT EXISTS close_receipt_district_send
            ON close_receipt_district_outbox(origin,dong,id)""")
        con.execute("""CREATE INDEX IF NOT EXISTS close_receipt_signed_copies
            ON close_receipt_copy(origin,witness,dong,id)""")
        con.execute("""CREATE TRIGGER IF NOT EXISTS close_receipt_log_statement
            AFTER INSERT ON close_receipt_statement BEGIN
            INSERT INTO close_receipt_district_outbox(origin,dong,statement_id)
            VALUES(NEW.origin,NEW.dong,NEW.id); END""")
        con.execute("""CREATE TRIGGER IF NOT EXISTS close_receipt_log_own_copy
            AFTER INSERT ON close_receipt_copy WHEN NEW.issued=0
            AND NEW.origin=(SELECT public_key FROM close_receipt_identity WHERE id=1) BEGIN
            INSERT INTO close_receipt_district_outbox(origin,dong,copy_id)
            VALUES(NEW.origin,NEW.dong,NEW.id); END""")
        # 이미 원본만 교환하던 장부도 기존 원본의 책갈피를 계속 사용할 수 있다.
        con.execute("""INSERT OR IGNORE INTO close_receipt_district_outbox(id,origin,dong,statement_id)
            SELECT id,origin,dong,id FROM close_receipt_statement ORDER BY id""")
        con.execute("""INSERT INTO close_receipt_district_outbox(origin,dong,copy_id)
            SELECT c.origin,c.dong,c.id FROM close_receipt_copy c WHERE c.issued=0
            AND c.origin=(SELECT public_key FROM close_receipt_identity WHERE id=1)
            AND NOT EXISTS (SELECT 1 FROM close_receipt_district_outbox q WHERE q.copy_id=c.id)
            ORDER BY c.id""")


def district_page(con, witness, dong, after, limit):
    proof._check_page(after, limit)
    origin = proof.identity(con)
    records = con.execute("""SELECT q.id,s.document,c.document FROM close_receipt_district_outbox q
        LEFT JOIN close_receipt_statement s ON s.id=q.statement_id
        LEFT JOIN close_receipt_copy c ON c.id=q.copy_id
        WHERE q.origin=? AND q.dong=? AND q.id>? AND
          (s.id IS NOT NULL OR (c.witness=? AND NOT EXISTS (
            SELECT 1 FROM close_receipt_statement x WHERE x.origin=c.origin AND x.dong=c.dong
            AND x.work_date=c.work_date AND x.seq=c.seq
            AND json_extract(x.document,'$.sig')=json_extract(c.document,'$.statement.sig'))))
        ORDER BY q.id LIMIT ?""", (origin, dong, after, witness, limit))
    result = []
    for number, statement, receipt in records:
        if statement is not None:
            document = proof._verified_statement(json.loads(statement), origin, dong)
        else:
            document = proof._verified_receipt(json.loads(receipt), origin, witness, dong)
        result.append((number, document))
    return result


def issued_page(con, origin, dong, after, limit):
    """본청 자신의 기존 서명이 붙은 확인증을 원래 동에 돌려준다. 유효한 충돌본도 보존한다."""
    proof._check_page(after, limit)
    witness = proof.identity(con)
    records = con.execute("""SELECT id,document FROM close_receipt_copy
        WHERE origin=? AND witness=? AND dong=? AND id>? ORDER BY id LIMIT ?""",
                          (origin, witness, dong, after, limit))
    return [(number, proof._verified_receipt(json.loads(doc), origin, witness, dong)) for number, doc in records]


def restore_issued(con, receipt, origin, dong):
    """재승인된 동과 이 본청이 이미 함께 서명한 사본만 복구한다."""
    witness = proof.identity(con)
    verified = proof._verified_receipt(receipt, origin, witness, dong)
    statement = verified["statement"]
    with tx(con):
        original = con.execute("""SELECT document FROM close_receipt_copy WHERE issued=1 AND
            origin=? AND witness=? AND dong=? AND work_date=? AND seq=?""",
                               (origin, witness, dong, statement["work_date"], statement["seq"])).fetchone()
        if original is None:
            proof._save_copy(con, verified, 1)
        elif proof._verified_receipt(json.loads(original[0]), origin, witness, dong) != verified:
            proof._save_copy(con, verified, 0)
            con.execute("""INSERT OR IGNORE INTO close_receipt_conflict(origin,dong,work_date,seq,other_statement)
                VALUES(?,?,?,?,?)""", (origin, dong, statement["work_date"], statement["seq"], proof._json(statement)))


def may_release(document, *, headquarters, own, remote, dong):
    if "statement" in document:
        origin, witness = (remote, own) if headquarters else (own, remote)
        statement = document["statement"]
        return (document.get("witness") == witness and isinstance(statement, dict)
                and statement.get("origin") == origin and statement.get("dong") == dong)
    return not headquarters and document.get("origin") == own and document.get("dong") == dong
