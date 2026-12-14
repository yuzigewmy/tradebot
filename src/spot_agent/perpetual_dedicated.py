"""Dedicated per-coin strategies evaluated on closed candles."""

from dataclasses import asdict, dataclass
from decimal import Decimal
import hashlib
import json

import numpy as np
import talib

from .contracts import TIMEFRAMES
from .perpetual_history import MINUTE, SECOND
from .perpetual_macro import M5_BRACKETS, M5_BREAKEVEN_R, M5_COOLDOWN_MINUTES, bounded_stop_anchor, supertrend_bands
from .perpetual_paper import FEE_RATE, SLIPPAGE, PaperAccount, d
from .perpetual_regime import Brackets, indicators, rolling, shift
from .perpetual_regime_terms import CAPITAL, CLOCK_SKEW_MS, ENTRY_ISSUES, FIXED_ENTRY_WINDOW, FixedSignalPolicy, adverse_tick

BTC_SQUEEZE_DON14 = "btc_squeeze_don14"   # D3 BTC: 4H TTM Squeeze + 1D Donchian(14)
BTC_DAILY_DON20 = "btc_daily_don20"       # D6 BTC: 1D Donchian(20) Turtle CTA
ETH_WIDE_ST_DON14 = "eth_wide_st_don14"   # D3/D6 ETH: 4H Wide Supertrend(14,3.8) + 1D Donchian(14)
SOL_DAILY_ST30 = "sol_daily_st30"         # SOL: daily Supertrend and daily/4H RSI recoveries
SOL_RSI_ENGINE = "sol_1d_rsi_recovery"
SOL_RSI_LONG, SOL_RSI_SHORT = 45, 55
SOL_RSI_LOOKBACK = 60
SOL_H4_ENGINE = "sol_4h_rsi_recovery"
SOL_H4_LONG, SOL_H4_SHORT = 30, 70
SOL_H4_LOW_VOLUME_ENGINE = "sol_4h_low_volume_rsi"
SOL_H4_LOW_VOLUME_PERIOD = 21
SOL_H4_LOW_VOLUME_LONG, SOL_H4_LOW_VOLUME_SHORT = 37.5, 62.5
DOGE_DON10_RSI = "doge_don10_rsi"
DOGE_DON_ENGINE = "doge_1d_don10"
DOGE_RSI_ENGINE = "doge_1d_rsi_recovery"
DOGE_H4_ENGINE = "doge_4h_rsi_momentum"
DOGE_CHANNEL, DOGE_MAX_ADX = 10, 25
RSI_QUIET_DAYS = 60
DOGE_RSI_LONG, DOGE_RSI_SHORT = 45, 55
DOGE_H4_LONG, DOGE_H4_SHORT = 55, 45
ADA_DAILY_SWEEP = "ada_daily_sweep"
ADA_SWEEP_ENGINE = "ada_1d_sweep"
ADA_CHANNEL, ADA_MAX_ADX = 10, 30
ADA_H4_ENGINE = "ada_4h_rsi_recovery"
ADA_H4_LONG, ADA_H4_SHORT, ADA_H4_MIN_ADX = 35, 65, 25
XRP_DAILY_BB = "xrp_daily_bb"
XRP_BB_ENGINE = "xrp_1d_bb_reentry"
XRP_H4_ENGINE = "xrp_4h_rsi_recovery"
XRP_H4_LONG, XRP_H4_SHORT = 45, 55
XRP_BB_PERIOD, XRP_BB_DEVIATIONS, XRP_MAX_ADX = 20, 1.5, 25

DEDICATED_VERSION = "perpetual-dedicated/v1"

SQ4H_BRACKETS = Brackets(2.2, 8.0, 168 * 60, 2.8)
SQ4H_BREAKEVEN_R = 1.5
SQ4H_COOLDOWN_MINUTES = 12 * 60

DON20_BRACKETS = Brackets(2.2, 12.0, 960 * 60, 2.8)
DON20_BREAKEVEN_R = 1.5
DON20_COOLDOWN_MINUTES = 48 * 60

ST14_BRACKETS = Brackets(3.2, 9.0, 336 * 60, 3.5)
ST14_BREAKEVEN_R = 1.6
ST14_COOLDOWN_MINUTES = 16 * 60

# Keep the original shared terms in BTC and ETH policy IDs.
ST1D30_BRACKETS = Brackets(2.5, 12.0, 960 * 60, 2.8)
ST1D30_BREAKEVEN_R = 1.5
ST1D30_COOLDOWN_MINUTES = 24 * 60

SOL_ST_BRACKETS = Brackets(1.0, 12.0, 35 * 24 * 60, 2.8)
SOL_RSI_BRACKETS = Brackets(1.0, 12.0, 35 * 24 * 60, 2.0)
SOL_RSI_BREAKEVEN_R = 1.0
SOL_H4_BRACKETS = Brackets(1.5, 8.0, 5 * 24 * 60, 2.5)
SOL_H4_BREAKEVEN_R = 1.5
SOL_H4_COOLDOWN_MINUTES = 12 * 60

DOGE_DON_BRACKETS = Brackets(1.5, 10.0, 21 * 24 * 60, 3.0)
DOGE_RSI_BRACKETS = Brackets(1.0, 12.0, 35 * 24 * 60, 2.8)
DOGE_H4_BRACKETS = Brackets(1.5, 8.0, 5 * 24 * 60, 2.5)
DOGE_BREAKEVEN_R = 1.5
DOGE_DAILY_COOLDOWN, DOGE_H4_COOLDOWN = 24 * 60, 12 * 60

