#!/usr/bin/env python3
"""
Cross-platform installer for agy-codex-bridge (Antigravity <-> Codex bidirectional dispatch v2.0).

Supports:
- Interactive mode (default): asks a clear 2-option question:
    1) 暂时不要 (Only Antigravity <-> Codex bidirectional bridge)
    2) 需要     (Enter which extra agents/CLIs to add, e.g. claude, opencode, gemini, qwen, kimi, deepseek, grok, codebuddy, or custom CLI)
- Non-interactive mode (for AI agents or scripts):
    python3 install.py --no-extra
    python3 install.py --extra "claude,opencode,qwen"
- Isolated testing:
    python3 install.py --home /tmp/test-home --no-extra
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import sys
from pathlib import Path
from typing import Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO_ROOT / "shared"))

import extra_bridge  # noqa: E402

BEGIN_MARKER = "<!-- AGY-DISPATCH:BEGIN -->"
END_MARKER = "<!-- AGY-DISPATCH:END -->"


def chmod_exec(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass


def parse_agent_list(raw: str) -> List[str]:
    text = raw.strip()
    if not text:
        return []
    if re.search(r"[,，、;\n]", text):
        parts = re.split(r"[,，、;\n]+", text)
    else:
        # Preserve well-known two-word product names when space-separated
        normalized = re.sub(
            r"\b(claude\s+code|gemini\s+cli|qwen\s+code|kimi\s+code|grok\s+build|open\s+code)\b",
            lambda m: re.sub(r"\s+", "-", m.group(1)),
            text,
            flags=re.IGNORECASE,
        )
        parts = re.split(r"\s+", normalized)
    out: List[str] = []
    seen = set()
    for p in parts:
        p = p.strip()
        if not p:
            continue
        low = p.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(p)
    return out


def prompt_extra_agents_interactive() -> List[str]:
    print()
    print("=" * 64)
    print("是否需要加入其他 Agent / CLI 工具（除 Antigravity 与 Codex 外）？")
    print("  1) 暂时不要（仅安装 Antigravity ↔ Codex 双向互通）")
    print("  2) 需要（填写要加入的其他 Agent / CLI）")
    print("=" * 64)

    while True:
        try:
            choice = input("请选择 [1/2]（默认 1）: ").strip()
        except EOFError:
            return []
        if choice in ("", "1", "n", "N", "no", "暂时不要"):
            return []
        if choice in ("2", "y", "Y", "yes", "需要"):
            print()
            print("请填写要加入的其他 Agent（多个用逗号、顿号或空格分隔）：")
            print("  内置支持：claude (Claude Code), opencode, gemini (Gemini CLI),")
            print("            qwen (通义千问), kimi, deepseek, grok, codebuddy")
            print("  也可直接填写任意自定义 CLI 命令名（例如 aider）")
            try:
                raw = input("要加入的 Agent: ").strip()
            except EOFError:
                return []
            agents = parse_agent_list(raw)
            if not agents:
                print("未填写任何 Agent，按「暂时不要」继续。")
            return agents
        print("请输入 1 或 2。")


def build_extra_markdown(home_str: str, added_specs: List[Dict[str, object]]) -> tuple[str, str]:
    if not added_specs:
        return ("", "")

    names_str = "、".join(f"`{s['id']}`（{s['label']}）" for s in added_specs)
    extra_bridge_path = f"{home_str}/.local/share/agent-bridge/extra_bridge.py"

    skill_section = (
        "\n---\n\n"
        "## 扩展 Agent 调度（已启用）\n\n"
        f"本机已额外接入：{names_str}。\n\n"
        f"统一通过 `{extra_bridge_path}` 调用（共用防嵌套退出码 `5`、失败冷却退出码 `6` 与只读盲写 `plan`）：\n\n"
        "```bash\n"
        f'python3 "{extra_bridge_path}" list\n'
        f'python3 "{extra_bridge_path}" plan --agent <agent_id> --cwd "<TARGET_DIR>" --prompt-file "<PROMPT_FILE>"\n'
        f'python3 "{extra_bridge_path}" run --agent <agent_id> --cwd "<TARGET_DIR>" --prompt-file "<PROMPT_FILE>"\n'
        "```\n"
    )

    rule_section = (
        f"\n- **已接入的扩展 Agent**：{names_str}。当用户点名调用这些工具时，"
        f"统一通过 `python3 \"{extra_bridge_path}\" run|plan --agent <id> --cwd <DIR>` 下发，"
        "同样遵守防嵌套（退出码 `5`）、失败冷却（退出码 `6`）与盲写方案不泄草稿规则。\n"
    )
    return (skill_section, rule_section)


def render_template(src: Path, home_str: str, extra_skill: str, extra_rule: str) -> str:
    text = src.read_text(encoding="utf-8")
    text = text.replace("{HOME}", home_str)
    text = text.replace("{EXTRA_AGENTS_SECTION}", extra_skill)
    text = text.replace("{EXTRA_AGENTS_RULE}", extra_rule)
    return text.rstrip() + "\n"


def upsert_codex_agents_md(target_path: Path, snippet: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if target_path.exists():
        existing = target_path.read_text(encoding="utf-8")
        pattern = re.compile(
            re.escape(BEGIN_MARKER) + r".*?" + re.escape(END_MARKER),
            re.DOTALL,
        )
        if pattern.search(existing):
            updated = pattern.sub(snippet.strip(), existing, count=1)
        else:
            sep = "\n\n" if existing.strip() else ""
            updated = existing.rstrip() + sep + snippet.strip() + "\n"
    else:
        updated = snippet.strip() + "\n"
    target_path.write_text(updated, encoding="utf-8")


def probe_core_tools() -> Dict[str, Optional[str]]:
    res: Dict[str, Optional[str]] = {"codex": None, "agy": None}
    for cand in (
        str(Path.home() / ".npm-global" / "bin" / "codex"),
        "/usr/lib/chatgpt/resources/codex",
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
        shutil.which("codex") or "",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            res["codex"] = cand
            break
    for cand in (
        str(Path.home() / ".local" / "bin" / "agy"),
        shutil.which("agy") or "",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            res["agy"] = cand
            break
    return res


def install(home_dir: Path, extra_agents: List[str]) -> Dict[str, object]:
    home_str = str(home_dir.resolve())

    # 1. Shared guardrails + extra bridge -> ~/.local/share/agent-bridge/
    shared_dst = home_dir / ".local" / "share" / "agent-bridge"
    shared_dst.mkdir(parents=True, exist_ok=True)
    for fname in ("bridge_guard.py", "extra_bridge.py"):
        dst = shared_dst / fname
        shutil.copy2(REPO_ROOT / "shared" / fname, dst)
        chmod_exec(dst)

    # 2. Register extra agents (if user chose option 2)
    reg_path = home_dir / ".config" / "agent-bridge" / "extra_agents.json"
    added_specs: List[Dict[str, object]] = []
    if extra_agents:
        added_specs = extra_bridge.register_agents(extra_agents, path=reg_path)
    extra_skill_md, extra_rule_md = build_extra_markdown(home_str, added_specs)

    # 3. Antigravity plugin -> ~/.gemini/config/plugins/codex-dispatch/
    agy_plugin = home_dir / ".gemini" / "config" / "plugins" / "codex-dispatch"
    (agy_plugin / "scripts").mkdir(parents=True, exist_ok=True)
    (agy_plugin / "skills" / "codex-dispatch").mkdir(parents=True, exist_ok=True)
    (agy_plugin / "rules").mkdir(parents=True, exist_ok=True)

    shutil.copy2(
        REPO_ROOT / "antigravity" / "codex-dispatch" / "plugin.json",
        agy_plugin / "plugin.json",
    )
    codex_bridge_dst = agy_plugin / "scripts" / "codex_bridge.py"
    shutil.copy2(
        REPO_ROOT / "antigravity" / "codex-dispatch" / "scripts" / "codex_bridge.py",
        codex_bridge_dst,
    )
    chmod_exec(codex_bridge_dst)

    (agy_plugin / "skills" / "codex-dispatch" / "SKILL.md").write_text(
        render_template(
            REPO_ROOT / "antigravity" / "codex-dispatch" / "skills" / "codex-dispatch" / "SKILL.md",
            home_str,
            extra_skill_md,
            extra_rule_md,
        ),
        encoding="utf-8",
    )
    (agy_plugin / "rules" / "AGENTS.md").write_text(
        render_template(
            REPO_ROOT / "antigravity" / "codex-dispatch" / "rules" / "AGENTS.md",
            home_str,
            extra_skill_md,
            extra_rule_md,
        ),
        encoding="utf-8",
    )

    # 4. Codex skill + AGENTS.md -> ~/.codex/skills/agy-dispatch/ & ~/.codex/AGENTS.md
    codex_skill = home_dir / ".codex" / "skills" / "agy-dispatch"
    (codex_skill / "scripts").mkdir(parents=True, exist_ok=True)

    agy_bridge_dst = codex_skill / "scripts" / "agy_bridge.py"
    shutil.copy2(
        REPO_ROOT / "codex" / "skills" / "agy-dispatch" / "scripts" / "agy_bridge.py",
        agy_bridge_dst,
    )
    chmod_exec(agy_bridge_dst)

    (codex_skill / "SKILL.md").write_text(
        render_template(
            REPO_ROOT / "codex" / "skills" / "agy-dispatch" / "SKILL.md",
            home_str,
            extra_skill_md,
            extra_rule_md,
        ),
        encoding="utf-8",
    )

    codex_snippet = render_template(
        REPO_ROOT / "codex" / "AGENTS.snippet.md",
        home_str,
        extra_skill_md,
        extra_rule_md,
    )
    upsert_codex_agents_md(home_dir / ".codex" / "AGENTS.md", codex_snippet)

    return {
        "home": home_str,
        "shared_dir": str(shared_dst),
        "agy_plugin": str(agy_plugin),
        "codex_skill": str(codex_skill),
        "codex_agents_md": str(home_dir / ".codex" / "AGENTS.md"),
        "extra_agents": added_specs,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="install.py",
        description="Install Antigravity <-> Codex bidirectional dispatch bridge (v2.0).",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--no-extra",
        action="store_true",
        help="Option 1: 暂时不要 (Install only Antigravity <-> Codex without interactive prompt)",
    )
    group.add_argument(
        "--extra",
        help="Option 2: 需要 — comma/space-separated extra agents to register (e.g. 'claude,opencode,qwen')",
    )
    parser.add_argument(
        "--home",
        help="Override target home directory (useful for isolated installation tests)",
    )
    args = parser.parse_args()

    home_dir = Path(args.home).expanduser().resolve() if args.home else Path.home()

    if args.no_extra:
        extra_agents: List[str] = []
    elif args.extra is not None:
        extra_agents = parse_agent_list(args.extra)
    else:
        extra_agents = prompt_extra_agents_interactive()

    result = install(home_dir, extra_agents)
    core = probe_core_tools()

    print("\n=== 安装完成 (agy-codex-bridge v2.0) ===")
    print(f"共用护栏目录 : {result['shared_dir']}")
    print(f"AGY 侧插件   : {result['agy_plugin']}")
    print(f"Codex 侧技能 : {result['codex_skill']}")
    print(f"Codex 规则   : {result['codex_agents_md']} (已幂等更新，保留原有内容)")
    print()
    print("核心 CLI 检测：")
    print(f"  - codex : {'✓ ' + core['codex'] if core['codex'] else '⚠ 未检测到（请确认已安装 Codex CLI >= 0.166）'}")
    print(f"  - agy   : {'✓ ' + core['agy'] if core['agy'] else '⚠ 未检测到（请确认已安装 Antigravity CLI）'}")

    if result["extra_agents"]:
        print("\n已登记的扩展 Agent：")
        for spec in result["extra_agents"]:
            status = f"✓ 已检测到 ({spec['detected_path']})" if spec.get("installed") else "⚠ 暂未检测到（装好后即生效）"
            print(f"  - {spec['id']} ({spec['label']}) | cmd={spec['cmd']} | {status}")
    else:
        print("\n扩展 Agent：暂时未添加（仅启用 Antigravity ↔ Codex；后续随时可运行 extra_bridge.py add <名称> 接入）")

    print("\n下一步：新开一个 Antigravity 对话和 Codex 线程即可生效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
