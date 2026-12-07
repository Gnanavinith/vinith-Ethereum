"""
Main FastAPI application for Complete Trade Auto — Phase 1: Signal-Only Mode (ETHUSD).
Analyses Delta Exchange India read-only ETHUSD (configurable via TRADING_SYMBOL) market data via SMC,
logs signals + performance stats, pushes updates via WebSocket, and sends Telegram alerts.
Order placement is hard-disabled via EXECUTION_ENABLED=false.
"""
import os
import sys

# Ensure 'Server' root is in sys.path regardless of execution directory
_server_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _server_dir not in sys.path:
    sys.path.insert(0, _server_dir)

import asyncio
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from app.config import config
from app.delta_client import make_delta_client
from app.signal_engine import SignalOnlyEngine
from app.backtest import Backtester, compute_cost_diagnostics
from app.telegram import telegram_notifier
from app.db import (
    connect_mongo,
    close_mongo,
    save_signal_to_db,
    get_signals_from_db,
    upsert_telegram_subscriber,
    remove_telegram_subscriber,
    get_telegram_subscribers,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("main")

# Force paper/read-only client in Phase 1
client = make_delta_client(config.delta)
signal_engine = SignalOnlyEngine(config, client)

log.info(
    "Phase 1 Signal-Only Mode active | Delta env=%s base_url=%s execution_enabled=%s telegram_configured=%s",
    config.delta.env,
    config.delta.base_url,
    config.execution_enabled,
    telegram_notifier.is_configured(),
)

_ws_clients: list[WebSocket] = []
engine_task: asyncio.Task | None = None
_started_at: float = time.time()
_last_cycle_at: float | None = None


async def _persist_if_signal(cycle_result: dict):
    sig = cycle_result.get("signal")
    if sig and cycle_result.get("action") in (
        "new_signal",
        "signal_tp1_hit",
        "signal_tp2_hit",
        "signal_sl_hit",
        "signal_invalidated",
        "signal_expired",
        "monitoring_active",
    ):
        await save_signal_to_db(sig)


async def signal_loop():
    log.info("Starting SignalOnlyEngine background loop (read-only %s)...", config.strategy.symbol)
    try:
        signal_engine.initialize()
    except Exception as e:
        log.error("Signal engine initialization error: %s", e)

    while True:
        try:
            cycle_result = signal_engine.run_cycle()
            global _last_cycle_at
            _last_cycle_at = time.time()
            log.info("Signal cycle: action=%s reason=%s", cycle_result.get("action"), cycle_result.get("reason", ""))
            await _persist_if_signal(cycle_result)
            await _broadcast({"type": "signal_update", "result": cycle_result})
        except Exception as e:
            log.error("Error in signal loop: %s", e)

        await asyncio.sleep(60)


async def _broadcast(payload: dict):
    dead = []
    for ws in _ws_clients:
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        if ws in _ws_clients:
            _ws_clients.remove(ws)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await connect_mongo()
    # Hydrate local signal logger from MongoDB if available
    try:
        db_sigs = await get_signals_from_db(200)
        existing_ids = {s.get("id") for s in signal_engine.signal_logger.list_signals(500)}
        for s in reversed(db_sigs):
            if s.get("id") and s.get("id") not in existing_ids:
                signal_engine.signal_logger.upsert_signal(s)
    except Exception as e:
        log.warning("Could not hydrate signals from MongoDB: %s", e)

    # Hydrate Telegram subscribers from MongoDB & ensure env seed IDs are persisted
    try:
        db_subs = await get_telegram_subscribers()
        telegram_notifier.merge_subscribers([s.get("chat_id") for s in db_subs if s.get("chat_id")])
        for seed_id in telegram_notifier._parse_env_chat_ids():
            await upsert_telegram_subscriber(seed_id, {"chat_type": "seed", "subscribed_ts": int(time.time())})
    except Exception as e:
        log.warning("Could not hydrate Telegram subscribers from MongoDB: %s", e)

    global engine_task
    engine_task = asyncio.create_task(signal_loop())
    yield
    if engine_task:
        engine_task.cancel()
    await close_mongo()


app = FastAPI(title="Complete Trade Auto — Phase 1 Signal-Only SMC Engine", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
        "http://localhost:3000",
        "https://vinith-ethereum.onrender.com",
        "https://cerulean-pastelito-d34ce8.netlify.app",
        "*",
    ],
    allow_origin_regex=r"https://.*\.netlify\.app|https://.*\.onrender\.com",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/privacy", response_class=HTMLResponse)
def privacy_policy():
    return """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Privacy Policy - Complete Trade Auto</title>
        <style>
            body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; line-height: 1.6; color: #333; max-width: 800px; margin: 40px auto; padding: 0 20px; background: #f9fafb; }
            .container { background: #fff; padding: 40px; border: 1px solid #e5e7eb; border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
            h1 { font-size: 28px; margin-bottom: 8px; color: #111; }
            h2 { font-size: 18px; margin-top: 24px; color: #1f2937; }
            p, li { font-size: 14px; color: #4b5563; }
        </style>
    </head>
    <body>
        <div class="container">
            <h1>Privacy Policy</h1>
            <p>Welcome to <strong>Complete Trade Auto</strong>. In Phase 1 (Signal-Only Mode), the system uses read-only Ethereum (ETHUSD) market data to deliver SMC trade signals via Telegram and the web dashboard without executing any exchange orders.</p>
        </div>
    </body>
    </html>
    """


@app.api_route("/", methods=["GET", "HEAD"])
@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    now = time.time()
    loop_stopped = engine_task is not None and engine_task.done()
    stale_cycle = (
        (_last_cycle_at is not None and (now - _last_cycle_at) > 1200)
        or (engine_task is not None and _last_cycle_at is None and (now - _started_at) > 1200)
    )
    if loop_stopped or stale_cycle:
        return JSONResponse(
            status_code=503,
            content={
                "status": "stalled",
                "mode": "SIGNAL_ONLY",
                "execution_enabled": config.execution_enabled,
                "loop_stopped": loop_stopped,
                "seconds_since_last_cycle": round(now - (_last_cycle_at or _started_at), 1),
            },
        )
    return {
        "status": "ok",
        "mode": "SIGNAL_ONLY",
        "execution_enabled": config.execution_enabled,
        "env": config.delta.env,
        "symbol": signal_engine.symbol,
        "telegram_configured": telegram_notifier.is_configured(),
        "seconds_since_last_cycle": round(now - _last_cycle_at, 1) if _last_cycle_at else None,
    }


@app.get("/status")
def get_status():
    active_signal = signal_engine.signal_logger.get_active_signal()
    latest_signal = signal_engine.signal_logger.get_latest_signal()
    stats = signal_engine.signal_logger.compute_stats()

    manual_amt = float(os.getenv("MANUAL_AMOUNT", config.manual_amount))
    manual_ccy = os.getenv("MANUAL_AMOUNT_CURRENCY", config.manual_amount_currency).strip().upper() or "INR"
    account_balance = {
        "source": "env_manual",
        "amount": manual_amt,
        "currency": manual_ccy,
        "usd": manual_amt if manual_ccy == "USD" else config.reference_balance_usd,
        "inr": manual_amt if manual_ccy == "INR" else config.reference_balance_inr,
    }
    if config.show_delta_balance and config.delta.api_key and config.delta.api_secret:
        try:
            bals = client.get_wallet_balances()
            usd_bal = next(
                (b for b in bals if (b.get("asset_symbol") or b.get("asset") or "").upper() in ("USD", "USDT", "USDC")),
                None,
            )
            if usd_bal is not None:
                usd_val = round(float(usd_bal.get("balance", 0.0)), 4)
                inr_val = round(float(usd_bal.get("balance_inr", 0.0)), 2)
                account_balance = {
                    "source": "delta_live",
                    "amount": usd_val,
                    "currency": "USD",
                    "usd": usd_val,
                    "inr": inr_val,
                }
        except Exception:
            pass

    target_sig = active_signal or latest_signal
    bucket_estimate = None
    if target_sig and signal_engine.bucket_stats is not None:
        try:
            bucket_estimate = signal_engine.bucket_stats.lookup_signal_bucket(target_sig)
        except Exception:
            bucket_estimate = None

    return {
        "mode": "SIGNAL_ONLY",
        "execution_enabled": config.execution_enabled,
        "symbol": signal_engine.symbol,
        "price": signal_engine.last_price,
        "active_signal": active_signal,
        "latest_signal": latest_signal,
        "bucket_estimate": bucket_estimate,
        "stats": stats,
        "smc": signal_engine.smc_strategy.last_signal.to_dict() if signal_engine.smc_strategy.last_signal else None,
        "diagnostic": signal_engine.last_diagnostic,
        "telegram_configured": telegram_notifier.is_configured(),
        "cooldown_until_ts": signal_engine.last_cooldown_until_ts,
        "seconds_since_last_cycle": round(time.time() - _last_cycle_at, 1) if _last_cycle_at else None,
        "account_balance": account_balance,
    }


@app.get("/config")
def get_config():
    """Return active Phase 1 Signal-Only SMC configuration (no martingale, execution disabled)."""
    return {
        "mode": "SIGNAL_ONLY",
        "execution_enabled": config.execution_enabled,
        "signal": {
            "symbol": signal_engine.symbol,
            "timeframe": config.strategy.timeframe,
            "ema_fast": 9,
            "ema_slow": 21,
            "ema_filter": config.strategy.smc_ema_filter,
        },
        "smc": {
            "bias_timeframes": ["4H", "1H"],
            "entry_timeframe": config.strategy.timeframe,
            "entry_zones": ["FVG", "OB", "IFVG", "BREAKER"],
            "entry_order_type": config.strategy.entry_order_type,
            "tick_size": config.strategy.tick_size,
            "limit_fill_ticks": config.strategy.limit_fill_ticks,
            "stop_buffer_atr": config.strategy.smc_stop_buffer_atr,
            "sessions_utc": [
                f"{config.strategy.london_start_utc}-{config.strategy.london_end_utc} (London)",
                f"{config.strategy.ny_start_utc}-{config.strategy.ny_end_utc} (New York)",
            ],
            "session_filter": config.strategy.smc_session_filter,
            "news_filter": config.strategy.smc_news_filter,
            "min_rr_ratio": config.risk.min_rr_ratio,
            "preferred_rr_ratio": config.risk.preferred_rr_ratio,
            "tp1_fraction": config.risk.tp1_fraction,
            "risk_per_trade_pct": round(config.risk.risk_per_trade_pct * 100.0, 3),
            "taker_fee_pct": config.risk.taker_fee_pct,
            "maker_fee_pct": config.risk.maker_fee_pct,
            "slippage_pct": config.risk.slippage_pct,
            "max_cost_r": config.risk.max_cost_r,
            "cooldown_bars": config.strategy.signal_cooldown_bars,
            "expiry_bars": config.strategy.signal_expiry_bars,
        },
        "telegram": {
            "configured": telegram_notifier.is_configured(),
            "has_token": bool(telegram_notifier.bot_token),
            "has_chat_id": bool(telegram_notifier.chat_id),
            "subscriber_count": len(telegram_notifier.get_target_chat_ids()),
        },
        "delta": {
            "env": config.delta.env,
            "base_url": config.delta.base_url,
            "read_only": True,
        },
    }


@app.get("/signals")
def list_signals(limit: int = 100):
    """Return persisted SMC signal history."""
    return signal_engine.signal_logger.list_signals(limit=limit)


@app.get("/signals/stats")
def signal_stats():
    """Return signal win rate, average RR, net R, and max drawdown stats."""
    return signal_engine.signal_logger.compute_stats()


@app.post("/signals/scan")
async def scan_signals_now():
    """Trigger an immediate read-only SMC market analysis cycle (never executes orders)."""
    cycle_result = signal_engine.run_cycle()
    await _persist_if_signal(cycle_result)
    await _broadcast({"type": "signal_update", "result": cycle_result})
    return cycle_result


@app.post("/test-telegram")
def test_telegram(message: str = "Complete Trade Auto (Phase 1 Signal-Only): Telegram bot connected!"):
    """Send a test notification via Telegram Bot API."""
    success, detail = telegram_notifier.send_message(message)
    return {
        "success": success,
        "detail": detail,
        "configured": telegram_notifier.is_configured(),
        "has_token": bool(telegram_notifier.bot_token),
        "has_chat_id": bool(telegram_notifier.chat_id),
        "chat_id": telegram_notifier.chat_id,
        "subscriber_count": len(telegram_notifier.get_target_chat_ids()),
    }


@app.get("/telegram/subscribers")
async def list_telegram_subscribers():
    """Return active Telegram subscribers (MongoDB + env seed + local fallback)."""
    db_subs = await get_telegram_subscribers()
    return {
        "target_chat_ids": telegram_notifier.get_target_chat_ids(),
        "count": len(telegram_notifier.get_target_chat_ids()),
        "db_subscribers": db_subs,
    }


@app.post("/telegram/webhook")
async def telegram_webhook(update: dict):
    """Handle Telegram bot webhook updates: auto-subscribe on /start or group join, unsubscribe on /stop."""
    now_ts = int(time.time())
    msg = update.get("message") or update.get("edited_message") or update.get("channel_post") or {}
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")

    if chat_id is not None:
        text = str(msg.get("text") or "").strip()
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        sender = msg.get("from") or {}
        meta = {
            "chat_type": chat.get("type"),
            "username": sender.get("username") or chat.get("username"),
            "first_name": sender.get("first_name") or chat.get("first_name"),
            "last_name": sender.get("last_name") or chat.get("last_name"),
            "title": chat.get("title"),
            "subscribed_ts": now_ts,
        }

        if cmd == "/start":
            telegram_notifier.add_subscriber(chat_id)
            await upsert_telegram_subscriber(str(chat_id), meta)
            telegram_notifier.send_to_chat(
                chat_id,
                f"✅ Subscribed to Complete Trade Auto ({config.strategy.symbol}) signals.\nSend /stop anytime to unsubscribe.",
            )
            return {"ok": True, "action": "subscribed", "chat_id": str(chat_id)}

        if cmd == "/stop":
            telegram_notifier.remove_subscriber(chat_id)
            await remove_telegram_subscriber(str(chat_id))
            telegram_notifier.send_to_chat(
                chat_id,
                "🛑 Unsubscribed from signals. Send /start anytime to resubscribe.",
            )
            return {"ok": True, "action": "unsubscribed", "chat_id": str(chat_id)}

    member_upd = update.get("my_chat_member") or {}
    m_chat = member_upd.get("chat") or {}
    m_chat_id = m_chat.get("id")
    new_status = str((member_upd.get("new_chat_member") or {}).get("status") or "").lower()
    if m_chat_id is not None:
        if new_status in ("member", "administrator"):
            telegram_notifier.add_subscriber(m_chat_id)
            await upsert_telegram_subscriber(
                str(m_chat_id),
                {
                    "chat_type": m_chat.get("type"),
                    "title": m_chat.get("title"),
                    "subscribed_ts": now_ts,
                },
            )
            telegram_notifier.send_to_chat(
                m_chat_id,
                f"✅ Complete Trade Auto ({config.strategy.symbol}) bot connected to this chat.",
            )
            return {"ok": True, "action": "subscribed_member", "chat_id": str(m_chat_id)}
        if new_status in ("left", "kicked"):
            telegram_notifier.remove_subscriber(m_chat_id)
            await remove_telegram_subscriber(str(m_chat_id))
            return {"ok": True, "action": "unsubscribed_member", "chat_id": str(m_chat_id)}

    return {"ok": True, "action": "ignored"}


@app.get("/symbols")
def symbols():
    """Read-only symbol price feed for chart/header display."""
    price = signal_engine.last_price or 0.0
    try:
        df = client.get_candles(symbol=signal_engine.symbol, resolution="15m", limit=5)
        if not df.empty:
            price = float(df["close"].iloc[-1])
            signal_engine.last_price = price
    except Exception:
        pass

    active = signal_engine.signal_logger.get_active_signal()
    return [{
        "symbol": signal_engine.symbol,
        "price": price,
        "active_signal": 1 if active else 0,
    }]


@app.get("/stats/buckets")
def stats_buckets():
    """Return hierarchical Bayesian bucket posteriors & credible intervals (read-only)."""
    if signal_engine.bucket_stats is None:
        return {"meta": {}, "buckets": {}}
    try:
        signal_engine.bucket_stats.load()
    except Exception:
        pass
    data = signal_engine.bucket_stats.to_dict()
    return {
        "meta": data.get("meta", {}),
        "buckets": data.get("buckets", {}),
    }


@app.get("/backtest/latest")
def get_latest_backtest():
    """Return cached historical backtest results if matching the active trading symbol."""
    import json
    from app.backtest import DEFAULT_RESULTS_PATH
    if not DEFAULT_RESULTS_PATH.exists():
        return None
    try:
        data = json.loads(DEFAULT_RESULTS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("symbol", "").upper() == (config.strategy.symbol or "ETHUSD").upper():
            return data
    except Exception as e:
        log.warning("Could not read cached backtest results: %s", e)
    return None


@app.get("/backtest")
def run_backtest(
    entry_order_type: str | None = Query(default=None, pattern="^(market|limit)$"),
    max_cost_r: float | None = Query(default=None, ge=0.0, le=2.0),
    timeframe: str | None = Query(default=None, pattern="^(15m|1h)$"),
    limit: int = Query(default=500, ge=150, le=1500),
):
    """Run historical SMC walk-forward validation on read-only Delta candles."""
    from dataclasses import replace
    try:
        client.get_product_id(config.strategy.symbol)
        target_symbol = client._symbol
        tf = timeframe or config.strategy.timeframe
        df_1h = client.get_candles(symbol=target_symbol, resolution="1h", limit=max(240, limit if tf == "1h" else 200))
        df_primary = df_1h if tf == "1h" else client.get_candles(symbol=target_symbol, resolution="15m", limit=limit)

        s_cfg = replace(
            config.strategy,
            symbol=target_symbol,
            timeframe=tf,
            entry_order_type=(entry_order_type or config.strategy.entry_order_type),
        )
        r_cfg = replace(
            config.risk,
            max_cost_r=(config.risk.max_cost_r if max_cost_r is None else float(max_cost_r)),
        )
        backtester = Backtester(
            df_15m=df_primary,
            df_1h=df_1h,
            initial_equity=10000.0,
            strategy_cfg=s_cfg,
            risk_cfg=r_cfg,
        )
        results = backtester.run()
        results["cost_diagnostics"] = compute_cost_diagnostics(
            results.get("signals") or [],
            taker_fee_pct=r_cfg.taker_fee_pct,
            maker_fee_pct=r_cfg.maker_fee_pct,
            slippage_pct=r_cfg.slippage_pct,
        )
        results["entry_order_type"] = s_cfg.entry_order_type
        results["max_cost_r"] = r_cfg.max_cost_r
        return results
    except Exception as e:
        log.error("Backtest error: %s", e)
        return {"error": str(e)}


# --- Execution Endpoints Disabled in Phase 1 ---

def _raise_execution_disabled():
    raise HTTPException(
        status_code=403,
        detail="Trade execution is disabled in Phase 1 Signal-Only Mode (EXECUTION_ENABLED=false).",
    )


@app.post("/start")
def start_disabled():
    _raise_execution_disabled()


@app.post("/stop")
def stop_disabled():
    _raise_execution_disabled()


@app.post("/stop-all")
def stop_all_disabled():
    _raise_execution_disabled()


@app.post("/test-entry")
def test_entry_disabled():
    _raise_execution_disabled()


@app.get("/debug/last-decision")
def get_last_decision():
    """Return diagnostics from the latest SMC signal scan."""
    return signal_engine.last_diagnostic if signal_engine.last_diagnostic else {"status": "no_cycle_run_yet"}


@app.get("/ai-analysis")
def get_ai_analysis():
    """Returns the latest Google Gemini market intelligence analysis."""
    from app.ai_analyst import ai_analyst
    if ai_analyst.latest_analysis:
        return {"success": True, "analysis": ai_analyst.latest_analysis}

    try:
        df_15m = client.get_candles(symbol=signal_engine.symbol, resolution="15m", limit=50)
        price = float(df_15m["close"].iloc[-1]) if not df_15m.empty else 2500.0
        from app.indicators import rsi, adx, ema
        rsi_val = float(rsi(df_15m["close"], 14).iloc[-1]) if not df_15m.empty else 50.0
        adx_val = float(adx(df_15m, 14).iloc[-1]) if not df_15m.empty else 25.0
        ema9 = float(ema(df_15m["close"], 9).iloc[-1]) if not df_15m.empty else price
        ema21 = float(ema(df_15m["close"], 21).iloc[-1]) if not df_15m.empty else price
        from app.regime import detect_regime
        regime = detect_regime(df_15m).value if not df_15m.empty else "TREND"

        analysis = ai_analyst.analyze_market(
            symbol=signal_engine.symbol,
            price=price,
            regime=regime,
            rsi=rsi_val,
            adx=adx_val,
            ema_fast=ema9,
            ema_slow=ema21,
            trend_1h="BULLISH" if ema9 > ema21 else "BEARISH",
        )
        return {"success": True, "analysis": analysis}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/ai-analysis/generate")
def generate_ai_analysis(send_notifications: bool = False):
    """Generates fresh Google Gemini market analysis."""
    from app.ai_analyst import ai_analyst
    try:
        df_15m = client.get_candles(symbol=signal_engine.symbol, resolution="15m", limit=50)
        price = float(df_15m["close"].iloc[-1]) if not df_15m.empty else 2500.0
        from app.indicators import rsi, adx, ema
        rsi_val = float(rsi(df_15m["close"], 14).iloc[-1]) if not df_15m.empty else 50.0
        adx_val = float(adx(df_15m, 14).iloc[-1]) if not df_15m.empty else 25.0
        ema9 = float(ema(df_15m["close"], 9).iloc[-1]) if not df_15m.empty else price
        ema21 = float(ema(df_15m["close"], 21).iloc[-1]) if not df_15m.empty else price
        from app.regime import detect_regime
        regime = detect_regime(df_15m).value if not df_15m.empty else "TREND"

        analysis = ai_analyst.analyze_market(
            symbol=signal_engine.symbol,
            price=price,
            regime=regime,
            rsi=rsi_val,
            adx=adx_val,
            ema_fast=ema9,
            ema_slow=ema21,
            trend_1h="BULLISH" if ema9 > ema21 else "BEARISH",
        )

        dispatch_result = None
        if send_notifications:
            dispatch_result = ai_analyst.dispatch_notifications(analysis)

        return {
            "success": True,
            "analysis": analysis,
            "dispatch": dispatch_result,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    _ws_clients.append(websocket)
    try:
        await websocket.send_json({
            "type": "init",
            "status": get_status(),
        })
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        if websocket in _ws_clients:
            _ws_clients.remove(websocket)
    except Exception:
        if websocket in _ws_clients:
            _ws_clients.remove(websocket)
