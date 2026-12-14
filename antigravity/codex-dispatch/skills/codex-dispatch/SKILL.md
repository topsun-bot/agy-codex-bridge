---
name: codex-dispatch
description: Automated bidirectional-safe workflow where Antigravity crafts a structured prompt (implementation or blind read-only independent proposal), dispatches it to Codex via codex_bridge.py (hidden from Codex Desktop sidebar by default via source=exec, fully resumable; optional --visible flag), waits asynchronously for completion notification, independently verifies the work, and continuously resumes the same Codex thread until verified pass (with anti-nesting exit 5, failure cooldown exit 6, and same-error circuit breaker).
---

# Antigravity → Codex 自动化派发、独立方案与验收工作流 (v2.1)

本技能实现端到端自动化闭环：
**用户指令 → Antigravity 判别模式（常规派活 `run` / 独立盲写方案 `plan` / 续跑 `resume`）→ 后台静默下发给 Codex（默认不在 Codex 桌面客户端侧边栏显示、支持原线程 `resume`、防嵌套互调、带失败冷却）→ 完成后自动唤醒 Antigravity → 独立检查验收（高/中/低分级）→ 不通过则持续在同一线程自动 `resume` 修复直到验收通过（仅同类报错原地打转或外部阻塞时熔断）→ 汇报已验证结果。**

桥接脚本路径：
`{HOME}/.gemini/config/plugins/codex-dispatch/scripts/codex_bridge.py`

## 核心约束与护栏

1. **默认静默隐藏（不污染 Codex 桌面端侧边栏）**：`codex_bridge.py` 默认通过 `codex exec --json` / `codex exec resume --json` 下发（`source=exec`），不会在 Codex 桌面客户端界面显示，但仍完整持久化线程，支持原线程 `resume` 自动修复与终端 `codex resume <THREAD_ID>` 接管；仅在用户明确要求在桌面端看到时才传 `--visible`。
2. **版本自动探测**：桥接脚本自动探测本机兼容的 `codex`（`>= 0.166.0`），避开旧版不兼容二进制。
3. **绝不轮询**：用 `run_command` 后台启动（`WaitMsBeforeAsync: 500`、`NotificationTimeoutSeconds: 900`）后立即回复用户并停止调用工具，等待系统 `<SYSTEM_MESSAGE>` 异步唤醒。
4. **防子助手嵌套互调（退出码 `5`）**：
   - `codex_bridge.py` 启动子进程时自动注入 `AGENT_BRIDGE_DEPTH=1` 与 Prompt 护栏；
   - 若当前 Antigravity 自身正作为被其他 Agent 派出的子助手运行（`AGENT_BRIDGE_DEPTH >= 1`），脚本会立即拒绝并返回退出码 **`5`**——此时**严禁再次外调 Codex**，必须由当前助手直接完成任务并回报。
5. **失败冷却（退出码 `6`）**：
   - 认证/额度等致命错误立即触发 300s 冷却；同类报错重复或连续 2 次桥接失败触发 120s–600s 退避冷却；成功后自动清零。
   - 若遇到退出码 **`6`**，**不要盲目循环重试**；先检查上次失败原因（`codex_bridge.py cooldown status`），确认问题已排除后可加 `--force` 或 `cooldown reset --target codex`，若属账号/额度/环境问题则直接汇报用户。

---

## 模式一：独立出方案不泄草稿（`plan`，强制只读）

当用户说「你和 Codex 独立各出一份方案」「先背靠背出方案再决定」「让 Codex 独立给一版设计」时使用：

1. **严禁泄草稿（防锚定偏差）**：写入临时提示词文件的任务说明**只能包含**：
   - 用户的原始需求与目标
   - 目标目录及必要客观背景文件
   - 硬性约束条件（性能、兼容、禁止修改范围等）
   - **绝对禁止**夹带 Antigravity 自己的草稿、架构倾向或预设结论。
2. **后台只读派发**：使用 `plan` 子命令（脚本自动强制 `--sandbox read-only`，并在 Prompt 中锁定禁止改文件、按 4 段输出独立方案）：
   ```bash
   python3 "{HOME}/.gemini/config/plugins/codex-dispatch/scripts/codex_bridge.py" plan \
     --cwd "<TARGET_DIR>" \
     --title "<方案主题>" \
     --prompt-file "<PROMPT_FILE>" \
     --output "<OUT_FILE>" \
     --meta "<META_FILE>"
   ```
