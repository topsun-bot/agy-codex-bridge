#!/usr/bin/env python3
"""
Extensible Bridge for User-Added Extra Agents (Claude Code, OpenCode, Gemini CLI,
Qwen Code, Kimi Code, DeepSeek Harness, Grok, CodeBuddy, or custom CLIs).

Shares `bridge_guard.py` (anti-nesting exit 5, failure cooldown exit 6,
and read-only blind independent proposal framing) with `codex_bridge.py` and `agy_bridge.py`.
Registry is stored in ~/.config/agent-bridge/extra_agents.json.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
SHARED_GUARD_DIR = Path.home() / ".local" / "share" / "agent-bridge"
for p in (str(SCRIPT_DIR), str(SHARED_GUARD_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import bridge_guard as guard

DEFAULT_REGISTRY_PATH = Path.home() / ".config" / "agent-bridge" / "extra_agents.json"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

BUILTIN_PRESETS: Dict[str, Dict[str, Any]] = {
    "claude": {
        "id": "claude",
        "label": "Claude Code",
        "kind": "claude",
        "cmd": "claude",
        "aliases": ["claude", "claude-code", "claudecode", "claude code"],
        "notes": "Anthropic Claude Code CLI (`claude -p --output-format json`)",
    },
    "opencode": {
        "id": "opencode",
        "label": "OpenCode",
        "kind": "opencode",
        "cmd": "opencode",
        "aliases": ["opencode", "open-code"],
        "notes": "OpenCode CLI (`opencode run`)",
    },
    "gemini": {
        "id": "gemini",
        "label": "Gemini CLI",
        "kind": "gemini",
        "cmd": "gemini",
        "aliases": ["gemini", "gemini-cli", "gemini cli"],
        "notes": "Google Gemini CLI (`gemini -p`)",
    },
    "qwen": {
        "id": "qwen",
        "label": "Qwen Code",
        "kind": "qwen",
        "cmd": "qwen",
        "aliases": ["qwen", "qwen-code", "qwen code", "通义千问", "千问"],
        "notes": "Alibaba Qwen Code CLI (`qwen -p`)",
    },
    "kimi": {
        "id": "kimi",
        "label": "Kimi Code",
        "kind": "kimi",
        "cmd": "kimi",
        "aliases": ["kimi", "kimi-code", "kimi code"],
        "notes": "Moonshot Kimi Code CLI (`kimi -p`)",
    },
    "deepseek": {
        "id": "deepseek",
        "label": "DeepSeek Harness",
        "kind": "generic_p",
        "cmd": "dsh",
        "aliases": ["deepseek", "dsh", "deepseek-harness", "深度求索"],
        "notes": "DeepSeek Harness CLI (`dsh`)",
    },
    "grok": {
        "id": "grok",
        "label": "Grok CLI",
        "kind": "generic_p",
        "cmd": "grok",
        "aliases": ["grok", "grok-cli", "grok build"],
        "notes": "Grok CLI (`grok -p`)",
    },
    "codebuddy": {
        "id": "codebuddy",
        "label": "CodeBuddy",
        "kind": "generic_p",
        "cmd": "codebuddy",
        "aliases": ["codebuddy", "cbc"],
        "notes": "Tencent CodeBuddy CLI (`codebuddy -p`)",
    },
}


def resolve_preset_or_custom(raw_name: str) -> Dict[str, Any]:
    cleaned = raw_name.strip()
    low = cleaned.lower()
    for preset in BUILTIN_PRESETS.values():
        if low == preset["id"] or low in preset.get("aliases", []):
            return {
                "id": preset["id"],
                "label": preset["label"],
                "kind": preset["kind"],
                "cmd": preset["cmd"],
                "notes": preset["notes"],
            }
    safe_id = re.sub(r"[^a-z0-9_-]+", "-", low).strip("-") or "custom"
    return {
        "id": safe_id,
        "label": cleaned,
        "kind": "generic_p",
        "cmd": cleaned,
        "notes": f"Custom CLI agent (`{cleaned} -p <prompt>`)",
    }


def load_registry(path: Path = DEFAULT_REGISTRY_PATH) -> Dict[str, Dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_registry(reg: Dict[str, Dict[str, Any]], path: Path = DEFAULT_REGISTRY_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(reg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def register_agents(names: List[str], path: Path = DEFAULT_REGISTRY_PATH) -> List[Dict[str, Any]]:
    reg = load_registry(path)
    added: List[Dict[str, Any]] = []
    for raw in names:
        if not raw.strip():
            continue
        spec = resolve_preset_or_custom(raw)
        bin_path = shutil.which(spec["cmd"])
        spec["detected_path"] = bin_path
        spec["installed"] = bool(bin_path)
        reg[spec["id"]] = spec
        added.append(spec)
    save_registry(reg, path)
    return added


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


def build_agent_command(
    spec: Dict[str, Any],
    prompt_text: str,
    readonly: bool,
    model: Optional[str],
    resume_id: Optional[str],
) -> Tuple[List[str], Optional[str]]:
    cmd_bin = shutil.which(spec["cmd"]) or spec["cmd"]
    kind = spec.get("kind", "generic_p")

    if kind == "claude":
        argv = [cmd_bin, "-p", prompt_text, "--output-format", "json"]
        if readonly:
            argv.extend(["--permission-mode", "plan"])
        if model:
            argv.extend(["--model", model])
        if resume_id:
            argv.extend(["--resume", resume_id])
        return (argv, None)

    if kind == "opencode":
        argv = [cmd_bin, "run", prompt_text]
        if model:
            argv.extend(["--model", model])
        if resume_id:
            argv.extend(["--session", resume_id])
        return (argv, None)

    if kind in ("gemini", "qwen", "kimi"):
        argv = [cmd_bin, "-p", prompt_text]
        if model:
            argv.extend(["--model", model])
        return (argv, None)

    # Generic fallback: `<cmd> -p <prompt>`
    base = shlex.split(spec["cmd"])
    resolved = shutil.which(base[0]) or base[0]
    argv = [resolved] + base[1:] + ["-p", prompt_text]
    if model:
        argv.extend(["--model", model])
    return (argv, None)


def parse_agent_output(kind: str, stdout: str) -> Tuple[str, str]:
    clean = ANSI_RE.sub("", stdout or "").strip()
    if kind == "claude" and clean:
        try:
            obj = json.loads(clean)
            if isinstance(obj, dict):
                resp = str(obj.get("result") or obj.get("response") or "").strip()
                sid = str(obj.get("session_id") or "")
                return (resp or clean, sid)
        except json.JSONDecodeError:
            pass
    return (clean, "")


def _execute(args: argparse.Namespace, action: str, blind_plan: bool) -> int:
    caller = args.caller or "primary"
    target = args.agent.strip().lower()

    nested = guard.check_anti_nesting(caller=caller, target=target)
    if nested:
        code, msg = nested
        print(msg, file=sys.stderr, flush=True)
        print(msg, flush=True)
        return code

    cd = guard.check_cooldown(target=target, force=bool(args.force))
    if cd:
        code, msg = cd
        print(msg, file=sys.stderr, flush=True)
        print(msg, flush=True)
        return code

    reg = load_registry(Path(args.registry))
    spec = reg.get(target) or resolve_preset_or_custom(target)
    base_cmd = shlex.split(spec["cmd"])[0]
    if not shutil.which(base_cmd):
        err = f"Extra agent '{spec['id']}' binary not found on PATH: {base_cmd}"
        guard.record_failure(target, err)
        print(f"[extra-bridge] ERROR: {err}", file=sys.stderr)
        return guard.EXIT_ERROR

    cwd = os.path.abspath(os.path.expanduser(args.cwd))
    if not os.path.isdir(cwd):
        raise FileNotFoundError(f"Target --cwd does not exist: {cwd}")

    raw_prompt = read_prompt_arg(args.prompt, args.prompt_file)
    readonly = blind_plan or bool(args.readonly)
    if blind_plan:
        prompt_text = guard.wrap_blind_plan_prompt(raw_prompt, caller=caller, target=target)
    else:
        prompt_text = guard.prepend_worker_guardrail(raw_prompt, caller=caller, target=target, readonly=readonly)

    argv, stdin_data = build_agent_command(
        spec=spec,
        prompt_text=prompt_text,
        readonly=readonly,
        model=args.model,
        resume_id=getattr(args, "session_id", None),
    )
    child_env = guard.make_child_env(os.environ, caller=caller, target=target)

    t0 = time.monotonic()
    timed_out = False
    stdout = ""
    stderr = ""
    rc = -1
    try:
        cp = subprocess.run(
            argv,
            cwd=cwd,
            env=child_env,
            input=stdin_data,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=args.timeout,
            check=False,
        )
        rc = cp.returncode
        stdout = cp.stdout or ""
        stderr = cp.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""

    duration_sec = round(time.monotonic() - t0, 2)
    final_text, session_id = parse_agent_output(spec.get("kind", "generic_p"), stdout)
    ok = (not timed_out) and rc == 0 and bool(final_text)

    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(final_text + ("\n" if final_text else ""), encoding="utf-8")

    print("=== EXTRA AGENT DISPATCH COMPLETE ===")
    print(f"AGENT: {spec['id']} ({spec.get('label', spec['id'])})")
    print(f"ACTION: {action}")
    print(f"STATUS: {'completed' if ok else ('timeout' if timed_out else f'failed(rc={rc})')}")
    if session_id:
        print(f"SESSION_ID: {session_id}")
    print(f"CWD: {cwd}")
    print(f"DURATION_SEC: {duration_sec}")
    print("--- FINAL RESPONSE ---")
    print(final_text[:2400] if final_text else "(empty response)")

    if timed_out:
        guard.record_failure(target, f"timeout after {duration_sec}s: {stderr[-200:]}")
        return guard.EXIT_TIMEOUT
    if ok:
        guard.record_success(target)
        return guard.EXIT_OK

    err_summary = ANSI_RE.sub("", stderr or stdout).strip()[-300:] or f"rc={rc}"
    guard.record_failure(target, err_summary)
    return guard.EXIT_FAIL


def cmd_list(args: argparse.Namespace) -> int:
    reg = load_registry(Path(args.registry))
    if args.json:
        print(json.dumps(reg, ensure_ascii=False, indent=2))
        return 0
    if not reg:
        print("(no extra agents configured; only Antigravity <-> Codex active)")
        return 0
    for aid, spec in reg.items():
        found = shutil.which(shlex.split(spec["cmd"])[0])
        mark = f"installed ({found})" if found else "not found on PATH"
        print(f"{aid:12s} | {spec.get('label', aid):18s} | cmd={spec['cmd']:12s} | {mark}")
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    added = register_agents(args.agents, Path(args.registry))
    print(json.dumps(added, ensure_ascii=False, indent=2))
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    reg_path = Path(args.registry)
    reg = load_registry(reg_path)
    removed = []
    for name in args.agents:
        key = resolve_preset_or_custom(name)["id"]
        if key in reg:
            del reg[key]
            removed.append(key)
    save_registry(reg, reg_path)
    print(json.dumps({"removed": removed}, ensure_ascii=False, indent=2))
    return 0


def cmd_cooldown(args: argparse.Namespace) -> int:
    if args.cooldown_action == "reset":
        print(json.dumps(guard.reset_cooldown(target=args.target), ensure_ascii=False, indent=2))
        return 0
    st = guard.get_cooldown_status(target=args.target)
    print(json.dumps(st, ensure_ascii=False, indent=2))
    return 0


def add_exec_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--agent", required=True, help="Registered extra agent ID or CLI name (e.g. claude, opencode, gemini)")
    p.add_argument("--cwd", required=True, help="Target working directory")
    p.add_argument("--caller", default="primary", help="Calling agent name (e.g. antigravity or codex)")
    p.add_argument("--prompt", help="Inline prompt text")
    p.add_argument("--prompt-file", help="Path to UTF-8 prompt file (or '-' for stdin)")
    p.add_argument("--output", help="Write final response to this path")
    p.add_argument("--model", help="Optional model override")
    p.add_argument("--session-id", help="Optional session ID for resume (supported on claude/opencode)")
    p.add_argument("--readonly", action="store_true", help="Mark task read-only in guardrail")
    p.add_argument("--timeout", type=int, default=1800, help="Timeout in seconds (default: 1800)")
    p.add_argument("--force", action="store_true", help="Bypass active failure cooldown once (never bypasses anti-nesting)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="extra_bridge.py",
        description="Extensible bridge for user-added extra CLI agents sharing agent-bridge guardrails.",
    )
    parser.add_argument("--registry", default=str(DEFAULT_REGISTRY_PATH), help="Path to extra_agents.json")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run a task on a configured extra agent")
    add_exec_args(p_run)
    p_run.set_defaults(func=lambda a: _execute(a, "run", False))

    p_plan = sub.add_parser("plan", help="Blind read-only independent proposal on an extra agent")
    add_exec_args(p_plan)
    p_plan.set_defaults(func=lambda a: _execute(a, "plan", True))

    p_ls = sub.add_parser("list", help="List configured extra agents")
    p_ls.add_argument("--json", action="store_true", help="Output JSON")
    p_ls.set_defaults(func=cmd_list)

    p_add = sub.add_parser("add", help="Register one or more extra agents")
    p_add.add_argument("agents", nargs="+", help="Agent names/commands (e.g. claude opencode gemini)")
    p_add.set_defaults(func=cmd_add)

    p_rm = sub.add_parser("remove", help="Remove one or more extra agents")
    p_rm.add_argument("agents", nargs="+", help="Agent IDs to remove")
    p_rm.set_defaults(func=cmd_remove)

    p_cd = sub.add_parser("cooldown", help="Check or reset cooldown state")
    p_cd.add_argument("cooldown_action", choices=["status", "reset"])
    p_cd.add_argument("--target", default="all")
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
        print(f"[extra-bridge] ERROR: {exc}", file=sys.stderr)
        return guard.EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
