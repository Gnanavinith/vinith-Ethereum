"""
Zero-Lookahead Backtester & Historical Candle Downloader for Phase 1 SMC Signal-Only Engine.
Replays the exact live pipeline (regime guard -> smc.py -> signal_engine lifecycle)
with conservative intra-bar SL/TP evaluation, fees, and slippage.

CLI Usage (run from Server/):
    python -m app.backtest --symbol ETHUSD --days 365
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from app.config import RiskConfig, StrategyConfig, config
from app.delta_client import DeltaClient, make_delta_client
from app.indicators import atr, ema
from app.regime import MarketRegime, detect_regime_series
from app.signal_engine import (
    advance_signal_lifecycle,
    build_signal_record,
    compute_leg_r,
    compute_partial_exit_r,
)
from app.strategies.smc import SmcSignal, SmcStrategy, _resample_1h_to_4h, is_in_trading_session

log = logging.getLogger("backtest")

_SERVER_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CACHE_DIR = _SERVER_DIR / "data" / "candles"
DEFAULT_RESULTS_PATH = _SERVER_DIR / "data" / "backtest_results.json"

_RESOLUTION_SECS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}


def fetch_historical_candles(
    client: DeltaClient,
    symbol: str = "ETHUSD",
    resolution: str = "15m",
    days: int = 365,
    cache_dir: Optional[Path] = None,
    force_refresh: bool = False,
) -> pd.DataFrame:
    """
    Fetch historical candles via DeltaClient using backward pagination (<= 1800 bars per request)
    and cache them as CSV under Server/data/candles/.
    """
    cache_root = Path(cache_dir or DEFAULT_CACHE_DIR)
    cache_root.mkdir(parents=True, exist_ok=True)
    cache_file = cache_root / f"{symbol}_{resolution}_{days}d.csv"

    if cache_file.exists() and not force_refresh:
        df_cached = pd.read_csv(cache_file)
        if not df_cached.empty and "time" in df_cached.columns:
            for col in ("open", "high", "low", "close", "volume"):
                if col in df_cached.columns:
                    df_cached[col] = df_cached[col].astype(float)
            df_cached["time"] = df_cached["time"].astype(int)
            log.info("Loaded %d cached %s %s candles from %s", len(df_cached), symbol, resolution, cache_file)
            return df_cached.sort_values("time").drop_duplicates("time").reset_index(drop=True)

    step_sec = _RESOLUTION_SECS.get(resolution, 900)
    end_ts = int(time.time())
    # Add 10 extra days for 1H/4H EMA/swing warmup
    target_start_ts = end_ts - (days + 10) * 86400
    chunk_bars = 1800
    chunk_span = chunk_bars * step_sec

    chunks: List[pd.DataFrame] = []
    cursor_end = end_ts
    empty_streak = 0

    while cursor_end > target_start_ts:
        cursor_start = max(target_start_ts, cursor_end - chunk_span)
        df_chunk = client.get_candles(
            symbol=symbol,
            resolution=resolution,
            start=cursor_start,
            end=cursor_end,
        )
        if df_chunk.empty:
            empty_streak += 1
            if empty_streak >= 2:
                break
        else:
            empty_streak = 0
            chunks.append(df_chunk)
            earliest = int(df_chunk["time"].min())
            if earliest <= target_start_ts:
                break
            cursor_end = earliest - step_sec
            continue

        cursor_end = cursor_start - step_sec

    if not chunks:
        return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume"])

    df_all = pd.concat(chunks, ignore_index=True)
    df_all["time"] = df_all["time"].astype(int)
    for col in ("open", "high", "low", "close", "volume"):
        if col in df_all.columns:
            df_all[col] = df_all[col].astype(float)

    df_all = df_all.sort_values("time").drop_duplicates("time").reset_index(drop=True)
    df_all.to_csv(cache_file, index=False)
    log.info("Fetched & cached %d %s %s candles to %s", len(df_all), symbol, resolution, cache_file)
    return df_all


def _bucket_stats(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute trade count, win rate, avg R, net R, and profit factor for a group of signals."""
    resolved = [s for s in rows if s.get("status") in ("TP1_HIT", "TP2_HIT", "SL_HIT")]
    expired = [s for s in rows if s.get("status") in ("EXPIRED", "INVALIDATED")]
    wins = [s for s in resolved if float(s.get("realized_r") or 0.0) > 0]
    losses = [s for s in resolved if float(s.get("realized_r") or 0.0) <= 0]

    r_vals = [float(s.get("realized_r") or 0.0) for s in resolved]
    net_r = sum(r_vals)
    avg_r = (net_r / len(resolved)) if resolved else 0.0
    gross_win_r = sum(r for r in r_vals if r > 0)
    gross_loss_r = abs(sum(r for r in r_vals if r <= 0))
    pf: Any = round(gross_win_r / gross_loss_r, 2) if gross_loss_r > 0 else ("inf" if gross_win_r > 0 else 0.0)
    win_rate = (len(wins) / len(resolved) * 100.0) if resolved else 0.0

    return {
        "signals": len(rows),
        "resolved": len(resolved),
        "expired_or_invalidated": len(expired),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(win_rate, 2),
        "avg_r": round(avg_r, 4),
        "net_r": round(net_r, 4),
        "profit_factor": pf,
    }


def _breakdown_by(signals: List[Dict[str, Any]], key_fn: Callable[[Dict[str, Any]], str]) -> Dict[str, Any]:
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for s in signals:
        grouped[key_fn(s)].append(s)
    return {k: _bucket_stats(v) for k, v in sorted(grouped.items())}


