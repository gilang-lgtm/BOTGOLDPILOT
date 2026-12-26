"""SQLite database layer for GOLDPILOT VPS backend."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import settings


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


DEFAULT_STRATEGIES: Dict[str, Dict[str, Any]] = {
    "XAUUSD": {
        "symbol": "XAUUSD",
        "enabled": True,
        "preset": "intraday",
        "timeframe": "M15",
        "ai_min_score": 72,
        "ai_sell_threshold": 28,
        "risk_mode": "percent",  # "percent" | "fixed"
        "risk_percent": 1.0,
        "fixed_lot": 0.05,
        "max_open_trades": 2,
        "max_daily_drawdown": 3.0,
        "daily_profit_target": 5.0,
        "max_spread": 0.45,
        "sl_atr_mult": 1.6,
        "tp_atr_mult": 3.0,
        "trailing_stop": True,
        "trailing_trigger_r": 1.0,
        "break_even": True,
        "break_even_trigger_r": 0.8,
        "news_filter": True,
        "session_asia": False,
        "session_london": True,
        "session_newyork": True,
        "cooldown_minutes": 15,
        "weight_trend": 30,
        "weight_momentum": 25,
        "weight_volatility": 15,
        "weight_structure": 20,
        "weight_session": 10,
    },
    "BTCUSD": {
        "symbol": "BTCUSD",
        "enabled": True,
        "preset": "intraday",
        "timeframe": "M15",
        "ai_min_score": 74,
        "ai_sell_threshold": 26,
        "risk_mode": "percent",
        "risk_percent": 0.8,
        "fixed_lot": 0.02,
        "max_open_trades": 2,
        "max_daily_drawdown": 3.5,
        "daily_profit_target": 6.0,
        "max_spread": 35.0,
        "sl_atr_mult": 1.8,
        "tp_atr_mult": 3.2,
        "trailing_stop": True,
        "trailing_trigger_r": 1.2,
        "break_even": True,
        "break_even_trigger_r": 0.9,
        "news_filter": False,
        "session_asia": True,
        "session_london": True,
        "session_newyork": True,
        "cooldown_minutes": 20,
        "weight_trend": 28,
        "weight_momentum": 27,
        "weight_volatility": 20,
        "weight_structure": 15,
        "weight_session": 10,
    },
}


class Database:
    """Thread-safe SQLite repository for users, trades, journal, strategies, and logs."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'admin',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS strategies (
                    symbol TEXT PRIMARY KEY,
                    config_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS positions (
                    ticket INTEGER PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    lot REAL NOT NULL,
                    open_price REAL NOT NULL,
                    current_price REAL NOT NULL,
                    sl REAL NOT NULL,
                    tp REAL NOT NULL,
                    ai_score INTEGER NOT NULL DEFAULT 50,
                    pnl REAL NOT NULL DEFAULT 0.0,
                    pnl_pct REAL NOT NULL DEFAULT 0.0,
                    comment TEXT DEFAULT '',
                    source TEXT DEFAULT 'AI_BOT',
                    opened_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS trade_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket INTEGER UNIQUE NOT NULL,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    lot REAL NOT NULL,
                    open_price REAL NOT NULL,
                    close_price REAL NOT NULL,
                    sl REAL NOT NULL DEFAULT 0.0,
                    tp REAL NOT NULL DEFAULT 0.0,
                    ai_score INTEGER NOT NULL DEFAULT 50,
                    pnl REAL NOT NULL,
                    pnl_pct REAL NOT NULL DEFAULT 0.0,
                    result TEXT NOT NULL,
                    close_reason TEXT DEFAULT 'MANUAL',
                    source TEXT DEFAULT 'AI_BOT',
                    opened_at TEXT NOT NULL,
                    closed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS journal_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket INTEGER,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    result TEXT NOT NULL,
                    pnl REAL NOT NULL DEFAULT 0.0,
                    setup_tag TEXT DEFAULT '',
                    emotion TEXT DEFAULT 'Disiplin',
                    timeframe TEXT DEFAULT 'M15',
                    ai_score INTEGER DEFAULT 50,
                    notes TEXT DEFAULT '',
                    lesson TEXT DEFAULT '',
                    rating INTEGER DEFAULT 3,
                    screenshot_url TEXT DEFAULT '',
                    trade_date TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bot_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    level TEXT NOT NULL,
                    category TEXT NOT NULL,
                    symbol TEXT DEFAULT '',
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    def ensure_defaults(self, password_hash_fn) -> None:
        """Seed admin account, strategy configs, runtime settings, and optional demo data."""
        with self._lock, self._connect() as conn:
            # 1. Default admin user
            row = conn.execute(
                "SELECT id FROM users WHERE username = ?", (settings.ADMIN_USERNAME,)
            ).fetchone()
            if not row:
                conn.execute(
                    """
                    INSERT INTO users (username, email, password_hash, role, created_at)
                    VALUES (?, ?, ?, 'admin', ?)
                    """,
                    (
                        settings.ADMIN_USERNAME,
                        settings.ADMIN_EMAIL,
                        password_hash_fn(settings.ADMIN_PASSWORD),
                        utc_now_iso(),
                    ),
                )

            # 2. Default strategies
            for symbol, cfg in DEFAULT_STRATEGIES.items():
                existing = conn.execute(
                    "SELECT symbol FROM strategies WHERE symbol = ?", (symbol,)
                ).fetchone()
                if not existing:
                    conn.execute(
                        "INSERT INTO strategies (symbol, config_json, updated_at) VALUES (?, ?, ?)",
                        (symbol, json.dumps(cfg), utc_now_iso()),
                    )

            # 3. Default app settings
            default_runtime = {
                "bot_running": True,
                "auto_trade": True,
                "mt5_mode": settings.MT5_MODE,
                "mt5_ws_url": settings.MT5_WS_URL,
                "telegram_enabled": settings.TELEGRAM_ENABLED,
                "telegram_bot_token": settings.TELEGRAM_BOT_TOKEN,
                "telegram_chat_id": settings.TELEGRAM_CHAT_ID,
                "paper_balance": settings.INITIAL_BALANCE,
                "notify_open": True,
                "notify_close": True,
                "notify_ai_strong": True,
            }
            for k, v in default_runtime.items():
                existing = conn.execute(
                    "SELECT key FROM app_settings WHERE key = ?", (k,)
                ).fetchone()
                if not existing:
                    conn.execute(
                        "INSERT INTO app_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                        (k, json.dumps(v), utc_now_iso()),
                    )

            # 4. Seed realistic demo history & journal if empty
            if settings.SEED_DEMO_DATA:
                hist_count = conn.execute("SELECT COUNT(*) FROM trade_history").fetchone()[0]
                if hist_count == 0:
                    self._seed_demo_trades_and_journal(conn)

    def _seed_demo_trades_and_journal(self, conn: sqlite3.Connection) -> None:
        now = datetime.now(timezone.utc)
        demo_trades = [
            (910401, "XAUUSD", "BUY", 0.08, 2618.20, 2631.40, 2611.50, 2632.00, 84, 105.60, 1.06, "WIN", "TP HIT", 72),
            (910402, "BTCUSD", "BUY", 0.03, 94120.00, 95480.00, 93450.00, 95500.00, 81, 40.80, 0.41, "WIN", "TP HIT", 64),
            (910403, "XAUUSD", "SELL", 0.06, 2634.80, 2641.20, 2641.20, 2620.00, 26, -38.40, -0.38, "LOSS", "SL HIT", 56),
            (910404, "BTCUSD", "SELL", 0.04, 95820.00, 94610.00, 96400.00, 94550.00, 22, 48.40, 0.48, "WIN", "TRAILING", 49),
            (910405, "XAUUSD", "BUY", 0.10, 2626.50, 2640.90, 2620.00, 2641.00, 88, 144.00, 1.44, "WIN", "TP HIT", 42),
            (910406, "XAUUSD", "BUY", 0.08, 2644.10, 2638.90, 2638.90, 2655.00, 74, -41.60, -0.42, "LOSS", "SL HIT", 36),
            (910407, "BTCUSD", "BUY", 0.05, 94950.00, 96290.00, 94300.00, 96300.00, 79, 67.00, 0.67, "WIN", "TP HIT", 28),
            (910408, "XAUUSD", "SELL", 0.08, 2650.20, 2639.70, 2656.00, 2638.50, 20, 84.00, 0.84, "WIN", "TRAILING", 20),
            (910409, "BTCUSD", "SELL", 0.04, 96100.00, 96680.00, 96680.00, 95000.00, 29, -23.20, -0.23, "LOSS", "SL HIT", 14),
            (910410, "XAUUSD", "BUY", 0.10, 2637.40, 2649.80, 2631.50, 2650.00, 86, 124.00, 1.24, "WIN", "TP HIT", 8),
            (910411, "BTCUSD", "BUY", 0.06, 95580.00, 96510.00, 95120.00, 96520.00, 83, 55.80, 0.56, "WIN", "TP HIT", 3),
            (910412, "XAUUSD", "BUY", 0.06, 2648.60, 2653.40, 2644.00, 2658.00, 77, 28.80, 0.29, "WIN", "AI EXIT", 1),
        ]
        for row in demo_trades:
            ticket, sym, side, lot, op, cp, sl, tp, score, pnl, pnl_pct, res, reason, hrs_ago = row
            opened = (now - timedelta(hours=hrs_ago + 2)).isoformat()
            closed = (now - timedelta(hours=hrs_ago)).isoformat()
            conn.execute(
                """
                INSERT INTO trade_history
                (ticket, symbol, side, lot, open_price, close_price, sl, tp, ai_score, pnl, pnl_pct,
                 result, close_reason, source, opened_at, closed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'AI_BOT', ?, ?)
                """,
                (ticket, sym, side, lot, op, cp, sl, tp, score, pnl, pnl_pct, res, reason, opened, closed),
            )

        demo_journal = [
            (
                910405,
                "XAUUSD",
                "BUY",
                "WIN",
                144.00,
                "Breakout + EMA Pullback",
                "Disiplin",
                "M15",
                88,
                "Entry sesuai konfirmasi AI Score 88, harga breakout resistance 2626 dengan volume London open.",
                "Sabar menunggu pullback sebelum entry memberikan RR 1:2.2 yang optimal.",
                5,
                (now - timedelta(hours=42)).strftime("%Y-%m-%d"),
            ),
            (
                910403,
                "XAUUSD",
                "SELL",
                "LOSS",
                -38.40,
                "Counter-trend Reversal",
                "Waspada",
                "M15",
                26,
                "Sinyal jual muncul terlalu dekat dengan news rilis US CPI, terkena spike SL.",
                "Aktifkan filter berita minimal 30 menit sebelum/sesudah high-impact news.",
                2,
                (now - timedelta(hours=56)).strftime("%Y-%m-%d"),
            ),
            (
                910407,
                "BTCUSD",
                "BUY",
                "WIN",
                67.00,
                "Momentum Continuation",
                "Tenang",
                "M15",
                79,
                "Trend H1 bullish kuat, RSI pullback ke area 48 lalu mantul dengan candle engulfing.",
                "Kombinasi trend alignment dan ATR trailing stop menjaga profit tetap aman.",
                4,
                (now - timedelta(hours=28)).strftime("%Y-%m-%d"),
            ),
            (
                910410,
                "XAUUSD",
                "BUY",
                "WIN",
                124.00,
                "Smart Money Sweep",
                "Disiplin",
                "M15",
                86,
                "Liquidity sweep di area support 2635 lalu AI scoring naik tajam dari 58 ke 86.",
                "Konfluensi S&R + AI score > 80 memiliki win rate tertinggi minggu ini.",
                5,
                (now - timedelta(hours=8)).strftime("%Y-%m-%d"),
            ),
        ]
        for entry in demo_journal:
            ticket, sym, side, res, pnl, tag, emo, tf, score, notes, lesson, rating, tdate = entry
            ts = utc_now_iso()
            conn.execute(
                """
                INSERT INTO journal_entries
                (ticket, symbol, side, result, pnl, setup_tag, emotion, timeframe, ai_score,
                 notes, lesson, rating, screenshot_url, trade_date, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?)
                """,
                (ticket, sym, side, res, pnl, tag, emo, tf, score, notes, lesson, rating, tdate, ts, ts),
            )

        # Seed 2 open positions so Home shows live Open PnL immediately
        open_seed = [
            (920101, "XAUUSD", "BUY", 0.08, 2649.80, 2652.40, 2642.50, 2664.00, 81, 20.80, 0.21, "AI Confluence Entry"),
            (920102, "BTCUSD", "BUY", 0.03, 96180.00, 96420.00, 95520.00, 97650.00, 76, 7.20, 0.07, "Momentum Breakout"),
        ]
        for ticket, sym, side, lot, op, cp, sl, tp, score, pnl, pnl_pct, comment in open_seed:
            conn.execute(
                """
                INSERT OR IGNORE INTO positions
                (ticket, symbol, side, lot, open_price, current_price, sl, tp, ai_score, pnl, pnl_pct,
                 comment, source, opened_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'AI_BOT', ?)
                """,
                (ticket, sym, side, lot, op, cp, sl, tp, score, pnl, pnl_pct, comment, utc_now_iso()),
            )

        # Seed initial bot logs
        logs = [
            ("INFO", "SYSTEM", "", "GOLDPILOT VPS Engine berhasil dijalankan."),
            ("INFO", "MT5", "", "Siap menerima stream candle & tick WebSocket MT5."),
            ("SIGNAL", "XAUUSD", "XAUUSD", "AI Score XAUUSD mencapai 81/100 (BUY) — Trend & SMC selaras."),
            ("ORDER", "XAUUSD", "XAUUSD", "Open BUY XAUUSD 0.08 lot @ 2649.80 | SL: 2642.50 | TP: 2664.00"),
            ("SIGNAL", "BTCUSD", "BTCUSD", "AI Score BTCUSD mencapai 76/100 (BUY) — Breakout momentum terkonfirmasi."),
        ]
        for level, cat, sym, msg in logs:
            conn.execute(
                "INSERT INTO bot_logs (level, category, symbol, message, created_at) VALUES (?, ?, ?, ?, ?)",
                (level, cat, sym, msg, utc_now_iso()),
            )

    # ---------------- USERS ----------------
    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?)",
                (username, username),
            ).fetchone()
            return dict(row) if row else None

    def get_user_by_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return dict(row) if row else None

    def update_user_password(self, user_id: int, new_hash: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, user_id))

    # ---------------- SETTINGS ----------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_settings WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            return json.loads(row["value_json"])

    def get_all_settings(self) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT key, value_json FROM app_settings").fetchall()
            return {r["key"]: json.loads(r["value_json"]) for r in rows}

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (key, json.dumps(value), utc_now_iso()),
            )

    def update_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            now = utc_now_iso()
            for key, value in updates.items():
                conn.execute(
                    """
                    INSERT INTO app_settings (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(value), now),
                )
        return self.get_all_settings()

    # ---------------- STRATEGIES ----------------
    def get_strategies(self) -> Dict[str, Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT symbol, config_json, updated_at FROM strategies").fetchall()
            out: Dict[str, Dict[str, Any]] = {}
            for r in rows:
                cfg = json.loads(r["config_json"])
                cfg["updated_at"] = r["updated_at"]
                out[r["symbol"]] = cfg
            return out

    def get_strategy(self, symbol: str) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT config_json, updated_at FROM strategies WHERE symbol = ?", (symbol,)
            ).fetchone()
            if not row:
                return dict(DEFAULT_STRATEGIES.get(symbol, DEFAULT_STRATEGIES["XAUUSD"]))
            cfg = json.loads(row["config_json"])
            cfg["updated_at"] = row["updated_at"]
            return cfg

    def save_strategy(self, symbol: str, config: Dict[str, Any]) -> Dict[str, Any]:
        existing = self.get_strategy(symbol)
        existing.pop("updated_at", None)
        merged = {**existing, **config, "symbol": symbol}
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO strategies (symbol, config_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET config_json = excluded.config_json, updated_at = excluded.updated_at
                """,
                (symbol, json.dumps(merged), now),
            )
        merged["updated_at"] = now
        return merged

    # ---------------- POSITIONS ----------------
    def get_positions(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if symbol:
                rows = conn.execute(
                    "SELECT * FROM positions WHERE symbol = ? ORDER BY opened_at DESC", (symbol,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM positions ORDER BY opened_at DESC").fetchall()
            return [dict(r) for r in rows]

    def get_position(self, ticket: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM positions WHERE ticket = ?", (ticket,)).fetchone()
            return dict(row) if row else None

    def upsert_position(self, pos: Dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO positions
                (ticket, symbol, side, lot, open_price, current_price, sl, tp, ai_score, pnl, pnl_pct,
                 comment, source, opened_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticket) DO UPDATE SET
                    current_price = excluded.current_price,
                    sl = excluded.sl,
                    tp = excluded.tp,
                    pnl = excluded.pnl,
                    pnl_pct = excluded.pnl_pct
                """,
                (
                    int(pos["ticket"]),
                    pos["symbol"],
                    pos["side"],
                    float(pos["lot"]),
                    float(pos["open_price"]),
                    float(pos["current_price"]),
                    float(pos.get("sl", 0.0)),
                    float(pos.get("tp", 0.0)),
                    int(pos.get("ai_score", 50)),
                    float(pos.get("pnl", 0.0)),
                    float(pos.get("pnl_pct", 0.0)),
                    pos.get("comment", ""),
                    pos.get("source", "AI_BOT"),
                    pos.get("opened_at", utc_now_iso()),
                ),
            )

    def sync_positions_snapshot(self, positions: List[Dict[str, Any]]) -> None:
        """Replace current open positions with a live snapshot from MT5 bridge."""
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM positions")
            for pos in positions:
                conn.execute(
                    """
                    INSERT INTO positions
                    (ticket, symbol, side, lot, open_price, current_price, sl, tp, ai_score, pnl, pnl_pct,
                     comment, source, opened_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(pos["ticket"]),
                        pos["symbol"],
                        pos["side"],
                        float(pos["lot"]),
                        float(pos["open_price"]),
                        float(pos.get("current_price", pos["open_price"])),
                        float(pos.get("sl", 0.0)),
                        float(pos.get("tp", 0.0)),
                        int(pos.get("ai_score", 50)),
                        float(pos.get("pnl", 0.0)),
                        float(pos.get("pnl_pct", 0.0)),
                        pos.get("comment", ""),
                        pos.get("source", "MT5"),
                        pos.get("opened_at", utc_now_iso()),
                    ),
                )

    def delete_position(self, ticket: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM positions WHERE ticket = ?", (ticket,))

    def next_ticket(self) -> int:
        with self._lock, self._connect() as conn:
            max_open = conn.execute("SELECT COALESCE(MAX(ticket), 920100) FROM positions").fetchone()[0]
            max_hist = conn.execute("SELECT COALESCE(MAX(ticket), 920100) FROM trade_history").fetchone()[0]
            return int(max(max_open, max_hist)) + 1

    # ---------------- TRADE HISTORY ----------------
    def record_closed_trade(self, trade: Dict[str, Any]) -> Dict[str, Any]:
        pnl = round(float(trade["pnl"]), 2)
        result = "WIN" if pnl > 0 else ("LOSS" if pnl < 0 else "BE")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO trade_history
                (ticket, symbol, side, lot, open_price, close_price, sl, tp, ai_score, pnl, pnl_pct,
                 result, close_reason, source, opened_at, closed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(trade["ticket"]),
                    trade["symbol"],
                    trade["side"],
                    float(trade["lot"]),
                    float(trade["open_price"]),
                    float(trade["close_price"]),
                    float(trade.get("sl", 0.0)),
                    float(trade.get("tp", 0.0)),
                    int(trade.get("ai_score", 50)),
                    pnl,
                    round(float(trade.get("pnl_pct", 0.0)), 2),
                    result,
                    trade.get("close_reason", "MANUAL"),
                    trade.get("source", "AI_BOT"),
                    trade.get("opened_at", utc_now_iso()),
                    trade.get("closed_at", utc_now_iso()),
                ),
            )
            conn.execute("DELETE FROM positions WHERE ticket = ?", (int(trade["ticket"]),))
        return {**trade, "pnl": pnl, "result": result}

    def get_trade_history(
        self,
        symbol: Optional[str] = None,
        result: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        query = "SELECT * FROM trade_history WHERE 1=1"
        params: List[Any] = []
        if symbol and symbol.upper() != "ALL":
            query += " AND symbol = ?"
            params.append(symbol.upper())
        if result and result.upper() != "ALL":
            query += " AND result = ?"
            params.append(result.upper())
        query += " ORDER BY closed_at DESC LIMIT ?"
        params.append(limit)
        with self._lock, self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    # ---------------- JOURNAL ----------------
    def get_journal_entries(
        self,
        symbol: Optional[str] = None,
        result: Optional[str] = None,
        search: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        query = "SELECT * FROM journal_entries WHERE 1=1"
        params: List[Any] = []
        if symbol and symbol.upper() != "ALL":
            query += " AND symbol = ?"
            params.append(symbol.upper())
        if result and result.upper() != "ALL":
            query += " AND result = ?"
            params.append(result.upper())
        if search:
            query += " AND (LOWER(notes) LIKE ? OR LOWER(setup_tag) LIKE ? OR LOWER(lesson) LIKE ?)"
            pat = f"%{search.lower()}%"
            params.extend([pat, pat, pat])
        query += " ORDER BY trade_date DESC, id DESC"
        with self._lock, self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def create_journal_entry(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        now = utc_now_iso()
        trade_date = entry.get("trade_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO journal_entries
                (ticket, symbol, side, result, pnl, setup_tag, emotion, timeframe, ai_score,
                 notes, lesson, rating, screenshot_url, trade_date, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.get("ticket"),
                    entry["symbol"],
                    entry["side"],
                    entry["result"],
                    float(entry.get("pnl", 0.0)),
                    entry.get("setup_tag", ""),
                    entry.get("emotion", "Disiplin"),
                    entry.get("timeframe", "M15"),
                    int(entry.get("ai_score", 50)),
                    entry.get("notes", ""),
                    entry.get("lesson", ""),
                    int(entry.get("rating", 3)),
                    entry.get("screenshot_url", ""),
                    trade_date,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM journal_entries WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def update_journal_entry(self, entry_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        allowed = {
            "symbol", "side", "result", "pnl", "setup_tag", "emotion", "timeframe",
            "ai_score", "notes", "lesson", "rating", "screenshot_url", "trade_date",
        }
        fields = [k for k in updates.keys() if k in allowed]
        if not fields:
            return None
        set_clause = ", ".join(f"{k} = ?" for k in fields) + ", updated_at = ?"
        params = [updates[k] for k in fields] + [utc_now_iso(), entry_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE journal_entries SET {set_clause} WHERE id = ?", params)
            row = conn.execute("SELECT * FROM journal_entries WHERE id = ?", (entry_id,)).fetchone()
            return dict(row) if row else None

    def delete_journal_entry(self, entry_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM journal_entries WHERE id = ?", (entry_id,))
            return cur.rowcount > 0

    # ---------------- LOGS ----------------
    def add_log(self, level: str, category: str, message: str, symbol: str = "") -> Dict[str, Any]:
        ts = utc_now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO bot_logs (level, category, symbol, message, created_at) VALUES (?, ?, ?, ?, ?)",
                (level.upper(), category.upper(), symbol.upper(), message, ts),
            )
            # Keep last 500 logs to prevent unbounded DB growth on VPS
            conn.execute(
                "DELETE FROM bot_logs WHERE id NOT IN (SELECT id FROM bot_logs ORDER BY id DESC LIMIT 500)"
            )
            return {
                "id": cur.lastrowid,
                "level": level.upper(),
                "category": category.upper(),
                "symbol": symbol.upper(),
                "message": message,
                "created_at": ts,
            }

    def get_logs(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM bot_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]


db = Database(settings.DB_PATH)
