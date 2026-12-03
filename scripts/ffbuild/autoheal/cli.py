"""CLI contracts; each operation has the least privilege needed."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path

import yaml

from . import triage
from .models import validate_triage


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ffbuild autoheal")
    commands = parser.add_subparsers(dest="action", required=True)
    read = commands.add_parser("triage", help="Read a completed CI run and classify failures")
    read.add_argument("--run-id", type=int, required=True)
    read.add_argument("--attempt", type=int)
    read.add_argument("--yaml")
    read.add_argument("--plan-attempt", type=int)
    read.add_argument("--output", type=Path, default=Path("autoheal-triage.json"))
    read.add_argument("--github-output", action="store_true")
    inspect = commands.add_parser("inspect", help="Inspect a saved triage report")
    inspect.add_argument("--triage", type=Path, required=True)
    prepare = commands.add_parser("prepare", help="Bind the failed source and generate dependency Seed")
    prepare.add_argument("--triage", type=Path, required=True)
    prepare.add_argument("--yaml", required=True)
    prepare.add_argument("--github-output", action="store_true")
    commands.add_parser("preflight", help="Require exact dependency cache coverage before starting Pi")
    for action in ("build", "test", "smoke"):
        command = commands.add_parser(action, help="Validate a selected native FFmpeg target")
        command.add_argument("spec", help="ffmpeg[all-gpl[,static]]:<triplet>")
        if action == "build":
            command.add_argument("--clean", action="store_true")
    commands.add_parser("status", help="Show current candidate and target runtime capabilities")
    repair = commands.add_parser("repair", help="Investigate and generate a scoped candidate patch")
    repair.add_argument("--triage", type=Path, required=True)
    repair.add_argument("--yaml", required=True)
    repair.add_argument("--output", type=Path, default=Path("repair-output"))
    for name in ("audit", "audit-gate"):
        audit = commands.add_parser(name, help="Independently audit or require approval for a candidate")
        audit.add_argument("--triage", type=Path, required=True)
        audit.add_argument("--yaml", required=True)
        audit.add_argument("--output", type=Path, default=Path("repair-output"))
        audit.add_argument("--audit-output", type=Path, default=Path("audit-output"))
        audit.add_argument("--github-output", action="store_true")
        if name == "audit":
            audit.add_argument("--logs", type=Path)
    deliver = commands.add_parser("deliver", help="Deliver an independently audited candidate")
    deliver.add_argument("--triage", type=Path, required=True)
    deliver.add_argument("--yaml", required=True)
    deliver.add_argument("--output", type=Path, default=Path("repair-output"))
    deliver.add_argument("--audit-output", type=Path, default=Path("audit-output"))
    check = commands.add_parser("check-pr", help="Validate a bot PR total file scope")
    check.add_argument("--yaml", required=True)
    check.add_argument("--base", required=True)
    check.add_argument("--head", required=True)
    commands.add_parser("check-worktree", help="Check the current Agent candidate against its bound version and base")
    sync = commands.add_parser("merge", help="Merge a bot PR after independent full CI and audit")
    sync.add_argument("--triage", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.action == "triage":
        report = triage.triage_run(args.run_id, args.attempt, version=args.yaml, plan_attempt=args.plan_attempt)
        triage.write_json(args.output, report)
        if args.github_output:
            path = os.environ.get("GITHUB_OUTPUT")
            if not path:
                raise ValueError("GITHUB_OUTPUT is required")
            with open(path, "a", encoding="utf-8") as output:
                output.write("repair_target=" + report["repair_target"] + "\n")
                bot = (report["pr"] if report.get("pr") and
                       report["pr"]["author"] == "ffmpeg-dev[bot]" and
                       report.get("verified_version_ci") else None)
                output.write("bot_pr=" + str(bot["number"] if bot else "") + "\n")
                output.write("bot_target=" + ((report["source"].get("request") or {}).get("yaml", "") if bot else report["repair_target"]) + "\n")
        from .repair import step_summary
        lines = [f"## Triage — CI {args.run_id}, attempt {report['source']['run_attempt']}"]
        for group in report["groups"]:
            lines.append(f"- FFmpeg {group['yaml']}: {len(group['jobs'])} failed targets, {group['classification']}; "
                         + ("repair eligible" if group["repairable"] else group.get("decision", "not eligible")))
        for item in report["diagnostics"]:
            lines.append(f"- Non-repairable job: {item['phase']} / {item['classification']}")
        lines.append("Next: " + ("Repair " + report["repair_target"] if report["repair_target"] else
                                 "Merge full verified PR" if report.get("verified_version_ci") else "No candidate repair"))
        print("\n".join(lines), flush=True)
        step_summary("\n".join(lines))
    elif args.action == "check-worktree":
        from .scope import check_worktree
        from ..versions import ROOT
        try:
            context = json.loads(Path("agent_context.json").read_text(encoding="utf-8"))
            # The supervising runner sets the authoritative target and base.
            target = os.environ["FFBUILD_REPAIR_TARGET"]
            base = os.environ["FFBUILD_REPAIR_BASE"]
            if context.get("target_yaml") != target or context.get("base_sha") != base:
                raise ValueError("Agent context differs from the supervised repair scope")
            paths = check_worktree(target, base, ROOT)
            print(json.dumps({"ok": True, "target": target, "paths": paths}))
        except (ValueError, KeyError, OSError, yaml.YAMLError, subprocess.CalledProcessError) as exc:
            print(json.dumps({"ok": False, "violations": [str(exc)]}, ensure_ascii=False))
            raise SystemExit(1)
    elif args.action in ("preflight", "build", "test", "smoke", "status"):
        from . import build as native
        try:
            if args.action == "preflight":
                native.preflight(native.context())
            elif args.action == "status":
                print(json.dumps(native.status(), indent=2))
            else:
                result = native.record_feedback(args.action, args.spec, lambda: (
                    native.build(args.spec, clean=args.clean) if args.action == "build"
                    else native.test(args.spec, rebuild_tester=args.action == "test")))
                print(json.dumps(result, indent=2))
        except native.EnvironmentFailure as exc:
            print(f"environment_failed: {exc}")
            raise SystemExit(2)
        except (native.BuildFailure, ValueError, OSError, subprocess.CalledProcessError) as exc:
            print(f"validation_failed: {exc}")
            raise SystemExit(1)
    elif args.action == "check-pr":
        from .scope import check_pr
        from ..versions import ROOT
        print("Verified PR files:", check_pr(args.yaml, args.base, args.head, ROOT))
    else:
        report = json.loads(args.triage.read_text(encoding="utf-8"))
        if args.action == "inspect":
            print(json.dumps(report, indent=2, ensure_ascii=False))
        elif args.action == "prepare":
            if not report.get("trusted_repair_source"):
                raise ValueError("Untrusted source cannot prepare Repair")
            from .repair import prepare
            outputs = prepare(report, args.yaml)
            if args.github_output:
                from ..ci import cache_request
                request = cache_request("downloads", tag=os.environ["VCPKG_TAG"],
                                        deps_hash=outputs["download_deps"])
                outputs.update(download_key=request["key"], download_prefix=request["prefix"])
                with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
                    for key, value in outputs.items():
                        file.write(f"{key}={value}\n")
            print(json.dumps(outputs))
        elif args.action == "repair":
            if not report.get("trusted_repair_source"):
                raise ValueError("Untrusted source cannot execute Repair")
            validate_triage(report, args.yaml)
            from .repair import repair
            repair(report, args.yaml, args.output)
        elif args.action in ("audit", "audit-gate"):
            if not report.get("trusted_repair_source"):
                raise ValueError("Untrusted source cannot enter audit")
            from .audit import audit, verify_delivery
            approved = (audit(report, args.yaml, args.output, args.audit_output, logs=args.logs) if args.action == "audit"
                        else verify_delivery(report, args.yaml, args.output, args.audit_output))
            if args.github_output:
                with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
                    file.write("approved=" + str(approved).lower() + "\n")
            print("Audit:", "approved" if approved else "not approved")
        elif args.action == "deliver":
            if not report.get("trusted_repair_source"):
                raise ValueError("Untrusted source cannot execute Delivery")
            validate_triage(report, args.yaml)
            from .delivery import deliver
            deliver(report, args.yaml, args.output, args.audit_output)
        elif args.action == "merge":
            from .delivery import merge
            merge(report)
