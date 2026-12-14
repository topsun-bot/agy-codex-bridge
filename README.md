# agy-codex-bridge (v2.1)

**Antigravity ↔ Codex 双向自动化派发、独立盲写方案与持续验收工作流**（并支持按需扩展接入其他 CLI Agent）。

- **正向（Antigravity → Codex）**：默认通过官方 `codex exec --json` / `codex exec resume --json`（`source=exec`）静默运行，**不在 Codex 桌面客户端侧边栏刷屏显示**，同时完整保留 `THREAD_ID` 供原线程持续 `resume` 修复与终端 `codex resume <THREAD_ID>` 接管（如需偶尔在桌面端看到，可加 `--visible` 切换为 `app-server`）。
- **反向（Codex → Antigravity）**：走官方 `agy --print --output-format json`，支持按 `CONVERSATION_ID` 续跑与原生 `--mode plan` 硬只读模式。
- **双边统一护栏与工作流**：
  - **防子助手嵌套互调（退出码 `5`）**：环境变量 `AGENT_BRIDGE_DEPTH` + Prompt 双层锁，彻底杜绝双向互调无限套娃（`--force` 也不可绕过）。
  - **失败冷却（退出码 `6`）**：认证/额度错误立即冷却 300s；同错重复或连续失败指数退避 120s–600s；成功自动清零。
  - **独立出方案不泄草稿（`plan` 模式）**：强制只读（Codex `--sandbox read-only` / AGY `--mode plan`），严禁传递主助手草稿，消除锚定偏差；拍板后可原线程 `resume` 开写。
  - **无固定 2 轮封顶 + 防死循环熔断**：独立验收按高/中/低分级，存在高/中风险或测试未通过时持续自动 `resume` 修复直到通过；仅在**连续 2 轮卡在完全相同报错且无实质进展**，或遇**外部权限/账号/环境缺失**时才熔断停机汇报。

---

## 快速安装

### 方式一：一句话让 AI 帮你装（推荐）

把下面这句话直接发给你的 **Antigravity** 或 **Codex**：

```text
帮我安装这个仓库：https://github.com/topsun-bot/agy-codex-bridge
```

> ### 🤖 给执行安装的 AI Agent 的强制步骤（安装协议）
>
> 当用户要求你安装本仓库时，**必须按以下 3 步执行，不得跳过第 2 步提问**：
>
> 1. **拉取仓库**：将本仓库克隆到本机合适目录（或临时目录）。
> 2. **安装前必须先询问用户是否加入其他 Agent（两选一）**：
>    使用你的提问工具（如 `ask_question`）或文字向用户明确给出以下两个选项：
>    - **选项 1：暂时不要**（仅安装 Antigravity ↔ Codex 双向互通）
>    - **选项 2：需要**（如果用户选择「需要」，**必须紧接着让用户填写具体希望加入哪些其他 Agent / CLI**，例如：`Claude Code`、`OpenCode`、`Gemini CLI`、`Qwen Code`、`Kimi Code`、`DeepSeek`、`Grok`、`CodeBuddy` 或任意自定义 CLI 命令名）
> 3. **按用户选择运行安装脚本并跑通自检**：
>    - 若用户选择「暂时不要」：运行 `python3 install.py --no-extra`
>    - 若用户选择「需要」并填写了列表（例如 `claude,opencode`）：运行 `python3 install.py --extra "claude,opencode"`
>    - 安装完成后运行 `python3 tests/test_bridge.py` 确认全部通过，并向用户汇报本机探测到的 CLI 状态、安装路径与常用口令（提醒新开 Antigravity 对话 / Codex 线程即可生效）。

---

### 方式二：终端手动一键安装（交互式）

```bash
git clone https://github.com/topsun-bot/agy-codex-bridge.git
cd agy-codex-bridge
bash install.sh
```

*(Windows 用户可直接运行 `python install.py`。)*

运行后终端会自动弹出两选一交互提示：

```text
是否需要加入其他 Agent / CLI 工具（除 Antigravity 与 Codex 外）？
  1) 暂时不要（仅安装 Antigravity ↔ Codex 双向互通）
  2) 需要（填写要加入的其他 Agent / CLI）
请选择 [1/2]（默认 1）:
```

选择 `2` 后，输入希望加入的 Agent（逗号或空格分隔）即可自动登记到 `~/.config/agent-bridge/extra_agents.json` 并写入双边规则。

---

## 安装后部署到本机的目录

| 组件 | 安装位置 | 作用 |
| :--- | :--- | :--- |
| 共用护栏 & 扩展桥接 | `~/.local/share/agent-bridge/bridge_guard.py`<br>`~/.local/share/agent-bridge/extra_bridge.py` | 防嵌套（退出码 5）、失败冷却（退出码 6）、盲写方案封装及扩展 Agent 调度 |
| Antigravity 侧插件 | `~/.gemini/config/plugins/codex-dispatch/` | `codex_bridge.py`（默认隐藏静默 `exec` 模式，可选 `--visible`）+ `SKILL.md` + `rules/AGENTS.md` |
| Codex 侧技能与规则 | `~/.codex/skills/agy-dispatch/`<br>`~/.codex/AGENTS.md`（幂等追加，保留原内容） | `agy_bridge.py`（`agy` CLI 桥接）+ `SKILL.md` + 全局规则 |
| 扩展 Agent 注册表 | `~/.config/agent-bridge/extra_agents.json` | 仅在选择「需要」时生成，随时可用 `extra_bridge.py add/remove/list` 增删 |

---

## 日常使用口令

### 在 Antigravity 里
- **常规派活写代码**：「把这个模块交给 Codex 做」（持续自动修复直到独立验收通过）
- **独立出方案不泄草稿**：「先别写代码，你和 Codex 独立各出一份方案」
- **续跑原线程**：「让 Codex 继续改刚才那个问题」

### 在 Codex 里（新开线程生效）
- **派活 / 只读审查**：「交给 Antigravity 做」 / 「让 AGY 只读审一下刚才的改动」
- **独立出方案不泄草稿**：「你和 Antigravity 背靠背各出一份方案」
- **续跑原会话**：「让 AGY 继续刚才那个会话」

### 常用维护命令

```bash
# 查看/重置冷却状态
python3 ~/.gemini/config/plugins/codex-dispatch/scripts/codex_bridge.py cooldown status --target all
python3 ~/.gemini/config/plugins/codex-dispatch/scripts/codex_bridge.py cooldown reset --target all

# 后续随时增删或查看扩展 Agent
python3 ~/.local/share/agent-bridge/extra_bridge.py list
python3 ~/.local/share/agent-bridge/extra_bridge.py add claude opencode
python3 ~/.local/share/agent-bridge/extra_bridge.py remove opencode
```

---

## 前置依赖
- **Python 3.9+**（零第三方依赖，仅用标准库）
- **Codex CLI**（`>= 0.166.0`，已登录）
- **Antigravity CLI (`agy`)**（已登录）

## License
MIT
