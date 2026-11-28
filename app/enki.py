"""Publishes finished builds to ENKI, so each student sees their own test results.

A build queued with publish=1 (manual run with "show to students", or a schedule created with it) is sent once
finished to AGORA_ENKI_URL/api/integrations/agora/results, signed with AGORA_ENKI_SECRET:
    X-Enki-Timestamp: <unix seconds>
    X-Enki-Signature: sha256=<HMAC-SHA256 of "<timestamp>.<body>">
ENKI finds the student from the repository name. The full output is sent only when the job allows it
(Settings: "students may read the full output"), since it can reveal the tests themselves.
"""
import hashlib
import hmac
import json
import logging
import threading
import time
import urllib.error
import urllib.request

from . import config, db

log = logging.getLogger("agora.enki")
ATTEMPTS = 4
MAX_LOG = 200_000


def enabled() -> bool:
    return bool(config.ENKI_URL and config.ENKI_SECRET)


def payload(build_id: int) -> dict | None:
    with db.read() as c:
        b = db.row(
            c,
            "SELECT b.*, j.name AS job_name, j.enki_log, r.url AS repo_url FROM builds b "
            "JOIN jobs j ON j.id=b.job_id JOIN repos r ON r.id=b.repo_id WHERE b.id=?",
            build_id,
        )
    if not b or not b["publish"] or b["status"] not in ("success", "failed", "timeout", "error"):
        return None
    style = json.loads(b["style"]) if b["style"] else None
    if style and "error" in style:
        style = None
    out = {
        "source": "agora", "build_id": b["id"], "job": b["job_name"], "repo": b["repo_url"], "status": b["status"],
        "score": b["score"], "failed_tests": json.loads(b["failed_tests"]) if b["failed_tests"] else [],
        "style": style, "commit": b["commit_sha"], "finished_at": b["finished_at"], "log": None,
    }
    if b["enki_log"]:
        from .runner import log_path
        p = log_path(b["id"])
        if p.exists():
            out["log"] = p.read_bytes()[-MAX_LOG:].decode(errors="replace")
    return out


def sign(body: bytes, timestamp: str) -> str:
    return "sha256=" + hmac.new(config.ENKI_SECRET.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def send(build_id: int) -> None:
    data = payload(build_id)
    if data is None:
        return
    body = json.dumps(data).encode()
    delay = 5
    for attempt in range(1, ATTEMPTS + 1):
        ts = str(int(time.time()))  # signed per attempt: ENKI refuses deliveries older than 5 minutes
        req = urllib.request.Request(
            f"{config.ENKI_URL}/api/integrations/agora/results", data=body, method="POST",
            headers={"Content-Type": "application/json", "X-Enki-Timestamp": ts, "X-Enki-Signature": sign(body, ts)},
        )
        try:
            with urllib.request.urlopen(req, timeout=20):
                return
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 404, 413, 422):  # will not get better: unknown repository, bad secret…
                log.warning("ENKI refused build %s: %s %s", build_id, e.code, e.read()[:200])
                return
            err = f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError) as e:
            err = str(e)
        log.warning("publishing build %s to ENKI failed (attempt %s): %s", build_id, attempt, err)
        time.sleep(delay)
        delay *= 3


def publish_later(build_id: int) -> None:
    """Never blocks the runner: delivery happens in a daemon thread."""
    if enabled():
        threading.Thread(target=send, args=(build_id,), daemon=True, name=f"enki-{build_id}").start()
