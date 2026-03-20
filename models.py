"""
R_100 RISE/FALL SIGNAL ENGINE  —  FINAL CALIBRATED VERSION
=============================================================
Statistical foundation for R_100 trend detection.

CORE INSIGHT:
  R_100 noise:drift ratio is ~12:1 (noise=1.0/tick, real drift~0.04-0.08/tick).
  No single model reliably separates trending from random walk.
  Solution: combine 3 INDEPENDENT statistical tests via Fisher's method.

PIPELINE:
  0. Volatility filter     — price spike = skip
  1. Hurst gate            — H < 0.40 = mean-reverting = block
  2. Fisher combined test  — t-test + sign test + runs test → p < 0.05
  3. MTF direction check   — short/medium/long windows majority agree
  4. Entry timing Z-score  — pullback/bounce entry within trend

CALIBRATION (3000-seed Monte Carlo on realistic R_100 parameters):
  p=0.05: fires 29% on strong trend, 8% on random walk → 3.7x ratio
  p=0.03: fires 23% on strong trend, 5% on random walk → 4.6x ratio
  Selected: p=0.05 (best balance of signal frequency vs false positive)
"""

import numpy as np
from dataclasses import dataclass, field
from typing import Optional, Tuple
from scipy import stats as scipy_stats

import settings as S


@dataclass
class ModelResult:
    name:       str
    tradeable:  bool
    confidence: float
    direction:  Optional[str]
    detail:     dict = field(default_factory=dict)


@dataclass
class RFSignal:
    tradeable:   bool
    direction:   Optional[str]
    confidence:  float
    score:       int
    hurst:       float
    p_value:     float
    reasons:     list
    models:      dict = field(default_factory=dict)
    skip_reason: str = ""


# ─────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────

def _ewma_vol(prices: np.ndarray, halflife: int = S.EWMA_HALFLIFE) -> float:
    rets  = np.diff(prices[-min(len(prices), 200):])
    if len(rets) == 0:
        return 1e-8
    alpha = 1.0 - np.exp(-np.log(2) / halflife)
    var   = float(rets[-1] ** 2)
    for r in reversed(rets[:-1]):
        var = alpha * r**2 + (1.0 - alpha) * var
    return float(np.sqrt(max(var, 1e-16)))


def _acf(rets: np.ndarray, lag: int = 1) -> float:
    if len(rets) <= lag:
        return 0.0
    mu  = float(np.mean(rets))
    var = float(np.var(rets, ddof=1))
    if var == 0:
        return 0.0
    return float(np.mean((rets[:-lag] - mu) * (rets[lag:] - mu)) / var)


# ─────────────────────────────────────────────────────────────────
# PRE-FILTER: Volatility Regime
# ─────────────────────────────────────────────────────────────────

def volatility_filter(prices: np.ndarray) -> Tuple[bool, str]:
    if len(prices) < S.VOL_LONG + 1:
        return True, ""
    vol_short = _ewma_vol(prices[-S.VOL_SHORT:])
    vol_long  = _ewma_vol(prices[-S.VOL_LONG:])
    if vol_long == 0:
        return True, ""
    ratio = vol_short / vol_long
    if ratio > S.VOL_SPIKE_RATIO:
        return False, f"VOL_SPIKE {ratio:.2f}>{S.VOL_SPIKE_RATIO}"
    return True, ""


# ─────────────────────────────────────────────────────────────────
# HURST — GATEKEEPER ONLY (not direction)
# ─────────────────────────────────────────────────────────────────

