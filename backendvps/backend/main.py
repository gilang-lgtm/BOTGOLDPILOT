"""Main FastAPI application for GOLDPILOT VPS Backend."""

from __future__ import annotations

import csv
import io
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .auth import (
    authenticate_ws_token,
    create_access_token,
    get_current_user,
    hash_password,
    verify_password,
)
from .config import (
    PROJECT_ROOT,
    SUPPORTED_SYMBOLS,
    SUPPORTED_TIMEFRAMES,
    normalize_symbol,
    settings,
)
from .database import db
from .mt5_ws_manager import mt5_manager
from .telegram_notifier import telegram
from .trading_bot import bot_engine


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.ensure_defaults(hash_password)
    await mt5_manager.start()
    await bot_engine.start()
    yield
    await bot_engine.stop()
    await mt5_manager.stop()


app = FastAPI(
    title=settings.APP_NAME,
    version="1.0.0",
    description="Realtime AI Trading Bot Dashboard & MT5 WebSocket VPS Backend for XAUUSD & BTCUSD",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ==================== SCHEMAS ====================
class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=6)


class OpenOrderRequest(BaseModel):
    symbol: str
    side: str
    lot: Optional[float] = None
    sl: Optional[float] = None
    tp: Optional[float] = None
    comment: Optional[str] = "Manual Order"


class ModifyOrderRequest(BaseModel):
    sl: float
    tp: float


class JournalEntryRequest(BaseModel):
    ticket: Optional[int] = None
    symbol: str
    side: str
    result: str = "WIN"
    pnl: float = 0.0
    setup_tag: str = ""
    emotion: str = "Disiplin"
    timeframe: str = "M15"
    ai_score: int = 50
    notes: str = ""
    lesson: str = ""
    rating: int = Field(default=4, ge=1, le=5)
    screenshot_url: str = ""
    trade_date: Optional[str] = None


class BotControlRequest(BaseModel):
    bot_running: Optional[bool] = None
    auto_trade: Optional[bool] = None


class SystemSettingsRequest(BaseModel):
    mt5_mode: Optional[str] = None
    mt5_ws_url: Optional[str] = None
    telegram_enabled: Optional[bool] = None
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    notify_open: Optional[bool] = None
    notify_close: Optional[bool] = None
    notify_ai_strong: Optional[bool] = None


# ==================== ANALYTICS HELPER ====================
def build_analytics() -> Dict[str, Any]:
    trades = db.get_trade_history(limit=500)
    wins = [t for t in trades if t["result"] == "WIN"]
    losses = [t for t in trades if t["result"] == "LOSS"]
    gross_profit = round(sum(float(t["pnl"]) for t in wins), 2)
    gross_loss = round(abs(sum(float(t["pnl"]) for t in losses)), 2)
    net_pnl = round(gross_profit - gross_loss, 2)
    total = len(trades)
    win_rate = round((len(wins) / total) * 100.0, 1) if total > 0 else 0.0
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (9.99 if gross_profit > 0 else 0.0)
    avg_win = round(gross_profit / len(wins), 2) if wins else 0.0
    avg_loss = round(gross_loss / len(losses), 2) if losses else 0.0
    expectancy = round(((win_rate / 100.0) * avg_win) - ((1.0 - win_rate / 100.0) * avg_loss), 2)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today_pnl = round(sum(float(t["pnl"]) for t in trades if str(t["closed_at"]).startswith(today)), 2)

    # Equity curve (chronological)
    chrono = list(reversed(trades))
    base_balance = float(mt5_manager.account.get("balance", settings.INITIAL_BALANCE)) - net_pnl
    running = base_balance
    peak = running
    max_dd_pct = 0.0
    equity_curve = [{"label": "Start", "equity": round(running, 2), "pnl": 0.0}]
    by_pair: Dict[str, Dict[str, Any]] = {
        "XAUUSD": {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0},
        "BTCUSD": {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0},
    }
    daily_pnl: Dict[str, float] = {}

    for t in chrono:
        pnl = float(t["pnl"])
        running += pnl
        peak = max(peak, running)
        if peak > 0:
            dd = ((peak - running) / peak) * 100.0
            max_dd_pct = max(max_dd_pct, dd)
        day = str(t["closed_at"])[:10]
        daily_pnl[day] = round(daily_pnl.get(day, 0.0) + pnl, 2)
        equity_curve.append({"label": day, "equity": round(running, 2), "pnl": pnl})
        sym = t["symbol"]
        if sym not in by_pair:
            by_pair[sym] = {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0}
        by_pair[sym]["trades"] += 1
        by_pair[sym]["pnl"] = round(by_pair[sym]["pnl"] + pnl, 2)
        if t["result"] == "WIN":
            by_pair[sym]["wins"] += 1
        elif t["result"] == "LOSS":
            by_pair[sym]["losses"] += 1

    return {
        "total_trades": total,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": win_rate,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "net_pnl": net_pnl,
        "today_pnl": today_pnl,
        "profit_factor": profit_factor,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "expectancy": expectancy,
        "max_drawdown_pct": round(max_dd_pct, 2),
        "best_trade": round(max((float(t["pnl"]) for t in trades), default=0.0), 2),
        "worst_trade": round(min((float(t["pnl"]) for t in trades), default=0.0), 2),
        "equity_curve": equity_curve,
        "daily_pnl": [{"date": k, "pnl": v} for k, v in sorted(daily_pnl.items())],
        "by_pair": by_pair,
    }