3. **同步盲写与汇总对比**：
   - Antigravity 独立起草自己的方案（在读 Codex 输出前先定下自己的核心思路，不互相污染）；
   - 收到 Codex 方案唤醒通知后，将两份方案对照真实代码核实，向用户清晰汇总：**① 双方共识点、② 核心分歧点及各自代码依据、③ 推荐合并方案**，并附 Codex 的 `THREAD_ID`；
   - 用户拍板最终方案后，可直接在该 `THREAD_ID` 上用 `resume --sandbox workspace-write` 切入写代码，免去 Codex 重读仓库。

---

## 模式二：标准派活与无上限修复验收闭环（`run` / `resume`）

### 第 1 步：确定目标目录与是否续跑
- 已打开工作区默认用工作区根目录；提到项目名/路径则定位绝对路径。
- 新任务用 `run`；续跑用 `resume`（未给 `THREAD_ID` 时先查 `history --limit 8`，未找到再查 `list --limit 15`）。

### 第 2 步：撰写高质量结构化提示词
包含 5 段：**任务目标**、**工作目录与关键文件**、**具体要求与约束**、**可复现验收标准**、**自检与回报要求**。

### 第 3 步：后台下发给 Codex（自动唤醒）
`run_command` 务必设置 `WaitMsBeforeAsync: 500`、`NotificationTimeoutSeconds: 900`：

```bash
python3 "{HOME}/.gemini/config/plugins/codex-dispatch/scripts/codex_bridge.py" run \
  --cwd "<TARGET_DIR>" \
  --title "<简洁任务标题>" \
  --prompt-file "<PROMPT_FILE>" \
  --output "<OUT_FILE>" \
  --meta "<META_FILE>"
```

续跑/修复：
```bash
python3 "{HOME}/.gemini/config/plugins/codex-dispatch/scripts/codex_bridge.py" resume \
  --thread-id "<THREAD_ID>" \
  --prompt-file "<PROMPT_FILE>" \
  --output "<OUT_FILE>" \
  --meta "<META_FILE>"
```

下发进入后台后立即简短告知用户并停止调用工具，等待系统唤醒。

### 第 4 步：收到完成通知 → 独立验收检查（按高/中/低分级）
1. 读取 `--meta` JSON 与 `--output` Markdown。
2. **独立核查（绝不盲信 Codex 自述）**：查 `git status --short` 和 `git diff`，亲自运行测试 / 构建 / 类型检查 / 复现命令，按风险分级：
   - **高（必修）**：崩溃、算错逻辑、丢数据、越权、破坏对外约定、测试失败；
   - **中（必修）**：明确功能缺陷、漏改同类位置、边界/状态恢复漏洞、偏离任务目标；
   - **低（不打回）**：轻微代码风格或极边缘建议，仅交付时附注。

### 第 5 步：无固定轮次封顶的持续自动修复 + 防死循环熔断
- **取消固定 2 轮封顶**：只要存在任何**高/中风险问题或验收测试未通过**，将精确失败证据写入下一轮提示词，在同一 `THREAD_ID` 上异步 `resume` 修复并重新独立复验，**持续循环直至 0 高风险、0 中风险、全部验收命令通过**。
- **防死循环熔断（仅在以下情况停止自动重试并汇报用户）**：
  1. **同类报错原地打转**：连续 **2 轮**自动修复后仍出现**完全相同的报错/失败断言且相关代码无实质进展**；
  2. **外部阻塞**：缺少外部 API Key / 凭据 / 账号登录 / 系统权限 / 网络不可达 / 缺失依赖环境，或桥接触发失败冷却（退出码 `6`）。

### 第 6 步：验收通过 → 清晰交付
交付必含：验收结论、变更清单、独立验证命令与结果、任务标题、`THREAD_ID` 及终端接管命令 `codex resume <THREAD_ID>`（默认不在 Codex 桌面端侧边栏显示）。
{EXTRA_AGENTS_SECTION}
