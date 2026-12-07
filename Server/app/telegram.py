"""
Telegram Bot API Notifier for Phase 1 Signal-Only Mode.
Supports subscribe-on-/start (via webhook + MongoDB/JSON store), comma-separated seed IDs,
multi-chat broadcasting, rate limiting, and fail-safe delivery.
"""
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple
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
    def __init__(self, min_interval_seconds: float = 1.05, subscribers_file: Optional[str] = None):
        self.min_interval = min_interval_seconds
        self._lock = threading.Lock()
        self._last_sent_at = 0.0
        self._detected_chat_id: str = ""
        self._subscribers_path = Path(subscribers_file or config.telegram.subscribers_file)
        self._subscribers: List[str] = []
        self._load_subscribers()

    @property
    def bot_token(self) -> str:
        return os.getenv("TELEGRAM_BOT_TOKEN", config.telegram.bot_token).strip()

    @property
    def chat_id(self) -> str:
        ids = self.get_target_chat_ids()
        return ",".join(ids)

    def _parse_env_chat_ids(self) -> List[str]:
        raw = os.getenv("TELEGRAM_CHAT_ID", config.telegram.chat_id).strip()
        if not raw:
            return []
        return [tok.strip() for tok in re.split(r"[\s,;]+", raw) if tok.strip()]

    def _load_subscribers(self) -> None:
        if not self._subscribers_path.exists():
            self._subscribers = []
            return
        try:
            data = json.loads(self._subscribers_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self._subscribers = [str(x).strip() for x in data if str(x).strip()]
        except Exception as e:
            log.warning("Could not load Telegram subscribers file %s: %s", self._subscribers_path, e)
            self._subscribers = []

    def _save_subscribers(self) -> None:
        try:
            self._subscribers_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._subscribers_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._subscribers, indent=2), encoding="utf-8")
            tmp.replace(self._subscribers_path)
        except Exception as e:
            log.warning("Could not save Telegram subscribers file %s: %s", self._subscribers_path, e)

    def add_subscriber(self, chat_id: Any) -> bool:
        cid = str(chat_id).strip()
        if not cid:
            return False
        with self._lock:
            is_new = cid not in self._subscribers
            if is_new:
                self._subscribers.append(cid)
                self._save_subscribers()
            return is_new

    def remove_subscriber(self, chat_id: Any) -> bool:
        cid = str(chat_id).strip()
        if not cid:
            return False
        with self._lock:
            if cid in self._subscribers:
                self._subscribers = [x for x in self._subscribers if x != cid]
                self._save_subscribers()
                return True
            return False

    def merge_subscribers(self, chat_ids: Iterable[Any]) -> None:
        with self._lock:
            changed = False
            for item in chat_ids:
                cid = str(item).strip()
                if cid and cid not in self._subscribers:
                    self._subscribers.append(cid)
                    changed = True
            if changed:
                self._save_subscribers()

    def get_target_chat_ids(self) -> List[str]:
        seen = set()
        out: List[str] = []
        with self._lock:
            candidates = self._parse_env_chat_ids() + list(self._subscribers)
            if self._detected_chat_id:
                candidates.append(self._detected_chat_id)
        for cid in candidates:
            if cid and cid not in seen:
                seen.add(cid)
                out.append(cid)
        return out

    def is_configured(self) -> bool:
        return bool(self.bot_token and self.get_target_chat_ids())

    def detect_chat_id(self, timeout: float = 8.0) -> str:
        """Query Telegram getUpdates to find the latest chat_id if no target chats exist."""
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

    def send_to_chat(self, chat_id: Any, text: str, timeout: float = 10.0) -> Tuple[bool, str]:
        """Send a single message to a specific chat_id via Telegram Bot API."""
        if not self.bot_token:
            return False, "TELEGRAM_BOT_TOKEN is not set in Environment (.env / Render Environment)."
        cid = str(chat_id).strip()
        if not cid:
            return False, "Empty chat_id"

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": cid,
            "text": text,
            "disable_web_page_preview": True,
        }
        try:
            res = requests.post(url, json=payload, timeout=timeout)
            if res.status_code == 200:
                data = res.json()
                if data.get("ok"):
                    return True, "Sent successfully"
                return False, data.get("description", "Unknown Telegram API error")

            err_detail = res.text[:200]
            log.warning("Telegram HTTP %d for chat %s: %s", res.status_code, cid, err_detail)
            if res.status_code == 400 and "chat not found" in err_detail.lower():
                return (
                    False,
                    f"Chat {cid} not found — open https://t.me/VinithEthereumBot in Telegram and send /start first.",
                )
            return False, f"HTTP {res.status_code}: {err_detail}"
        except Exception as e:
            log.warning("Telegram send exception for chat %s (non-fatal): %s", cid, e)
            return False, str(e)

    def send_message(self, text: str, timeout: float = 10.0) -> Tuple[bool, str]:
        """
        Broadcast a message to all configured & subscribed Telegram chats.
        Rate-limited and fail-safe per recipient.
        """
        if not self.bot_token:
            msg = "TELEGRAM_BOT_TOKEN is not set in Environment (.env / Render Environment)."
            log.debug(msg)
            return False, msg

        targets = self.get_target_chat_ids()
        if not targets:
            self.detect_chat_id(timeout=timeout)
            targets = self.get_target_chat_ids()
        if not targets:
            msg = "No Telegram subscribers yet: open t.me/VinithEthereumBot, send /start, or set TELEGRAM_CHAT_ID."
            log.debug(msg)
            return False, msg

        final_text = text if "Time:" in text else f"{text}\nTime: {_format_datetime()}"
        ok_count = 0
        errors: List[str] = []

        with self._lock:
            elapsed = time.monotonic() - self._last_sent_at
            if elapsed < self.min_interval:
                time.sleep(self.min_interval - elapsed)

            for idx, cid in enumerate(targets):
                if idx > 0:
                    time.sleep(0.05)
                ok, detail = self.send_to_chat(cid, final_text, timeout=timeout)
                if ok:
                    ok_count += 1
                else:
                    errors.append(f"{cid}: {detail}")

            self._last_sent_at = time.monotonic()

        if ok_count > 0:
            log.info("Telegram alert delivered to %d/%d chat(s).", ok_count, len(targets))
            if len(targets) == 1:
                return True, "Sent successfully"
            return True, f"Delivered to {ok_count}/{len(targets)} chat(s)"

        return False, errors[0] if errors else "Failed to deliver Telegram message"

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
