#!/usr/bin/env python3
"""Run one scratch sweep. Started by the supervisor; a dry run without --apply.

By hand, `scratch-cleanup.py --config .orchestrator/config.json` lists what the
configured policy would remove and changes nothing.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common import atomic_write_text, config_path, load_config, utc_now  # noqa: E402
from control_plane.infra.scratch_cleanup import (  # noqa: E402
    Sweep,
    append_sweep_log,
    open_task_texts,
    prune_sweep_logs,
    scratch_cleanup_settings,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="read settings and paths from this config")
    parser.add_argument("--settings", type=json.loads)
    parser.add_argument("--repo-root", type=Path)
    parser.add_argument("--state-file", type=Path)
    parser.add_argument("--status-file", type=Path)
    parser.add_argument("--report-dir", type=Path)
    parser.add_argument("--apply", action="store_true", help="delete; default is dry-run")
    args = parser.parse_args()
    if args.config:
        config = load_config(args.config)
        args.settings = args.settings or scratch_cleanup_settings(config)
        args.state_file = args.state_file or config_path(config, "state_file")
        args.status_file = args.status_file or config_path(config, "status_file")
        args.repo_root = args.repo_root or args.status_file.parent
    if not (args.settings and args.repo_root and args.state_file and args.status_file):
        parser.error("pass --config, or --settings with every path")
    if args.apply and not args.report_dir:
        parser.error("--apply needs --report-dir")
    if args.apply and not args.settings.get("enabled"):
        parser.error("--apply needs a policy that is enabled")

    lock = None
    if args.report_dir:
        args.settings.setdefault("archive_root", str(args.report_dir / "archive"))
        args.report_dir.mkdir(parents=True, exist_ok=True)
        lock = (args.report_dir / "sweep.lock").open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # The previous sweep is still going.
    elif args.state_file:
        args.settings.setdefault("archive_root", str(args.state_file.parent / "scratch-cleanup" / "archive"))
    os.nice(10)
    sweep = None
    try:
        # An unreadable state would hide which runs are alive, so it is fatal.
        state_text = args.state_file.read_text(encoding="utf-8")
        status_text = args.status_file.read_text(encoding="utf-8")
        board = json.loads(status_text)
        sweep = Sweep(
            args.settings,
            repo_root=args.repo_root,
            state=json.loads(state_text),
            state_file=args.state_file,
            status_file=args.status_file,
            documents=(state_text, status_text),
            open_documents=open_task_texts(board),
            apply=args.apply,
            record=partial(append_sweep_log, args.report_dir) if args.report_dir else None,
        )
        report = sweep.run()
    except Exception as exc:
        # What was removed before the failure stays removed, so it is reported.
        report = sweep.report() if sweep else {
            "finished_at": utc_now(), "applied": args.apply, "removed": 0, "bytes": 0, "errors": []}
        report["errors"] = [f"{type(exc).__name__}: {exc}"[:240], *report["errors"]]
        if args.report_dir:
            atomic_write_text(args.report_dir / "last-report.json", json.dumps(report))
        print(json.dumps(report), file=sys.stderr)
        return 1
    if args.report_dir:
        prune_sweep_logs(args.report_dir, float(args.settings["log_retention_days"]))
        atomic_write_text(args.report_dir / "last-report.json", json.dumps(report))
    else:
        for entry in sweep.entries:
            print(json.dumps(entry))
    shortages = report.get("archive_space_shortages") or []
    if shortages:
        for item in shortages[:10]:
            print(
                f"WARNING: insufficient space to archive {item.get('name')}: {item.get('message')}",
                file=sys.stderr,
            )
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
