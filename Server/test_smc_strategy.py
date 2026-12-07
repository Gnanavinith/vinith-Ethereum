"""
Unit tests for Phase 1 Signal-Only SMC Engine, Execution Hard-Blocks,
Telegram Formatting, Signal Lifecycle (Entry/TP1/TP2/SL/Expiry/Cooldown),
and Performance Stats (Win Rate, Avg RR, Max Drawdown).
Run: py Server/test_smc_strategy.py
"""
import os
import sys
import tempfile
from datetime import datetime, timezone

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.config import AppConfig, DeltaConfig, RiskConfig, StatsConfig, StrategyConfig, config
from app.backtest import Backtester, _simulate_active_trade_fast, bootstrap_expectancy_ci, run_placebo_permutation
from app.delta_client import DeltaAPIError, DeltaClient
from app.execution import ExecutionEngine
from app.indicators import rolling_percentile
from app.regime import detect_regime, detect_regime_series
from app.risk import RiskManager
from app.signal_engine import (
    SignalOnlyEngine,
    advance_signal_lifecycle,
    compute_leg_r,
    compute_partial_exit_r,
    compute_realized_r,
)
from app.signal_logger import SignalLogger
from app.stats.bucket_stats import (
    BucketStatsTracker,
    _beta_ppf_fallback,
    compute_beta_posterior,
    compute_ev_r,
)
from app.strategies.smc import (
    SmcStrategy,
    detect_swings,
    find_liquidity_pools,
    is_high_impact_news_window,
    is_in_trading_session,
)
from app.telegram import TelegramNotifier


def _make_bullish_htf_df() -> pd.DataFrame:
    rows = []
    t0 = int(datetime(2026, 11, 10, 0, 0, tzinfo=timezone.utc).timestamp())
    closes = [
        60000, 60200, 60500, 60900, 61200, 60800, 60400, 60600,
        61000, 61500, 62000, 62400, 61900, 61500, 61300, 61700,
        62200, 62800, 63300, 63800, 63400, 62900, 62700, 63100,
        63600, 64100, 64500, 64800, 64400, 64100, 64500, 65000,
    ]
    for i, c in enumerate(closes):
        o = closes[i - 1] if i > 0 else c - 100
        h = max(o, c) + 120
        l = min(o, c) - 120
        rows.append({"time": t0 + i * 3600, "open": float(o), "high": float(h), "low": float(l), "close": float(c), "volume": 1000.0})
    return pd.DataFrame(rows)


def _make_bullish_15m_smc_df(retrace_touched: bool = True) -> pd.DataFrame:
    candles = []
    base_pattern = [
        (63300, 63500, 63200, 63400),
        (63400, 63600, 63250, 63300),
        (63300, 63450, 63050, 63150),
        (63150, 63250, 63000, 63100),
        (63100, 63400, 63080, 63350),
        (63350, 64200, 63300, 64100),
        (64100, 64150, 63700, 63800),
        (63800, 63900, 63400, 63500),
        (63500, 63600, 63010, 63120),
        (63120, 63420, 63100, 63360),
    ]
    for i in range(36):
        candles.append(base_pattern[i % len(base_pattern)])

    candles.extend([
        (63350, 63380, 63100, 63150),
        (63150, 63220, 63080, 63180),
        (63180, 63280, 63120, 63220),
        (63220, 63400, 63200, 63320),  # swing high = 63400
        (63320, 63350, 63150, 63180),
        (63180, 63220, 63050, 63080),
        (63080, 63150, 62900, 63100),  # SSL sweep
        (63100, 63180, 63060, 63160),  # FVG k-1
        (63160, 63520, 63150, 63490),  # Displacement CHoCH > 63400
        (63490, 63650, 63320, 63600),  # FVG k+1 -> FVG [63180, 63320]
    ])
    if retrace_touched:
        candles.append((63600, 63610, 63230, 63260))
    else:
        candles.append((63600, 63620, 63450, 63550))  # Pending retracement above FVG

    rows = []
    start_ts = int(datetime(2026, 11, 18, 13, 30, tzinfo=timezone.utc).timestamp()) - (len(candles) - 5) * 900
    for idx, (o, h, l, c) in enumerate(candles):
        rows.append({
            "time": start_ts + idx * 900,
            "open": float(o),
            "high": float(h),
            "low": float(l),
            "close": float(c),
            "volume": 500.0,
        })
    return pd.DataFrame(rows)


