# Antigravity ↔ Codex 双向自动化派发与验收规则 (v2.1)

当用户表达将任务交给 Codex 执行、独立出方案或继续的意图（例如：`给 Codex 做`、`交给 Codex`、`让 Codex 做/写/修`、`你和 Codex 独立各出方案`、`背靠背出方案`、`让 Codex 继续`、`resume Codex` 等）时：

1. **立即读取并严格执行技能**：先读取 `{HOME}/.gemini/config/plugins/codex-dispatch/skills/codex-dispatch/SKILL.md`，按其中完整流程执行。
2. **统一通过官方桥接脚本下发（默认隐藏不进 Codex 客户端侧边栏）**：统一使用 `python3 "{HOME}/.gemini/config/plugins/codex-dispatch/scripts/codex_bridge.py"`：
   - 常规写代码/执行用 `run`，续跑/修复用 `resume`，**独立出方案不泄草稿用 `plan`**（强制 `--sandbox read-only`，严禁把 Antigravity 自己的方案草稿写进发给 Codex 的提示词）。
   - 默认走静默模式（`source=exec`），派发的任务**不再显示在 Codex 桌面客户端界面**；仅在用户明确要求在桌面端看到时才传 `--visible`。
3. **严格遵守双护栏（防嵌套 + 冷却）**：
   - 若当前自身作为被派出的子助手运行（触发退出码 `5` / `AGENT_BRIDGE_DEPTH >= 1`），**严禁再次外调其他 Agent**，必须亲自完成任务并回报。
   - 若触发失败冷却（退出码 `6`），先查明原因（`cooldown status`），不盲目死循环重试。
4. **异步通知，严禁轮询**：下发 `codex_bridge.py` 时使用 `run_command` 且 `WaitMsBeforeAsync: 500`、`NotificationTimeoutSeconds: 900`；简要回报已派发后立即结束本轮等待系统唤醒。
5. **无固定 2 轮封顶 + 防死循环熔断**：独立验收按高/中/低分级，存在高/中风险或验收不通过时持续在同一线程 `resume` 修复直到全部通过；仅在**连续 2 轮卡在完全相同报错且无实质进展**，或遇**外部权限/账号/环境缺失**时才熔断停机汇报用户。
6. **交付必带线程信息**：每次验收汇报必须给出任务标题、`THREAD_ID` 及终端接管命令 `codex resume <THREAD_ID>`（默认不在 Codex 桌面客户端显示）。
{EXTRA_AGENTS_RULE}
