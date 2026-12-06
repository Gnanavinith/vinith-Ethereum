"""
Smart Money Concepts (SMC / ICT) Rule-Based Strategy Module for ETH/Crypto Perpetual (15m Engine).

Implements the full Phase 1 rule-based pipeline:
1. Higher-Timeframe Bias (4H / 1H Market Structure HH/HL/BOS/CHoCH + optional EMA 9/21 filter)
2. Liquidity Pools (BSL equal/old highs, SSL equal/old lows) & Sweep detection
3. 15m Structure Shift Confirmation (CHoCH / BOS after sweep)
4. Entry Zones (FVG, Order Block, plus secondary IFVG & Breaker Block retracements)
5. SL beyond sweep/OB, TP1 >= 1:2 RR, TP2 at opposite liquidity pool
6. Session Windows (configurable UTC, default London 07:00-10:00 & NY 12:30-16:00)
7. High-Impact News Blackout Filter (NFP + configurable CPI/FOMC windows)
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime, timezone
import numbers
from typing import Any, Dict, List, Literal, Optional, Tuple
import pandas as pd

from app.config import StrategyConfig, RiskConfig, config as app_config
from app.indicators import atr, ema
from app.regime import MarketRegime
from app.strategies.base import BaseStrategy

Direction = Literal["long", "short"]


@dataclass
class SwingPoint:
    index: int
    price: float
    kind: Literal["high", "low"]
    time: Optional[int] = None


@dataclass
class LiquidityPool:
    kind: Literal["BSL", "SSL"]
    price: float
    index: int
    equal_count: int = 1


@dataclass
class LiquiditySweep:
    pool: LiquidityPool
    bar_index: int
    wick_price: float
    close_price: float
    time: Optional[int] = None


@dataclass
class StructureShift:
    kind: Literal["CHoCH", "BOS"]
    direction: Direction
    break_index: int
    broken_level: float
    prior_swing_index: int


@dataclass
class EntryZone:
    kind: Literal["FVG", "OB", "IFVG", "BREAKER"]
    direction: Direction
    bottom: float
    top: float
    formed_index: int
    is_secondary: bool = False


@dataclass
class SmcSignal:
    action: Literal["long", "short", "flat"]
    score: float
    htf_bias: Literal["BULLISH", "BEARISH", "NEUTRAL"]
    setup_type: Optional[str] = None
    entry_price: Optional[float] = None
    entry_zone: Optional[List[float]] = None
    entry_touched: bool = False
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None  # TP1 (>= 1:2 RR)
    tp2: Optional[float] = None          # TP2 (Opposite liquidity pool)
    rr_ratio: Optional[float] = None     # TP1 RR
    rr_tp2: Optional[float] = None       # TP2 RR
    session: str = "NONE"
    news_blocked: bool = False
    reason: str = ""
    details: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _to_utc_datetime(ts: Any) -> Optional[datetime]:
    """Convert Unix seconds/milliseconds (including numpy scalars) or datetime-like value to UTC datetime."""
    if ts is None or (isinstance(ts, numbers.Real) and pd.isna(ts)):
        return None
    try:
        if isinstance(ts, numbers.Real) and not isinstance(ts, bool):
            val = float(ts)
            if val > 1e12:
                val /= 1000.0
            return datetime.fromtimestamp(val, tz=timezone.utc)
        dt = pd.to_datetime(ts, utc=True)
        return dt.to_pydatetime()
    except Exception:
        return None


def _hhmm_to_minutes(hhmm: str, default_min: int) -> int:
    try:
        parts = hhmm.strip().split(":")
        return int(parts[0]) * 60 + int(parts[1])
    except Exception:
        return default_min


def is_in_trading_session(ts: Any, s_cfg: Optional[StrategyConfig] = None) -> Tuple[bool, str]:
    """
    Check if a UTC timestamp falls within configured London or New York session windows
    (defaults: London 07:00-10:00 UTC, New York 12:30-16:00 UTC).
    """
    dt = _to_utc_datetime(ts)
    if dt is None:
        return True, "NO_TIMESTAMP"

    cfg = s_cfg or app_config.strategy
    ldn_start = _hhmm_to_minutes(cfg.london_start_utc, 7 * 60)
    ldn_end = _hhmm_to_minutes(cfg.london_end_utc, 10 * 60)
    ny_start = _hhmm_to_minutes(cfg.ny_start_utc, 12 * 60 + 30)
    ny_end = _hhmm_to_minutes(cfg.ny_end_utc, 16 * 60)

    minutes = dt.hour * 60 + dt.minute
    if ldn_start <= minutes <= ldn_end:
        return True, "LONDON"
    if ny_start <= minutes <= ny_end:
        return True, "NEW_YORK"
    return False, f"OFF_SESSION({dt.strftime('%H:%M')} UTC)"


def is_high_impact_news_window(
    ts: Any,
    blackout_windows: str = "",
    blackout_minutes: int = 45,
) -> Tuple[bool, str]:
    """
    Check if timestamp falls inside a high-impact news blackout (NFP or configured CPI/FOMC).
    NFP occurs on the first Friday of each month around 13:30 UTC (12:30 UTC during US DST).
    """
    dt = _to_utc_datetime(ts)
    if dt is None:
        return False, "OK"

    if blackout_windows:
        for item in blackout_windows.split(","):
            raw = item.strip()
            if not raw:
                continue
            event_dt = _to_utc_datetime(int(raw)) if raw.isdigit() else _to_utc_datetime(raw)
            if event_dt is not None:
                diff_min = abs((dt - event_dt).total_seconds()) / 60.0
                if diff_min <= blackout_minutes:
                    return True, f"CONFIGURED_NEWS({event_dt.strftime('%Y-%m-%d %H:%M')} UTC)"

    if dt.weekday() == 4 and 1 <= dt.day <= 7:
        minutes = dt.hour * 60 + dt.minute
        if (12 * 60) <= minutes <= (14 * 60 + 30):
            return True, "NFP_WINDOW"

    return False, "OK"


def _resample_1h_to_4h(df_1h: pd.DataFrame) -> Optional[pd.DataFrame]:
    """Aggregate 1H candles into 4H candles using UTC 4-hour buckets."""
    if df_1h is None or len(df_1h) < 16 or "time" not in df_1h.columns:
        return None
    df = df_1h.copy()
    times = pd.to_numeric(df["time"], errors="coerce")
    if times.isna().all():
        return None
    if times.max() > 1e12:
        times = times // 1000
    df["_bucket"] = (times // 14400) * 14400
    grouped = df.groupby("_bucket", sort=True).agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    }).reset_index().rename(columns={"_bucket": "time"})
    return grouped


def detect_swings(df: pd.DataFrame, left: int = 2, right: int = 2) -> Tuple[List[SwingPoint], List[SwingPoint]]:
    """
    Detect non-repainting confirmed swing highs and swing lows.
    A pivot at index i is confirmed only once bar i + right exists in df.
    """
    highs: List[SwingPoint] = []
    lows: List[SwingPoint] = []
    n = len(df)
    if n < left + right + 1:
        return highs, lows

    h_vals = df["high"].to_numpy()
    l_vals = df["low"].to_numpy()
    t_vals = df["time"].to_numpy() if "time" in df.columns else [None] * n

    for i in range(left, n - right):
        h_win = h_vals[i - left : i + right + 1]
        l_win = l_vals[i - left : i + right + 1]

        if h_vals[i] == h_win.max() and (h_vals[i] > h_vals[i - 1] or h_vals[i] > h_vals[i + 1]):
            if not highs or i - highs[-1].index >= right:
                highs.append(SwingPoint(index=i, price=float(h_vals[i]), kind="high", time=t_vals[i]))

        if l_vals[i] == l_win.min() and (l_vals[i] < l_vals[i - 1] or l_vals[i] < l_vals[i + 1]):
            if not lows or i - lows[-1].index >= right:
                lows.append(SwingPoint(index=i, price=float(l_vals[i]), kind="low", time=t_vals[i]))

    return highs, lows


def _analyze_structure_bias(
    df: pd.DataFrame,
    left: int = 2,
    right: int = 2,
    use_ema_filter: bool = True,
) -> Tuple[Literal["BULLISH", "BEARISH", "NEUTRAL"], Dict[str, Any]]:
    """Evaluate HH/HL/BOS/CHoCH market structure + optional EMA 9/21 trend filter."""
    if df is None or len(df) < 25:
        return "NEUTRAL", {}

    highs, lows = detect_swings(df, left=left, right=right)
    close_now = float(df["close"].iloc[-1])
    ema9 = float(ema(df["close"], 9).iloc[-1])
    ema21 = float(ema(df["close"], 21).iloc[-1])
    ema_bull = (ema9 >= ema21) if use_ema_filter else True
    ema_bear = (ema9 <= ema21) if use_ema_filter else True

    if len(highs) < 2 or len(lows) < 2:
        if use_ema_filter:
            bias: Literal["BULLISH", "BEARISH", "NEUTRAL"] = "BULLISH" if ema9 > ema21 else ("BEARISH" if ema9 < ema21 else "NEUTRAL")
        else:
            bias = "NEUTRAL"
        return bias, {"ema9": ema9, "ema21": ema21, "swings": "insufficient"}

    ms1_high, ms2_high = highs[-2], highs[-1]
    ms1_low, ms2_low = lows[-2], lows[-1]

    hh = ms2_high.price > ms1_high.price
    hl = ms2_low.price > ms1_low.price
    lh = ms2_high.price < ms1_high.price
    ll = ms2_low.price < ms1_low.price

    bos_bull = close_now > ms2_high.price
    bos_bear = close_now < ms2_low.price

    if (hh and hl and ema_bull) or (bos_bull and hl) or (hh and not ll and ema_bull):
        bias = "BULLISH"
    elif (lh and ll and ema_bear) or (bos_bear and lh) or (ll and not hh and ema_bear):
        bias = "BEARISH"
    elif use_ema_filter and ema9 > ema21 and not ll:
        bias = "BULLISH"
    elif use_ema_filter and ema9 < ema21 and not hh:
        bias = "BEARISH"
    else:
        bias = "NEUTRAL"

    return bias, {
        "ms1_high": ms1_high.price,
        "ms2_high": ms2_high.price,
        "ms1_low": ms1_low.price,
        "ms2_low": ms2_low.price,
        "ema9": round(ema9, 2),
        "ema21": round(ema21, 2),
        "ema_filter": use_ema_filter,
        "bos_bull": bos_bull,
        "bos_bear": bos_bear,
    }


def determine_htf_bias(
    df_1h: Optional[pd.DataFrame],
    df_4h: Optional[pd.DataFrame] = None,
    use_ema_filter: bool = True,
) -> Tuple[Literal["BULLISH", "BEARISH", "NEUTRAL"], Dict[str, Any]]:
    """Determine directional bias from 4H and 1H market structure with optional EMA 9/21 filter."""
    if df_1h is None or len(df_1h) < 25:
        return "NEUTRAL", {"reason": "Insufficient 1H data"}

    computed_4h = df_4h if df_4h is not None else _resample_1h_to_4h(df_1h)
    bias_1h, meta_1h = _analyze_structure_bias(df_1h, left=2, right=2, use_ema_filter=use_ema_filter)

    if computed_4h is not None and len(computed_4h) >= 25:
        bias_4h, meta_4h = _analyze_structure_bias(computed_4h, left=2, right=2, use_ema_filter=use_ema_filter)
        if bias_4h != "NEUTRAL" and (bias_1h == bias_4h or bias_1h == "NEUTRAL"):
            final_bias = bias_4h
        elif bias_4h == "NEUTRAL":
            final_bias = bias_1h
        else:
            final_bias = bias_1h if meta_1h.get("bos_bull") or meta_1h.get("bos_bear") else "NEUTRAL"
        return final_bias, {"bias_4h": bias_4h, "bias_1h": bias_1h, "meta_4h": meta_4h, "meta_1h": meta_1h}

    return bias_1h, {"bias_4h": "UNAVAILABLE", "bias_1h": bias_1h, "meta_1h": meta_1h}


def find_liquidity_pools(
    highs: List[SwingPoint],
    lows: List[SwingPoint],
    equal_tol_pct: float = 0.0015,
) -> Tuple[List[LiquidityPool], List[LiquidityPool]]:
    """Identify Buy-Side Liquidity (BSL: equal/old highs) and Sell-Side Liquidity (SSL: equal/old lows)."""
    def _cluster(points: List[SwingPoint], kind: Literal["BSL", "SSL"]) -> List[LiquidityPool]:
        pools: List[LiquidityPool] = []
        for idx, pt in enumerate(points):
            eq_matches = sum(
                1
                for other in points[:idx]
                if abs(other.price - pt.price) / max(pt.price, 1e-9) <= equal_tol_pct
            )
            pools.append(LiquidityPool(kind=kind, price=pt.price, index=pt.index, equal_count=1 + eq_matches))
        return pools

    return _cluster(highs, "BSL"), _cluster(lows, "SSL")


def detect_liquidity_sweep(
    df_15m: pd.DataFrame,
    pools: List[LiquidityPool],
    side: Literal["BSL", "SSL"],
    lookback_bars: int = 12,
) -> Optional[LiquiditySweep]:
    """Detect most recent valid liquidity sweep within lookback_bars."""
    n = len(df_15m)
    if n < 5 or not pools:
        return None

    start_bar = max(2, n - lookback_bars)
    times = df_15m["time"].to_numpy() if "time" in df_15m.columns else [None] * n

    for bar_idx in range(n - 2, start_bar - 1, -1):
        bar = df_15m.iloc[bar_idx]
        high_p = float(bar["high"])
        low_p = float(bar["low"])
        close_p = float(bar["close"])

        prior_pools = [p for p in pools if p.index < bar_idx - 1]
        prior_pools.sort(key=lambda p: (p.equal_count, p.index), reverse=True)

        for pool in prior_pools:
            if side == "SSL" and low_p < pool.price and close_p > pool.price:
                return LiquiditySweep(
                    pool=pool,
                    bar_index=bar_idx,
                    wick_price=low_p,
                    close_price=close_p,
                    time=times[bar_idx],
                )
            if side == "BSL" and high_p > pool.price and close_p < pool.price:
                return LiquiditySweep(
                    pool=pool,
                    bar_index=bar_idx,
                    wick_price=high_p,
                    close_price=close_p,
                    time=times[bar_idx],
                )
    return None


def detect_structure_shift(
    df_15m: pd.DataFrame,
    highs: List[SwingPoint],
    lows: List[SwingPoint],
    sweep: LiquiditySweep,
) -> Optional[StructureShift]:
    """Confirm sweep trap via a 15m CHoCH or BOS in the opposite direction after the sweep bar."""
    direction: Direction = "long" if sweep.pool.kind == "SSL" else "short"
    candidates = [s for s in (highs if direction == "long" else lows) if s.index <= sweep.bar_index]
    if not candidates:
        return None

    ref_swing = candidates[-1]
    n = len(df_15m)
    for k in range(sweep.bar_index + 1, n - 1):
        close_k = float(df_15m["close"].iloc[k])
        broke = close_k > ref_swing.price if direction == "long" else close_k < ref_swing.price
        if broke:
            shift_kind: Literal["CHoCH", "BOS"] = "CHoCH"
            if len(candidates) >= 2:
                prev = candidates[-2]
                if (direction == "long" and ref_swing.price > prev.price) or (direction == "short" and ref_swing.price < prev.price):
                    shift_kind = "BOS"
            return StructureShift(
                kind=shift_kind,
                direction=direction,
                break_index=k,
                broken_level=ref_swing.price,
                prior_swing_index=ref_swing.index,
            )
    return None


def _is_zone_unmitigated(df_15m: pd.DataFrame, zone: EntryZone, check_from: int) -> bool:
    """Check whether price closed cleanly through (invalidating) the zone before current bar."""
    end_idx = len(df_15m) - 1
    for i in range(check_from, end_idx):
        close_i = float(df_15m["close"].iloc[i])
        if zone.direction == "long" and close_i < zone.bottom:
            return False
        if zone.direction == "short" and close_i > zone.top:
            return False
    return True


def find_entry_zones(
    df_15m: pd.DataFrame,
    sweep: LiquiditySweep,
    shift: StructureShift,
) -> List[EntryZone]:
    """
    Detect FVG and Order Block (OB) created during the displacement leg,
    plus secondary Inversion FVG (IFVG) and Breaker Block zones.
    """
    zones: List[EntryZone] = []
    direction = shift.direction
    leg_start = max(1, sweep.bar_index)
    leg_end = min(len(df_15m) - 2, shift.break_index + 1)

    for k in range(leg_start, leg_end):
        c_prev = df_15m.iloc[k - 1]
        c_next = df_15m.iloc[k + 1]
        if direction == "long" and float(c_next["low"]) > float(c_prev["high"]):
            zone = EntryZone("FVG", "long", float(c_prev["high"]), float(c_next["low"]), k + 1)
            if _is_zone_unmitigated(df_15m, zone, k + 2):
                zones.append(zone)
        elif direction == "short" and float(c_next["high"]) < float(c_prev["low"]):
            zone = EntryZone("FVG", "short", float(c_next["high"]), float(c_prev["low"]), k + 1)
            if _is_zone_unmitigated(df_15m, zone, k + 2):
                zones.append(zone)

    for k in range(shift.break_index - 1, max(-1, sweep.bar_index - 2), -1):
        bar = df_15m.iloc[k]
        is_opposite = (
            float(bar["close"]) < float(bar["open"])
            if direction == "long"
            else float(bar["close"]) > float(bar["open"])
        )
        if is_opposite:
            zone = EntryZone("OB", direction, float(bar["low"]), float(bar["high"]), k)
            if _is_zone_unmitigated(df_15m, zone, shift.break_index + 1):
                zones.append(zone)
            break

    scan_start = max(1, sweep.bar_index - 12)
    for k in range(scan_start, sweep.bar_index):
        c_prev = df_15m.iloc[k - 1]
        c_next = df_15m.iloc[k + 1]
        if direction == "long" and float(c_next["high"]) < float(c_prev["low"]):
            top, bottom = float(c_prev["low"]), float(c_next["high"])
            if float(df_15m["close"].iloc[shift.break_index]) > top:
                zone = EntryZone("IFVG", "long", bottom, top, shift.break_index, is_secondary=True)
                if _is_zone_unmitigated(df_15m, zone, shift.break_index + 1):
                    zones.append(zone)
        elif direction == "short" and float(c_next["low"]) > float(c_prev["high"]):
            bottom, top = float(c_prev["high"]), float(c_next["low"])
            if float(df_15m["close"].iloc[shift.break_index]) < bottom:
                zone = EntryZone("IFVG", "short", bottom, top, shift.break_index, is_secondary=True)
                if _is_zone_unmitigated(df_15m, zone, shift.break_index + 1):
                    zones.append(zone)

    sweep_bar = df_15m.iloc[sweep.bar_index]
    is_failed_ob = (
        float(sweep_bar["close"]) > float(sweep_bar["open"])
        if direction == "long"
        else float(sweep_bar["close"]) < float(sweep_bar["open"])
    )
    if is_failed_ob:
        breaker = EntryZone(
            "BREAKER",
            direction,
            float(sweep_bar["low"]),
            float(sweep_bar["high"]),
            shift.break_index,
            is_secondary=True,
        )
        if _is_zone_unmitigated(df_15m, breaker, shift.break_index + 1):
            zones.append(breaker)

    return zones


def _sort_zones(zones: List[EntryZone]) -> List[EntryZone]:
    priority = {"FVG": 0, "OB": 1, "IFVG": 2, "BREAKER": 3}
    return sorted(zones, key=lambda z: (priority[z.kind], -z.formed_index))


def find_retracement_entry(df_15m: pd.DataFrame, zones: List[EntryZone]) -> Optional[EntryZone]:
    """Return highest-priority zone currently being retested by the latest closed candle."""
    if not zones:
        return None
    curr = df_15m.iloc[-1]
    curr_high, curr_low, curr_close = float(curr["high"]), float(curr["low"]), float(curr["close"])

    for zone in _sort_zones(zones):
        if len(df_15m) - 1 <= zone.formed_index:
            continue
        overlaps = curr_low <= zone.top and curr_high >= zone.bottom
        if not overlaps:
            continue
        holds_zone = curr_close >= zone.bottom if zone.direction == "long" else curr_close <= zone.top
        if holds_zone:
            return zone
    return None


def compute_smc_sl_tp(
    direction: Direction,
    entry_price: float,
    sweep: LiquiditySweep,
    zone: EntryZone,
    opposing_pools: List[LiquidityPool],
    atr_val: float,
    min_rr: float = 2.0,
    preferred_rr: float = 3.0,
    stop_buffer_atr: float = 0.15,
) -> Optional[Tuple[float, float, float, float, float]]:
    """
    Compute Stop Loss (beyond sweep wick / OB), TP1 (minimum 1:2 RR), and TP2 (next opposite
    liquidity pool beyond TP1, or preferred 1:3 RR). Returns (sl, tp1, tp2, rr1, rr2).
    """
    buffer = max(atr_val * stop_buffer_atr, entry_price * 0.0005)
    if direction == "long":
        stop_loss = min(sweep.wick_price, zone.bottom) - buffer
        risk_dist = entry_price - stop_loss
        if risk_dist <= 0:
            return None

        tp1 = entry_price + (min_rr * risk_dist)
        pref_tp = entry_price + (preferred_rr * risk_dist)
        valid_pools = sorted([p.price for p in opposing_pools if p.price > tp1])
        tp2 = min(valid_pools, key=lambda p: abs(p - pref_tp)) if valid_pools else pref_tp
        rr1 = (tp1 - entry_price) / risk_dist
        rr2 = (tp2 - entry_price) / risk_dist
        return stop_loss, tp1, tp2, rr1, rr2

    stop_loss = max(sweep.wick_price, zone.top) + buffer
    risk_dist = stop_loss - entry_price
    if risk_dist <= 0:
        return None

    tp1 = entry_price - (min_rr * risk_dist)
    pref_tp = entry_price - (preferred_rr * risk_dist)
    valid_pools = sorted([p.price for p in opposing_pools if p.price < tp1], reverse=True)
    tp2 = min(valid_pools, key=lambda p: abs(p - pref_tp)) if valid_pools else pref_tp
    rr1 = (entry_price - tp1) / risk_dist
    rr2 = (entry_price - tp2) / risk_dist
    return stop_loss, tp1, tp2, rr1, rr2


class SmcStrategy(BaseStrategy):
    """
    Smart Money Concepts (SMC) strategy implementing:
    4H/1H Bias -> BSL/SSL Liquidity Sweep -> 15m CHoCH/BOS -> FVG/OB/IFVG/Breaker Entry.
    """

    def __init__(
        self,
        strategy_cfg: Optional[StrategyConfig] = None,
        risk_cfg: Optional[RiskConfig] = None,
    ):
        super().__init__(
            name="SMC",
            allowed_regimes=[MarketRegime.TREND, MarketRegime.RANGE, MarketRegime.SQUEEZE],
        )
        self.s_cfg = strategy_cfg or app_config.strategy
        self.r_cfg = risk_cfg or app_config.risk
        self.last_signal: Optional[SmcSignal] = None

    def evaluate(
        self,
        df_15m: pd.DataFrame,
        df_1h: Optional[pd.DataFrame] = None,
        df_4h: Optional[pd.DataFrame] = None,
        allow_pending_zone: bool = False,
    ) -> SmcSignal:
        if df_15m is None or len(df_15m) < 40:
            sig = SmcSignal(action="flat", score=0.0, htf_bias="NEUTRAL", reason="Insufficient 15m candles")
            self.last_signal = sig
            return sig

        curr_ts = df_15m["time"].iloc[-1] if "time" in df_15m.columns else None

        if self.s_cfg.smc_news_filter:
            blocked, news_reason = is_high_impact_news_window(
                curr_ts,
                blackout_windows=self.s_cfg.news_blackout_windows,
                blackout_minutes=self.s_cfg.news_blackout_minutes,
            )
            if blocked:
                sig = SmcSignal(
                    action="flat",
                    score=0.0,
                    htf_bias="NEUTRAL",
                    news_blocked=True,
                    reason=f"News blackout active: {news_reason}",
                )
                self.last_signal = sig
                return sig

        htf_bias, bias_meta = determine_htf_bias(
            df_1h,
            df_4h=df_4h,
            use_ema_filter=self.s_cfg.smc_ema_filter,
        )
        if htf_bias == "NEUTRAL":
            sig = SmcSignal(action="flat", score=0.0, htf_bias="NEUTRAL", reason="HTF bias is NEUTRAL", details=bias_meta)
            self.last_signal = sig
            return sig

        highs_15m, lows_15m = detect_swings(
            df_15m,
            left=self.s_cfg.smc_swing_left,
            right=self.s_cfg.smc_swing_right,
        )
        bsl_pools, ssl_pools = find_liquidity_pools(
            highs_15m,
            lows_15m,
            equal_tol_pct=self.s_cfg.smc_equal_tol_pct,
        )

        target_sweep_side: Literal["SSL", "BSL"] = "SSL" if htf_bias == "BULLISH" else "BSL"
        sweep_pools = ssl_pools if target_sweep_side == "SSL" else bsl_pools
        opposing_pools = bsl_pools if target_sweep_side == "SSL" else ssl_pools

        sweep = detect_liquidity_sweep(
            df_15m,
            sweep_pools,
            side=target_sweep_side,
            lookback_bars=self.s_cfg.smc_sweep_lookback,
        )
        if sweep is None:
            sig = SmcSignal(
                action="flat",
                score=0.0,
                htf_bias=htf_bias,
                reason=f"No recent {target_sweep_side} liquidity sweep",
                details=bias_meta,
            )
            self.last_signal = sig
            return sig

        in_session_sweep, sweep_sess = is_in_trading_session(sweep.time, self.s_cfg)
        in_session_now, now_sess = is_in_trading_session(curr_ts, self.s_cfg)
        session_name = sweep_sess if in_session_sweep else now_sess
        if self.s_cfg.smc_session_filter and not (in_session_sweep or in_session_now):
            sig = SmcSignal(
                action="flat",
                score=0.0,
                htf_bias=htf_bias,
                session=session_name,
                reason=f"Outside London/NY open session ({session_name})",
                details=bias_meta,
            )
            self.last_signal = sig
            return sig

        shift = detect_structure_shift(df_15m, highs_15m, lows_15m, sweep)
        if shift is None:
            sig = SmcSignal(
                action="flat",
                score=0.0,
                htf_bias=htf_bias,
                session=session_name,
                reason=f"{target_sweep_side} swept at {sweep.pool.price:.2f}; awaiting 15m CHoCH/BOS",
                details={**bias_meta, "sweep_price": sweep.pool.price},
            )
            self.last_signal = sig
            return sig

        zones = find_entry_zones(df_15m, sweep, shift)
        if not zones:
            sig = SmcSignal(
                action="flat",
                score=0.0,
                htf_bias=htf_bias,
                session=session_name,
                reason=f"15m {shift.kind} confirmed, no unmitigated FVG/OB zone",
                details={**bias_meta, "shift": shift.kind},
            )
            self.last_signal = sig
            return sig

        is_limit_mode = self.s_cfg.entry_order_type == "limit"
        touched_zone = None if is_limit_mode else find_retracement_entry(df_15m, zones)
        if touched_zone is not None:
            active_zone = touched_zone
            entry_touched = True
            entry_price = float(df_15m["close"].iloc[-1])
        elif allow_pending_zone:
            active_zone = _sort_zones(zones)[0]
            entry_touched = False
            entry_price = round((active_zone.bottom + active_zone.top) / 2.0, 2)
        else:
            sig = SmcSignal(
                action="flat",
                score=0.0,
                htf_bias=htf_bias,
                session=session_name,
                reason=f"15m {shift.kind} confirmed; awaiting retracement into FVG/OB ({len(zones)} zone(s))",
                details={**bias_meta, "shift": shift.kind, "zones_count": len(zones)},
            )
            self.last_signal = sig
            return sig

        atr_val = float(atr(df_15m, 14).iloc[-1])
        sl_tp = compute_smc_sl_tp(
            direction=shift.direction,
            entry_price=entry_price,
            sweep=sweep,
            zone=active_zone,
            opposing_pools=opposing_pools,
            atr_val=atr_val,
            min_rr=self.r_cfg.min_rr_ratio,
            preferred_rr=self.r_cfg.preferred_rr_ratio,
            stop_buffer_atr=self.s_cfg.smc_stop_buffer_atr,
        )
        if sl_tp is None:
            sig = SmcSignal(action="flat", score=0.0, htf_bias=htf_bias, session=session_name, reason="Invalid SL/TP geometry")
            self.last_signal = sig
            return sig

        stop_loss, tp1, tp2, rr1, rr2 = sl_tp
        if rr1 + 1e-6 < self.r_cfg.min_rr_ratio:
            sig = SmcSignal(
                action="flat",
                score=0.0,
                htf_bias=htf_bias,
                session=session_name,
                reason=f"RR {rr1:.2f} below minimum {self.r_cfg.min_rr_ratio:.1f}",
            )
            self.last_signal = sig
            return sig

        setup_type = f"{active_zone.kind}_{shift.kind}"
        if self.s_cfg.smc_allowed_setups:
            allowed_setups = {s.strip() for s in self.s_cfg.smc_allowed_setups.split(",") if s.strip()}
            if setup_type not in allowed_setups:
                sig = SmcSignal(action="flat", score=0.0, htf_bias=htf_bias, session=session_name, reason=f"Setup {setup_type} filtered out")
                self.last_signal = sig
                return sig

        if self.s_cfg.smc_allowed_sessions:
            allowed_sess = {s.strip().upper() for s in self.s_cfg.smc_allowed_sessions.split(",") if s.strip()}
            if session_name.upper() not in allowed_sess:
                sig = SmcSignal(action="flat", score=0.0, htf_bias=htf_bias, session=session_name, reason=f"Session {session_name} filtered out")
                self.last_signal = sig
                return sig

        if self.s_cfg.smc_blocked_hours_utc and curr_ts is not None:
            dt_now = _to_utc_datetime(curr_ts)
            blocked_hours = {int(h.strip()) for h in self.s_cfg.smc_blocked_hours_utc.split(",") if h.strip().isdigit()}
            if dt_now is not None and dt_now.hour in blocked_hours:
                sig = SmcSignal(action="flat", score=0.0, htf_bias=htf_bias, session=session_name, reason=f"UTC hour {dt_now.hour} blocked")
                self.last_signal = sig
                return sig

        raw_score = 0.70 if active_zone.is_secondary else 0.85
        score = raw_score if shift.direction == "long" else -raw_score
        retest_note = "limit midpoint" if is_limit_mode else ("retest" if entry_touched else "zone pending")
        reason_str = f"{target_sweep_side} sweep + 15m {shift.kind} + {active_zone.kind} {retest_note}"

        sig = SmcSignal(
            action=shift.direction,
            score=score,
            htf_bias=htf_bias,
            setup_type=setup_type,
            entry_price=round(entry_price, 2),
            entry_zone=[round(active_zone.bottom, 2), round(active_zone.top, 2)],
            entry_touched=entry_touched,
            stop_loss=round(stop_loss, 2),
            take_profit=round(tp1, 2),
            tp2=round(tp2, 2),
            rr_ratio=round(rr1, 2),
            rr_tp2=round(rr2, 2),
            session=session_name,
            news_blocked=False,
            reason=reason_str,
            details={
                **bias_meta,
                "sweep_pool": sweep.pool.kind,
                "sweep_level": round(sweep.pool.price, 2),
                "sweep_wick": round(sweep.wick_price, 2),
                "shift_kind": shift.kind,
                "shift_level": round(shift.broken_level, 2),
                "zone_kind": active_zone.kind,
                "zone_bottom": round(active_zone.bottom, 2),
                "zone_top": round(active_zone.top, 2),
            },
        )
        self.last_signal = sig
        return sig

    def vote(self, df_15m: pd.DataFrame, df_1h: Optional[pd.DataFrame] = None) -> float:
        sig = self.evaluate(df_15m, df_1h, allow_pending_zone=False)
        return sig.score
