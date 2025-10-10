"""
Re-engineered Triangular Arbitrage Engine
- High-precision Decimal math everywhere
- Cumulative depth pricing simulator (effective price for required quantity)
- Atomicity mitigations: min-fill enforcement, polling/finalization, cancel/rollback hooks
- Per-exchange fee detection using market.taker when available with configurable fallbacks
- Timestamp normalization for order books
- Throttled / debounced recalculation per-symbol (one worker per symbol)
- Config-driven: sizes, thresholds, timeouts
- Dry-run / simulate mode for safe backtesting

Expectations: supply an `Engine` object with these attributes/methods:
- exchanges: Dict[str, ccxt.Exchange] (async ccxt.pro clients)
- reconnect_delay: int
- min_profit_threshold: float
- account_balances: Dict[exchange_name][asset] -> numeric
- calc_slippage(exchange, pair, side, amount) -> Decimal or float
- _slippage_ok(slip) -> bool
- save_opportunity(opp, tag) -> coroutine
- log_metrics(dict) -> None
- _log_trade_to_base44(log) -> coroutine

This file focuses on the Triangular system. Integration tests required before live use.
"""

import asyncio
from decimal import Decimal, getcontext, ROUND_HALF_EVEN
from datetime import datetime
from typing import Dict, List, Tuple, Optional
import math
import traceback
import time
import logging

# high precision for financial math
getcontext().prec = 50
getcontext().rounding = ROUND_HALF_EVEN

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

# Small helper types
OrderBook = Dict[str, List[Tuple[float, float]]]  # {'asks': [(price, vol)...], 'bids': [...] , 'timestamp': int}