ADA_SWEEP_BRACKETS = Brackets(0.75, 12.0, 35 * 24 * 60, 2.8)
XRP_BB_BRACKETS = Brackets(1.0, 12.0, 35 * 24 * 60, 2.0)
REVERSAL_BREAKEVEN_R = 1.5
REVERSAL_COOLDOWN = 24 * 60
REVERSAL_H4_BRACKETS = Brackets(1.5, 10.0, 10 * 24 * 60, 3.5)
REVERSAL_H4_COOLDOWN = 12 * 60


@dataclass(frozen=True)
class DedicatedProfile:
    strategy: str
    instrument: str
    label: str
    detail: str
    leverage: Decimal
    risk_percent: Decimal
    max_notional_multiple: Decimal
    max_stop_pct: float
    min_stop_pct: float = 0.005


DEDICATED_PROFILES = {
    BTC_SQUEEZE_DON14: DedicatedProfile(
        BTC_SQUEEZE_DON14, "BTC-USDT-SWAP", "BTC 专属 D3 · 4H挤压突破 + 1D唐奇安14",
        "BTC 专属 D3：4H TTM Squeeze 波动率压缩释放 + 1D Donchian(14) CTA，单笔风险 9% × 15 倍逐仓（名义上限 10 倍，止损上限 5.0%）",
        Decimal("15"), Decimal("9"), Decimal("10"), 0.050,
    ),
    BTC_DAILY_DON20: DedicatedProfile(
        BTC_DAILY_DON20, "BTC-USDT-SWAP", "BTC 专属 D6 · 1D唐奇安20 慢速海龟",
        "BTC 专属 D6：1D Donchian(20) + 1D EMA50 慢速海龟 CTA，单笔风险 9% × 12 倍逐仓（名义上限 8 倍，止损上限 6.5%）",
        Decimal("12"), Decimal("9"), Decimal("8"), 0.065,
    ),
    ETH_WIDE_ST_DON14: DedicatedProfile(
        ETH_WIDE_ST_DON14, "ETH-USDT-SWAP", "ETH 专属 D3/D6 · 4H宽超趋势 + 1D唐奇安14",
        "ETH 专属 D3/D6：4H Supertrend(14,3.8)+1D EMA50 与 1D Donchian(14) CTA，单笔风险 9% × 15 倍逐仓（名义上限 10 倍，止损上限 5.0%）",
        Decimal("15"), Decimal("9"), Decimal("10"), 0.050,
    ),
    SOL_DAILY_ST30: DedicatedProfile(
        SOL_DAILY_ST30, "SOL-USDT-SWAP", "SOL 日线超趋势 + 日线与 4H RSI 回穿",
        "日线 Supertrend(10,3.0) 翻转优先，低波动时日线 RSI(14) 上穿 45 做多、下穿 55 做空。"
        "日线收盘高于 EMA50 时，4H RSI(14) 上穿 30 做多，低于 EMA50 时下穿 70 做空。"
        "4H 成交量低于前 20 根均量时，也接受同方向 RSI(21) 上穿 37.5 或下穿 62.5。"
        "单笔风险上限 9%，10 倍逐仓，名义仓位上限为钱包余额的 1 倍，止损上限 8.5%。",
        Decimal("10"), Decimal("9"), Decimal("1"), 0.085,
    ),
    DOGE_DON10_RSI: DedicatedProfile(
        DOGE_DON10_RSI, "DOGE-USDT-SWAP", "DOGE 日线区间突破与 RSI 回穿 + 4H 动量",
        "日线 ADX(14) 不超过 25 时优先做 10 日唐奇安突破，其次是低波动日线 RSI(14) 回穿 45/55。"
        "日线低波动时，4H RSI(14) 上穿 55 做多、下穿 45 做空。"
        "单笔风险上限 3%，15 倍逐仓，名义仓位上限为钱包余额的 1 倍，止损上限 5%。",
        Decimal("15"), Decimal("3"), Decimal("1"), 0.050,
    ),
    ADA_DAILY_SWEEP: DedicatedProfile(
        ADA_DAILY_SWEEP, "ADA-USDT-SWAP", "ADA 日线 10 日假突破反转 + 4H RSI 回穿",
        "日线 ADX(14) 不超过 30，跌破前 10 日低点后收回并收阳做多，突破前 10 日高点后回落并收阴做空。"
        "日线 ADX(14) 大于 25 时，4H RSI(14) 上穿 35 做多、下穿 65 做空。"
        "单笔风险上限 3%，15 倍逐仓，名义仓位上限为钱包余额的 1 倍，止损上限 5%。",
        Decimal("15"), Decimal("3"), Decimal("1"), 0.050,
    ),
    XRP_DAILY_BB: DedicatedProfile(
        XRP_DAILY_BB, "XRP-USDT-SWAP", "XRP 日线布林带回归 + 4H RSI 回穿",
        "日线 ADX(14) 不超过 25，收盘价从布林带(20,1.5) 下轨下方回穿下轨做多，从上轨上方回穿上轨做空。"
        "日线低波动时，4H RSI(14) 上穿 45 做多、下穿 55 做空。"
        "单笔风险上限 3%，15 倍逐仓，名义仓位上限为钱包余额的 1 倍，止损上限 5%。",
        Decimal("15"), Decimal("3"), Decimal("1"), 0.050,
    ),
}
DEDICATED_STRATEGIES = tuple(DEDICATED_PROFILES)


