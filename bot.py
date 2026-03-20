"""
R_100 RISE/FALL BOT
=====================
Trades CALL (Rise) / PUT (Fall) on R_100 (Volatility 100 Index).
Expiry: 5 minutes.

ARCHITECTURE:
  - Warmup: 300 ticks before any signal fires
  - Hurst is gatekeeper — mean-reverting market = no trade
  - 4 direction models must reach 3-of-4 consensus, same direction
  - Z-score timing gate: enter on pullback/bounce within trend
  - Trade lock: one position at a time
  - Direct ws.recv() for buy confirmation
  - Breathing cooldown: 60-120s after each settled trade
  - Fallback poller for settlement (5-min contracts)
  - Market condition snapshot: won't re-enter same Hurst/vol conditions
"""

import sys
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import asyncio, json, random, time, uuid
from collections import deque
from typing import Optional

import numpy as np
import websockets
from websockets.exceptions import ConnectionClosed, WebSocketException

import settings as S
from models  import evaluate, RFSignal, _ewma_vol, _acf
from risk    import RiskManager
from logger  import setup_logger, TradeLogger, Telegram

log = setup_logger()


# ─────────────────────────────────────────────────────────────────
# MARKET CONDITION SNAPSHOT
# ─────────────────────────────────────────────────────────────────

class MarketSnapshot:
    """Captures market conditions at trade entry for comparison."""

    def __init__(self, prices: np.ndarray):
        if len(prices) < 60:
            self.valid = False
            return
        self.valid    = True
        self.vol      = _ewma_vol(prices[-60:])
        rets          = np.diff(prices[-100:]) if len(prices) >= 101 else np.diff(prices)
        self.acf1     = _acf(rets, 1)
        arr           = prices[-60:]
        self.ma_ratio = float(np.mean(arr[-20:]) / (np.mean(arr) + 1e-8))

    def conditions_changed(self, other: "MarketSnapshot",
                           threshold: float = 0.08) -> bool:
        """True if market looks meaningfully different from last trade entry."""
        if not self.valid or not other.valid:
            return True
        vol_changed  = abs(self.vol   - other.vol)   > threshold * other.vol
        acf_changed  = abs(self.acf1  - other.acf1)  > 0.04
        ma_changed   = abs(self.ma_ratio - other.ma_ratio) > 0.003
        return vol_changed or acf_changed or ma_changed


# ─────────────────────────────────────────────────────────────────
# MAIN BOT
# ─────────────────────────────────────────────────────────────────

