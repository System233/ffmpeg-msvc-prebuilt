"""CLI contracts; each operation has the least privilege needed."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path

import yaml



def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ffbuild autoheal")
    commands = parser.add_subparsers(dest="action", required=True)
    collect = commands.add_parser("collect", help="Collect all current trusted failed builds")
    collect.add_argument("--output", type=Path, required=True)
    collect.add_argument("--github-output",action="store_true")
    prepare = commands.add_parser("prepare", help="Bind the collected source set and generate one dependency plan")
    prepare.add_argument("--collection",type=Path,required=True)
    prepare.add_argument("--collection-sha256",required=True)
    prepare.add_argument("--github-output",action="store_true")
    commands.add_parser("preflight", help="Require exact dependency cache coverage before starting Pi")
    for action in ("build", "test", "smoke"):
        command = commands.add_parser(action, help="Validate a selected native FFmpeg target")
        command.add_argument("version", help="Authorized FFmpeg version or master")
        command.add_argument("spec", help="ffmpeg[all-gpl[,static]]:<triplet>")
        if action == "build":
            command.add_argument("--clean", action="store_true")
    commands.add_parser("status", help="Show current candidate and target runtime capabilities")
    repair = commands.add_parser("repair", help="Repair authorized versions and export committed candidates")
    repair.add_argument("--output", type=Path, required=True)
    repair.add_argument("--github-output",action="store_true")
    for name in ("audit","audit-gate","deliver"):
        command=commands.add_parser(name,help="Review or deliver the exact projected commit series")
        command.add_argument("--collection",type=Path,required=True)
        command.add_argument("--collection-sha256",required=True)
        command.add_argument("--output",type=Path,required=True)
        command.add_argument("--audit-output",type=Path,required=True)
        command.add_argument("--github-output",action="store_true")
        if name=="audit":
            command.add_argument("--logs",type=Path)
        else:
            command.add_argument("--audit-sha256",required=True)
    check = commands.add_parser("check-pr", help="Validate a bot PR total file scope")
    check.add_argument("--yaml", required=True)
    check.add_argument("--base", required=True)
    check.add_argument("--head", required=True)
    commands.add_parser("check-worktree", help="Check the current Agent candidate against its bound version and base")
    merge=commands.add_parser("merge",help="Verify and merge current accepted proposals")
    merge.add_argument("--check",action="store_true")
    merge.add_argument("--expected")
    merge.add_argument("--github-output",action="store_true")
    refresh_audit=commands.add_parser("refresh-audit",help="Independently review stale proposal projections")
    refresh_audit.add_argument("--audit-output",type=Path,required=True)
    refresh_audit.add_argument("--github-output",action="store_true")
    refresh=commands.add_parser("refresh",help="Verify and deliver exactly reviewed refresh projections")
    refresh.add_argument("--audit-output",type=Path,required=True)
    refresh.add_argument("--audit-sha256",required=True)
    refresh.add_argument("--check",action="store_true")
    refresh.add_argument("--github-output",action="store_true")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.action == "collect":
        from .collect import collect
        result = collect(args.output)
        from ..acceptance import sha256
        outputs = {"main":result["main"],"collection_sha256":sha256(args.output/"collect.json"),
                   "versions":len(result["incidents"]),
                   "eligible":sum(i["repairable"] is True for i in result["incidents"]),
                   "main_deferred":str(result["main_deferred"]).lower()}
        if args.github_output:
            with open(os.environ["GITHUB_OUTPUT"],"a",encoding="utf-8") as stream:
                for key,value in outputs.items():
                    stream.write(f"{key}={value}\n")
        print(json.dumps(outputs))
    elif args.action == "check-worktree":
        from .scope import check_worktree
        from ..versions import ROOT
        try:
            from . import build as native
            context = native.context()
            authorized = {v:t["allow_new"] for v,t in context["targets"].items()}
            paths = check_worktree(authorized, context["base_sha"], ROOT)
            print(json.dumps({"ok": True, "targets": list(authorized), "paths": paths}))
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
                result = native.record_feedback(args.action, args.version, args.spec, lambda: (
                    native.build(args.version, args.spec, clean=args.clean) if args.action == "build"
                    else native.test(args.version, args.spec, rebuild_tester=args.action == "test")))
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
        print("Verified PR files:", check_pr({args.yaml:False}, args.base, args.head, ROOT))
    elif args.action in ("merge","refresh-audit","refresh"):
        from . import delivery, refresh, series, audit
        if args.action=="merge":
            if not args.check and not args.expected:
                raise ValueError("Remote update requires a read-only gate identity")
            outputs=delivery.merge_current(check=args.check,expected=json.loads(args.expected) if args.expected else None)
        elif args.action=="refresh-audit":
            record=refresh.review_current(Path.cwd(),args.audit_output)
            outputs={"ready":str(bool(record["binding"]["refresh"])).lower(),
                     "main":record["binding"]["main"],
                     "audit_sha256":series.file_digest(args.audit_output/"audit.json",audit.MAX_RECORD)}
        elif args.check:
            record=refresh.verify_current(Path.cwd(),args.audit_output,args.audit_sha256)
            outputs={"ready":str(bool(record["binding"]["refresh"])).lower()}
        else:
            refresh.deliver_current(Path.cwd(),args.audit_output,args.audit_sha256)
            outputs={"ready":"false"}
        if args.github_output:
            with open(os.environ["GITHUB_OUTPUT"],"a",encoding="utf-8") as stream:
                for key,value in outputs.items():
                    stream.write(f"{key}={value}\n")
        print(json.dumps(outputs))
    else:
        from ..versions import ROOT
        from . import github, audit, series
        from .workspace import bind_collection, prepare_collected
        if args.action=="prepare":
            outputs=prepare_collected(args.collection,args.collection_sha256)
        elif args.action=="repair":
            from .repair import repair
            outputs={"candidate":str(repair(args.output)).lower()}
        else:
            workspace=bind_collection(args.collection,args.collection_sha256,root=ROOT)
            if args.action=="audit":
                record=audit.run(ROOT,workspace,args.output,args.audit_output,
                                        repo=github.repository(),logs=args.logs)
                outputs={"approved":str(bool(record["approved"])).lower(),
                         "audit_sha256":series.file_digest(args.audit_output/"audit.json",audit.MAX_RECORD)}
            elif args.action=="audit-gate":
                record=audit.verify(ROOT,workspace,args.output,args.audit_output,
                                           repo=github.repository(),expected_digest=args.audit_sha256)
                outputs={"approved":str(bool(record["approved"])).lower()}
            else:
                from .delivery import deliver
                deliver(ROOT,workspace,args.output,args.audit_output,expected_digest=args.audit_sha256)
                outputs={}
        if args.github_output:
            with open(os.environ["GITHUB_OUTPUT"],"a",encoding="utf-8") as stream:
                for key,value in outputs.items():
                    stream.write(f"{key}={value}\n")
        print(json.dumps(outputs))
