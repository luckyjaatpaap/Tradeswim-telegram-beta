"""
Tradeswim v7 — Modules 14 & 16: Performance Analytics (All 23 Metrics) & Persistent Trade Journal
Pure Python (zero external dependencies).
Features:
  - Structured execution & error logger (v7_data/v7_execution.log).
  - Persistent state JSON + signal/rejection audit + trade-by-trade CSV export.
  - All 23 required performance metrics + Long/Short, Weekday/Weekend, Strategy-wise,
    and Train/Validation/OOS segment breakdowns.
  - Daily BTC price movement KPI report (Gross & Net USDT captured vs 500-1,000 USDT objective).
  - Paper-vs-Backtest execution comparison helper.
"""
import csv
import json
import math
import os
from datetime import datetime, timezone
from v7_scalper.config_v7 import (
    STARTING_CAPITAL,
    V7_DATA_DIR,
    V7_STATE_FILE,
    V7_JOURNAL_CSV,
    V7_EXECUTION_LOG,
    DAILY_MOVEMENT_OBJECTIVE_USDT,
)

CSV_FIELDS = [
    "trade_id",
    "signal_id",
    "strategy",
    "merged_strategies",
    "direction",
    "score",
    "tier",
    "market_regime",
    "is_weekend",
    "utc_day",
    "local_day",
    "opened_utc",
    "closed_utc",
    "holding_min",
    "entry_price",
    "exit_price",
    "stop_loss",
    "take_profit",
    "filled_qty",
    "notional_usd",
    "risk_usd",
    "gross_pnl_usd",
    "fees_usd",
    "slippage_usd",
    "funding_usd",
    "net_pnl_usd",
    "net_r",
    "gross_move_usdt",
    "net_move_usdt",
    "mfe_r",
    "mae_r",
    "exit_reason",
    "balance_after",
    "segment",
]


class V7ExecutionLogger:
    """Structured persistent log for execution events, rejections, and errors."""

    def __init__(self, log_path: str = V7_EXECUTION_LOG):
        self.log_path = log_path
        os.makedirs(os.path.dirname(self.log_path) or ".", exist_ok=True)
        self.recent_lines = []

    def log(self, level: str, module: str, message: str):
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        line = f"[{ts}] [{level.upper()}] [{module}] {message}"
        self.recent_lines.append(line)
        self.recent_lines = self.recent_lines[-100:]
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        print(line, flush=True)


