<!-- AGY-DISPATCH:BEGIN -->
## Codex ↔ Antigravity 双向自动化派发与验收规则 (v2.0)

当用户表达将任务交给 Antigravity / AGY / Gemini 执行、独立出方案、只读审查或继续的意图（例如：`给 AGY 做`、`交给 Antigravity`、`让 Gemini/AGY 审一下`、`你和 Antigravity 独立各出方案`、`背靠背出方案`、`让 AGY 继续` 等）时：

1. **立即读取并严格执行技能**：先读取 `{HOME}/.codex/skills/agy-dispatch/SKILL.md`，按其中完整流程执行。
2. **统一通过官方桥接脚本下发**：使用 `python3 "{HOME}/.codex/skills/agy-dispatch/scripts/agy_bridge.py"`：
   - 常规写代码/执行用 `run`（需要写文件时加 `--mode auto --skip-permissions`），续跑/修复用 `resume`，**独立出方案不泄草稿用 `plan`**（强制 `--mode plan` 只读，严禁把 Codex 自己的方案草稿写进发给 Antigravity 的提示词）。
3. **严格遵守双护栏（防嵌套 + 冷却）**：
   - 若当前 Codex 正作为被派出的子助手运行（触发退出码 `5` / `AGENT_BRIDGE_DEPTH >= 1`），**严禁再次外调其他 Agent**，必须亲自完成任务并回报。
   - 若触发失败冷却（退出码 `6`），先查明原因（`cooldown status`），不盲目死循环重试。
4. **无固定 2 轮封顶 + 防死循环熔断**：独立验收按高/中/低分级，存在高/中风险或验收不通过时持续在同一 `CONVERSATION_ID` 上 `resume` 修复直到全部通过；仅在**连续 2 轮卡在完全相同报错且无实质进展**，或遇**外部权限/账号/环境缺失**时才熔断停机汇报用户。
5. **交付必带会话信息**：每次汇报必须给出 `CONVERSATION_ID` 与接管命令 `agy --conversation <CONVERSATION_ID>`。
{EXTRA_AGENTS_RULE}
<!-- AGY-DISPATCH:END -->
