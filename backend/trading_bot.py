"""Automated Trading Bot & Risk Manager for GOLDPILOT."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .config import SUPPORTED_SYMBOLS, SYMBOL_SPECS, settings
from .database import db, utc_now_iso
from .mt5_ws_manager import mt5_manager
from .telegram_notifier import telegram


def _calc_pnl(symbol: str, side: str, lot: float, open_price: float, current_price: float) -> float:
    spec = SYMBOL_SPECS.get(symbol, SYMBOL_SPECS["XAUUSD"])
    diff = (current_price - open_price) if side == "BUY" else (open_price - current_price)
    return round(diff * lot * spec["contract_size"], 2)


def _active_session_allowed(strategy: Dict[str, Any]) -> bool:
    hour = datetime.now(timezone.utc).hour
    if 0 <= hour < 7:
        return bool(strategy.get("session_asia", True))
    if 7 <= hour < 13:
        return bool(strategy.get("session_london", True))
    if 13 <= hour < 22:
        return bool(strategy.get("session_newyork", True))
    return bool(strategy.get("session_asia", True))


class TradingBotEngine:
    """Evaluates AI scoring rules, executes paper/live orders, and protects equity."""

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._running: bool = False
        self._last_entry_ts: Dict[str, float] = {sym: 0.0 for sym in SUPPORTED_SYMBOLS}
        mt5_manager.register_tick_callback(self.on_tick)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._refresh_paper_account()
        self._task = asyncio.create_task(self._loop(), name="goldpilot-bot-loop")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def _refresh_paper_account(self) -> None:
        if mt5_manager.account.get("is_live_mt5"):
            return
        balance = float(db.get_setting("paper_balance", settings.INITIAL_BALANCE))
        positions = db.get_positions()
        floating = round(sum(float(p["pnl"]) for p in positions), 2)
        equity = round(balance + floating, 2)
        margin_used = round(
            sum(
                float(p["lot"]) * (250.0 if p["symbol"] == "XAUUSD" else 480.0)
                for p in positions
            ),
            2,
        )
        mt5_manager.account.update(
            {
                "balance": round(balance, 2),
                "equity": equity,
                "margin": margin_used,
                "free_margin": round(max(0.0, equity - margin_used), 2),
                "floating_pnl": floating,
                "is_live_mt5": False,
            }
        )

    def _compute_lot(self, symbol: str, strategy: Dict[str, Any], sl_distance: float) -> float:
        spec = SYMBOL_SPECS[symbol]
        if strategy.get("risk_mode", "percent") == "fixed":
            return round(max(0.01, float(strategy.get("fixed_lot", 0.05))), 2)
        balance = float(mt5_manager.account.get("balance", settings.INITIAL_BALANCE))
        risk_pct = float(strategy.get("risk_percent", 1.0))
        risk_amount = balance * (risk_pct / 100.0)
        denom = max(sl_distance * spec["contract_size"], 1.0)
        lot = risk_amount / denom
        return round(max(0.01, min(5.0, lot)), 2)

    def _today_realized_pnl(self) -> float:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        trades = db.get_trade_history(limit=200)
        return sum(float(t["pnl"]) for t in trades if str(t["closed_at"]).startswith(today))

    async def on_tick(self, symbol: str, bid: float, ask: float) -> None:
        """Update floating PnL, handle trailing stop/break-even, and check SL/TP on ticks."""
        if mt5_manager.account.get("is_live_mt5"):
            return  # MT5 terminal handles live SL/TP & floating PnL

        positions = db.get_positions(symbol)
        if not positions:
            self._refresh_paper_account()
            return

        spec = SYMBOL_SPECS[symbol]
        digits = spec["digits"]
        strategy = db.get_strategy(symbol)
        balance = max(float(db.get_setting("paper_balance", settings.INITIAL_BALANCE)), 1.0)
        closed_any = False

        for pos in positions:
            side = pos["side"]
            mark_price = bid if side == "BUY" else ask
            pnl = _calc_pnl(symbol, side, float(pos["lot"]), float(pos["open_price"]), mark_price)
            pnl_pct = round((pnl / balance) * 100.0, 2)
            sl = float(pos["sl"])
            tp = float(pos["tp"])
            open_p = float(pos["open_price"])

            # Check SL / TP hit
            hit_reason: Optional[str] = None
            if side == "BUY":
                if sl > 0 and mark_price <= sl:
                    hit_reason = "TRAILING" if sl > open_p else "SL HIT"
                elif tp > 0 and mark_price >= tp:
                    hit_reason = "TP HIT"
            else:
                if sl > 0 and mark_price >= sl:
                    hit_reason = "TRAILING" if sl < open_p else "SL HIT"
                elif tp > 0 and mark_price <= tp:
                    hit_reason = "TP HIT"

            if hit_reason:
                await self.close_position(int(pos["ticket"]), reason=hit_reason, close_price=mark_price)
                closed_any = True
                continue

            # Break-even & Trailing stop logic (paper engine)
            initial_risk = abs(open_p - sl) if sl > 0 else 0.0
            if initial_risk > 0:
                if bool(strategy.get("break_even", True)):
                    be_trigger = float(strategy.get("break_even_trigger_r", 0.8)) * initial_risk
                    if side == "BUY" and mark_price >= open_p + be_trigger and sl < open_p:
                        sl = round(open_p + spec["default_spread"], digits)
                    elif side == "SELL" and mark_price <= open_p - be_trigger and sl > open_p:
                        sl = round(open_p - spec["default_spread"], digits)

                if bool(strategy.get("trailing_stop", True)):
                    tr_trigger = float(strategy.get("trailing_trigger_r", 1.0)) * initial_risk
                    if side == "BUY" and mark_price >= open_p + tr_trigger:
                        candidate = round(mark_price - initial_risk * 0.7, digits)
                        if candidate > sl:
                            sl = candidate
                    elif side == "SELL" and mark_price <= open_p - tr_trigger:
                        candidate = round(mark_price + initial_risk * 0.7, digits)
                        if candidate < sl:
                            sl = candidate

            pos["current_price"] = round(mark_price, digits)
            pos["pnl"] = pnl
            pos["pnl_pct"] = pnl_pct
            pos["sl"] = sl
            db.upsert_position(pos)

        self._refresh_paper_account()
        if closed_any:
            await mt5_manager.broadcast({"type": "account", "payload": mt5_manager.account})
            await mt5_manager.broadcast({"type": "positions", "payload": db.get_positions()})
        else:
            await mt5_manager.broadcast({"type": "account", "payload": mt5_manager.account})
            await mt5_manager.broadcast({"type": "positions", "payload": db.get_positions()})

    async def open_order(
        self,
        symbol: str,
        side: str,
        lot: Optional[float] = None,
        sl: Optional[float] = None,
        tp: Optional[float] = None,
        comment: str = "Manual Web",
        source: str = "MANUAL",
    ) -> Dict[str, Any]:
        side = side.upper()
        spec = SYMBOL_SPECS[symbol]
        digits = spec["digits"]
        quote = mt5_manager.quotes[symbol]
        ai = mt5_manager.ai_scores.get(symbol, {})
        strat = db.get_strategy(symbol)

        entry = float(quote["ask"] if side == "BUY" else quote["bid"])
        atr_val = float(ai.get("atr", spec["volatility"]))
        if sl is None or sl <= 0:
            sl_dist = atr_val * float(strat.get("sl_atr_mult", 1.6))
            sl = entry - sl_dist if side == "BUY" else entry + sl_dist
        if tp is None or tp <= 0:
            tp_dist = atr_val * float(strat.get("tp_atr_mult", 3.0))
            tp = entry + tp_dist if side == "BUY" else entry - tp_dist

        sl = round(float(sl), digits)
        tp = round(float(tp), digits)
        calc_lot = float(lot) if lot and lot > 0 else self._compute_lot(symbol, strat, abs(entry - sl))

        # Forward to live MT5 Bridge if connected
        if mt5_manager.mt5_bridge_ws is not None:
            sent = await mt5_manager.send_mt5_command(
                {
                    "action": "open_order",
                    "symbol": symbol,
                    "side": side,
                    "lot": calc_lot,
                    "sl": sl,
                    "tp": tp,
                    "comment": comment,
                }
            )
            if sent:
                log = db.add_log(
                    "ORDER",
                    symbol,
                    f"Perintah {side} {symbol} {calc_lot} lot dikirim ke MT5 Bridge (SL {sl} / TP {tp}).",
                    symbol=symbol,
                )
                await mt5_manager.broadcast({"type": "log", "payload": log})
                return {"status": "sent_to_mt5", "symbol": symbol, "side": side, "lot": calc_lot, "sl": sl, "tp": tp}

        # Paper execution on VPS
        ticket = db.next_ticket()
        pos = {
            "ticket": ticket,
            "symbol": symbol,
            "side": side,
            "lot": round(calc_lot, 2),
            "open_price": round(entry, digits),
            "current_price": round(entry, digits),
            "sl": sl,
            "tp": tp,
            "ai_score": int(ai.get("score", 50)),
            "pnl": 0.0,
            "pnl_pct": 0.0,
            "comment": comment,
            "source": source,
            "opened_at": utc_now_iso(),
        }
        db.upsert_position(pos)
        self._refresh_paper_account()

        log = db.add_log(
            "ORDER",
            symbol,
            f"Open {side} {symbol} {calc_lot:.2f} lot @ {entry:.{digits}f} | SL: {sl:.{digits}f} | TP: {tp:.{digits}f} (AI {pos['ai_score']})",
            symbol=symbol,
        )
        await mt5_manager.broadcast({"type": "log", "payload": log})
        await mt5_manager.broadcast({"type": "positions", "payload": db.get_positions()})
        await mt5_manager.broadcast({"type": "account", "payload": mt5_manager.account})

        if bool(db.get_setting("notify_open", True)):
            asyncio.create_task(
                telegram.send(
                    f"🟢 <b>OPEN {side} {symbol}</b>\nLot: {calc_lot:.2f}\nEntry: {entry:.{digits}f}\n"
                    f"SL: {sl:.{digits}f} | TP: {tp:.{digits}f}\nAI Score: {pos['ai_score']}/100\nSumber: {source}"
                )
            )
        return pos

    async def close_position(
        self, ticket: int, reason: str = "MANUAL", close_price: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        pos = db.get_position(ticket)
        if not pos:
            return None

        symbol = pos["symbol"]
        if mt5_manager.mt5_bridge_ws is not None and pos.get("source") == "MT5":
            await mt5_manager.send_mt5_command({"action": "close_order", "ticket": ticket, "symbol": symbol})
            log = db.add_log("ORDER", symbol, f"Perintah close #{ticket} {symbol} dikirim ke MT5 Bridge.", symbol=symbol)
            await mt5_manager.broadcast({"type": "log", "payload": log})
            return {"status": "sent_to_mt5", "ticket": ticket}

        spec = SYMBOL_SPECS[symbol]
        digits = spec["digits"]
        quote = mt5_manager.quotes[symbol]
        cp = float(close_price) if close_price is not None else float(quote["bid"] if pos["side"] == "BUY" else quote["ask"])
        pnl = _calc_pnl(symbol, pos["side"], float(pos["lot"]), float(pos["open_price"]), cp)
        balance = max(float(db.get_setting("paper_balance", settings.INITIAL_BALANCE)), 1.0)
        pnl_pct = round((pnl / balance) * 100.0, 2)

        trade = {
            "ticket": int(pos["ticket"]),
            "symbol": symbol,
            "side": pos["side"],
            "lot": pos["lot"],
            "open_price": pos["open_price"],
            "close_price": round(cp, digits),
            "sl": pos["sl"],
            "tp": pos["tp"],
            "ai_score": pos["ai_score"],
            "pnl": pnl,
            "pnl_pct": pnl_pct,
            "close_reason": reason,
            "source": pos["source"],
            "opened_at": pos["opened_at"],
            "closed_at": utc_now_iso(),
        }
        recorded = db.record_closed_trade(trade)
        new_bal = round(balance + pnl, 2)
        db.set_setting("paper_balance", new_bal)
        self._refresh_paper_account()

        icon = "WIN" if pnl > 0 else ("LOSS" if pnl < 0 else "BE")
        log = db.add_log(
            "ORDER",
            symbol,
            f"Close #{ticket} {symbol} {pos['side']} @ {cp:.{digits}f} | PnL: ${pnl:.2f} ({icon} • {reason})",
            symbol=symbol,
        )
        await mt5_manager.broadcast({"type": "trade_event", "payload": recorded})
        await mt5_manager.broadcast({"type": "log", "payload": log})
        await mt5_manager.broadcast({"type": "positions", "payload": db.get_positions()})
        await mt5_manager.broadcast({"type": "account", "payload": mt5_manager.account})

        if bool(db.get_setting("notify_close", True)):
            emoji = "✅" if pnl > 0 else "❌"
            asyncio.create_task(
                telegram.send(
                    f"{emoji} <b>CLOSE {pos['side']} {symbol} ({icon})</b>\n"
                    f"Ticket: #{ticket}\nPnL: <b>${pnl:+.2f}</b> ({pnl_pct:+.2f}%)\n"
                    f"Reason: {reason}\nBalance: ${new_bal:,.2f}"
                )
            )
        return recorded

    async def modify_position(self, ticket: int, sl: float, tp: float) -> Optional[Dict[str, Any]]:
        pos = db.get_position(ticket)
        if not pos:
            return None
        spec = SYMBOL_SPECS[pos["symbol"]]
        digits = spec["digits"]
        pos["sl"] = round(float(sl), digits)
        pos["tp"] = round(float(tp), digits)
        if mt5_manager.mt5_bridge_ws is not None and pos.get("source") == "MT5":
            await mt5_manager.send_mt5_command(
                {"action": "modify_order", "ticket": ticket, "symbol": pos["symbol"], "sl": pos["sl"], "tp": pos["tp"]}
            )
        db.upsert_position(pos)
        log = db.add_log(
            "ORDER",
            pos["symbol"],
            f"Modify #{ticket} {pos['symbol']} → SL: {pos['sl']:.{digits}f} | TP: {pos['tp']:.{digits}f}",
            symbol=pos["symbol"],
        )
        await mt5_manager.broadcast({"type": "log", "payload": log})
        await mt5_manager.broadcast({"type": "positions", "payload": db.get_positions()})
        return pos

    async def emergency_kill_switch(self) -> Dict[str, Any]:
        """Pause bot immediately and close every open position."""
        db.set_setting("bot_running", False)
        db.set_setting("auto_trade", False)
        open_pos = db.get_positions()
        closed: List[Dict[str, Any]] = []
        for p in open_pos:
            res = await self.close_position(int(p["ticket"]), reason="KILL SWITCH")
            if res:
                closed.append(res)
        log = db.add_log(
            "ERROR",
            "RISK",
            f"KILL SWITCH diaktifkan! Bot dijeda & {len(closed)} posisi ditutup paksa.",
        )
        await mt5_manager.broadcast({"type": "log", "payload": log})
        await mt5_manager.broadcast({"type": "status", "payload": mt5_manager.get_status()})
        asyncio.create_task(telegram.send(f"🚨 <b>KILL SWITCH ACTIVATED</b>\nBot dijeda & {len(closed)} posisi ditutup."))
        return {"bot_running": False, "closed_count": len(closed), "closed": closed}

    async def _loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(max(1.5, settings.BOT_EVAL_INTERVAL))
                if not bool(db.get_setting("bot_running", True)):
                    continue
                if not bool(db.get_setting("auto_trade", True)):
                    continue

                # Safety guard: never auto-trade on simulator ticks when live MT5 mode is selected
                mode = str(db.get_setting("mt5_mode", settings.MT5_MODE)).lower()
                if mode in {"bridge", "upstream"} and not mt5_manager.mt5_connected:
                    continue

                balance = max(float(mt5_manager.account.get("balance", settings.INITIAL_BALANCE)), 1.0)
                today_pnl = self._today_realized_pnl()
                today_pnl_pct = (today_pnl / balance) * 100.0

                for sym in SUPPORTED_SYMBOLS:
                    strat = db.get_strategy(sym)
                    if not bool(strat.get("enabled", True)):
                        continue
                    if not _active_session_allowed(strat):
                        continue

                    max_dd = float(strat.get("max_daily_drawdown", 3.0))
                    daily_target = float(strat.get("daily_profit_target", 5.0))
                    if today_pnl_pct <= -max_dd or today_pnl_pct >= daily_target:
                        continue

                    open_sym = db.get_positions(sym)
                    if len(open_sym) >= int(strat.get("max_open_trades", 2)):
                        continue

                    cooldown = float(strat.get("cooldown_minutes", 15)) * 60.0
                    if time.time() - self._last_entry_ts.get(sym, 0.0) < cooldown:
                        continue

                    quote = mt5_manager.quotes[sym]
                    if float(quote["spread"]) > float(strat.get("max_spread", 9999.0)):
                        continue

                    ai = mt5_manager.ai_scores.get(sym)
                    if not ai:
                        continue

                    score = int(ai["score"])
                    buy_min = int(strat.get("ai_min_score", 72))
                    sell_max = int(strat.get("ai_sell_threshold", 28))

                    if score >= buy_min and not any(p["side"] == "BUY" for p in open_sym):
                        self._last_entry_ts[sym] = time.time()
                        await self.open_order(
                            sym,
                            "BUY",
                            sl=ai.get("suggested_sl"),
                            tp=ai.get("suggested_tp"),
                            comment=f"AI Score {score} ({ai['pattern']})",
                            source="AI_BOT",
                        )
                    elif score <= sell_max and not any(p["side"] == "SELL" for p in open_sym):
                        self._last_entry_ts[sym] = time.time()
                        await self.open_order(
                            sym,
                            "SELL",
                            sl=ai.get("suggested_sl"),
                            tp=ai.get("suggested_tp"),
                            comment=f"AI Score {score} ({ai['pattern']})",
                            source="AI_BOT",
                        )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                db.add_log("WARN", "BOT", f"Evaluasi bot mengalami kendala: {exc}")
                await asyncio.sleep(3.0)


bot_engine = TradingBotEngine()