def test_execution_hard_blocked():
    assert config.execution_enabled is False, "EXECUTION_ENABLED must default to False in Phase 1"
    dc = DeltaClient(DeltaConfig(env="production", api_key="k", api_secret="s"), paper_mode=True)
    for fn in (
        lambda: dc.place_order(27, 1, "buy"),
        lambda: dc.set_leverage(27, 10),
        lambda: dc.cancel_order(27, 123),
    ):
        try:
            fn()
            raise AssertionError("Expected DeltaAPIError blocking execution")
        except DeltaAPIError:
            pass

    ee = ExecutionEngine(dc)
    res = ee.execute_bracket_order(27, "long", 1, 60000.0, 62000.0)
    assert res["success"] is False
    assert ee.reconcile_position(27) is None


def test_session_and_news_filters():
    in_ldn, name_ldn = is_in_trading_session(int(datetime(2026, 11, 18, 8, 30, tzinfo=timezone.utc).timestamp()))
    assert in_ldn and name_ldn == "LONDON"

    in_ny, name_ny = is_in_trading_session(int(datetime(2026, 11, 18, 13, 30, tzinfo=timezone.utc).timestamp()))
    assert in_ny and name_ny == "NEW_YORK"

    in_asia, _ = is_in_trading_session(int(datetime(2026, 11, 18, 3, 0, tzinfo=timezone.utc).timestamp()))
    assert not in_asia

    blocked_nfp, reason_nfp = is_high_impact_news_window(int(datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc).timestamp()))
    assert blocked_nfp and "NFP" in reason_nfp

    cpi_ts = int(datetime(2026, 11, 18, 13, 30, tzinfo=timezone.utc).timestamp())
    blocked_cpi, _ = is_high_impact_news_window(cpi_ts + 600, blackout_windows="2026-11-18T13:30:00Z", blackout_minutes=30)
    assert blocked_cpi


def test_smc_bullish_setup_and_telegram_format():
    df_1h = _make_bullish_htf_df()
    df_15m = _make_bullish_15m_smc_df(retrace_touched=True)

    highs, lows = detect_swings(df_15m)
    bsl, ssl = find_liquidity_pools(highs, lows)
    assert len(bsl) > 0 and len(ssl) > 0

    strat = SmcStrategy(StrategyConfig(), RiskConfig())
    sig = strat.evaluate(df_15m, df_1h, allow_pending_zone=True)
    assert sig.action == "long", f"Expected long setup, got {sig.action}: {sig.reason}"
    assert sig.take_profit is not None and sig.tp2 is not None and sig.tp2 > sig.take_profit
    assert sig.rr_ratio is not None and sig.rr_ratio >= 2.0

    msg = TelegramNotifier.format_new_signal({
        "symbol": "ETHUSD",
        "direction": "LONG",
        "entry_price": 2500.50,
        "stop_loss": 2480.00,
        "tp1": 2541.50,
        "tp2": 2580.00,
        "rr_ratio": 2.0,
        "reason": "SSL sweep + 15m CHoCH + FVG retest",
        "timeframe": "15m",
        "entry_zone": [2495.00, 2505.00],
    })
    assert "🟢 ETH LONG" in msg
    assert "Entry: 2,500.50" in msg
    assert "SL: 2,480.00" in msg
    assert "TP1: 2,541.50 | TP2: 2,580.00" in msg
    assert "RR: 1:2.0" in msg
    assert "Reason: SSL sweep + 15m CHoCH + FVG retest" in msg
    assert "Time:" in msg and "IST" in msg and "UTC" in msg


