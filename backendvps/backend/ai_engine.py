"""Pure-Python AI Scoring & Technical Analysis Engine for XAUUSD & BTCUSD.

No heavy native dependencies (no TA-Lib / pandas required) so it runs cleanly
on any lightweight Linux or Windows VPS.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .config import SYMBOL_SPECS


def ema(values: List[float], period: int) -> List[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    result = [values[0]]
    for price in values[1:]:
        result.append(price * k + result[-1] * (1.0 - k))
    return result


def sma(values: List[float], period: int) -> List[float]:
    if len(values) < period:
        return [sum(values) / max(len(values), 1)] * len(values)
    out: List[float] = []
    window_sum = sum(values[:period])
    for i in range(len(values)):
        if i < period - 1:
            out.append(sum(values[: i + 1]) / (i + 1))
        elif i == period - 1:
            out.append(window_sum / period)
        else:
            window_sum += values[i] - values[i - period]
            out.append(window_sum / period)
    return out


def rsi(values: List[float], period: int = 14) -> float:
    if len(values) < period + 1:
        return 50.0
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        delta = values[i] - values[i - 1]
        if delta >= 0:
            gains += delta
        else:
            losses -= delta
    avg_gain = gains / period
    avg_loss = losses / period
    for i in range(period + 1, len(values)):
        delta = values[i] - values[i - 1]
        gain = max(delta, 0.0)
        loss = max(-delta, 0.0)
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def macd(values: List[float], fast: int = 12, slow: int = 26, signal: int = 9) -> Tuple[float, float, float]:
    if len(values) < slow + 2:
        return 0.0, 0.0, 0.0
    ema_fast = ema(values, fast)
    ema_slow = ema(values, slow)
    macd_line = [f - s for f, s in zip(ema_fast, ema_slow)]
    sig_line = ema(macd_line, signal)
    hist = macd_line[-1] - sig_line[-1]
    return macd_line[-1], sig_line[-1], hist


def atr(candles: List[Dict[str, Any]], period: int = 14) -> float:
    if len(candles) < 2:
        return 1.0
    trs: List[float] = []
    for i in range(1, len(candles)):
        h = float(candles[i]["high"])
        l = float(candles[i]["low"])
        prev_c = float(candles[i - 1]["close"])
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        trs.append(tr)
    window = trs[-period:] if len(trs) >= period else trs
    return sum(window) / max(len(window), 1)


def bollinger_bands(values: List[float], period: int = 20, mult: float = 2.0) -> Tuple[float, float, float]:
    if not values:
        return 0.0, 0.0, 0.0
    window = values[-period:] if len(values) >= period else values
    mean = sum(window) / len(window)
    var = sum((v - mean) ** 2 for v in window) / len(window)
    std = math.sqrt(var)
    return mean + mult * std, mean, mean - mult * std


def detect_sr_levels(candles: List[Dict[str, Any]], lookback: int = 60) -> Tuple[float, float]:
    window = candles[-lookback:] if len(candles) > lookback else candles
    highs = [float(c["high"]) for c in window]
    lows = [float(c["low"]) for c in window]
    # Cluster near recent swing high / low using percentile-like slicing
    sorted_h = sorted(highs)
    sorted_l = sorted(lows)
    resistance = sorted_h[int(len(sorted_h) * 0.88)]
    support = sorted_l[int(len(sorted_l) * 0.12)]
    return support, resistance


def detect_candle_pattern(candles: List[Dict[str, Any]]) -> Tuple[str, float]:
    """Detect simple high-value candlestick patterns returning (name, score_bias -1..1)."""
    if len(candles) < 3:
        return "Normal", 0.0
    c1 = candles[-2]  # last closed candle
    c2 = candles[-3]
    o1, h1, l1, cl1 = float(c1["open"]), float(c1["high"]), float(c1["low"]), float(c1["close"])
    o2, cl2 = float(c2["open"]), float(c2["close"])
    body1 = abs(cl1 - o1)
    rng1 = max(h1 - l1, 1e-9)
    upper_wick = h1 - max(o1, cl1)
    lower_wick = min(o1, cl1) - l1

    # Engulfing
    if cl2 < o2 and cl1 > o1 and cl1 > o2 and o1 <= cl2:
        return "Bullish Engulfing", 0.85
    if cl2 > o2 and cl1 < o1 and cl1 < o2 and o1 >= cl2:
        return "Bearish Engulfing", -0.85

    # Pin bar
    if lower_wick > body1 * 2.1 and upper_wick < rng1 * 0.25:
        return "Bullish Pin Bar", 0.65
    if upper_wick > body1 * 2.1 and lower_wick < rng1 * 0.25:
        return "Bearish Pin Bar", -0.65

    if body1 / rng1 > 0.72:
        return ("Bullish Momentum Bar", 0.45) if cl1 > o1 else ("Bearish Momentum Bar", -0.45)
    return "Neutral Structure", 0.0


def current_market_session() -> Tuple[str, float]:
    """Return active market session label and base liquidity score (0-100)."""
    hour = datetime.now(timezone.utc).hour
    if 12 <= hour < 16:
        return "London-NY Overlap", 92.0
    if 7 <= hour < 12:
        return "London", 80.0
    if 16 <= hour < 21:
        return "New York", 78.0
    return "Asia", 56.0


def clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


class AIEngine:
    """Computes real-time AI confluence scores (0-100) and actionable trade plans."""

    def analyze(
        self,
        symbol: str,
        candles: List[Dict[str, Any]],
        strategy: Optional[Dict[str, Any]] = None,
        spread: Optional[float] = None,
    ) -> Dict[str, Any]:
        spec = SYMBOL_SPECS.get(symbol, SYMBOL_SPECS["XAUUSD"])
        digits = spec["digits"]
        if len(candles) < 20:
            price = float(candles[-1]["close"]) if candles else spec["base_price"]
            return {
                "symbol": symbol,
                "score": 50,
                "signal": "NEUTRAL",
                "bias": "RANGING",
                "confidence": 50,
                "price": round(price, digits),
                "rsi": 50.0,
                "macd_hist": 0.0,
                "ema20": round(price, digits),
                "ema50": round(price, digits),
                "atr": round(spec["volatility"], digits),
                "support": round(price - spec["volatility"] * 2, digits),
                "resistance": round(price + spec["volatility"] * 2, digits),
                "bb_upper": round(price + spec["volatility"] * 2, digits),
                "bb_lower": round(price - spec["volatility"] * 2, digits),
                "pattern": "Collecting Data",
                "session": current_market_session()[0],
                "spread": round(spread if spread is not None else spec["default_spread"], digits),
                "suggested_entry": round(price, digits),
                "suggested_sl": round(price - spec["volatility"] * 1.5, digits),
                "suggested_tp": round(price + spec["volatility"] * 3.0, digits),
                "risk_reward": "1:2.0",
                "factors": {
                    "trend": 50,
                    "momentum": 50,
                    "volatility": 50,
                    "structure": 50,
                    "session": 50,
                },
                "reasons": ["Menunggu histori candle mencukupi untuk kalkulasi AI penuh."],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }

        closes = [float(c["close"]) for c in candles]
        volumes = [float(c.get("volume", 1.0)) for c in candles]
        price = closes[-1]

        ema20_series = ema(closes, 20)
        ema50_series = ema(closes, 50)
        ema20 = ema20_series[-1]
        ema50 = ema50_series[-1]
        ema20_slope = (ema20 - ema20_series[-5]) / max(abs(price), 1e-9) * 1000.0

        rsi_val = rsi(closes, 14)
        macd_line, macd_sig, macd_hist = macd(closes)
        atr_val = atr(candles, 14)
        bb_upper, bb_mid, bb_lower = bollinger_bands(closes, 20, 2.0)
        support, resistance = detect_sr_levels(candles, 60)
        pattern_name, pattern_bias = detect_candle_pattern(candles)
        session_name, session_liquidity = current_market_session()

        # 1. Trend factor (0-100, >50 bullish, <50 bearish)
        trend_score = 50.0
        if price > ema20:
            trend_score += 14.0
        else:
            trend_score -= 14.0
        if ema20 > ema50:
            trend_score += 18.0
        else:
            trend_score -= 18.0
        trend_score += max(-16.0, min(16.0, ema20_slope * 18.0))
        trend_score = clamp(trend_score)

        # 2. Momentum factor (RSI + MACD)
        momentum_score = 50.0
        if 52 <= rsi_val <= 70:
            momentum_score += 20.0
        elif rsi_val > 70:
            # Slightly overbought caution
            momentum_score += 6.0
        elif 30 <= rsi_val <= 48:
            momentum_score -= 20.0
        elif rsi_val < 30:
            momentum_score -= 6.0
        else:
            momentum_score += (rsi_val - 50.0) * 1.2

        hist_norm = macd_hist / max(atr_val, 1e-6)
        momentum_score += max(-24.0, min(24.0, hist_norm * 55.0))
        momentum_score = clamp(momentum_score)

        # 3. Volatility & Volume factor (directional boost when breakout volume expands)
        avg_vol = sum(volumes[-20:]) / max(len(volumes[-20:]), 1)
        vol_ratio = volumes[-1] / max(avg_vol, 1e-6)
        bb_pos = (price - bb_lower) / max(bb_upper - bb_lower, 1e-6)  # 0..1
        dir_sign = 1.0 if trend_score >= 50 else -1.0
        volatility_score = 50.0 + (bb_pos - 0.5) * 32.0
        if vol_ratio > 1.15:
            volatility_score += dir_sign * min(18.0, (vol_ratio - 1.0) * 28.0)
        volatility_score = clamp(volatility_score)

        # 4. Structure / Smart Money / S&R Confluence
        sr_span = max(resistance - support, atr_val)
        dist_from_support = (price - support) / sr_span
        structure_score = 50.0 + pattern_bias * 24.0
        if dist_from_support < 0.28 and pattern_bias >= 0:
            structure_score += 18.0  # Bounce near demand/support
        elif dist_from_support > 0.72 and pattern_bias <= 0:
            structure_score -= 18.0  # Rejection near supply/resistance
        elif price > resistance:
            structure_score += 16.0  # Bullish breakout
        elif price < support:
            structure_score -= 16.0  # Bearish breakdown
        structure_score = clamp(structure_score)

        # 5. Session & Spread quality (nudges toward direction when session is liquid)
        live_spread = spread if spread is not None else spec["default_spread"]
        max_spread = float((strategy or {}).get("max_spread", spec["default_spread"] * 2.0))
        spread_ok = live_spread <= max_spread
        session_quality = session_liquidity if spread_ok else max(25.0, session_liquidity - 35.0)
        session_score = clamp(50.0 + (session_quality - 50.0) * (0.65 if dir_sign > 0 else -0.65))

        # Apply user-configured strategy weights
        strat = strategy or {}
        w_trend = float(strat.get("weight_trend", 30))
        w_mom = float(strat.get("weight_momentum", 25))
        w_vol = float(strat.get("weight_volatility", 15))
        w_struct = float(strat.get("weight_structure", 20))
        w_sess = float(strat.get("weight_session", 10))
        w_sum = max(w_trend + w_mom + w_vol + w_struct + w_sess, 1.0)

        weighted_score = (
            trend_score * w_trend
            + momentum_score * w_mom
            + volatility_score * w_vol
            + structure_score * w_struct
            + session_score * w_sess
        ) / w_sum
        final_score = int(round(clamp(weighted_score)))

        buy_min = int(strat.get("ai_min_score", 72))
        sell_max = int(strat.get("ai_sell_threshold", 28))

        if final_score >= max(80, buy_min + 6):
            signal = "STRONG BUY"
            bias = "BULLISH"
        elif final_score >= buy_min or final_score >= 62:
            signal = "BUY"
            bias = "BULLISH"
        elif final_score <= min(20, sell_max - 6):
            signal = "STRONG SELL"
            bias = "BEARISH"
        elif final_score <= sell_max or final_score <= 38:
            signal = "SELL"
            bias = "BEARISH"
        else:
            signal = "NEUTRAL"
            bias = "RANGING"

        # Suggested Entry / SL / TP using strategy ATR multipliers
        sl_mult = float(strat.get("sl_atr_mult", 1.6))
        tp_mult = float(strat.get("tp_atr_mult", 3.0))
        if signal in {"BUY", "STRONG BUY"}:
            sl_price = price - atr_val * sl_mult
            tp_price = price + atr_val * tp_mult
        elif signal in {"SELL", "STRONG SELL"}:
            sl_price = price + atr_val * sl_mult
            tp_price = price - atr_val * tp_mult
        else:
            sl_price = price - atr_val * sl_mult
            tp_price = price + atr_val * tp_mult
        rr_ratio = round(tp_mult / max(sl_mult, 0.1), 1)

        # Human-readable Indonesian reasoning
        reasons: List[str] = []
        if ema20 > ema50 and price > ema20:
            reasons.append(f"Struktur uptrend aktif: harga berada di atas EMA20 ({ema20:.{digits}f}) & EMA50 ({ema50:.{digits}f}).")
        elif ema20 < ema50 and price < ema20:
            reasons.append(f"Struktur downtrend aktif: harga tertahan di bawah EMA20 ({ema20:.{digits}f}) & EMA50 ({ema50:.{digits}f}).")
        else:
            reasons.append("Harga berada di fase transisi / konsolidasi di sekitar EMA20 & EMA50.")

        if rsi_val >= 55 and macd_hist > 0:
            reasons.append(f"Momentum bullish terjaga (RSI {rsi_val:.1f}, MACD histogram positif).")
        elif rsi_val <= 45 and macd_hist < 0:
            reasons.append(f"Momentum bearish menguat (RSI {rsi_val:.1f}, MACD histogram negatif).")
        else:
            reasons.append(f"Momentum netral (RSI {rsi_val:.1f}); konfirmasi candle lanjutan disarankan.")

        if pattern_name != "Neutral Structure":
            reasons.append(f"Pola price action terdeteksi: {pattern_name}.")

        spread_note = "Spread aman" if spread_ok else f"Peringatan: spread melebar ({live_spread:.{digits}f})"
        reasons.append(f"Sesi aktif: {session_name} • {spread_note}.")

        confidence = int(round(min(98.0, abs(final_score - 50) * 1.9 + 5)))

        return {
            "symbol": symbol,
            "score": final_score,
            "signal": signal,
            "bias": bias,
            "confidence": confidence,
            "price": round(price, digits),
            "rsi": round(rsi_val, 2),
            "macd_line": round(macd_line, digits + 2),
            "macd_signal": round(macd_sig, digits + 2),
            "macd_hist": round(macd_hist, digits + 2),
            "ema20": round(ema20, digits),
            "ema50": round(ema50, digits),
            "atr": round(atr_val, digits),
            "support": round(support, digits),
            "resistance": round(resistance, digits),
            "bb_upper": round(bb_upper, digits),
            "bb_mid": round(bb_mid, digits),
            "bb_lower": round(bb_lower, digits),
            "pattern": pattern_name,
            "session": session_name,
            "spread": round(live_spread, digits),
            "spread_ok": spread_ok,
            "volume_ratio": round(vol_ratio, 2),
            "suggested_entry": round(price, digits),
            "suggested_sl": round(sl_price, digits),
            "suggested_tp": round(tp_price, digits),
            "risk_reward": f"1:{rr_ratio}",
            "factors": {
                "trend": int(round(trend_score)),
                "momentum": int(round(momentum_score)),
                "volatility": int(round(volatility_score)),
                "structure": int(round(structure_score)),
                "session": int(round(session_score)),
            },
            "reasons": reasons,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }


ai_engine = AIEngine()
