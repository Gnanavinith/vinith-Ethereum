"""
Risk Manager: fixed-percent position sizing, sweep/OB stops, liquidity-pool targets,
daily loss cap, drawdown kill switch, and consecutive-loss cooldown (no martingale).
"""
import logging
from app.config import RiskConfig

log = logging.getLogger("risk")


class RiskManager:
    def __init__(self, cfg: RiskConfig, initial_equity: float = 10000.0):
        self.cfg = cfg
        self.equity = initial_equity
        self.starting_equity = initial_equity
        self.peak_equity = initial_equity
        self.daily_pnl = 0.0
        self.consecutive_losses = 0
        self.is_halted = False
        self.halt_reason = ""

    def update_equity(self, current_equity: float):
        self.equity = current_equity
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity

        drawdown_pct = (self.peak_equity - self.equity) / self.peak_equity if self.peak_equity > 0 else 0.0
        if drawdown_pct >= self.cfg.max_drawdown_pct:
            self.is_halted = True
            self.halt_reason = f"Max drawdown hit: {drawdown_pct*100:.2f}% >= {self.cfg.max_drawdown_pct*100}%"
            log.critical("KILL SWITCH TRIGGERED: %s", self.halt_reason)

        daily_loss_pct = -self.daily_pnl / self.starting_equity if self.starting_equity > 0 else 0
        if daily_loss_pct >= self.cfg.daily_loss_cap_pct:
            self.is_halted = True
            self.halt_reason = f"Daily loss cap hit: {daily_loss_pct*100:.2f}% >= {self.cfg.daily_loss_cap_pct*100}%"
            log.critical("KILL SWITCH TRIGGERED: %s", self.halt_reason)

    def check_gates(self) -> tuple[bool, str]:
        if self.is_halted:
            return False, f"Risk Halt Active: {self.halt_reason}"
        if self.consecutive_losses >= self.cfg.cooldown_bars:
            return False, f"Cooldown active after {self.consecutive_losses} consecutive losses"
        return True, "OK"

    def _contracts_from_stop_distance(self, equity: float, sl_distance: float) -> int:
        """Compute fixed-fractional contracts (default 0.01 ETH/contract for ETHUSD) from stop distance."""
        if sl_distance <= 0 or equity <= 0:
            return 0
        risk_amount = equity * self.cfg.risk_per_trade_pct
        contract_unit = getattr(self.cfg, "contract_value", 0.01) or 0.01
        risk_per_contract = contract_unit * sl_distance
        if risk_per_contract <= 0:
            return 0
        num_contracts = int(risk_amount / risk_per_contract)
        return max(1, num_contracts)

    def calculate_smc_position_size(
        self,
        entry_price: float,
        stop_loss_price: float,
        take_profit_price: float,
        equity: float,
        side: str,
    ) -> tuple[int, float, float]:
        """
        Fixed-percent risk sizing using SMC sweep/OB stop loss and liquidity-pool take profit.
        Enforces minimum RR (default 1:2). Never increases size after losses.
        """
        if entry_price <= 0 or stop_loss_price <= 0 or take_profit_price <= 0:
            return 0, 0.0, 0.0

        is_long = side.lower() == "long"
        sl_distance = (entry_price - stop_loss_price) if is_long else (stop_loss_price - entry_price)
        tp_distance = (take_profit_price - entry_price) if is_long else (entry_price - take_profit_price)

        if sl_distance <= 0 or tp_distance <= 0:
            return 0, 0.0, 0.0

        rr = tp_distance / sl_distance
        if rr + 1e-6 < self.cfg.min_rr_ratio:
            return 0, 0.0, 0.0

        num_contracts = self._contracts_from_stop_distance(equity, sl_distance)
        return num_contracts, stop_loss_price, take_profit_price

    def calculate_position_size(self, price: float, atr_value: float, equity: float) -> tuple[int, float, float]:
        """
        ATR-based fixed-fractional risk sizing fallback (minimum 1:2 RR: 1.5x ATR SL, 3.0x ATR TP).
        """
        sl_distance = 1.5 * atr_value
        if sl_distance <= 0 or price <= 0:
            return 0, 0.0, 0.0

        num_contracts = self._contracts_from_stop_distance(equity, sl_distance)
        stop_loss_price = price - sl_distance
        take_profit_price = price + (max(3.0, 1.5 * self.cfg.min_rr_ratio) * atr_value)

        return num_contracts, stop_loss_price, take_profit_price

    def record_trade_result(self, pnl: float):
        self.daily_pnl += pnl
        self.update_equity(self.equity + pnl)
        if pnl < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0