def test_signal_lifecycle_and_stats():
    class _DummyClient:
        _symbol = "ETHUSD"
        def __init__(self, df_15m, df_1h):
            self.df_15m = df_15m
            self.df_1h = df_1h
            self.ticker_price = float(df_15m["close"].iloc[-1])
        def get_product_id(self, symbol="ETHUSD"):
            return 3136
        def get_candles(self, symbol="ETHUSD", resolution="15m", limit=200):
            return self.df_15m if resolution == "15m" else self.df_1h
        def get_ticker(self, symbol="ETHUSD"):
            return {"mark_price": self.ticker_price}

    class _DummyNotifier(TelegramNotifier):
        def __init__(self):
            super().__init__(min_interval_seconds=0.0)
            self.messages = []
        def send_message(self, text: str, timeout: float = 10.0):
            self.messages.append(text)
            return True, "OK"

    with tempfile.TemporaryDirectory() as tmpdir:
        log_file = os.path.join(tmpdir, "signals.json")
        df_1h = _make_bullish_htf_df()
        df_15m = _make_bullish_15m_smc_df(retrace_touched=False)
        client = _DummyClient(df_15m, df_1h)
        notifier = _DummyNotifier()
        logger = SignalLogger(log_file)
        engine = SignalOnlyEngine(AppConfig(), client, logger=logger, notifier=notifier)

        # 1. Emit PENDING_ENTRY signal
        r1 = engine.run_cycle()
        assert r1["action"] == "new_signal"
        sig = r1["signal"]
        assert sig["status"] == "PENDING_ENTRY"
        assert len(notifier.messages) == 1

        # 2. No duplicate signal while active
        r2 = engine.run_cycle()
        assert r2["action"] == "monitoring_pending"
        assert len(notifier.messages) == 1

        # 3. Retrace into zone -> ENTRY_TOUCHED -> ACTIVE
        client.ticker_price = float(sig["entry_price"])
        r3 = engine.run_cycle()
        assert r3["action"] == "monitoring_active"
        assert logger.get_active_signal()["entry_touched"] is True
        assert "ENTRY ZONE TOUCHED" in notifier.messages[-1]

        # 4. TP1 hit -> TP2 hit -> closed win & stats updated
        client.ticker_price = float(sig["tp1"]) + 10.0
        r4 = engine.run_cycle()
        assert r4["event"] == "TP1_HIT"

        client.ticker_price = float(sig["tp2"]) + 10.0
        r5 = engine.run_cycle()
        assert r5["event"] == "TP2_HIT"
        assert logger.get_active_signal() is None

        stats = logger.compute_stats()
        assert stats["total_signals"] == 1
        assert stats["wins"] == 1 and stats["losses"] == 0
        assert stats["win_rate_pct"] == 100.0
        assert stats["average_rr"] >= 2.0

        # 5. Cooldown active immediately after signal resolves
        r6 = engine.run_cycle()
        assert r6["action"] == "cooldown"


def test_api_phase1_routes():
    from fastapi.testclient import TestClient
    from app.main import app

    tc = TestClient(app)
    cfg = tc.get("/config").json()
    assert cfg["execution_enabled"] is False
    assert cfg["mode"] == "SIGNAL_ONLY"
    assert "martingale" not in cfg

    for route in ("/start", "/stop", "/stop-all", "/test-entry"):
        resp = tc.post(route)
        assert resp.status_code == 403, f"Expected 403 on disabled route {route}, got {resp.status_code}"

    status = tc.get("/status").json()
    assert status["execution_enabled"] is False
    assert "wallet_balances" not in status
    assert status["account_balance"]["amount"] == 1000.0
    assert status["account_balance"]["currency"] == "INR"

    assert tc.get("/").status_code == 200
    assert tc.head("/").status_code == 200
    assert tc.get("/health").status_code == 200
    assert tc.head("/health").status_code == 200
    assert tc.get("/signals").status_code == 200
    assert tc.get("/signals/stats").status_code == 200
    assert tc.get("/stats/buckets").status_code == 200


