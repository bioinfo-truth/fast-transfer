"""Reconcile legacy whole-file staging under the order executor lock.

An unknown Baidu result may only reconcile an already absent object. Even
after a proven rejection the order stays held and its original intent stays
unknown for audit. This path has no delivery or retry authority.
"""

import re

from .task import Task, encoded, fail, read_json


def _snapshot(store, db, claim, backend, *, required):
    request, index = scope = claim["request_id"], claim["index"]
    phase, size, raw = store._claim(db, claim)
    if phase != "staged" or store._prefetch_claim(db) is not None:
        if required:
            fail("r2_precreate_cleanup_scope")
        return None
    rows = db.execute(
        """SELECT kind,part,intent FROM r2_operations
        WHERE request_id=? AND idx=? AND outcome='unknown'""",
        scope,
    ).fetchall()
    pending = {(kind, part): intent for kind, part, intent in rows}
    pre = pending.get(("baidu_precreate", -1))
    cleanup = pending.get(("r2_precreate_cleanup", -1))
    if pre is None:
        if required or cleanup is not None:
            fail("r2_precreate_cleanup_scope")
        return None
    if not required and cleanup is None and not hasattr(backend, "existing_r2_object"):
        return None
    task = Task(store.tasks, claim["job_id"])
    with task.locked() as td:
        manifest, settings, _ = task.context(td)
        binding = db.execute(
            """SELECT b.spec_sha256 FROM task_bindings b JOIN r2_order_state o
            ON b.request_id=o.request_id AND b.job_id=o.job_id
            WHERE b.request_id=? AND b.job_id=? AND o.state='ready'""",
            (request, task.job_id),
        ).fetchone()
        if not binding or binding[0] != task.spec_digest(manifest, settings):
            fail("r2_task_binding_changed")
    if type(index) is not int or not 0 <= index < len(manifest["files"]):
        fail("r2_precreate_cleanup_scope")
    entry = manifest["files"][index]
    key = f"orders/{task.job_id}/{index}/{entry['name']}"
    data = read_json(raw)
    etag = data["r2_etag"]
    completed = db.execute(
        """SELECT receipt FROM r2_operations WHERE request_id=? AND idx=?
        AND kind='r2_complete' AND part=-1 AND outcome='confirmed'""",
        scope,
    ).fetchone()
    expected = {"key": key, "bytes": size, "etag": etag}
    permission = {**expected, "failed_method": "precreate", "errno": 20016}
    intent = {"remote": data["remote"], "bytes": size, "blocks": data["source"]["blocks"]}
    if hasattr(backend, "version_sha256"):
        intent["backend_version"] = backend.version_sha256
    # Journal values are canonical JSON. Comparing serialized values also
    # rejects true or 1.0 in place of the integer 1.
    if (
        not completed
        or completed[0] != encoded(expected)
        or data["key"] != key
        or type(size) is not int
        or size != entry["size"]
        or type(etag) is not str
        or not re.fullmatch(r'"[a-zA-Z0-9._:-]+"|[a-zA-Z0-9._:-]+', etag)
        or pre != encoded(intent)
        or len(pending) != 1 + int(cleanup is not None)
        or cleanup not in (None, encoded(expected), encoded(permission))
    ):
        fail("r2_precreate_cleanup_scope")
    return raw, expected, permission, cleanup


def reconcile_precreate(store, backend, claim, *, rejected=False):
    """Run before any prefetch or Baidu part, with a fenced writer."""
    if type(rejected) is not bool:
        fail("r2_precreate_cleanup_scope")
    with store.queue._locked() as db:
        snapshot = _snapshot(store, db, claim, backend, required=rejected)
    if snapshot is None:
        return None
    raw, expected, permission, cleanup = snapshot
    if rejected:
        if cleanup is not None:
            fail("r2_precreate_cleanup_scope")
        store.begin(claim, "r2_precreate_cleanup", permission)
        cleanup = encoded(permission)

    def recheck(db):
        if _snapshot(store, db, claim, backend, required=True) != (
            raw,
            expected,
            permission,
            cleanup,
        ):
            fail("r2_claim_changed")

    if backend.confirm_stopped(claim) is not True:
        fail("r2_worker_stop_unconfirmed")
    obj = backend.existing_r2_object(claim, read_json(raw))
    authorized = cleanup == encoded(permission)
    if obj is not None:
        if not authorized:
            return None
        if encoded(obj) != encoded(expected):
            fail("r2_precreate_object_changed")
        # HEAD can race a pause or a changed claim. Serialize the conditional
        # delete with queue control operations. Never retry without If-Match.
        with store.queue._locked() as db:
            recheck(db)
            backend.delete_rejected_r2(claim, read_json(raw))
    proof = backend.confirm_r2_missing(claim, read_json(raw))
    if encoded(proof) != encoded({"key": expected["key"], "http_status": 404}):
        fail("r2_cleanup_unconfirmed")

    reason = "r2_baidu_precreate_rejected" if authorized else "r2_precreate_unknown_source_missing"
    scope = claim["request_id"], claim["index"]
    with store.queue._locked() as db, db:
        recheck(db)
        if cleanup is not None:
            updated = db.execute(
                """UPDATE r2_operations SET outcome='confirmed',receipt=?
                WHERE request_id=? AND idx=? AND kind='r2_precreate_cleanup' AND part=-1
                AND outcome='unknown' AND intent=?""",
                (encoded(proof), *scope, cleanup),
            )
            if updated.rowcount != 1:
                fail("r2_precreate_cleanup_scope")
        else:
            db.execute(
                """INSERT INTO r2_operations VALUES(?,?,'r2_missing',-1,?,'confirmed',?)""",
                (*scope, encoded({"key": expected["key"]}), encoded(proof)),
            )
        db.execute(
            "UPDATE r2_files SET phase='held',reserved=0 WHERE request_id=? AND idx=?", scope
        )
        db.execute(
            "UPDATE r2_order_state SET state='held',reason=? WHERE request_id=?",
            (reason, claim["request_id"]),
        )
        db.execute("UPDATE r2_service SET active=NULL WHERE id=1")
    return {
        "status": "order_held_after_failure",
        "request_id": claim["request_id"],
        "index": claim["index"],
        "reason": reason,
        "r2_cleanup": "confirmed_missing",
        "delivered": False,
    }