class Backtester:
    """
    Replays historical 15m & 1h candles through the exact Phase 1 SMC pipeline:
    detect_regime -> SmcStrategy.evaluate -> advance_signal_lifecycle.
    """

    def __init__(
        self,
        df_15m: pd.DataFrame,
        df_1h: Optional[pd.DataFrame] = None,
        initial_equity: float = 10000.0,
        taker_fee_pct: Optional[float] = None,
        maker_fee_pct: Optional[float] = None,
        slippage_pct: Optional[float] = None,
        strategy_cfg: Optional[StrategyConfig] = None,
        risk_cfg: Optional[RiskConfig] = None,
    ):
        self.df_15m = df_15m.copy().reset_index(drop=True)
        self.df_1h = df_1h.copy().reset_index(drop=True) if df_1h is not None else None
        self.initial_equity = initial_equity
        self.s_cfg = strategy_cfg or config.strategy
        self.r_cfg = risk_cfg or config.risk
        self.taker_fee_pct = self.r_cfg.taker_fee_pct if taker_fee_pct is None else taker_fee_pct
        self.maker_fee_pct = self.r_cfg.maker_fee_pct if maker_fee_pct is None else maker_fee_pct
        self.slippage_pct = self.r_cfg.slippage_pct if slippage_pct is None else slippage_pct
        self.smc_strategy = SmcStrategy(self.s_cfg, self.r_cfg)

    def run(self, eval_start_ts: Optional[int] = None) -> Dict[str, Any]:
        n = len(self.df_15m)
        if n < 60:
            return {"error": "Insufficient 15m candles (need >= 60)", "cycles_evaluated": 0, "total_trades": 0}

        bar_secs = 3600 if self.s_cfg.timeframe == "1h" else 900
        has_time = "time" in self.df_15m.columns
        times_15m = self.df_15m["time"].to_numpy(dtype=np.int64) if has_time else np.arange(n, dtype=np.int64) * bar_secs
        highs = self.df_15m["high"].to_numpy(dtype=float)
        lows = self.df_15m["low"].to_numpy(dtype=float)
        closes = self.df_15m["close"].to_numpy(dtype=float)

        # Pre-index HTF (1H & 4H) closed candle boundaries for O(log N) zero-lookahead slicing
        df_1h_sorted = None
        times_1h = None
        df_4h_sorted = None
        times_4h = None
        if self.df_1h is not None and not self.df_1h.empty:
            df_1h_sorted = self.df_1h.sort_values("time").reset_index(drop=True) if "time" in self.df_1h.columns else self.df_1h
            if "time" in df_1h_sorted.columns:
                times_1h = df_1h_sorted["time"].to_numpy(dtype=np.int64)
                if bar_secs == 3600:
                    # When evaluating 1H primary entries, resample df_1h to 4H as HTF
                    df_4h_sorted = _resample_1h_to_4h(df_1h_sorted)
                else:
                    df_4h_sorted = _resample_1h_to_4h(df_1h_sorted)
                if df_4h_sorted is not None and not df_4h_sorted.empty:
                    times_4h = df_4h_sorted["time"].to_numpy(dtype=np.int64)

        warmup = 100 if n > 150 else 50
        # Causal precomputation (each bar i depends strictly on bars <= i)
        regimes = detect_regime_series(self.df_15m)
        atr_series = atr(self.df_15m, 14).to_numpy(dtype=float)

        active_signal: Optional[Dict[str, Any]] = None
        cooldown_until_ts = 0
        all_signals: List[Dict[str, Any]] = []
        flat_reasons: Dict[str, int] = defaultdict(int)
        cycles_evaluated = 0

        for i in range(warmup, n):
            t_i = int(times_15m[i])
            if eval_start_ts is not None and t_i < eval_start_ts:
                continue
            cycles_evaluated += 1

            # 1. Advance existing PENDING_ENTRY / ACTIVE signal conservatively (no lookahead)
            if active_signal is not None:
                update, _ = advance_signal_lifecycle(
                    active=active_signal,
                    bar_high=float(highs[i]),
                    bar_low=float(lows[i]),
                    bar_close=float(closes[i]),
                    now_ts=t_i,
                    cooldown_bars=self.s_cfg.signal_cooldown_bars,
                    expiry_bars=self.s_cfg.signal_expiry_bars,
                    tp1_fraction=self.r_cfg.tp1_fraction,
                    taker_fee_pct=self.taker_fee_pct,
                    maker_fee_pct=self.maker_fee_pct,
                    slippage_pct=self.slippage_pct,
                    entry_order_type=self.s_cfg.entry_order_type,
                    limit_fill_ticks=self.s_cfg.limit_fill_ticks,
                    tick_size=self.s_cfg.tick_size,
                    bar_secs=bar_secs,
                )
                if active_signal["status"] in ("TP1_HIT", "TP2_HIT", "SL_HIT", "EXPIRED", "INVALIDATED"):
                    all_signals.append(dict(active_signal))
                    cooldown_until_ts = int(update.get("cooldown_until_ts", t_i))
                    active_signal = None
                continue

            # 2. Enforce post-signal cooldown
            if t_i < cooldown_until_ts:
                flat_reasons["Cooldown active"] += 1
                continue

            # 3. Causal regime guard
            regime = regimes[i]
            if regime in (MarketRegime.CHAOS, MarketRegime.UNKNOWN):
                flat_reasons[f"Regime: {regime.value}"] += 1
                continue

            if self.s_cfg.smc_allowed_regimes:
                allowed_regs = {r.strip().upper() for r in self.s_cfg.smc_allowed_regimes.split(",") if r.strip()}
                if regime.value.upper() not in allowed_regs:
                    flat_reasons[f"Regime filtered ({regime.value})"] += 1
                    continue

            # Fast session check over lookback window before running swing/HTF math
            if self.s_cfg.smc_session_filter and has_time:
                lb_start = max(2, i + 1 - self.s_cfg.smc_sweep_lookback)
                any_in_sess = is_in_trading_session(t_i, self.s_cfg)[0] or any(
                    is_in_trading_session(int(times_15m[j]), self.s_cfg)[0] for j in range(lb_start, i)
                )
                if not any_in_sess:
                    flat_reasons["Outside London/NY open session"] += 1
                    continue

            # 4. Slice strictly CLOSED HTF bars (bar_open + period <= current_bar_close)
            win_start = max(0, i - 249)
            window_15m = self.df_15m.iloc[win_start : i + 1]
            window_1h = df_1h_sorted
            window_4h = df_4h_sorted
            if bar_secs == 3600 and df_4h_sorted is not None and times_4h is not None and has_time:
                # Primary 1H bar closes at t_i + 3600 => 4H bar closed iff t_4h + 14400 <= t_i + 3600 => t_4h <= t_i - 10800
                idx_4h = int(np.searchsorted(times_4h, t_i - 10800, side="right"))
                window_4h = df_4h_sorted.iloc[max(0, idx_4h - 120) : idx_4h]
                window_1h = window_4h
            else:
                if df_1h_sorted is not None and times_1h is not None and has_time:
                    # 1H bar closed by t_i + 900 => t_1h <= t_i - 2700
                    idx_1h = int(np.searchsorted(times_1h, t_i - 2700, side="right"))
                    window_1h = df_1h_sorted.iloc[max(0, idx_1h - 200) : idx_1h]
                if df_4h_sorted is not None and times_4h is not None and has_time:
                    # 4H bar closed by t_i + 900 => t_4h <= t_i - 13500
                    idx_4h = int(np.searchsorted(times_4h, t_i - 13500, side="right"))
                    window_4h = df_4h_sorted.iloc[max(0, idx_4h - 100) : idx_4h]

            smc_sig = self.smc_strategy.evaluate(
                window_15m,
                window_1h,
                df_4h=window_4h,
                allow_pending_zone=True,
            )
            if smc_sig.action == "flat":
                r_key = smc_sig.reason.split("(")[0].strip() if smc_sig.reason else "Flat"
                flat_reasons[r_key] += 1
                continue

            # Step B: Stop-width & max cost-drag filter
            entry_p = float(smc_sig.entry_price or 0.0)
            sl_p = float(smc_sig.stop_loss or 0.0)
            stop_dist = abs(entry_p - sl_p)
            stop_pct = (stop_dist / entry_p) if entry_p > 0 else 0.0
            atr_i = float(atr_series[i]) if atr_series[i] > 0 else 1e-9

            if self.r_cfg.min_stop_pct > 0 and stop_pct < self.r_cfg.min_stop_pct:
                flat_reasons["Stop < MIN_STOP_PCT"] += 1
                continue
            if self.r_cfg.min_stop_atr > 0 and (stop_dist / atr_i) < self.r_cfg.min_stop_atr:
                flat_reasons["Stop < MIN_STOP_ATR"] += 1
                continue
            if self.r_cfg.max_cost_r > 0 and stop_dist > 0:
                is_lim = self.s_cfg.entry_order_type == "limit"
                rt_cost_pct = (self.maker_fee_pct + self.taker_fee_pct + self.slippage_pct) if is_lim else (2.0 * self.taker_fee_pct + 2.0 * self.slippage_pct)
                est_cost_r = (entry_p * rt_cost_pct) / stop_dist
                if est_cost_r > self.r_cfg.max_cost_r:
                    flat_reasons["Cost > MAX_COST_R"] += 1
                    continue

            active_signal = build_signal_record(
                smc_sig=smc_sig,
                symbol=self.s_cfg.symbol,
                timeframe=self.s_cfg.timeframe,
                now_ts=t_i,
                regime_name=regime.value,
            )
            active_signal["atr_at_created"] = round(atr_i, 4)

        # Build summary metrics & equity simulation
        resolved = [s for s in all_signals if s.get("status") in ("TP1_HIT", "TP2_HIT", "SL_HIT")]
        overall = _bucket_stats(all_signals)
        gross_net_r = sum(float(s.get("gross_r") or 0.0) for s in resolved)

        # Max drawdown in R and simulated equity curve (fixed risk_per_trade_pct per 1R)
        cum_r = 0.0
        peak_r = 0.0
        max_dd_r = 0.0
        eq = self.initial_equity
        peak_eq = eq
        max_dd_pct = 0.0
        ui_trades: List[Dict[str, Any]] = []

        for s in resolved:
            r_val = float(s.get("realized_r") or 0.0)
            cum_r += r_val
            if cum_r > peak_r:
                peak_r = cum_r
            max_dd_r = max(max_dd_r, peak_r - cum_r)

            risk_usd = eq * self.r_cfg.risk_per_trade_pct
            trade_pnl = risk_usd * r_val
            eq += trade_pnl
            if eq > peak_eq:
                peak_eq = eq
            if peak_eq > 0:
                max_dd_pct = max(max_dd_pct, (peak_eq - eq) / peak_eq * 100.0)

            ui_trades.append({
                "entry_time": s.get("entry_touched_ts") or s.get("created_ts"),
                "exit_time": s.get("closed_ts"),
                "side": str(s.get("direction", "")).lower(),
                "entry_price": s.get("entry_price"),
                "exit_price": s.get("closed_price"),
                "exit_reason": s.get("outcome"),
                "setup_type": s.get("setup_type"),
                "session": s.get("session"),
                "realized_r": r_val,
                "net_pnl": round(trade_pnl, 2),
                "return_pct": round(r_val * self.r_cfg.risk_per_trade_pct * 100.0, 3),
            })

        net_pnl = eq - self.initial_equity
        breakdowns = {
            "setup_type": _breakdown_by(all_signals, lambda s: str(s.get("setup_type") or "UNKNOWN")),
            "session": _breakdown_by(all_signals, lambda s: str(s.get("session") or "UNKNOWN")),
            "htf_bias": _breakdown_by(all_signals, lambda s: str(s.get("htf_bias") or "UNKNOWN")),
            "regime": _breakdown_by(all_signals, lambda s: str(s.get("regime") or "UNKNOWN")),
            "hour_of_day": _breakdown_by(
                all_signals,
                lambda s: datetime.fromtimestamp(int(s["created_ts"]), tz=timezone.utc).strftime("%H:00 UTC"),
            ),
        }

        resolved_r_vals = [float(s.get("realized_r") or 0.0) for s in resolved]
        exp_ci_low, exp_ci_high = bootstrap_expectancy_ci(resolved_r_vals)
        total_sigs = overall["signals"]
        fill_rate_pct = (len(resolved) / total_sigs * 100.0) if total_sigs > 0 else 0.0
        adv_sel_hits = sum(
            1
            for s in resolved
            if s.get("outcome") == "SL_HIT"
            and s.get("closed_ts") is not None
            and s.get("entry_touched_ts") is not None
            and (int(s["closed_ts"]) - int(s["entry_touched_ts"])) <= 2 * bar_secs
        )
        adverse_sel_pct = (adv_sel_hits / len(resolved) * 100.0) if resolved else 0.0

        return {
            "symbol": self.s_cfg.symbol,
            "timeframe": self.s_cfg.timeframe,
            "taker_fee_pct": self.taker_fee_pct,
            "maker_fee_pct": self.maker_fee_pct,
            "slippage_pct": self.slippage_pct,
            "cycles_evaluated": cycles_evaluated,
            "total_signals": total_sigs,
            "trades_taken": overall["resolved"],
            "total_trades": overall["resolved"],
            "wins": overall["wins"],
            "losses": overall["losses"],
            "expired_or_invalidated": overall["expired_or_invalidated"],
            "fill_rate_pct": round(fill_rate_pct, 2),
            "adverse_selection_hits": adv_sel_hits,
            "adverse_selection_pct": round(adverse_sel_pct, 2),
            "win_rate_pct": overall["win_rate_pct"],
            "avg_r": overall["avg_r"],
            "expectancy": overall["avg_r"],
            "expectancy_ci_95": [exp_ci_low, exp_ci_high],
            "profit_factor": overall["profit_factor"],
            "net_r": overall["net_r"],
            "gross_net_r": round(gross_net_r, 4),
            "max_drawdown_r": round(max_dd_r, 4),
            "initial_equity": self.initial_equity,
            "final_equity": round(eq, 2),
            "net_pnl": round(net_pnl, 2),
            "return_pct": round((net_pnl / self.initial_equity) * 100.0, 2) if self.initial_equity > 0 else 0.0,
            "max_drawdown_pct": round(max_dd_pct, 2),
            "breakdowns": breakdowns,
            "flat_reasons_count": dict(sorted(flat_reasons.items(), key=lambda kv: -kv[1])),
            "signals": all_signals,
            "trades": ui_trades,
        }


