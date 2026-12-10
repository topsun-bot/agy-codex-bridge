---
name: agy-dispatch
description: Automated bidirectional-safe workflow where Codex crafts a structured prompt (implementation, read-only review, or blind read-only independent proposal), dispatches it to Antigravity via the official `agy` CLI bridge (creating or resuming real Antigravity conversations), independently verifies results, and continuously resumes the same conversation until verified pass (with anti-nesting exit 5, failure cooldown exit 6, and same-error circuit breaker).
---

# Codex → Antigravity 自动化派发、独立方案与验收工作流 (v2.0)

本技能实现与 `codex-dispatch` 对称的反向闭环：
**用户指令 → Codex 判别模式（常规派活 `run` / 独立盲写方案 `plan` / 续跑 `resume`）→ 通过官方 `agy` CLI 桥接下发给 Antigravity（支持续跑、防嵌套互调、带失败冷却）→ 完成后 Codex 独立检查验收（高/中/低分级）→ 不通过则持续在同一会话自动 `resume` 修复直到验收通过（仅同类报错原地打转或外部阻塞时熔断）→ 汇报已验证结果。**

桥接脚本路径：
`{HOME}/.codex/skills/agy-dispatch/scripts/agy_bridge.py`

## 核心约束与护栏

1. **统一通过官方桥接脚本下发**：使用 `python3 "{HOME}/.codex/skills/agy-dispatch/scripts/agy_bridge.py"`（底层调用 `agy --print --output-format json`）。
   - 若当前 Codex 处于网络隔离沙箱内，执行 `agy_bridge.py` 需要申请允许联网/沙箱外执行。
2. **防子助手嵌套互调（退出码 `5`）**：
   - 若当前 Codex 自身正作为被其他 Agent 派出的子助手运行（`AGENT_BRIDGE_DEPTH >= 1`），脚本会立即拒绝并返回退出码 **`5`**——此时**严禁再次外调 Antigravity**，必须由当前 Codex 直接完成任务并回报。
3. **失败冷却（退出码 `6`）**：
   - 认证/额度等致命错误立即触发 300s 冷却；同类报错重复或连续 2 次失败触发 120s–600s 退避冷却；成功后自动清零。
   - 若遇到退出码 **`6`**，先运行 `agy_bridge.py cooldown status` 查明原因，确认排除后可用 `--force` 或 `cooldown reset --target antigravity`，属账号/额度/登录问题则直接汇报用户。

---

## 模式一：独立出方案不泄草稿（`plan`，强制只读）

当用户说「你和 Antigravity/AGY/Gemini 独立各出一份方案」「先背靠背出方案再决定」「让 AGY 独立给一版设计」时使用：

1. **严禁泄草稿（防锚定偏差）**：写入临时提示词文件的任务说明**只能包含**用户原始需求、目标目录与客观背景、硬性约束，**绝对禁止**夹带 Codex 自己的方案草稿或结论倾向。
2. **只读派发**（脚本强制 `--mode plan` 只读规划模式）：
   ```bash
   python3 "{HOME}/.codex/skills/agy-dispatch/scripts/agy_bridge.py" plan \
     --cwd "<TARGET_DIR>" \
     --title "<方案主题>" \
     --prompt-file "<PROMPT_FILE>" \
     --output "<OUT_FILE>" \
     --meta "<META_FILE>"
   ```
3. **同步盲写与汇总对比**：Codex 先独立确定自身思路，再对照实际代码核实双方论据，向用户输出「共识点 / 分歧点与代码依据 / 推荐合并方案」并附 `CONVERSATION_ID`。

---

## 模式二：标准派活与无上限修复验收闭环（`run` / `resume`）

1. **撰写结构化提示词**（目标、关键文件、约束、可复现验收标准、自检回报要求）。
2. **下发给 Antigravity**：
   ```bash
   python3 "{HOME}/.codex/skills/agy-dispatch/scripts/agy_bridge.py" run \
     --cwd "<TARGET_DIR>" \
     --title "<简洁任务标题>" \
     --mode auto \
     --skip-permissions \
     --prompt-file "<PROMPT_FILE>" \
     --output "<OUT_FILE>" \
     --meta "<META_FILE>"
   ```
   *(若只需只读调研/审 Diff，传 `--mode plan` 且不加 `--skip-permissions`。)*
3. **独立验收检查（按高/中/低分级）**：亲自检查 `git status` / `git diff` 并运行测试与构建；高/中风险必修，低风险仅交付附注。
4. **无固定 2 轮封顶 + 防死循环熔断**：存在高/中风险或测试未通过时，在同一 `CONVERSATION_ID` 上持续 `agy_bridge.py resume` 修复直到全部通过；仅在**连续 2 轮出现完全相同报错且无实质进展**，或遇到**外部权限/账号/网络/依赖缺失/冷却退出码 `6`** 时停机汇报用户。
5. **交付必带会话信息**：必须给出 `CONVERSATION_ID` 与接管命令 `agy --conversation <CONVERSATION_ID>`。
{EXTRA_AGENTS_SECTION}
