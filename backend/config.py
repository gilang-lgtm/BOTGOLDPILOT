"""Configuration loader for GOLDPILOT VPS backend."""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import List

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent

load_dotenv(BASE_DIR / ".env")


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int) -> int:
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _parse_float(value: str | None, default: float) -> float:
    if value is None or not value.strip():
        return default
    try:
        return float(value.strip())
    except ValueError:
        return default


def _parse_list(value: str | None, default: List[str]) -> List[str]:
    if not value or not value.strip():
        return default
    return [item.strip() for item in value.split(",") if item.strip()]


class Settings:
    """Central runtime configuration loaded from environment variables."""

    APP_NAME: str = os.getenv("APP_NAME") or "GOLDPILOT AI Trading Bot"
    APP_ENV: str = os.getenv("APP_ENV") or "production"
    HOST: str = os.getenv("HOST") or "0.0.0.0"
    PORT: int = _parse_int(os.getenv("PORT"), 8000)

    # Security / JWT
    JWT_SECRET: str = os.getenv("JWT_SECRET", "") or secrets.token_urlsafe(48)
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_HOURS: int = _parse_int(os.getenv("JWT_EXPIRE_HOURS"), 24)

    # Default admin account (auto-created on first run)
    ADMIN_USERNAME: str = os.getenv("ADMIN_USERNAME") or "admin"
    ADMIN_EMAIL: str = os.getenv("ADMIN_EMAIL") or "admin@goldpilot.local"
    ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD") or "GoldPilot@2026"

    # CORS
    CORS_ORIGINS: List[str] = _parse_list(os.getenv("CORS_ORIGINS"), ["*"])

    # Database
    DB_PATH: Path = Path(os.getenv("DB_PATH") or str(BASE_DIR / "data" / "goldpilot.db"))
    SEED_DEMO_DATA: bool = _parse_bool(os.getenv("SEED_DEMO_DATA"), default=True)

    # MT5 WebSocket integration
    # Modes: "simulator" | "bridge" | "upstream"
    MT5_MODE: str = (os.getenv("MT5_MODE") or "simulator").strip().lower()
    MT5_BRIDGE_TOKEN: str = os.getenv("MT5_BRIDGE_TOKEN") or "change-this-mt5-bridge-token"
    MT5_WS_URL: str = os.getenv("MT5_WS_URL") or ""
    MT5_SYMBOLS: List[str] = _parse_list(os.getenv("MT5_SYMBOLS"), ["XAUUSD", "BTCUSD"])
    DEFAULT_TIMEFRAME: str = (os.getenv("DEFAULT_TIMEFRAME") or "M15").upper()

    # Telegram alerts (optional)
    TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN") or ""
    TELEGRAM_CHAT_ID: str = os.getenv("TELEGRAM_CHAT_ID") or ""
    TELEGRAM_ENABLED: bool = _parse_bool(os.getenv("TELEGRAM_ENABLED"), default=False)

    # Initial paper / simulated account settings
    INITIAL_BALANCE: float = _parse_float(os.getenv("INITIAL_BALANCE"), 10000.0)
    SIMULATOR_TICK_INTERVAL: float = _parse_float(os.getenv("SIMULATOR_TICK_INTERVAL"), 1.2)

    # Bot loop interval (seconds)
    BOT_EVAL_INTERVAL: float = _parse_float(os.getenv("BOT_EVAL_INTERVAL"), 3.0)


settings = Settings()

# Normalize symbol naming mapping
SUPPORTED_SYMBOLS = ["XAUUSD", "BTCUSD"]
SYMBOL_ALIASES = {
    "XAU/USD": "XAUUSD",
    "XAUUSD": "XAUUSD",
    "GOLD": "XAUUSD",
    "XAUUSDm": "XAUUSD",
    "XAUUSD.a": "XAUUSD",
    "BTC/USD": "BTCUSD",
    "BTCUSD": "BTCUSD",
    "BTCUSDT": "BTCUSD",
    "BTCUSDm": "BTCUSD",
}

SUPPORTED_TIMEFRAMES = ["M1", "M5", "M15", "M30", "H1", "H4", "D1"]
TIMEFRAME_SECONDS = {
    "M1": 60,
    "M5": 300,
    "M15": 900,
    "M30": 1800,
    "H1": 3600,
    "H4": 14400,
    "D1": 86400,
}

SYMBOL_SPECS = {
    "XAUUSD": {
        "display": "XAU/USD",
        "name": "Gold Spot / US Dollar",
        "digits": 2,
        "point": 0.01,
        "contract_size": 100.0,  # 1 lot = 100 oz -> $1 move = $100 per lot
        "default_spread": 0.25,
        "base_price": 2652.40,
        "volatility": 0.95,
    },
    "BTCUSD": {
        "display": "BTC/USD",
        "name": "Bitcoin / US Dollar",
        "digits": 2,
        "point": 0.01,
        "contract_size": 1.0,  # 1 lot = 1 BTC -> $1 move = $1 per lot
        "default_spread": 18.0,
        "base_price": 96420.00,
        "volatility": 92.0,
    },
}


def normalize_symbol(symbol: str) -> str:
    cleaned = (symbol or "").strip()
    if cleaned in SYMBOL_ALIASES:
        return SYMBOL_ALIASES[cleaned]
    upper = cleaned.upper().replace("/", "")
    if "XAU" in upper or "GOLD" in upper:
        return "XAUUSD"
    if "BTC" in upper:
        return "BTCUSD"
    return upper