def _print_breakdown(title: str, data: Dict[str, Dict[str, Any]]):
    print(f"\n--- Breakdown by {title} ---")
    if not data:
        print("  (none)")
        return
    print(f"  {'Bucket':<18} {'Sigs':>5} {'Trades':>6} {'Wins':>5} {'WR%':>7} {'AvgR':>8} {'NetR':>9} {'PF':>7}")
    for key, stats in data.items():
        print(
            f"  {key:<18} {stats['signals']:>5} {stats['resolved']:>6} {stats['wins']:>5} "
            f"{stats['win_rate_pct']:>6.1f}% {stats['avg_r']:>+8.3f} {stats['net_r']:>+9.3f} {str(stats['profit_factor']):>7}"
        )


def print_backtest_report(res: Dict[str, Any]):
    print("=" * 72)
    print(f"SMC BACKTEST REPORT ({res.get('symbol')} · {res.get('timeframe')})")
    print(f"Fees: {res.get('taker_fee_pct', 0)*100:.2f}% taker/side | Slippage: {res.get('slippage_pct', 0)*100:.2f}%")
    print("=" * 72)
    print(f"Cycles Evaluated        : {res.get('cycles_evaluated')}")
    print(f"Total Signals           : {res.get('total_signals')}")
    print(f"Resolved Trades         : {res.get('total_trades')} ({res.get('wins')}W / {res.get('losses')}L)")
    print(f"Expired / Invalidated   : {res.get('expired_or_invalidated')}")
    print(f"Win Rate                : {res.get('win_rate_pct')}%")
    print(f"Avg R / Expectancy      : {res.get('expectancy'):+.4f} R")
    print(f"Profit Factor           : {res.get('profit_factor')}")
    print(f"Net R (After Costs)     : {res.get('net_r'):+.4f} R (Gross: {res.get('gross_net_r'):+.4f} R)")
    print(f"Max Drawdown (R)        : {res.get('max_drawdown_r'):.4f} R")

    bds = res.get("breakdowns", {})
    _print_breakdown("Setup Type", bds.get("setup_type", {}))
    _print_breakdown("Session", bds.get("session", {}))
    _print_breakdown("HTF Bias", bds.get("htf_bias", {}))
    _print_breakdown("Regime", bds.get("regime", {}))
    _print_breakdown("Hour of Day (UTC)", bds.get("hour_of_day", {}))
    print("=" * 72)