def _policy_id(profile):
    terms = {
        "version": DEDICATED_VERSION, "strategy": profile.strategy, "instrument": profile.instrument,
        "leverage": str(profile.leverage), "risk_percent": str(profile.risk_percent),
        "max_notional_multiple": str(profile.max_notional_multiple),
        "stop_range": [profile.min_stop_pct, profile.max_stop_pct],
        "sq4h": asdict(SQ4H_BRACKETS), "don20": asdict(DON20_BRACKETS),
        "st14": asdict(ST14_BRACKETS), "st1d30": asdict(ST1D30_BRACKETS), "don14": asdict(M5_BRACKETS),
        "entry_window": FIXED_ENTRY_WINDOW,
    }
    if profile.strategy == SOL_DAILY_ST30:
        terms["st1d30"] = asdict(SOL_ST_BRACKETS)
        terms[SOL_RSI_ENGINE] = [SOL_RSI_LONG, SOL_RSI_SHORT, SOL_RSI_LOOKBACK,
                                 asdict(SOL_RSI_BRACKETS), SOL_RSI_BREAKEVEN_R]
        terms[SOL_H4_ENGINE] = [SOL_H4_LONG, SOL_H4_SHORT, "1d_ema50", asdict(SOL_H4_BRACKETS),
                                SOL_H4_BREAKEVEN_R, SOL_H4_COOLDOWN_MINUTES]
        terms[SOL_H4_LOW_VOLUME_ENGINE] = [SOL_H4_LOW_VOLUME_PERIOD, SOL_H4_LOW_VOLUME_LONG,
                                           SOL_H4_LOW_VOLUME_SHORT, "below_prior_20_bar_mean"]
    if profile.strategy == DOGE_DON10_RSI:
        terms[DOGE_DON_ENGINE] = [DOGE_CHANNEL, DOGE_MAX_ADX, asdict(DOGE_DON_BRACKETS)]
        terms[DOGE_RSI_ENGINE] = [RSI_QUIET_DAYS, DOGE_RSI_LONG, DOGE_RSI_SHORT, asdict(DOGE_RSI_BRACKETS)]
        terms[DOGE_H4_ENGINE] = [14, DOGE_H4_LONG, DOGE_H4_SHORT, RSI_QUIET_DAYS, asdict(DOGE_H4_BRACKETS)]
        terms["doge_exits"] = [DOGE_BREAKEVEN_R, DOGE_DAILY_COOLDOWN, DOGE_H4_COOLDOWN]
    if profile.strategy in (ADA_DAILY_SWEEP, XRP_DAILY_BB):
        terms["reversal_h4"] = [14, asdict(REVERSAL_H4_BRACKETS), REVERSAL_H4_COOLDOWN]
    if profile.strategy == ADA_DAILY_SWEEP:
        terms[ADA_H4_ENGINE] = [ADA_H4_LONG, ADA_H4_SHORT, ADA_H4_MIN_ADX]
        terms[ADA_SWEEP_ENGINE] = [ADA_CHANNEL, ADA_MAX_ADX, asdict(ADA_SWEEP_BRACKETS),
                                   REVERSAL_BREAKEVEN_R, REVERSAL_COOLDOWN]
    if profile.strategy == XRP_DAILY_BB:
        terms[XRP_H4_ENGINE] = [XRP_H4_LONG, XRP_H4_SHORT, RSI_QUIET_DAYS]
        terms[XRP_BB_ENGINE] = [XRP_BB_PERIOD, XRP_BB_DEVIATIONS, XRP_MAX_ADX, asdict(XRP_BB_BRACKETS),
                               REVERSAL_BREAKEVEN_R, REVERSAL_COOLDOWN]
    return hashlib.sha256(json.dumps(terms, sort_keys=True).encode()).hexdigest()[:12]


DEDICATED_POLICIES = {
    key: FixedSignalPolicy(key, profile.instrument, DEDICATED_VERSION, _policy_id(profile), M5_BRACKETS)
    for key, profile in DEDICATED_PROFILES.items()
}


def _stop_anchor(value, fallback, side="mixed"):
    return bounded_stop_anchor(value, fallback, side)


def _frame(rows, timeframe):
    bars = np.asarray(rows, dtype=float).copy()
    bars[:, 0] += TIMEFRAMES[timeframe]
    return indicators(bars)


