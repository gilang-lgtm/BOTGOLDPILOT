"""Windows VPS MetaTrader 5 WebSocket Bridge for GOLDPILOT.

Runs on the Windows VPS where MetaTrader 5 terminal is installed and logged in.
Streams live ticks, OHLC candles, account equity, and open positions to the
GOLDPILOT FastAPI backend (`/ws/mt5`), AND executes remote open/close/modify
commands triggered from the web dashboard or AI trading bot.

Usage:
    pip install -r requirements-mt5-bridge.txt
    set VPS_WS_URL=wss://your-domain.com/ws/mt5
    set MT5_BRIDGE_TOKEN=your-secret-token
    python mt5_bridge.py
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import websockets


def _load_env_file(env_path: Path) -> None:
    """Zero-dependency .env loader so mt5_bridge.py works cleanly on Windows."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_BRIDGE_DIR = Path(__file__).resolve().parent
_load_env_file(_BRIDGE_DIR / "mt5_bridge.env")
_load_env_file(_BRIDGE_DIR / ".env")

try:
    import MetaTrader5 as mt5
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "Package MetaTrader5 belum terpasang. Jalankan di Windows VPS: pip install MetaTrader5 websockets"
    ) from exc

VPS_WS_URL = os.getenv("VPS_WS_URL", "ws://127.0.0.1:8000/ws/mt5")
MT5_BRIDGE_TOKEN = os.getenv("MT5_BRIDGE_TOKEN", "change-this-mt5-bridge-token")

# Map canonical symbol -> exact broker symbol name in MT5 Market Watch
SYMBOL_MAP: Dict[str, str] = {
    "XAUUSD": os.getenv("MT5_SYMBOL_XAU", "XAUUSD"),
    "BTCUSD": os.getenv("MT5_SYMBOL_BTC", "BTCUSD"),
}

TIMEFRAMES = {
    "M1": mt5.TIMEFRAME_M1,
    "M5": mt5.TIMEFRAME_M5,
    "M15": mt5.TIMEFRAME_M15,
    "M30": mt5.TIMEFRAME_M30,
    "H1": mt5.TIMEFRAME_H1,
    "H4": mt5.TIMEFRAME_H4,
    "D1": mt5.TIMEFRAME_D1,
}

MAGIC_NUMBER = int(os.getenv("MT5_MAGIC", "20261227"))
DEVIATION = int(os.getenv("MT5_DEVIATION", "30"))


def init_mt5() -> None:
    if not mt5.initialize():
        raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
    for canonical, broker_sym in SYMBOL_MAP.items():
        if not mt5.symbol_select(broker_sym, True):
            print(f"[WARN] Symbol {broker_sym} ({canonical}) gagal dipilih di Market Watch.")
    info = mt5.account_info()
    if info:
        print(f"[OK] MT5 terhubung: Login={info.login} Server={info.server} Balance=${info.balance:.2f}")


def serialize_account() -> Dict[str, Any]:
    info = mt5.account_info()
    if not info:
        return {}
    return {
        "login": info.login,
        "broker": info.company,
        "server": info.server,
        "currency": info.currency,
        "leverage": info.leverage,
        "balance": round(info.balance, 2),
        "equity": round(info.equity, 2),
        "margin": round(info.margin, 2),
        "free_margin": round(info.margin_free, 2),
        "floating_pnl": round(info.profit, 2),
    }


def serialize_positions() -> List[Dict[str, Any]]:
    raw = mt5.positions_get()
    if raw is None:
        return []
    reverse_map = {v: k for k, v in SYMBOL_MAP.items()}
    items: List[Dict[str, Any]] = []
    for p in raw:
        canonical = reverse_map.get(p.symbol, p.symbol)
        side = "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL"
        opened_at = datetime.fromtimestamp(p.time, tz=timezone.utc).isoformat()
        items.append(
            {
                "ticket": int(p.ticket),
                "symbol": canonical,
                "side": side,
                "lot": float(p.volume),
                "open_price": float(p.price_open),
                "current_price": float(p.price_current),
                "sl": float(p.sl),
                "tp": float(p.tp),
                "pnl": round(float(p.profit), 2),
                "comment": str(p.comment or ""),
                "opened_at": opened_at,
            }
        )
    return items


def fetch_candles(broker_sym: str, tf_const: int, count: int = 160) -> List[Dict[str, Any]]:
    rates = mt5.copy_rates_from_pos(broker_sym, tf_const, 0, count)
    if rates is None or len(rates) == 0:
        return []
    return [
        {
            "time": int(r["time"]),
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
            "volume": float(r["tick_volume"]),
        }
        for r in rates
    ]