def _simulate_active_trade_fast(
    highs_list: List[float],
    lows_list: List[float],
    start_idx: int,
    direction: str,
    entry_price: float,
    sl: float,
    tp1: float,
    tp2: float,
    tp1_fraction: float,
    taker_fee_pct: float,
    maker_fee_pct: float,
    slippage_pct: float,
    entry_order_type: str = "market",
) -> Tuple[Optional[str], float, int]:
    """
    Fast exact mirror of `advance_signal_lifecycle` for an ACTIVE trade entering at
    `entry_price` on bar `start_idx` and evaluated strictly from `start_idx + 1` onward.
    Returns (outcome, net_r, exit_idx). Returns (None, 0.0, len - 1) if unresolved.
    """
    is_long = direction.upper() == "LONG"
    is_limit = entry_order_type.lower() == "limit"
    entry_fee = maker_fee_pct if is_limit else taker_fee_pct
    entry_slip = 0.0 if is_limit else slippage_pct
    tp_fee = maker_fee_pct if is_limit else taker_fee_pct
    tp_slip = 0.0 if is_limit else slippage_pct

    tp1_hit = False
    n = len(highs_list)
    for j in range(start_idx + 1, n):
        hi = highs_list[j]
        lo = lows_list[j]
        eff_sl = entry_price if tp1_hit else sl

        hit_sl = (lo <= eff_sl) if is_long else (hi >= eff_sl)
        if hit_sl:
            if tp1_hit:
                _, net_r = compute_partial_exit_r(
                    direction, entry_price, sl, tp1, entry_price,
                    tp1_fraction=tp1_fraction,
                    entry_fee_pct=entry_fee, tp1_exit_fee_pct=tp_fee, second_exit_fee_pct=taker_fee_pct,
                    entry_slippage_pct=entry_slip, tp1_slippage_pct=tp_slip, second_slippage_pct=slippage_pct,
                )
                return "TP1_HIT", round(net_r, 4), j
            _, net_r = compute_leg_r(
                direction, entry_price, sl, sl, fraction=1.0,
                entry_fee_pct=entry_fee, exit_fee_pct=taker_fee_pct,
                entry_slippage_pct=entry_slip, exit_slippage_pct=slippage_pct,
            )
            return "SL_HIT", round(net_r, 4), j

        hit_tp2 = (hi >= tp2) if is_long else (lo <= tp2)
        if hit_tp2:
            _, net_r = compute_partial_exit_r(
                direction, entry_price, sl, tp1, tp2,
                tp1_fraction=tp1_fraction,
                entry_fee_pct=entry_fee, tp1_exit_fee_pct=tp_fee, second_exit_fee_pct=tp_fee,
                entry_slippage_pct=entry_slip, tp1_slippage_pct=tp_slip, second_slippage_pct=tp_slip,
            )
            return "TP2_HIT", round(net_r, 4), j

        hit_tp1 = (hi >= tp1) if is_long else (lo <= tp1)
        if hit_tp1 and not tp1_hit:
            tp1_hit = True

    return None, 0.0, n - 1


def bootstrap_expectancy_ci(
    r_vals: List[float],
    n_boot: int = 2000,
    seed: int = 42,
) -> Tuple[float, float]:
    """Return 95% bootstrap confidence interval [p2.5, p97.5] for mean net R."""
    if len(r_vals) == 0:
        return 0.0, 0.0
    if len(r_vals) == 1:
        v = round(float(r_vals[0]), 4)
        return v, v
    arr = np.asarray(r_vals, dtype=float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(arr), size=(n_boot, len(arr)))
    boot_means = arr[idx].mean(axis=1)
    lo, hi = np.percentile(boot_means, [2.5, 97.5])
    return round(float(lo), 4), round(float(hi), 4)


def compute_cost_diagnostics(
    signals: List[Dict[str, Any]],
    taker_fee_pct: float = 0.0005,
    maker_fee_pct: float = 0.0002,
    slippage_pct: float = 0.0002,
) -> Dict[str, Any]:
    """Compute stop distance (% and ATR) and round-trip cost-in-R distributions for all signals."""
    stop_pcts: List[float] = []
    stop_atrs: List[float] = []
    mkt_costs: List[float] = []
    lim_sl_costs: List[float] = []
    lim_tp_costs: List[float] = []

    rt_mkt = 2.0 * taker_fee_pct + 2.0 * slippage_pct
    rt_lim_sl = maker_fee_pct + taker_fee_pct + slippage_pct
    rt_lim_tp = 2.0 * maker_fee_pct

    for s in signals:
        ep = float(s.get("entry_price") or 0.0)
        sl = float(s.get("stop_loss") or 0.0)
        atr_c = float(s.get("atr_at_created") or 0.0)
        sd = abs(ep - sl)
        if ep <= 0 or sd <= 0:
            continue
        sp = sd / ep
        stop_pcts.append(sp * 100.0)
        if atr_c > 0:
            stop_atrs.append(sd / atr_c)
        mkt_costs.append(rt_mkt / sp)
        lim_sl_costs.append(rt_lim_sl / sp)
        lim_tp_costs.append(rt_lim_tp / sp)

    def _stats(vals: List[float]) -> Dict[str, float]:
        if not vals:
            return {"min": 0.0, "p10": 0.0, "p25": 0.0, "median": 0.0, "mean": 0.0, "p75": 0.0, "p90": 0.0, "max": 0.0}
        a = np.asarray(vals, dtype=float)
        return {
            "min": round(float(np.min(a)), 4),
            "p10": round(float(np.percentile(a, 10)), 4),
            "p25": round(float(np.percentile(a, 25)), 4),
            "median": round(float(np.median(a)), 4),
            "mean": round(float(np.mean(a)), 4),
            "p75": round(float(np.percentile(a, 75)), 4),
            "p90": round(float(np.percentile(a, 90)), 4),
            "max": round(float(np.max(a)), 4),
        }

    def _shares(vals: List[float]) -> Dict[str, float]:
        if not vals:
            return {"gt_0_15R_pct": 0.0, "gt_0_25R_pct": 0.0, "gt_0_40R_pct": 0.0}
        a = np.asarray(vals, dtype=float)
        return {
            "gt_0_15R_pct": round(float(np.mean(a > 0.15) * 100.0), 2),
            "gt_0_25R_pct": round(float(np.mean(a > 0.25) * 100.0), 2),
            "gt_0_40R_pct": round(float(np.mean(a > 0.40) * 100.0), 2),
        }

    return {
        "n_signals": len(stop_pcts),
        "taker_fee_pct": taker_fee_pct,
        "maker_fee_pct": maker_fee_pct,
        "slippage_pct": slippage_pct,
        "stop_pct": _stats(stop_pcts),
        "stop_atr": _stats(stop_atrs),
        "market_rt_cost_r": {**_stats(mkt_costs), **_shares(mkt_costs)},
        "limit_sl_rt_cost_r": {**_stats(lim_sl_costs), **_shares(lim_sl_costs)},
        "limit_tp_rt_cost_r": {**_stats(lim_tp_costs), **_shares(lim_tp_costs)},
    }