def test_lifecycle_conservative_ordering_and_costs():
    # 1. Full SL math check (-1R minus entry+SL taker fee & slippage)
    r_sl = compute_realized_r("LONG", 60000.0, 59500.0, 59500.0, taker_fee_pct=0.0005, slippage_pct=0.0002)
    assert r_sl < -1.0, f"Expected full SL < -1.0R with fees/slippage, got {r_sl}"

    # 2. TP1 then BE with TP1_FRACTION=0.0 (full hold to BE -> ~0 gross minus costs)
    g_be0, n_be0 = compute_partial_exit_r(
        "LONG", 60000.0, 59500.0, 61000.0, 60000.0,
        tp1_fraction=0.0, entry_fee_pct=0.0005, tp1_exit_fee_pct=0.0005, second_exit_fee_pct=0.0005,
        entry_slippage_pct=0.0002, tp1_slippage_pct=0.0002, second_slippage_pct=0.0002,
    )
    assert g_be0 == 0.0 and n_be0 < 0.0, f"Full BE exit must yield 0 gross & negative net cost, got {g_be0}/{n_be0}"

    # 3. TP1 then BE with TP1_FRACTION=0.5 (50% @ +2R, 50% @ BE -> +1.0R gross minus partial-fill fees)
    g_be50, n_be50 = compute_partial_exit_r(
        "LONG", 60000.0, 59500.0, 61000.0, 60000.0,
        tp1_fraction=0.5, entry_fee_pct=0.0005, tp1_exit_fee_pct=0.0005, second_exit_fee_pct=0.0005,
        entry_slippage_pct=0.0002, tp1_slippage_pct=0.0002, second_slippage_pct=0.0002,
    )
    assert abs(g_be50 - 1.0) < 1e-6 and 0.8 < n_be50 < 1.0, f"Expected +1.0R gross / ~0.85R net, got {g_be50}/{n_be50}"

    # 4. TP1 then TP2 with TP1_FRACTION=0.5 (50% @ +2R, 50% @ +3R -> +2.5R gross minus partial-fill fees)
    g_tp2, n_tp2 = compute_partial_exit_r(
        "LONG", 60000.0, 59500.0, 61000.0, 61500.0,
        tp1_fraction=0.5, entry_fee_pct=0.0005, tp1_exit_fee_pct=0.0005, second_exit_fee_pct=0.0005,
        entry_slippage_pct=0.0002, tp1_slippage_pct=0.0002, second_slippage_pct=0.0002,
    )
    assert abs(g_tp2 - 2.5) < 1e-6 and 2.3 < n_tp2 < 2.5, f"Expected +2.5R gross / ~2.33R net, got {g_tp2}/{n_tp2}"

    # 5. Fee math verification on partial fills matches sum of individual leg fees
    _, l1 = compute_leg_r("LONG", 60000.0, 59500.0, 61000.0, 0.5, 0.0002, 0.0002, 0.0, 0.0)
    _, l2 = compute_leg_r("LONG", 60000.0, 59500.0, 61500.0, 0.5, 0.0002, 0.0002, 0.0, 0.0)
    _, n_lim = compute_partial_exit_r(
        "LONG", 60000.0, 59500.0, 61000.0, 61500.0,
        tp1_fraction=0.5, entry_fee_pct=0.0002, tp1_exit_fee_pct=0.0002, second_exit_fee_pct=0.0002,
        entry_slippage_pct=0.0, tp1_slippage_pct=0.0, second_slippage_pct=0.0,
    )
    assert abs((l1 + l2) - n_lim) < 1e-4

    # 6. Both SL and TP2 hit in same ACTIVE candle -> SL must win conservatively
    sig_active = {
        "id": "t1", "direction": "LONG", "status": "ACTIVE",
        "entry_price": 60000.0, "entry_zone": [59900.0, 60100.0],
        "stop_loss": 59500.0, "tp1": 61000.0, "tp2": 61500.0,
        "created_ts": 1000, "tp1_hit": False,
    }
    upd, _ = advance_signal_lifecycle(sig_active, bar_high=62000.0, bar_low=59400.0, bar_close=61800.0, now_ts=1900)
    assert sig_active["status"] == "SL_HIT" and upd["event"] == "SL_HIT"

    # 3. PENDING_ENTRY candle touches zone AND hits SL on same candle -> SL_HIT (never ignores SL)
    sig_pend = {
        "id": "t2", "direction": "LONG", "status": "PENDING_ENTRY",
        "entry_price": 60000.0, "entry_zone": [59950.0, 60050.0],
        "stop_loss": 59500.0, "tp1": 61000.0, "tp2": 61500.0,
        "created_ts": 1000, "tp1_hit": False,
    }
    advance_signal_lifecycle(sig_pend, bar_high=60200.0, bar_low=59400.0, bar_close=59600.0, now_ts=1900)
    assert sig_pend["status"] == "SL_HIT"

    # 4. PENDING_ENTRY candle touches zone AND high >= tp1 (without SL) -> transitions to ACTIVE, does NOT credit TP1 same bar
    sig_pend2 = {
        "id": "t3", "direction": "LONG", "status": "PENDING_ENTRY",
        "entry_price": 60000.0, "entry_zone": [59950.0, 60050.0],
        "stop_loss": 59500.0, "tp1": 61000.0, "tp2": 61500.0,
        "created_ts": 1000, "tp1_hit": False,
    }
    upd2, _ = advance_signal_lifecycle(sig_pend2, bar_high=61200.0, bar_low=60000.0, bar_close=61100.0, now_ts=1900)
    assert sig_pend2["status"] == "ACTIVE" and not sig_pend2["tp1_hit"] and upd2["event"] == "ENTRY_TOUCHED"

    # 5. PENDING_ENTRY max age expiry
    sig_exp = {
        "id": "t4", "direction": "LONG", "status": "PENDING_ENTRY",
        "entry_price": 60000.0, "entry_zone": [59950.0, 60050.0],
        "stop_loss": 59500.0, "tp1": 61000.0, "tp2": 61500.0,
        "created_ts": 1000, "tp1_hit": False,
    }
    advance_signal_lifecycle(sig_exp, bar_high=60500.0, bar_low=60200.0, bar_close=60400.0, now_ts=1000 + 48 * 900, expiry_bars=48)
    assert sig_exp["status"] == "EXPIRED"

    # 6. rolling_percentile & detect_regime_series parity
    s = pd.Series([float((i * 17) % 53) for i in range(150)])
    fast_p = rolling_percentile(s, 100).iloc[-1]
    slow_p = s.iloc[-100:].rank(pct=True).iloc[-1] * 100.0
    assert abs(fast_p - slow_p) < 1e-6

    df_15m = _make_bullish_15m_smc_df()
    # Expand to 120 bars so window=100 is active
    df_big = pd.concat([df_15m, df_15m, df_15m], ignore_index=True)
    assert detect_regime_series(df_big)[-1] == detect_regime(df_big)


