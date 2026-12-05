# Multi-Agent Perp Research Desk

A multi-agent crypto perpetual-futures research team built with **Grok Bot**, where nine AI agents split the work of a small trading desk and hand off to each other through deterministic scripts. It currently runs on a **paper (simulated) account only** — no real money is traded until the paper results are proven.

一个用 Grok Bot 搭建的多智能体加密货币永续合约研究团队。9 个 AI 角色分工协作，目前只跑模拟盘。

## Team

| Role | Job |
|---|---|
| Portfolio manager | Final approval and daily summary |
| Strategist | Runs validated strategies, emits structured signal proposals |
| Risk reviewer | Checks R:R, size, per-trade and daily loss — a FAIL blocks the order |
| Executor | Places approved orders with protective stops, reconciles the ledger |
| Post-mortem reviewer | Reviews every stopped-out trade and feeds lessons back |
| Quant researcher / Senior researcher | Propose and backtest new high-hit-rate ideas |
| Independent validator | Re-implements backtests from scratch to catch lookahead, leakage and overfitting |
| Script engineer | Maintains the pair list, risk checks, replay and paper-execution scripts |

## Workflow

```
signal → risk review (script, PASS/FAIL) → manager approval → paper execution → stop-loss post-mortem
```

- LLM agents make judgement calls; **hard rules live in scripts** (`tools/gate_risk_check.ps1`) so a model cannot talk its way past a risk limit.
- Paper account: 100 USDT, 3x leverage, 0.5% equity risk per trade, max 6 positions, 0.38% round-trip cost assumed.
- For the current drill strategies (1:1 exits, high hit rate), the reviewer replaces the fixed 2:1 rule with a cost-adjusted expectancy check: `p × netRR − (1 − p) > 0`, where `p` is the strategy's forward hit rate; fewer than 20 forward samples is a warning, not a block. Live mode keeps the 2:1 rule.
- Heavy backtests and a forward "race" of candidate strategies run on a separate low-priority server; the desk only reads its results.

Details: [`tools/team_paper/workflow.md`](tools/team_paper/workflow.md).

## Files

| File | Purpose |
|---|---|
| `tools/gate_risk_check.ps1` | Deterministic risk review (paper and live modes) |
| `tools/gate_team_paper.py` | Paper ledger: positions, stops, targets, equity |
| `tools/gate_team_e1.py` | Reads forward-race signals and settlements (server set via `RACE_SERVER`) |
| `tools/paper_exec.ps1` | Executor entry point for approved proposals |
| `tools/test_team_paper.py` | Regression tests for the paper ledger |
| `tools/run_hidden.vbs` | Runs scheduled scripts without popping a console window |

## Status

Paper trading since 2026-12-01. Not financial advice; no live orders are placed by this code without an explicit human go-ahead.

Secrets (exchange keys, webhooks, server addresses) are never stored in this repo.
