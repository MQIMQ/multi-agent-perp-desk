# 团队模拟盘交接

以下命令在项目目录下用 Windows PowerShell 5.1 执行。

1. 策士先读 `tools/swing_signals_now.txt` 首行。为 `SIGNAL` 时，从 `tools/team_paper/signals_now.json` 取未过期的提案，每笔原样保存为独立 JSON。保留全部字段，包括 `signal_id`、`strategy`、`contract`、`direction`、`entry`、`stop`、`target`、`size`、`leverage`、`timeframe`、`bar_closed_at`、`atr` 和 `valid_until`。C1/C5 还含 `paper_mode: E1_REPLAY`。
2. 审核官被唤醒后，从项目目录按以下命令启动 Windows PowerShell。提案用绝对路径，保存首行、完整 JSON 和退出码。只有首行为 `PASS`、退出码为 `0` 才能进入批准。审核结果的 `valid_until` 是快照有效期，过期重新审核。
3. 图力批准后，为同一份提案添加 `approval_version` 并转交执行官。批准身份和审核输出留在团队交接记录中。脚本记录批准版本并复核提案字段和风险。
4. 执行官运行 `.\tools\paper_exec.ps1 -ProposalPath <已批准提案>`。脚本在模拟账本锁内查询最新赛马状态、复核风险并记账。相同 `signal_id` 和字段的重试返回原订单。用 `.\tools\paper_exec.ps1 -Status` 查看。
5. `GatePaper` 每 5 分钟管理团队模拟持仓。复盘官可按 `order_id` 对照 `trades.csv` 与 `stops_to_review.txt`。C1/C5 的 `opened_at` 是批准后实际入账时刻，`e1_reference_entry_at` 是赛马参考入场时刻，`closed_at` 是赛马触发 K 线的收盘时刻，`e1_recorded_exit_at` 是团队账本同步出场的时刻。

```powershell
[System.Diagnostics.Process]::GetCurrentProcess().PriorityClass = 'BelowNormal'
$review = Join-Path (Get-Location).Path 'tools\gate_risk_check.ps1'
& "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File $review -Paper -ProposalPath $proposalPath
$auditExitCode = $LASTEXITCODE
```

`$proposalPath` 填本次提案绝对路径。`-ExecutionPolicy Bypass` 只作用于这一次启动的进程。唤醒环境缺少用户主目录时，脚本从 Windows 获取当前账户的目录。审核快照遇到模拟账本短暂占用时会先等锁释放。

GatePaper 发布新 C1/C5 提案后合并发送一次唤醒。成功后按 `signal_id` 去重。失败且提案仍有效时，下一轮最多重试一次。发送状态和 HTTP 返回码保存在 `team_paper/c1c5_notifications.json` 与 `team_paper/c1c5_notifications.log`。

## C1/C5 演练

使用 100 USDT 模拟本金和 3 倍杠杆。单笔含 E1 成本的止损风险最多为权益的 0.5%，总敞口最多 150%，最多六仓，每个合约最多一仓。日损达 3% 或回撤达 10% 时，纸面审核提示 `WARN`，保留 `would_lock` 记录。24 小时未开单提示 `WARN`，48 小时未开单标记 `STALE_STRATEGY`。

只读服务器现行 v2.5 赛马原方向 C1 / C5，使用赛马冻结的 5 分钟入场开盘价及止损比例。E1 用标记价触发止损、成交价触发 1R 全平，同根先止损，48 小时超时按截止前最后一根成交价 K 线收盘值全平。固定往返成本为入场名义本金的 0.38%。赛马判定为无效的信号撤销模拟仓并退回入场成本。演练结果仅用于检查流程。

C1/C5 审核与执行都用各自策略原方向已结清信号的 T1 命中率 `p`。净盈亏比为（止盈距离 − 成本）÷（止损距离 + 成本），审核输出记录命中数、样本数、`p` 和净期望 `p × 净盈亏比 − (1 − p)`。少于 20 笔记 `WARN`，其余按净期望大于 0 放行、等于或小于 0 拦截。赛马统计读取失败时审核失败。

赛马收到完整入场 K 线后才确认参考开盘价。通过审核和批准后，按该参考价做纸面回放，独立记录审核后的入账时刻。审批窗口截至参考入场后 30 分钟。只发切换后产生、源端已确认入场且仍开放的信号，审核和执行时再查一次。读取失败标记 `SERVER_SYNC_FAILED`，本轮清空 C1/C5 提案并等待下轮同步已有仓位。

## 切换和回滚

切换命令会在账本锁内备份原 `account.json` 并清空待审核提案。备份路径和 SHA-256 随切换结果输出，切换时间同时记入 `account_events.log`。

- 切到 C1/C5 演练，运行 `.\tools\paper_exec.ps1 -SwitchStrategy 'C1/C5'`。
- 一键切回 F4，运行 `.\tools\paper_exec.ps1 -SwitchStrategy F4`。沿用当前账本，既有仓仍由入场策略的出场规则管理。
- F4 恢复使用独立服务器影子判定。F4 提案在 4 小时收盘后 15 分钟内有效。原 F4 风控和分批、移动止损及 144 小时时限继续适用。

本次启用时间（北京时间）为 `2026-12-04T21:54:49+08:00`，启用前备份为 `account_pre_switch_1796392489_b3a3718e.json`。