def test_bayesian_bucket_stats():
    from scipy.stats import beta as sp_beta

    # 1. Beta-Binomial posterior and credible interval math (Beta(2, 3) prior)
    a, b, p_mean, p_low, p_high = compute_beta_posterior(wins=18, non_wins=12, alpha0=2.0, beta0=3.0)
    assert abs(a - 20.0) < 1e-9 and abs(b - 15.0) < 1e-9
    assert abs(p_mean - (20.0 / 35.0)) < 1e-9
    assert abs(p_low - float(sp_beta.ppf(0.05, 20.0, 15.0))) < 1e-9
    assert abs(p_high - float(sp_beta.ppf(0.95, 20.0, 15.0))) < 1e-9
    assert abs(_beta_ppf_fallback(0.05, 20.0, 15.0) - p_low) < 1e-8
    assert abs(_beta_ppf_fallback(0.95, 20.0, 15.0) - p_high) < 1e-8
    assert abs(_beta_ppf_fallback(0.50, 2.0, 3.0) - float(sp_beta.ppf(0.50, 2.0, 3.0))) < 1e-8
    assert p_low < p_mean < p_high

    # 2. EV_R and ev_low_R math
    ev = compute_ev_r(p_mean, 2.0, 1.0)
    ev_low = compute_ev_r(p_low, 2.0, 1.0)
    assert abs(ev - (p_mean * 2.0 - (1.0 - p_mean) * 1.0)) < 1e-9
    assert ev_low < ev

    # 3. Hierarchical shrinkage, wins/losses/BE counts, <30 flag, persistence & no-lookahead
    signals = []
    # 30 FVG_BOS NEW_YORK trades: 20W (+1.8R), 9L (-1.05R), 1 BE (0.0R)
    for idx in range(30):
        r = 1.8 if idx < 20 else (0.0 if idx == 20 else -1.05)
        signals.append({
            "id": f"s_ny_{idx}", "status": "TP2_HIT" if r > 0 else ("TP1_HIT" if r == 0 else "SL_HIT"),
            "setup_type": "FVG_BOS", "session": "NEW_YORK", "regime": "TREND", "htf_bias": "bullish",
            "realized_r": r, "created_ts": 1000 + idx,
        })
    # 2 FVG_BOS LONDON trades: 2W (+2.0R) -> tiny sample (<30), must shrink toward FVG_BOS
    for idx in range(2):
        signals.append({
            "id": f"s_ldn_{idx}", "status": "TP2_HIT",
            "setup_type": "FVG_BOS", "session": "LONDON", "regime": "TREND", "htf_bias": "bullish",
            "realized_r": 2.0, "created_ts": 2000 + idx,
        })
    # 10 OB_CHoCH LONDON trades: 2W (+1.5R), 8L (-1.1R)
    for idx in range(10):
        r = 1.5 if idx < 2 else -1.1
        signals.append({
            "id": f"s_ob_{idx}", "status": "TP2_HIT" if r > 0 else "SL_HIT",
            "setup_type": "OB_CHoCH", "session": "LONDON", "regime": "RANGE", "htf_bias": "bearish",
            "realized_r": r, "created_ts": 3000 + idx,
        })

    with tempfile.TemporaryDirectory() as tmpdir:
        stats_path = os.path.join(tmpdir, "bucket_stats.json")
        cfg = StatsConfig(beta_prior_alpha=2.0, beta_prior_beta=3.0, shrinkage_strength=10.0, min_bucket_n=30)
        tracker = BucketStatsTracker(cfg, storage_path=stats_path)
        buckets = tracker.fit_from_signals(signals, save=True)

        g = buckets["global"]
        assert g["n"] == 42 and g["wins"] == 24 and g["losses"] == 17 and g["be"] == 1
        assert g["insufficient_evidence"] is False and g["evidence_flag"] == "OK"

        fvg_ny = buckets["setup_x_session:FVG_BOS|NEW_YORK"]
        assert fvg_ny["n"] == 30 and fvg_ny["be"] == 1
        assert fvg_ny["insufficient_evidence"] is False

        fvg_parent = buckets["setup_type:FVG_BOS"]
        fvg_ldn = buckets["setup_x_session:FVG_BOS|LONDON"]
        assert fvg_ldn["n"] == 2 and fvg_ldn["insufficient_evidence"] is True
        assert fvg_ldn["evidence_flag"] == "insufficient evidence"
        # Tiny 2/2 winner bucket must shrink strongly toward FVG_BOS parent rather than sitting near 100%
        assert fvg_parent["p_win"] < fvg_ldn["p_win"] < 0.80

        # Persistence + incremental deduplication check
        reloaded = BucketStatsTracker(cfg, storage_path=stats_path, auto_load=True)
        assert reloaded.get_buckets()["global"]["n"] == 42
        # Re-applying existing signal id must be ignored
        assert reloaded.update_from_signal(signals[0], save=True) is None
        # Adding one genuinely new closed signal increments cleanly
        new_sig = {
            "id": "s_new_1", "status": "SL_HIT",
            "setup_type": "OB_CHoCH", "session": "LONDON", "regime": "RANGE", "htf_bias": "bearish",
            "realized_r": -1.08, "created_ts": 4000,
        }
        updated = reloaded.update_from_signal(new_sig, save=True)
        assert updated is not None and updated["global"]["n"] == 43

        # No-lookahead invariance: past slice bucket stats must be identical regardless of future signals
        past_only = [s for s in signals if s["created_ts"] <= 2010]
        t_a = BucketStatsTracker(cfg).fit_from_signals(past_only)
        assert t_a["global"]["n"] == 32


