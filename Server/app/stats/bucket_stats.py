"""
Bayesian Bucket Statistics with Hierarchical Shrinkage & Incremental Persistence.

Computes Beta-Binomial posteriors for P(win), 5th-95th percentile credible intervals,
shrunk win/loss payoffs from net R after costs, and conservative EV_R / ev_low_R.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import math
from pathlib import Path
import threading
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from scipy.stats import beta as _scipy_beta_dist
except ImportError:  # pragma: no cover - fallback active when scipy is absent
    _scipy_beta_dist = None

from app.config import StatsConfig, config

log = logging.getLogger("stats.bucket_stats")

RESOLVED_OUTCOMES = ("TP1_HIT", "TP2_HIT", "SL_HIT")
EXPIRED_OUTCOMES = ("EXPIRED", "INVALIDATED")


def _betacf(a: float, b: float, x: float) -> float:
    """Evaluates continued fraction for incomplete beta function (Numerical Recipes Lentz method)."""
    max_iter = 200
    eps = 3e-14
    fpmin = 1e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _beta_cdf(x: float, a: float, b: float) -> float:
    """Regularized incomplete beta function I_x(a, b) in pure Python."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_bt = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x)
    bt = math.exp(log_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def _beta_ppf_fallback(q: float, a: float, b: float) -> float:
    """Pure-Python Beta quantile fallback via bisection on regularized incomplete beta."""
    if q <= 0.0:
        return 0.0
    if q >= 1.0:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(64):
        mid = 0.5 * (lo + hi)
        if _beta_cdf(mid, a, b) < q:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def compute_beta_posterior(
    wins: float,
    non_wins: float,
    alpha0: float = 2.0,
    beta0: float = 3.0,
    lower_q: float = 0.05,
    upper_q: float = 0.95,
) -> Tuple[float, float, float, float, float]:
    """
    Compute Beta(alpha0 + wins, beta0 + non_wins) posterior parameters and
    (alpha_post, beta_post, mean, p_low, p_high) for credible bounds.
    """
    alpha_post = max(1e-6, float(alpha0) + max(0.0, float(wins)))
    beta_post = max(1e-6, float(beta0) + max(0.0, float(non_wins)))
    total = alpha_post + beta_post
    p_mean = alpha_post / total
    if _scipy_beta_dist is not None:
        p_low = float(_scipy_beta_dist.ppf(lower_q, alpha_post, beta_post))
        p_high = float(_scipy_beta_dist.ppf(upper_q, alpha_post, beta_post))
    else:
        p_low = _beta_ppf_fallback(lower_q, alpha_post, beta_post)
        p_high = _beta_ppf_fallback(upper_q, alpha_post, beta_post)
    return alpha_post, beta_post, p_mean, p_low, p_high


def compute_ev_r(p_win: float, avg_win_r: float, avg_loss_r: float) -> float:
    """Compute expected value in R: p * avg_win_R - (1 - p) * avg_loss_R."""
    p = max(0.0, min(1.0, float(p_win)))
    return p * max(0.0, float(avg_win_r)) - (1.0 - p) * max(0.0, float(avg_loss_r))


def _sig_field(signal: Dict[str, Any], field: str, default: str = "UNKNOWN") -> str:
    val = signal.get(field)
    if val in (None, "") and isinstance(signal.get("features"), dict):
        val = signal["features"].get(field)
    s = str(val).strip() if val not in (None, "") else default
    return s or default


def extract_bucket_keys(signal: Dict[str, Any]) -> List[Tuple[str, str, str, Optional[str]]]:
    """
    Return ordered hierarchical buckets as (key, dimension, label, parent_key).
    Order guarantees parents are processed before children.
    """
    setup = _sig_field(signal, "setup_type")
    session = _sig_field(signal, "session")
    regime = _sig_field(signal, "regime")
    htf_bias = _sig_field(signal, "htf_bias")

    setup_key = f"setup_type:{setup}"
    return [
        ("global", "global", "ALL", None),
        (setup_key, "setup_type", setup, "global"),
        (f"session:{session}", "session", session, "global"),
        (f"regime:{regime}", "regime", regime, "global"),
        (f"htf_bias:{htf_bias}", "htf_bias", htf_bias, "global"),
        (f"setup_x_session:{setup}|{session}", "setup_x_session", f"{setup} x {session}", setup_key),
        (f"setup_x_regime:{setup}|{regime}", "setup_x_regime", f"{setup} x {regime}", setup_key),
    ]


def _empty_counts(dimension: str, label: str, parent_key: Optional[str]) -> Dict[str, Any]:
    return {
        "dimension": dimension,
        "label": label,
        "parent_key": parent_key,
        "wins": 0,
        "losses": 0,
        "be": 0,
        "expired": 0,
        "sum_win_r": 0.0,
        "sum_loss_r": 0.0,
        "sum_net_r": 0.0,
    }


def _shrink_payoff(count: int, total_r: float, parent_val: float, strength: float) -> float:
    if count <= 0:
        return float(parent_val)
    emp = total_r / count
    w_prior = max(0.0, float(strength))
    return (count * emp + w_prior * float(parent_val)) / (count + w_prior)


class BucketStatsTracker:
    """
    Maintains hierarchical Bayesian win-rate & EV bucket stats from net R after costs.
    Thread-safe for live incremental updates and atomic JSON persistence.
    """

    def __init__(
        self,
        stats_cfg: Optional[StatsConfig] = None,
        storage_path: Optional[str | Path] = None,
        auto_load: bool = False,
    ):
        cfg = stats_cfg or config.stats
        self.prior_alpha: float = float(cfg.beta_prior_alpha)
        self.prior_beta: float = float(cfg.beta_prior_beta)
        self.shrinkage_strength: float = float(cfg.shrinkage_strength)
        self.payoff_shrinkage_strength: float = float(cfg.payoff_shrinkage_strength)
        self.min_bucket_n: int = int(cfg.min_bucket_n)
        self.be_tolerance_r: float = float(cfg.be_tolerance_r)
        self.storage_path: Path = Path(storage_path or cfg.bucket_stats_file)

        self._lock = threading.RLock()
        self._counts: Dict[str, Dict[str, Any]] = {}
        self._processed_ids: List[str] = []
        self._processed_set: set[str] = set()
        self._posteriors: Dict[str, Dict[str, Any]] = {}
        self.updated_at: Optional[str] = None

        if auto_load and self.storage_path.exists():
            self.load()

    def reset(self) -> None:
        with self._lock:
            self._counts = {}
            self._processed_ids = []
            self._processed_set = set()
            self._posteriors = {}
            self.updated_at = None

    def _accumulate_signal(self, signal: Dict[str, Any]) -> bool:
        """Accumulate a single signal into raw bucket counters. Returns True if newly added."""
        sig_id = str(signal.get("id") or "")
        if sig_id and sig_id in self._processed_set:
            return False

        status = str(signal.get("status") or signal.get("outcome") or "").upper()
        is_resolved = status in RESOLVED_OUTCOMES and signal.get("realized_r") is not None
        is_expired = status in EXPIRED_OUTCOMES
        if not is_resolved and not is_expired:
            return False

        if sig_id:
            self._processed_ids.append(sig_id)
            self._processed_set.add(sig_id)

        r_val = float(signal.get("realized_r") or 0.0) if is_resolved else 0.0
        for key, dim, label, parent_key in extract_bucket_keys(signal):
            entry = self._counts.get(key)
            if entry is None:
                entry = _empty_counts(dim, label, parent_key)
                self._counts[key] = entry

            if is_expired:
                entry["expired"] += 1
                continue

            entry["sum_net_r"] += r_val
            if r_val > self.be_tolerance_r:
                entry["wins"] += 1
                entry["sum_win_r"] += r_val
            elif r_val < -self.be_tolerance_r:
                entry["losses"] += 1
                entry["sum_loss_r"] += abs(r_val)
            else:
                entry["be"] += 1

        return True

    def _compute_single_bucket(
        self,
        key: str,
        raw: Dict[str, Any],
        parent_stats: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        wins = int(raw["wins"])
        losses = int(raw["losses"])
        be = int(raw["be"])
        n = wins + losses + be
        non_wins = losses + be

        raw_win_rate = (wins / n) if n > 0 else 0.0
        raw_avg_win_r = (raw["sum_win_r"] / wins) if wins > 0 else None
        raw_avg_loss_r = (raw["sum_loss_r"] / losses) if losses > 0 else None
        empirical_avg_net_r = (raw["sum_net_r"] / n) if n > 0 else 0.0

        # Parent priors for hierarchical shrinkage
        if parent_stats is None:
            # Global root uses Beta(prior_alpha, prior_beta)
            a0, b0 = self.prior_alpha, self.prior_beta
            fallback_win_r = raw_avg_win_r if raw_avg_win_r is not None else 1.5
            fallback_loss_r = raw_avg_loss_r if raw_avg_loss_r is not None else 1.0
            avg_win_r = fallback_win_r
            avg_loss_r = fallback_loss_r
            shrinkage_w = 0.0
        else:
            p_par = float(parent_stats["p_win"])
            strength = max(0.0, self.shrinkage_strength)
            a0 = max(1e-6, strength * p_par)
            b0 = max(1e-6, strength * (1.0 - p_par))
            avg_win_r = _shrink_payoff(
                wins, raw["sum_win_r"], float(parent_stats["avg_win_R"]), self.payoff_shrinkage_strength
            )
            avg_loss_r = _shrink_payoff(
                losses, raw["sum_loss_r"], float(parent_stats["avg_loss_R"]), self.payoff_shrinkage_strength
            )
            shrinkage_w = (strength / (n + strength)) if (n + strength) > 0 else 1.0

        alpha_post, beta_post, p_win, p_low, p_high = compute_beta_posterior(
            wins=wins,
            non_wins=non_wins,
            alpha0=a0,
            beta0=b0,
        )
        ev_r = compute_ev_r(p_win, avg_win_r, avg_loss_r)
        ev_low_r = compute_ev_r(p_low, avg_win_r, avg_loss_r)
        insufficient = n < self.min_bucket_n

        return {
            "key": key,
            "dimension": raw["dimension"],
            "label": raw["label"],
            "parent_key": raw["parent_key"],
            "n": n,
            "wins": wins,
            "losses": losses,
            "be": be,
            "expired": int(raw["expired"]),
            "raw_win_rate": round(raw_win_rate, 4),
            "p_win": round(p_win, 4),
            "p_low": round(p_low, 4),
            "p_high": round(p_high, 4),
            "alpha_post": round(alpha_post, 4),
            "beta_post": round(beta_post, 4),
            "shrinkage_weight": round(shrinkage_w, 4),
            "raw_avg_win_R": round(raw_avg_win_r, 4) if raw_avg_win_r is not None else None,
            "raw_avg_loss_R": round(raw_avg_loss_r, 4) if raw_avg_loss_r is not None else None,
            "avg_win_R": round(avg_win_r, 4),
            "avg_loss_R": round(avg_loss_r, 4),
            "empirical_avg_net_R": round(empirical_avg_net_r, 4),
            "net_R": round(float(raw["sum_net_r"]), 4),
            "ev_R": round(ev_r, 4),
            "ev_low_R": round(ev_low_r, 4),
            "insufficient_evidence": insufficient,
            "evidence_flag": "insufficient evidence" if insufficient else "OK",
        }

    def recompute(self) -> Dict[str, Dict[str, Any]]:
        """Recompute all hierarchical posteriors deterministically from raw counts."""
        with self._lock:
            post: Dict[str, Dict[str, Any]] = {}
            if not self._counts:
                self._posteriors = post
                return post

            # Level 0: global
            if "global" in self._counts:
                post["global"] = self._compute_single_bucket("global", self._counts["global"], None)

            global_stats = post.get("global")

            # Level 1: single-dimension buckets shrink toward global
            level1_dims = ("setup_type", "session", "regime", "htf_bias")
            for k, raw in sorted(self._counts.items()):
                if raw["dimension"] in level1_dims:
                    post[k] = self._compute_single_bucket(k, raw, global_stats)

            # Level 2: interaction buckets shrink toward setup_type (or global fallback)
            for k, raw in sorted(self._counts.items()):
                if raw["dimension"] in ("setup_x_session", "setup_x_regime"):
                    parent = post.get(raw.get("parent_key") or "global") or global_stats
                    post[k] = self._compute_single_bucket(k, raw, parent)

            self._posteriors = post
            self.updated_at = datetime.now(timezone.utc).isoformat()
            return {k: dict(v) for k, v in post.items()}

    def fit_from_signals(self, signals: Iterable[Dict[str, Any]], save: bool = False) -> Dict[str, Dict[str, Any]]:
        """Build bucket stats strictly from a list of closed historical signals (zero lookahead)."""
        with self._lock:
            self.reset()
            for sig in signals:
                self._accumulate_signal(sig)
            result = self.recompute()
            if save:
                self.save()
            return result

    def update_from_signal(self, signal: Dict[str, Any], save: bool = True) -> Optional[Dict[str, Dict[str, Any]]]:
        """Incrementally update bucket stats when a live signal closes."""
        with self._lock:
            added = self._accumulate_signal(signal)
            if not added:
                return None
            result = self.recompute()
            if save:
                self.save()
            return result

    def get_buckets(self, dimension: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            if not self._posteriors and self._counts:
                self.recompute()
            if dimension is None:
                return {k: dict(v) for k, v in self._posteriors.items()}
            return {k: dict(v) for k, v in self._posteriors.items() if v.get("dimension") == dimension}

    def lookup_signal_bucket(self, signal: Dict[str, Any]) -> Dict[str, Any]:
        """
        Look up hierarchical posterior estimate for a candidate signal without modifying state.
        Checks most specific setup_x_session -> setup_type -> global, computing shrinkage
        even if the exact combo has 0 historical trades.
        """
        with self._lock:
            if not self._posteriors and self._counts:
                self.recompute()

            setup = _sig_field(signal, "setup_type")
            session = _sig_field(signal, "session")
            combo_key = f"setup_x_session:{setup}|{session}"
            setup_key = f"setup_type:{setup}"

            if combo_key in self._posteriors:
                return dict(self._posteriors[combo_key])

            parent = self._posteriors.get(setup_key) or self._posteriors.get("global")
            if parent is not None:
                empty_raw = _empty_counts("setup_x_session", f"{setup} x {session}", setup_key)
                return self._compute_single_bucket(combo_key, empty_raw, parent)

            empty_global = _empty_counts("global", "ALL", None)
            return self._compute_single_bucket("global", empty_global, None)

    def to_dict(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "meta": {
                    "updated_at": self.updated_at,
                    "prior_alpha": self.prior_alpha,
                    "prior_beta": self.prior_beta,
                    "shrinkage_strength": self.shrinkage_strength,
                    "payoff_shrinkage_strength": self.payoff_shrinkage_strength,
                    "min_bucket_n": self.min_bucket_n,
                    "be_tolerance_r": self.be_tolerance_r,
                    "processed_count": len(self._processed_ids),
                },
                "processed_ids": list(self._processed_ids),
                "raw_counts": {k: dict(v) for k, v in self._counts.items()},
                "buckets": {k: dict(v) for k, v in self._posteriors.items()},
            }

    def save(self, path: Optional[str | Path] = None) -> Path:
        target = Path(path or self.storage_path)
        with self._lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = self.to_dict()
            tmp = target.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(target)
        return target

    def load(self, path: Optional[str | Path] = None) -> bool:
        target = Path(path or self.storage_path)
        if not target.exists():
            return False
        with self._lock:
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
                meta = data.get("meta") or {}
                self.prior_alpha = float(meta.get("prior_alpha", self.prior_alpha))
                self.prior_beta = float(meta.get("prior_beta", self.prior_beta))
                self.shrinkage_strength = float(meta.get("shrinkage_strength", self.shrinkage_strength))
                self.payoff_shrinkage_strength = float(
                    meta.get("payoff_shrinkage_strength", self.payoff_shrinkage_strength)
                )
                self.min_bucket_n = int(meta.get("min_bucket_n", self.min_bucket_n))
                self.be_tolerance_r = float(meta.get("be_tolerance_r", self.be_tolerance_r))
                self._processed_ids = list(data.get("processed_ids") or [])
                self._processed_set = set(self._processed_ids)
                self._counts = {k: dict(v) for k, v in (data.get("raw_counts") or {}).items()}
                self._posteriors = {k: dict(v) for k, v in (data.get("buckets") or {}).items()}
                self.updated_at = meta.get("updated_at")
                if not self._posteriors and self._counts:
                    self.recompute()
                return True
            except Exception as e:
                log.warning("Failed to load bucket stats from %s: %s", target, e)
                return False

    def format_table(self) -> str:
        """Render human-readable table grouped by bucket dimension with credible intervals."""
        buckets = self.get_buckets()
        if not buckets:
            return "(No bucket statistics recorded)"

        dim_order = [
            ("global", "GLOBAL"),
            ("setup_type", "SETUP TYPE"),
            ("session", "SESSION"),
            ("regime", "REGIME"),
            ("htf_bias", "HTF BIAS"),
            ("setup_x_session", "SETUP x SESSION"),
            ("setup_x_regime", "SETUP x REGIME"),
        ]
        lines = [
            f"BAYESIAN BUCKET STATS | Prior: Beta({self.prior_alpha:g}, {self.prior_beta:g}) | "
            f"Shrink M={self.shrinkage_strength:g} (payoff M_r={self.payoff_shrinkage_strength:g}) | "
            f"Insufficient if n < {self.min_bucket_n}",
            "=" * 124,
            f"{'Bucket':<28} {'n':>4} {'W/L/BE':>10} {'RawWR':>6} {'P(win)':>7} {'CI [5%, 95%]':>17} "
            f"{'AvgW':>6} {'AvgL':>6} {'EV_R':>7} {'ev_low':>7}  {'Evidence'}",
            "-" * 124,
        ]
        for dim, title in dim_order:
            rows = [v for v in buckets.values() if v.get("dimension") == dim]
            if not rows:
                continue
            rows.sort(key=lambda r: (-int(r["n"]), -float(r["ev_R"])))
            lines.append(f"[{title}]")
            for b in rows:
                wlb = f"{b['wins']}/{b['losses']}/{b['be']}"
                ci = f"[{b['p_low']*100:4.1f}%, {b['p_high']*100:4.1f}%]"
                lines.append(
                    f"  {b['label']:<26} {b['n']:>4} {wlb:>10} {b['raw_win_rate']*100:>5.1f}% "
                    f"{b['p_win']*100:>6.1f}% {ci:>17} {b['avg_win_R']:>6.2f} {b['avg_loss_R']:>6.2f} "
                    f"{b['ev_R']:>+7.3f} {b['ev_low_R']:>+7.3f}  {b['evidence_flag']}"
                )
        lines.append("=" * 124)
        return "\n".join(lines)


def build_training_bucket_stats(
    symbol: str = "ETHUSD",
    days: int = 365,
    train_months: int = 8,
    total_months: int = 12,
    save: bool = True,
    max_cost_r: Optional[float] = None,
    entry_order_type: Optional[str] = None,
) -> Tuple[BucketStatsTracker, Dict[str, Any]]:
    """
    Compute Bayesian bucket statistics strictly on the training slice (default: first 8/12 months
    of 365d data, keeping the final 4 months untouched out-of-sample).
    """
    from dataclasses import replace
    import pandas as pd
    from app.backtest import Backtester, DEFAULT_CACHE_DIR

    cache_15m = DEFAULT_CACHE_DIR / f"{symbol}_15m_{days}d.csv"
    cache_1h = DEFAULT_CACHE_DIR / f"{symbol}_1h_{days}d.csv"
    if not cache_15m.exists() or not cache_1h.exists():
        raise FileNotFoundError(
            f"Cached candles not found ({cache_15m}, {cache_1h}). Run `python -m app.backtest --symbol {symbol} --days {days}` first."
        )

    df_15m = pd.read_csv(cache_15m).sort_values("time").drop_duplicates("time").reset_index(drop=True)
    df_1h = pd.read_csv(cache_1h).sort_values("time").drop_duplicates("time").reset_index(drop=True)

    t_min, t_max = int(df_15m["time"].min()), int(df_15m["time"].max())
    ratio = max(0.1, min(0.95, float(train_months) / float(total_months)))
    split_ts = int(t_min + (t_max - t_min) * ratio)

    df15_train = df_15m[df_15m["time"] < split_ts].reset_index(drop=True)
    df1h_train = df_1h[df_1h["time"] < split_ts].reset_index(drop=True)

    s_cfg = replace(
        config.strategy,
        symbol=symbol,
        entry_order_type=(entry_order_type or config.strategy.entry_order_type),
    )
    r_cfg = replace(
        config.risk,
        max_cost_r=(config.risk.max_cost_r if max_cost_r is None else float(max_cost_r)),
    )

    bt = Backtester(df_15m=df15_train, df_1h=df1h_train, strategy_cfg=s_cfg, risk_cfg=r_cfg)
    bt_res = bt.run()

    tracker = BucketStatsTracker(config.stats, auto_load=False)
    tracker.fit_from_signals(bt_res.get("signals") or [], save=save)

    meta = {
        "symbol": symbol,
        "train_start_utc": datetime.fromtimestamp(t_min, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "train_end_utc": datetime.fromtimestamp(split_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "untouched_test_end_utc": datetime.fromtimestamp(t_max, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "train_bars_15m": len(df15_train),
        "train_signals": bt_res.get("total_signals", 0),
        "train_resolved_trades": bt_res.get("total_trades", 0),
        "entry_order_type": s_cfg.entry_order_type,
        "max_cost_r": r_cfg.max_cost_r,
    }
    return tracker, meta


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Compute training-only Bayesian bucket stats.")
    parser.add_argument("--symbol", default=config.strategy.symbol)
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--train-months", type=int, default=8)
    parser.add_argument("--total-months", type=int, default=12)
    parser.add_argument("--entry", default=None, help="Override entry_order_type (market/limit)")
    parser.add_argument("--max-cost-r", type=float, default=None, help="Override max_cost_r")
    parser.add_argument("--no-save", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    tr, info = build_training_bucket_stats(
        symbol=args.symbol,
        days=args.days,
        train_months=args.train_months,
        total_months=args.total_months,
        save=not args.no_save,
        max_cost_r=args.max_cost_r,
        entry_order_type=args.entry,
    )
    print(
        f"Training Window: {info['train_start_utc']} -> {info['train_end_utc']} "
        f"({info['train_bars_15m']} 15m bars | Test untouched until {info['untouched_test_end_utc']})"
    )
    print(
        f"Config: entry={info['entry_order_type']} | max_cost_r={info['max_cost_r']} | "
        f"Signals={info['train_signals']} | Resolved={info['train_resolved_trades']}"
    )
    print(tr.format_table())
    if not args.no_save:
        print(f"Saved bucket stats to {tr.storage_path}")

