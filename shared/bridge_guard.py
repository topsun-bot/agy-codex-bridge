#!/usr/bin/env python3
"""
Shared guardrails for bidirectional Antigravity <-> Codex (and extensible extra agents) bridge.

Provides:
1. Anti-nesting protection (EXIT_NESTED = 5):
   - Injects AGENT_BRIDGE_DEPTH / AGENT_BRIDGE_ORIGIN / AGENT_BRIDGE_CHAIN into child envs.
   - Refuses nested dispatch whenever AGENT_BRIDGE_DEPTH >= 1 (never bypassed by --force).
   - Prepends a compact guardrail header to prompts as a second line of defense.
2. Failure cooldown (EXIT_COOLDOWN = 6):
   - Tracks per-target consecutive failures and normalized error fingerprints in
     ~/.cache/agent-bridge/cooldown.json (cross-platform file lock: fcntl / msvcrt).
   - Fatal auth/quota/account errors trigger immediate 300s cooldown.
   - Repeated identical errors or >= 2 consecutive failures trigger escalating cooldown
     (120s -> 240s -> 480s, capped at 600s).
   - Successful runs clear cooldown immediately; --force bypasses cooldown once.
3. Blind independent proposal prompt wrapper (`wrap_blind_plan_prompt`):
   - Enforces read-only independent first-principles planning without leaking parent drafts.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt  # type: ignore[import-not-found]
except ImportError:
    msvcrt = None  # type: ignore[assignment]

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_ERROR = 2
EXIT_NESTED = 5
EXIT_COOLDOWN = 6
EXIT_TIMEOUT = 124

ENV_DEPTH = "AGENT_BRIDGE_DEPTH"
ENV_ORIGIN = "AGENT_BRIDGE_ORIGIN"
ENV_CHAIN = "AGENT_BRIDGE_CHAIN"
ENV_PARENT_ID = "AGENT_BRIDGE_PARENT_ID"

DEFAULT_STATE_DIR = Path.home() / ".cache" / "agent-bridge"
DEFAULT_COOLDOWN_FILE = DEFAULT_STATE_DIR / "cooldown.json"

FATAL_ERROR_RE = re.compile(
    r"(not logged in|login required|unauthorized|authentication failed|"
    r"permission_denied|violation of terms|account (suspended|disabled)|"
    r"quota exceeded|insufficient_quota|rate[ _-]?limit|429|401|403|"
    r"no compatible codex binary|agy binary not found|binary not found)",
    re.IGNORECASE,
)

FATAL_COOLDOWN_SEC = 300
BASE_COOLDOWN_SEC = 120
MAX_COOLDOWN_SEC = 600


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def current_depth() -> int:
    raw = os.environ.get(ENV_DEPTH, "0").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def current_chain(default_origin: str) -> str:
    chain = os.environ.get(ENV_CHAIN, "").strip()
    if chain:
        return chain
    origin = os.environ.get(ENV_ORIGIN, "").strip()
    return origin or default_origin


def check_anti_nesting(caller: str, target: str) -> Optional[Tuple[int, str]]:
    """Return (EXIT_NESTED, error_message) if already inside a delegated worker."""
    depth = current_depth()
    if depth >= 1:
        origin = os.environ.get(ENV_ORIGIN, "unknown")
        chain = os.environ.get(ENV_CHAIN, f"{origin}->{caller}")
        msg = (
            f"[agent-bridge] BLOCKED (exit {EXIT_NESTED}): "
            f"Nested cross-agent dispatch is forbidden ({caller} -> {target} refused). "
            f"Current worker depth={depth}, chain={chain}. "
            f"Complete the task directly and return your findings to the parent agent."
        )
        return (EXIT_NESTED, msg)
    return None


def make_child_env(
    base_env: Optional[Dict[str, str]],
    caller: str,
    target: str,
    parent_id: Optional[str] = None,
) -> Dict[str, str]:
    env = dict(base_env if base_env is not None else os.environ)
    depth = current_depth()
    prev_chain = current_chain(caller)
    env[ENV_DEPTH] = str(depth + 1)
    env[ENV_ORIGIN] = env.get(ENV_ORIGIN) or caller
    env[ENV_CHAIN] = f"{prev_chain}->{target}"
    if parent_id:
        env[ENV_PARENT_ID] = parent_id
    return env


def prepend_worker_guardrail(
    prompt_text: str,
    caller: str,
    target: str,
    readonly: bool = False,
) -> str:
    """Add concise runtime guardrail header so workers never recurse back to caller."""
    rules = [
        f"You are running as a delegated worker ({caller} -> {target}, depth=1).",
        f"NEVER invoke codex_bridge.py, agy_bridge.py, extra_bridge.py, or dispatch tasks back to {caller} or another agent.",
        "Complete this task directly and return a clear, verifiable final response.",
    ]
    if readonly:
        rules.append(
            "READ-ONLY MODE: Do NOT create, edit, delete, or modify any project files, and do NOT run mutating git/shell commands."
        )
    banner = "[AGENT-BRIDGE GUARDRAIL]\n" + "\n".join(f"- {r}" for r in rules) + "\n[/AGENT-BRIDGE GUARDRAIL]\n\n"
    if "[AGENT-BRIDGE GUARDRAIL]" in prompt_text:
        return prompt_text
    return banner + prompt_text


def wrap_blind_plan_prompt(prompt_text: str, caller: str, target: str) -> str:
    """Wrap raw requirements for independent blind proposal generation (read-only)."""
    header = (
        "[INDEPENDENT BLIND PROPOSAL MODE — READ-ONLY]\n"
        "- This is an independent architecture/design proposal request. The calling agent has NOT shared its own draft to prevent anchoring bias.\n"
        "- Inspect the codebase and facts directly from first principles. Do NOT modify any files or run mutating commands.\n"
        "- Deliver a concrete, evidence-backed proposal structured as:\n"
        "  1. 核心思路与方案总览\n"
        "  2. 涉及文件与分步实施方案（引用实际文件路径与符号）\n"
        "  3. 关键设计取舍、边界条件与潜在风险\n"
        "  4. 可复现的验收与测试方案\n"
        "[/INDEPENDENT BLIND PROPOSAL MODE]\n\n"
    )
    body = prompt_text if "[INDEPENDENT BLIND PROPOSAL MODE" in prompt_text else header + prompt_text
    return prepend_worker_guardrail(body, caller=caller, target=target, readonly=True)


def normalize_error_fingerprint(error_text: str) -> str:
    s = (error_text or "").strip().lower()
    s = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<uuid>", s)
    s = re.sub(r"\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}(?:\.\d+)?z?", "<ts>", s)
    s = re.sub(r"\b\d+\b", "<n>", s)
    s = re.sub(r"\s+", " ", s)[:240]
    return hashlib.sha1(s.encode("utf-8", errors="ignore")).hexdigest()[:16]


def is_fatal_error(error_text: str) -> bool:
    return bool(FATAL_ERROR_RE.search(error_text or ""))


def _cooldown_paths(state_file: Optional[Path] = None) -> Tuple[Path, Path]:
    cf = state_file or DEFAULT_COOLDOWN_FILE
    lf = cf.with_suffix(".lock")
    return (cf, lf)


def _acquire_lock(fh: Any) -> None:
    if fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    elif msvcrt is not None:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)


def _release_lock(fh: Any) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except Exception:
        pass


@contextmanager
def _locked_state(state_file: Optional[Path] = None) -> Iterator[Tuple[Path, Dict[str, Any]]]:
    cf, lf = _cooldown_paths(state_file)
    try:
        cf.parent.mkdir(parents=True, exist_ok=True)
        lock_fh = lf.open("a+", encoding="utf-8")
    except OSError:
        data: Dict[str, Any] = {}
        if cf.exists():
            try:
                data = json.loads(cf.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        yield (cf, data)
        return

    try:
        _acquire_lock(lock_fh)
        data = {}
        if cf.exists():
            try:
                parsed = json.loads(cf.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    data = parsed
            except Exception:
                data = {}
        yield (cf, data)
        tmp = cf.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, cf)
    except OSError:
        pass
    finally:
        _release_lock(lock_fh)
        lock_fh.close()


def check_cooldown(
    target: str,
    force: bool = False,
    state_file: Optional[Path] = None,
) -> Optional[Tuple[int, str]]:
    """Return (EXIT_COOLDOWN, message) if target is cooling down and force is False."""
    if force:
        return None
    cf, _ = _cooldown_paths(state_file)
    if not cf.exists():
        return None
    try:
        data = json.loads(cf.read_text(encoding="utf-8"))
    except Exception:
        return None
    entry = data.get(target) if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        return None
    until = float(entry.get("cooldown_until") or 0)
    now = time.time()
    if until > now:
        rem = int(round(until - now))
        reason = entry.get("reason", "recent_failure")
        consec = entry.get("consecutive_failures", 0)
        summary = entry.get("last_error_message", "(no details)")
        msg = (
            f"[agent-bridge] COOLDOWN ACTIVE (exit {EXIT_COOLDOWN}): target='{target}' "
            f"is cooling down for {rem}s (reason={reason}, consecutive_failures={consec}).\n"
            f"Last error: {summary}\n"
            f"Wait {rem}s, fix the underlying issue, or pass --force / run `cooldown reset --target {target}`."
        )
        return (EXIT_COOLDOWN, msg)
    return None


def record_success(target: str, state_file: Optional[Path] = None) -> None:
    with _locked_state(state_file) as (_cf, data):
        if target in data:
            del data[target]


def record_failure(
    target: str,
    error_text: str,
    state_file: Optional[Path] = None,
) -> Dict[str, Any]:
    now = time.time()
    fp = normalize_error_fingerprint(error_text)
    fatal = is_fatal_error(error_text)
    summary = re.sub(r"\s+", " ", (error_text or "unknown error").strip())[:300]

    with _locked_state(state_file) as (_cf, data):
        prev = data.get(target) if isinstance(data.get(target), dict) else {}
        consec = int(prev.get("consecutive_failures") or 0) + 1
        same_fp = bool(prev.get("last_error_fingerprint") == fp and consec >= 2)

        cooldown_sec = 0
        reason = "transient_warning"
        if fatal:
            cooldown_sec = FATAL_COOLDOWN_SEC
            reason = "auth_or_quota"
        elif same_fp:
            cooldown_sec = min(MAX_COOLDOWN_SEC, BASE_COOLDOWN_SEC * (2 ** min(consec - 2, 3)))
            reason = "same_error_loop"
        elif consec >= 2:
            cooldown_sec = min(MAX_COOLDOWN_SEC, BASE_COOLDOWN_SEC * (2 ** min(consec - 2, 3)))
            reason = "consecutive_failures"

        entry = {
            "target": target,
            "consecutive_failures": consec,
            "same_error_repeated": same_fp,
            "fatal": fatal,
            "reason": reason,
            "last_error_fingerprint": fp,
            "last_error_message": summary,
            "last_failed_at": utc_now_iso(),
            "cooldown_sec": cooldown_sec,
            "cooldown_until": round(now + cooldown_sec, 1) if cooldown_sec > 0 else 0,
        }
        data[target] = entry
        return entry


def get_cooldown_status(
    target: Optional[str] = None,
    state_file: Optional[Path] = None,
) -> Dict[str, Any]:
    cf, _ = _cooldown_paths(state_file)
    data: Dict[str, Any] = {}
    if cf.exists():
        try:
            loaded = json.loads(cf.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}
    now = time.time()
    out: Dict[str, Any] = {}
    for k, v in data.items():
        if target and target != "all" and k != target:
            continue
        if not isinstance(v, dict):
            continue
        until = float(v.get("cooldown_until") or 0)
        item = dict(v)
        item["active"] = until > now
        item["remaining_sec"] = max(0, int(round(until - now)))
        out[k] = item
    return out


def reset_cooldown(
    target: str = "all",
    state_file: Optional[Path] = None,
) -> Dict[str, Any]:
    cleared = []
    with _locked_state(state_file) as (_cf, data):
        if target == "all":
            cleared = list(data.keys())
            data.clear()
        elif target in data:
            cleared = [target]
            del data[target]
    return {"cleared": cleared}