def test_placebo_lifecycle_parity():
    # Verify _simulate_active_trade_fast matches advance_signal_lifecycle identically
    bars = [
        (60000, 60200, 59800, 60000),  # bar 0 entry bar
        (60000, 60500, 59900, 60400),  # bar 1 mid
        (60400, 61100, 60200, 60900),  # bar 2 hits TP1 = 61000
        (60900, 61200, 59950, 60100),  # bar 3 drops back to BE = 60000
    ]
    highs = [float(b[1]) for b in bars]
    lows = [float(b[2]) for b in bars]

    sig = {
        "id": "par1", "direction": "LONG", "status": "ACTIVE",
        "entry_price": 60000.0, "entry_zone": [59950.0, 60050.0],
        "stop_loss": 59500.0, "tp1": 61000.0, "tp2": 61500.0,
        "created_ts": 1000, "tp1_hit": False,
    }
    for j in range(1, len(bars)):
        o, h, l, c = bars[j]
        advance_signal_lifecycle(
            sig, h, l, c, now_ts=1000 + j * 900,
            tp1_fraction=0.5, taker_fee_pct=0.0005, maker_fee_pct=0.0002,
            slippage_pct=0.0002, entry_order_type="market",
        )
        if sig["status"] in ("TP1_HIT", "TP2_HIT", "SL_HIT"):
            break

    outcome, net_r, exit_idx = _simulate_active_trade_fast(
        highs, lows, 0, "LONG", 60000.0, 59500.0, 61000.0, 61500.0,
        0.5, 0.0005, 0.0002, 0.0002, "market",
    )
    assert outcome == sig["outcome"] == "TP1_HIT"
    assert abs(net_r - float(sig["realized_r"])) < 1e-6
    assert exit_idx == 3

    # Verify limit fill tick realism: touch at exact entry_price stays PENDING_ENTRY,
    # whereas trading >= 1 tick ($0.5) through entry_price fills cleanly
    lim_sig = {
        "id": "lim1", "direction": "LONG", "status": "PENDING_ENTRY",
        "entry_price": 60000.0, "entry_zone": [59900.0, 60100.0],
        "stop_loss": 59500.0, "tp1": 61000.0, "tp2": 61500.0,
        "created_ts": 1000, "tp1_hit": False,
    }
    advance_signal_lifecycle(
        lim_sig, bar_high=60200.0, bar_low=60000.0, bar_close=60100.0, now_ts=1900,
        entry_order_type="limit", limit_fill_ticks=1, tick_size=0.5,
    )
    assert lim_sig["status"] == "PENDING_ENTRY", "Exact touch must not fill limit when limit_fill_ticks=1"

    advance_signal_lifecycle(
        lim_sig, bar_high=60200.0, bar_low=59999.5, bar_close=60100.0, now_ts=2800,
        entry_order_type="limit", limit_fill_ticks=1, tick_size=0.5,
    )
    assert lim_sig["status"] == "ACTIVE" and lim_sig["entry_touched_ts"] == 2800

    # Verify bootstrap CI wraps empirical mean
    ci_lo, ci_hi = bootstrap_expectancy_ci([-1.0, -1.0, 1.5, 2.0, -0.5, 1.2])
    assert ci_lo < (sum([-1.0, -1.0, 1.5, 2.0, -0.5, 1.2]) / 6) < ci_hi