def execute_command(cmd: Dict[str, Any]) -> Dict[str, Any]:
    action = str(cmd.get("action", "")).lower()

    if action == "open_order":
        canonical = str(cmd["symbol"]).upper()
        broker_sym = SYMBOL_MAP.get(canonical, canonical)
        side = str(cmd["side"]).upper()
        lot = float(cmd["lot"])
        sl = float(cmd.get("sl", 0.0))
        tp = float(cmd.get("tp", 0.0))
        comment = str(cmd.get("comment", "GOLDPILOT"))[:30]

        tick = mt5.symbol_info_tick(broker_sym)
        if not tick:
            return {"ok": False, "error": f"Tick tidak tersedia untuk {broker_sym}"}

        order_type = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
        price = tick.ask if side == "BUY" else tick.bid
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": broker_sym,
            "volume": lot,
            "type": order_type,
            "price": price,
            "sl": sl,
            "tp": tp,
            "deviation": DEVIATION,
            "magic": MAGIC_NUMBER,
            "comment": comment,
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }
        result = mt5.order_send(request)
        if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
            # Fallback to FOK filling mode for brokers requiring it
            request["type_filling"] = mt5.ORDER_FILLING_FOK
            result = mt5.order_send(request)
        ok = result is not None and result.retcode == mt5.TRADE_RETCODE_DONE
        print(f"[OPEN] {side} {broker_sym} {lot} -> ok={ok} ret={getattr(result, 'retcode', None)}")
        return {"ok": ok, "retcode": getattr(result, "retcode", None), "order": getattr(result, "order", None)}

    if action == "close_order":
        ticket = int(cmd["ticket"])
        pos_list = mt5.positions_get(ticket=ticket)
        if not pos_list:
            return {"ok": False, "error": f"Position #{ticket} not found"}
        p = pos_list[0]
        close_type = mt5.ORDER_TYPE_SELL if p.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
        tick = mt5.symbol_info_tick(p.symbol)
        price = tick.bid if p.type == mt5.POSITION_TYPE_BUY else tick.ask
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "position": ticket,
            "symbol": p.symbol,
            "volume": p.volume,
            "type": close_type,
            "price": price,
            "deviation": DEVIATION,
            "magic": MAGIC_NUMBER,
            "comment": "GOLDPILOT Close",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }
        result = mt5.order_send(request)
        ok = result is not None and result.retcode == mt5.TRADE_RETCODE_DONE
        print(f"[CLOSE] #{ticket} -> ok={ok} ret={getattr(result, 'retcode', None)}")
        return {"ok": ok, "retcode": getattr(result, "retcode", None)}

    if action == "modify_order":
        ticket = int(cmd["ticket"])
        sl = float(cmd.get("sl", 0.0))
        tp = float(cmd.get("tp", 0.0))
        pos_list = mt5.positions_get(ticket=ticket)
        if not pos_list:
            return {"ok": False, "error": f"Position #{ticket} not found"}
        p = pos_list[0]
        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "position": ticket,
            "symbol": p.symbol,
            "sl": sl,
            "tp": tp,
        }
        result = mt5.order_send(request)
        ok = result is not None and result.retcode == mt5.TRADE_RETCODE_DONE
        print(f"[MODIFY] #{ticket} SL={sl} TP={tp} -> ok={ok}")
        return {"ok": ok, "retcode": getattr(result, "retcode", None)}

    return {"ok": False, "error": f"Unknown action: {action}"}


async def stream_loop(ws) -> None:
    # 1. Push initial candle snapshots across timeframes
    for canonical, broker_sym in SYMBOL_MAP.items():
        for tf_name, tf_const in TIMEFRAMES.items():
            candles = fetch_candles(broker_sym, tf_const, count=160)
            if candles:
                await ws.send(
                    json.dumps(
                        {
                            "type": "candles_snapshot",
                            "symbol": canonical,
                            "timeframe": tf_name,
                            "candles": candles,
                        }
                    )
                )

    last_sync = 0.0
    last_ping = 0.0
    while True:
        now = time.time()
        # Push ticks frequently
        for canonical, broker_sym in SYMBOL_MAP.items():
            tick = mt5.symbol_info_tick(broker_sym)
            if tick:
                await ws.send(
                    json.dumps(
                        {
                            "type": "tick",
                            "symbol": canonical,
                            "bid": float(tick.bid),
                            "ask": float(tick.ask),
                            "time": int(tick.time),
                            "volume": float(tick.volume or 1.0),
                        }
                    )
                )

        # Sync account & open positions every 2 seconds
        if now - last_sync >= 2.0:
            last_sync = now
            await ws.send(json.dumps({"type": "account", "account": serialize_account()}))
            await ws.send(json.dumps({"type": "positions", "positions": serialize_positions()}))

        # Ping latency every 5 seconds
        if now - last_ping >= 5.0:
            last_ping = now
            await ws.send(json.dumps({"type": "ping", "ts": now}))

        await asyncio.sleep(0.5)


async def command_loop(ws) -> None:
    async for raw in ws:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if msg.get("action"):
            res = execute_command(msg)
            await ws.send(json.dumps({"type": "command_ack", "request": msg, "result": res}))
            # Push updated positions immediately after execution
            await ws.send(json.dumps({"type": "positions", "positions": serialize_positions()}))


async def main() -> None:
    init_mt5()
    target_url = f"{VPS_WS_URL}?token={MT5_BRIDGE_TOKEN}"
    while True:
        try:
            print(f"[CONNECT] Menghubungkan ke {VPS_WS_URL} ...")
            async with websockets.connect(target_url, ping_interval=20, ping_timeout=15) as ws:
                print("[CONNECTED] Streaming live MT5 ticks & candles ke GOLDPILOT VPS!")
                await asyncio.gather(stream_loop(ws), command_loop(ws))
        except Exception as exc:
            print(f"[DISCONNECTED] {exc}. Reconnect dalam 4 detik...")
            await asyncio.sleep(4.0)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        mt5.shutdown()
        print("\n[EXIT] MT5 Bridge dihentikan.")
