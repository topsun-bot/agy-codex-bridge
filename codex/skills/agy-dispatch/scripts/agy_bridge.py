#!/usr/bin/env python3
"""
Codex -> Antigravity CLI Bridge (v2.0)

Uses Antigravity's official `agy` CLI (`--print --output-format json`) so that:
1. Every dispatched task creates or resumes a real Antigravity conversation
   (resumable via `agy --conversation <CONVERSATION_ID>` or Antigravity UI).
2. Shares the unified anti-nesting guard (exit 5), failure cooldown (exit 6),
   and read-only blind independent proposal framing (`plan` -> `--mode plan`)
   with `codex_bridge.py`.
3. Supports structured output/meta files, git status summaries, desktop
   notifications, and dispatch history tracking.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SHARED_GUARD_DIR = Path.home() / ".local" / "share" / "agent-bridge"
if str(SHARED_GUARD_DIR) not in sys.path:
    sys.path.insert(0, str(SHARED_GUARD_DIR))

import bridge_guard as guard

DEFAULT_HISTORY_PATH = Path.home() / ".codex" / "agy_dispatch_history.jsonl"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
MAX_INLINE_PROMPT_BYTES = 60_000


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def local_now_str() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def find_agy_binary() -> Tuple[str, str]:
    candidates: List[str] = []
    env_bin = os.environ.get("AGY_BRIDGE_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    candidates.extend(
        [
            str(Path.home() / ".local" / "bin" / "agy"),
            str(Path.home() / ".local" / "bin" / "agy.exe"),
            str(Path.home() / "AppData" / "Local" / "Programs" / "Antigravity" / "resources" / "app" / "bin" / "agy.cmd"),
        ]
    )
    which_bin = shutil.which("agy")
    if which_bin:
        candidates.append(which_bin)

    seen = set()
    for cand in candidates:
        real = os.path.realpath(cand) if os.path.exists(cand) else cand
        if real in seen:
            continue
        seen.add(real)
        if not os.path.isfile(cand) or not os.access(cand, os.X_OK):
            continue
        try:
            cp = subprocess.run([cand, "--version"], capture_output=True, text=True, timeout=10, check=False)
            ver = (cp.stdout or cp.stderr or "").strip()
            if cp.returncode == 0:
                return (cand, ver or "unknown")
        except Exception:
            continue
    raise RuntimeError("agy binary not found or not executable. Expected ~/.local/bin/agy.")


def read_prompt_arg(prompt: Optional[str], prompt_file: Optional[str]) -> str:
    if prompt is not None and prompt_file is not None:
        raise ValueError("Pass only one of --prompt or --prompt-file.")
    if prompt_file is not None:
        text = sys.stdin.read() if prompt_file == "-" else Path(prompt_file).read_text(encoding="utf-8")
    elif prompt is not None:
        text = prompt
    else:
        raise ValueError("One of --prompt or --prompt-file is required.")
    text = text.strip()
    if not text:
        raise ValueError("Prompt text is empty.")
    return text


def derive_title(explicit_title: Optional[str], prompt_text: str, prefix: str = "[CODEX]") -> str:
    if explicit_title and explicit_title.strip():
        raw = explicit_title.strip()
    else:
        first_line = ""
        for line in prompt_text.splitlines():
            cleaned = line.strip().lstrip("#*- >").strip()
            if cleaned:
                first_line = cleaned
                break
        raw = first_line[:44] if first_line else "Antigravity Task"
    if not raw.startswith(prefix) and not raw.startswith("[CODEX"):
        raw = f"{prefix} {raw}"
    return raw[:80]


def collect_git_summary(cwd: str) -> Tuple[str, str]:
    try:
        top = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if top.returncode != 0 or top.stdout.strip() != "true":
            return ("", "")
        st = subprocess.run(["git", "-C", cwd, "status", "--short"], capture_output=True, text=True, timeout=10, check=False)
        diff = subprocess.run(["git", "-C", cwd, "diff", "--stat"], capture_output=True, text=True, timeout=10, check=False)
        return (st.stdout.strip(), diff.stdout.strip())
    except Exception:
        return ("", "")


def send_desktop_notification(title: str, body: str) -> None:
    if not shutil.which("notify-send"):
        return
    try:
        subprocess.run(
            ["notify-send", "-a", "Codex Antigravity Bridge", title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
    except Exception:
        pass


def append_history(record: Dict[str, Any], history_path: Path = DEFAULT_HISTORY_PATH) -> None:
    try:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        with history_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def load_history(
    cwd: Optional[str] = None,
    limit: int = 10,
    history_path: Path = DEFAULT_HISTORY_PATH,
) -> List[Dict[str, Any]]:
    if not history_path.exists():
        return []
    norm_cwd = os.path.abspath(os.path.expanduser(cwd)) if cwd else None
    rows: List[Dict[str, Any]] = []
    for line in history_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if norm_cwd and os.path.abspath(obj.get("cwd", "")) != norm_cwd:
            continue
        rows.append(obj)
    return list(reversed(rows[-limit:]))


def extract_json_payload(stdout: str) -> Optional[Dict[str, Any]]:
    clean = ANSI_RE.sub("", stdout or "").strip()
    if not clean:
        return None
    try:
        obj = json.loads(clean)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # Scan backwards for last JSON object in case CLI printed preamble lines
    dec = json.JSONDecoder()
    last_obj: Optional[Dict[str, Any]] = None
    for idx, ch in enumerate(clean):
        if ch != "{":
            continue
        try:
            obj, _ = dec.raw_decode(clean, idx)
            if isinstance(obj, dict) and ("response" in obj or "conversation_id" in obj or "status" in obj or "error" in obj):
                last_obj = obj
        except json.JSONDecodeError:
            continue
    return last_obj


def _preflight_guardrails(args: argparse.Namespace) -> Optional[int]:
    nested = guard.check_anti_nesting(caller="codex", target="antigravity")
    if nested:
        code, msg = nested
        print(msg, file=sys.stderr, flush=True)
        print(msg, flush=True)
        return code
    cd = guard.check_cooldown(target="antigravity", force=bool(getattr(args, "force", False)))
    if cd:
        code, msg = cd
        print(msg, file=sys.stderr, flush=True)
        print(msg, flush=True)
        return code
    return None


def _execute_agy(
    args: argparse.Namespace,
    action: str,
    cwd: str,
    raw_prompt: str,
    conversation_id: Optional[str],
    blind_plan: bool,
) -> int:
    try:
        agy_bin, agy_version = find_agy_binary()
    except Exception as exc:
        guard.record_failure("antigravity", str(exc))
        raise

    if blind_plan:
        mode = "plan"
        prompt_text = guard.wrap_blind_plan_prompt(raw_prompt, caller="codex", target="antigravity")
        title = derive_title(args.title, raw_prompt, prefix="[CODEX-PLAN]")
        skip_perms = False
    else:
        mode = args.mode
        readonly = mode == "plan"
        prompt_text = guard.prepend_worker_guardrail(
            raw_prompt, caller="codex", target="antigravity", readonly=readonly
        )
        title = derive_title(args.title, raw_prompt, prefix="[CODEX]")
        skip_perms = bool(args.skip_permissions) and not readonly

    temp_prompt_path: Optional[str] = None
    cli_prompt = prompt_text
    if len(prompt_text.encode("utf-8")) > MAX_INLINE_PROMPT_BYTES:
        fd, temp_prompt_path = tempfile.mkstemp(prefix="agy-bridge-prompt-", suffix=".md")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prompt_text)
        cli_prompt = (
            f"The full task instructions are stored in {temp_prompt_path}. "
            f"Read that file completely using read_file and follow every requirement and guardrail strictly."
        )

    cmd = [
        agy_bin,
        "-p",
        cli_prompt,
        "--output-format",
        "json",
        "--mode",
        mode,
        "--print-timeout",
        f"{args.timeout}s",
    ]
    if skip_perms:
        cmd.append("--dangerously-skip-permissions")
    if args.sandbox:
        cmd.append("--sandbox")
    if args.model:
        cmd.extend(["--model", args.model])
    if args.effort and not (args.model and re.search(r"-(low|medium|high|xhigh|max)$", args.model)):
        cmd.extend(["--effort", args.effort])
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])

    child_env = guard.make_child_env(
        os.environ,
        caller="codex",
        target="antigravity",
        parent_id=os.environ.get("CODEX_THREAD_ID"),
    )

    started_at = utc_now_iso()
    t0 = time.monotonic()
    timed_out = False
    stdout = ""
    stderr = ""
    rc = -1

    print(
        f"[agy-bridge] starting {action}: mode={mode} cwd={cwd} conv={conversation_id or '(new)'}",
        file=sys.stderr,
        flush=True,
    )
    try:
        cp = subprocess.run(
            cmd,
            cwd=cwd,
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=args.timeout + 60,
            check=False,
        )
        rc = cp.returncode
        stdout = cp.stdout or ""
        stderr = cp.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
    finally:
        if temp_prompt_path and os.path.exists(temp_prompt_path):
            try:
                os.remove(temp_prompt_path)
            except OSError:
                pass

    duration_sec = round(time.monotonic() - t0, 2)
    finished_at = utc_now_iso()
    payload = extract_json_payload(stdout) or {}
    conv_id = str(payload.get("conversation_id") or conversation_id or "")
    raw_status = str(payload.get("status") or ("timeout" if timed_out else ("ERROR" if rc != 0 else "UNKNOWN")))
    final_text = str(payload.get("response") or "").strip()
    error_text = str(payload.get("error") or "").strip()
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}

    ok = (not timed_out) and rc == 0 and raw_status.upper() == "SUCCESS" and bool(final_text) and not error_text
    norm_status = "completed" if ok else ("timeout" if timed_out else f"failed({raw_status})")

    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(final_text + ("\n" if final_text else ""), encoding="utf-8")

    git_status, git_diff_stat = collect_git_summary(cwd)
    script_path = os.path.abspath(__file__)
    resume_cli = f"agy --conversation {conv_id}" if conv_id else "(no conversation_id)"
    resume_bridge = (
        f"python3 {script_path} resume --conversation-id {conv_id} --cwd {cwd} --prompt-file <PROMPT_FILE>"
        if conv_id
        else ""
    )

    meta = {
        "action": action,
        "status": norm_status,
        "raw_status": raw_status,
        "rc": rc,
        "conversation_id": conv_id,
        "title": title,
        "mode": mode,
        "cwd": cwd,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_sec": duration_sec,
        "agy_bin": agy_bin,
        "agy_version": agy_version,
        "model": args.model,
        "effort": args.effort,
        "usage": usage,
        "output_file": os.path.abspath(args.output) if args.output else None,
        "meta_file": os.path.abspath(args.meta) if args.meta else None,
        "resume_cli": resume_cli,
        "resume_bridge": resume_bridge,
        "error": error_text or None,
        "git_status": git_status,
        "git_diff_stat": git_diff_stat,
        "final_response_chars": len(final_text),
    }

    if args.meta:
        mp = Path(args.meta)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if not args.no_history:
        append_history(
            {
                "timestamp": finished_at,
                "local_time": local_now_str(),
                "action": action,
                "status": norm_status,
                "mode": mode,
                "conversation_id": conv_id,
                "title": title,
                "cwd": cwd,
                "duration_sec": duration_sec,
                "output_file": meta["output_file"],
                "meta_file": meta["meta_file"],
            }
        )

    if not args.no_notify:
        icon_status = "完成" if ok else f"结束 ({norm_status})"
        send_desktop_notification(f"Antigravity 任务{icon_status}", f"{title}\n会话: {conv_id or 'N/A'}")

    excerpt = final_text
    if len(excerpt) > 2400:
        excerpt = excerpt[:2100].rstrip() + f"\n\n... [truncated {len(final_text) - 2100} chars; see OUTPUT_FILE]"

    print("=== ANTIGRAVITY DISPATCH COMPLETE ===")
    print(f"ACTION: {action}")
    print(f"MODE: {mode}")
    print(f"STATUS: {norm_status}")
    print(f"CONVERSATION_ID: {conv_id}")
    print(f"TITLE: {title}")
    print(f"CWD: {cwd}")
    print(f"DURATION_SEC: {duration_sec}")
    print(f"AGY: {agy_version} ({agy_bin})")
    print(f"RESUME_CLI: {resume_cli}")
    if resume_bridge:
        print(f"RESUME_BRIDGE: {resume_bridge}")
    if meta["output_file"]:
        print(f"OUTPUT_FILE: {meta['output_file']}")
    if meta["meta_file"]:
        print(f"META_FILE: {meta['meta_file']}")
    if error_text:
        print(f"ERROR: {error_text}")
    if git_status:
        print("--- GIT STATUS ---")
        print(git_status)
    if git_diff_stat:
        print("--- GIT DIFF STAT ---")
        print(git_diff_stat)
    print("--- FINAL RESPONSE ---")
    print(excerpt if excerpt else "(empty response)")
    if not ok and stderr.strip():
        print("--- STDERR TAIL ---")
        print(ANSI_RE.sub("", stderr).strip()[-1200:])

    if timed_out:
        guard.record_failure("antigravity", f"agy timeout after {duration_sec}s: {stderr[-240:]}")
        return guard.EXIT_TIMEOUT
    if ok:
        guard.record_success("antigravity")
        return guard.EXIT_OK

    err_summary = error_text or ANSI_RE.sub("", stderr or stdout).strip()[-300:] or f"rc={rc} status={raw_status}"
    cd_entry = guard.record_failure("antigravity", err_summary)
    if cd_entry.get("cooldown_sec", 0) > 0:
        print(
            f"COOLDOWN_TRIGGERED: target=antigravity sec={cd_entry['cooldown_sec']} reason={cd_entry['reason']}",
            file=sys.stderr,
            flush=True,
        )
    return guard.EXIT_FAIL


def cmd_run(args: argparse.Namespace) -> int:
    blocked = _preflight_guardrails(args)
    if blocked is not None:
        return blocked
    cwd = os.path.abspath(os.path.expanduser(args.cwd))
    if not os.path.isdir(cwd):
        raise FileNotFoundError(f"Target --cwd does not exist or is not a directory: {cwd}")
    raw_prompt = read_prompt_arg(args.prompt, args.prompt_file)
    return _execute_agy(args, action="run", cwd=cwd, raw_prompt=raw_prompt, conversation_id=None, blind_plan=False)


def cmd_plan(args: argparse.Namespace) -> int:
    blocked = _preflight_guardrails(args)
    if blocked is not None:
        return blocked
    cwd = os.path.abspath(os.path.expanduser(args.cwd))
    if not os.path.isdir(cwd):
        raise FileNotFoundError(f"Target --cwd does not exist or is not a directory: {cwd}")
    raw_prompt = read_prompt_arg(args.prompt, args.prompt_file)
    return _execute_agy(args, action="plan", cwd=cwd, raw_prompt=raw_prompt, conversation_id=None, blind_plan=True)


def cmd_resume(args: argparse.Namespace) -> int:
    blocked = _preflight_guardrails(args)
    if blocked is not None:
        return blocked
    raw_prompt = read_prompt_arg(args.prompt, args.prompt_file)
    conv_id = args.conversation_id
    fallback_cwd: Optional[str] = None
    if not conv_id:
        if not args.last and not args.last_cwd:
            raise ValueError("Pass --conversation-id <UUID>, --last, or --last-cwd <DIR>.")
        hist = load_history(cwd=args.last_cwd, limit=1)
        if not hist or not hist[0].get("conversation_id"):
            raise RuntimeError(f"No prior Codex->Antigravity conversation found in history (cwd={args.last_cwd or 'any'}).")
        conv_id = str(hist[0]["conversation_id"])
        fallback_cwd = hist[0].get("cwd")

    cwd = os.path.abspath(os.path.expanduser(args.cwd or fallback_cwd or os.getcwd()))
    if not os.path.isdir(cwd):
        raise FileNotFoundError(f"Target --cwd does not exist: {cwd}")
    return _execute_agy(args, action="resume", cwd=cwd, raw_prompt=raw_prompt, conversation_id=conv_id, blind_plan=False)


def cmd_history(args: argparse.Namespace) -> int:
    rows = load_history(cwd=args.cwd, limit=args.limit)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("(no Codex->Antigravity dispatch history yet)")
        return 0
    for r in rows:
        print(
            f"{r.get('local_time', r.get('timestamp', ''))} | {r.get('action')}({r.get('mode')}) | "
            f"{r.get('status')} | {r.get('conversation_id')} | {r.get('cwd')} | {r.get('title')}"
        )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    agy_bin, _ = find_agy_binary()
    cp = subprocess.run([agy_bin, "conversations", "list"], text=True, check=False)
    return cp.returncode


def cmd_models(args: argparse.Namespace) -> int:
    agy_bin, _ = find_agy_binary()
    cp = subprocess.run([agy_bin, "models"], text=True, check=False)
    return cp.returncode


def cmd_cooldown(args: argparse.Namespace) -> int:
    if args.cooldown_action == "reset":
        res = guard.reset_cooldown(target=args.target)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    st = guard.get_cooldown_status(target=args.target)
    if args.json:
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0
    if not st:
        print("(no active or recorded cooldown entries)")
        return 0
    for k, v in st.items():
        state = f"ACTIVE ({v['remaining_sec']}s left)" if v["active"] else "expired"
        print(
            f"{k} | {state} | fails={v.get('consecutive_failures', 0)} | "
            f"reason={v.get('reason')} | last={v.get('last_error_message', '')[:100]}"
        )
    return 0


def add_common_turn_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--prompt", help="Inline prompt text")
    p.add_argument("--prompt-file", help="Path to UTF-8 prompt file (or '-' for stdin)")
    p.add_argument("--title", help="Label recorded in history/metadata (auto-prefixed with [CODEX])")
    p.add_argument("--output", help="Write Antigravity final response Markdown to this path")
    p.add_argument("--meta", help="Write execution metadata JSON to this path")
    p.add_argument(
        "--mode",
        choices=["plan", "accept-edits", "auto"],
        default="auto",
        help="Antigravity execution mode (default: auto; plan subcommand always forces plan)",
    )
    p.add_argument(
        "--skip-permissions",
        action="store_true",
        help="Pass --dangerously-skip-permissions for non-interactive write execution (ignored in plan mode)",
    )
    p.add_argument("--sandbox", action="store_true", help="Enable Antigravity CLI terminal sandbox")
    p.add_argument("--model", help="Optional Antigravity model ID (run `agy models` to list)")
    p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], help="Optional reasoning effort")
    p.add_argument("--timeout", type=int, default=1800, help="Turn timeout in seconds (default: 1800)")
    p.add_argument("--no-notify", action="store_true", help="Disable notify-send desktop notification")
    p.add_argument("--no-history", action="store_true", help="Do not record to dispatch history jsonl")
    p.add_argument("--force", action="store_true", help="Bypass active failure cooldown once (never bypasses anti-nesting)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy_bridge.py",
        description="Codex -> Antigravity official CLI bridge (resumable, anti-nesting, cooldown, blind plan).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Start a new Antigravity conversation and run a prompt")
    p_run.add_argument("--cwd", required=True, help="Target working directory")
    add_common_turn_args(p_run)
    p_run.set_defaults(func=cmd_run)

    p_plan = sub.add_parser(
        "plan",
        help="Independent blind proposal mode: forces --mode plan (read-only) & anti-anchoring prompt framing",
    )
    p_plan.add_argument("--cwd", required=True, help="Target working directory")
    add_common_turn_args(p_plan)
    p_plan.set_defaults(func=cmd_plan)

    p_res = sub.add_parser("resume", help="Resume an existing Antigravity conversation by ID")
    p_res.add_argument("--conversation-id", help="Exact Antigravity conversation UUID to resume")
    p_res.add_argument("--last", action="store_true", help="Resume the most recent Codex->Antigravity conversation")
    p_res.add_argument("--last-cwd", help="Resume the most recent conversation for this directory")
    p_res.add_argument("--cwd", help="Optional working directory override")
    add_common_turn_args(p_res)
    p_res.set_defaults(func=cmd_resume)

    p_list = sub.add_parser("list", help="List saved Antigravity conversations via `agy conversations list`")
    p_list.set_defaults(func=cmd_list)

    p_models = sub.add_parser("models", help="List available Antigravity models via `agy models`")
    p_models.set_defaults(func=cmd_models)

    p_hist = sub.add_parser("history", help="Show Codex->Antigravity dispatch history")
    p_hist.add_argument("--cwd", help="Filter by working directory")
    p_hist.add_argument("--limit", type=int, default=10, help="Max records to display")
    p_hist.add_argument("--json", action="store_true", help="Output JSON")
    p_hist.set_defaults(func=cmd_history)

    p_cd = sub.add_parser("cooldown", help="Inspect or reset shared failure cooldown state")
    p_cd.add_argument("cooldown_action", choices=["status", "reset"], help="Check status or reset cooldown")
    p_cd.add_argument("--target", choices=["codex", "antigravity", "all"], default="antigravity", help="Target agent")
    p_cd.add_argument("--json", action="store_true", help="Output JSON")
    p_cd.set_defaults(func=cmd_cooldown)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"[agy-bridge] ERROR: {exc}", file=sys.stderr)
        return guard.EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