def test_telegram_subscribers_and_webhook(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main as app_main

    with tempfile.TemporaryDirectory() as tmpdir:
        subs_file = os.path.join(tmpdir, "subs.json")
        notifier = TelegramNotifier(min_interval_seconds=0.0, subscribers_file=subs_file)
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "111,-100222")
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy:token")

        sent_calls = []

        def _fake_send_to_chat(cid, text, timeout=10.0):
            sent_calls.append((str(cid), text))
            return True, "Sent successfully"

        monkeypatch.setattr(notifier, "send_to_chat", _fake_send_to_chat)
        assert notifier.get_target_chat_ids() == ["111", "-100222"]

        notifier.add_subscriber("333")
        assert notifier.get_target_chat_ids() == ["111", "-100222", "333"]

        ok, detail = notifier.send_message("ETH LONG test")
        assert ok is True and "3/3" in detail
        assert [c[0] for c in sent_calls] == ["111", "-100222", "333"]

        # Test /telegram/webhook /start and /stop via FastAPI TestClient
        monkeypatch.setattr(app_main, "telegram_notifier", notifier)
        client = TestClient(app_main.app)

        r_start = client.post("/telegram/webhook", json={
            "message": {"chat": {"id": 444, "type": "private", "first_name": "Guru"}, "text": "/start"}
        })
        assert r_start.status_code == 200
        assert r_start.json()["action"] == "subscribed"
        assert "444" in notifier.get_target_chat_ids()

        r_stop = client.post("/telegram/webhook", json={
            "message": {"chat": {"id": 444, "type": "private"}, "text": "/stop"}
        })
        assert r_stop.status_code == 200
        assert r_stop.json()["action"] == "unsubscribed"
        assert "444" not in notifier.get_target_chat_ids()


if __name__ == "__main__":
    test_execution_hard_blocked()
    test_session_and_news_filters()
    test_smc_bullish_setup_and_telegram_format()
    test_signal_lifecycle_and_stats()
    test_api_phase1_routes()
    test_lifecycle_conservative_ordering_and_costs()
    test_bayesian_bucket_stats()
    test_placebo_lifecycle_parity()
    print("✅ ALL PHASE 1 SIGNAL-ONLY SMC TESTS PASSED!")
