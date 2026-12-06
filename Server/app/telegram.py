"""
Telegram Bot API Notifier for Phase 1 Signal-Only Mode.
Rate-limited to at most 1 message per second, timeout-protected, and fail-safe.
"""
from datetime import datetime, timedelta, timezone
import logging
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple
import requests

from app.config import config

log = logging.getLogger("telegram")

_IST = timezone(timedelta(hours=5, minutes=30))


def _format_datetime(ts: Optional[Any] = None) -> str:
    """Format timestamp as readable date & time in IST and UTC."""
    try:
        dt_utc = (
            datetime.fromtimestamp(float(ts), tz=timezone.utc)
            if ts is not None
            else datetime.now(timezone.utc)
        )
    except Exception:
        dt_utc = datetime.now(timezone.utc)
    dt_ist = dt_utc.astimezone(_IST)
    return f"{dt_ist.strftime('%Y-%m-%d %I:%M %p IST')} ({dt_utc.strftime('%H:%M UTC')})"


def _fmt_price(value: float) -> str:
    v = float(value)
    if abs(v) >= 10000 and v.is_integer():
        return f"{v:,.0f}"
    return f"{v:,.2f}"


def _asset_label(sig: Dict[str, Any]) -> str:
    sym = str(sig.get("symbol") or config.strategy.symbol or "ETHUSD").upper()
    for quote in ("USDT", "USDC", "USD"):
        if sym.endswith(quote) and len(sym) > len(quote):
            return sym[: -len(quote)]
    return sym


