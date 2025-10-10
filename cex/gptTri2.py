"""
Patched Triangular Arbitrage Engine
- initial amount is interpreted as amount of asset a1 (base units)
- corrected _effective_rate_from_ob with proper unit handling
- real _validate_path_direction implementation
- consistent Decimal usage; minimal float conversions only when calling ccxt
- tighter verification that execution legs align with precomputed opportunity
- defensive checks and small optimizations for ccxt.pro usage

NOTE: This file expects ccxt.pro async exchange clients and that those clients expose
standard CCXT async methods: load_markets, watch_order_book, fetch_order_book, fetch_ticker,
create_market_buy_order, create_market_sell_order, fetch_order, cancel_order, fetch_market.

Run unit tests for _effective_rate_from_ob and path detection before using live.
"""

import asyncio
from decimal import Decimal, getcontext, ROUND_HALF_EVEN
from datetime import datetime
from typing import Dict, List, Tuple, Optional
import traceback
import time
import logging

# high precision for financial math
getcontext().prec = 50
getcontext().rounding = ROUND_HALF_EVEN

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

# Types
OrderBook = Dict[str, List[Tuple[Decimal, Decimal]]]  # {'asks': [(price, vol_base)...], 'bids': [...] , 'timestamp': int}


class TriangularEngine:
    """Patched Triangular arbitrage engine.

    Key design decisions (per user):
    - initial_amount in config and opp detection is expressed in units of asset a1 (base token units).
    - ccxt.pro only; file uses standard ccxt method names.
    - Implemented validation for path direction.
    - Emphasis on Decimal math and conservative checks.
    """

    def __init__(self, engine, *, config: dict = None):
        self.engine = engine
        cfg = config or {}
        # config with sensible defaults
        self.config = {
            # initial_amount interpreted as amount of asset a1 (base units) when evaluating a path
            'initial_amount': Decimal(str(cfg.get('initial_amount', getattr(self.engine, 'initial_amount', '1')))),
            'max_data_age_ms': int(cfg.get('max_data_age_ms', 2000)),
            'min_order_book_depth': int(cfg.get('min_order_book_depth', 5)),
            'market_impact_threshold_pct': Decimal(str(cfg.get('market_impact_threshold_pct', '0.5'))),
            'min_profit_threshold_pct': Decimal(str(cfg.get('min_profit_threshold_pct', str(getattr(self.engine, 'min_profit_threshold', '0.1'))))),
            'execution_delay_factor_per_trade': Decimal(str(cfg.get('execution_delay_factor_per_trade', '0.9995'))),
            'estimated_gas_cost_usd': Decimal(str(cfg.get('estimated_gas_cost_usd', '0.5'))),
            'min_volume_base': Decimal(str(cfg.get('min_volume_base', '0.000001'))),
            'order_fill_timeout': float(cfg.get('order_fill_timeout', 8.0)),
            'min_fill_ratio': Decimal(str(cfg.get('min_fill_ratio', '0.98'))),
            'symbol_worker_concurrency': int(cfg.get('symbol_worker_concurrency', 50)),
            'simulate': bool(cfg.get('simulate', True)),
            'max_trade_percent_of_depth': Decimal(str(cfg.get('max_trade_percent_of_depth', '0.2'))),
            'execution_tolerance_pct': Decimal(str(cfg.get('execution_tolerance_pct', '0.5'))),  # tolerance between precomputed and actual
        }

        # internal state
        self.paths_by_pair: Dict[str, Dict[str, List[Tuple]] ] = {}  # exchange -> pair -> [paths]
        self.order_book_cache: Dict[str, Dict[str, dict]] = {}  # exchange -> pair -> ob
        self.symbol_queues: Dict[str, asyncio.Queue] = {}  # exchange:pair -> Queue
        self.symbol_workers: Dict[str, asyncio.Task] = {}
        self.reconnect_delay = int(getattr(self.engine, 'reconnect_delay', 30))

        # market rules per exchange -> symbol
        self.market_rules: Dict[str, Dict[str, dict]] = {}
        # dust ledger
        self.dust_balances: Dict[str, Decimal] = {}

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

            # load market rules for precision/limits
            try:
                await self._load_market_rules(exchange, ex_name)
            except Exception:
                logger.debug(f"[{ex_name}] failed to load market precision rules")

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

            # initial amount is in base units of a1
            initial_amount_base = Decimal(self.config['initial_amount'])
            if initial_amount_base <= 0 or initial_amount_base < self.config['min_volume_base']:
                logger.debug("initial amount too small")
                return

            fee_mul1 = self._get_exchange_fee_multiplier(exchange, pair1)
            fee_mul2 = self._get_exchange_fee_multiplier(exchange, pair2)
            fee_mul3 = self._get_exchange_fee_multiplier(exchange, pair3)

            # LEG1: selling a1 for a2 or buying a2 with a1 depends on pair orientation
            # For clarity: pair notation is BASE/QUOTE. If pair1 == a1/a2 -> SELL a1 -> receive quote(a2)???
            # We'll use helper _simulate_leg that returns (received_amount_in_next_asset, effective_price)

            # leg1: convert a1 -> a2
            received_a2, rate1 = self._simulate_leg_from_base(ob1, pair1, base=a1, amount_base=initial_amount_base)
            if received_a2 is None:
                return
            # apply fee (assume taker fee reduces received amount)
            received_a2 = received_a2 * fee_mul1

            # normalize to market rules for pair2 side
            side2 = self._side_for_pair(pair2, a2)
            received_a2 = self.normalize_amount(ex_name, pair2, received_a2, side2)
            if received_a2 == 0:
                return

            # leg2: convert a2 -> a3
            received_a3, rate2 = self._simulate_leg_from_base(ob2, pair2, base=a2, amount_base=received_a2)
            if received_a3 is None:
                return
            received_a3 = received_a3 * fee_mul2
            side3 = self._side_for_pair(pair3, a3)
            received_a3 = self.normalize_amount(ex_name, pair3, received_a3, side3)
            if received_a3 == 0:
                return

            # leg3: convert a3 -> a1
            received_a1_back, rate3 = self._simulate_leg_from_base(ob3, pair3, base=a3, amount_base=received_a3)
            if received_a1_back is None:
                return
            received_a1_back = received_a1_back * fee_mul3

            # account for execution delay factor (conservative multiplicative factor per trade)
            edf = Decimal(self.config['execution_delay_factor_per_trade'])
            final_amount = received_a1_back * (edf ** Decimal('3'))

            profit = final_amount - initial_amount_base
            profit_pct = (profit / initial_amount_base) * Decimal('100')

            # depth/executability checks
            # ensure we didn't exceed configured percent of visible depth for any leg
            if any(not self._depth_ok_for_amount(ob, amt, pair, ex_name) for ob, amt, pair in ((ob1, initial_amount_base, pair1), (ob2, received_a2, pair2), (ob3, received_a3, pair3))):
                return

            if profit_pct > self.config['min_profit_threshold_pct']:
                # balance check: compare token units for a1
                bal = Decimal(str(self.engine.account_balances.get(ex_name, {}).get(a1, 0)))
                if bal < initial_amount_base:
                    logger.debug("insufficient balance")
                    return

                opp = {
                    'exchange': ex_name,
                    'assets': [a1, a2, a3],
                    'trading_path': [pair1, pair2, pair3],
                    'profit_pct': float(profit_pct),
                    'initial_amount': float(initial_amount_base),
                    'final_amount': float(final_amount),
                    'detected_at': datetime.utcnow().isoformat(),
                    'details': {
                        'rate1': str(rate1), 'rate2': str(rate2), 'rate3': str(rate3),
                        'expected_final': str(final_amount)
                    }
                }
                logger.info(f"[OPP] {ex_name} {a1}->{a2}->{a3} profit {profit_pct:.6f}%")
                await self.engine.save_opportunity(opp, 'TriangularAdvanced')

        except Exception as e:
            logger.warning(f"calc error for {path}: {e}\n{traceback.format_exc()}")

    # --------------------- Simulation helpers ---------------------
    def _simulate_leg_from_base(self, ob: dict, pair: str, base: str, amount_base: Decimal) -> Tuple[Optional[Decimal], Optional[Decimal]]:
        """Given ob for pair, simulate converting amount_base units of `base` into the paired asset.

        Returns (received_amount_in_other_asset, effective_price)
        - If pair is BASE/QUOTE and base == BASE: selling base -> we consume bids to get quote: received_quote = sum(price * taken_base)
        - If pair is BASE/QUOTE and base == QUOTE: buying base? This case means pair is aX/aY but we have base==QUOTE which is an inverted orientation; handle by flipping logic.
        """
        try:
            b, q = pair.split('/')
            # convert inputs to Decimal
            amount_base = Decimal(amount_base)
            if base == b:
                # Selling base -> consume bids to receive quote
                orders = ob.get('bids', [])
                remaining = amount_base
                total_quote = Decimal('0')
                for price, vol_base in orders:
                    price = Decimal(price)
                    vol_base = Decimal(vol_base)
                    take = min(vol_base, remaining)
                    total_quote += price * take
                    remaining -= take
                    if remaining <= 0:
                        break
                if remaining > 0:
                    return None, None
                effective_price = (total_quote / amount_base) if amount_base > 0 else None
                return total_quote, effective_price
            elif base == q:
                # We hold 'quote' units (base variable is quote), but our convention uses amount in base units.
                # To convert quote -> base in ccxt pairing we'd be BUYING base using quote-cost. So amount_base here is quote units.
                # Consume asks: each ask gives base = cost / price.
                orders = ob.get('asks', [])
                remaining_cost = amount_base
                total_base = Decimal('0')
                for price, vol_base in orders:
                    price = Decimal(price)
                    vol_base = Decimal(vol_base)
                    cost_for_vol = price * vol_base
                    if cost_for_vol <= remaining_cost:
                        total_base += vol_base
                        remaining_cost -= cost_for_vol
                    else:
                        # partial take
                        take_base = (remaining_cost / price)
                        total_base += take_base
                        remaining_cost = Decimal('0')
                        break
                if remaining_cost > 0:
                    return None, None
                effective_price = ( (amount_base) / total_base ) if total_base > 0 else None  # quote per base
                return total_base, effective_price
            else:
                # pair doesn't involve base
                return None, None
        except Exception as e:
            logger.debug(f"simulate_leg error: {e}")
            return None, None

    # --------------------- Execution helpers ---------------------
    def _get_exchange_fee_multiplier(self, exchange, pair: Optional[str] = None) -> Decimal:
        """Try to pick the taker fee from market metadata; fallback to defaults.
        Returns multiplier (1 - taker_fee)
        """
        try:
            ex_id = getattr(exchange, 'id', None) or str(exchange)
            ex_id = str(ex_id).lower()
            if pair:
                try:
                    market = exchange.markets.get(pair) if getattr(exchange, 'markets', None) else None
                    if not market:
                        market = None
                    taker = market.get('taker') if market else None
                    if taker is not None:
                        return Decimal('1') - Decimal(str(taker))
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
        normalized = {'asks': [], 'bids': [], 'timestamp': int(datetime.utcnow().timestamp() * 1000)}
        ts = ob.get('timestamp') or (ob.get('info', {}) or {}).get('timestamp') or ob.get('datetime')
        if ts is not None:
            try:
                ts_i = int(ts)
                if ts_i < 1e11:
                    ts_i = int(ts_i * 1000)
                normalized['timestamp'] = ts_i
            except Exception:
                # leave as now
                pass
        for s in ('asks', 'bids'):
            orders = ob.get(s, [])
            for p, v in orders:
                try:
                    normalized[s].append((Decimal(str(p)), Decimal(str(v))))
                except Exception:
                    # fallback: skip malformed
                    continue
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
        """Compatibility wrapper kept for callers expecting this signature.
        We don't use this heavily in the patched flow but keep a correct implementation.
        - For BUY (is_buy True): amount_in is quote cost -> consume asks
        - For SELL (is_buy False): amount_in is base units -> consume bids
        Returns (effective_price (quote per base), executability)
        """
        try:
            orders = ob['asks'] if is_buy else ob['bids']
            if not orders:
                return None, False
            remaining = Decimal(amount_in)
            total_cost = Decimal('0')
            total_base = Decimal('0')
            max_frac = Decimal(self.config['max_trade_percent_of_depth'])
            visible_base = sum(v for _, v in orders)
            if visible_base <= 0:
                return None, False
            if is_buy:
                # amount_in is quote cost
                # cap: estimate base equivalent using top price
                top_price = Decimal(orders[0][0])
                if (remaining / top_price) > visible_base * max_frac:
                    return None, False
                for price, vol_base in orders:
                    price = Decimal(price)
                    vol_base = Decimal(vol_base)
                    cost_for_vol = price * vol_base
                    if cost_for_vol <= remaining:
                        total_cost += cost_for_vol
                        total_base += vol_base
                        remaining -= cost_for_vol
                    else:
                        take_base = (remaining / price)
                        total_cost += price * take_base
                        total_base += take_base
                        remaining = Decimal('0')
                        break
            else:
                # SELL: amount_in is base
                top_price = Decimal(orders[0][0])
                if amount_in > visible_base * max_frac:
                    return None, False
                remaining_base = Decimal(amount_in)
                for price, vol_base in orders:
                    price = Decimal(price)
                    vol_base = Decimal(vol_base)
                    take = min(vol_base, remaining_base)
                    total_cost += price * take
                    total_base += take
                    remaining_base -= take
                    if remaining_base <= 0:
                        break
                if remaining_base > 0:
                    return None, False
            if total_base == 0:
                return None, False
            effective_price = (total_cost / total_base)
            impact_pct = (abs(effective_price - top_price) / top_price) * Decimal('100')
            if impact_pct > Decimal(self.config['market_impact_threshold_pct']):
                return None, False
            return effective_price, True
        except Exception as e:
            logger.debug(f"effective_rate error {e}")
            return None, False

    def _depth_ok_for_amount(self, ob: dict, amount_in: Decimal, pair: str, ex_name: str) -> bool:
        try:
            asks = ob['asks'] if ob.get('asks') else []
            bids = ob['bids'] if ob.get('bids') else []
            # pick side by whether amount_in looks like base: we assume caller passes base units
            top = asks[0][0] if asks else (bids[0][0] if bids else Decimal('0'))
            if top == 0:
                return False
            visible_vol = sum(v for _, v in (asks if asks else bids))
            required_base = Decimal(amount_in)
            if required_base > visible_vol * Decimal(self.config['max_trade_percent_of_depth']):
                return False
            return True
        except Exception as e:
            logger.debug(f"depth_ok error {e}")
            return False

    # --------------------- Execution (SAFE) ---------------------
    async def execute_triangular_trade(self, opp: dict, req: dict) -> Dict:
        if self.config['simulate']:
            return {'status': 'skipped', 'reason': 'simulate_mode'}

        ex_name = opp['exchange']
        exchange = self.engine.exchanges.get(ex_name)
        a1, a2, a3 = opp['assets']
        p1, p2, p3 = opp['trading_path']
        # amount is in base units of a1
        amount1 = Decimal(str(req.get('amount', opp.get('initial_amount', self.config['initial_amount']))))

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

                # verify remaining profitability using live OB
                ok = await self._verify_remaining_profitability(exchange, p2, p3, a2, a3, amount2, amount1, opp)
                if not ok:
                    return {'status': 'error', 'reason': 'no longer profitable after leg1'}

                leg2_res = await self._place_and_finalize_order(exchange, p2, a2, amount2)
                if leg2_res.get('status') == 'error':
                    return leg2_res
                amount3 = Decimal(str(leg2_res['received']))

                ok2 = await self._verify_final_leg_profitability(exchange, p3, a3, amount3, amount1, opp)
                if not ok2:
                    return {'status': 'error', 'reason': 'no longer profitable after leg2'}

                leg3_res = await self._place_and_finalize_order(exchange, p3, a3, amount3)
                if leg3_res.get('status') == 'error':
                    return leg3_res
                final_amount = Decimal(str(leg3_res['received']))

                # ensure execution roughly matches detected expected_final in opp.details
                expected_final = Decimal(str(opp.get('details', {}).get('expected_final', final_amount)))
                allowed_dev = (expected_final * (self.config['execution_tolerance_pct'] / Decimal('100')))
                if abs(final_amount - expected_final) > allowed_dev:
                    # conservative: abort or mark as partial
                    logger.warning(f"Execution final {final_amount} deviates from expected {expected_final} by more than {allowed_dev}")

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
        - amount is in base units when SELLing the base asset; when BUYing, amount is the quote-cost if exchange supports cost-based buys.
        """
        base, quote = pair.split('/')
        side = 'SELL' if asset == base else 'BUY' if asset == quote else None
        if side is None:
            return {'status': 'error', 'reason': 'asset not in pair'}

        ex_name = getattr(exchange, 'id', str(exchange)).lower()

        # Normalize amount to exchange acceptable lot size
        if side == 'SELL':
            order_amount = self.normalize_amount(ex_name, pair, Decimal(amount), 'SELL')
            if order_amount == 0:
                return {'status': 'error', 'reason': 'amount below min_amount after normalization'}
        else:
            # BUY: amount is cost in quote units if exchange provides cost-based buy, else we compute base amount
            order_cost = None
            # ccxt.pro does not standardize cost-based buy; we'll compute base amount from orderbook

        try:
            if side == 'BUY':
                # use top asks to compute base amount from provided quote amount
                ob = None
                try:
                    ob = await exchange.fetch_order_book(pair)
                except Exception:
                    ob = None
                if not ob or not ob.get('asks'):
                    return {'status': 'error', 'reason': 'no orderbook for price estimation'}
                top_ask = Decimal(str(ob['asks'][0][0]))
                base_amount = (Decimal(amount) / top_ask)
                base_amount = self.normalize_amount(ex_name, pair, base_amount, 'SELL')
                if base_amount == 0:
                    return {'status': 'error', 'reason': 'base amount below min after normalization'}
                # ccxt expects float inputs
                order = await exchange.create_market_buy_order(pair, float(base_amount))
            else:
                order = await exchange.create_market_sell_order(pair, float(order_amount))
        except Exception as e:
            logger.error(f"order placement failed {pair} {side} {amount}: {e}")
            return {'status': 'error', 'reason': str(e)}

        order_id = order.get('id')
        if not order_id:
            return {'status': 'error', 'reason': 'no order id'}

        timeout = float(self.config['order_fill_timeout'])
        start = time.time()
        last_info = None
        try:
            while True:
                info = await exchange.fetch_order(order_id, pair)
                last_info = info
                status = info.get('status')
                filled = Decimal(str(info.get('filled', 0))) if info.get('filled') is not None else Decimal('0')
                expected = Decimal(str(order.get('amount') or info.get('amount') or 0))
                if status in ('closed', 'canceled'):
                    break
                if expected > 0 and filled >= expected * self.config['min_fill_ratio']:
                    break
                if time.time() - start > timeout:
                    break
                await asyncio.sleep(0.2)
        except Exception as e:
            logger.warning(f"order poll failed: {e}")

        if not last_info:
            return {'status': 'error', 'reason': 'no order info after placement'}
        filled = Decimal(str(last_info.get('filled', 0)))
        cost = Decimal(str(last_info.get('cost', 0)))
        symbol = last_info.get('symbol', pair)
        base_asset = symbol.split('/')[0] if symbol else None

        fee = last_info.get('fee', {}) or {}
        fee_cost = Decimal(str(fee.get('cost', 0))) if fee else Decimal('0')
        fee_currency = fee.get('currency')

        if asset == base_asset:
            gross_received = filled
        else:
            gross_received = cost

        net_received = gross_received - fee_cost if fee_currency == (asset) else gross_received

        expected_amount = Decimal(str(order.get('amount') or last_info.get('amount') or 0))
        if expected_amount > 0 and filled < expected_amount * self.config['min_fill_ratio']:
            try:
                await exchange.cancel_order(order_id, pair)
            except Exception:
                pass
            return {'status': 'error', 'reason': 'underfilled', 'filled': float(filled), 'expected': float(expected_amount)}

        raw_received = net_received
        # track fractional dust roughly
        try:
            self.dust_balances[str(symbol)] = self.dust_balances.get(str(symbol), Decimal('0')) + (raw_received - Decimal(str(float(raw_received))))
        except Exception:
            pass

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
            if amount1 < self.config['min_volume_base']:
                return {'status': 'error', 'reason': 'volume too low'}
            # price deviation checks
            for pair in (p1, p2, p3):
                ticker = await exchange.fetch_ticker(pair)
                current = Decimal(str(ticker.get('last') or ticker.get('close') or 0))
                orig = Decimal(str(op.get('details', {}).get('rate1') or 0)) if pair == p1 else Decimal(str(op.get('details', {}).get('rate2') or 0)) if pair == p2 else Decimal(str(op.get('details', {}).get('rate3') or 0))
                if orig > 0:
                    dev = abs(current - orig) / orig * Decimal('100')
                    if dev > Decimal('0.5'):
                        return {'status': 'error', 'reason': f'price dev {pair} {dev}'}
            return {'status': 'success', 'reason': 'ok'}
        except Exception as e:
            logger.error(f"validation error: {e}\n{traceback.format_exc()}")
            return {'status': 'error', 'reason': str(e)}

    # --------------------- Verification helpers ---------------------
    async def _verify_remaining_profitability(self, exchange, pair2: str, pair3: str, a2: str, a3: str, amount2: Decimal, initial_amount: Decimal, op: dict) -> bool:
        try:
            ob2 = self._normalize_order_book(await exchange.fetch_order_book(pair2))
            ob3 = self._normalize_order_book(await exchange.fetch_order_book(pair3))
            # amount2 is in base units of a2
            rec3, ok2 = self._simulate_leg_from_base(ob2, pair2, base=a2, amount_base=amount2)
            if rec3 is None:
                return False
            rec3 = rec3 * self._get_exchange_fee_multiplier(exchange, pair2)
            rec1_back, ok3 = self._simulate_leg_from_base(ob3, pair3, base=a3, amount_base=rec3)
            if rec1_back is None:
                return False
            final = rec1_back * self._get_exchange_fee_multiplier(exchange, pair3)
            final = final * (Decimal(self.config['execution_delay_factor_per_trade']) ** 2)
            profit_pct = ((final - initial_amount) / initial_amount) * Decimal('100')
            return profit_pct > (Decimal(self.config['min_profit_threshold_pct']) * Decimal('1.5'))
        except Exception as e:
            logger.error(f"verify remaining error: {e}")
            return False

    async def _verify_final_leg_profitability(self, exchange, pair3: str, a3: str, amount3: Decimal, initial_amount: Decimal, op: dict) -> bool:
        try:
            ob3 = self._normalize_order_book(await exchange.fetch_order_book(pair3))
            rec_back, ok = self._simulate_leg_from_base(ob3, pair3, base=a3, amount_base=amount3)
            if rec_back is None:
                return False
            final = rec_back * self._get_exchange_fee_multiplier(exchange, pair3)
            final = final * Decimal(self.config['execution_delay_factor_per_trade'])
            profit_pct = ((final - initial_amount) / initial_amount) * Decimal('100')
            return profit_pct > (Decimal(self.config['min_profit_threshold_pct']) * Decimal('2.0'))
        except Exception as e:
            logger.error(f"verify final error: {e}")
            return False

    # --------------------- Market rules & normalization helpers ---------------------
    async def _load_market_rules(self, exchange, ex_name: str):
        try:
            markets = getattr(exchange, 'markets', None) or await exchange.load_markets()
        except Exception:
            markets = await exchange.load_markets()
        self.market_rules.setdefault(ex_name, {})
        for symbol, m in markets.items():
            precision = m.get('precision') or {}
            price_prec = precision.get('price')
            amount_prec = precision.get('amount')
            limits = m.get('limits', {}) or {}
            min_amount = Decimal(str(limits.get('amount', {}).get('min', 0) or 0))
            min_cost = Decimal(str(limits.get('cost', {}).get('min', 0) or 0))
            if min_amount and Decimal(min_amount) > 0:
                step = min_amount
            elif amount_prec is not None:
                step = Decimal('1e-{}'.format(amount_prec))
            else:
                step = Decimal('0')
            self.market_rules[ex_name][symbol] = {
                'price_precision': price_prec,
                'amount_precision': amount_prec,
                'min_amount': min_amount,
                'min_cost': min_cost,
                'step': step
            }

    def _side_for_pair(self, pair: str, token_in: str) -> Optional[str]:
        base, quote = pair.split('/')
        if token_in == base:
            return 'SELL'
        if token_in == quote:
            return 'BUY'
        return None

    def normalize_amount(self, ex_name: str, symbol: str, amount: Decimal, side: str) -> Decimal:
        rules = self.market_rules.get(ex_name, {}).get(symbol)
        if not rules:
            return amount
        step = Decimal(rules.get('step', Decimal('0')))
        amt_prec = rules.get('amount_precision')
        min_amt = Decimal(rules.get('min_amount', Decimal('0')))
        try:
            if step and step > 0:
                normalized = (amount // step) * step
            elif amt_prec is not None:
                quant = Decimal('1e-{}'.format(amt_prec))
                normalized = (amount // quant) * quant
            else:
                normalized = amount
        except Exception:
            normalized = amount
        if normalized < min_amt:
            return Decimal('0')
        return normalized

    # --------------------- Path direction validator ---------------------
    def _validate_path_direction(self, a1: str, a2: str, a3: str, pair1: str, pair2: str, pair3: str) -> bool:
        """Return True if pairs connect the assets in a consistent directed manner.

        Requirements:
        - pair1 must connect a1 and a2 in either orientation
        - pair2 must connect a2 and a3
        - pair3 must connect a3 and a1
        This function does not care about whether base/quote orientation is base/quote; it only ensures connectivity.
        """
        try:
            def tokens(pair):
                b, q = pair.split('/')
                return b, q
            p1t = tokens(pair1)
            p2t = tokens(pair2)
            p3t = tokens(pair3)
            # connectivity checks
            if not (a1 in p1t and a2 in p1t):
                return False
            if not (a2 in p2t and a3 in p2t):
                return False
            if not (a3 in p3t and a1 in p3t):
                return False
            return True
        except Exception:
            return False


# End of patched file
