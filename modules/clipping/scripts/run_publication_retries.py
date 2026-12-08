#!/usr/bin/env python3
"""Retry a frozen list of reviewed failed publications through the local API.

No database, browser credentials, or platform API is accessed. At most one
backlog item is pending; current live uploads get the first available slot.
Every POST has a durable intent. An unacknowledged POST is never repeated.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import time
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[1]
ACTIVE = {"queued", "uploading", "submitting"}
SUCCESS = {"submitted", "published"}
PROTECTED = {"private", "rejected", "uncertain"}
DONE = {"submitted", "skipped_protected", "held"}
METADATA_KEYS = {"title", "description", "tags", "tid", "copyright", "source"}
ID = re.compile(r"[a-f0-9]{16}\Z")
SHA = re.compile(r"[a-f0-9]{64}\Z")


class RetryError(RuntimeError):
    """Only fixed public codes are written to operational receipts."""


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        with temporary.open("w") as handle:
            os.chmod(temporary, 0o600)
            handle.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def exclusive_lock(path):
    lock = Path(str(path) + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+") as handle:
        os.chmod(lock, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RetryError("retry_worker_already_running") from None
        yield


def validate_plan(plan):
    if (not isinstance(plan, dict) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(plan.get("id", "")))
            or not isinstance(plan.get("items"), list) or not plan["items"]):
        raise RetryError("invalid_frozen_plan")
    jobs, publications = set(), set()
    for item in plan["items"]:
        if (not isinstance(item, dict) or not ID.fullmatch(str(item.get("job_id", "")))
                or not ID.fullmatch(str(item.get("publication_id", "")))
                or item["job_id"] in jobs or item["publication_id"] in publications):
            raise RetryError("invalid_or_duplicate_plan_identity")
        jobs.add(item["job_id"]); publications.add(item["publication_id"])
        uid = item.get("expected_account_uid")
        if isinstance(uid, bool) or not re.fullmatch(r"[1-9][0-9]*", str(uid)):
            raise RetryError("invalid_expected_account")
        media = item.get("expected_media")
        if (not isinstance(media, dict) or set(media) != {"video_sha256", "cover_sha256"}
                or any(not isinstance(v, str) or not SHA.fullmatch(v) for v in media.values())):
            raise RetryError("invalid_frozen_media")
        metadata = item.get("metadata")
        if (not isinstance(metadata, dict) or set(metadata) != METADATA_KEYS
                or not isinstance(metadata["title"], str) or not 1 <= len(metadata["title"].strip()) <= 80
                or not isinstance(metadata["description"], str) or len(metadata["description"]) > 2000
                or not isinstance(metadata["source"], str) or len(metadata["source"]) > 200
                or type(metadata["tid"]) is not int or metadata["tid"] <= 0
                or type(metadata["copyright"]) is not int or metadata["copyright"] not in {1, 2}
                or not isinstance(metadata["tags"], list) or not 1 <= len(metadata["tags"]) <= 10
                or any(not isinstance(tag, str) or not tag.strip() for tag in metadata["tags"])):
            raise RetryError("invalid_frozen_metadata")
    return plan


class Workbench:
    def __init__(self, base_url):
        parsed = urlsplit(base_url)
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"}):
            raise RetryError("local_workbench_required")
        self.client = httpx.Client(base_url=base_url.rstrip("/"), timeout=60, trust_env=False,
                                   follow_redirects=False)

    def get(self, path):
        response = self.client.get(path)
        response.raise_for_status()
        return response.json()

    def submit(self, item):
        payload = {**deepcopy(item["metadata"]), "expected_media": item["expected_media"],
                   "expected_account_uid": int(item["expected_account_uid"])}
        response = self.client.post(f"/api/jobs/{item['job_id']}/publish", json=payload)
        response.raise_for_status()
        return response.json()

    def close(self):
        self.client.close()


class RetryWorker:
    def __init__(self, plan, state_path, api, *, exports_dir=None, clock=time.time):
        self.plan = deepcopy(validate_plan(plan))
        self.path, self.api, self.clock = Path(state_path), api, clock
        self.exports = Path(exports_dir) if exports_dir else ROOT / "data/exports"
        digest = fingerprint(self.plan)
        if self.path.exists():
            self.state = json.loads(self.path.read_text())
            if self.state.get("plan_sha256") != digest:
                raise RetryError("frozen_plan_changed")
        else:
            self.state = {"version": 1, "id": self.plan["id"], "plan_sha256": digest,
                          "created_at": self.clock(), "status": "ready", "next_due": None,
                          "records": {}}
        self.save()

    def save(self):
        self.state["updated_at"] = self.clock()
        atomic_json(self.path, self.state)

    def halt(self, reason, record=None):
        if record is not None:
            record.update(status="held", reason=reason, finished_at=self.clock())
        self.state.update(status="halted", halt_reason=reason, next_due=None)
        self.save()

    def hold(self, record, reason):
        record.update(status="held", reason=reason, finished_at=self.clock(), intent=None)
        self.state.update(status="ready", next_due=None)
        self.save()

    @staticmethod
    def media_hash(path):
        if not path.is_file() or path.is_symlink():
            raise RetryError("frozen_media_missing")
        sha = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                sha.update(block)
        return sha.hexdigest()

    def validate_current(self, item, publication):
        if (publication.get("id") != item["publication_id"]
                or publication.get("job_id") != item["job_id"]):
            raise RetryError("publication_identity_changed")
        if publication.get("status") != "failed" or publication.get("aid") or publication.get("bvid"):
            raise RetryError("publication_not_definitely_unsubmitted")
        if (publication.get("metadata") != item["metadata"]
                or publication.get("expected_media") != item["expected_media"]):
            raise RetryError("reviewed_publication_changed")
        job = self.api.get(f"/api/jobs/{item['job_id']}")
        duration = job.get("duration")
        if (job.get("id") != item["job_id"] or job.get("status") != "complete"
                or type(duration) not in {int, float} or not math.isfinite(duration) or duration < 60
                or (job.get("options") or {}).get("resolution") != 1080
                or (job.get("anchor") or {}).get("score", 0) < 85
                or job.get("superseded_by")):
            raise RetryError("completed_clip_requirements_changed")
        if job.get("publication_metadata") != item["metadata"]:
            raise RetryError("reviewed_copy_changed")
        folder = self.exports / item["job_id"]
        try:
            review = json.loads((folder / "publication-review.json").read_text())
        except (OSError, ValueError):
            raise RetryError("approved_editorial_receipt_missing") from None
        if review.get("status") != "ready" or (review.get("decision") or {}).get("ready") is not True:
            raise RetryError("editorial_approval_not_ready")
        actual = {key: self.media_hash(folder / filename) for key, filename in
                  (("video_sha256", "clip.mp4"), ("cover_sha256", "cover.jpg"))}
        if actual != item["expected_media"]:
            raise RetryError("reviewed_media_changed")

    def failed_attempt(self, record, publication):
        code = publication.get("platform_code")
        record["attempts"][-1].update(completed_at=self.clock(), result="failed", platform_code=code)
        record["intent"] = None
        record["last_platform_code"] = code
        if code in {601, 406}:
            if len(record["attempts"]) >= 3:
                return self.halt("rate_limit_retry_budget_exhausted", record)
            delay = min(1800, 300 * 2 ** (len(record["attempts"]) - 1))
            record.update(status="retry_wait", retry_at=self.clock() + delay)
            self.state.update(status="cooldown", next_due=record["retry_at"])
            self.save()
        elif code == 137022:
            self.halt("platform_rejected_again_137022", record)
        elif code in {-101, -111} or any(word in str(publication.get("error") or "") for word in ("登录", "账号")):
            self.halt("authentication_or_account_failure", record)
        else:
            self.hold(record, "definite_submission_failure")

    def tick(self):
        if self.state["status"] in {"halted", "complete"}:
            return
        if (self.state.get("next_due") or 0) > self.clock():
            return
        item = next((row for row in self.plan["items"]
                     if self.state["records"].get(row["job_id"], {}).get("status") not in DONE), None)
        if item is None:
            self.state.update(status="complete", completed_at=self.clock(), next_due=None)
            self.save()
            return
        record = self.state["records"].setdefault(item["job_id"], {
            "publication_id": item["publication_id"], "status": "pending", "attempts": [], "intent": None})
        self.state["current_job_id"] = item["job_id"]
        publications = self.api.get("/api/publications")["publications"]
        current = next((p for p in publications if p.get("id") == item["publication_id"]), None)
        if not current or current.get("job_id") != item["job_id"]:
            return self.halt("publication_identity_missing_or_changed", record)
        status = current.get("status")
        if status in SUCCESS:
            record.update(status="submitted", platform_status=status, bvid=current.get("bvid"),
                          aid=current.get("aid"), url=current.get("url"), finished_at=self.clock(), intent=None)
            self.state.update(status="ready", next_due=None)
            self.save()
            return
        if status in PROTECTED:
            record.update(status="skipped_protected", platform_status=status, finished_at=self.clock(), intent=None)
            self.state.update(status="ready", next_due=None)
            self.save()
            return
        if status in ACTIVE:
            if record.get("intent"):
                # Seeing our row leave failed reconciles a lost local response.
                record["intent"]["response_confirmed"] = True
                record["attempts"][-1]["acknowledged_by_state"] = True
            record.update(status="waiting_submission", platform_status=status)
            self.state.update(status="waiting_submission", next_due=None)
            self.save()
            return
        if record.get("intent"):
            if status == "failed" and record["intent"].get("response_confirmed"):
                return self.failed_attempt(record, current)
            return self.halt("post_result_needs_reconciliation", record)
        if any(p.get("status") in ACTIVE for p in publications):
            self.state.update(status="waiting_live_upload", next_due=None)
            self.save()
            return
        account = self.api.get("/api/publishing/account")
        if not account.get("logged_in") or str(account.get("uid")) != str(item["expected_account_uid"]):
            return self.halt("account_unavailable_or_changed", record)
        try:
            self.validate_current(item, current)
        except RetryError as exc:
            return self.hold(record, str(exc))
        attempt = {"number": len(record["attempts"]) + 1, "requested_at": self.clock(),
                   "expected_media": item["expected_media"], "metadata_sha256": fingerprint(item["metadata"])}
        record["attempts"].append(attempt)
        record.update(status="dispatching", intent={**attempt, "response_confirmed": False})
        self.state.update(status="dispatching", next_due=None)
        self.save()  # fsync BEFORE the non-idempotent local request.
        try:
            response = self.api.submit(item)
        except Exception:
            record["attempts"][-1]["local_response"] = "unknown"
            self.state["status"] = "reconciling_post"
            self.save()
            return
        if (response.get("id") != item["publication_id"] or response.get("job_id") != item["job_id"]
                or response.get("status") not in ACTIVE | SUCCESS):
            return self.halt("post_response_identity_or_status_unexpected", record)
        record["intent"]["response_confirmed"] = True
        record["attempts"][-1]["local_response"] = "accepted"
        record["status"] = "waiting_submission"
        self.state["status"] = "waiting_submission"
        self.save()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:6880")
    parser.add_argument("--poll-seconds", type=float, default=10)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.poll_seconds <= 60:
        parser.error("poll-seconds must be between 1 and 60")
    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with exclusive_lock(args.state):
        api = Workbench(args.base_url)
        try:
            worker = RetryWorker(json.loads(args.plan.read_text()), args.state, api)
            worker.state["pid"] = os.getpid()
            worker.save()
            while not stopping:
                try:
                    worker.tick()
                    worker.state.pop("last_transport_error", None)
                except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
                    worker.state["last_transport_error"] = "local_workbench_temporarily_unavailable"
                    worker.save()
                print(json.dumps({key: worker.state.get(key) for key in
                    ("status", "current_job_id", "next_due", "halt_reason")}), flush=True)
                if args.once or worker.state["status"] in {"complete", "halted"}:
                    break
                deadline = time.monotonic() + args.poll_seconds
                while not stopping and time.monotonic() < deadline:
                    time.sleep(min(.5, max(0, deadline - time.monotonic())))
        finally:
            api.close()


if __name__ == "__main__":
    main()
