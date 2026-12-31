"""Create private synthetic receipts in temporary Task databases for offline tests."""

from fast_transfer.task import encoded
from fast_transfer.task_upload import _tables


def seed_verification(task, receipt, account, *, blocks=None, required=None, index=0):
    """Use the ordinary intent/confirmation transactions, without an HTTP client."""
    with task.locked() as db:
        manifest, settings, _ = task.context(db)
        _tables(db)
        identity = {k: receipt[k] for k in ("bytes", "md5", "sha256")}
        target = receipt["path"]
        directory = target.rsplit("/", 1)[0]
        step = settings["part_bytes"]
        blocks = [identity["md5"]] if blocks is None else blocks
        if required is None:
            required = list(range(len(blocks)))
        with db:
            if index == 0:
                db.execute("INSERT INTO upload_context VALUES(1,'official-api',?)", (account,))
            db.execute(
                "UPDATE files SET phase='source_verified',source_receipt=? WHERE idx=?",
                (encoded(identity), index),
            )

        def confirm(operation, data, part=-1):
            intent = dict(
                task_spec_sha256=task.spec_digest(manifest, settings),
                account_sha256=account,
                source_sha256=None if operation == "directory" else identity["sha256"],
                target=directory if operation == "directory" else target,
                operation=operation,
                part=part,
                part_md5=blocks[part] if part >= 0 else None,
            )
            fingerprint = task.begin_operation(index, operation, intent, part=part, _db=db)
            task.finish_operation(index, operation, fingerprint, data, part=part, _db=db)

        if index == 0:
            confirm("directory", dict(path=directory, fs_id=42))
        confirm(
            "precreate",
            dict(
                path=target,
                size=identity["bytes"],
                hashes=blocks,
                uploadid="fixture-session",
                required=required,
                host="d.pcs.baidu.com",
                directory_id=42,
            ),
        )
        for i in required:
            size = min(step, identity["bytes"] - i * step)
            confirm("part", dict(part=i, md5=blocks[i], bytes=size), i)
        confirm("commit", dict(path=target, size=identity["bytes"], fs_id=receipt["fs_id"]))
        with db:
            db.execute(
                "INSERT INTO verifications VALUES(?,'official-api',?,1)", (index, encoded(receipt))
            )
            db.execute("UPDATE files SET phase='cloud_verified' WHERE idx=?", (index,))
