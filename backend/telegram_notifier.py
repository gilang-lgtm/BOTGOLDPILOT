"""Optional Telegram notification helper for GOLDPILOT VPS backend."""

from __future__ import annotations

from typing import Tuple

import httpx

from .database import db


class TelegramNotifier:
    """Sends trading alerts to Telegram Bot API when configured."""

    async def send(self, text: str, force: bool = False) -> Tuple[bool, str]:
        enabled = bool(db.get_setting("telegram_enabled", False))
        token = str(db.get_setting("telegram_bot_token", "") or "").strip()
        chat_id = str(db.get_setting("telegram_chat_id", "") or "").strip()

        if not force and not enabled:
            return False, "Telegram notifications disabled"
        if not token or not chat_id:
            return False, "Bot token atau Chat ID Telegram belum diisi"

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.post(url, json=payload)
            if resp.status_code == 200:
                return True, "Pesan Telegram terkirim."
            return False, f"Telegram API HTTP {resp.status_code}: {resp.text[:160]}"
        except Exception as exc:
            return False, f"Gagal kirim Telegram: {exc}"


telegram = TelegramNotifier()
