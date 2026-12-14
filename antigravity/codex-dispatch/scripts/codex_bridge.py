#!/usr/bin/env python3
"""
Antigravity <-> Codex Bridge (v2.1)

Default mode (hidden from Codex Desktop sidebar):
- Uses official `codex exec --json` and `codex exec resume --json` (`source=exec`)
  so dispatched tasks do NOT clutter the Codex Desktop sidebar, while still
  persisting full resumable threads (`codex_bridge.py resume` / `codex resume <THREAD_ID>`).

Optional `--visible` mode:
- Uses official `codex app-server --stdio` JSON-RPC v2 (`source=vscode`) when the
  user explicitly wants the thread displayed in the Codex Desktop sidebar.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import queue
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SHARED_GUARD_DIR = Path.home() / ".local" / "share" / "agent-bridge"
if str(SHARED_GUARD_DIR) not in sys.path:
    sys.path.insert(0, str(SHARED_GUARD_DIR))

import bridge_guard as guard

DEFAULT_HISTORY_PATH = Path.home() / ".gemini" / "antigravity" / "codex_dispatch_history.jsonl"
DEFAULT_STATE_DB = Path.home() / ".codex" / "state_5.sqlite"
MIN_CODEX_VERSION = (0, 166, 0)
CLIENT_INFO = {
    "name": "antigravity-codex-bridge",
    "title": "Antigravity Codex Bridge",
    "version": "2.1.0",
}


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def local_now_str() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse_semver(version_text: str) -> Optional[Tuple[int, int, int]]:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", version_text)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def probe_codex_binary(path: str) -> Optional[Tuple[str, str, Tuple[int, int, int]]]:
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        return None
    try:
        cp = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return None
    out = (cp.stdout or cp.stderr or "").strip()
    ver = parse_semver(out)
    if cp.returncode != 0 or ver is None:
        return None
    return (path, out, ver)


def find_codex_binary() -> Tuple[str, str]:
    candidates: List[str] = []
    env_bin = os.environ.get("CODEX_BRIDGE_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    candidates.extend(
        [
            str(Path.home() / ".npm-global" / "bin" / "codex"),
            "/usr/lib/chatgpt/resources/codex",
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
            str(Path.home() / "AppData" / "Roaming" / "npm" / "codex.cmd"),
        ]
    )
    which_bin = shutil.which("codex")
    if which_bin:
        candidates.append(which_bin)

    seen = set()
    rejected: List[str] = []
    for cand in candidates:
        real = os.path.realpath(cand) if os.path.exists(cand) else cand
        if real in seen:
            continue
        seen.add(real)
        info = probe_codex_binary(cand)
        if not info:
            continue
        path, ver_str, ver_tuple = info
        if ver_tuple >= MIN_CODEX_VERSION:
            return (path, ver_str)
        rejected.append(f"{path} ({ver_str})")

    msg = "No compatible Codex binary (>= 0.166.0) found."
    if rejected:
        msg += f" Rejected older binaries: {', '.join(rejected)}."
    raise RuntimeError(msg)


def read_prompt_arg(prompt: Optional[str], prompt_file: Optional[str]) -> str:
    if prompt is not None and prompt_file is not None:
        raise ValueError("Pass only one of --prompt or --prompt-file.")
    if prompt_file is not None:
        if prompt_file == "-":
            text = sys.stdin.read()
        else:
            text = Path(prompt_file).read_text(encoding="utf-8")
    elif prompt is not None:
        text = prompt
    else:
        raise ValueError("One of --prompt or --prompt-file is required.")
    text = text.strip()
    if not text:
        raise ValueError("Prompt text is empty.")
    return text


def derive_title(explicit_title: Optional[str], prompt_text: str, prefix: str = "[AGY]") -> str:
    if explicit_title and explicit_title.strip():
        raw = explicit_title.strip()
    else:
        first_line = ""
        for line in prompt_text.splitlines():
            cleaned = line.strip().lstrip("#*- >").strip()
            if cleaned:
                first_line = cleaned
                break
        raw = first_line[:44] if first_line else "Codex Task"
    if not raw.startswith(prefix) and not raw.startswith("[AGY"):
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
        st = subprocess.run(
            ["git", "-C", cwd, "status", "--short"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        diff = subprocess.run(
            ["git", "-C", cwd, "diff", "--stat"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return (st.stdout.strip(), diff.stdout.strip())
    except Exception:
        return ("", "")


def send_desktop_notification(title: str, body: str) -> None:
    if not shutil.which("notify-send"):
        return
    try:
        subprocess.run(
            ["notify-send", "-a", "Antigravity Codex Bridge", title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
    except Exception:
        pass


def append_history(record: Dict[str, Any], history_path: Path = DEFAULT_HISTORY_PATH) -> None:
    history_path.parent.mkdir(parents=True, exist_ok=True)
    with history_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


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


class CodexAppServerClient:
    def __init__(self, codex_bin: str) -> None:
        self.codex_bin = codex_bin
        self.proc: Optional[subprocess.Popen[str]] = None
        self._next_id = 1
        self._msg_queue: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
        self._stderr_tail: "collections.deque[str]" = collections.deque(maxlen=60)
        self._write_lock = threading.Lock()
        self._pending_notifications: "collections.deque[Dict[str, Any]]" = collections.deque()

    def start(self) -> None:
        env = guard.make_child_env(
            os.environ,
            caller="antigravity",
            target="codex",
            parent_id=os.environ.get("ANTIGRAVITY_CONVERSATION_ID"),
        )
        npm_bin = str(Path.home() / ".npm-global" / "bin")
        env["PATH"] = f"{npm_bin}:{env.get('PATH', '')}"
        self.proc = subprocess.Popen(
            [self.codex_bin, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

        self.request("initialize", {"clientInfo": CLIENT_INFO}, timeout=30.0)
        self.notify("initialized", {})

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    self._stderr_tail.append(f"[non-json stdout] {line[:200]}")
                    continue
                self._msg_queue.put(msg)
        finally:
            self._msg_queue.put(None)

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for line in self.proc.stderr:
            s = line.rstrip("\n")
            if s:
                self._stderr_tail.append(s)

    def stderr_summary(self) -> str:
        return "\n".join(self._stderr_tail)

    def _send(self, payload: Dict[str, Any]) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        raw = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            self.proc.stdin.write(raw)
            self.proc.stdin.flush()

    def notify(self, method: str, params: Dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _reply_server_request(self, msg: Dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = msg.get("method", "")
        self._stderr_tail.append(f"[bridge] declining unexpected server request: {method}")
        self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32000,
                    "message": f"Non-interactive Antigravity bridge cannot answer server request: {method}",
                },
            }
        )

    def request(self, method: str, params: Dict[str, Any], timeout: float = 60.0) -> Any:
        req_id = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for RPC response to {method}")
            try:
                msg = self._msg_queue.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                continue

            if msg is None:
                rc = self.proc.poll() if self.proc else None
                raise RuntimeError(
                    f"codex app-server exited unexpectedly (rc={rc}) while waiting for {method}.\n"
                    f"stderr:\n{self.stderr_summary()}"
                )

            if "id" in msg and "method" in msg:
                self._reply_server_request(msg)
                continue

            if "id" in msg and msg.get("id") == req_id:
                if "error" in msg and msg["error"] is not None:
                    raise RuntimeError(f"RPC error for {method}: {json.dumps(msg['error'], ensure_ascii=False)}")
                return msg.get("result")

            if "method" in msg and "id" not in msg:
                self._pending_notifications.append(msg)

    def next_notification(self, timeout: float) -> Optional[Dict[str, Any]]:
        if self._pending_notifications:
            return self._pending_notifications.popleft()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                msg = self._msg_queue.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                continue
            if msg is None:
                return {"__eof__": True}
            if "id" in msg and "method" in msg:
                self._reply_server_request(msg)
                continue
            if "method" in msg and "id" not in msg:
                return msg

    def close(self) -> None:
        if not self.proc:
            return
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


def execute_turn(
    client: CodexAppServerClient,
    thread_id: str,
    prompt_text: str,
    cwd: str,
    approval: Optional[str],
    model: Optional[str],
    effort: Optional[str],
    timeout_sec: int,
) -> Dict[str, Any]:
    turn_params: Dict[str, Any] = {
        "threadId": thread_id,
        "input": [{"type": "text", "text": prompt_text}],
        "cwd": cwd,
    }
    if approval:
        turn_params["approvalPolicy"] = approval
    if model:
        turn_params["model"] = model
    if effort:
        turn_params["effort"] = effort

    turn_res = client.request("turn/start", turn_params, timeout=60.0)
    turn_id = ((turn_res or {}).get("turn") or {}).get("id", "")
    print(f"[codex-bridge] turn started: thread={thread_id} turn={turn_id}", file=sys.stderr, flush=True)

    delta_by_item: Dict[str, List[str]] = collections.defaultdict(list)
    completed_agent_messages: List[str] = []
    tool_stats: Dict[str, int] = collections.Counter()
    errors: List[str] = []
    status = "unknown"
    turn_error: Optional[Any] = None
    timed_out = False
    interrupted = False

    def handle_signal(signum: int, _frame: Any) -> None:
        nonlocal interrupted
        interrupted = True
        print(f"[codex-bridge] received signal {signum}, interrupting turn...", file=sys.stderr, flush=True)
        try:
            if turn_id:
                client.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=5.0)
        except Exception:
            pass

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    deadline = time.monotonic() + float(timeout_sec)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                status = "timeout"
                print(
                    f"[codex-bridge] timeout ({timeout_sec}s) reached, requesting turn/interrupt...",
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    if turn_id:
                        client.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=10.0)
                except Exception:
                    pass
                break

            notif = client.next_notification(timeout=min(remaining, 2.0))
            if notif is None:
                continue
            if notif.get("__eof__"):
                status = "server_exited"
                errors.append("codex app-server closed stdout before turn/completed")
                break

            method = notif.get("method", "")
            params = notif.get("params") or {}

            if method == "item/agentMessage/delta":
                item_id = params.get("itemId") or params.get("id") or "default"
                delta = params.get("delta") or ""
                if delta:
                    delta_by_item[item_id].append(delta)
            elif method == "item/completed":
                item = params.get("item") or {}
                item_type = item.get("type", "")
                if item_type:
                    tool_stats[item_type] += 1
                if item_type == "agentMessage":
                    text = item.get("text") or ""
                    if text:
                        completed_agent_messages.append(text)
            elif method == "error":
                err_obj = params.get("error") or params
                errors.append(json.dumps(err_obj, ensure_ascii=False))
            elif method == "turn/completed":
                if params.get("threadId") and params.get("threadId") != thread_id:
                    continue
                turn_obj = params.get("turn") or {}
                if turn_id and turn_obj.get("id") and turn_obj.get("id") != turn_id:
                    continue
                status = turn_obj.get("status") or "completed"
                turn_error = turn_obj.get("error")
                break
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)

    if completed_agent_messages:
        final_text = "\n\n".join(completed_agent_messages).strip()
    elif delta_by_item:
        final_text = "\n\n".join("".join(parts) for parts in delta_by_item.values()).strip()
    else:
        final_text = ""

    if interrupted and status == "unknown":
        status = "interrupted"

    return {
        "turn_id": turn_id,
        "status": status,
        "timed_out": timed_out,
        "final_text": final_text,
        "turn_error": turn_error,
        "errors": errors,
        "item_counts": dict(tool_stats),
    }


def resolve_last_thread_id(client: CodexAppServerClient, cwd: Optional[str]) -> str:
    hist = load_history(cwd=cwd, limit=1)
    if hist and hist[0].get("thread_id"):
        return str(hist[0]["thread_id"])

    params: Dict[str, Any] = {"limit": 10}
    if cwd:
        params["cwd"] = os.path.abspath(os.path.expanduser(cwd))
    res = client.request("thread/list", params, timeout=30.0) or {}
    data = res.get("data") or []
    if data and data[0].get("id"):
        return str(data[0]["id"])
    raise RuntimeError(f"Could not find any previous thread to resume (cwd={cwd or 'any'}).")


def execute_codex_exec(
    codex_bin: str,
    cwd: str,
    prompt_text: str,
    thread_id: Optional[str],
    sandbox: Optional[str],
    approval: Optional[str],
    model: Optional[str],
    effort: Optional[str],
    timeout_sec: int,
) -> Tuple[str, Dict[str, Any], str]:
    """
    Run Codex via `codex exec --json` / `codex exec resume --json` (source=exec).
    Threads stay hidden from the Codex Desktop sidebar while remaining fully resumable.
    """
    env = guard.make_child_env(
        os.environ,
        caller="antigravity",
        target="codex",
        parent_id=os.environ.get("ANTIGRAVITY_CONVERSATION_ID"),
    )
    npm_bin = str(Path.home() / ".npm-global" / "bin")
    env["PATH"] = f"{npm_bin}:{env.get('PATH', '')}"

    is_resume = bool(thread_id)
    if is_resume:
        cmd: List[str] = [codex_bin, "exec", "resume", "--json", "--skip-git-repo-check"]
        if model:
            cmd.extend(["-m", model])
        if sandbox:
            cmd.extend(["-c", f'sandbox_mode="{sandbox}"'])
        if approval:
            cmd.extend(["-c", f'approval_policy="{approval}"'])
        if effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
        cmd.extend([str(thread_id), "-"])
    else:
        cmd = [codex_bin, "exec", "--json", "--skip-git-repo-check", "-C", cwd]
        if sandbox:
            cmd.extend(["-s", sandbox])
        if model:
            cmd.extend(["-m", model])
        if approval:
            cmd.extend(["-c", f'approval_policy="{approval}"'])
        if effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
        cmd.append("-")

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    stderr_tail: "collections.deque[str]" = collections.deque(maxlen=80)
    stdout_q: "queue.Queue[Optional[str]]" = queue.Queue()

    def _read_out() -> None:
        try:
            for line in proc.stdout:
                stdout_q.put(line)
        finally:
            stdout_q.put(None)

    def _read_err() -> None:
        for line in proc.stderr:
            s = line.rstrip("\n")
            if s:
                stderr_tail.append(s)

    threading.Thread(target=_read_out, daemon=True).start()
    threading.Thread(target=_read_err, daemon=True).start()

    try:
        proc.stdin.write(prompt_text)
        if not prompt_text.endswith("\n"):
            proc.stdin.write("\n")
        proc.stdin.close()
    except Exception:
        pass

    resolved_tid = thread_id or ""
    completed_messages: List[str] = []
    tool_stats: Dict[str, int] = collections.Counter()
    errors: List[str] = []
    usage: Dict[str, Any] = {}
    status = "unknown"
    turn_error: Optional[Any] = None
    timed_out = False
    interrupted = False

    def handle_signal(signum: int, _frame: Any) -> None:
        nonlocal interrupted
        interrupted = True
        print(f"[codex-bridge] received signal {signum}, terminating codex exec...", file=sys.stderr, flush=True)
        try:
            proc.terminate()
        except Exception:
            pass

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    deadline = time.monotonic() + float(timeout_sec)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                status = "timeout"
                print(f"[codex-bridge] timeout ({timeout_sec}s) reached, terminating codex exec...", file=sys.stderr, flush=True)
                try:
                    proc.terminate()
                except Exception:
                    pass
                break
            try:
                raw_line = stdout_q.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                continue
            if raw_line is None:
                break
            line = raw_line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                stderr_tail.append(f"[non-json stdout] {line[:200]}")
                continue
            ev_type = ev.get("type", "")
            if ev_type == "thread.started":
                if ev.get("thread_id"):
                    resolved_tid = str(ev["thread_id"])
                    print(
                        f"[codex-bridge] hidden exec thread started: {resolved_tid} | {cwd}",
                        file=sys.stderr,
                        flush=True,
                    )
            elif ev_type == "item.completed":
                item = ev.get("item") or {}
                item_type = item.get("type", "")
                if item_type:
                    tool_stats[item_type] += 1
                if item_type in ("agent_message", "agentMessage"):
                    txt = item.get("text") or ""
                    if txt:
                        completed_messages.append(txt)
            elif ev_type == "turn.completed":
                status = "completed"
                if isinstance(ev.get("usage"), dict):
                    usage = ev["usage"]
            elif ev_type in ("turn.failed", "error"):
                err_obj = ev.get("error") or ev
                turn_error = err_obj
                errors.append(json.dumps(err_obj, ensure_ascii=False))
                status = "failed"
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)

    rc = proc.returncode
    final_text = "\n\n".join(completed_messages).strip()
    if interrupted and status == "unknown":
        status = "interrupted"
    elif status == "unknown":
        status = "completed" if (rc == 0 and final_text) else f"failed(rc={rc})"
    elif status == "completed" and rc not in (0, None):
        status = f"failed(rc={rc})"

    return (
        resolved_tid,
        {
            "turn_id": "",
            "status": status,
            "timed_out": timed_out,
            "final_text": final_text,
            "turn_error": turn_error,
            "errors": errors,
            "item_counts": dict(tool_stats),
            "usage": usage,
        },
        "\n".join(stderr_tail),
    )


def finalize_and_report(
    action: str,
    thread_id: str,
    title: str,
    cwd: str,
    codex_bin: str,
    codex_version: str,
    started_at: str,
    t0: float,
    turn_result: Dict[str, Any],
    output_path: Optional[str],
    meta_path: Optional[str],
    notify: bool,
    record_history: bool,
    stderr_tail: str,
    visible: bool = False,
) -> int:
    duration_sec = round(time.monotonic() - t0, 2)
    finished_at = utc_now_iso()
    git_status, git_diff_stat = collect_git_summary(cwd)
    final_text = turn_result.get("final_text", "")
    status = turn_result.get("status", "unknown")

    if output_path:
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(final_text + ("\n" if final_text and not final_text.endswith("\n") else ""), encoding="utf-8")

    script_path = os.path.abspath(__file__)
    resume_cli = f"codex resume {thread_id}"
    resume_bridge = f"python3 {script_path} resume --thread-id {thread_id} --prompt-file <PROMPT_FILE>"

    meta = {
        "action": action,
        "status": status,
        "visible": visible,
        "thread_id": thread_id,
        "turn_id": turn_result.get("turn_id", ""),
        "title": title,
        "cwd": cwd,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_sec": duration_sec,
        "codex_bin": codex_bin,
        "codex_version": codex_version,
        "output_file": os.path.abspath(output_path) if output_path else None,
        "meta_file": os.path.abspath(meta_path) if meta_path else None,
        "resume_cli": resume_cli,
        "resume_bridge": resume_bridge,
        "item_counts": turn_result.get("item_counts", {}),
        "usage": turn_result.get("usage", {}),
        "turn_error": turn_result.get("turn_error"),
        "errors": turn_result.get("errors", []),
        "git_status": git_status,
        "git_diff_stat": git_diff_stat,
        "final_response_chars": len(final_text),
    }

    if meta_path:
        mp = Path(meta_path)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if record_history:
        append_history(
            {
                "timestamp": finished_at,
                "local_time": local_now_str(),
                "action": action,
                "status": status,
                "thread_id": thread_id,
                "title": title,
                "cwd": cwd,
                "duration_sec": duration_sec,
                "output_file": meta["output_file"],
                "meta_file": meta["meta_file"],
            }
        )

    if notify:
        icon_status = "完成" if status == "completed" else f"结束 ({status})"
        send_desktop_notification(f"Codex 任务{icon_status}", f"{title}\n线程: {thread_id}")

    excerpt = final_text
    if len(excerpt) > 2000:
        excerpt = excerpt[:1800].rstrip() + f"\n\n... [truncated {len(final_text) - 1800} chars; see OUTPUT_FILE]"

    print("=== CODEX DISPATCH COMPLETE ===")
    print(f"ACTION: {action}")
    print(f"STATUS: {status}")
    print(f"THREAD_ID: {thread_id}")
    print(f"TURN_ID: {meta['turn_id']}")
    print(f"TITLE: {title}")
    print(f"CWD: {cwd}")
    print(f"DURATION_SEC: {duration_sec}")
    print(f"CODEX: {codex_version} ({codex_bin})")
    if visible:
        print("CODEX_DESKTOP: Visible in Codex Desktop sidebar (app-server thread, --visible)")
    else:
        print("CODEX_DESKTOP: Hidden from Codex Desktop sidebar (source=exec; pass --visible to show)")
    print(f"RESUME_CLI: {resume_cli}")
    print(f"RESUME_BRIDGE: {resume_bridge}")
    if meta["output_file"]:
        print(f"OUTPUT_FILE: {meta['output_file']}")
    if meta["meta_file"]:
        print(f"META_FILE: {meta['meta_file']}")
    if meta["turn_error"]:
        print(f"TURN_ERROR: {json.dumps(meta['turn_error'], ensure_ascii=False)}")
    if meta["errors"]:
        print(f"ERRORS: {json.dumps(meta['errors'], ensure_ascii=False)}")
    if git_status:
        print("--- GIT STATUS ---")
        print(git_status)
    if git_diff_stat:
        print("--- GIT DIFF STAT ---")
        print(git_diff_stat)
    print("--- FINAL RESPONSE ---")
    print(excerpt if excerpt else "(empty response)")
    if status != "completed" and stderr_tail:
        print("--- STDERR TAIL ---")
        print(stderr_tail[-1200:])

    if turn_result.get("timed_out"):
        guard.record_failure("codex", f"turn timeout after {duration_sec}s: {stderr_tail[-240:]}")
        return guard.EXIT_TIMEOUT
    if status == "completed" and final_text.strip():
        guard.record_success("codex")
        return guard.EXIT_OK
    err_parts = []
    if meta["turn_error"]:
        err_parts.append(json.dumps(meta["turn_error"], ensure_ascii=False))
    if meta["errors"]:
        err_parts.extend(meta["errors"])
    if not err_parts:
        err_parts.append(f"status={status} empty_or_failed stderr={stderr_tail[-240:]}")
    cd_entry = guard.record_failure("codex", " | ".join(err_parts))
    if cd_entry.get("cooldown_sec", 0) > 0:
        print(
            f"COOLDOWN_TRIGGERED: target=codex sec={cd_entry['cooldown_sec']} reason={cd_entry['reason']}",
            file=sys.stderr,
            flush=True,
        )
    return guard.EXIT_FAIL


def _preflight_guardrails(args: argparse.Namespace) -> Optional[int]:
    nested = guard.check_anti_nesting(caller="antigravity", target="codex")
    if nested:
        code, msg = nested
        print(msg, file=sys.stderr, flush=True)
        print(msg, flush=True)
        return code
    cd = guard.check_cooldown(target="codex", force=bool(getattr(args, "force", False)))
    if cd:
        code, msg = cd
        print(msg, file=sys.stderr, flush=True)
        print(msg, flush=True)
        return code
    return None


def _run_new_thread(args: argparse.Namespace, action: str, blind_plan: bool) -> int:
    blocked = _preflight_guardrails(args)
    if blocked is not None:
        return blocked

    cwd = os.path.abspath(os.path.expanduser(args.cwd))
    if not os.path.isdir(cwd):
        raise FileNotFoundError(f"Target --cwd does not exist or is not a directory: {cwd}")
    raw_prompt = read_prompt_arg(args.prompt, args.prompt_file)
    if blind_plan:
        prompt_text = guard.wrap_blind_plan_prompt(raw_prompt, caller="antigravity", target="codex")
        title = derive_title(args.title, raw_prompt, prefix="[AGY-PLAN]")
        sandbox = "read-only"
    else:
        readonly = args.sandbox == "read-only"
        prompt_text = guard.prepend_worker_guardrail(
            raw_prompt, caller="antigravity", target="codex", readonly=readonly
        )
        title = derive_title(args.title, raw_prompt, prefix="[AGY]")
        sandbox = args.sandbox

    try:
        codex_bin, codex_version = find_codex_binary()
    except Exception as exc:
        guard.record_failure("codex", str(exc))
        raise

    started_at = utc_now_iso()
    t0 = time.monotonic()
    visible = bool(getattr(args, "visible", False))

    if not visible:
        try:
            thread_id, turn_result, stderr_tail = execute_codex_exec(
                codex_bin=codex_bin,
                cwd=cwd,
                prompt_text=prompt_text,
                thread_id=None,
                sandbox=sandbox,
                approval=args.approval,
                model=args.model,
                effort=args.effort,
                timeout_sec=args.timeout,
            )
        except Exception as exc:
            guard.record_failure("codex", str(exc))
            raise
    else:
        client = CodexAppServerClient(codex_bin)
        try:
            client.start()
        except Exception as exc:
            guard.record_failure("codex", str(exc))
            raise
        try:
            start_params: Dict[str, Any] = {
                "cwd": cwd,
                "ephemeral": False,
                "approvalPolicy": args.approval,
            }
            if sandbox:
                start_params["sandbox"] = sandbox
            if args.model:
                start_params["model"] = args.model

            res = client.request("thread/start", start_params, timeout=30.0) or {}
            thread_obj = res.get("thread") or {}
            thread_id = thread_obj.get("id")
            if not thread_id:
                raise RuntimeError(f"thread/start did not return thread.id: {res}")

            try:
                client.request("thread/name/set", {"threadId": thread_id, "name": title}, timeout=15.0)
            except Exception as exc:
                print(f"[codex-bridge] warning: thread/name/set failed: {exc}", file=sys.stderr, flush=True)

            print(f"[codex-bridge] thread created ({action}): {thread_id} | {title} | {cwd}", file=sys.stderr, flush=True)
            turn_result = execute_turn(
                client=client,
                thread_id=thread_id,
                prompt_text=prompt_text,
                cwd=cwd,
                approval=args.approval,
                model=args.model,
                effort=args.effort,
                timeout_sec=args.timeout,
            )
            stderr_tail = client.stderr_summary()
        except Exception as exc:
            guard.record_failure("codex", str(exc))
            raise
        finally:
            client.close()

    return finalize_and_report(
        action=action,
        thread_id=thread_id,
        title=title,
        cwd=cwd,
        codex_bin=codex_bin,
        codex_version=codex_version,
        started_at=started_at,
        t0=t0,
        turn_result=turn_result,
        output_path=args.output,
        meta_path=args.meta,
        notify=not args.no_notify,
        record_history=not args.no_history,
        stderr_tail=stderr_tail,
        visible=visible,
    )


def cmd_run(args: argparse.Namespace) -> int:
    return _run_new_thread(args, action="run", blind_plan=False)


def cmd_plan(args: argparse.Namespace) -> int:
    return _run_new_thread(args, action="plan", blind_plan=True)


def cmd_resume(args: argparse.Namespace) -> int:
    blocked = _preflight_guardrails(args)
    if blocked is not None:
        return blocked

    raw_prompt = read_prompt_arg(args.prompt, args.prompt_file)
    readonly = args.sandbox == "read-only"
    prompt_text = guard.prepend_worker_guardrail(
        raw_prompt, caller="antigravity", target="codex", readonly=readonly
    )
    try:
        codex_bin, codex_version = find_codex_binary()
    except Exception as exc:
        guard.record_failure("codex", str(exc))
        raise

    started_at = utc_now_iso()
    t0 = time.monotonic()
    visible = bool(getattr(args, "visible", False))
    explicit_cwd = os.path.abspath(os.path.expanduser(args.cwd)) if args.cwd else None
    if explicit_cwd and not os.path.isdir(explicit_cwd):
        raise FileNotFoundError(f"Target --cwd does not exist: {explicit_cwd}")

    if not visible:
        thread_id = args.thread_id
        hist_row: Optional[Dict[str, Any]] = None
        if not thread_id:
            if not args.last and not args.last_cwd:
                raise ValueError("Pass --thread-id <UUID>, --last, or --last-cwd <DIR>.")
            hist = load_history(cwd=args.last_cwd, limit=1)
            if hist and hist[0].get("thread_id"):
                hist_row = hist[0]
                thread_id = str(hist_row["thread_id"])
            else:
                # Fallback lookup in app-server if history has no record
                tmp_client = CodexAppServerClient(codex_bin)
                tmp_client.start()
                try:
                    thread_id = resolve_last_thread_id(tmp_client, args.last_cwd)
                finally:
                    tmp_client.close()
        else:
            for r in load_history(limit=50):
                if r.get("thread_id") == thread_id:
                    hist_row = r
                    break

        cwd = explicit_cwd or (hist_row.get("cwd") if hist_row else None) or os.getcwd()
        title = (
            derive_title(args.title, raw_prompt)
            if args.title
            else str((hist_row or {}).get("title") or thread_id)
        )
        try:
            res_tid, turn_result, stderr_tail = execute_codex_exec(
                codex_bin=codex_bin,
                cwd=cwd,
                prompt_text=prompt_text,
                thread_id=thread_id,
                sandbox=args.sandbox,
                approval=args.approval,
                model=args.model,
                effort=args.effort,
                timeout_sec=args.timeout,
            )
            if res_tid:
                thread_id = res_tid
        except Exception as exc:
            guard.record_failure("codex", str(exc))
            raise
    else:
        client = CodexAppServerClient(codex_bin)
        try:
            client.start()
        except Exception as exc:
            guard.record_failure("codex", str(exc))
            raise
        try:
            thread_id = args.thread_id
            if not thread_id:
                if not args.last and not args.last_cwd:
                    raise ValueError("Pass --thread-id <UUID>, --last, or --last-cwd <DIR>.")
                thread_id = resolve_last_thread_id(client, args.last_cwd)

            resume_params: Dict[str, Any] = {
                "threadId": thread_id,
                "approvalPolicy": args.approval,
            }
            if explicit_cwd:
                resume_params["cwd"] = explicit_cwd
            if args.sandbox:
                resume_params["sandbox"] = args.sandbox
            if args.model:
                resume_params["model"] = args.model

            res = client.request("thread/resume", resume_params, timeout=30.0) or {}
            thread_obj = res.get("thread") or {}
            cwd = explicit_cwd or thread_obj.get("cwd") or os.getcwd()
            title = thread_obj.get("name") or thread_obj.get("preview") or thread_id

            if args.title:
                title = derive_title(args.title, raw_prompt)
                try:
                    client.request("thread/name/set", {"threadId": thread_id, "name": title}, timeout=15.0)
                except Exception as exc:
                    print(f"[codex-bridge] warning: thread/name/set failed: {exc}", file=sys.stderr, flush=True)

            print(f"[codex-bridge] thread resumed: {thread_id} | {title} | {cwd}", file=sys.stderr, flush=True)
            turn_result = execute_turn(
                client=client,
                thread_id=thread_id,
                prompt_text=prompt_text,
                cwd=cwd,
                approval=args.approval,
                model=args.model,
                effort=args.effort,
                timeout_sec=args.timeout,
            )
            stderr_tail = client.stderr_summary()
        except Exception as exc:
            guard.record_failure("codex", str(exc))
            raise
        finally:
            client.close()

    return finalize_and_report(
        action="resume",
        thread_id=thread_id,
        title=str(title)[:80],
        cwd=cwd,
        codex_bin=codex_bin,
        codex_version=codex_version,
        started_at=started_at,
        t0=t0,
        turn_result=turn_result,
        output_path=args.output,
        meta_path=args.meta,
        notify=not args.no_notify,
        record_history=not args.no_history,
        stderr_tail=stderr_tail,
        visible=visible,
    )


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


def cmd_list(args: argparse.Namespace) -> int:
    codex_bin, _ = find_codex_binary()
    client = CodexAppServerClient(codex_bin)
    client.start()
    try:
        params: Dict[str, Any] = {"limit": args.limit}
        if args.cwd:
            params["cwd"] = os.path.abspath(os.path.expanduser(args.cwd))
        res = client.request("thread/list", params, timeout=30.0) or {}
    finally:
        client.close()

    data = res.get("data") or []
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if not data:
        print("(no visible Codex threads found)")
        return 0
    for item in data:
        tid = item.get("id", "")
        name = (item.get("name") or item.get("preview") or "").replace("\n", " ")[:60]
        cwd = item.get("cwd") or ""
        src = item.get("source") or ""
        print(f"{tid} | src={src} | {cwd} | {name}")
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    codex_bin, _ = find_codex_binary()
    client = CodexAppServerClient(codex_bin)
    client.start()
    try:
        res = client.request(
            "thread/read",
            {"threadId": args.thread_id, "includeTurns": True},
            timeout=30.0,
        )
    finally:
        client.close()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    codex_bin, _ = find_codex_binary()
    client = CodexAppServerClient(codex_bin)
    client.start()
    try:
        res = client.request("thread/delete", {"threadId": args.thread_id}, timeout=30.0)
    finally:
        client.close()
    print(json.dumps({"deleted": args.thread_id, "result": res}, ensure_ascii=False))
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    rows = load_history(cwd=args.cwd, limit=args.limit)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("(no Antigravity->Codex dispatch history yet)")
        return 0
    for r in rows:
        print(
            f"{r.get('local_time', r.get('timestamp', ''))} | {r.get('action')} | {r.get('status')} | "
            f"{r.get('thread_id')} | {r.get('cwd')} | {r.get('title')}"
        )
    return 0


def add_common_turn_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--prompt", help="Inline prompt text")
    p.add_argument("--prompt-file", help="Path to UTF-8 prompt file (or '-' for stdin)")
    p.add_argument("--title", help="Sidebar title in Codex Desktop (auto-prefixed with [AGY])")
    p.add_argument("--output", help="Write Codex final response Markdown to this path")
    p.add_argument("--meta", help="Write execution metadata JSON to this path")
    p.add_argument(
        "--sandbox",
        choices=["read-only", "workspace-write", "danger-full-access"],
        help="Optional sandbox override (defaults to ~/.codex/config.toml)",
    )
    p.add_argument(
        "--approval",
        choices=["never", "on-request", "untrusted"],
        default="never",
        help="Approval policy (default: never for non-interactive automation)",
    )
    p.add_argument("--model", help="Optional model override (defaults to ~/.codex/config.toml)")
    p.add_argument("--effort", help="Optional reasoning effort override (e.g. low, medium, high, xhigh, max)")
    p.add_argument("--timeout", type=int, default=1800, help="Turn timeout in seconds (default: 1800)")
    p.add_argument("--no-notify", action="store_true", help="Disable notify-send desktop notification")
    p.add_argument("--no-history", action="store_true", help="Do not record to dispatch history jsonl")
    p.add_argument("--force", action="store_true", help="Bypass active failure cooldown once (never bypasses anti-nesting)")
    p.add_argument(
        "--visible",
        action="store_true",
        help="Show thread in Codex Desktop sidebar via app-server (default: hidden via `codex exec` source=exec)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codex_bridge.py",
        description="Antigravity <-> Codex bridge v2.1 (hidden from Codex Desktop by default, resumable, anti-nesting, cooldown, blind plan).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Start a new Codex thread (hidden from Desktop sidebar by default) and run a prompt")
    p_run.add_argument("--cwd", required=True, help="Target working directory")
    add_common_turn_args(p_run)
    p_run.set_defaults(func=cmd_run)

    p_plan = sub.add_parser(
        "plan",
        help="Independent blind proposal mode: forces read-only sandbox & anti-anchoring prompt framing",
    )
    p_plan.add_argument("--cwd", required=True, help="Target working directory")
    add_common_turn_args(p_plan)
    p_plan.set_defaults(func=cmd_plan)

    p_res = sub.add_parser("resume", help="Resume an existing Codex thread and send a follow-up prompt")
    p_res.add_argument("--thread-id", help="Exact Codex thread UUID to resume")
    p_res.add_argument("--last", action="store_true", help="Resume the most recent dispatched/visible thread")
    p_res.add_argument("--last-cwd", help="Resume the most recent thread for this directory")
    p_res.add_argument("--cwd", help="Optional working directory override")
    add_common_turn_args(p_res)
    p_res.set_defaults(func=cmd_resume)

    p_cd = sub.add_parser("cooldown", help="Inspect or reset shared failure cooldown state")
    p_cd.add_argument("cooldown_action", choices=["status", "reset"], help="Check status or reset cooldown")
    p_cd.add_argument("--target", choices=["codex", "antigravity", "all"], default="codex", help="Target agent")
    p_cd.add_argument("--json", action="store_true", help="Output JSON")
    p_cd.set_defaults(func=cmd_cooldown)

    p_list = sub.add_parser("list", help="List visible Codex threads via app-server thread/list")
    p_list.add_argument("--cwd", help="Filter by working directory")
    p_list.add_argument("--limit", type=int, default=15, help="Max threads to return")
    p_list.add_argument("--json", action="store_true", help="Output raw JSON")
    p_list.set_defaults(func=cmd_list)

    p_read = sub.add_parser("read", help="Read full thread details and turns")
    p_read.add_argument("--thread-id", required=True, help="Codex thread UUID")
    p_read.set_defaults(func=cmd_read)

    p_del = sub.add_parser("delete", help="Delete a Codex thread cleanly via app-server")
    p_del.add_argument("--thread-id", required=True, help="Codex thread UUID")
    p_del.set_defaults(func=cmd_delete)

    p_hist = sub.add_parser("history", help="Show Antigravity->Codex dispatch history")
    p_hist.add_argument("--cwd", help="Filter by working directory")
    p_hist.add_argument("--limit", type=int, default=10, help="Max records to display")
    p_hist.add_argument("--json", action="store_true", help="Output JSON")
    p_hist.set_defaults(func=cmd_history)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"[codex-bridge] ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