def _summarize_r_series(r_vals: List[float]) -> Dict[str, Any]:
    n = len(r_vals)
    if n == 0:
        return {
            "trades": 0, "wins": 0, "win_rate_pct": 0.0, "net_r": 0.0,
            "expectancy": 0.0, "expectancy_ci_95": [0.0, 0.0],
            "profit_factor": 0.0, "max_drawdown_r": 0.0,
        }
    wins = sum(1 for r in r_vals if r > 0)
    net_r = sum(r_vals)
    gw = sum(r for r in r_vals if r > 0)
    gl = abs(sum(r for r in r_vals if r <= 0))
    pf: Any = round(gw / gl, 2) if gl > 0 else ("inf" if gw > 0 else 0.0)
    cum = peak = max_dd = 0.0
    for r in r_vals:
        cum += r
        if cum > peak:
            peak = cum
        max_dd = max(max_dd, peak - cum)
    ci_lo, ci_hi = bootstrap_expectancy_ci(r_vals)
    return {
        "trades": n,
        "wins": wins,
        "win_rate_pct": round(wins / n * 100.0, 2),
        "net_r": round(net_r, 4),
        "expectancy": round(net_r / n, 4),
        "expectancy_ci_95": [ci_lo, ci_hi],
        "profit_factor": pf,
        "max_drawdown_r": round(max_dd, 4),
    }


