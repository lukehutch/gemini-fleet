"""CLI entrypoint for ``gemini_backend.py``."""

from __future__ import annotations

import argparse
import collections
import json
import os
import pathlib

from ..config import (
    DEFAULT_COLAB_IDLE_REAP_SECS,
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    MAX_WORKERS_PER_ACCOUNT,
    sanitize_project_name,
)
from .dispatch import (
    DEFAULT_CONTINUE_PROMPT,
    backend_approve_batch,
    backend_claim_and_start,
    backend_new_worker,
    backend_prompt_batch,
    backend_wipe_account_vm,
    drain_webui_launch_queue,
    enqueue_webui_launch,
    list_queued_webui_launches,
    peek_webui_launch_pacer,
)
from .rpc import (
    backend_abort,
    backend_audit_effort,
    backend_download,
    backend_list_convs,
    backend_quota,
    backend_release_workers,
    backend_scan,
    backend_upload_attachment,
)
from .state import (
    assert_project_ownership,
    list_free_slots,
    load_tracked_conversations,
    mark_acked,
    record_conv_action,
    resolve_target,
    sync_from_panel,
    tag_project_sessions,
)
from .watcher import classify_and_update_state, cmd_watch


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Direct-to-server multi-project Gemini Web controller (via single u0 hub).")
    p.add_argument(
        "--project",
        default=os.environ.get("GEMINI_PROJECT"),
        help="Project namespace owning workers (enforces `# Project: <name>` and exclusive worker ownership).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_scan = sub.add_parser("scan", help="Scan tracked conversations directly from Gemini backend.")
    sp_scan.add_argument("--json", action="store_true")
    sp_scan.add_argument("--zombie-mins", type=float, default=10.0)
    sp_scan.add_argument("--zero-step-zombie-mins", type=float, default=5.0)
    sp_scan.add_argument("--only", help="Comma-separated worker names to scan")
    sp_scan.add_argument("--project", default=argparse.SUPPRESS, help="Filter scan to one project")

    sp_dl = sub.add_parser("download", help="Direct-fetch latest .zip deliverable for a conversation across any account.")
    sp_dl.add_argument("target")
    sp_dl.add_argument("dest_dir")
    sp_dl.add_argument("--ack", action="store_true")

    sp_ab = sub.add_parser("abort", help="Directly abort a running/zombie turn via NkpXw (AbortGeneration).")
    sp_ab.add_argument("target")
    sp_ab.add_argument("--resp-id", default=None)
    sp_ab.add_argument("--no-verify", action="store_true")

    sp_ack = sub.add_parser("ack", help="Mark one or more targets' latest respId as acknowledged.")
    sp_ack.add_argument("targets", nargs="+")

    sp_rel = sub.add_parser("release", help="Close/delete Gemini session(s) and release worker slot(s) back to the unnamed FREE pool.")
    sp_rel.add_argument("targets", nargs="+")
    sp_rel.add_argument("--project", default=argparse.SUPPRESS)
    sp_rel.add_argument("--keep-remote", action="store_true", help="Do not call useDeleteConversationMutation remotely.")
    sp_rel.add_argument("--wipe-if-empty", action="store_true", help="If releasing empties an account VM across all projects, launch an ephemeral full-VM wipe chat (auto-deleted on DONE_EMPTY).")
    sp_rel.add_argument("--model", default=DEFAULT_MODEL)
    sp_rel.add_argument("--effort", default=DEFAULT_EFFORT)
    sp_rel.add_argument("--force", action="store_true", help="Bypass project ownership check.")

    sp_wipe = sub.add_parser("wipe-vm", help="Wipe /working_dir and user /tmp on unclaimed account VM(s) with zero active workers, launching an ephemeral wipe chat auto-deleted on DONE_EMPTY.")
    sp_wipe.add_argument("accts", nargs="+", type=int)
    sp_wipe.add_argument("--project", default=argparse.SUPPRESS)
    sp_wipe.add_argument("--model", default=DEFAULT_MODEL)
    sp_wipe.add_argument("--effort", default=DEFAULT_EFFORT)
    sp_wipe.add_argument("--force", action="store_true", help="Bypass active-worker safety guard.")

    sp_lf = sub.add_parser("list-free", help="List unnamed FREE worker slots available to claim by any coordinator instance.")
    sp_lf.add_argument("--acct", type=int, default=None)
    sp_lf.add_argument("--json", action="store_true")

    sp_cl = sub.add_parser("claim", help="Atomically claim unnamed FREE worker slot(s) for --project and launch fresh sessions.")
    sp_cl.add_argument("jobs_json", help="Path to JSON file listing [{text|file, acct?, name?, model?, effort?}]")
    sp_cl.add_argument("--project", default=argparse.SUPPRESS)
    sp_cl.add_argument("--stagger-s", type=float, default=1.5)
    sp_cl.add_argument("--max-active-per-acct", type=int, default=MAX_WORKERS_PER_ACCOUNT)
    sp_cl.add_argument("--model", default=DEFAULT_MODEL)
    sp_cl.add_argument("--effort", default=DEFAULT_EFFORT)

    sp_tag = sub.add_parser("tag-project", help="Tag existing active worker(s) with a project name.")
    sp_tag.add_argument("project_name")
    sp_tag.add_argument("targets", nargs="*")
    sp_tag.add_argument("--all-untagged", action="store_true")
    sp_tag.add_argument("--include-idle", action="store_true")

    sp_lc = sub.add_parser("list-convs", help="List conversations for an account via MaZiqc.")
    sp_lc.add_argument("acct", type=int)
    sp_lc.add_argument("--limit", type=int, default=20)

    sp_q = sub.add_parser("quota", help="Query backend Gxu budget via UsagePageRefetchQuery (auto-discovers 0..15 if omitted).")
    sp_q.add_argument("accts", nargs="*", type=int, default=[])

    sp_pr = sub.add_parser("prompt", help="Submit a prompt to a worker (claims & starts fresh session if slot is unnamed/FREE).")
    sp_pr.add_argument("target")
    sp_pr.add_argument("text", nargs="?", default=None)
    sp_pr.add_argument("--file", dest="prompt_file", default=None)
    sp_pr.add_argument("--attach", dest="attachments", action="append", default=[], help="Attach local file(s) via Scotty upload (repeatable; use .zip for binary payloads).")
    sp_pr.add_argument("--continue", dest="use_continue", action="store_true")
    sp_pr.add_argument("--no-return-home", action="store_true")
    sp_pr.add_argument("--project", default=argparse.SUPPRESS)
    sp_pr.add_argument("--force", action="store_true")
    sp_pr.add_argument("--model", default=DEFAULT_MODEL)
    sp_pr.add_argument("--effort", default=DEFAULT_EFFORT)

    sp_up = sub.add_parser("upload", help="Upload a local file via Gemini's Scotty resumable upload protocol and print its GraphQL attachment object.")
    sp_up.add_argument("acct", type=int)
    sp_up.add_argument("file_path")
    sp_up.add_argument("--no-cache", action="store_true")

    sp_pb = sub.add_parser("prompt-batch", help="Submit prompts to multiple targets from a JSON list.")
    sp_pb.add_argument("jobs_json", help="Path to JSON file listing [{target, text|file|continue, model?, effort?}]")
    sp_pb.add_argument("--stagger-s", type=float, default=7.0)
    sp_pb.add_argument("--project", default=argparse.SUPPRESS)
    sp_pb.add_argument("--force", action="store_true")
    sp_pb.add_argument("--model", default=DEFAULT_MODEL)
    sp_pb.add_argument("--effort", default=DEFAULT_EFFORT)

    sp_ap = sub.add_parser("approve", help="Approve Computer Use confirmation card(s) directly via GraphQL API.")
    sp_ap.add_argument("targets", nargs="+")
    sp_ap.add_argument("--project", default=argparse.SUPPRESS)
    sp_ap.add_argument("--model", default=DEFAULT_MODEL)
    sp_ap.add_argument("--effort", default=DEFAULT_EFFORT)

    sp_ae = sub.add_parser("audit-effort", help="Audit server-recorded model and thinkingLevel across all tracked workers.")
    sp_ae.add_argument("--project", default=argparse.SUPPRESS)
    sp_ae.add_argument("--json", action="store_true")

    sp_nw = sub.add_parser("new-worker", help="Create a brand-new Task worker conversation via direct GraphQL API.")
    sp_nw.add_argument("acct", type=int)
    sp_nw.add_argument("text", nargs="?", default=None)
    sp_nw.add_argument("--file", dest="prompt_file", default=None)
    sp_nw.add_argument("--attach", dest="attachments", action="append", default=[], help="Attach local file(s) via Scotty upload (repeatable; use .zip for binary payloads).")
    sp_nw.add_argument("--name", default=None)
    sp_nw.add_argument("--project", default=argparse.SUPPRESS)
    sp_nw.add_argument("--model", default=DEFAULT_MODEL)
    sp_nw.add_argument("--effort", default=DEFAULT_EFFORT)
    sp_nw.add_argument("--no-register", action="store_true")
    sp_nw.add_argument("--force", action="store_true", help="Override the 15-worker per-account guard.")

    sp_w = sub.add_parser("watch", help="Direct backend watcher (multi-agent cooperative via --project <projName>).")
    sp_w.add_argument("--project", default=argparse.SUPPRESS)
    sp_w.add_argument("--timeout", type=int, default=1800)
    sp_w.add_argument("--interval", type=int, default=12)
    sp_w.add_argument("--spacing-ms", type=int, default=500)
    sp_w.add_argument("--zombie-mins", type=float, default=12.0)
    sp_w.add_argument("--zero-step-zombie-mins", type=float, default=5.0)
    sp_w.add_argument("--auto-abort-zombies", action="store_true", default=True)
    sp_w.add_argument("--no-auto-abort-zombies", action="store_true")
    sp_w.add_argument("--auto-approve", action="store_true", default=True)
    sp_w.add_argument("--no-auto-approve", action="store_true")
    sp_w.add_argument("--auto-resume", action="store_true", default=True)
    sp_w.add_argument("--no-auto-resume", action="store_true")
    sp_w.add_argument("--auto-resume-wait", action="store_true", default=True)
    sp_w.add_argument("--no-auto-resume-wait", action="store_true")
    sp_w.add_argument("--reap-idle-colab-secs", type=int, default=DEFAULT_COLAB_IDLE_REAP_SECS)
    sp_w.add_argument("--retry-backoff-base-secs", type=int, default=30, help="Initial per-worker exponential retry backoff in seconds (default: 30).")
    sp_w.add_argument("--retry-backoff-max-secs", type=int, default=960, help="Maximum per-worker exponential retry backoff in seconds before giving up & failing over (default: 960 = 16m).")
    sp_w.add_argument("--max-failover-reruns", type=int, default=2, help="Max automatic dead-session reap & alternate-node reruns per task (default: 2).")
    sp_w.add_argument("--no-auto-failover", action="store_true", help="Disable automatic reap/delete and alternate-node rerun after 30s->16m backoff exhaustion.")
    sp_w.add_argument("--auto-download-dir", default="")
    sp_w.add_argument("--daemon", action="store_true")
    sp_w.add_argument("--events-jsonl", default="")
    sp_w.add_argument("--dispatch-dir", default="")
    sp_w.add_argument("--model", default=DEFAULT_MODEL)
    sp_w.add_argument("--effort", default=DEFAULT_EFFORT)

    sp_ql = sub.add_parser("queue-launch", help="Enqueue new Web UI session submissions to launch one at a time every random 60-120s.")
    sp_ql.add_argument("jobs_json", help="Path to JSON file listing [{text|file, acct?, name?, model?, effort?}]")
    sp_ql.add_argument("--project", default=argparse.SUPPRESS)
    sp_ql.add_argument("--max-active-per-acct", type=int, default=MAX_WORKERS_PER_ACCOUNT)
    sp_ql.add_argument("--model", default=DEFAULT_MODEL)
    sp_ql.add_argument("--effort", default=DEFAULT_EFFORT)

    sp_qs = sub.add_parser("queue-status", help="Show pending timer-queued Web UI session launches and current 60-120s pacer timer.")
    sp_qs.add_argument("--project", default=argparse.SUPPRESS)
    sp_qs.add_argument("--drain-one", action="store_true", help="Launch at most one queued session now if the random 60-120s timer has elapsed.")

    sub.add_parser("sync-panel", help="Sync newly provisioned workers from Fleet Panel localStorage into sessions JSON.")

    sp_la = sub.add_parser("log-action", help="Record a manual or operator action into a worker's persistent Inspect history.")
    sp_la.add_argument("target", help="Worker name, convId, URL, or <acct>:<convId>")
    sp_la.add_argument("action", help="Short action tag (e.g. manual_resume, manual_continue, manual_approve, note)")
    sp_la.add_argument("summary", help="Concise human-readable description of the action taken")
    sp_la.add_argument("--actor", default="user", help="Who took the action (default: user)")
    sp_la.add_argument("--detail", default="", help="Optional extended details")
    return p


def _read_cli_prompt(text: str | None, prompt_file: str | None, use_continue: bool) -> str:
    if use_continue and (prompt_file or text is not None):
        raise SystemExit("Cannot combine --continue with text or --file; omit --continue to send a custom prompt to an existing worker.")
    if use_continue:
        return DEFAULT_CONTINUE_PROMPT
    if prompt_file:
        return pathlib.Path(prompt_file).read_text()
    if text is not None:
        if text.startswith("@") and os.path.isfile(os.path.expanduser(text[1:])):
            return pathlib.Path(os.path.expanduser(text[1:])).read_text()
        if "\n" not in text and (text.startswith("/") or text.startswith("~/")) and os.path.isfile(os.path.expanduser(text)):
            raise SystemExit(f"Refusing to send local file path as literal prompt text: {text} (use --file or @{text})")
        return text
    raise SystemExit("Provide text, --file <path>, or --continue")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    eff_project = sanitize_project_name(getattr(args, "project", None))

    if args.cmd == "scan":
        items = load_tracked_conversations(project=eff_project)
        if args.only:
            want = set(args.only.split(","))
            items = [i for i in items if i["name"] in want]
        res = classify_and_update_state(backend_scan(items), zombie_mins=args.zombie_mins, zero_step_zombie_mins=args.zero_step_zombie_mins)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            for r in res:
                proj_tag = f"({r['project']})" if r.get("project") else "(unnamed)"
                print(
                    f"{r['name']:5s} {proj_tag:12s} [{r['kind']:10s}] age={r['ageSecs']//60:4d}m sil={r['silentSecs']//60:3d}m "
                    f"steps={r.get('stepCount',0):3d} dls={len(r.get('dlUrls') or [])} zips={r.get('zipNames',[])[:2]}"
                )
                detail = r.get("respTail") if r.get("respLen", 0) > 0 else r.get("lastStep", "")
                if detail:
                    print(f"      {detail[:140]}")
        return 0
    if args.cmd == "download":
        print(json.dumps(backend_download(resolve_target(args.target), args.dest_dir, ack=args.ack), indent=2))
        return 0
    if args.cmd == "abort":
        print(json.dumps(backend_abort(resolve_target(args.target), resp_id=args.resp_id, verify=not args.no_verify), indent=2))
        return 0
    if args.cmd == "ack":
        targets = [resolve_target(t) for t in args.targets]
        acked = []
        for r in backend_scan(targets, spacing_ms=100):
            if r.get("respId"):
                mark_acked(r["acct"], r["convId"], r["respId"], r["name"])
                acked.append({"name": r["name"], "respId": r["respId"]})
        print(json.dumps({"acked": acked}, indent=2))
        return 0
    if args.cmd == "release":
        targets = [resolve_target(t) for t in args.targets]
        rel = backend_release_workers(targets, project=eff_project, delete_remote=not args.keep_remote, force=args.force)
        if args.wipe_if_empty:
            if not eff_project:
                raise SystemExit("release --wipe-if-empty requires --project <projName> (or GEMINI_PROJECT)")
            rel_accts = sorted({int(t["acct"]) for t in targets})
            wiped = [
                backend_wipe_account_vm(a, project=eff_project, model=args.model, effort=args.effort, force=args.force)
                for a in rel_accts
            ]
            print(json.dumps({"released": rel, "wiped_vms": wiped}, indent=2))
        else:
            print(json.dumps(rel, indent=2))
        return 0
    if args.cmd == "wipe-vm":
        if not eff_project:
            raise SystemExit("wipe-vm requires --project <projName> (or GEMINI_PROJECT)")
        res = [
            backend_wipe_account_vm(a, project=eff_project, model=args.model, effort=args.effort, force=args.force)
            for a in args.accts
        ]
        print(json.dumps({"wiped_vms": res}, indent=2))
        return 0
    if args.cmd == "list-free":
        free = list_free_slots(acct=args.acct)
        if args.json:
            print(json.dumps(free, indent=2))
        else:
            print(f"FREE_UNNAMED_SLOTS ({len(free)}):")
            for f in free:
                print(f"  {f['name']:6s} u/{f['acct']}  reason={f['freeReason']}")
        return 0
    if args.cmd == "claim":
        if not eff_project:
            raise SystemExit("claim requires --project <projName> (or GEMINI_PROJECT)")
        spec = json.loads(pathlib.Path(args.jobs_json).read_text())
        reqs = spec if isinstance(spec, list) else (spec.get("claim") or spec.get("jobs") or [])
        print(json.dumps(backend_claim_and_start(
            eff_project, reqs, stagger_s=args.stagger_s, model=args.model, effort=args.effort, max_active_per_acct=args.max_active_per_acct,
        ), indent=2))
        return 0
    if args.cmd == "tag-project":
        print(json.dumps(tag_project_sessions(args.project_name, targets=args.targets or None, all_untagged=args.all_untagged, active_only=not args.include_idle), indent=2))
        return 0
    if args.cmd == "list-convs":
        print(json.dumps(backend_list_convs(args.acct, args.limit), indent=2))
        return 0
    if args.cmd == "quota":
        print(json.dumps(backend_quota(args.accts or None), indent=2))
        return 0
    if args.cmd == "upload":
        print(json.dumps(backend_upload_attachment(args.acct, args.file_path, use_cache=not args.no_cache), indent=2))
        return 0
    if args.cmd == "prompt":
        tgt = resolve_target(args.target)
        text = _read_cli_prompt(args.text, args.prompt_file, args.use_continue)
        print(json.dumps(backend_prompt_batch(
            [(tgt, text, args.model, args.effort, args.attachments)],
            return_home=not args.no_return_home,
            model=args.model,
            effort=args.effort,
            project=eff_project,
            force=args.force,
            actor="cli",
            action_label="manual_resume" if args.use_continue else None,
            action_summary="Manually resumed / continued worker via CLI" if args.use_continue else None,
        ), indent=2))
        return 0
    if args.cmd == "prompt-batch":
        spec = json.loads(pathlib.Path(args.jobs_json).read_text())
        jobs = []
        for entry in spec:
            tgt = resolve_target(entry["target"])
            text = DEFAULT_CONTINUE_PROMPT if entry.get("continue") else (pathlib.Path(entry["file"]).read_text() if entry.get("file") else str(entry["text"]))
            jobs.append((tgt, text, entry.get("model", args.model), entry.get("effort", args.effort), entry.get("attachments") or []))
        print(json.dumps(backend_prompt_batch(jobs, stagger_s=args.stagger_s, model=args.model, effort=args.effort, project=eff_project, force=args.force), indent=2))
        return 0
    if args.cmd == "approve":
        targets = [resolve_target(t) for t in args.targets]
        if eff_project:
            for t in targets:
                assert_project_ownership(t, eff_project, allow_claim_unnamed=True)
        print(json.dumps(backend_approve_batch(targets, model=args.model, effort=args.effort), indent=2))
        return 0
    if args.cmd == "audit-effort":
        rows = backend_audit_effort(load_tracked_conversations(project=eff_project))
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            c_live = collections.Counter((r.get("modelAttr"), r.get("thinkingLevel")) for r in rows if r.get("finalResponse") is False)
            c_done = collections.Counter((r.get("modelAttr"), r.get("thinkingLevel")) for r in rows if r.get("finalResponse") is not False)
            low_live = [r["name"] for r in rows if r.get("finalResponse") is False and r.get("thinkingLevel") == "THINKING_LEVEL_STANDARD"]
            print("LIVE:", dict(c_live))
            print("DONE:", dict(c_done))
            print(f"LIVE_ON_LOW ({len(low_live)}):", low_live)
        return 0
    if args.cmd == "new-worker":
        txt = pathlib.Path(args.prompt_file).read_text() if args.prompt_file else str(args.text or "")
        if not txt.strip():
            raise SystemExit("Provide prompt text or --file")
        print(json.dumps(backend_new_worker(args.acct, txt, name=args.name, model=args.model, effort=args.effort, register=not args.no_register, force=args.force, project=eff_project, attachments=args.attachments), indent=2))
        return 0
    if args.cmd == "watch":
        args.project = eff_project
        cmd_watch(args)
        return 0
    if args.cmd == "queue-launch":
        if not eff_project:
            raise SystemExit("queue-launch requires --project <projName> (or GEMINI_PROJECT)")
        spec = json.loads(pathlib.Path(args.jobs_json).read_text())
        reqs = spec if isinstance(spec, list) else (spec.get("claim") or spec.get("jobs") or [])
        queued = enqueue_webui_launch(
            eff_project, reqs, model=args.model, effort=args.effort, max_active_per_acct=args.max_active_per_acct,
        )
        print(json.dumps({"queued": queued, "pacer": peek_webui_launch_pacer()}, indent=2))
        return 0
    if args.cmd == "queue-status":
        if args.drain_one:
            print(json.dumps(drain_webui_launch_queue(project=eff_project), indent=2))
        else:
            print(json.dumps({
                "pacer": peek_webui_launch_pacer(),
                "pending": list_queued_webui_launches(project=eff_project),
            }, indent=2))
        return 0
    if args.cmd == "sync-panel":
        print(json.dumps(sync_from_panel(), indent=2))
        return 0
    if args.cmd == "log-action":
        tgt = resolve_target(args.target)
        if not tgt.get("convId"):
            raise SystemExit(f"Target {args.target} has no active convId")
        ev = record_conv_action(
            int(tgt["acct"]),
            str(tgt["convId"]),
            args.action,
            args.summary,
            actor=args.actor,
            detail=args.detail,
            name=str(tgt.get("name") or ""),
            project=tgt.get("project"),
            broadcast=True,
        )
        print(json.dumps({"ok": True, "target": tgt["name"], "convId": tgt["convId"], "event": ev}, indent=2))
        return 0
    return 2
