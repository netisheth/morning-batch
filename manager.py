"""The manager's buttons. The only code that writes to the approvals table."""
import store


def approve(db_path, plan_id):
    return save_decision(db_path, plan_id, "approved")


def reject(db_path, plan_id):
    return save_decision(db_path, plan_id, "rejected")


def save_decision(db_path, plan_id, decision):
    conn = store.open_store(db_path)
    try:
        now = store.get_now(conn)
        request = conn.execute("SELECT * FROM approval_requests WHERE plan_id = ?", [plan_id]).fetchone()
        if request is None:
            return {"ok": False, "reason": f"No approval was requested for {plan_id}"}
        if now >= request["reply_by"]:
            return {"ok": False, "reason": f"The request for {plan_id} expired at {request['reply_by']}"}
        if conn.execute("SELECT 1 FROM approvals WHERE plan_id = ?", [plan_id]).fetchone():
            return {"ok": False, "reason": f"{plan_id} already has a decision"}
        # The approval ends when the request would have: the numbers go stale either way.
        store.insert(conn, "approvals", {"plan_id": plan_id, "decision": decision,
                                         "decided_at": now, "expires_at": request["reply_by"]})
        return {"ok": True, "plan_id": plan_id, "decision": decision, "expires_at": request["reply_by"]}
    finally:
        conn.close()