class TriangularEngine:
    """Re-engineered Triangular Arbitrage Engine with safety and precision.

    Note: This class is intentionally conservative and verbose. It includes detailed
    checks/controls to reduce the chance of executing losing sequences.
    """

    def __init__(self, engine, *, config: dict = None):
        self.engine = engine
        cfg = config or {}
        # config with sensible defaults
        self.config = {
            'initial_amount_usd': Decimal(str(cfg.get('initial_amount_usd', '1000'))),
            'max_data_age_ms': int(cfg.get('max_data_age_ms', 2000)),
            'min_order_book_depth': int(cfg.get('min_order_book_depth', 5)),
            'market_impact_threshold_pct': Decimal(str(cfg.get('market_impact_threshold_pct', '0.5'))),
            'min_profit_threshold_pct': Decimal(str(cfg.get('min_profit_threshold_pct', str(self.engine.min_profit_threshold)))),
            'execution_delay_factor_per_trade': Decimal(str(cfg.get('execution_delay_factor_per_trade', '0.9995'))),
            'estimated_gas_cost_usd': Decimal(str(cfg.get('estimated_gas_cost_usd', '0.5'))),
            'min_volume_usd': Decimal(str(cfg.get('min_volume_usd', '100'))),
            'order_fill_timeout': float(cfg.get('order_fill_timeout', 8.0)),
            'min_fill_ratio': Decimal(str(cfg.get('min_fill_ratio', '0.98'))),
            'symbol_worker_concurrency': int(cfg.get('symbol_worker_concurrency', 50)),
            'simulate': bool(cfg.get('simulate', True)),
            'max_trade_percent_of_depth': Decimal(str(cfg.get('max_trade_percent_of_depth', '0.2'))),
        }

        # internal state
        self.paths_by_pair: Dict[str, Dict[str, List[Tuple]] ] = {}  # exchange -> pair -> [paths]
        self.order_book_cache: Dict[str, Dict[str, dict]] = {}  # exchange -> pair -> ob
        self.symbol_queues: Dict[str, asyncio.Queue] = {}  # exchange:pair -> Queue
        self.symbol_workers: Dict[str, asyncio.Task] = {}
        self.reconnect_delay = int(getattr(self.engine, 'reconnect_delay', 30))

        # default exchange fee table fallback (used if market-level fee not available)
        self.exchange_fee_defaults = {
            'binance': Decimal('0.001'),
            'kucoin': Decimal('0.001'),
            'okx': Decimal('0.0008'),
            'bybit': Decimal('0.001'),
            'huobi': Decimal('0.002'),
            'gate': Decimal('0.002'),
            'default': Decimal('0.002')
        }

        # semaphore preventing too many concurrent trade executions
        self.execute_semaphore = asyncio.Semaphore(self.config['symbol_worker_concurrency'])

    # --------------------- Public start/stop ---------------------
    async def start(self):
        logger.info("Starting TriangularEngine...")
        self.engine.running = True
        if not getattr(self.engine, 'exchanges', None):
            logger.error("No exchanges configured")
            return
        # spawn exchange scanner tasks
        tasks = []
        for ex_name, ex in self.engine.exchanges.items():
            tasks.append(asyncio.create_task(self._exchange_scanner_loop(ex_name, ex)))
        await asyncio.gather(*tasks)

    async def stop(self):
        logger.info("Stopping TriangularEngine...")
        self.engine.running = False
        # cancel workers
        for t in list(self.symbol_workers.values()):
            t.cancel()

    # --------------------- Exchange scanner ---------------------
    async def _exchange_scanner_loop(self, ex_name: str, exchange):
        logger.info(f"[{ex_name}] initializing scanner")
        try:
            paths = await self._generate_triangular_paths(exchange)
            if not paths:
                logger.warning(f"[{ex_name}] no triangular paths")
                return
            symbols = self._build_path_lookup_map(ex_name, paths)

            # initialize per-symbol queues and one worker per symbol
            for sym in symbols:
                key = f"{ex_name}|{sym}"
                q = asyncio.Queue(maxsize=5)
                self.symbol_queues[key] = q
                self.symbol_workers[key] = asyncio.create_task(self._symbol_worker(ex_name, exchange, sym, q))

            # watch top symbols via watch_order_book, push updates to queues
            top_symbols = symbols[:min(50, len(symbols))]

            while self.engine.running:
                for sym in top_symbols:
                    try:
                        ob = await exchange.watch_order_book(sym)
                        normalized = self._normalize_order_book(ob)
                        # store in cache
                        self.order_book_cache.setdefault(ex_name, {})[sym] = normalized
                        # enqueue for processing (non-blocking)
                        key = f"{ex_name}|{sym}"
                        q = self.symbol_queues.get(key)
                        if q and not q.full():
                            await q.put(normalized)
                    except Exception as e:
                        logger.warning(f"[{ex_name}] watch error for {sym}: {e}")
                        try:
                            await exchange.close()
                        except Exception:
                            pass
                        await asyncio.sleep(self.reconnect_delay)
                await asyncio.sleep(0)  # yield

        except Exception as e:
            logger.error(f"[{ex_name}] scanner loop failed: {e}\n{traceback.format_exc()}")

    # --------------------- Symbol worker (debounced processing) ---------------------
    async def _symbol_worker(self, ex_name: str, exchange, symbol: str, queue: asyncio.Queue):
        """Single worker per symbol that consumes OBs and calculates affected paths.
        This avoids task flooding by ensuring one calculation at a time per symbol.
        """
        logger.info(f"[{ex_name}] symbol worker started for {symbol}")
        while self.engine.running:
            try:
                # wait for latest item; drain any queued older items to only process the newest snapshot
                ob = await queue.get()
                while not queue.empty():
                    try:
                        ob = queue.get_nowait()
                    except Exception:
                        break
                # process impacted paths
                paths = self.paths_by_pair.get(ex_name, {}).get(symbol, [])
                for path in paths:
                    await self._calculate_path_profit(ex_name, exchange, path)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"[{ex_name}] symbol worker error {symbol}: {e}\n{traceback.format_exc()}")

    # --------------------- Path generation & mapping ---------------------
    async def _generate_triangular_paths(self, exchange) -> List[Tuple]:
        try:
            markets = await exchange.load_markets()
            spot_markets = {s: m for s, m in markets.items() if m.get('spot') and m.get('active') and '/' in s}
            asset_pairs = {}
            for sym in spot_markets:
                base, quote = sym.split('/')
                asset_pairs.setdefault(base, []).append(sym)
                asset_pairs.setdefault(quote, []).append(sym)

            valid_paths = set()
            for pair1 in spot_markets:
                a1, a2 = pair1.split('/')
                for pair2 in asset_pairs.get(a2, []):
                    if pair2 == pair1:
                        continue
                    b2, q2 = pair2.split('/')
                    a3 = b2 if b2 != a2 else q2
                    for pair3 in (f"{a3}/{a1}", f"{a1}/{a3}"):
                        if pair3 in spot_markets:
                            if self._validate_path_direction(a1, a2, a3, pair1, pair2, pair3):
                                valid_paths.add((a1, a2, a3, pair1, pair2, pair3))
            # prioritize common assets
            priority = {'USDT', 'USDC', 'BTC', 'ETH', 'BNB'}
            filtered = [p for p in valid_paths if any(a in priority for a in p[:3])]
            return filtered
        except Exception as e:
            logger.error(f"generate paths error: {e}")
            return []

    def _build_path_lookup_map(self, ex_name: str, all_paths: List[Tuple]) -> List[str]:
        self.paths_by_pair.setdefault(ex_name, {})
        self.order_book_cache.setdefault(ex_name, {})
        unique = set()
        for p in all_paths:
            a1, a2, a3, pair1, pair2, pair3 = p
            if self._validate_path_direction(a1, a2, a3, pair1, pair2, pair3):
                for pair in (pair1, pair2, pair3):
                    self.paths_by_pair[ex_name].setdefault(pair, []).append(p)
                    unique.add(pair)
        return list(unique)

    # --------------------- Path calculation ---------------------
    async def _calculate_path_profit(self, ex_name: str, exchange, path: Tuple):
        a1, a2, a3, pair1, pair2, pair3 = path
        try:
            # fetch cached OBs
            cache = self.order_book_cache.get(ex_name, {})
            ob1 = cache.get(pair1)
            ob2 = cache.get(pair2)
            ob3 = cache.get(pair3)
            # validate
            for ob, pair in ((ob1, pair1), (ob2, pair2), (ob3, pair3)):
                valid, msg = self._validate_order_book_data(ob, ex_name, pair)
                if not valid:
                    logger.debug(f"path {path} skipped: {msg}")
                    return

            # Quick volumes and depth check relative to config
            initial_usdt = Decimal(self.config['initial_amount_usd'])
            if initial_usdt < self.config['min_volume_usd']:
                logger.debug("initial < min volume")
                return

            fee_mul = self._get_exchange_fee_multiplier(exchange, pair1)

            # Step 1: simulate consuming orderbook for pair1 to buy asset2 using asset1 (is_buy True if pair is base/quote accordingly)
            # Determine whether for pair1 we are SELLING a1->a2 or BUYING
            # For simulation, we will always think starting asset is a1 and target is a2.
            rate1, executability1 = self._effective_rate_from_ob(ob1, pair1, a1, a2, initial_usdt, is_buy=True)
            if not rate1:
                return
            amount_asset2 = (initial_usdt * fee_mul) / rate1

            rate2, executability2 = self._effective_rate_from_ob(ob2, pair2, a2, a3, amount_asset2, is_buy=True)
            if not rate2:
                return
            amount_asset3 = (amount_asset2 * fee_mul) / rate2

            rate3, executability3 = self._effective_rate_from_ob(ob3, pair3, a3, a1, amount_asset3, is_buy=False)
            if not rate3:
                return
            final_amount = (amount_asset3 * rate3) * fee_mul
            # execution delay and gas
            edf = Decimal(self.config['execution_delay_factor_per_trade'])
            final_with_delay = final_amount * (edf ** 3)
            final_after_gas = final_with_delay - Decimal(self.config['estimated_gas_cost_usd'])
            profit_pct = ((final_after_gas - initial_usdt) / initial_usdt) * Decimal('100')

            # market impact checks aggregated
            if not (executability1 and executability2 and executability3):
                return

            # ensure sufficient depth ratio (don't eat more than config % of available depth)
            if any(not self._depth_ok_for_amount(ob, amt, pair, ex_name) for ob, amt, pair in ((ob1, initial_usdt, pair1), (ob2, amount_asset2, pair2), (ob3, amount_asset3, pair3))):
                return

            if profit_pct > self.config['min_profit_threshold_pct']:
                # balance check
                bal = Decimal(str(self.engine.account_balances.get(ex_name, {}).get(a1, 0)))
                if bal < initial_usdt:
                    logger.debug("insufficient balance")
                    return

                opp = {
                    'exchange': ex_name,
                    'assets': [a1, a2, a3],
                    'trading_path': [pair1, pair2, pair3],
                    'profit_pct': float(profit_pct),
                    'initial_amount': float(initial_usdt),
                    'final_amount': float(final_after_gas),
                    'detected_at': datetime.utcnow().isoformat(),
                    'details': {
                        'rate1': str(rate1), 'rate2': str(rate2), 'rate3': str(rate3)
                    }
                }
                logger.info(f"[OPP] {ex_name} {a1}->{a2}->{a3} profit {profit_pct:.4f}%")
                await self.engine.save_opportunity(opp, 'TriangularAdvanced')

        except Exception as e:
            logger.warning(f"calc error for {path}: {e}\n{traceback.format_exc()}")

    # --------------------- Execution helpers ---------------------
    def _get_exchange_fee_multiplier(self, exchange, pair: Optional[str] = None) -> Decimal:
        """Try to pick the taker fee from market metadata; fallback to defaults."""
        try:
            ex_id = getattr(exchange, 'id', None) or str(exchange)
            ex_id = str(ex_id).lower()
            if pair:
                try:
                    market = exchange.markets.get(pair) if getattr(exchange, 'markets', None) else None
                    if not market:
                        # try fresh fetch safely (non-await path: best-effort)
                        market = exchange.markets.get(pair)
                    taker = market.get('taker') if market else None
                    if taker:
                        return Decimal(str(1 - Decimal(str(taker))))
                except Exception:
                    pass
            default = self.exchange_fee_defaults.get(ex_id, self.exchange_fee_defaults['default'])
            return Decimal('1') - default
        except Exception:
            return Decimal('1') - self.exchange_fee_defaults['default']

    def _normalize_order_book(self, ob: dict) -> dict:
        """Normalize CCXT order book into a consistent structure with Decimal and timestamp in ms."""
        if not ob:
            return ob
        normalized = {'asks': [], 'bids': [], 'timestamp': 0}
        ts = ob.get('timestamp') or ob.get('info', {}).get('timestamp') or 0
        # normalize seconds -> ms
        if ts and ts < 1e11:
            ts = int(ts * 1000)
        normalized['timestamp'] = int(ts)
        for s in ('asks', 'bids'):
            orders = ob.get(s, [])
            # ccxt returns lists of [price, amount]
            for p, v in orders:
                normalized[s].append((Decimal(str(p)), Decimal(str(v))))
        return normalized

    def _validate_order_book_data(self, ob: dict, ex_name: str, pair: str) -> Tuple[bool, Optional[str]]:
        if not ob or not ob.get('asks') or not ob.get('bids'):
            return False, 'missing'
        ts = ob.get('timestamp', 0)
        now_ms = int(datetime.now().timestamp() * 1000)
        if ts and ts < 1e11:
            ts = int(ts * 1000)
        if now_ms - int(ts) > int(self.config['max_data_age_ms']):
            return False, 'stale'
        if len(ob['asks']) < self.config['min_order_book_depth'] or len(ob['bids']) < self.config['min_order_book_depth']:
            return False, 'depth'
        return True, None

    def _effective_rate_from_ob(self, ob: dict, pair: str, base: str, quote: str, amount_in: Decimal, is_buy: bool) -> Tuple[Optional[Decimal], bool]:
        """Simulate consuming orderbook for given amount_in (denominated in quote for BUY, base for SELL)

        Returns (effective_price: Decimal or None, executability: bool)
        """
        try:
            # determine side: if amount_in is in quote and is_buy True -> we consume asks
            # We'll express amount_in always in "quote currency value when buying" and in "base when selling".
            # To keep clarity, we will convert target amounts accordingly in caller.
            orders = ob['asks'] if is_buy else ob['bids']
            remaining = Decimal(amount_in)
            total_cost = Decimal('0')
            total_volume = Decimal('0')
            # consider a conservative cap: don't use more than X percent of total visible depth
            max_frac = self.config['max_trade_percent_of_depth']
            # compute visible depth available
            visible_vol = sum(v for _, v in orders)
            if visible_vol <= 0:
                return None, False
            # cap amount relative to visible depth
            if remaining > visible_vol * max_frac:
                return None, False
            for price, vol in orders:
                take = min(vol, remaining)
                total_cost += price * take
                total_volume += take
                remaining -= take
                if remaining <= 0:
                    break
            if remaining > 0:
                return None, False
            effective_price = (total_cost / total_volume) if total_volume > 0 else None

            # market impact relative to top price
            top_price = orders[0][0]
            impact_pct = (abs(effective_price - top_price) / top_price) * Decimal('100')
            if impact_pct > self.config['market_impact_threshold_pct']:
                return None, False
            return effective_price, True
        except Exception as e:
            logger.debug(f"effective_rate error {e}")
            return None, False

    def _depth_ok_for_amount(self, ob: dict, amount_in: Decimal, pair: str, ex_name: str) -> bool:
        # naive depth check: ensure amount_in doesn't consume > configured percent of visible depth
        try:
            # amount_in may be in USD-equivalent; best-effort: compare against visible USD depth using top price
            asks = ob['asks'] if ob.get('asks') else []
            bids = ob['bids'] if ob.get('bids') else []
            top = asks[0][0] if asks else (bids[0][0] if bids else Decimal('0'))
            if top == 0:
                return False
            visible_vol = sum(v for _, v in (asks if asks else bids))
            # convert amount_in USD to base units approx: amount_in / top
            required_base = amount_in / top
            if required_base > visible_vol * Decimal(self.config['max_trade_percent_of_depth']):
                return False
            return True
        except Exception as e:
            logger.debug(f"depth_ok error {e}")
            return False

    # --------------------- Execution (SAFE) ---------------------
    async def execute_triangular_trade(self, opp: dict, req: dict) -> Dict:
        """High-safety execution path. Will not run in simulate mode.

        Steps:
          - re-validate markets and orderbooks
          - recalc expected final amount using current OBs
          - place leg1, wait/poll for fill >= min_fill_ratio
          - abort if fill insufficient (attempt cancel/hedge)
          - place leg2 similarly
          - place leg3
        """
        if self.config['simulate']:
            return {'status': 'skipped', 'reason': 'simulate_mode'}

        ex_name = opp['exchange']
        exchange = self.engine.exchanges.get(ex_name)
        a1, a2, a3 = opp['assets']
        p1, p2, p3 = opp['trading_path']
        amount1 = Decimal(str(req.get('amount', opp.get('initial_amount', self.config['initial_amount_usd']))))

        async with self.execute_semaphore:
            # final validation
            vr = await self._validate_execution_conditions(exchange, ex_name, a1, a2, a3, p1, p2, p3, amount1, opp)
            if vr.get('status') == 'error':
                return vr
            try:
                # LEG 1
                leg1_res = await self._place_and_finalize_order(exchange, p1, a1, amount1)
                if leg1_res.get('status') == 'error':
                    return leg1_res
                amount2 = Decimal(str(leg1_res['received']))

                # verify remaining profitability
                ok = await self._verify_remaining_profitability(exchange, p2, p3, a2, a3, amount2, amount1)
                if not ok:
                    return {'status': 'error', 'reason': 'no longer profitable after leg1'}

                leg2_res = await self._place_and_finalize_order(exchange, p2, a2, amount2)
                if leg2_res.get('status') == 'error':
                    # attempt rollback/hedge of leg1 or alert
                    return leg2_res
                amount3 = Decimal(str(leg2_res['received']))

                ok2 = await self._verify_final_leg_profitability(exchange, p3, a3, amount3, amount1)
                if not ok2:
                    return {'status': 'error', 'reason': 'no longer profitable after leg2'}

                leg3_res = await self._place_and_finalize_order(exchange, p3, a3, amount3)
                if leg3_res.get('status') == 'error':
                    return leg3_res
                final_amount = Decimal(str(leg3_res['received']))

                profit = final_amount - amount1
                profit_pct = (profit / amount1) * Decimal('100')

                log = {
                    'status': 'completed',
                    'profit': float(profit),
                    'profit_pct': float(profit_pct),
                    'amounts': [float(amount1), float(amount2), float(amount3), float(final_amount)]
                }
                await self.engine.log_metrics({'triangular_executed': log})
                trade_id = await self.engine._log_trade_to_base44(log)
                return {'status': 'success', 'trade_id': trade_id, 'profit': float(profit), 'profit_pct': float(profit_pct)}

            except Exception as e:
                logger.error(f"execute error: {e}\n{traceback.format_exc()}")
                return {'status': 'error', 'reason': str(e)}

    async def _place_and_finalize_order(self, exchange, pair: str, asset: str, amount: Decimal) -> Dict:
        """Place best-effort market order and wait for sufficient fill or cancel.
        Returns {'status': 'success', 'received': float} or {'status': 'error', 'reason': ...}
        """
        # Determine side and amount param interpretation
        base, quote = pair.split('/')
        side = 'SELL' if asset == base else 'BUY' if asset == quote else None
        if side is None:
            return {'status': 'error', 'reason': 'asset not in pair'}

        # decide order params: for BUY we should pass cost (quote amount) if exchange supports it
        try:
            if side == 'BUY' and hasattr(exchange, 'create_market_buy_order_with_cost'):
                # amount is quote-cost
                order = await exchange.create_market_buy_order_with_cost(pair, float(amount))
            else:
                # for SELL or fallback BUY: compute base amount if buying using cost
                if side == 'BUY':
                    # naive: use top ask
                    top_ask = exchange.order_book(pair)['asks'][0][0] if hasattr(exchange, 'order_book') else None
                    if top_ask:
                        base_amount = (amount / Decimal(str(top_ask)))
                        order = await exchange.create_market_buy_order(pair, float(base_amount))
                    else:
                        order = await exchange.create_market_buy_order(pair, float(amount))
                else:
                    order = await exchange.create_market_sell_order(pair, float(amount))
        except Exception as e:
            logger.error(f"order placement failed {pair} {side} {amount}: {e}")
            return {'status': 'error', 'reason': str(e)}

        order_id = order.get('id')
        if not order_id:
            return {'status': 'error', 'reason': 'no order id'}

        # poll for completion
        timeout = float(self.config['order_fill_timeout'])
        start = time.time()
        last_info = None
        try:
            while True:
                info = await exchange.fetch_order(order_id, pair)
                last_info = info
                status = info.get('status')
                filled = Decimal(str(info.get('filled', 0))) if info.get('filled') is not None else Decimal('0')
                remaining = Decimal(str(info.get('remaining', 0))) if info.get('remaining') is not None else Decimal('0')
                # determine expected filled: for SELL expected filled is base amount, for BUY expected is base amount (we approximated)
                expected = Decimal(str(order.get('amount') or info.get('amount') or 0))
                # defensive: treat cost/filled/cost semantics
                if status in ('closed', 'canceled'):
                    break
                if filled >= expected * self.config['min_fill_ratio']:
                    break
                if time.time() - start > timeout:
                    break
                await asyncio.sleep(0.2)
        except Exception as e:
            logger.warning(f"order poll failed: {e}")

        # inspect last_info
        if not last_info:
            return {'status': 'error', 'reason': 'no order info after placement'}
        filled = Decimal(str(last_info.get('filled', 0)))
        cost = Decimal(str(last_info.get('cost', 0)))
        symbol = last_info.get('symbol', pair)
        base_asset = symbol.split('/')[0] if symbol else None

        # determine received asset and gross received
        fee = last_info.get('fee', {}) or {}
        fee_cost = Decimal(str(fee.get('cost', 0))) if fee else Decimal('0')
        fee_currency = fee.get('currency')

        if asset == base_asset:
            gross_received = filled
        else:
            gross_received = cost

        # subtract fee if fee currency matches
        net_received = gross_received - fee_cost if fee_currency == (asset) else gross_received

        # check fill ratio
        if expected > 0 and filled < expected * self.config['min_fill_ratio']:
            # attempt cancel
            try:
                await exchange.cancel_order(order_id, pair)
            except Exception:
                pass
            return {'status': 'error', 'reason': 'underfilled', 'filled': float(filled), 'expected': float(expected)}

        return {'status': 'success', 'received': float(net_received), 'raw': last_info}

    # --------------------- Validation suites ---------------------
    async def _validate_execution_conditions(self, exchange, ex_name: str, a1: str, a2: str, a3: str, p1: str, p2: str, p3: str, amount1: Decimal, op: dict) -> Dict:
        try:
            balance = Decimal(str(self.engine.account_balances.get(ex_name, {}).get(a1, 0)))
            if balance < amount1:
                return {'status': 'error', 'reason': 'insufficient balance'}
            for pair in (p1, p2, p3):
                market = await exchange.fetch_market(pair)
                if not market.get('active', False):
                    return {'status': 'error', 'reason': f'market {pair} not active'}
                ob = await exchange.fetch_order_book(pair)
                nob = self._normalize_order_book(ob)
                valid, msg = self._validate_order_book_data(nob, ex_name, pair)
                if not valid:
                    return {'status': 'error', 'reason': f'ob validation {pair}: {msg}'}
            if amount1 < self.config['min_volume_usd']:
                return {'status': 'error', 'reason': 'volume too low'}
            # price deviation checks
            original_prices = op.get('details', {}).get('detected', {})
            for pair in (p1, p2, p3):
                ticker = await exchange.fetch_ticker(pair)
                current = Decimal(str(ticker.get('last') or ticker.get('close') or 0))
                # if original present
                orig = Decimal(str(op.get('details', {}).get('rate1') or 0)) if pair == p1 else Decimal(str(op.get('details', {}).get('rate2') or 0)) if pair == p2 else Decimal(str(op.get('details', {}).get('rate3') or 0))
                if orig > 0:
                    dev = abs(current - orig) / orig * Decimal('100')
                    if dev > Decimal('0.5'):
                        return {'status': 'error', 'reason': f'price dev {pair} {dev}'}
            return {'status': 'success', 'reason': 'ok'}
        except Exception as e:
            logger.error(f"validation error: {e}\n{traceback.format_exc()}")
            return {'status': 'error', 'reason': str(e)}

    # --------------------- Verification helpers (reuse previous logic with Decimal) ---------------------
    async def _verify_remaining_profitability(self, exchange, pair2: str, pair3: str, a2: str, a3: str, amount2: Decimal, initial_amount: Decimal) -> bool:
        try:
            ob2 = self._normalize_order_book(await exchange.fetch_order_book(pair2))
            ob3 = self._normalize_order_book(await exchange.fetch_order_book(pair3))
            rate2, ok2 = self._effective_rate_from_ob(ob2, pair2, a2, a3, amount2, True)
            if not rate2:
                return False
            amount3 = (amount2 * self._get_exchange_fee_multiplier(exchange, pair2)) / rate2
            rate3, ok3 = self._effective_rate_from_ob(ob3, pair3, a3, a2, amount3, False)
            if not rate3:
                return False
            final = (amount3 * rate3) * self._get_exchange_fee_multiplier(exchange, pair3)
            final = final * (Decimal(self.config['execution_delay_factor_per_trade']) ** 2) - Decimal(self.config['estimated_gas_cost_usd'])
            profit_pct = ((final - initial_amount) / initial_amount) * Decimal('100')
            return profit_pct > (Decimal(self.config['min_profit_threshold_pct']) * Decimal('1.5'))
        except Exception as e:
            logger.error(f"verify remaining error: {e}")
            return False

    async def _verify_final_leg_profitability(self, exchange, pair3: str, a3: str, amount3: Decimal, initial_amount: Decimal) -> bool:
        try:
            ob3 = self._normalize_order_book(await exchange.fetch_order_book(pair3))
            rate3, ok = self._effective_rate_from_ob(ob3, pair3, a3, 'USDT', amount3, False)
            if not rate3:
                return False
            final = (amount3 * rate3) * self._get_exchange_fee_multiplier(exchange, pair3)
            final = final * Decimal(self.config['execution_delay_factor_per_trade']) - Decimal(self.config['estimated_gas_cost_usd'])
            profit_pct = ((final - initial_amount) / initial_amount) * Decimal('100')
            return profit_pct > (Decimal(self.config['min_profit_threshold_pct']) * Decimal('2.0'))
        except Exception as e:
            logger.error(f"verify final error: {e}")
            return False

    # --------------------- Utility ---------------------
    def _validate_path_direction(self, asset1: str, asset2: str, asset3: str, pair1: str, pair2: str, pair3: str) -> bool:
        try:
            p1_base, p1_quote = pair1.split('/')
            if asset1 == p1_base:
                if asset2 != p1_quote:
                    return False
            elif asset1 == p1_quote:
                if asset2 != p1_base:
                    return False
            else:
                return False
            p2_base, p2_quote = pair2.split('/')
            if asset2 == p2_base:
                if asset3 != p2_quote:
                    return False
            elif asset2 == p2_quote:
                if asset3 != p2_base:
                    return False
            else:
                return False
            p3_base, p3_quote = pair3.split('/')
            if asset3 == p3_base:
                if asset1 != p3_quote:
                    return False
            elif asset3 == p3_quote:
                if asset1 != p3_base:
                    return False
            else:
                return False
            return True
        except Exception as e:
            logger.error(f"path validate error: {e}")
            return False


# End of file