def _eval_daily_donchian(d1, period, h4_closed):
    d1_closed = int(d1["times"][-1])
    d_idx = int(np.searchsorted(d1["times"], h4_closed, side="right") - 1)
    d_valid = d_idx >= 0 and np.isfinite(d1["slow"][d_idx]) and np.isfinite(d1["close"][d_idx])
    d_dir = (1 if float(d1["close"][d_idx]) > float(d1["slow"][d_idx]) else -1) if d_valid else 0

    hi_n = rolling(shift(d1["high"]), period, "max")
    lo_n = rolling(shift(d1["low"]), period, "min")
    c_cur, c_prev = float(d1["close"][-1]), float(d1["close"][-2])
    hi_cur, hi_prev = float(hi_n[-1]), float(hi_n[-2])
    lo_cur, lo_prev = float(lo_n[-1]), float(lo_n[-2])
    d1_atr = float(d1["atr"][-1])
    atr_ok = np.isfinite(d1_atr) and d1_atr > 0
    on_daily_close = h4_closed == d1_closed

    if d_dir == 1 and np.isfinite(hi_cur) and np.isfinite(hi_prev):
        cross = c_prev <= hi_prev and c_cur > hi_cur
    elif d_dir == -1 and np.isfinite(lo_cur) and np.isfinite(lo_prev):
        cross = c_prev >= lo_prev and c_cur < lo_cur
    else:
        cross = False
    valid = d_valid and on_daily_close and cross and atr_ok
    return {
        "d_valid": d_valid, "d_dir": d_dir, "d1_closed": d1_closed, "d1_atr": d1_atr,
        "c_cur": c_cur, "hi_cur": hi_cur, "lo_cur": lo_cur, "cross": cross, "valid": valid,
    }


def _rsi_recovery(rsi, lower, upper):
    if rsi[-2] <= lower < rsi[-1]:
        return "long"
    if rsi[-2] >= upper > rsi[-1]:
        return "short"
    return "mixed"


def _quiet_day(d1):
    relative_atr = d1["atr"] / d1["close"]
    return bool(relative_atr[-1] < np.median(relative_atr[-RSI_QUIET_DAYS - 1:-1]))


def _doge_setup(d1, h4):
    daily_at, h4_at = int(d1["times"][-1]), int(h4["times"][-1])
    daily_ready = daily_at == h4_at and d1["atr"][-1] > 0
    close, prev = d1["close"][-1], d1["close"][-2]
    high, low = d1["high"], d1["low"]
    upper, lower = max(high[-DOGE_CHANNEL - 1:-1]), min(low[-DOGE_CHANNEL - 1:-1])
    breakout = "mixed"
    if close > upper and prev <= max(high[-DOGE_CHANNEL - 2:-2]):
        breakout = "long"
    elif close < lower and prev >= min(low[-DOGE_CHANNEL - 2:-2]):
        breakout = "short"
    adx = float(d1["adx"][-1])
    use_don = daily_ready and adx <= DOGE_MAX_ADX and breakout != "mixed"
    quiet = _quiet_day(d1)
    daily_side = _rsi_recovery(d1["rsi"], DOGE_RSI_LONG, DOGE_RSI_SHORT)
    use_rsi = daily_ready and not use_don and quiet and daily_side != "mixed"
    rsi = h4["rsi"]
    h4_side = "mixed"
    if rsi[-2] < DOGE_H4_LONG <= rsi[-1]:
        h4_side = "long"
    elif rsi[-2] > DOGE_H4_SHORT >= rsi[-1]:
        h4_side = "short"
    use_daily = use_don or use_rsi
    use_h4 = not use_daily and quiet and h4["atr"][-1] > 0 and h4_side != "mixed"
    if use_don:
        engine, side, brackets = DOGE_DON_ENGINE, breakout, DOGE_DON_BRACKETS
    elif use_rsi:
        engine, side, brackets = DOGE_RSI_ENGINE, daily_side, DOGE_RSI_BRACKETS
    else:
        engine, side, brackets = DOGE_H4_ENGINE if use_h4 else None, h4_side, DOGE_H4_BRACKETS
    frame = d1 if use_daily else h4
    anchor = frame["low"][-1] if side == "long" else frame["high"][-1]
    return {
        "strategy": DOGE_DON10_RSI if engine else None, "engine": engine, "side": side,
        "timeframe": "1d" if use_daily else "4h", "closed_at": daily_at if use_daily else h4_at,
        "close": float(frame["close"][-1]), "atr": float(frame["atr"][-1]),
        "stop_anchor": _stop_anchor(anchor, float(frame["close"][-1]), side),
        "breakeven_r": DOGE_BREAKEVEN_R, "trailing_atr": brackets.trailing_atr,
        "target_r": brackets.target_r, "stop_atr": brackets.stop_atr, "hold_minutes": brackets.hold,
        "cooldown_minutes": DOGE_DAILY_COOLDOWN if use_daily else DOGE_H4_COOLDOWN,
        "engines": [
            {"engine": DOGE_DON_ENGINE, "label": "1D 唐奇安 10 突破", "timeframe": "1d", "side": breakout,
             "closed_at": daily_at, "adx": adx, "don_low": float(lower), "don_high": float(upper),
             "active": bool(use_don)},
            {"engine": DOGE_RSI_ENGINE, "label": "1D 低波动 RSI 回穿", "timeframe": "1d", "side": daily_side,
             "closed_at": daily_at, "quiet": bool(quiet), "rsi": float(d1["rsi"][-1]), "active": bool(use_rsi)},
            {"engine": DOGE_H4_ENGINE, "label": "4H 低波动 RSI 动量", "timeframe": "4h", "side": h4_side,
             "closed_at": h4_at, "quiet": quiet, "rsi": float(rsi[-1]), "active": bool(use_h4)},
        ],
    }