class R100RFBot:

    def __init__(self):
        self.ws:            Optional[websockets.WebSocketClientProtocol] = None
        self.connected      = False
        self.balance        = 0.0
        self.risk:          Optional[RiskManager] = None
        self.tlog           = TradeLogger()
        self.tg             = Telegram()

        self._prices        = deque(maxlen=S.TICK_BUFFER)
        self._tick_count    = 0

        self.in_trade       = False
        self._cooldown_until = 0.0
        self._last_snapshot: Optional[MarketSnapshot] = None
        self._pending       = {}

        self._req_id        = 0
        self._msg_buffer    = []

    def _nid(self) -> int:
        self._req_id += 1
        return self._req_id

    def _prices_arr(self) -> np.ndarray:
        return np.array(self._prices, dtype=np.float64)

    # ─── Run loop ─────────────────────────────────────────────────

    async def run(self):
        log.info("=" * 65)
        log.info("R_100 RISE/FALL BOT")
        log.info(f"Symbol: {S.SYMBOL} | Expiry: {S.EXPIRY_MINUTES} min")
        log.info(f"Models: Hurst(gate) + Direction + EWMA_SNR + ACF1 + Persistence")
        log.info(f"Hurst gate: H≥{S.HURST_TRENDING} | "
                 f"Confluence: {S.MODELS_REQUIRED}/4 | "
                 f"Conf≥{S.CONFIDENCE_MIN}")
        log.info(f"Warmup: {S.WARMUP_TICKS} ticks | "
                 f"Cooldown: {S.COOLDOWN_MIN}-{S.COOLDOWN_MAX}s")
        log.info("=" * 65)

        delay, attempt = S.RECONNECT_BASE, 0
        while True:
            try:
                attempt += 1
                log.info(f"Connecting (attempt {attempt})...")
                await self._connect()
                delay = S.RECONNECT_BASE; attempt = 0
            except (ConnectionClosed, WebSocketException) as e:
                log.warning(f"WS closed: {e}")
            except asyncio.TimeoutError:
                log.warning("Connection timed out")
            except Exception as e:
                log.error(f"Unexpected: {e}", exc_info=True)

            self.connected = False
            if self.in_trade:
                log.warning("Disconnected mid-trade — releasing lock")
                self.in_trade = False

            log.info(f"Reconnecting in {delay}s...")
            await asyncio.sleep(delay)
            delay = min(delay * 2, S.RECONNECT_MAX)

    # ─── Connection ───────────────────────────────────────────────

    async def _connect(self):
        url = f"{S.DERIV_WS_URL}?app_id={S.DERIV_APP_ID}"
        async with websockets.connect(
            url, ping_interval=30, ping_timeout=20, close_timeout=5
        ) as ws:
            self.ws        = ws
            self.connected = True

            await self._send_raw({"authorize": S.DERIV_API_TOKEN})
            auth = json.loads(await asyncio.wait_for(ws.recv(), 15.0))
            if auth.get("error"):
                raise Exception(f"Auth failed: {auth['error']['message']}")

            self.balance = float(auth["authorize"]["balance"])
            log.info(f"Authorized | Balance: ${self.balance:.2f}")

            if self.risk is None:
                self.risk = RiskManager(self.balance)
            else:
                self.risk.sync(self.balance)

            await self._send_raw({"balance": 1, "subscribe": 1})
            await self._send_raw({"ticks": S.SYMBOL, "subscribe": 1})
            log.info(f"Subscribed to {S.SYMBOL} | Warming up {S.WARMUP_TICKS} ticks...")

            self.tg.send(
                f"📈 <b>R_100 RF Bot STARTED</b>\n"
                f"Balance: <b>${self.balance:.2f}</b>\n"
                f"Strategy: Rise/Fall | {S.EXPIRY_MINUTES}min expiry\n"
                f"Hurst gate: H≥{S.HURST_TRENDING}"
            )

            async for raw in ws:
                if not self.connected:
                    break
                try:
                    await self._handle(json.loads(raw))
                except Exception as e:
                    log.error(f"Handle error: {e}", exc_info=True)

                while self._msg_buffer:
                    msg = self._msg_buffer.pop(0)
                    try:
                        await self._handle(msg)
                    except Exception as e:
                        log.error(f"Buffer error: {e}", exc_info=True)

    async def _send_raw(self, payload: dict) -> int:
        rid = self._nid()
        payload["req_id"] = rid
        if self.ws and self.connected:
            try:
                await asyncio.wait_for(self.ws.send(json.dumps(payload)), 10.0)
            except Exception as e:
                log.warning(f"Send error: {e}")
        return rid

    # ─── Message router ───────────────────────────────────────────

    async def _handle(self, msg: dict):
        t = msg.get("msg_type")
        if   t == "tick":
            await self._on_tick(msg["tick"])
        elif t == "balance":
            self.balance = float(msg["balance"]["balance"])
            if self.risk:
                self.risk.sync(self.balance)
        elif t == "proposal_open_contract":
            await self._on_contract(msg["proposal_open_contract"])
        elif t == "buy":
            log.debug(f"Stray buy: req_id={msg.get('req_id')}")
        elif t == "error":
            log.error(f"API error: {msg.get('error', {}).get('message', '?')}")

    # ─── Tick processing ──────────────────────────────────────────

    async def _on_tick(self, tick: dict):
        price = float(tick["quote"])
        self._prices.append(price)
        self._tick_count += 1

        if self._tick_count < S.WARMUP_TICKS:
            if self._tick_count % 50 == 0:
                log.info(f"Warming up {self._tick_count}/{S.WARMUP_TICKS}")
            return

        if self.in_trade:
            return

        if not self.risk or not self.risk.bot_active:
            return

        now = time.time()
        if now < self._cooldown_until:
            remaining = self._cooldown_until - now
            if self._tick_count % 60 == 0:
                log.debug(f"Breathing... {remaining:.0f}s remaining")
            return

        # Market condition check after cooldown
        if self._last_snapshot is not None:
            current = MarketSnapshot(self._prices_arr())
            if not current.conditions_changed(self._last_snapshot):
                if self._tick_count % 60 == 0:
                    log.info("Conditions unchanged — waiting 30s")
                self._cooldown_until = now + 30.0
                return

        await self._evaluate()

    # ─── Signal evaluation ────────────────────────────────────────

    async def _evaluate(self):
        prices = self._prices_arr()
        signal = evaluate(prices)

        if not signal.tradeable:
            sr = signal.skip_reason
            # Log meaningful skips at INFO, noise at DEBUG
            if any(k in sr for k in ["LOW_CONF", "NO_STRONG", "SPLIT",
                                      "AGREEMENT", "TIMING"]):
                log.info(f"SKIP | {sr}")
            elif "HURST_LOW" in sr:
                log.info(f"SKIP | {sr}")
            else:
                log.debug(f"SKIP | {sr}")
            return

        stake = self.risk.stake()
        if stake == 0:
            return

        # Lock immediately before any await
        self.in_trade = True

        log.info(
            f"SIGNAL ✅ | {signal.direction} | "
            f"H={signal.hurst:.4f} | conf={signal.confidence:.4f} | "
            f"score={signal.score}/4 | stake=${stake:.2f} | "
            f"{' | '.join(signal.reasons[:5])}"
        )

        self._last_snapshot = MarketSnapshot(prices)
        await self._place_trade(signal, stake)

    # ─── Trade placement ──────────────────────────────────────────

    async def _place_trade(self, signal: RFSignal, stake: float):
        trade_id    = str(uuid.uuid4())[:8].upper()
        rid         = self._nid()
        contract    = "CALL" if signal.direction == "RISE" else "PUT"

        payload = {
            "buy": 1,
            "price": stake,
            "req_id": rid,
            "parameters": {
                "contract_type": contract,
                "symbol":        S.SYMBOL,
                "duration":      S.EXPIRY_MINUTES,
                "duration_unit": S.EXPIRY_UNIT,
                "basis":         "stake",
                "amount":        stake,
                "currency":      "USD",
            },
        }

        try:
            await asyncio.wait_for(self.ws.send(json.dumps(payload)), 10.0)
        except Exception as e:
            log.error(f"Send failed: {e}")
            self._release_lock()
            return

        # Direct recv — buffer everything else
        buy_resp = None
        deadline = time.time() + 15.0

        while time.time() < deadline:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(self.ws.recv(), timeout=remaining)
            except asyncio.TimeoutError:
                break
            except Exception as e:
                log.error(f"WS recv: {e}")
                break

            msg = json.loads(raw)
            if msg.get("msg_type") == "buy" and msg.get("req_id") == rid:
                buy_resp = msg
                break
            else:
                self._msg_buffer.append(msg)

        if buy_resp is None:
            log.error("Buy timeout — lock released")
            self._release_lock()
            return

        if "error" in buy_resp:
            log.error(f"Buy rejected: {buy_resp['error'].get('message', '?')}")
            self._release_lock()
            return

        contract_id = buy_resp.get("buy", {}).get("contract_id")
        if not contract_id:
            log.error("No contract_id")
            self._release_lock()
            return

        log.info(
            f"PLACED {trade_id} | cid={contract_id} | "
            f"{contract} | {S.EXPIRY_MINUTES}min | ${stake:.2f}"
        )

        self.tg.send(
            f"📈 <b>TRADE PLACED</b> [R_100]\n"
            f"{contract} ({signal.direction}) | {S.EXPIRY_MINUTES}min\n"
            f"Stake: <b>${stake:.2f}</b> | H={signal.hurst:.3f} | "
            f"conf={signal.confidence:.3f}\n"
            f"{' | '.join(signal.reasons[:4])}"
        )

        self._pending = {
            "trade_id":    trade_id,
            "contract_id": contract_id,
            "stake":       stake,
            "signal":      signal,
            "mg_step":     self.risk._mg_step,
        }

        await self._send_raw({
            "proposal_open_contract": 1,
            "contract_id": contract_id,
            "subscribe": 1,
        })

        # Fallback poller — 5-min expiry
        asyncio.create_task(self._poll(contract_id))

    def _release_lock(self):
        self.in_trade        = False
        self._cooldown_until = time.time() + S.COOLDOWN_MIN

    # ─── Settlement push ──────────────────────────────────────────

    async def _on_contract(self, contract: dict):
        status = contract.get("status")
        if status not in ("won", "lost", "sold"):
            return
        cid  = contract.get("contract_id")
        meta = self._pending
        if not meta or meta.get("contract_id") != cid:
            return
        await self._settle(contract, meta)

    # ─── Fallback poller ──────────────────────────────────────────

    async def _poll(self, contract_id: str):
        """Poll after 5-min expiry + buffer."""
        try:
            await asyncio.sleep(S.EXPIRY_MINUTES * 60 + 20)
            for attempt in range(1, 13):
                meta = self._pending
                if not meta or meta.get("contract_id") != contract_id:
                    return
                if not self.connected:
                    return
                log.info(f"Polling settlement {contract_id} ({attempt}/12)")
                await self._send_raw({
                    "proposal_open_contract": 1,
                    "contract_id": contract_id,
                })
                await asyncio.sleep(10)

            log.error(f"Contract {contract_id} never settled")
            self._pending = {}
            self._release_lock()

        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.error(f"Poll error: {e}", exc_info=True)
            self._release_lock()

    # ─── Settlement ───────────────────────────────────────────────

    async def _settle(self, contract: dict, meta: dict):
        profit = float(contract.get("profit", 0))
        win    = contract.get("status") == "won"
        stake  = meta["stake"]
        signal = meta["signal"]

        alerts = self.risk.record(profit, win)

        self.tlog.record(
            direction=signal.direction,
            expiry_min=S.EXPIRY_MINUTES,
            stake=stake,
            profit=profit,
            win=win,
            confidence=signal.confidence,
            score=signal.score,
            hurst=signal.hurst,
            mg_step=meta["mg_step"],
            balance=self.balance,
        )

        icon    = "✅" if win else "❌"
        summary = self.risk.summary_line()
        log.info(f"{icon} {'WIN' if win else 'LOSS'} | "
                 f"P&L ${profit:+.2f} | {summary}")

        self.tg.send(
            f"{icon} <b>{'WIN' if win else 'LOSS'}</b> [R_100 RF]\n"
            f"P&L: <b>${profit:+.2f}</b> | Bal: ${self.balance:.2f}\n"
            f"{summary}"
        )

        for kind, msg in alerts.items():
            self.tg.send(f"🛑 <b>{kind}</b>: {msg}")

        cooldown = random.uniform(S.COOLDOWN_MIN, S.COOLDOWN_MAX)
        self._cooldown_until = time.time() + cooldown
        log.info(f"Breathing {cooldown:.0f}s")

        self._pending = {}
        self.in_trade = False

        self._scoreboard(win, profit, signal)

    # ─── Terminal scoreboard ──────────────────────────────────────

    def _scoreboard(self, win: bool, profit: float, signal: RFSignal):
        G = "\033[92m"; R = "\033[91m"; Y = "\033[93m"
        B = "\033[94m"; M = "\033[90m"; X = "\033[0m"; BO = "\033[1m"

        r   = self.risk
        wr  = r.wins / r.total_trades * 100 if r.total_trades else 0
        wc  = G if wr >= 58 else Y if wr >= 52 else R
        pc  = G if r.daily_pnl >= 0 else R
        mgc = R if r._mg_step >= 2 else Y if r._mg_step == 1 else M
        res = f"{G}WIN ✅{X}" if win else f"{R}LOSS ❌{X}"
        pnl = f"{G}+${profit:.2f}{X}" if profit >= 0 else f"{R}-${abs(profit):.2f}{X}"
        dc  = G if signal.direction == "RISE" else R

        print(f"\n{BO}{'─'*65}{X}")
        print(f"  {BO}[R_100 RF]{X}  {res}  "
              f"{dc}{signal.direction}{X}  "
              f"H={signal.hurst:.3f}  "
              f"P&L {pnl}  Bal {B}${r.balance:.2f}{X}")
        print(f"  {M}{'─'*63}{X}")
        print(f"  {'Trades':>8}  {'Wins':>6}  {'Losses':>7}  "
              f"{'WR':>6}  {'P&L':>9}  {'Stake':>7}  {'MG':>4}")
        print(f"  {r.total_trades:>8}  "
              f"{G}{r.wins:>6}{X}  "
              f"{R}{r.losses:>7}{X}  "
              f"{wc}{wr:>5.1f}%{X}  "
              f"{pc}{r.daily_pnl:>+9.2f}{X}  "
              f"{Y}${r.current_stake:>5.2f}{X}  "
              f"{mgc}{'s'+str(r._mg_step) if r._mg_step else 'base':>4}{X}")
        print(f"{BO}{'─'*65}{X}\n", flush=True)


# ─────────────────────────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if not S.DERIV_API_TOKEN:
        print("ERROR: Set DERIV_API_TOKEN environment variable")
        sys.exit(1)
    try:
        asyncio.run(R100RFBot().run())
    except KeyboardInterrupt:
        log.info("Stopped by user.")
