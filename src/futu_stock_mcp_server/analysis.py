"""Technical analysis computation engine for Futu Stock MCP Server.

Provides precise numerical computation for technical indicators.
All functions operate on lists of price/volume data and return computed results.
No external dependencies beyond Python stdlib (math).

Design principle: Let the program do exact computation, let the AI do interpretation.
"""

import math
from typing import List, Dict, Any, Optional


# ---------------------------------------------------------------------------
# Core Indicator Functions
# ---------------------------------------------------------------------------

def sma(values: List[float], period: int) -> List[Optional[float]]:
    """Simple Moving Average.

    Returns a list of same length as input. First (period-1) entries are None.
    """
    if not values or period <= 0 or period > len(values):
        return [None] * len(values) if values else []

    result: List[Optional[float]] = [None] * (period - 1)
    window_sum = sum(values[:period])
    result.append(round(window_sum / period, 4))

    for i in range(period, len(values)):
        window_sum += values[i] - values[i - period]
        result.append(round(window_sum / period, 4))

    return result


def ema(values: List[float], period: int) -> List[Optional[float]]:
    """Exponential Moving Average.

    Uses SMA of first *period* values as the seed, then applies EMA formula.
    """
    if not values or period <= 0 or period > len(values):
        return [None] * len(values) if values else []

    multiplier = 2.0 / (period + 1)
    result: List[Optional[float]] = [None] * (period - 1)

    seed = sum(values[:period]) / period
    result.append(round(seed, 4))

    for i in range(period, len(values)):
        prev = result[-1]
        curr = (values[i] - prev) * multiplier + prev
        result.append(round(curr, 4))

    return result