def _daily_reversal_setup(d1, h4, strategy):
    daily_at = int(d1["times"][-1])
    high, low, close = d1["high"], d1["low"], d1["close"]
    adx, atr = float(d1["adx"][-1]), float(d1["atr"][-1])
    side = "mixed"
    if strategy == ADA_DAILY_SWEEP:
        engine, label, max_adx = ADA_SWEEP_ENGINE, "1D 10 日假突破反转", ADA_MAX_ADX
        brackets = ADA_SWEEP_BRACKETS
        h4_engine, h4_label = ADA_H4_ENGINE, "4H 强趋势 RSI 回穿"
        h4_side = _rsi_recovery(h4["rsi"], ADA_H4_LONG, ADA_H4_SHORT)
        h4_ready = adx > ADA_H4_MIN_ADX
        upper, lower = max(high[-ADA_CHANNEL - 1:-1]), min(low[-ADA_CHANNEL - 1:-1])
        if low[-1] < lower < close[-1] and close[-1] > d1["opening"][-1]:
            side = "long"
        elif high[-1] > upper > close[-1] and close[-1] < d1["opening"][-1]:
            side = "short"
    else:
        engine, label, max_adx = XRP_BB_ENGINE, "1D 布林带回归", XRP_MAX_ADX
        brackets = XRP_BB_BRACKETS
        h4_engine, h4_label = XRP_H4_ENGINE, "4H 低波动 RSI 回穿"
        h4_side = _rsi_recovery(h4["rsi"], XRP_H4_LONG, XRP_H4_SHORT)
        h4_ready = _quiet_day(d1)
        up, _, down = talib.BBANDS(close, XRP_BB_PERIOD, XRP_BB_DEVIATIONS, XRP_BB_DEVIATIONS)
        upper, lower = up[-1], down[-1]
        if close[-2] < down[-2] and lower <= close[-1] <= upper:
            side = "long"
        elif close[-2] > up[-2] and lower <= close[-1] <= upper:
            side = "short"
    h4_at = int(h4["times"][-1])
    use_daily = daily_at == h4_at and atr > 0 and adx <= max_adx and side != "mixed"
    use_h4 = not use_daily and h4_ready and h4["atr"][-1] > 0 and h4_side != "mixed"
    engines = [
        {"engine": engine, "label": label, "timeframe": "1d", "side": side, "closed_at": daily_at,
         "adx": adx, "max_adx": max_adx, "lower": float(lower), "upper": float(upper), "active": use_daily},
        {"engine": h4_engine, "label": h4_label, "timeframe": "4h", "side": h4_side, "closed_at": h4_at,
         "rsi": float(h4["rsi"][-1]), "ready": h4_ready, "active": bool(use_h4)},
    ]
    if use_h4:
        engine, side, brackets = h4_engine, h4_side, REVERSAL_H4_BRACKETS
    frame = h4 if use_h4 else d1
    anchor = frame["low"][-1] if side == "long" else frame["high"][-1]
    active = use_daily or use_h4
    return {
        "strategy": strategy if active else None, "engine": engine if active else None, "side": side,
        "timeframe": "4h" if use_h4 else "1d", "closed_at": h4_at if use_h4 else daily_at,
        "close": float(frame["close"][-1]), "atr": float(frame["atr"][-1]),
        "stop_anchor": _stop_anchor(anchor, float(frame["close"][-1]), side),
        "breakeven_r": REVERSAL_BREAKEVEN_R, "trailing_atr": brackets.trailing_atr,
        "target_r": brackets.target_r, "stop_atr": brackets.stop_atr, "hold_minutes": brackets.hold,
        "cooldown_minutes": REVERSAL_H4_COOLDOWN if use_h4 else REVERSAL_COOLDOWN,
        "engines": engines,
    }


