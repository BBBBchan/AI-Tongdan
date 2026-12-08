"""Configure local publication pacing without contacting Bilibili or submitting media."""
from __future__ import annotations

import argparse
from copy import deepcopy
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from clipper.config import Settings
from clipper.publication_schedule import PublicationSchedule, ScheduleError
from scripts.run_scheduled_publications import read_snapshot


def configure(data_dir, account_uid, *, mode="new-only", daily_limit=35,
              pacing="spread", allow_inventory=False, autostart=False, clock=time.time):
    if mode not in {"new-only", "inventory"} or pacing not in {"spread", "immediate", "four-hour"}:
        raise ValueError("Unknown publication policy")
    if daily_limit not in {30, 35} or type(daily_limit) is not int:
        raise ValueError("Daily limit must be 30 or 35")
    if mode == "inventory" and not allow_inventory:
        raise ValueError("Inventory mode requires --allow-inventory")
    schedule = PublicationSchedule(data_dir, clock=clock)
    gate = schedule.snapshot()
    if not gate.get("enabled"):
        now = clock()
        schedule.initialize({"requested_at": now, "first_probe_at": now + 28800,
            "cooldown_seconds": 28800, "minimum_score": 88, "rolling_window_seconds": 3600,
            "max_submissions_per_window": 5, "order": "newest_first"}, account_uid=account_uid)
    elif str(gate.get("account_uid")) != str(account_uid):
        raise ValueError("The configured account differs from the existing schedule")
    worker_state = Path(data_dir) / "scheduled-publications/status.json"
    if worker_state.exists():
        import json
        worker = json.loads(worker_state.read_text())
        if worker.get("intent") or (worker.get("priority_backlog") or {}).get("phase") in {"active", "completing"}:
            raise ValueError("Reconcile the active publication or priority plan before reconfiguration")
    ranked = []
    if mode == "inventory":
        snapshot = read_snapshot(data_dir)
        reserved = {row.get("job_id") for row in snapshot["publications"]
                    if row.get("status") != "failed" or row.get("aid") or row.get("bvid")}
        ranked = sorted([job for job in snapshot["jobs"]
            if job.get("status") == "complete" and not job.get("superseded_by")
            and job["id"] not in reserved and (job.get("anchor") or {}).get("score", 0) >= 88
            and (job.get("live_publication_review") or {}).get("outcome",
                (job.get("live_publication_review") or {}).get("status")) == "ready"],
            key=lambda job: ((job.get("anchor") or {}).get("score", 0), job.get("created_at", 0)),
            reverse=True)
    with schedule._locked():
        state = schedule._read()
        if state.get("inflight"):
            raise ValueError("A publication is in progress; retry configuration after reconciliation")
        config = state.setdefault("config", {})
        previous = deepcopy(config)
        config.pop("daily_bonus", None)
        config["daily_limit"] = deepcopy(schedule.DAILY_35 if daily_limit == 35 else schedule.DAILY_30)
        config["pacing_policy"] = deepcopy({"spread": schedule.BACKFILL_SPREAD,
            "immediate": schedule.IMMEDIATE_POLICY, "four-hour": schedule.RANDOM_FOUR}[pacing])
        old_scope = config.get("submission_scope") or {}
        cutoff = max(clock(), old_scope.get("not_before") or 0)
        if state["phase"] == "cooldown":
            cutoff = max(cutoff, state["next_attempt_at"])
        config["submission_scope"] = {"mode": "new_only", "not_before": cutoff,
                                      "renew_after_failure": True}
        config["inventory_backfill"] = {"enabled": mode == "inventory", "order": "score_desc",
            "minimum_score": 88, "job_ids": [job["id"] for job in ranked], "created_at": clock()}
        config["autostart_worker"] = bool(autostart)
        state.setdefault("operator_policy_changes", []).append({"at": clock(),
            "reason": "Explicit local schedule configuration", "previous_config": previous,
            "mode": mode, "daily_limit": daily_limit, "pacing": pacing})
        # Submission history, original request, cooldowns and exemptions remain unchanged.
        schedule._write(state)
    return schedule.safe_summary(), len(ranked)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--account-uid", type=int, required=True)
    parser.add_argument("--mode", choices=["new-only", "inventory"], default="new-only")
    parser.add_argument("--daily-limit", type=int, choices=[30, 35], default=35)
    parser.add_argument("--pacing", choices=["spread", "immediate", "four-hour"], default="spread")
    parser.add_argument("--allow-inventory", action="store_true")
    parser.add_argument("--autostart", action="store_true")
    args = parser.parse_args()
    if args.account_uid <= 0:
        parser.error("A positive account UID is required")
    try:
        summary, count = configure(args.data_dir or Settings.from_env().data_dir,
            args.account_uid, mode=args.mode, daily_limit=args.daily_limit, pacing=args.pacing,
            allow_inventory=args.allow_inventory, autostart=args.autostart)
    except (ValueError, OSError, ScheduleError):
        parser.exit(1, "Cannot configure this schedule; verify account, policy and active publication state.\n")
    print("Local schedule configured; daily limit:", summary["daily_quota"]["limit"],
          "; inventory enabled:", args.mode == "inventory", "; frozen candidates:", count)
    print("No media submitted. A new schedule starts with an eight-hour recovery probe delay.")


if __name__ == "__main__":
    main()