# ==================== HEALTH ====================
@app.get("/api/health")
async def health() -> Dict[str, Any]:
    return {"ok": True, "app": settings.APP_NAME, "status": mt5_manager.get_status()}


# ==================== AUTH ====================
@app.post("/api/auth/login")
async def login(payload: LoginRequest) -> Dict[str, Any]:
    user = db.get_user_by_username(payload.username)
    if not user or not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Username atau password salah.",
        )
    token = create_access_token(user["id"], user["username"], user["role"])
    db.add_log("INFO", "AUTH", f"User '{user['username']}' login ke dashboard.")
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": user["id"],
            "username": user["username"],
            "email": user["email"],
            "role": user["role"],
        },
    }


@app.get("/api/auth/me")
async def get_me(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    return {"user": user}


@app.post("/api/auth/change-password")
async def change_password(
    payload: ChangePasswordRequest, user: Dict[str, Any] = Depends(get_current_user)
) -> Dict[str, Any]:
    db_user = db.get_user_by_id(user["id"])
    if not db_user or not verify_password(payload.current_password, db_user["password_hash"]):
        raise HTTPException(status_code=400, detail="Password lama tidak sesuai.")
    db.update_user_password(user["id"], hash_password(payload.new_password))
    db.add_log("INFO", "AUTH", f"User '{user['username']}' memperbarui password akun.")
    return {"ok": True, "message": "Password berhasil diubah."}


# ==================== DASHBOARD & MARKET ====================
@app.get("/api/overview")
async def get_overview(
    symbol: str = Query("XAUUSD"),
    timeframe: str = Query("M15"),
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    sym = normalize_symbol(symbol)
    if sym not in SUPPORTED_SYMBOLS:
        sym = "XAUUSD"
    tf = timeframe.upper() if timeframe.upper() in SUPPORTED_TIMEFRAMES else "M15"
    return {
        "status": mt5_manager.get_status(),
        "account": mt5_manager.account,
        "quotes": mt5_manager.quotes,
        "ai_scores": mt5_manager.ai_scores,
        "candles": mt5_manager.get_candles(sym, tf, limit=160),
        "positions": db.get_positions(),
        "trades": db.get_trade_history(limit=100),
        "analytics": build_analytics(),
        "strategies": db.get_strategies(),
        "logs": db.get_logs(limit=60),
    }


@app.get("/api/candles")
async def get_candles(
    symbol: str = Query("XAUUSD"),
    timeframe: str = Query("M15"),
    limit: int = Query(160, ge=30, le=240),
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    sym = normalize_symbol(symbol)
    tf = timeframe.upper() if timeframe.upper() in SUPPORTED_TIMEFRAMES else "M15"
    return {
        "symbol": sym,
        "timeframe": tf,
        "candles": mt5_manager.get_candles(sym, tf, limit=limit),
        "quote": mt5_manager.quotes.get(sym),
        "ai_score": mt5_manager.ai_scores.get(sym),
    }


@app.get("/api/ai-score")
async def get_ai_scores(_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    return {"ai_scores": mt5_manager.ai_scores}


@app.get("/api/analytics")
async def get_analytics(_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    return {"analytics": build_analytics(), "account": mt5_manager.account}


# ==================== TRADING & POSITIONS ====================
@app.get("/api/positions")
async def list_positions(_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    return {"positions": db.get_positions()}


@app.get("/api/trades")
async def list_trades(
    symbol: Optional[str] = Query(None),
    result: Optional[str] = Query(None),
    limit: int = Query(150, ge=1, le=500),
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    return {"trades": db.get_trade_history(symbol=symbol, result=result, limit=limit)}


@app.post("/api/order/open")
async def open_order(
    payload: OpenOrderRequest, _user: Dict[str, Any] = Depends(get_current_user)
) -> Dict[str, Any]:
    sym = normalize_symbol(payload.symbol)
    if sym not in SUPPORTED_SYMBOLS:
        raise HTTPException(status_code=400, detail=f"Pair tidak didukung: {payload.symbol}")
    side = payload.side.upper()
    if side not in {"BUY", "SELL"}:
        raise HTTPException(status_code=400, detail="Side harus BUY atau SELL.")
    res = await bot_engine.open_order(
        sym,
        side,
        lot=payload.lot,
        sl=payload.sl,
        tp=payload.tp,
        comment=payload.comment or "Manual Web",
        source="MANUAL",
    )
    return {"ok": True, "order": res}


@app.post("/api/order/close/{ticket}")
async def close_order(
    ticket: int, _user: Dict[str, Any] = Depends(get_current_user)
) -> Dict[str, Any]:
    res = await bot_engine.close_position(ticket, reason="MANUAL")
    if not res:
        raise HTTPException(status_code=404, detail=f"Posisi #{ticket} tidak ditemukan.")
    return {"ok": True, "result": res}


@app.put("/api/order/modify/{ticket}")
async def modify_order(
    ticket: int,
    payload: ModifyOrderRequest,
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    res = await bot_engine.modify_position(ticket, payload.sl, payload.tp)
    if not res:
        raise HTTPException(status_code=404, detail=f"Posisi #{ticket} tidak ditemukan.")
    return {"ok": True, "position": res}


@app.post("/api/bot/control")
async def control_bot(
    payload: BotControlRequest, _user: Dict[str, Any] = Depends(get_current_user)
) -> Dict[str, Any]:
    updates: Dict[str, Any] = {}
    if payload.bot_running is not None:
        updates["bot_running"] = bool(payload.bot_running)
    if payload.auto_trade is not None:
        updates["auto_trade"] = bool(payload.auto_trade)
    if updates:
        db.update_settings(updates)
        state_txt = "RUNNING" if db.get_setting("bot_running", True) else "PAUSED"
        auto_txt = "ON" if db.get_setting("auto_trade", True) else "OFF"
        log = db.add_log("INFO", "BOT", f"Status bot diperbarui → {state_txt} | Auto-Trade: {auto_txt}")
        await mt5_manager.broadcast({"type": "log", "payload": log})
        await mt5_manager.broadcast({"type": "status", "payload": mt5_manager.get_status()})
    return {"ok": True, "status": mt5_manager.get_status()}


@app.post("/api/bot/kill-switch")
async def kill_switch(_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    result = await bot_engine.emergency_kill_switch()
    return {"ok": True, **result}


# ==================== STRATEGIES ====================
@app.get("/api/strategies")
async def get_strategies(_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    return {"strategies": db.get_strategies()}


@app.put("/api/strategies/{symbol}")
async def update_strategy(
    symbol: str,
    config: Dict[str, Any],
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    sym = normalize_symbol(symbol)
    if sym not in SUPPORTED_SYMBOLS:
        raise HTTPException(status_code=400, detail="Pair harus XAUUSD atau BTCUSD.")
    saved = db.save_strategy(sym, config)
    await mt5_manager.recompute_ai_score(sym)
    log = db.add_log(
        "INFO",
        "STRATEGY",
        f"Strategi {sym} diperbarui (Preset: {saved.get('preset')}, Min AI: {saved.get('ai_min_score')}, Risk: {saved.get('risk_percent')}%).",
        symbol=sym,
    )
    await mt5_manager.broadcast({"type": "log", "payload": log})
    await mt5_manager.broadcast({"type": "ai_score", "payload": mt5_manager.ai_scores[sym]})
    return {"ok": True, "strategy": saved}


# ==================== JOURNAL ====================
@app.get("/api/journal")
async def list_journal(
    symbol: Optional[str] = Query(None),
    result: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    return {"entries": db.get_journal_entries(symbol=symbol, result=result, search=search)}


@app.post("/api/journal")
async def create_journal(
    payload: JournalEntryRequest, _user: Dict[str, Any] = Depends(get_current_user)
) -> Dict[str, Any]:
    data = payload.model_dump()
    data["symbol"] = normalize_symbol(data["symbol"])
    data["side"] = data["side"].upper()
    data["result"] = data["result"].upper()
    entry = db.create_journal_entry(data)
    return {"ok": True, "entry": entry}


@app.put("/api/journal/{entry_id}")
async def update_journal(
    entry_id: int,
    payload: Dict[str, Any],
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    updated = db.update_journal_entry(entry_id, payload)
    if not updated:
        raise HTTPException(status_code=404, detail="Catatan jurnal tidak ditemukan.")
    return {"ok": True, "entry": updated}


@app.delete("/api/journal/{entry_id}")
async def delete_journal(
    entry_id: int, _user: Dict[str, Any] = Depends(get_current_user)
) -> Dict[str, Any]:
    if not db.delete_journal_entry(entry_id):
        raise HTTPException(status_code=404, detail="Catatan jurnal tidak ditemukan.")
    return {"ok": True}


@app.get("/api/journal/export")
async def export_journal_csv(_user: Dict[str, Any] = Depends(get_current_user)):
    entries = db.get_journal_entries()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "Date", "Ticket", "Symbol", "Side", "Result", "PnL", "AI Score", "Setup", "Emotion", "Rating", "Notes", "Lesson"])
    for e in entries:
        writer.writerow([
            e["id"], e["trade_date"], e["ticket"] or "", e["symbol"], e["side"], e["result"],
            e["pnl"], e["ai_score"], e["setup_tag"], e["emotion"], e["rating"], e["notes"], e["lesson"],
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=goldpilot_journal.csv"},
    )


# ==================== SETTINGS & LOGS ====================
@app.get("/api/settings")
async def get_settings(_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    raw = db.get_all_settings()
    masked_token = ""
    tok = str(raw.get("telegram_bot_token", "") or "")
    if tok:
        masked_token = tok[:6] + "..." + tok[-4:] if len(tok) > 12 else "******"
    return {
        "settings": {
            **raw,
            "telegram_bot_token_set": bool(tok),
            "telegram_bot_token_masked": masked_token,
            "telegram_bot_token": "",  # Do not expose full secret back to client
        }
    }


@app.put("/api/settings")
async def update_system_settings(
    payload: SystemSettingsRequest, _user: Dict[str, Any] = Depends(get_current_user)
) -> Dict[str, Any]:
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    # Preserve existing bot token if client sends empty string
    if updates.get("telegram_bot_token") == "":
        updates.pop("telegram_bot_token", None)
    db.update_settings(updates)
    log = db.add_log("INFO", "SYSTEM", "Pengaturan koneksi MT5 / notifikasi berhasil diperbarui.")
    await mt5_manager.broadcast({"type": "log", "payload": log})
    await mt5_manager.broadcast({"type": "status", "payload": mt5_manager.get_status()})
    return {"ok": True, "status": mt5_manager.get_status()}


@app.post("/api/telegram/test")
async def test_telegram(_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    ok, message = await telegram.send(
        "🤖 <b>GOLDPILOT Test Alert</b>\nKoneksi notifikasi Telegram dari VPS berhasil aktif!",
        force=True,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message}


@app.get("/api/logs")
async def get_logs(
    limit: int = Query(100, ge=10, le=500),
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    return {"logs": db.get_logs(limit=limit)}


# ==================== WEBSOCKETS ====================
@app.websocket("/ws/dashboard")
async def ws_dashboard(ws: WebSocket, token: Optional[str] = Query(None)):
    user = authenticate_ws_token(token)
    if not user:
        await ws.close(code=4401)
        return
    await mt5_manager.connect_dashboard(ws)
    try:
        while True:
            msg = await ws.receive_json()
            if msg.get("type") == "ping":
                await ws.send_json({"type": "pong", "ts": msg.get("ts")})
    except WebSocketDisconnect:
        mt5_manager.disconnect_dashboard(ws)
    except Exception:
        mt5_manager.disconnect_dashboard(ws)


@app.websocket("/ws/mt5")
async def ws_mt5_bridge(ws: WebSocket, token: Optional[str] = Query(None)):
    """Endpoint for Windows VPS `mt5_bridge.py` or MQL5 EA to stream live candles/ticks."""
    if token != settings.MT5_BRIDGE_TOKEN:
        await ws.close(code=4403)
        return
    await mt5_manager.register_mt5_bridge(ws)
    try:
        while True:
            data = await ws.receive_json()
            await mt5_manager.handle_mt5_message(data)
    except WebSocketDisconnect:
        mt5_manager.disconnect_mt5_bridge()
        log = db.add_log("WARN", "MT5", "MT5 Bridge terputus. Fallback sementara ke simulator.")
        await mt5_manager.broadcast({"type": "log", "payload": log})
        await mt5_manager.broadcast({"type": "status", "payload": mt5_manager.get_status()})
    except Exception as exc:
        mt5_manager.disconnect_mt5_bridge()
        log = db.add_log("ERROR", "MT5", f"MT5 Bridge error: {exc}")
        await mt5_manager.broadcast({"type": "log", "payload": log})


# ==================== STATIC FRONTEND SERVING ====================
@app.get("/")
async def serve_index():
    index_path = PROJECT_ROOT / "index.html"
    if index_path.is_file():
        return FileResponse(index_path)
    return {
        "ok": True,
        "app": settings.APP_NAME,
        "mode": "api-only",
        "health": "/api/health",
        "docs": "/docs",
        "ws_dashboard": "/ws/dashboard",
        "ws_mt5": "/ws/mt5",
        "status": mt5_manager.get_status(),
    }


@app.get("/styles.css")
async def serve_css():
    css_path = PROJECT_ROOT / "styles.css"
    if not css_path.is_file():
        raise HTTPException(status_code=404, detail="styles.css hosted separately")
    return FileResponse(css_path, media_type="text/css")


@app.get("/app.js")
async def serve_js():
    js_path = PROJECT_ROOT / "app.js"
    if not js_path.is_file():
        raise HTTPException(status_code=404, detail="app.js hosted separately")
    return FileResponse(js_path, media_type="application/javascript")