def dedicated_setup(windows, strategy):
    """Evaluate a dedicated strategy on closed 4H/1D windows."""
    h4 = _frame(windows["4h"], "4h")
    d1 = _frame(windows["1d"], "1d")
    if strategy == DOGE_DON10_RSI:
        return _doge_setup(d1, h4)
    if strategy in (ADA_DAILY_SWEEP, XRP_DAILY_BB):
        return _daily_reversal_setup(d1, h4, strategy)
    h4_closed = int(h4["times"][-1])
    h4_atr = float(h4["atr"][-1])
    h4_atr_ok = np.isfinite(h4_atr) and h4_atr > 0
    h4_close = float(h4["close"][-1])

    if strategy == BTC_SQUEEZE_DON14:
        bb_up, _, bb_lo = talib.BBANDS(h4["close"], 20, 2.0, 2.0)
        kc_up = h4["ema"] + 1.5 * h4["atr"]
        kc_dn = h4["ema"] - 1.5 * h4["atr"]
        sq = (bb_up < kc_up) & (bb_lo > kc_dn)
        sq_prev3 = bool(np.any(sq[-4:-1]))
        sq_released = sq_prev3 and not bool(sq[-1])
        ema50 = float(h4["slow"][-1])
        sq_long = sq_released and np.isfinite(bb_up[-1]) and np.isfinite(ema50) and h4_close > float(bb_up[-1]) and h4_close > ema50
        sq_short = sq_released and np.isfinite(bb_lo[-1]) and np.isfinite(ema50) and h4_close < float(bb_lo[-1]) and h4_close < ema50
        sq_valid = (sq_long or sq_short) and h4_atr_ok
        sq_dir = 1 if sq_long else -1 if sq_short else (1 if np.isfinite(ema50) and h4_close > ema50 else -1 if np.isfinite(ema50) else 0)

        don = _eval_daily_donchian(d1, 14, h4_closed)
        chosen = "m7_4h_squeeze" if sq_valid else "m5_1d_donchian" if don["valid"] else None
        use_don = chosen == "m5_1d_donchian"
        side_dir = don["d_dir"] if use_don else (sq_dir if sq_valid else don["d_dir"] or sq_dir)
        side = "long" if side_dir == 1 else "short" if side_dir == -1 else "mixed"
        brackets = M5_BRACKETS if use_don else SQ4H_BRACKETS
        if use_don:
            raw_anchor = don["hi_cur"] if side == "long" else don["lo_cur"]
        else:
            raw_anchor = float(bb_up[-1]) if side == "long" else float(bb_lo[-1]) if side == "short" else h4_close
        stop_anchor = _stop_anchor(raw_anchor, don["c_cur"] if use_don else h4_close, side)
        return {
            "strategy": strategy if chosen else None, "engine": chosen, "side": side,
            "timeframe": "1d" if use_don else "4h",
            "closed_at": don["d1_closed"] if use_don else h4_closed,
            "close": don["c_cur"] if use_don else h4_close,
            "atr": don["d1_atr"] if use_don else h4_atr,
            "stop_anchor": stop_anchor,
            "breakeven_r": M5_BREAKEVEN_R if use_don else SQ4H_BREAKEVEN_R,
            "trailing_atr": brackets.trailing_atr, "target_r": brackets.target_r,
            "stop_atr": brackets.stop_atr, "hold_minutes": brackets.hold,
            "cooldown_minutes": M5_COOLDOWN_MINUTES if use_don else SQ4H_COOLDOWN_MINUTES,
            "engines": [
                {"engine": "m7_4h_squeeze", "label": "4H TTM压缩突破", "timeframe": "4h", "side": side,
                 "closed_at": h4_closed, "squeeze_now": bool(sq[-1]), "squeeze_released": sq_released, "active": bool(sq_valid)},
                {"engine": "m5_1d_donchian", "label": "1D 唐奇安14 CTA", "timeframe": "1d", "side": side,
                 "closed_at": don["d1_closed"], "trend_pass": bool(don["d_valid"] and don["d_dir"] != 0),
                 "breakout_pass": bool(don["cross"]),
                 "don_low": round(don["lo_cur"], 4) if np.isfinite(don["lo_cur"]) else None,
                 "don_high": round(don["hi_cur"], 4) if np.isfinite(don["hi_cur"]) else None,
                 "active": bool(don["valid"])},
            ],
        }

    if strategy == BTC_DAILY_DON20:
        don = _eval_daily_donchian(d1, 20, h4_closed)
        side = "long" if don["d_dir"] == 1 else "short" if don["d_dir"] == -1 else "mixed"
        chosen = "m2_1d_donchian20" if don["valid"] else None
        raw_anchor = don["hi_cur"] if side == "long" else don["lo_cur"] if side == "short" else don["c_cur"]
        stop_anchor = _stop_anchor(raw_anchor, don["c_cur"], side)
        return {
            "strategy": strategy if chosen else None, "engine": chosen, "side": side,
            "timeframe": "1d", "closed_at": don["d1_closed"], "close": don["c_cur"], "atr": don["d1_atr"],
            "stop_anchor": stop_anchor,
            "breakeven_r": DON20_BREAKEVEN_R, "trailing_atr": DON20_BRACKETS.trailing_atr,
            "target_r": DON20_BRACKETS.target_r, "stop_atr": DON20_BRACKETS.stop_atr,
            "hold_minutes": DON20_BRACKETS.hold, "cooldown_minutes": DON20_COOLDOWN_MINUTES,
            "engines": [
                {"engine": "m2_1d_donchian20", "label": "1D 唐奇安20 慢速海龟", "timeframe": "1d", "side": side,
                 "closed_at": don["d1_closed"], "trend_pass": bool(don["d_valid"] and don["d_dir"] != 0),
                 "breakout_pass": bool(don["cross"]),
                 "don_low": round(don["lo_cur"], 4) if np.isfinite(don["lo_cur"]) else None,
                 "don_high": round(don["hi_cur"], 4) if np.isfinite(don["hi_cur"]) else None,
                 "active": bool(don["valid"])},
            ],
        }

    if strategy == ETH_WIDE_ST_DON14:
        don = _eval_daily_donchian(d1, 14, h4_closed)
        d_dir = don["d_dir"]
        st_dir, st_lower, st_upper = supertrend_bands(h4["high"], h4["low"], h4["close"], period=14, mult=3.8)
        st_cur, st_prev = int(st_dir[-1]), int(st_dir[-2])
        st_flip = (d_dir == 1 and st_cur == 1 and st_prev != 1) or (d_dir == -1 and st_cur == -1 and st_prev != -1)
        st_valid = don["d_valid"] and st_flip and h4_atr_ok
        chosen = "m7_4h_st14_38" if st_valid else "m5_1d_donchian" if don["valid"] else None
        use_don = chosen == "m5_1d_donchian"
        side = "long" if d_dir == 1 else "short" if d_dir == -1 else "mixed"
        brackets = M5_BRACKETS if use_don else ST14_BRACKETS
        if use_don:
            raw_anchor = don["hi_cur"] if side == "long" else don["lo_cur"]
        else:
            raw_anchor = float(st_lower[-1]) if side == "long" else float(st_upper[-1]) if side == "short" else h4_close
        stop_anchor = _stop_anchor(raw_anchor, don["c_cur"] if use_don else h4_close, side)
        return {
            "strategy": strategy if chosen else None, "engine": chosen, "side": side,
            "timeframe": "1d" if use_don else "4h",
            "closed_at": don["d1_closed"] if use_don else h4_closed,
            "close": don["c_cur"] if use_don else h4_close,
            "atr": don["d1_atr"] if use_don else h4_atr,
            "stop_anchor": stop_anchor,
            "breakeven_r": M5_BREAKEVEN_R if use_don else ST14_BREAKEVEN_R,
            "trailing_atr": brackets.trailing_atr, "target_r": brackets.target_r,
            "stop_atr": brackets.stop_atr, "hold_minutes": brackets.hold,
            "cooldown_minutes": M5_COOLDOWN_MINUTES if use_don else ST14_COOLDOWN_MINUTES,
            "engines": [
                {"engine": "m7_4h_st14_38", "label": "4H 宽超趋势 ST(14,3.8)", "timeframe": "4h", "side": side,
                 "closed_at": h4_closed, "trend_pass": bool(don["d_valid"] and d_dir != 0),
                 "flip_pass": bool(st_flip), "st_dir": st_cur, "active": bool(st_valid)},
                {"engine": "m5_1d_donchian", "label": "1D 唐奇安14 CTA", "timeframe": "1d", "side": side,
                 "closed_at": don["d1_closed"], "trend_pass": bool(don["d_valid"] and d_dir != 0),
                 "breakout_pass": bool(don["cross"]),
                 "don_low": round(don["lo_cur"], 4) if np.isfinite(don["lo_cur"]) else None,
                 "don_high": round(don["hi_cur"], 4) if np.isfinite(don["hi_cur"]) else None,
                 "active": bool(don["valid"])},
            ],
        }

    if strategy == SOL_DAILY_ST30:
        d1_closed = int(d1["times"][-1])
        d1_atr = float(d1["atr"][-1])
        atr_ok = np.isfinite(d1_atr) and d1_atr > 0
        st_dir, st_lower, st_upper = supertrend_bands(d1["high"], d1["low"], d1["close"], period=10, mult=3.0)
        st_cur, st_prev = int(st_dir[-1]), int(st_dir[-2])
        on_daily_close = h4_closed == d1_closed
        flip = st_cur in (1, -1) and st_cur != st_prev
        valid = on_daily_close and flip and atr_ok
        st_side = "long" if st_cur == 1 else "short" if st_cur == -1 else "mixed"
        relative_atr = d1["atr"] / d1["close"]
        quiet = relative_atr[-1] < np.median(relative_atr[-SOL_RSI_LOOKBACK - 1:-1])
        rsi_side = _rsi_recovery(d1["rsi"], SOL_RSI_LONG, SOL_RSI_SHORT)
        recovery = on_daily_close and not flip and atr_ok and quiet and rsi_side != "mixed"
        d1_close = float(d1["close"][-1])
        trend_side = "long" if d1_close > d1["slow"][-1] else "short" if d1_close < d1["slow"][-1] else "mixed"
        h4_side = _rsi_recovery(h4["rsi"], SOL_H4_LONG, SOL_H4_SHORT)
        trend_pass = h4_side != "mixed" and h4_side == trend_side
        slow_rsi = talib.RSI(h4["close"], SOL_H4_LOW_VOLUME_PERIOD)
        slow_side = _rsi_recovery(slow_rsi, SOL_H4_LOW_VOLUME_LONG, SOL_H4_LOW_VOLUME_SHORT)
        low_volume = h4["volume_ratio"][-1] < 1
        slow_pass = slow_side != "mixed" and slow_side == trend_side
        h4_ready = not valid and not recovery and h4_atr_ok
        h4_recovery = h4_ready and trend_pass
        slow_recovery = h4_ready and not trend_pass and low_volume and slow_pass
        use_h4 = h4_recovery or slow_recovery
        if use_h4:
            chosen = SOL_H4_ENGINE if h4_recovery else SOL_H4_LOW_VOLUME_ENGINE
            side, brackets = trend_side, SOL_H4_BRACKETS
            breakeven, cooldown = SOL_H4_BREAKEVEN_R, SOL_H4_COOLDOWN_MINUTES
            raw_anchor = h4["low"][-1] if side == "long" else h4["high"][-1]
        elif recovery:
            chosen, side, brackets = SOL_RSI_ENGINE, rsi_side, SOL_RSI_BRACKETS
            breakeven, cooldown = SOL_RSI_BREAKEVEN_R, ST1D30_COOLDOWN_MINUTES
            raw_anchor = d1["low"][-1] if side == "long" else d1["high"][-1]
        else:
            chosen = "m4_1d_st30" if valid else None
            side, brackets = st_side, SOL_ST_BRACKETS
            breakeven, cooldown = ST1D30_BREAKEVEN_R, ST1D30_COOLDOWN_MINUTES
            raw_anchor = float(st_lower[-1]) if side == "long" else float(st_upper[-1]) if side == "short" else d1_close
        close = h4_close if use_h4 else d1_close
        return {
            "strategy": strategy if chosen else None, "engine": chosen, "side": side,
            "timeframe": "4h" if use_h4 else "1d", "closed_at": h4_closed if use_h4 else d1_closed,
            "close": close, "atr": h4_atr if use_h4 else d1_atr, "stop_anchor": _stop_anchor(raw_anchor, close, side),
            "breakeven_r": breakeven, "trailing_atr": brackets.trailing_atr,
            "target_r": brackets.target_r, "stop_atr": brackets.stop_atr,
            "hold_minutes": brackets.hold, "cooldown_minutes": cooldown,
            "engines": [
                {"engine": "m4_1d_st30", "label": "1D 宽超趋势 ST(10,3.0)", "timeframe": "1d", "side": st_side,
                 "closed_at": d1_closed, "trend_pass": st_cur != 0,
                 "flip_pass": bool(flip), "st_dir": st_cur, "active": bool(valid)},
                {"engine": SOL_RSI_ENGINE, "label": "1D 低波动 RSI 回穿", "timeframe": "1d", "side": rsi_side,
                 "closed_at": d1_closed, "quiet": bool(quiet), "rsi": float(d1["rsi"][-1]), "active": bool(recovery)},
                {"engine": SOL_H4_ENGINE, "label": "4H 顺势 RSI 回穿", "timeframe": "4h", "side": h4_side,
                 "closed_at": h4_closed, "trend_pass": bool(trend_pass), "rsi": float(h4["rsi"][-1]),
                 "active": bool(h4_recovery)},
                {"engine": SOL_H4_LOW_VOLUME_ENGINE, "label": "4H 缩量 RSI 回穿", "timeframe": "4h", "side": slow_side,
                 "closed_at": h4_closed, "trend_pass": bool(slow_pass), "rsi": float(slow_rsi[-1]),
                 "low_volume": bool(low_volume), "active": bool(slow_recovery)},
            ],
        }

    raise ValueError(f"未知专属策略：{strategy}")