def run_naive_baseline(
    df_15m: pd.DataFrame,
    strategy_cfg: StrategyConfig,
    risk_cfg: RiskConfig,
    mode: str = "always_long",
    stop_atr_mult: float = 1.5,
    taker_fee_pct: Optional[float] = None,
    maker_fee_pct: Optional[float] = None,
    slippage_pct: Optional[float] = None,
    eval_start_ts: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Run a causal naive baseline ('always_long' or 'ema_9_21') with identical session guard,
    regime guard, cooldown, ATR stop width, 2R/3R TP1/TP2, fees, slippage, and lifecycle rules.
    """
    n = len(df_15m)
    warmup = 100 if n > 150 else 50
    times = df_15m["time"].to_numpy(dtype=np.int64)
    highs = df_15m["high"].to_numpy(dtype=float)
    lows = df_15m["low"].to_numpy(dtype=float)
    closes = df_15m["close"].to_numpy(dtype=float)

    regimes = detect_regime_series(df_15m)
    atr_vals = atr(df_15m, 14).to_numpy(dtype=float)
    ema9_vals = ema(df_15m["close"], 9).to_numpy(dtype=float)
    ema21_vals = ema(df_15m["close"], 21).to_numpy(dtype=float)

    tfee = risk_cfg.taker_fee_pct if taker_fee_pct is None else taker_fee_pct
    mfee = risk_cfg.maker_fee_pct if maker_fee_pct is None else maker_fee_pct
    slip = risk_cfg.slippage_pct if slippage_pct is None else slippage_pct
    bar_secs = 3600 if strategy_cfg.timeframe == "1h" else 900

    active_sig: Optional[Dict[str, Any]] = None
    cooldown_until_ts = 0
    resolved_r: List[float] = []

    for i in range(warmup, n):
        t_i = int(times[i])
        if eval_start_ts is not None and t_i < eval_start_ts:
            continue

        if active_sig is not None:
            upd, _ = advance_signal_lifecycle(
                active=active_sig,
                bar_high=float(highs[i]),
                bar_low=float(lows[i]),
                bar_close=float(closes[i]),
                now_ts=t_i,
                cooldown_bars=strategy_cfg.signal_cooldown_bars,
                expiry_bars=strategy_cfg.signal_expiry_bars,
                tp1_fraction=risk_cfg.tp1_fraction,
                taker_fee_pct=tfee,
                maker_fee_pct=mfee,
                slippage_pct=slip,
                entry_order_type=strategy_cfg.entry_order_type,
                limit_fill_ticks=strategy_cfg.limit_fill_ticks,
                tick_size=strategy_cfg.tick_size,
                bar_secs=bar_secs,
            )
            if active_sig["status"] in ("TP1_HIT", "TP2_HIT", "SL_HIT", "EXPIRED", "INVALIDATED"):
                if active_sig["status"] in ("TP1_HIT", "TP2_HIT", "SL_HIT"):
                    resolved_r.append(float(active_sig.get("realized_r") or 0.0))
                cooldown_until_ts = int(upd.get("cooldown_until_ts", t_i))
                active_sig = None
            continue

        if t_i < cooldown_until_ts:
            continue
        if regimes[i] in (MarketRegime.CHAOS, MarketRegime.UNKNOWN):
            continue
        if strategy_cfg.smc_session_filter and not is_in_trading_session(t_i, strategy_cfg)[0]:
            continue

        atr_i = float(atr_vals[i])
        entry_p = float(closes[i])
        if atr_i <= 0 or entry_p <= 0:
            continue

        if mode == "always_long":
            direction = "long"
        elif mode == "ema_9_21":
            e9, e21 = float(ema9_vals[i]), float(ema21_vals[i])
            if e9 > e21:
                direction = "long"
            elif e9 < e21:
                direction = "short"
            else:
                continue
        else:
            raise ValueError(f"Unknown baseline mode: {mode}")

        stop_dist = max(stop_atr_mult * atr_i, entry_p * 0.0005)
        if risk_cfg.min_stop_pct > 0 and (stop_dist / entry_p) < risk_cfg.min_stop_pct:
            continue
        if risk_cfg.max_cost_r > 0:
            is_lim = strategy_cfg.entry_order_type == "limit"
            rt_cost_pct = (mfee + tfee + slip) if is_lim else (2.0 * tfee + 2.0 * slip)
            if (entry_p * rt_cost_pct) / stop_dist > risk_cfg.max_cost_r:
                continue

        is_long = direction == "long"
        sl_p = (entry_p - stop_dist) if is_long else (entry_p + stop_dist)
        tp1_p = (entry_p + risk_cfg.min_rr_ratio * stop_dist) if is_long else (entry_p - risk_cfg.min_rr_ratio * stop_dist)
        tp2_p = (entry_p + risk_cfg.preferred_rr_ratio * stop_dist) if is_long else (entry_p - risk_cfg.preferred_rr_ratio * stop_dist)

        sig = SmcSignal(
            action=direction,
            score=0.5,
            htf_bias="BULLISH" if is_long else "BEARISH",
            setup_type=mode.upper(),
            entry_price=entry_p,
            entry_zone=[entry_p, entry_p],
            entry_touched=True,
            stop_loss=sl_p,
            take_profit=tp1_p,
            tp2=tp2_p,
            rr_ratio=risk_cfg.min_rr_ratio,
            rr_tp2=risk_cfg.preferred_rr_ratio,
            session=is_in_trading_session(t_i, strategy_cfg)[1],
            reason=f"Baseline {mode}",
        )
        active_sig = build_signal_record(sig, strategy_cfg.symbol, strategy_cfg.timeframe, t_i, regimes[i].value)

    summary = _summarize_r_series(resolved_r)
    summary["mode"] = mode
    return summary


def run_placebo_permutation(
    df_15m: pd.DataFrame,
    real_res: Dict[str, Any],
    strategy_cfg: StrategyConfig,
    risk_cfg: RiskConfig,
    num_runs: int = 1000,
    seed: int = 42,
    taker_fee_pct: Optional[float] = None,
    maker_fee_pct: Optional[float] = None,
    slippage_pct: Optional[float] = None,
    eval_start_ts: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Monte-Carlo / permutation placebo test preserving trade count N, session distribution,
    ATR-normalized stop distance, and TP1/TP2 RRs, while randomizing entry times and directions.
    """
    resolved = [
        s for s in (real_res.get("signals") or [])
        if s.get("status") in ("TP1_HIT", "TP2_HIT", "SL_HIT") and s.get("realized_r") is not None
    ]
    n_trades = len(resolved)
    if n_trades == 0:
        return {"error": "No resolved real trades to permute", "num_runs": 0, "n_trades": 0}

    n = len(df_15m)
    warmup = 100 if n > 150 else 50
    times = df_15m["time"].to_numpy(dtype=np.int64)
    highs_list = df_15m["high"].to_numpy(dtype=float).tolist()
    lows_list = df_15m["low"].to_numpy(dtype=float).tolist()
    closes_list = df_15m["close"].to_numpy(dtype=float).tolist()
    atr_list = atr(df_15m, 14).to_numpy(dtype=float).tolist()
    regimes = detect_regime_series(df_15m)

    # Extract each resolved real trade's (session, stop_atr_mult, rr1, rr2)
    profiles: List[Tuple[str, float, float, float]] = []
    stop_atrs: List[float] = []
    ts_to_atr = {int(times[i]): float(atr_list[i]) for i in range(n)}
    for s in resolved:
        entry_p = float(s.get("entry_price") or 0.0)
        sl_p = float(s.get("stop_loss") or 0.0)
        stop_dist = abs(entry_p - sl_p)
        atr_c = float(s.get("atr_at_created") or ts_to_atr.get(int(s.get("created_ts") or 0), 0.0) or 1e-9)
        stop_atr = max(0.1, stop_dist / max(atr_c, 1e-9))
        stop_atrs.append(stop_atr)
        rr1 = float(s.get("rr_ratio") or risk_cfg.min_rr_ratio)
        rr2 = float(s.get("rr_tp2") or max(rr1, risk_cfg.preferred_rr_ratio))
        sess = str(s.get("session") or "ALL")
        profiles.append((sess, stop_atr, rr1, rr2))

    median_stop_atr = float(np.median(stop_atrs)) if stop_atrs else 1.5

    # Candidate valid entry indices per session (leave tail margin so trades can resolve)
    session_pools: Dict[str, List[int]] = {"LONDON": [], "NEW_YORK": [], "ALL": []}
    for i in range(warmup, max(warmup, n - 4)):
        t_i = int(times[i])
        if eval_start_ts is not None and t_i < eval_start_ts:
            continue
        if regimes[i] in (MarketRegime.CHAOS, MarketRegime.UNKNOWN):
            continue
        if atr_list[i] <= 0 or closes_list[i] <= 0:
            continue
        in_sess, sess_name = is_in_trading_session(t_i, strategy_cfg)
        if not strategy_cfg.smc_session_filter or in_sess:
            session_pools["ALL"].append(i)
            if sess_name in session_pools:
                session_pools[sess_name].append(i)

    tfee = risk_cfg.taker_fee_pct if taker_fee_pct is None else taker_fee_pct
    mfee = risk_cfg.maker_fee_pct if maker_fee_pct is None else maker_fee_pct
    slip = risk_cfg.slippage_pct if slippage_pct is None else slippage_pct
    cooldown = max(1, strategy_cfg.signal_cooldown_bars)
    tp1_frac = risk_cfg.tp1_fraction
    entry_mode = strategy_cfg.entry_order_type

    rng = np.random.default_rng(seed)
    net_rs = np.zeros(num_runs, dtype=float)
    exps = np.zeros(num_runs, dtype=float)

    for r_idx in range(num_runs):
        perm = rng.permutation(n_trades)
        dirs = rng.integers(0, 2, size=n_trades)  # 1 = LONG, 0 = SHORT
        busy = bytearray(n)
        run_r_sum = 0.0

        for step, prof_idx in enumerate(perm):
            sess, stop_atr, rr1, rr2 = profiles[int(prof_idx)]
            pool = session_pools.get(sess) or session_pools["ALL"]
            pool_len = len(pool)
            direction = "LONG" if int(dirs[step]) == 1 else "SHORT"
            is_long = direction == "LONG"

            chosen_r: Optional[float] = None
            chosen_span: Tuple[int, int] = (0, 0)

            for attempt in range(30):
                cand_idx = pool[int(rng.integers(0, pool_len))]
                if attempt < 25 and busy[cand_idx]:
                    continue
                entry_p = closes_list[cand_idx]
                stop_dist = max(stop_atr * atr_list[cand_idx], entry_p * 0.0005)
                if is_long:
                    sl_p = entry_p - stop_dist
                    tp1_p = entry_p + rr1 * stop_dist
                    tp2_p = entry_p + rr2 * stop_dist
                else:
                    sl_p = entry_p + stop_dist
                    tp1_p = entry_p - rr1 * stop_dist
                    tp2_p = entry_p - rr2 * stop_dist

                outcome, net_r, exit_idx = _simulate_active_trade_fast(
                    highs_list, lows_list, cand_idx, direction,
                    entry_p, sl_p, tp1_p, tp2_p,
                    tp1_frac, tfee, mfee, slip, entry_mode,
                )
                if outcome is None:
                    continue
                end_busy = min(n, exit_idx + 1 + cooldown)
                if attempt < 25 and any(busy[cand_idx:end_busy]):
                    continue
                chosen_r = net_r
                chosen_span = (cand_idx, end_busy)
                break

            if chosen_r is None:
                # Deterministic resolved fallback if all 30 random picks hit tail or overlap
                for cand_idx in pool:
                    entry_p = closes_list[cand_idx]
                    stop_dist = max(stop_atr * atr_list[cand_idx], entry_p * 0.0005)
                    sl_p = (entry_p - stop_dist) if is_long else (entry_p + stop_dist)
                    tp1_p = (entry_p + rr1 * stop_dist) if is_long else (entry_p - rr1 * stop_dist)
                    tp2_p = (entry_p + rr2 * stop_dist) if is_long else (entry_p - rr2 * stop_dist)
                    outcome, net_r, exit_idx = _simulate_active_trade_fast(
                        highs_list, lows_list, cand_idx, direction,
                        entry_p, sl_p, tp1_p, tp2_p,
                        tp1_frac, tfee, mfee, slip, entry_mode,
                    )
                    if outcome is not None:
                        chosen_r = net_r
                        chosen_span = (cand_idx, min(n, exit_idx + 1 + cooldown))
                        break

            if chosen_r is not None:
                run_r_sum += chosen_r
                b0, b1 = chosen_span
                busy[b0:b1] = b"\x01" * (b1 - b0)

        net_rs[r_idx] = run_r_sum
        exps[r_idx] = run_r_sum / n_trades

    real_net_r = float(real_res.get("net_r") or 0.0)
    real_exp = float(real_res.get("expectancy") or 0.0)
    p_val_net = float(np.mean(net_rs >= real_net_r))
    p_val_exp = float(np.mean(exps >= real_exp))

    def _dist_stats(arr: np.ndarray) -> Dict[str, float]:
        return {
            "mean": round(float(np.mean(arr)), 4),
            "std": round(float(np.std(arr)), 4),
            "min": round(float(np.min(arr)), 4),
            "p5": round(float(np.percentile(arr, 5)), 4),
            "p25": round(float(np.percentile(arr, 25)), 4),
            "median": round(float(np.median(arr)), 4),
            "p75": round(float(np.percentile(arr, 75)), 4),
            "p95": round(float(np.percentile(arr, 95)), 4),
            "max": round(float(np.max(arr)), 4),
        }

    return {
        "num_runs": num_runs,
        "n_trades": n_trades,
        "median_stop_atr": round(median_stop_atr, 3),
        "real_net_r": round(real_net_r, 4),
        "real_expectancy": round(real_exp, 4),
        "net_r_dist": _dist_stats(net_rs),
        "expectancy_dist": _dist_stats(exps),
        "p_value_net_r": round(p_val_net, 4),
        "p_value_expectancy": round(p_val_exp, 4),
        "beats_random_p05": bool(p_val_exp < 0.05),
    }


def run_placebo_suite(
    df_15m: pd.DataFrame,
    df_1h: pd.DataFrame,
    strategy_cfg: StrategyConfig,
    risk_cfg: RiskConfig,
    num_runs: int = 1000,
    seed: int = 42,
    taker_fee_pct: Optional[float] = None,
    maker_fee_pct: Optional[float] = None,
    slippage_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """Run real SMC, naive baselines (always-long, EMA 9/21), and placebo permutation on Train and Held-Out Test."""
    t_min, t_max = int(df_15m["time"].min()), int(df_15m["time"].max())
    split_ts = int(t_min + (t_max - t_min) * (8.0 / 12.0))

    df15_train = df_15m[df_15m["time"] < split_ts].reset_index(drop=True)
    df1h_train = df_1h[df_1h["time"] < split_ts].reset_index(drop=True)
    n_train = len(df15_train)
    df15_test = df_15m.iloc[max(0, n_train - 250) :].reset_index(drop=True)

    splits_out: Dict[str, Any] = {}
    train_median_atr = 1.5

    for label, d15, d1h, eval_ts in (
        ("train", df15_train, df1h_train, None),
        ("test", df15_test, df_1h, split_ts),
    ):
        real_res = Backtester(
            d15, d1h,
            taker_fee_pct=taker_fee_pct,
            maker_fee_pct=maker_fee_pct,
            slippage_pct=slippage_pct,
            strategy_cfg=strategy_cfg,
            risk_cfg=risk_cfg,
        ).run(eval_start_ts=eval_ts)

        placebo_res = run_placebo_permutation(
            d15, real_res, strategy_cfg, risk_cfg,
            num_runs=num_runs, seed=seed + (0 if label == "train" else 10000),
            taker_fee_pct=taker_fee_pct, maker_fee_pct=maker_fee_pct, slippage_pct=slippage_pct,
            eval_start_ts=eval_ts,
        )
        if label == "train" and placebo_res.get("median_stop_atr"):
            train_median_atr = float(placebo_res["median_stop_atr"])

        always_long = run_naive_baseline(
            d15, strategy_cfg, risk_cfg, mode="always_long", stop_atr_mult=train_median_atr,
            taker_fee_pct=taker_fee_pct, maker_fee_pct=maker_fee_pct, slippage_pct=slippage_pct,
            eval_start_ts=eval_ts,
        )
        ema_trend = run_naive_baseline(
            d15, strategy_cfg, risk_cfg, mode="ema_9_21", stop_atr_mult=train_median_atr,
            taker_fee_pct=taker_fee_pct, maker_fee_pct=maker_fee_pct, slippage_pct=slippage_pct,
            eval_start_ts=eval_ts,
        )
        splits_out[label] = {
            "real_smc": {
                "signals": real_res.get("total_signals", 0),
                "trades": real_res.get("total_trades", 0),
                "skipped": real_res.get("expired_or_invalidated", 0),
                "fill_rate_pct": real_res.get("fill_rate_pct", 0.0),
                "adverse_selection_hits": real_res.get("adverse_selection_hits", 0),
                "adverse_selection_pct": real_res.get("adverse_selection_pct", 0.0),
                "wins": real_res.get("wins", 0),
                "win_rate_pct": real_res.get("win_rate_pct", 0.0),
                "net_r": real_res.get("net_r", 0.0),
                "expectancy": real_res.get("expectancy", 0.0),
                "expectancy_ci_95": real_res.get("expectancy_ci_95", [0.0, 0.0]),
                "profit_factor": real_res.get("profit_factor", 0.0),
                "max_drawdown_r": real_res.get("max_drawdown_r", 0.0),
            },
            "always_long": always_long,
            "ema_9_21": ema_trend,
            "placebo": placebo_res,
        }

    return {
        "timeframe": strategy_cfg.timeframe,
        "train_start_utc": datetime.fromtimestamp(t_min, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "split_utc": datetime.fromtimestamp(split_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "test_end_utc": datetime.fromtimestamp(t_max, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "entry_order_type": strategy_cfg.entry_order_type,
        "limit_fill_ticks": strategy_cfg.limit_fill_ticks,
        "max_cost_r": risk_cfg.max_cost_r,
        "min_stop_pct": risk_cfg.min_stop_pct,
        "splits": splits_out,
    }


def print_placebo_report(suite: Dict[str, Any]) -> None:
    print("=" * 108)
    print(
        f"PLACEBO / PERMUTATION & NAIVE BASELINE REPORT (tf={suite.get('timeframe', '15m')}, "
        f"entry={suite['entry_order_type']}, limit_ticks={suite.get('limit_fill_ticks', 1)}, "
        f"max_cost_r={suite['max_cost_r']}, min_stop_pct={suite.get('min_stop_pct', 0.0)*100:.2f}%)"
    )
    print(f"Train: {suite['train_start_utc']} -> {suite['split_utc']} | Held-Out Test: {suite['split_utc']} -> {suite['test_end_utc']}")
    print("=" * 108)
    for sp_key, sp_title in (("train", "TRAIN PERIOD (First 8 Months)"), ("test", "HELD-OUT TEST PERIOD (Last 4 Months)")):
        sp = suite["splits"][sp_key]
        pl = sp["placebo"]
        real = sp["real_smc"]
        print(f"\n>>> {sp_title} (Placebo N={pl.get('n_trades')} trades x {pl.get('num_runs')} runs) <<<")
        print(
            f"  SMC Signals: {real['signals']} | Filled/Resolved: {real['trades']} | Skipped: {real['skipped']} | "
            f"Fill Rate: {real['fill_rate_pct']:.1f}% | Adverse Sel (SL <=2 bars): {real['adverse_selection_hits']}/{real['trades']} ({real['adverse_selection_pct']:.1f}%)"
        )
        print(f"  {'Strategy / Baseline':<24} {'Trd':>4} {'WR%':>7} {'Net R':>9} {'Expectancy':>11} {'95% Boot CI':>19} {'PF':>6} {'MaxDD R':>8}")
        print("  " + "-" * 96)
        for label, row in (("Real SMC Strategy", real), ("Naive: Always-Long", sp["always_long"]), ("Naive: EMA 9/21 Trend", sp["ema_9_21"])):
            ci = row.get("expectancy_ci_95") or [0.0, 0.0]
            ci_str = f"[{ci[0]:+.3f}, {ci[1]:+.3f}]"
            print(
                f"  {label:<24} {row['trades']:>4} {row['win_rate_pct']:>6.1f}% "
                f"{row['net_r']:>+9.3f} {row['expectancy']:>+11.4f} {ci_str:>19} {str(row['profit_factor']):>6} {row['max_drawdown_r']:>8.2f}"
            )
        if pl.get("num_runs", 0) > 0:
            nr = pl["net_r_dist"]
            ex = pl["expectancy_dist"]
            print(
                f"  Random Net R dist      : mean={nr['mean']:+.2f}R (sd={nr['std']:.2f}) | "
                f"[p5={nr['p5']:+.2f}, p25={nr['p25']:+.2f}, med={nr['median']:+.2f}, p75={nr['p75']:+.2f}, p95={nr['p95']:+.2f}] "
                f"| min={nr['min']:+.2f}, max={nr['max']:+.2f}"
            )
            print(
                f"  Random Expectancy dist : mean={ex['mean']:+.4f}R (sd={ex['std']:.4f}) | "
                f"[p5={ex['p5']:+.4f}, p25={ex['p25']:+.4f}, med={ex['median']:+.4f}, p75={ex['p75']:+.4f}, p95={ex['p95']:+.4f}]"
            )
            verdict = "BEATS RANDOM at p < 0.05" if pl["beats_random_p05"] else "DOES NOT beat random at p < 0.05"
            print(f"  Empirical p-value      : p = {pl['p_value_expectancy']:.4f} ({verdict})")
        else:
            print(f"  Placebo skipped: {pl.get('error', '0 resolved trades')}")
    print("=" * 108)


def print_cost_diagnostics(diag: Dict[str, Any], label: str = "ALL SIGNALS") -> None:
    print("=" * 88)
    print(
        f"COST & STOP-WIDTH DIAGNOSTICS ({label} | N={diag['n_signals']} signals | "
        f"taker={diag['taker_fee_pct']*100:.2f}%/side, maker={diag['maker_fee_pct']*100:.2f}%/side, slip={diag['slippage_pct']*100:.2f}%/fill)"
    )
    print("=" * 88)
    for title, key in (
        ("Stop Distance (% of entry)", "stop_pct"),
        ("Stop Distance (ATR mult)", "stop_atr"),
        ("Market RT Cost (R)", "market_rt_cost_r"),
        ("Limit+SL RT Cost (R)", "limit_sl_rt_cost_r"),
        ("Limit+TP RT Cost (R)", "limit_tp_rt_cost_r"),
    ):
        d = diag[key]
        line = (
            f"  {title:<26}: mean={d['mean']:.4f} | med={d['median']:.4f} | "
            f"p10={d['p10']:.4f} p25={d['p25']:.4f} p75={d['p75']:.4f} p90={d['p90']:.4f} "
            f"(min={d['min']:.4f}, max={d['max']:.4f})"
        )
        print(line)
        if "gt_0_15R_pct" in d:
            print(
                f"    -> Share exceeding threshold: >0.15R: {d['gt_0_15R_pct']:.1f}% | "
                f">0.25R: {d['gt_0_25R_pct']:.1f}% | >0.40R: {d['gt_0_40R_pct']:.1f}%"
            )
    print("=" * 88)


def run_cli(argv: Optional[List[str]] = None) -> Dict[str, Any]:
    parser = argparse.ArgumentParser(description="Run zero-lookahead SMC signal backtest on Delta Exchange candles.")
    parser.add_argument("--symbol", default=config.strategy.symbol, help="Symbol (default: ETHUSD)")
    parser.add_argument("--timeframe", default=config.strategy.timeframe, choices=["15m", "1h"], help="Primary entry timeframe (15m or 1h)")
    parser.add_argument("--days", type=int, default=365, help="Lookback days (default: 365)")
    parser.add_argument("--fee", type=float, default=config.risk.taker_fee_pct, help="Taker fee per side")
    parser.add_argument("--slippage", type=float, default=config.risk.slippage_pct, help="Slippage per fill")
    parser.add_argument("--entry", default=None, help="Override entry_order_type (market/limit)")
    parser.add_argument("--limit-ticks", type=int, default=None, help="Override LIMIT_FILL_TICKS")
    parser.add_argument("--max-cost-r", type=float, default=None, help="Override max_cost_r cap")
    parser.add_argument("--min-stop-pct", type=float, default=None, help="Override min_stop_pct (fraction, e.g. 0.004)")
    parser.add_argument("--cost-diagnostics", action="store_true", help="Print stop-width & round-trip cost diagnostics")
    parser.add_argument("--placebo", type=int, default=0, help="Run N placebo/permutation runs on train & held-out test")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for placebo test")
    parser.add_argument("--refresh", action="store_true", help="Force re-fetch candles from Delta API")
    parser.add_argument("--output", default=str(DEFAULT_RESULTS_PATH), help="Output JSON path")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = make_delta_client(config.delta)

    df_15m = fetch_historical_candles(client, symbol=args.symbol, resolution="15m", days=args.days, force_refresh=args.refresh)
    df_1h = fetch_historical_candles(client, symbol=args.symbol, resolution="1h", days=args.days, force_refresh=args.refresh)

    s_cfg = replace(
        config.strategy,
        symbol=args.symbol,
        timeframe=args.timeframe,
        entry_order_type=(args.entry or config.strategy.entry_order_type),
        limit_fill_ticks=(config.strategy.limit_fill_ticks if args.limit_ticks is None else args.limit_ticks),
    )
    r_cfg = replace(
        config.risk,
        max_cost_r=(config.risk.max_cost_r if args.max_cost_r is None else float(args.max_cost_r)),
        min_stop_pct=(config.risk.min_stop_pct if args.min_stop_pct is None else float(args.min_stop_pct)),
    )

    df_primary = df_1h if args.timeframe == "1h" else df_15m
    df_htf = df_1h

    if args.cost_diagnostics:
        bt = Backtester(
            df_15m=df_primary, df_1h=df_htf,
            taker_fee_pct=args.fee, slippage_pct=args.slippage,
            strategy_cfg=s_cfg, risk_cfg=r_cfg,
        )
        res = bt.run()
        diag = compute_cost_diagnostics(
            res.get("signals") or [],
            taker_fee_pct=args.fee,
            maker_fee_pct=r_cfg.maker_fee_pct,
            slippage_pct=args.slippage,
        )
        print_cost_diagnostics(diag, label=f"{args.symbol} {args.timeframe} 365d")
        return diag

    if args.placebo > 0:
        suite = run_placebo_suite(
            df_15m=df_primary,
            df_1h=df_htf,
            strategy_cfg=s_cfg,
            risk_cfg=r_cfg,
            num_runs=args.placebo,
            seed=args.seed,
            taker_fee_pct=args.fee,
            slippage_pct=args.slippage,
        )
        print_placebo_report(suite)
        return suite

    bt = Backtester(
        df_15m=df_primary,
        df_1h=df_htf,
        taker_fee_pct=args.fee,
        slippage_pct=args.slippage,
        strategy_cfg=s_cfg,
        risk_cfg=r_cfg,
    )
    results = bt.run()

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    log.info("Saved backtest results to %s", out_path)

    print_backtest_report(results)
    return results


if __name__ == "__main__":
    run_cli()