class V7TradeJournal:
    """Persistent trade journal storing every signal, rejection, fill, and closed trade."""

    def __init__(
        self,
        state_file: str = V7_STATE_FILE,
        csv_file: str = V7_JOURNAL_CSV,
    ):
        self.state_file = state_file
        self.csv_file = csv_file
        os.makedirs(os.path.dirname(self.state_file) or ".", exist_ok=True)
        os.makedirs(os.path.dirname(self.csv_file) or ".", exist_ok=True)

        self.closed_trades = []
        self.signal_history = []
        self.rejected_history = []
        self._ensure_csv_header()

    def _ensure_csv_header(self):
        if not os.path.exists(self.csv_file):
            with open(self.csv_file, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
                writer.writeheader()

    def record_signal(self, signal: dict, status: str, note: str = ""):
        self.signal_history.append(
            {
                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "signal_id": signal.get("signal_id", ""),
                "strategy": "+".join(signal.get("merged_strategies", [signal.get("strategy", "")])),
                "direction": signal.get("direction", ""),
                "score": int(signal.get("score", 0)),
                "tier": signal.get("tier", ""),
                "entry_price": signal.get("entry_price", 0.0),
                "stop_loss": signal.get("stop_loss", 0.0),
                "take_profit": signal.get("take_profit", 0.0),
                "status": status,
                "note": note,
            }
        )
        self.signal_history = self.signal_history[-250:]

    def record_rejected_signal(self, rejected_item: dict):
        sig = rejected_item.get("signal") or {}
        self.rejected_history.append(
            {
                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "signal_id": sig.get("signal_id", ""),
                "strategy": sig.get("strategy", "UNKNOWN"),
                "direction": sig.get("direction", ""),
                "score": int(rejected_item.get("score", sig.get("score", 0))),
                "reason": rejected_item.get("reason", "REJECTED"),
            }
        )
        self.rejected_history = self.rejected_history[-300:]

    def record_closed_trade(self, trade: dict):
        self.closed_trades.append(trade)
        self._ensure_csv_header()
        row = {k: trade.get(k, "") for k in CSV_FIELDS}
        if isinstance(row.get("merged_strategies"), list):
            row["merged_strategies"] = "+".join(row["merged_strategies"])
        try:
            with open(self.csv_file, "a", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
                writer.writerow(row)
        except Exception:
            pass

    def save_all(self, exec_state: dict):
        payload = {
            "execution": exec_state,
            "closed_trades": self.closed_trades[-2000:],
            "signal_history": self.signal_history[-250:],
            "rejected_history": self.rejected_history[-300:],
        }
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)

    def load_all(self) -> dict:
        if not os.path.exists(self.state_file):
            return {}
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.closed_trades = list(data.get("closed_trades", []))
            self.signal_history = list(data.get("signal_history", []))
            self.rejected_history = list(data.get("rejected_history", []))
            return data.get("execution", {})
        except Exception:
            return {}


# =====================================================================
# MODULE 14: 23-METRIC PERFORMANCE ANALYTICS ENGINE
# =====================================================================

def _subset_summary(trades: list) -> dict:
    n = len(trades)
    if n == 0:
        return {"trades": 0, "wins": 0, "losses": 0, "win_rate_pct": 0.0, "net_pnl_usd": 0.0, "profit_factor": 0.0, "avg_r": 0.0}
    wins = [t for t in trades if float(t.get("net_pnl_usd", 0.0)) > 0.0]
    gp = sum(float(t["net_pnl_usd"]) for t in wins)
    gl = sum(-float(t["net_pnl_usd"]) for t in trades if float(t.get("net_pnl_usd", 0.0)) <= 0.0)
    net = sum(float(t.get("net_pnl_usd", 0.0)) for t in trades)
    avg_r = sum(float(t.get("net_r", 0.0)) for t in trades) / n
    pf = round(gp / gl, 2) if gl > 1e-9 else (99.0 if gp > 0 else 0.0)
    return {
        "trades": n,
        "wins": len(wins),
        "losses": n - len(wins),
        "win_rate_pct": round((len(wins) / n) * 100.0, 2),
        "net_pnl_usd": round(net, 2),
        "profit_factor": pf,
        "avg_r": round(avg_r, 3),
    }


def compute_v7_analytics(
    closed_trades: list,
    starting_capital: float = STARTING_CAPITAL,
) -> dict:
    """
    Computes all 23 required performance metrics + daily BTC price movement summary.
    """
    n = len(closed_trades)
    if n == 0:
        return {
            "total_trades": 0,
            "winning_trades": 0,
            "losing_trades": 0,
            "win_rate_pct": 0.0,
            "gross_profit_usd": 0.0,
            "gross_loss_usd": 0.0,
            "net_profit_usd": 0.0,
            "net_roi_pct": 0.0,
            "profit_factor": 0.0,
            "avg_r_per_trade": 0.0,
            "expectancy_usd": 0.0,
            "max_drawdown_pct": 0.0,
            "sharpe_ratio": 0.0,
            "sortino_ratio": 0.0,
            "max_consecutive_losses": 0,
            "avg_trades_per_day": 0.0,
            "avg_holding_minutes": 0.0,
            "fees_paid_usd": 0.0,
            "funding_paid_usd": 0.0,
            "slippage_cost_usd": 0.0,
            "long_vs_short": {"LONG": _subset_summary([]), "SHORT": _subset_summary([])},
            "weekday_vs_weekend": {"WEEKDAY": _subset_summary([]), "WEEKEND": _subset_summary([])},
            "strategy_contribution": {k: _subset_summary([]) for k in ("SMC_SCALP", "TRAP_SCALP", "FIB_SCALP")},
            "segment_breakdown": {},
            "daily_movement_stats": {
                "active_days": 0,
                "avg_gross_move_usdt_per_day": 0.0,
                "avg_net_move_usdt_per_day": 0.0,
                "days_meeting_500_usdt_kpi": 0,
            },
        }

    wins = [t for t in closed_trades if float(t.get("net_pnl_usd", 0.0)) > 0.0]
    losses = [t for t in closed_trades if float(t.get("net_pnl_usd", 0.0)) <= 0.0]

    gross_profit = sum(float(t["net_pnl_usd"]) for t in wins)
    gross_loss = sum(-float(t["net_pnl_usd"]) for t in losses)
    net_profit = gross_profit - gross_loss
    pf = (gross_profit / gross_loss) if gross_loss > 1e-9 else (99.0 if gross_profit > 0 else 0.0)
    avg_r = sum(float(t.get("net_r", 0.0)) for t in closed_trades) / n
    expectancy = net_profit / n

    fees_paid = sum(float(t.get("fees_usd", 0.0)) for t in closed_trades)
    funding_paid = sum(float(t.get("funding_usd", 0.0)) for t in closed_trades)
    slippage_cost = sum(float(t.get("slippage_usd", 0.0)) for t in closed_trades)
    avg_hold = sum(float(t.get("holding_min", 0.0)) for t in closed_trades) / n

    # Equity curve, Max Drawdown & Consecutive Losses
    eq = float(starting_capital)
    peak = eq
    max_dd = 0.0
    cur_ls = 0
    max_ls = 0
    daily_returns = {}
    daily_gross_mv = {}
    daily_net_mv = {}

    for t in closed_trades:
        pnl = float(t.get("net_pnl_usd", 0.0))
        prev_eq = max(eq, 1e-6)
        eq += pnl
        if eq > peak:
            peak = eq
        dd = (peak - eq) / max(peak, 1e-6)
        if dd > max_dd:
            max_dd = dd

        if pnl <= 0.0:
            cur_ls += 1
            if cur_ls > max_ls:
                max_ls = cur_ls
        else:
            cur_ls = 0

        day = t.get("utc_day") or "UNKNOWN"
        daily_returns[day] = daily_returns.get(day, 0.0) + (pnl / prev_eq)
        daily_gross_mv[day] = daily_gross_mv.get(day, 0.0) + float(t.get("gross_move_usdt", 0.0))
        daily_net_mv[day] = daily_net_mv.get(day, 0.0) + float(t.get("net_move_usdt", 0.0))

    # Active calendar span for trades/day
    ts_list = [float(t.get("closed_ts", 0.0)) for t in closed_trades if float(t.get("closed_ts", 0.0)) > 0]
    if len(ts_list) >= 2:
        span_days = max(1.0, (max(ts_list) - min(ts_list)) / 86_400.0)
    else:
        span_days = max(1.0, float(len(daily_returns)))
    avg_tpd = n / span_days

    # Annualized Sharpe & Sortino from daily returns
    rets = list(daily_returns.values())
    if len(rets) >= 2:
        mean_r = sum(rets) / len(rets)
        var_r = sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1)
        std_r = math.sqrt(max(var_r, 0.0))
        sharpe = (mean_r / std_r) * math.sqrt(365.0) if std_r > 1e-12 else 0.0

        downside = [min(0.0, r) ** 2 for r in rets]
        down_std = math.sqrt(sum(downside) / len(rets))
        sortino = (mean_r / down_std) * math.sqrt(365.0) if down_std > 1e-12 else 0.0
    else:
        sharpe, sortino = 0.0, 0.0

    # Breakdowns (Metrics 20, 21, 22, 23)
    long_short = {
        "LONG": _subset_summary([t for t in closed_trades if t.get("direction") == "LONG"]),
        "SHORT": _subset_summary([t for t in closed_trades if t.get("direction") == "SHORT"]),
    }
    wk_vs_we = {
        "WEEKDAY": _subset_summary([t for t in closed_trades if not t.get("is_weekend")]),
        "WEEKEND": _subset_summary([t for t in closed_trades if t.get("is_weekend")]),
    }
    strat_contrib = {
        s: _subset_summary([t for t in closed_trades if t.get("strategy") == s])
        for s in ("SMC_SCALP", "TRAP_SCALP", "FIB_SCALP")
    }
    segments = sorted(set(str(t.get("segment", "PAPER_LIVE")) for t in closed_trades))
    seg_breakdown = {
        seg: _subset_summary([t for t in closed_trades if str(t.get("segment", "PAPER_LIVE")) == seg])
        for seg in segments
    }

    active_days = max(1, len(daily_gross_mv))
    obj_lo = float(DAILY_MOVEMENT_OBJECTIVE_USDT[0])
    days_hit_kpi = sum(1 for v in daily_gross_mv.values() if v >= obj_lo)

    report = {
        "total_trades": n,
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "win_rate_pct": round((len(wins) / n) * 100.0, 2),
        "gross_profit_usd": round(gross_profit, 2),
        "gross_loss_usd": round(gross_loss, 2),
        "net_profit_usd": round(net_profit, 2),
        "net_roi_pct": round((net_profit / max(starting_capital, 1e-6)) * 100.0, 2),
        "profit_factor": round(pf, 2),
        "avg_r_per_trade": round(avg_r, 3),
        "expectancy_usd": round(expectancy, 2),
        "max_drawdown_pct": round(max_dd * 100.0, 2),
        "sharpe_ratio": round(sharpe, 2),
        "sortino_ratio": round(sortino, 2),
        "max_consecutive_losses": max_ls,
        "avg_trades_per_day": round(avg_tpd, 2),
        "avg_holding_minutes": round(avg_hold, 1),
        "fees_paid_usd": round(fees_paid, 2),
        "funding_paid_usd": round(funding_paid, 2),
        "slippage_cost_usd": round(slippage_cost, 2),
        "long_vs_short": long_short,
        "weekday_vs_weekend": wk_vs_we,
        "strategy_contribution": strat_contrib,
        "segment_breakdown": seg_breakdown,
        "daily_movement_stats": {
            "active_days": len(daily_gross_mv),
            "avg_gross_move_usdt_per_day": round(sum(daily_gross_mv.values()) / active_days, 2),
            "avg_net_move_usdt_per_day": round(sum(daily_net_mv.values()) / active_days, 2),
            "days_meeting_500_usdt_kpi": days_hit_kpi,
        },
    }
    return report


def compare_paper_vs_backtest(paper_metrics: dict, backtest_baseline: dict) -> dict:
    """Section 15 helper: compares live paper execution metrics against historical backtest assumptions."""
    if not backtest_baseline:
        return {"status": "NO_BACKTEST_BASELINE_PROVIDED"}
    report = {
        "win_rate_diff_pct": round(
            float(paper_metrics.get("win_rate_pct", 0.0)) - float(backtest_baseline.get("win_rate_pct", 0.0)), 2
        ),
        "pf_diff": round(
            float(paper_metrics.get("profit_factor", 0.0)) - float(backtest_baseline.get("profit_factor", 0.0)), 2
        ),
        "avg_r_diff": round(
            float(paper_metrics.get("avg_r_per_trade", 0.0)) - float(backtest_baseline.get("avg_r_per_trade", 0.0)), 3
        ),
        "paper_trades": int(paper_metrics.get("total_trades", 0)),
        "backtest_trades": int(backtest_baseline.get("total_trades", 0)),
    }
    return report