def _hurst_rs(arr: np.ndarray) -> float:
    """R/S Hurst on array arr. Call with RETURNS, not raw prices."""
    n = len(arr)
    if n < 50:
        return 0.5
    lags, rs_vals = [], []
    for lag in [n//8, n//6, n//4, n//3, n//2, n]:
        if lag < 8:
            continue
        sub   = arr[:lag]
        mean_ = np.mean(sub)
        dev   = np.cumsum(sub - mean_)
        R     = float(np.max(dev) - np.min(dev))
        S_std = float(np.std(sub, ddof=1))
        if S_std == 0 or R == 0:
            continue
        rs_vals.append(np.log(R / S_std))
        lags.append(np.log(lag))
    if len(lags) < 3:
        return 0.5
    A = np.vstack([np.array(lags), np.ones(len(lags))]).T
    try:
        h, _ = np.linalg.lstsq(A, np.array(rs_vals), rcond=None)[0]
        return float(np.clip(h, 0.0, 1.0))
    except Exception:
        return 0.5


def hurst_gate(prices: np.ndarray) -> Tuple[float, bool, str]:
    """
    Block mean-reverting markets (H < 0.40).
    Does NOT distinguish trending vs random walk — Fisher does that.
    Computed on RETURNS (not raw prices).
    """
    if len(prices) < S.HURST_WINDOW + 1:
        return 0.5, True, ""
    rets = np.diff(prices[-S.HURST_WINDOW:])
    h    = _hurst_rs(rets)
    if h < 0.40:
        return h, False, f"HURST_LOW H={h:.4f}<0.40"
    return h, True, ""


# ─────────────────────────────────────────────────────────────────
# FISHER COMBINED TEST — CORE ENGINE
# ─────────────────────────────────────────────────────────────────

def fisher_combined_test(
    prices:   np.ndarray,
    window:   int   = 300,
    p_thresh: float = 0.05,
) -> Tuple[Optional[str], float, dict]:
    """
    Three independent tests for directional bias combined via Fisher's method.

    Test 1 — Welch t-test:
        H0: mean(returns) = 0
        Power against: systematic drift (even small consistent drift detectable)

    Test 2 — Binomial sign test:
        H0: P(positive tick) = 0.50
        Power against: directional consistency (independent of magnitude)

    Test 3 — Wald-Wolfowitz runs test:
        H0: returns are iid (random order)
        Power against: serial persistence (fewer reversals than expected)

    Fisher's combination:
        chi2 = -2 * sum(log(p_i)) ~ chi2(2k) under H0, k=3 → df=6
        Small p_fisher = strong combined evidence against random walk

    Returns (direction, p_combined, details)
    direction=None if no signal.
    """
    if len(prices) < window + 5:
        return None, 1.0, {"reason": "INSUFFICIENT_DATA"}

    rets = np.diff(prices[-window:])
    n    = len(rets)

    # Test 1: t-test
    _, p_t = scipy_stats.ttest_1samp(rets, 0)
    p_t    = float(p_t)

    # Test 2: Binomial sign test
    n_pos  = int(np.sum(rets > 0))
    p_sign = float(scipy_stats.binomtest(n_pos, n, 0.5).pvalue)

    # Test 3: Runs test (Wald-Wolfowitz)
    signs = np.sign(rets); signs = signs[signs != 0]
    ns    = len(signs)
    if ns < 10:
        p_runs = 0.5
    else:
        n1, n2 = int(np.sum(signs > 0)), int(np.sum(signs < 0))
        nn     = n1 + n2
        if n1 == 0 or n2 == 0:
            p_runs = 0.5
        else:
            n_runs = 1 + int(np.sum(signs[:-1] != signs[1:]))
            mu_r   = 2.0 * n1 * n2 / nn + 1.0
            var_r  = (2.0 * n1 * n2 * (2.0 * n1 * n2 - nn) /
                      (nn**2 * (nn - 1) + 1e-8))
            z_r    = (n_runs - mu_r) / (float(np.sqrt(max(var_r, 1e-8))))
            p_runs = float(2.0 * scipy_stats.norm.sf(abs(z_r)))

    # Fisher's combination
    pvals     = [max(float(p), 1e-10) for p in [p_t, p_sign, p_runs]]
    chi2_stat = float(-2.0 * np.sum(np.log(pvals)))
    p_fisher  = float(scipy_stats.chi2.sf(chi2_stat, df=6))

    mean_ret  = float(np.mean(rets))
    direction = "RISE" if mean_ret > 0 else "FALL"

    details = {
        "p_ttest":  round(p_t, 5),
        "p_sign":   round(p_sign, 5),
        "p_runs":   round(p_runs, 5),
        "p_fisher": round(p_fisher, 6),
        "chi2":     round(chi2_stat, 3),
        "mean_ret": round(mean_ret, 6),
        "n_pos":    n_pos,
        "n":        n,
    }

    if p_fisher >= p_thresh:
        return None, p_fisher, {**details, "reason": f"P_LARGE {p_fisher:.4f}"}

    return direction, p_fisher, details


# ─────────────────────────────────────────────────────────────────
# MULTI-TIMEFRAME DIRECTION CHECK
# ─────────────────────────────────────────────────────────────────

def mtf_check(prices: np.ndarray, required_dir: str) -> Tuple[bool, str]:
    """
    Three timeframe windows (60, 150, 300 ticks) must show majority
    agreement in the same direction as the primary Fisher signal.
    Filters signals where only one scale shows the trend.
    """
    windows = [60, 150, 300]
    agree   = 0
    total   = 0

    for w in windows:
        if len(prices) < w + 1:
            continue
        d = "RISE" if np.mean(np.diff(prices[-w:])) > 0 else "FALL"
        total += 1
        if d == required_dir:
            agree += 1

    if total == 0:
        return True, "0/0"

    needed = max(2, int(np.ceil(total * 0.6)))
    if agree < needed:
        return False, f"MTF_SPLIT {agree}/{total} agree with {required_dir}"

    return True, f"MTF {agree}/{total}"


# ─────────────────────────────────────────────────────────────────
# ENTRY TIMING: Z-Score Gate
# ─────────────────────────────────────────────────────────────────

def timing_gate(prices: np.ndarray, direction: str) -> Tuple[bool, float]:
    """
    Enter RISE on pullback (Z slightly negative within trend).
    Enter FALL on bounce (Z slightly positive within trend).
    """
    if not S.TIMING_ENABLED:
        return True, 0.0

    n = min(len(prices), S.TIMING_WINDOW)
    if n < 30:
        return True, 0.0

    window  = prices[-n:]
    mean_p  = float(np.mean(window))
    std_p   = float(np.std(window, ddof=1))
    if std_p == 0:
        return True, 0.0

    z = (float(prices[-1]) - mean_p) / std_p

    if direction == "RISE":
        in_zone = -S.TIMING_Z_MAX <= z <= -S.TIMING_Z_MIN
    else:
        in_zone = S.TIMING_Z_MIN <= z <= S.TIMING_Z_MAX

    return in_zone, round(z, 3)


# ─────────────────────────────────────────────────────────────────
# MAIN EVALUATE
# ─────────────────────────────────────────────────────────────────

def evaluate(prices: np.ndarray) -> RFSignal:
    """
    Full pipeline:
    0. Volatility filter
    1. Hurst gate
    2. Fisher combined test
    3. MTF direction check
    4. Entry timing Z-score
    """
    def skip(reason, h=0.5, p=1.0):
        return RFSignal(False, None, 0.0, 0, h, p, [], skip_reason=reason)

    # 0. Volatility
    ok, reason = volatility_filter(prices)
    if not ok:
        return skip(reason)

    # 1. Hurst gate
    h, h_pass, h_reason = hurst_gate(prices)
    if not h_pass:
        return skip(h_reason, h=h)

    # 2. Fisher test
    direction, p_val, fisher_details = fisher_combined_test(
        prices, window=S.EXPIRY_TICKS, p_thresh=S.FISHER_P_THRESHOLD
    )
    if direction is None:
        return skip(
            f"FISHER p={p_val:.4f}>={S.FISHER_P_THRESHOLD}",
            h=h, p=p_val
        )

    # 3. MTF check
    mtf_ok, mtf_info = mtf_check(prices, direction)
    if not mtf_ok:
        return skip(mtf_info, h=h, p=p_val)

    # 4. Entry timing
    timing_ok, z = timing_gate(prices, direction)
    if not timing_ok:
        return skip(
            f"TIMING_WAIT Z={z}",
            h=h, p=p_val
        )

    # Confidence: log-scale from p_threshold to 0.001
    denom = np.log(0.001 / S.FISHER_P_THRESHOLD)
    conf  = float(np.clip(
        1.0 - np.log(max(p_val, 1e-6) / S.FISHER_P_THRESHOLD) / (denom + 1e-8),
        0.0, 1.0
    ))

    reasons = [
        f"H={h:.3f}",
        f"p={p_val:.5f}",
        f"chi2={fisher_details.get('chi2', 0):.1f}",
        f"Z={z}",
        f"{mtf_info}",
    ]

    return RFSignal(
        tradeable  = True,
        direction  = direction,
        confidence = round(conf, 4),
        score      = 3,
        hurst      = round(h, 4),
        p_value    = round(p_val, 6),
        reasons    = reasons,
        models     = {"fisher": fisher_details}
    )
