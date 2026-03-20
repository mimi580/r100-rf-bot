"""
R_100 RISE/FALL BOT — SETTINGS
=================================
Contract: CALL (Rise) / PUT (Fall) on R_100
Expiry: 5 minutes = 300 ticks (R_100 runs at ~1 tick/second)

MODEL WINDOW CALIBRATION:
  All windows are calibrated to the 5-minute (300-tick) horizon.
  A model using a 10-tick window tells you nothing about 5-minute direction.
  Every window below is intentionally sized for 300-tick prediction.
"""

import os

# ── Connection ────────────────────────────────────────────────────
DERIV_APP_ID    = "1089"
DERIV_API_TOKEN = os.environ.get("DERIV_API_TOKEN", "")
DERIV_WS_URL    = "wss://ws.derivws.com/websockets/v3"

# ── Contract ──────────────────────────────────────────────────────
SYMBOL          = "R_100"
EXPIRY_MINUTES  = 5
EXPIRY_UNIT     = "m"
EXPIRY_TICKS    = 300      # 5 min × 60 ticks/min

# ── Warmup ────────────────────────────────────────────────────────
# Must have at least this many ticks before any signal fires.
# Hurst needs 200, MA needs 300 — set to 300.
WARMUP_TICKS    = 300

# ── Tick buffer ───────────────────────────────────────────────────
TICK_BUFFER     = 1000     # rolling price window kept in memory

# ─────────────────────────────────────────────────────────────────
# MODEL PARAMETERS — all calibrated to 5-minute horizon
# ─────────────────────────────────────────────────────────────────

# ── Model A: Hurst Exponent (GATEKEEPER) ─────────────────────────
# H > TRENDING  = trending market  → RISE/FALL viable
# H < RANGING   = mean-reverting   → RISE/FALL dangerous, BLOCK
# Window: 300 ticks minimum for statistical validity
HURST_WINDOW    = 300
HURST_TRENDING  = 0.52     # must exceed to allow trades
HURST_STRONG    = 0.58     # strong trend confirmation

# ── Fisher combined test ──────────────────────────────────────────
# p-value threshold for Fisher's combined test
# Controls false positive rate on random walk.
# 0.05 = 5% false positive on pure random walk (3.7x ratio vs trending)
# 0.03 = 3% false positive on pure random walk (4.6x ratio) — more selective
FISHER_P_THRESHOLD      = 0.05

# ── Model B: Direction — EWMA MA crossover (drift) ───────────────
# Short MA: 60 ticks (~1 min) — fast signal
# Long  MA: 250 ticks (~4 min) — slow baseline (calibrated to expiry)
# Crossover direction = predicted move over next 5 minutes
MA_SHORT        = 60
MA_LONG         = 250

# Raw drift: mean of last DRIFT_WINDOW tick-to-tick changes
# Positive drift = price trending up overall
DRIFT_WINDOW    = 200

# SNR: signal-to-noise ratio of the drift
# drift_mean / drift_std — must exceed threshold
SNR_MIN         = 0.015    # minimum signal strength relative to noise

# ── Model C: SNR — EWMA-based volatility-adjusted strength ───────
# EWMA volatility halflife for SNR computation
EWMA_HALFLIFE   = 30       # ticks — weights recent vol more
SNR_EWMA_MIN    = 0.012    # EWMA-adjusted SNR must exceed this

# ── Model D: ACF-1 — Lag-1 Autocorrelation ───────────────────────
# Positive ACF-1 = each tick continues previous → trending → good for RF
# Negative ACF-1 = each tick reverses previous  → oscillating → bad for RF
# Must be consistent across two sub-windows
ACF_WINDOW      = 200      # ticks for ACF computation
ACF1_MIN        = 0.03     # must be positive and above this
ACF1_CONSISTENT = 0.0      # both sub-windows must be positive (> this)

# ── Model E: Trend Persistence ────────────────────────────────────
# Fraction of last N ticks that moved in the predicted direction
# 50% = random walk, 60%+ = genuine trend persistence
PERSIST_WINDOW  = 100      # ticks
PERSIST_MIN     = 0.56     # minimum tick agreement fraction
PERSIST_STRONG  = 0.62     # strong persistence

# ── Entry Timing: Z-Score ────────────────────────────────────────
# Only enter RISE when price has pulled back (negative Z)
# Only enter FALL when price has bounced (positive Z)
# This is not a vote — it's a timing gate applied AFTER models agree
TIMING_WINDOW   = 150      # rolling mean/std for Z-score
TIMING_Z_MIN    = 0.3      # must have some displacement from mean
TIMING_Z_MAX    = 2.5      # don't enter at extreme extremes (overextended)
TIMING_ENABLED  = False     # set False to disable timing gate

# ── Volatility Regime Filter ──────────────────────────────────────
# EWMA vol now vs baseline — spike = unreliable trend signals
VOL_SHORT       = 30       # recent vol window
VOL_LONG        = 150      # baseline vol window
VOL_SPIKE_RATIO = 1.6      # skip if short/long > this

# ─────────────────────────────────────────────────────────────────
# CONFLUENCE
# ─────────────────────────────────────────────────────────────────
# Hurst is the GATEKEEPER — fails = no trade regardless.
# After Hurst passes, need MODELS_REQUIRED of the remaining 4 models.
# All must agree on direction.

MODELS_REQUIRED = 3        # of 4 (direction + SNR + ACF + persistence)
CONFIDENCE_MIN  = 0.58
TOP_CONF_MIN    = 0.68

# ── Martingale ────────────────────────────────────────────────────
FIRST_STAKE         = 0.35
MARTINGALE_FACTOR   = 1.96
MARTINGALE_AFTER    = 1
MARTINGALE_MAX_STEP = 4

# ── Risk ──────────────────────────────────────────────────────────
TARGET_PROFIT   = 10.0
STOP_LOSS       = 20.0

# ── Breathing cooldown ────────────────────────────────────────────
# After each trade, wait before evaluating again.
# 5-min expiry means minimum cycle is already ~5 min.
# Add 60-120s extra to ensure different market conditions.
COOLDOWN_MIN    = 60
COOLDOWN_MAX    = 120

# ── Reconnect ─────────────────────────────────────────────────────
RECONNECT_BASE  = 3
RECONNECT_MAX   = 60

# ── Telegram ──────────────────────────────────────────────────────
TELEGRAM_TOKEN   = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# ── Logging ───────────────────────────────────────────────────────
LOG_FILE    = "/tmp/r100_rf_bot.log"
TRADES_FILE = "/tmp/r100_rf_trades.csv"
STATS_FILE  = "/tmp/r100_rf_stats.json"