def rsi(prices: List[float], period: int = 14) -> List[Optional[float]]:
    """Relative Strength Index (Wilder's smoothing method).

    Returns values in 0-100 range. First *period* entries are None.
    """
    if not prices or period <= 0 or len(prices) < period + 1:
        return [None] * len(prices) if prices else []

    changes = [prices[i] - prices[i - 1] for i in range(1, len(prices))]
    gains = [max(0.0, c) for c in changes]
    losses = [max(0.0, -c) for c in changes]

    result: List[Optional[float]] = [None] * period

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    if avg_loss == 0:
        result.append(100.0)
    else:
        rs = avg_gain / avg_loss
        result.append(round(100.0 - (100.0 / (1.0 + rs)), 2))

    for i in range(period, len(changes)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

        if avg_loss == 0:
            result.append(100.0)
        else:
            rs = avg_gain / avg_loss
            result.append(round(100.0 - (100.0 / (1.0 + rs)), 2))

    return result


def macd(
    prices: List[float],
    fast: int = 12,
    slow: int = 26,
    signal_period: int = 9,
) -> Dict[str, List[Optional[float]]]:
    """MACD (Moving Average Convergence Divergence).

    Returns dict with 'macd_line', 'signal_line', 'histogram'.
    """
    n = len(prices) if prices else 0
    empty: Dict[str, List[Optional[float]]] = {
        "macd_line": [None] * n,
        "signal_line": [None] * n,
        "histogram": [None] * n,
    }

    if not prices or n < slow + signal_period:
        return empty

    fast_ema = ema(prices, fast)
    slow_ema = ema(prices, slow)

    macd_line: List[Optional[float]] = []
    for f, s in zip(fast_ema, slow_ema):
        if f is not None and s is not None:
            macd_line.append(round(f - s, 4))
        else:
            macd_line.append(None)

    valid_macd = [v for v in macd_line if v is not None]
    if len(valid_macd) < signal_period:
        return {"macd_line": macd_line, "signal_line": [None] * n, "histogram": [None] * n}

    signal_ema = ema(valid_macd, signal_period)

    signal_line: List[Optional[float]] = [None] * (n - len(signal_ema)) + signal_ema

    histogram: List[Optional[float]] = []
    for m, s in zip(macd_line, signal_line):
        if m is not None and s is not None:
            histogram.append(round(m - s, 4))
        else:
            histogram.append(None)

    return {"macd_line": macd_line, "signal_line": signal_line, "histogram": histogram}


def bollinger_bands(
    prices: List[float], period: int = 20, num_std: float = 2.0
) -> Dict[str, List[Optional[float]]]:
    """Bollinger Bands.

    Returns dict with 'upper', 'middle' (SMA), 'lower', 'bandwidth'.
    """
    n = len(prices) if prices else 0
    if not prices or period > n:
        return {
            "upper": [None] * n,
            "middle": [None] * n,
            "lower": [None] * n,
            "bandwidth": [None] * n,
        }

    middle = sma(prices, period)
    upper: List[Optional[float]] = []
    lower: List[Optional[float]] = []
    bandwidth: List[Optional[float]] = []

    for i in range(n):
        if middle[i] is None or i < period - 1:
            upper.append(None)
            lower.append(None)
            bandwidth.append(None)
        else:
            window = prices[i - period + 1 : i + 1]
            mean = middle[i]
            variance = sum((x - mean) ** 2 for x in window) / period
            std = math.sqrt(variance)
            u = round(mean + num_std * std, 4)
            lo = round(mean - num_std * std, 4)
            upper.append(u)
            lower.append(lo)
            bw = round((u - lo) / mean * 100, 4) if mean != 0 else None
            bandwidth.append(bw)

    return {"upper": upper, "middle": middle, "lower": lower, "bandwidth": bandwidth}


def kdj(
    high_prices: List[float],
    low_prices: List[float],
    close_prices: List[float],
    period: int = 9,
) -> Dict[str, List[Optional[float]]]:
    """KDJ Indicator.

    Returns dict with 'K', 'D', 'J' lines.
    """
    n = len(close_prices) if close_prices else 0
    if not close_prices or n < period:
        return {"K": [None] * n, "D": [None] * n, "J": [None] * n}

    rsv: List[Optional[float]] = [None] * (period - 1)
    for i in range(period - 1, n):
        window_high = max(high_prices[i - period + 1 : i + 1])
        window_low = min(low_prices[i - period + 1 : i + 1])
        if window_high == window_low:
            rsv.append(50.0)
        else:
            rsv.append(
                round((close_prices[i] - window_low) / (window_high - window_low) * 100, 2)
            )

    k_list: List[Optional[float]] = [None] * (period - 1)
    d_list: List[Optional[float]] = [None] * (period - 1)
    j_list: List[Optional[float]] = [None] * (period - 1)

    k_val = 50.0
    d_val = 50.0

    for i in range(period - 1, n):
        k_val = round((2.0 / 3.0) * k_val + (1.0 / 3.0) * rsv[i], 2)
        d_val = round((2.0 / 3.0) * d_val + (1.0 / 3.0) * k_val, 2)
        j_val = round(3.0 * k_val - 2.0 * d_val, 2)
        k_list.append(k_val)
        d_list.append(d_val)
        j_list.append(j_val)

    return {"K": k_list, "D": d_list, "J": j_list}


def pivot_support_resistance(
    high: float, low: float, close: float
) -> Dict[str, float]:
    """Classic Pivot Point support / resistance levels.

    Calculates from a single period's high/low/close (typically previous day).
    """
    pp = round((high + low + close) / 3, 4)
    return {
        "pivot": pp,
        "resistance_1": round(2 * pp - low, 4),
        "resistance_2": round(pp + (high - low), 4),
        "resistance_3": round(high + 2 * (pp - low), 4),
        "support_1": round(2 * pp - high, 4),
        "support_2": round(pp - (high - low), 4),
        "support_3": round(low - 2 * (high - pp), 4),
    }


def volume_analysis(volumes: List[float], period: int = 20) -> Dict[str, Any]:
    """Volume analysis — volume ratio vs recent average, trend detection."""
    if not volumes or len(volumes) < period + 1:
        return {"volume_ratio": None, "volume_trend": "insufficient_data"}

    current_vol = volumes[-1]
    avg_vol = sum(volumes[-period - 1 : -1]) / period

    if avg_vol == 0:
        return {"volume_ratio": None, "volume_trend": "no_volume"}

    vol_ratio = round(current_vol / avg_vol, 2)

    recent = volumes[-5:]
    if len(recent) >= 5:
        if all(recent[i] <= recent[i + 1] for i in range(len(recent) - 1)):
            trend = "increasing"
        elif all(recent[i] >= recent[i + 1] for i in range(len(recent) - 1)):
            trend = "decreasing"
        else:
            trend = "mixed"
    else:
        trend = "mixed"

    return {
        "volume_ratio": vol_ratio,
        "volume_trend": trend,
        "current_volume": current_vol,
        "avg_volume": round(avg_vol, 0),
        "interpretation": _interpret_volume_ratio(vol_ratio),
    }


# ---------------------------------------------------------------------------
# Interpretation helpers (Chinese labels — used directly by the AI)
# ---------------------------------------------------------------------------

def _interpret_volume_ratio(ratio: Optional[float]) -> str:
    if ratio is None:
        return "无数据"
    if ratio > 3.0:
        return "极度放量，警惕异动"
    if ratio > 2.0:
        return "明显放量，关注突破方向"
    if ratio > 1.5:
        return "温和放量"
    if ratio > 0.8:
        return "成交正常"
    if ratio > 0.5:
        return "缩量，观望情绪浓"
    return "极度缩量，市场冷清"


def _interpret_rsi(rsi_val: Optional[float]) -> str:
    if rsi_val is None:
        return "数据不足"
    if rsi_val >= 80:
        return "严重超买，回调风险极高"
    if rsi_val >= 70:
        return "超买区域，注意回调风险"
    if rsi_val >= 60:
        return "偏强势"
    if rsi_val >= 40:
        return "中性区域"
    if rsi_val >= 30:
        return "偏弱势"
    if rsi_val >= 20:
        return "超卖区域，关注反弹机会"
    return "严重超卖，反弹概率大"


def _interpret_macd(
    macd_val: Optional[float],
    signal_val: Optional[float],
    hist: Optional[float],
    prev_hist: Optional[float],
) -> str:
    if macd_val is None or signal_val is None:
        return "数据不足"

    signals = []
    if hist is not None and prev_hist is not None:
        if prev_hist < 0 and hist > 0:
            signals.append("MACD金叉，买入信号")
        elif prev_hist > 0 and hist < 0:
            signals.append("MACD死叉，卖出信号")

    if macd_val > 0 and signal_val > 0:
        signals.append("MACD在零轴之上，多头市场")
    elif macd_val < 0 and signal_val < 0:
        signals.append("MACD在零轴之下，空头市场")

    if hist is not None:
        if hist > 0:
            signals.append("柱状图为正，动能偏多")
        else:
            signals.append("柱状图为负，动能偏空")

    return "; ".join(signals) if signals else "中性"


def _interpret_bollinger(
    price: Optional[float],
    upper: Optional[float],
    middle: Optional[float],
    lower: Optional[float],
    bandwidth: Optional[float],
) -> str:
    if any(v is None for v in [price, upper, middle, lower]):
        return "数据不足"

    signals = []
    if price >= upper:
        signals.append("价格触及上轨，可能面临压力")
    elif price <= lower:
        signals.append("价格触及下轨，可能获得支撑")
    elif price > middle:
        signals.append("价格在中轨之上，偏强势")
    else:
        signals.append("价格在中轨之下，偏弱势")

    if bandwidth is not None:
        if bandwidth < 5:
            signals.append("带宽极窄，变盘在即")
        elif bandwidth > 20:
            signals.append("带宽很宽，波动剧烈")

    return "; ".join(signals)


def _interpret_kdj(
    k: Optional[float], d: Optional[float], j: Optional[float]
) -> str:
    if any(v is None for v in [k, d, j]):
        return "数据不足"

    signals = []
    if k > d and j > k:
        signals.append("KDJ多头排列")
    elif k < d and j < k:
        signals.append("KDJ空头排列")

    if j > 100:
        signals.append("J值超买，注意回调")
    elif j < 0:
        signals.append("J值超卖，关注反弹")

    if k > 80 and d > 80:
        signals.append("KD均在高位，超买区域")
    elif k < 20 and d < 20:
        signals.append("KD均在低位，超卖区域")

    return "; ".join(signals) if signals else "中性"


def _compute_sentiment_score(
    rsi_val: Optional[float],
    hist: Optional[float],
    price: Optional[float],
    ma5: Optional[float],
    ma10: Optional[float],
    ma20: Optional[float],
    k: Optional[float],
    d: Optional[float],
    bb_upper: Optional[float],
    bb_lower: Optional[float],
) -> float:
    """Composite sentiment score from -100 (extreme bearish) to +100 (extreme bullish)."""
    score = 0.0
    count = 0

    if rsi_val is not None:
        score += (rsi_val - 50) * 0.6
        count += 1

    if hist is not None:
        score += max(-20, min(20, hist * 100))
        count += 1

    if all(v is not None for v in [ma5, ma10, ma20]):
        if ma5 > ma10 > ma20:
            score += 25
        elif ma5 < ma10 < ma20:
            score -= 25
        elif ma5 > ma10:
            score += 10
        else:
            score -= 10
        count += 1

    if all(v is not None for v in [bb_upper, bb_lower, price]):
        bb_range = bb_upper - bb_lower
        if bb_range > 0:
            bb_position = (price - bb_lower) / bb_range
            score += (bb_position - 0.5) * 20
            count += 1

    if k is not None and d is not None:
        diff = k - d
        score += max(-15, min(15, diff * 0.5))
        count += 1

    return round(max(-100, min(100, score)), 1) if count > 0 else 0.0


def _interpret_sentiment(score: float) -> str:
    if score >= 60:
        return "强烈看多"
    if score >= 30:
        return "偏多"
    if score >= 10:
        return "略偏多"
    if score >= -10:
        return "中性"
    if score >= -30:
        return "略偏空"
    if score >= -60:
        return "偏空"
    return "强烈看空"


# ---------------------------------------------------------------------------
# Main entry point: Compute comprehensive summary
# ---------------------------------------------------------------------------

def compute_technical_summary(kline_data: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute a comprehensive technical analysis summary from K-line data.

    Args:
        kline_data: List of dicts with keys: open, high, low, close, volume, time_key
                    (field names matching Futu API output).

    Returns:
        Structured analysis summary with all indicators, signals, and a
        composite sentiment score.
    """
    if not kline_data or len(kline_data) < 30:
        return {"error": "Insufficient data (need at least 30 periods)"}

    closes = [float(d["close"]) for d in kline_data]
    highs = [float(d["high"]) for d in kline_data]
    lows = [float(d["low"]) for d in kline_data]
    volumes = [float(d["volume"]) for d in kline_data]

    latest = kline_data[-1]
    prev = kline_data[-2]

    price_change = round(closes[-1] - closes[-2], 4)
    price_change_pct = (
        round(price_change / closes[-2] * 100, 2) if closes[-2] != 0 else 0
    )

    # --- Moving averages ---
    ma5_vals = sma(closes, 5)
    ma10_vals = sma(closes, 10)
    ma20_vals = sma(closes, 20)
    ma60_vals = sma(closes, 60) if len(closes) >= 60 else [None] * len(closes)

    cur_ma5 = ma5_vals[-1]
    cur_ma10 = ma10_vals[-1]
    cur_ma20 = ma20_vals[-1]
    cur_ma60 = ma60_vals[-1]

    ma_signals = []
    if cur_ma5 is not None and cur_ma10 is not None:
        if cur_ma5 > cur_ma10:
            ma_signals.append("MA5 > MA10，短期看多")
        else:
            ma_signals.append("MA5 < MA10，短期看空")
    if cur_ma10 is not None and cur_ma20 is not None:
        if cur_ma10 > cur_ma20:
            ma_signals.append("MA10 > MA20，中期趋势向上")
        else:
            ma_signals.append("MA10 < MA20，中期趋势向下")
    if cur_ma20 is not None and cur_ma60 is not None:
        if cur_ma20 > cur_ma60:
            ma_signals.append("MA20 > MA60，长期趋势向上")
        else:
            ma_signals.append("MA20 < MA60，长期趋势向下")

    price_vs_ma = []
    cp = closes[-1]
    if cur_ma5 is not None:
        price_vs_ma.append(f"{'>' if cp > cur_ma5 else '<'} MA5({cur_ma5})")
    if cur_ma20 is not None:
        price_vs_ma.append(f"{'>' if cp > cur_ma20 else '<'} MA20({cur_ma20})")
    if cur_ma60 is not None:
        price_vs_ma.append(f"{'>' if cp > cur_ma60 else '<'} MA60({cur_ma60})")

    # --- RSI ---
    rsi_vals = rsi(closes, 14)
    cur_rsi = rsi_vals[-1]

    # --- MACD ---
    macd_result = macd(closes)
    cur_macd = macd_result["macd_line"][-1]
    cur_signal = macd_result["signal_line"][-1]
    cur_hist = macd_result["histogram"][-1]
    prev_hist = (
        macd_result["histogram"][-2] if len(macd_result["histogram"]) > 1 else None
    )

    # --- Bollinger Bands ---
    bb = bollinger_bands(closes)
    cur_bb_upper = bb["upper"][-1]
    cur_bb_middle = bb["middle"][-1]
    cur_bb_lower = bb["lower"][-1]
    cur_bb_bw = bb["bandwidth"][-1]

    # --- KDJ ---
    kdj_result = kdj(highs, lows, closes)
    cur_k = kdj_result["K"][-1]
    cur_d = kdj_result["D"][-1]
    cur_j = kdj_result["J"][-1]

    # --- Volume ---
    vol = volume_analysis(volumes)

    # --- Support / Resistance (from previous day) ---
    sr = pivot_support_resistance(
        float(prev["high"]), float(prev["low"]), float(prev["close"])
    )

    # --- Sentiment ---
    sentiment_score = _compute_sentiment_score(
        cur_rsi, cur_hist, cp, cur_ma5, cur_ma10, cur_ma20, cur_k, cur_d,
        cur_bb_upper, cur_bb_lower,
    )

    return {
        "price": {
            "current": cp,
            "change": price_change,
            "change_pct": price_change_pct,
            "open": float(latest["open"]),
            "high": float(latest["high"]),
            "low": float(latest["low"]),
            "volume": float(latest["volume"]),
        },
        "moving_averages": {
            "MA5": cur_ma5,
            "MA10": cur_ma10,
            "MA20": cur_ma20,
            "MA60": cur_ma60,
            "signals": ma_signals,
            "price_position": price_vs_ma,
        },
        "rsi": {
            "value": cur_rsi,
            "signal": _interpret_rsi(cur_rsi),
        },
        "macd": {
            "macd_line": cur_macd,
            "signal_line": cur_signal,
            "histogram": cur_hist,
            "signal": _interpret_macd(cur_macd, cur_signal, cur_hist, prev_hist),
        },
        "bollinger_bands": {
            "upper": cur_bb_upper,
            "middle": cur_bb_middle,
            "lower": cur_bb_lower,
            "bandwidth": cur_bb_bw,
            "signal": _interpret_bollinger(cp, cur_bb_upper, cur_bb_middle, cur_bb_lower, cur_bb_bw),
        },
        "kdj": {
            "K": cur_k,
            "D": cur_d,
            "J": cur_j,
            "signal": _interpret_kdj(cur_k, cur_d, cur_j),
        },
        "volume": vol,
        "support_resistance": sr,
        "sentiment": {
            "score": sentiment_score,
            "interpretation": _interpret_sentiment(sentiment_score),
        },
    }
