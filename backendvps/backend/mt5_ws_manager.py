"""Realtime MT5 WebSocket Hub & Candle Aggregator for GOLDPILOT.

Supports 3 modes seamlessly:
1. "bridge"    : MT5 Windows VPS bridge (`mt5_bridge.py` / MQL5 EA) connects TO `/ws/mt5`.
2. "upstream"  : Backend connects OUTWARD to an existing MT5 WebSocket (`MT5_WS_URL`).
3. "simulator" : Built-in realistic XAUUSD & BTCUSD tick/candle stream (default fallback
                 so the dashboard works instantly even before MT5 is connected).
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Callable, Coroutine, Dict, List, Optional, Set

import websockets
from fastapi import WebSocket

from .ai_engine import ai_engine
from .config import (
    SUPPORTED_SYMBOLS,
    SUPPORTED_TIMEFRAMES,
    SYMBOL_SPECS,
    TIMEFRAME_SECONDS,
    normalize_symbol,
    settings,
)
from .database import db

MAX_CANDLES_PER_TF = 240


class MT5WebSocketManager:
    """Manages market state, candle buffers, MT5 connections, and dashboard WS clients."""

    def __init__(self) -> None:
        self.dashboard_clients: Set[WebSocket] = set()
        self.mt5_bridge_ws: Optional[WebSocket] = None
        self.upstream_connected: bool = False
        self.mt5_connected: bool = False
        self.last_mt5_ping: float = 0.0
        self.latency_ms: int = 18

        # Live quotes & account info
        self.quotes: Dict[str, Dict[str, Any]] = {}
        self.ai_scores: Dict[str, Dict[str, Any]] = {}
        self.account: Dict[str, Any] = {
            "login": 0,
            "broker": "GOLDPILOT Paper Engine",
            "server": "VPS-SIM",
            "currency": "USD",
            "leverage": 500,
            "balance": float(db.get_setting("paper_balance", settings.INITIAL_BALANCE)),
            "equity": float(db.get_setting("paper_balance", settings.INITIAL_BALANCE)),
            "margin": 0.0,
            "free_margin": float(db.get_setting("paper_balance", settings.INITIAL_BALANCE)),
            "floating_pnl": 0.0,
            "is_live_mt5": False,
        }

        # Candles: candles[symbol][timeframe] = list of {time, open, high, low, close, volume}
        self.candles: Dict[str, Dict[str, List[Dict[str, Any]]]] = {
            sym: defaultdict(list) for sym in SUPPORTED_SYMBOLS
        }
        self._tasks: List[asyncio.Task] = []
        self._running: bool = False
        self._tick_callbacks: List[Callable[[str, float, float], Coroutine[Any, Any, None]]] = []

        self._init_quotes_and_seed_candles()

    def register_tick_callback(self, cb: Callable[[str, float, float], Coroutine[Any, Any, None]]) -> None:
        self._tick_callbacks.append(cb)

    def _init_quotes_and_seed_candles(self) -> None:
        now_ts = int(time.time())
        for sym in SUPPORTED_SYMBOLS:
            spec = SYMBOL_SPECS[sym]
            price = spec["base_price"]
            spread = spec["default_spread"]
            self.quotes[sym] = {
                "symbol": sym,
                "bid": round(price - spread / 2, spec["digits"]),
                "ask": round(price + spread / 2, spec["digits"]),
                "price": round(price, spec["digits"]),
                "spread": round(spread, spec["digits"]),
                "change_24h": 0.64 if sym == "XAUUSD" else 1.82,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            for tf in SUPPORTED_TIMEFRAMES:
                self.candles[sym][tf] = self._generate_initial_history(sym, tf, now_ts, count=140)
            strat = db.get_strategy(sym)
            self.ai_scores[sym] = ai_engine.analyze(
                sym, self.candles[sym][strat.get("timeframe", "M15")], strat, spread
            )

    def _generate_initial_history(
        self, symbol: str, timeframe: str, now_ts: int, count: int = 140
    ) -> List[Dict[str, Any]]:
        spec = SYMBOL_SPECS[symbol]
        tf_sec = TIMEFRAME_SECONDS[timeframe]
        digits = spec["digits"]
        scale = (tf_sec / 900.0) ** 0.5
        step_vol = spec["volatility"] * scale
        current_bucket = (now_ts // tf_sec) * tf_sec

        # Walk backward/forward to end cleanly near base_price
        rng = random.Random(f"{symbol}-{timeframe}")
        deltas: List[float] = []
        drift = 0.08 * step_vol
        for i in range(count):
            wave = 0.22 * step_vol * (1 if (i // 16) % 2 == 0 else -0.65)
            deltas.append(rng.gauss(drift + wave * 0.25, step_vol))

        # Reconstruct prices ending at base_price
        closes = [spec["base_price"]]
        for d in reversed(deltas[:-1]):
            closes.append(closes[-1] - d)
        closes.reverse()

        result: List[Dict[str, Any]] = []
        for idx in range(count):
            bucket_time = current_bucket - (count - 1 - idx) * tf_sec
            close_p = closes[idx]
            open_p = closes[idx - 1] if idx > 0 else close_p - deltas[idx] * 0.4
            body_high = max(open_p, close_p)
            body_low = min(open_p, close_p)
            wick_up = abs(rng.gauss(0, step_vol * 0.55))
            wick_dn = abs(rng.gauss(0, step_vol * 0.55))
            volume = int(max(40, abs(rng.gauss(190, 85)) * scale + abs(close_p - open_p) * (12 if symbol == "XAUUSD" else 0.6)))
            result.append(
                {
                    "time": bucket_time,
                    "open": round(open_p, digits),
                    "high": round(body_high + wick_up, digits),
                    "low": round(body_low - wick_dn, digits),
                    "close": round(close_p, digits),
                    "volume": volume,
                }
            )
        return result

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._tasks.append(asyncio.create_task(self._simulator_loop(), name="mt5-simulator"))
        self._tasks.append(asyncio.create_task(self._upstream_ws_loop(), name="mt5-upstream"))
        self._tasks.append(asyncio.create_task(self._heartbeat_loop(), name="ws-heartbeat"))

    async def stop(self) -> None:
        self._running = False
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    # ---------------- DASHBOARD CLIENTS ----------------
    async def connect_dashboard(self, ws: WebSocket) -> None:
        await ws.accept()
        self.dashboard_clients.add(ws)
        await self.send_to(
            ws,
            {
                "type": "status",
                "payload": self.get_status(),
            },
        )

    def disconnect_dashboard(self, ws: WebSocket) -> None:
        self.dashboard_clients.discard(ws)

    async def send_to(self, ws: WebSocket, message: Dict[str, Any]) -> None:
        try:
            await ws.send_json(message)
        except Exception:
            self.dashboard_clients.discard(ws)

    async def broadcast(self, message: Dict[str, Any]) -> None:
        if not self.dashboard_clients:
            return
        stale: List[WebSocket] = []
        raw = json.dumps(message)
        for client in list(self.dashboard_clients):
            try:
                await client.send_text(raw)
            except Exception:
                stale.append(client)
        for client in stale:
            self.dashboard_clients.discard(client)

    # ---------------- MT5 BRIDGE SERVER (/ws/mt5) ----------------
    async def register_mt5_bridge(self, ws: WebSocket) -> None:
        await ws.accept()
        self.mt5_bridge_ws = ws
        self.mt5_connected = True
        self.last_mt5_ping = time.time()
        self.account["is_live_mt5"] = True
        log = db.add_log("INFO", "MT5", "MT5 Bridge WebSocket berhasil terhubung ke VPS.")
        await self.broadcast({"type": "log", "payload": log})
        await self.broadcast({"type": "status", "payload": self.get_status()})

    def disconnect_mt5_bridge(self) -> None:
        self.mt5_bridge_ws = None
        if not self.upstream_connected:
            self.mt5_connected = False
            self.account["is_live_mt5"] = False

    async def send_mt5_command(self, command: Dict[str, Any]) -> bool:
        """Send open/close/modify execution command to connected MT5 Bridge."""
        if self.mt5_bridge_ws is None:
            return False
        try:
            await self.mt5_bridge_ws.send_json(command)
            return True
        except Exception:
            self.disconnect_mt5_bridge()
            return False

    async def handle_mt5_message(self, data: Dict[str, Any]) -> None:
        """Process incoming JSON packets from MT5 Bridge or Upstream WS."""
        self.last_mt5_ping = time.time()
        msg_type = str(data.get("type", "")).lower()

        if msg_type == "tick":
            sym = normalize_symbol(data.get("symbol", ""))
            if sym not in SYMBOL_SPECS:
                return
            bid = float(data.get("bid", 0.0))
            ask = float(data.get("ask", bid))
            ts = int(data.get("time", time.time()))
            vol = float(data.get("volume", 1.0))
            if bid > 0:
                await self.ingest_tick(sym, bid, ask, ts, vol, source="MT5_WS")

        elif msg_type == "candle":
            sym = normalize_symbol(data.get("symbol", ""))
            tf = str(data.get("timeframe", "M15")).upper()
            candle = data.get("candle") or data
            if sym in SYMBOL_SPECS and tf in SUPPORTED_TIMEFRAMES:
                await self.ingest_candle(sym, tf, candle, source="MT5_WS")

        elif msg_type == "candles_snapshot":
            sym = normalize_symbol(data.get("symbol", ""))
            tf = str(data.get("timeframe", "M15")).upper()
            rows = data.get("candles", [])
            if sym in SYMBOL_SPECS and tf in SUPPORTED_TIMEFRAMES and isinstance(rows, list) and rows:
                spec = SYMBOL_SPECS[sym]
                digits = spec["digits"]
                normalized = [
                    {
                        "time": int(c["time"]),
                        "open": round(float(c["open"]), digits),
                        "high": round(float(c["high"]), digits),
                        "low": round(float(c["low"]), digits),
                        "close": round(float(c["close"]), digits),
                        "volume": float(c.get("volume", 1)),
                    }
                    for c in rows[-MAX_CANDLES_PER_TF:]
                ]
                self.candles[sym][tf] = normalized
                await self.broadcast(
                    {
                        "type": "candles_snapshot",
                        "payload": {"symbol": sym, "timeframe": tf, "candles": normalized},
                    }
                )
                await self.recompute_ai_score(sym)

        elif msg_type == "account":
            acc = data.get("account") or data
            self.account.update(
                {
                    "login": acc.get("login", self.account["login"]),
                    "broker": acc.get("broker", acc.get("company", self.account["broker"])),
                    "server": acc.get("server", self.account["server"]),
                    "currency": acc.get("currency", self.account["currency"]),
                    "leverage": acc.get("leverage", self.account["leverage"]),
                    "balance": round(float(acc.get("balance", self.account["balance"])), 2),
                    "equity": round(float(acc.get("equity", self.account["equity"])), 2),
                    "margin": round(float(acc.get("margin", 0.0)), 2),
                    "free_margin": round(float(acc.get("free_margin", acc.get("equity", 0.0))), 2),
                    "floating_pnl": round(float(acc.get("profit", acc.get("floating_pnl", 0.0))), 2),
                    "is_live_mt5": True,
                }
            )
            await self.broadcast({"type": "account", "payload": self.account})

        elif msg_type == "positions":
            pos_list = data.get("positions", [])
            if isinstance(pos_list, list):
                normalized_pos = []
                for p in pos_list:
                    sym = normalize_symbol(p.get("symbol", ""))
                    if sym not in SYMBOL_SPECS:
                        continue
                    normalized_pos.append(
                        {
                            "ticket": int(p["ticket"]),
                            "symbol": sym,
                            "side": str(p.get("side", "BUY")).upper(),
                            "lot": float(p.get("lot", p.get("volume", 0.01))),
                            "open_price": float(p.get("open_price", 0.0)),
                            "current_price": float(p.get("current_price", p.get("open_price", 0.0))),
                            "sl": float(p.get("sl", 0.0)),
                            "tp": float(p.get("tp", 0.0)),
                            "ai_score": int(p.get("ai_score", self.ai_scores.get(sym, {}).get("score", 50))),
                            "pnl": round(float(p.get("pnl", p.get("profit", 0.0))), 2),
                            "pnl_pct": round(float(p.get("pnl_pct", 0.0)), 2),
                            "comment": str(p.get("comment", "")),
                            "source": "MT5",
                            "opened_at": p.get("opened_at", datetime.now(timezone.utc).isoformat()),
                        }
                    )
                db.sync_positions_snapshot(normalized_pos)
                await self.broadcast({"type": "positions", "payload": normalized_pos})

        elif msg_type == "trade_closed":
            t = data.get("trade") or data
            sym = normalize_symbol(t.get("symbol", "XAUUSD"))
            rec = db.record_closed_trade({**t, "symbol": sym, "source": "MT5"})
            log = db.add_log(
                "ORDER",
                sym,
                f"MT5 Closed #{rec['ticket']} {sym} {rec['side']} | PnL: ${rec['pnl']:.2f} ({rec['result']})",
                symbol=sym,
            )
            await self.broadcast({"type": "trade_event", "payload": rec})
            await self.broadcast({"type": "log", "payload": log})
            await self.broadcast({"type": "positions", "payload": db.get_positions()})

        elif msg_type == "ping":
            sent_ts = float(data.get("ts", time.time()))
            self.latency_ms = max(1, int((time.time() - sent_ts) * 1000)) if sent_ts > 1_000_000_000 else 12
            if self.mt5_bridge_ws is not None:
                await self.mt5_bridge_ws.send_json({"type": "pong", "ts": time.time()})

    async def ingest_tick(
        self,
        symbol: str,
        bid: float,
        ask: float,
        ts: int,
        volume: float = 1.0,
        source: str = "SIM",
    ) -> None:
        spec = SYMBOL_SPECS[symbol]
        digits = spec["digits"]
        mid = round((bid + ask) / 2.0, digits)
        spread = round(max(0.0, ask - bid), digits)

        open_24h = self.candles[symbol]["H1"][0]["open"] if self.candles[symbol]["H1"] else mid
        change_24h = round(((mid - open_24h) / max(open_24h, 1e-9)) * 100.0, 2)

        quote = {
            "symbol": symbol,
            "bid": round(bid, digits),
            "ask": round(ask, digits),
            "price": mid,
            "spread": spread,
            "change_24h": change_24h,
            "source": source,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self.quotes[symbol] = quote

        # Update active candle across every supported timeframe
        updated_candles: Dict[str, Dict[str, Any]] = {}
        for tf in SUPPORTED_TIMEFRAMES:
            tf_sec = TIMEFRAME_SECONDS[tf]
            bucket = (ts // tf_sec) * tf_sec
            series = self.candles[symbol][tf]
            if not series or series[-1]["time"] < bucket:
                new_candle = {
                    "time": bucket,
                    "open": mid,
                    "high": mid,
                    "low": mid,
                    "close": mid,
                    "volume": round(volume, 2),
                }
                series.append(new_candle)
                if len(series) > MAX_CANDLES_PER_TF:
                    series.pop(0)
                updated_candles[tf] = new_candle
            else:
                last = series[-1]
                last["high"] = round(max(last["high"], mid), digits)
                last["low"] = round(min(last["low"], mid), digits)
                last["close"] = mid
                last["volume"] = round(float(last.get("volume", 0)) + volume, 2)
                updated_candles[tf] = last

        # Run registered callbacks (bot floating PnL, SL/TP, etc.)
        for cb in self._tick_callbacks:
            try:
                await cb(symbol, bid, ask)
            except Exception:
                pass

        # Recompute AI score for active strategy timeframe
        await self.recompute_ai_score(symbol)

        await self.broadcast(
            {
                "type": "tick",
                "payload": {
                    "symbol": symbol,
                    "quote": quote,
                    "candles": updated_candles,
                    "ai_score": self.ai_scores[symbol],
                },
            }
        )

    async def ingest_candle(
        self, symbol: str, timeframe: str, candle: Dict[str, Any], source: str = "MT5_WS"
    ) -> None:
        spec = SYMBOL_SPECS[symbol]
        digits = spec["digits"]
        norm = {
            "time": int(candle["time"]),
            "open": round(float(candle["open"]), digits),
            "high": round(float(candle["high"]), digits),
            "low": round(float(candle["low"]), digits),
            "close": round(float(candle["close"]), digits),
            "volume": float(candle.get("volume", 1.0)),
        }
        series = self.candles[symbol][timeframe]
        if not series or series[-1]["time"] < norm["time"]:
            series.append(norm)
            if len(series) > MAX_CANDLES_PER_TF:
                series.pop(0)
        elif series[-1]["time"] == norm["time"]:
            series[-1] = norm
        await self.recompute_ai_score(symbol)
        await self.broadcast(
            {
                "type": "candle",
                "payload": {
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "candle": norm,
                    "source": source,
                    "ai_score": self.ai_scores[symbol],
                },
            }
        )

    async def recompute_ai_score(self, symbol: str) -> Dict[str, Any]:
        strat = db.get_strategy(symbol)
        tf = strat.get("timeframe", "M15").upper()
        if tf not in SUPPORTED_TIMEFRAMES:
            tf = "M15"
        spread = self.quotes[symbol]["spread"]
        score_obj = ai_engine.analyze(symbol, self.candles[symbol][tf], strat, spread)
        self.ai_scores[symbol] = score_obj
        return score_obj

    # ---------------- BACKGROUND LOOPS ----------------
    async def _simulator_loop(self) -> None:
        """Generates realistic live XAUUSD/BTCUSD ticks when no live MT5 feed is connected."""
        step_counter = 0
        while self._running:
            try:
                mode = str(db.get_setting("mt5_mode", settings.MT5_MODE)).lower()
                should_simulate = (not self.mt5_connected) and mode in {"simulator", "bridge", "upstream"}
                # If user explicitly sets simulator, always simulate unless live bridge pushes data
                if should_simulate:
                    now_ts = int(time.time())
                    step_counter += 1
                    for sym in SUPPORTED_SYMBOLS:
                        spec = SYMBOL_SPECS[sym]
                        cur = self.quotes[sym]["price"]
                        base_vol = spec["volatility"] * 0.14
                        # Gentle oscillating micro-trend for realistic AI score swings
                        import math

                        wave = math.sin(step_counter / (28.0 if sym == "XAUUSD" else 22.0)) * base_vol * 0.35
                        delta = random.gauss(wave, base_vol)
                        next_mid = max(spec["base_price"] * 0.7, cur + delta)
                        jitter_spread = spec["default_spread"] * random.uniform(0.85, 1.25)
                        bid = next_mid - jitter_spread / 2.0
                        ask = next_mid + jitter_spread / 2.0
                        vol = random.uniform(1.0, 9.5)
                        await self.ingest_tick(sym, bid, ask, now_ts, vol, source="SIMULATOR")
                await asyncio.sleep(max(0.4, settings.SIMULATOR_TICK_INTERVAL))
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(2.0)

    async def _upstream_ws_loop(self) -> None:
        """Connects outward to an external MT5 WebSocket URL if configured."""
        while self._running:
            mode = str(db.get_setting("mt5_mode", settings.MT5_MODE)).lower()
            ws_url = str(db.get_setting("mt5_ws_url", settings.MT5_WS_URL) or "").strip()
            if mode != "upstream" or not ws_url:
                self.upstream_connected = False
                await asyncio.sleep(3.0)
                continue

            try:
                log = db.add_log("INFO", "MT5", f"Menghubungkan ke Upstream MT5 WS: {ws_url}")
                await self.broadcast({"type": "log", "payload": log})
                async with websockets.connect(ws_url, ping_interval=20, ping_timeout=15) as ws:
                    self.upstream_connected = True
                    self.mt5_connected = True
                    log_ok = db.add_log("INFO", "MT5", "Upstream MT5 WebSocket terhubung.")
                    await self.broadcast({"type": "log", "payload": log_ok})
                    await self.broadcast({"type": "status", "payload": self.get_status()})
                    async for raw in ws:
                        try:
                            packet = json.loads(raw)
                            await self.handle_mt5_message(packet)
                        except json.JSONDecodeError:
                            continue
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.upstream_connected = False
                if self.mt5_bridge_ws is None:
                    self.mt5_connected = False
                log_err = db.add_log("WARN", "MT5", f"Upstream MT5 WS terputus ({exc}). Reconnect dalam 5 dtk...")
                await self.broadcast({"type": "log", "payload": log_err})
                await asyncio.sleep(5.0)

    async def _heartbeat_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(5.0)
                await self.broadcast({"type": "status", "payload": self.get_status()})
            except asyncio.CancelledError:
                break

    def get_candles(self, symbol: str, timeframe: str, limit: int = 160) -> List[Dict[str, Any]]:
        sym = normalize_symbol(symbol)
        tf = timeframe.upper() if timeframe.upper() in SUPPORTED_TIMEFRAMES else "M15"
        series = self.candles.get(sym, {}).get(tf, [])
        return series[-limit:]

    def get_status(self) -> Dict[str, Any]:
        mode = str(db.get_setting("mt5_mode", settings.MT5_MODE)).lower()
        return {
            "mt5_mode": mode,
            "mt5_connected": self.mt5_connected,
            "feed_source": "MT5 LIVE WS" if self.mt5_connected else "DEMO SIMULATOR",
            "bot_running": bool(db.get_setting("bot_running", True)),
            "auto_trade": bool(db.get_setting("auto_trade", True)),
            "latency_ms": self.latency_ms if self.mt5_connected else random.randint(14, 28),
            "dashboard_clients": len(self.dashboard_clients),
            "server_time": datetime.now(timezone.utc).isoformat(),
        }


mt5_manager = MT5WebSocketManager()