def dedicated_signal_candidate(instrument, strategy, setup, market_quote, rules, now, *, binance=False):
    profile = DEDICATED_PROFILES[strategy]
    policy = DEDICATED_POLICIES[strategy]
    closed_at = setup["closed_at"]
    entry_at = closed_at + MINUTE
    expires_at = entry_at + FIXED_ENTRY_WINDOW
    if (now < entry_at
            or not entry_at <= market_quote["ticker_at"] <= now + CLOCK_SKEW_MS
            or market_quote["ticker_at"] >= expires_at
            or (now + SECOND - 1) // SECOND * SECOND >= expires_at):
        return None, "未取得入场时间窗内的新盘口"

    side = setup["side"]
    sign = 1 if side == "long" else -1
    entry_side = "ask" if sign == 1 else "bid"
    entry = adverse_tick(market_quote[entry_side], sign, rules.tick, SLIPPAGE)

    stop_dist = min(profile.max_stop_pct * float(entry), max(profile.min_stop_pct * float(entry), setup["stop_atr"] * setup["atr"]))
    target_dist = d(stop_dist) * d(setup["target_r"])
    if sign == -1:
        target_dist = min(target_dist, entry * d("0.70"))
    stop = adverse_tick(entry - sign * d(stop_dist), -sign, rules.tick, 0)
    target = adverse_tick(entry + sign * target_dist, sign, rules.tick, 0)
    stop_fill = adverse_tick(stop, -sign, rules.tick, SLIPPAGE)
    target_fill = adverse_tick(target, -sign, rules.tick, SLIPPAGE)
    risk = sign * (entry - stop_fill) + (entry + stop_fill) * FEE_RATE
    reward = sign * (target_fill - entry) - (entry + target_fill) * FEE_RATE
    if stop <= 0 or target <= 0 or risk <= 0 or reward <= 0:
        return None, "计算得到的止盈止损价位无效"
    exit_at = entry_at + setup["hold_minutes"] * MINUTE

    candidate = {
        "side": side, "strategy": strategy, "engine": setup["engine"], "closed_at": closed_at,
        "entry_at": entry_at, "expires_at": expires_at, "exit_at": exit_at,
        "entry": float(entry), "stop_loss": float(stop), "take_profit": float(target),
        "atr": float(setup["atr"]), "breakeven_r": float(setup["breakeven_r"]),
        "trailing_atr": float(setup["trailing_atr"]),
        "risk_per_unit": float(risk), "net_reward_risk": round(float(reward / risk), 4),
        "funding_cost_rate": 0.0, "policy_id": policy.policy_id, "policy_version": DEDICATED_VERSION,
        "entry_reference": f"best_{entry_side}", "exit_reference": "last_trade",
        "risk_percent": float(profile.risk_percent), "leverage": int(profile.leverage),
        "max_notional_multiple": float(profile.max_notional_multiple),
        "cooldown_minutes": setup["cooldown_minutes"],
    }
    if binance:
        if not min(stop, target) < d(market_quote["last"]) < max(stop, target):
            return None, "币安最新成交价已越过退出价位"
        return candidate, None

    account = PaperAccount({instrument: rules}, cash=CAPITAL, leverage=profile.leverage,
                           risk=profile.risk_percent / Decimal("100"),
                           max_notional_multiple=profile.max_notional_multiple)
    state = account.enter(instrument, candidate, market_quote | {entry_side: entry}, now)
    if state != "entered":
        return None, ENTRY_ISSUES[state]
    position = account.positions[instrument]
    return candidate | {"contracts": float(position.contracts)}, None
