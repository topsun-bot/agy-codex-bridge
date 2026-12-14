#!/usr/bin/env python3
"""
Offline self-test suite for agy-codex-bridge.
Verifies:
1. Python syntax compilation of all scripts.
2. Isolated installation with `--no-extra` (Option 1: 暂时不要) and `--extra` (Option 2: 需要).
3. Interactive installer stdin flow for both Option 1 and Option 2.
4. Idempotent `~/.codex/AGENTS.md` merge preserving existing user content.
5. Anti-nesting hard block (exit 5, cannot be bypassed by --force) on all 3 bridges.
6. Failure cooldown state machine (transient, same-error loop, fatal auth, --force, success clear, reset).
7. Blind independent proposal read-only prompt framing.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "shared"))
import bridge_guard as guard  # noqa: E402


def run_py(script: Path, args: list[str], env: dict[str, str] | None = None, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script)] + args,
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_compile() -> None:
    scripts = [
        REPO_ROOT / "install.py",
        REPO_ROOT / "shared" / "bridge_guard.py",
        REPO_ROOT / "shared" / "extra_bridge.py",
        REPO_ROOT / "antigravity" / "codex-dispatch" / "scripts" / "codex_bridge.py",
        REPO_ROOT / "codex" / "skills" / "agy-dispatch" / "scripts" / "agy_bridge.py",
    ]
    for sc in scripts:
        cp = subprocess.run([sys.executable, "-m", "py_compile", str(sc)], capture_output=True, text=True)
        assert cp.returncode == 0, f"py_compile failed for {sc}: {cp.stderr}"
    # Verify hidden-by-default & optional --visible flag exist in codex_bridge.py CLI
    cp_help = run_py(REPO_ROOT / "antigravity" / "codex-dispatch" / "scripts" / "codex_bridge.py", ["run", "--help"])
    assert cp_help.returncode == 0 and "--visible" in cp_help.stdout
    print("[PASS] py_compile all scripts + --visible flag check")


def test_install_modes() -> None:
    # Option 1: --no-extra with existing ~/.codex/AGENTS.md preservation + idempotency
    with tempfile.TemporaryDirectory(prefix="acb_test_no_extra_") as td:
        home = Path(td)
        codex_agents = home / ".codex" / "AGENTS.md"
        codex_agents.parent.mkdir(parents=True, exist_ok=True)
        codex_agents.write_text("# User Existing Rules\nKeep this untouched.\n", encoding="utf-8")

        cp = run_py(REPO_ROOT / "install.py", ["--home", str(home), "--no-extra"])
        assert cp.returncode == 0, cp.stderr
        assert (home / ".local/share/agent-bridge/bridge_guard.py").exists()
        assert (home / ".local/share/agent-bridge/extra_bridge.py").exists()
        assert (home / ".gemini/config/plugins/codex-dispatch/scripts/codex_bridge.py").exists()
        assert (home / ".codex/skills/agy-dispatch/scripts/agy_bridge.py").exists()
        assert not (home / ".config/agent-bridge/extra_agents.json").exists()

        merged = codex_agents.read_text(encoding="utf-8")
        assert "# User Existing Rules" in merged
        assert "Keep this untouched." in merged
        assert "AGY-DISPATCH:BEGIN" in merged
        assert str(home.resolve()) in merged
        assert "{HOME}" not in merged

        # Run a second time to verify idempotency (no duplicate blocks)
        cp2 = run_py(REPO_ROOT / "install.py", ["--home", str(home), "--no-extra"])
        assert cp2.returncode == 0
        merged2 = codex_agents.read_text(encoding="utf-8")
        assert merged2.count("AGY-DISPATCH:BEGIN") == 1
    print("[PASS] install.py --no-extra + idempotent AGENTS.md preservation")

    # Option 2: --extra "Claude Code, opencode, 通义千问, custom-cli"
    with tempfile.TemporaryDirectory(prefix="acb_test_extra_") as td:
        home = Path(td)
        cp = run_py(REPO_ROOT / "install.py", ["--home", str(home), "--extra", "Claude Code, opencode, 通义千问, custom-cli"])
        assert cp.returncode == 0, cp.stderr
        reg_file = home / ".config/agent-bridge/extra_agents.json"
        assert reg_file.exists()
        reg = json.loads(reg_file.read_text(encoding="utf-8"))
        assert set(reg.keys()) == {"claude", "opencode", "qwen", "custom-cli"}, f"unexpected keys: {reg.keys()}"

        agy_rules = (home / ".gemini/config/plugins/codex-dispatch/rules/AGENTS.md").read_text(encoding="utf-8")
        codex_rules = (home / ".codex/AGENTS.md").read_text(encoding="utf-8")
        assert "已接入的扩展 Agent" in agy_rules
        assert "已接入的扩展 Agent" in codex_rules
        assert "`claude`" in agy_rules and "`opencode`" in codex_rules
    print("[PASS] install.py --extra registration + rule injection")

    # Interactive stdin test: Option 2 -> "claude, gemini"
    with tempfile.TemporaryDirectory(prefix="acb_test_interactive_") as td:
        home = Path(td)
        cp = run_py(REPO_ROOT / "install.py", ["--home", str(home)], stdin="2\nclaude, gemini\n")
        assert cp.returncode == 0, cp.stderr
        assert "暂时不要" in cp.stdout and "需要" in cp.stdout
        reg = json.loads((home / ".config/agent-bridge/extra_agents.json").read_text(encoding="utf-8"))
        assert set(reg.keys()) == {"claude", "gemini"}
    print("[PASS] interactive 2-option prompt flow (Option 2 -> claude, gemini)")


def test_anti_nesting_and_cooldown() -> None:
    with tempfile.TemporaryDirectory(prefix="acb_test_guard_") as td:
        home = Path(td)
        cp_inst = run_py(REPO_ROOT / "install.py", ["--home", str(home), "--extra", "claude"])
        assert cp_inst.returncode == 0

        env = os.environ.copy()
        env["HOME"] = str(home)
        env["AGENT_BRIDGE_DEPTH"] = "1"
        env["AGENT_BRIDGE_ORIGIN"] = "antigravity"
        env["AGENT_BRIDGE_CHAIN"] = "antigravity->codex"

        bridges = [
            (home / ".gemini/config/plugins/codex-dispatch/scripts/codex_bridge.py", ["plan", "--cwd", td, "--prompt", "hi", "--force"]),
            (home / ".codex/skills/agy-dispatch/scripts/agy_bridge.py", ["plan", "--cwd", td, "--prompt", "hi", "--force"]),
            (home / ".local/share/agent-bridge/extra_bridge.py", ["plan", "--agent", "claude", "--cwd", td, "--prompt", "hi", "--force"]),
        ]
        for script, args in bridges:
            cp = run_py(script, args, env=env)
            assert cp.returncode == 5, f"{script.name} expected exit 5, got {cp.returncode}: {cp.stderr}"
            assert "Nested cross-agent dispatch is forbidden" in cp.stderr
        print("[PASS] Anti-nesting exit 5 across codex_bridge, agy_bridge, extra_bridge (even with --force)")

        # Cooldown state machine
        sf = home / ".cache/agent-bridge/cooldown.json"
        assert guard.check_cooldown("codex", state_file=sf) is None
        e1 = guard.record_failure("codex", "transient timeout 111", state_file=sf)
        assert e1["cooldown_sec"] == 0
        e2 = guard.record_failure("codex", "transient timeout 222", state_file=sf)
        assert e2["same_error_repeated"] is True and e2["cooldown_sec"] == 120
        assert guard.check_cooldown("codex", state_file=sf)[0] == 6  # type: ignore[index]
        assert guard.check_cooldown("codex", force=True, state_file=sf) is None
        guard.record_success("codex", state_file=sf)
        assert guard.check_cooldown("codex", state_file=sf) is None

        ef = guard.record_failure("antigravity", "HTTP 401 Unauthorized", state_file=sf)
        assert ef["fatal"] is True and ef["cooldown_sec"] == 300
        env_clean = os.environ.copy()
        env_clean["HOME"] = str(home)
        env_clean.pop("AGENT_BRIDGE_DEPTH", None)
        cp_cd = run_py(
            home / ".codex/skills/agy-dispatch/scripts/agy_bridge.py",
            ["plan", "--cwd", td, "--prompt", "hi"],
            env=env_clean,
        )
        assert cp_cd.returncode == 6, f"Expected cooldown exit 6, got {cp_cd.returncode}"
        guard.reset_cooldown("all", state_file=sf)
        assert guard.check_cooldown("antigravity", state_file=sf) is None
        print("[PASS] Failure cooldown exit 6 + fatal immediate lockout + --force + reset")

        bp = guard.wrap_blind_plan_prompt("Build feature X", caller="antigravity", target="codex")
        assert "INDEPENDENT BLIND PROPOSAL MODE — READ-ONLY" in bp
        assert "AGENT-BRIDGE GUARDRAIL" in bp
        print("[PASS] Blind independent proposal prompt wrapper")


if __name__ == "__main__":
    test_compile()
    test_install_modes()
    test_anti_nesting_and_cooldown()
    print("\nALL TESTS PASSED!")