class TelegramNotifier:
    def __init__(self, min_interval_seconds: float = 1.05):
        self.min_interval = min_interval_seconds
        self._lock = threading.Lock()
        self._last_sent_at = 0.0
        self._detected_chat_id: str = ""

    @property
    def bot_token(self) -> str:
        return os.getenv("TELEGRAM_BOT_TOKEN", config.telegram.bot_token).strip()

    @property
    def chat_id(self) -> str:
        env_id = os.getenv("TELEGRAM_CHAT_ID", config.telegram.chat_id).strip()
        return env_id or self._detected_chat_id

    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def detect_chat_id(self, timeout: float = 8.0) -> str:
        """Query Telegram getUpdates to find the latest chat_id if TELEGRAM_CHAT_ID is unset."""
        if not self.bot_token:
            return ""
        try:
            url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates"
            res = requests.get(url, timeout=timeout)
            if res.status_code == 200:
                updates = res.json().get("result", [])
                for upd in reversed(updates):
                    msg = upd.get("message") or upd.get("edited_message") or upd.get("channel_post") or {}
                    chat = msg.get("chat") or {}
                    if chat.get("id") is not None:
                        self._detected_chat_id = str(chat["id"])
                        return self._detected_chat_id
        except Exception as e:
            log.warning("Telegram getUpdates failed: %s", e)
        return ""

    def send_message(self, text: str, timeout: float = 10.0) -> Tuple[bool, str]:
        """
        Send a message via Telegram Bot API sendMessage endpoint.
        Enforces >= 1s interval between sends and catches all errors safely.
        """
        if not self.bot_token:
            msg = "TELEGRAM_BOT_TOKEN is not set in Environment (.env / Render Environment)."
            log.debug(msg)
            return False, msg
        if not self.chat_id:
            self.detect_chat_id(timeout=timeout)
        if not self.chat_id:
            msg = "TELEGRAM_CHAT_ID missing: open t.me/VinithEthereumBot, send /start, or set TELEGRAM_CHAT_ID in Environment."
            log.debug(msg)
            return False, msg

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        final_text = text if "Time:" in text else f"{text}\nTime: {_format_datetime()}"
        payload = {
            "chat_id": self.chat_id,
            "text": final_text,
            "disable_web_page_preview": True,
        }

        with self._lock:
            elapsed = time.monotonic() - self._last_sent_at
            if elapsed < self.min_interval:
                time.sleep(self.min_interval - elapsed)

            try:
                res = requests.post(url, json=payload, timeout=timeout)
                self._last_sent_at = time.monotonic()
                if res.status_code == 200:
                    data = res.json()
                    if data.get("ok"):
                        log.info("Telegram alert delivered.")
                        return True, "Sent successfully"
                    err = data.get("description", "Unknown Telegram API error")
                    log.warning("Telegram API returned ok=false: %s", err)
                    return False, err

                err_detail = res.text[:200]
                log.warning("Telegram HTTP %d: %s", res.status_code, err_detail)
                if res.status_code == 400 and "chat not found" in err_detail.lower():
                    return (
                        False,
                        "Chat not found — open https://t.me/VinithEthereumBot in Telegram and send /start first, then retry.",
                    )
                return False, f"HTTP {res.status_code}: {err_detail}"
            except Exception as e:
                self._last_sent_at = time.monotonic()
                log.warning("Telegram send exception (non-fatal): %s", e)
                return False, str(e)

    @staticmethod
    def format_new_signal(sig: Dict[str, Any]) -> str:
        direction = str(sig.get("direction", "LONG")).upper()
        emoji = "🟢" if direction == "LONG" else "🔴"
        entry = _fmt_price(sig.get("entry_price", 0.0))
        sl = _fmt_price(sig.get("stop_loss", 0.0))
        tp1 = _fmt_price(sig.get("tp1", 0.0))
        tp2 = _fmt_price(sig.get("tp2", 0.0))
        rr = float(sig.get("rr_ratio", 2.0))
        reason = sig.get("reason", "SMC setup")
        tf = sig.get("timeframe", "15m")
        zone = sig.get("entry_zone")
        zone_line = (
            f"\nZone: {_fmt_price(zone[0])} - {_fmt_price(zone[1])} ({tf})"
            if isinstance(zone, (list, tuple)) and len(zone) == 2
            else f"\nTF: {tf}"
        )
        asset = _asset_label(sig)
        return (
            f"{emoji} {asset} {direction}\n"
            f"Entry: {entry}\n"
            f"SL: {sl}\n"
            f"TP1: {tp1} | TP2: {tp2}\n"
            f"RR: 1:{rr:.1f}\n"
            f"Reason: {reason}"
            f"{zone_line}\n"
            f"Time: {_format_datetime(sig.get('created_ts'))}"
        )

    @staticmethod
    def format_followup(sig: Dict[str, Any], event: str, detail: str = "") -> str:
        direction = str(sig.get("direction", "LONG")).upper()
        sig_id = sig.get("id", "")
        labels = {
            "ENTRY_TOUCHED": "🎯 ENTRY ZONE TOUCHED",
            "TP1_HIT": "✅ TP1 HIT",
            "TP2_HIT": "🏆 TP2 HIT (FULL TARGET)",
            "SL_HIT": "🛑 STOP LOSS HIT",
            "INVALIDATED": "⚠️ SIGNAL INVALIDATED",
            "EXPIRED": "⌛ SIGNAL EXPIRED",
        }
        header = labels.get(event, f"ℹ️ {event}")
        realized = sig.get("realized_r")
        r_line = f"\nResult: {realized:+.2f}R" if realized is not None and event in ("TP1_HIT", "TP2_HIT", "SL_HIT") else ""
        detail_line = f"\nDetail: {detail}" if detail else ""
        event_ts = sig.get("closed_ts") or sig.get("tp1_hit_ts") or sig.get("entry_touched_ts")
        asset = _asset_label(sig)
        return (
            f"{header}\n"
            f"{asset} {direction} | Entry: {_fmt_price(sig.get('entry_price', 0.0))} | SL: {_fmt_price(sig.get('stop_loss', 0.0))}"
            f"{r_line}{detail_line}\n"
            f"Time: {_format_datetime(event_ts)}\n"
            f"ID: {sig_id}"
        )


telegram_notifier = TelegramNotifier()
