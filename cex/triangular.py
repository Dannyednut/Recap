import asyncio
import ccxt.pro as ccxt
from datetime import datetime

from .engine import Engine, logger
from .models import TradeResult, Opportunity

from typing import Dict, List, Optional
from decimal import Decimal, getcontext
import traceback
import math

getcontext().prec = 60


class Triangular:

    def __init__(self, engine: Engine):
        self.engine = engine
        self.paths_by_pair = {}
        self.order_book_cache = {}
        self.reconnect_delay = int(self.engine.reconnect_delay or 30)
        # Exchange fee tiers mapping for dynamic fee calculation
        self.exchange_fees = {
            'binance': 0.001,    # 0.1% standard fee
            'kucoin': 0.001,     # 0.1% standard fee
            'okx': 0.0008,       # 0.08% standard fee
            'bybit': 0.001,      # 0.1% standard fee
            'huobi': 0.002,      # 0.2% standard fee
            'gate': 0.002,       # 0.2% standard fee
            'default': 0.002     # Default 0.2% fee for unknown exchanges
        }
        # Maximum age for orderbook data in milliseconds
        self.max_data_age_ms = 2000  # 2 seconds
        # Minimum order book depth required for valid calculations
        self.min_order_book_depth = 3
        # Market impact threshold (in percentage)
        self.market_impact_threshold = Decimal('0.5')  # 0.5%

    async def start_ops(self):
        """Orchestrates the setup and launch of perpetual scanner tasks for each exchange."""
        logger.info("Starting triangular opportunity scanning...")
        tasks = []

        for exchange_name, exchange in self.engine.exchanges.items():
            task = asyncio.create_task(self.exchange_scanner_loop(exchange_name, exchange))
            tasks.append(task)

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        else:
            logger.warning("No exchanges available for triangular scanning")

    async def exchange_scanner_loop(self, exchange_name: str, exchange: ccxt.Exchange):
        """The main perpetual loop for a single exchange with improved error handling."""
        logger.info(f"[{exchange_name}] Initializing triangular scanner...")

        all_paths = await self._generate_triangular_paths(exchange)
        if not all_paths:
            logger.warning(f"[{exchange_name}] No triangular paths found. Stopping scanner.")
            return

        unique_symbols = self._build_path_lookup_map(exchange_name, all_paths)
        logger.info(f"[{exchange_name}] Generated {len(all_paths)} paths across {len(unique_symbols)} symbols.")

        symbols_to_watch = unique_symbols[:20]  # watch top 20

        tasks = []
        try:
            for symbol in symbols_to_watch:
                task = asyncio.create_task(self._watch_symbol(exchange_name, exchange, symbol))
                tasks.append(task)

            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            else:
                logger.warning("No symbol available to watch for triangular scanning")

        except Exception as e:
            logger.error(f"[{exchange_name}] Major error in scanner: {e}")
            logger.error(traceback.format_exc())
            await asyncio.sleep(self.reconnect_delay)

    async def _watch_symbol(self, exchange_name, exchange, symbol):
        reconnect_attempts = 0
        max_reconnect_delay = 300

        while self.engine.running:
            try:
                ob = await asyncio.wait_for(exchange.watch_order_book(symbol), timeout=None)
                if exchange_name not in self.order_book_cache:
                    self.order_book_cache[exchange_name] = {}
                self.order_book_cache[exchange_name][symbol] = ob
                reconnect_attempts = 0

                affected_paths = self.paths_by_pair[exchange_name].get(symbol, [])
                for path in affected_paths:
                    # calculate asynchronously but do not flood the event loop
                    asyncio.create_task(self._calculate_path_profit(exchange_name, exchange, path))

            except asyncio.TimeoutError:
                logger.warning(f"[{exchange_name}] Timeout for {symbol}")
            except Exception as e:
                logger.warning(f"[{exchange_name}] Error in symbol watcher for {symbol}: {e}")
                try:
                    if hasattr(exchange, 'close'):
                        await exchange.close()
                except Exception:
                    pass
                delay = min(self.reconnect_delay * (2 ** reconnect_attempts), max_reconnect_delay)
                logger.info(f"[{exchange_name}] Reconnecting in {delay} seconds...")
                await asyncio.sleep(delay)
                reconnect_attempts += 1

    async def _calculate_path_profit(self, exchange_name: str, exchange, path: tuple):
        """Calculates the profit for a single triangular path with comprehensive validation and precision."""
        asset1, asset2, asset3, pair1, pair2, pair3 = path

        try:
            # Get and validate order book data
            cache = self.order_book_cache.get(exchange_name, {})
            ob1, ob2, ob3 = cache.get(pair1), cache.get(pair2), cache.get(pair3)
            
            # Validate all order books
            for ob, pair in [(ob1, pair1), (ob2, pair2), (ob3, pair3)]:
                valid, error_msg = self._validate_order_book_data(ob, exchange_name, pair)
                if not valid:
                    logger.debug(f"Order book validation failed: {error_msg}")
                    return

            initial_usdt = Decimal('1000')
            fee_multiplier = self._get_exchange_fee_multiplier(exchange_name)

            # Enhanced rate detection with slippage consideration
            rate1 = self._get_conversion_rate(pair1, asset2, asset1, ob1, is_buy=True)
            if not rate1:
                return
            amount_asset2 = (initial_usdt * fee_multiplier) / Decimal(str(rate1))

            rate2 = self._get_conversion_rate(pair2, asset3, asset2, ob2, is_buy=True)
            if not rate2:
                return
            amount_asset3 = (Decimal(str(amount_asset2)) * fee_multiplier) / Decimal(str(rate2))

            rate3 = self._get_conversion_rate(pair3, asset3, asset1, ob3, is_buy=False)
            if not rate3:
                return
            final_amount = Decimal(str(amount_asset3)) * Decimal(str(rate3))
            final_amount_after_fees = final_amount * fee_multiplier

            # Calculate execution delay impact (assuming 2 seconds delay)
            execution_delay_factor = Decimal('0.9995')  # 0.05% safety margin per trade
            final_amount_with_delay = final_amount_after_fees * (execution_delay_factor ** 3)  # 3 trades

            # Estimate gas costs (in USDT)
            estimated_gas_cost = Decimal('0.5')  # Conservative estimate
            final_amount_after_gas = final_amount_with_delay - estimated_gas_cost

            profit_percentage = ((final_amount_after_gas - initial_usdt) / initial_usdt) * 100

            # Pre-execution validation
            min_volume_threshold = Decimal('100')  # Minimum volume in USDT
            if any(amount < min_volume_threshold for amount in [initial_usdt, amount_asset2 * Decimal(str(rate1)), amount_asset3 * Decimal(str(rate2))]):
                logger.debug(f"Volume too low for path {asset1}=>{asset2}=>{asset3}")
                return

            if profit_percentage > Decimal(str(self.engine.min_profit_threshold)):
                # Additional validation before saving opportunity
                balance = self.engine.account_balances.get(exchange_name, {}).get(asset1, 0)
                if Decimal(str(balance)) < initial_usdt:
                    logger.debug(f"Insufficient balance ({balance} {asset1}) for opportunity")
                    return

                opp = Opportunity(
                    exchange=exchange_name,
                    trading_path=[pair1, pair2, pair3],
                    assets=[asset1, asset2, asset3],
                    profit_percentage=float(profit_percentage),
                    initial_amount=float(initial_usdt),
                    final_amount=float(final_amount_after_gas),
                    detected_at=datetime.utcnow().isoformat(),
                    execution_delay_impact=float(execution_delay_factor ** 3),
                    estimated_gas_cost=float(estimated_gas_cost),
                    market_impact_considered=True
                )
                # Enhanced logging with detailed metrics
                logger.info(
                    f"Triangular Opportunity Detected:\n"
                    f"  Exchange: {exchange_name}\n"
                    f"  Path: {asset1} => {asset2} => {asset3}\n"
                    f"  Initial Amount: ${float(initial_usdt):.2f}\n"
                    f"  Final Amount: ${float(final_amount_after_gas):.2f}\n"
                    f"  Profit: {float(profit_percentage):.3f}%\n"
                    f"  Execution Delay Impact: {(1 - float(execution_delay_factor ** 3)) * 100:.3f}%\n"
                    f"  Gas Cost: ${float(estimated_gas_cost):.2f}\n"
                    f"  Trading Path: {pair1} => {pair2} => {pair3}"
                )
                
                # Log performance metrics
                self.engine.log_metrics({
                    'opportunity_type': 'triangular',
                    'exchange': exchange_name,
                    'trading_path': [pair1, pair2, pair3],
                    'assets': [asset1, asset2, asset3],
                    'initial_amount': float(initial_usdt),
                    'final_amount': float(final_amount_after_gas),
                    'profit_percentage': float(profit_percentage),
                    'execution_delay_impact': float(1 - execution_delay_factor ** 3),
                    'gas_cost': float(estimated_gas_cost),
                    'timestamp': datetime.utcnow().timestamp()
                })
                
                await self.engine.save_opportunity(opp, 'TriangularOpportunity')

        except (KeyError, IndexError, ZeroDivisionError, TypeError) as e:
            logger.debug(f"Data error for path {path}: {e}")
        except Exception as e:
            logger.warning(f"Calculation error for path {path}: {e}")

    def _validate_path_direction(self, asset1: str, asset2: str, asset3: str, 
                                pair1: str, pair2: str, pair3: str) -> bool:
        """Validate that the path direction flows correctly through the pairs.
        
        Example: For path USDT->ETH->BTC->USDT
        - pair1 (USDT/ETH): asset1(USDT) is quote, buying ETH
        - pair2 (ETH/BTC): asset2(ETH) is base, selling for BTC
        - pair3 (BTC/USDT): asset3(BTC) is base, selling for USDT
        """
        try:
            # Validate first leg: asset1 -> asset2
            p1_base, p1_quote = pair1.split('/')
            if asset1 == p1_base:
                if asset2 != p1_quote:
                    return False
            elif asset1 == p1_quote:
                if asset2 != p1_base:
                    return False
            else:
                return False

            # Validate second leg: asset2 -> asset3
            p2_base, p2_quote = pair2.split('/')
            if asset2 == p2_base:
                if asset3 != p2_quote:
                    return False
            elif asset2 == p2_quote:
                if asset3 != p2_base:
                    return False
            else:
                return False

            # Validate third leg: asset3 -> asset1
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
            logger.error(f"Error in path direction validation: {e}")
            return False

    def _build_path_lookup_map(self, exchange_name: str, all_paths: list) -> list:
        self.paths_by_pair.setdefault(exchange_name, {})
        self.order_book_cache.setdefault(exchange_name, {})
        unique_symbols = set()

        for path in all_paths:
            asset1, asset2, asset3, pair1, pair2, pair3 = path
            # Validate path direction before adding
            if self._validate_path_direction(asset1, asset2, asset3, pair1, pair2, pair3):
                for pair in (pair1, pair2, pair3):
                    self.paths_by_pair[exchange_name].setdefault(pair, []).append(path)
                    unique_symbols.add(pair)

        return list(unique_symbols)

    async def _generate_triangular_paths(self, exchange) -> list:
        try:
            markets = await exchange.load_markets()
            spot_markets = {symbol: m for symbol, m in markets.items() if m.get('spot') and m.get('active') and '/' in symbol}
            logger.info(f"[{exchange.id}] Found {len(spot_markets)} active spot markets.")

            asset_pairs = {}
            for symbol in spot_markets:
                base, quote = symbol.split('/')
                for asset in (base, quote):
                    asset_pairs.setdefault(asset, []).append(symbol)

            valid_paths = set()
            for pair1 in spot_markets:
                asset1, asset2 = pair1.split('/')
                # First leg: asset1 -> asset2
                for pair2 in asset_pairs.get(asset2, []):
                    if pair2 == pair1:
                        continue
                    base2, quote2 = pair2.split('/')
                    # Second leg: asset2 -> asset3
                    asset3 = base2 if base2 != asset2 else quote2
                    # Third leg: asset3 -> asset1 (complete the triangle)
                    for pair3 in (f"{asset3}/{asset1}", f"{asset1}/{asset3}"):
                        if pair3 in spot_markets:
                            # Validate direction flow
                            if self._validate_path_direction(asset1, asset2, asset3, pair1, pair2, pair3):
                                valid_paths.add((asset1, asset2, asset3, pair1, pair2, pair3))
                                break

            logger.info(f"[{exchange.id}] Generated {len(valid_paths)} total triangular paths.")
            # Keep priority assets only
            priority_assets = {'USDT', 'BTC', 'ETH', 'BNB', 'USDC'}
            filtered_paths = [p for p in valid_paths if any(a in priority_assets for a in p[:3])]
            logger.info(f"[{exchange.id}] Filtered to {len(filtered_paths)} priority paths.")
            return list(filtered_paths)
        except Exception as e:
            logger.info(f"[{exchange.id}] Failed to generate triangular paths: {e}")
            return []

    def _get_exchange_fee_multiplier(self, exchange_name):
        """Get the fee multiplier for a specific exchange based on tier."""
        fee_rate = self.exchange_fees.get(exchange_name.lower(), self.exchange_fees['default'])
        return Decimal('1') - Decimal(str(fee_rate))

    def _validate_order_book_data(self, ob, exchange_name, pair):
        """Validate order book data freshness and depth."""
        if not ob or not ob.get('asks') or not ob.get('bids'):
            return False, "Missing order book data"
            
        # Check data freshness
        timestamp = ob.get('timestamp', 0)
        current_time = datetime.now().timestamp() * 1000  # convert to milliseconds
        if current_time - timestamp > self.max_data_age_ms:
            return False, f"Stale order book data for {exchange_name} {pair}"
            
        # Check depth
        if len(ob['asks']) < self.min_order_book_depth or len(ob['bids']) < self.min_order_book_depth:
            return False, f"Insufficient order book depth for {exchange_name} {pair}"
            
        return True, None

    def _get_conversion_rate(self, pair, base, quote, ob, is_buy):
        """Returns the weighted average rate based on order book depth with slippage consideration."""
        try:
            valid, error_msg = self._validate_order_book_data(ob, "exchange", pair)
            if not valid:
                logger.debug(error_msg)
                return None

            def calculate_weighted_average(orders, depth=self.min_order_book_depth):
                total_volume = Decimal('0')
                weighted_sum = Decimal('0')
                for i in range(min(depth, len(orders))):
                    price, volume = Decimal(str(orders[i][0])), Decimal(str(orders[i][1]))
                    weighted_sum += price * volume
                    total_volume += volume
                return weighted_sum / total_volume if total_volume > 0 else None

            if pair == f"{base}/{quote}":
                price = calculate_weighted_average(ob['asks']) if is_buy else calculate_weighted_average(ob['bids'])
            elif pair == f"{quote}/{base}":
                price = calculate_weighted_average(ob['bids']) if is_buy else calculate_weighted_average(ob['asks'])
                price = (Decimal('1') / price) if price and price != 0 else None

            # Check market impact
            if price:
                top_price = Decimal(str(ob['asks' if is_buy else 'bids'][0][0]))
                impact = abs((price - top_price) / top_price * Decimal('100'))
                if impact > self.market_impact_threshold:
                    logger.debug(f"High market impact ({impact}%) detected for {pair}")
                    return None

            return float(price) if price else None
        except Exception as e:
            logger.debug(f"Error calculating conversion rate for {pair}: {e}")
            return None

    async def _execute_triangular_trade(self, op: dict, req: dict) -> TradeResult:
        """Execute a triangular trade with comprehensive validation and real-time profitability checks."""
        exchange_name = op.get('exchange')
        exchange: Optional[ccxt.Exchange] = self.engine.exchanges.get(exchange_name)
        asset1, asset2, asset3 = op.get('assets', [])
        pair1, pair2, pair3 = op.get('trading_path', [])
        amount1 = float(req.get('amount', op.get('initial_amount', 1000)))

        # Basic validation
        if not exchange:
            return TradeResult("error", f"Exchange '{exchange_name}' not initialized.")

        # Pre-execution validation suite
        validation_result = await self._validate_execution_conditions(
            exchange, exchange_name, asset1, asset2, asset3, 
            pair1, pair2, pair3, amount1, op
        )
        if validation_result.status == "error":
            return validation_result

        try:
            # Execute first leg with real-time profitability check
            logger.info(f"LEG 1: Trading {pair1} with {amount1} {asset1}")
            amount2 = await self.try_trade_leg(exchange, pair1, asset1, amount1)
            if isinstance(amount2, TradeResult) and amount2.status == "error":
                return amount2
            
            # Verify continued profitability after first leg
            if not await self._verify_remaining_profitability(
                exchange, pair2, pair3, asset2, asset3, amount2, amount1
            ):
                return TradeResult("error", "Opportunity no longer profitable after first leg")

            # Execute second leg with real-time check
            logger.info(f"LEG 2: Trading {pair2} with {amount2} {asset2}")
            amount3 = await self.try_trade_leg(exchange, pair2, asset2, amount2)
            if isinstance(amount3, TradeResult) and amount3.status == "error":
                return amount3

            # Verify final leg profitability
            if not await self._verify_final_leg_profitability(
                exchange, pair3, asset3, amount3, amount1
            ):
                return TradeResult("error", "Final leg no longer profitable")

            # Execute final leg
            logger.info(f"LEG 3: Trading {pair3} with {amount3} {asset3}")
            final_amount = await self.try_trade_leg(exchange, pair3, asset3, amount3)
            if isinstance(final_amount, TradeResult) and final_amount.status == "error":
                return final_amount

            # Calculate actual profit and log trade
            profit = final_amount - amount1
            profit_percentage = (profit / amount1) * 100

            log = {
                "opportunity_id": op.get('id'),
                "trading_pair": ' -> '.join(op.get('assets', [])),
                "buy_exchange": exchange_name,
                "sell_exchange": exchange_name,
                "quantity": amount1,
                "profit_usd": profit,
                "profit_percentage": profit_percentage,
                "status": "completed",
                "strategy": "triangular",
                "execution_time": datetime.utcnow().isoformat(),
                "trade_path": [pair1, pair2, pair3],
                "amounts": [amount1, amount2, amount3, final_amount]
            }
            
            # Log detailed metrics
            self.engine.log_metrics({
                'trade_type': 'triangular_executed',
                'exchange': exchange_name,
                'trading_path': [pair1, pair2, pair3],
                'profit_usd': float(profit),
                'profit_percentage': float(profit_percentage),
                'initial_amount': float(amount1),
                'final_amount': float(final_amount),
                'execution_timestamp': datetime.utcnow().timestamp()
            })

            trade_id = await self.engine._log_trade_to_base44(log)
            return TradeResult("success", 
                             f"Triangular trade executed successfully. Profit: ${profit:.2f} ({profit_percentage:.2f}%)", 
                             trade_id, profit)

        except Exception as e:
            logger.error(f"Error during triangular execution: {e}\n{traceback.format_exc()}")
            return TradeResult("error", f"Failed on one of the legs: {e}. Manual intervention required.")

    async def try_trade_leg(self, exchange, pair, asset, amount):
        """Execute a single leg of the triangular trade with intelligent direction determination.
        
        For example in path USDT->ETH->BTC->USDT:
        - For USDT/ETH: if asset=USDT, we're selling USDT to get ETH (SELL)
        - For ETH/BTC: if asset=ETH, we're selling ETH to get BTC (SELL)
        - For BTC/USDT: if asset=BTC, we're selling BTC to get USDT (SELL)
        """
        pair_base, pair_quote = pair.split('/')
        
        # Enhanced direction logic based on path flow
        if asset == pair_base:
            # We have the base asset and want to sell it for quote
            side = "SELL"
            asset2 = pair_quote  # We'll receive the quote asset
            amount_for_slippage = Decimal(str(amount))  # For SELL, use base amount
        elif asset == pair_quote:
            # We have the quote asset and want to buy base with it
            side = "BUY"
            asset2 = pair_base  # We'll receive the base asset
            amount_for_slippage = Decimal(str(amount))  # For BUY, use quote amount
        else:
            raise ValueError(f"Invalid trade: Asset {asset} not in pair {pair}")

        logger.info(f"Trade direction determined: {asset} -> {asset2} using {side} {pair}")
        
        # Calculate slippage with proper amount based on side
        slip = await self.engine.calc_slippage(exchange, pair, side, amount_for_slippage)
        if not self.engine._slippage_ok(slip):
            return TradeResult("error", f"High slippage on {pair} {side}: {slip}")

        try:
            if side == "BUY":
                order = await exchange.create_market_buy_order_with_cost(pair, float(amount)) if hasattr(exchange, 'create_market_buy_order_with_cost') else await exchange.create_market_buy_order(pair, float(Decimal(str(amount)) / Decimal('1')))
            else:
                order = await exchange.create_market_sell_order(pair, float(amount))

            if not order.get('id', None):
                return TradeResult("error", f"No order response from {pair} {side}")
            
            order_info = await exchange.fetch_order(order['id'], pair)
            return self.net_amount_received(order_info, asset2)
        
        except Exception as e:
            logger.error(f"[TRADE LEG] Failed: {pair}, {side}, {amount}: {e}")
            return TradeResult("error", f"Trade leg failed: {e}")

    def net_amount_received(self, order: dict, received_asset: str) -> float:
        fee = order.get("fee", {}) or {}
        fee_cost = Decimal(str(fee.get("cost", 0))) if fee else Decimal('0')
        fee_currency = fee.get("currency")
        symbol = order.get("symbol", "")
        base_asset = symbol.split("/")[0] if symbol else None

        if received_asset == base_asset:
            gross_received = Decimal(str(order.get("filled", 0)))
        else:
            gross_received = Decimal(str(order.get("cost", 0)))

        if fee_currency == received_asset:
            return float(gross_received - fee_cost)
        else:
            return float(gross_received)

    async def _validate_execution_conditions(
        self, exchange, exchange_name: str, 
        asset1: str, asset2: str, asset3: str,
        pair1: str, pair2: str, pair3: str, 
        amount1: float, op: dict
    ) -> TradeResult:
        """Comprehensive pre-execution validation."""
        try:
            # 1. Balance check
            balance = self.engine.account_balances.get(exchange_name, {}).get(asset1, 0)
            if Decimal(str(balance)) < Decimal(str(amount1)):
                return TradeResult("error", 
                    f"Insufficient {asset1} balance on {exchange_name}. "
                    f"Required: {amount1}, Available: {balance}")

            # 2. Market status check
            for pair in [pair1, pair2, pair3]:
                market = await exchange.fetch_market(pair)
                if not market.get('active', False):
                    return TradeResult("error", f"Market {pair} is not active")

            # 3. Order book depth validation
            for pair in [pair1, pair2, pair3]:
                ob = await exchange.fetch_order_book(pair)
                valid, error_msg = self._validate_order_book_data(ob, exchange_name, pair)
                if not valid:
                    return TradeResult("error", f"Order book validation failed for {pair}: {error_msg}")

            # 4. Volume validation
            min_volume = Decimal('100')  # Minimum volume in USDT
            if Decimal(str(amount1)) < min_volume:
                return TradeResult("error", f"Trade volume too low. Minimum: ${min_volume}")

            # 5. Price deviation check
            original_prices = op.get('prices', {})
            current_prices = {}
            max_deviation = Decimal('0.5')  # 0.5% maximum allowed deviation

            for pair in [pair1, pair2, pair3]:
                ticker = await exchange.fetch_ticker(pair)
                current_prices[pair] = Decimal(str(ticker['last']))
                if pair in original_prices:
                    deviation = abs(current_prices[pair] - Decimal(str(original_prices[pair]))) / Decimal(str(original_prices[pair])) * 100
                    if deviation > max_deviation:
                        return TradeResult("error", 
                            f"Price deviation too high for {pair}. "
                            f"Original: {original_prices[pair]}, "
                            f"Current: {current_prices[pair]}, "
                            f"Deviation: {deviation:.2f}%")

            # 6. Exchange rate limits check
            for pair in [pair1, pair2, pair3]:
                market = await exchange.fetch_market(pair)
                min_amount = Decimal(str(market.get('limits', {}).get('amount', {}).get('min', 0)))
                if min_amount > 0:  # Only check if limit exists
                    if pair == pair1 and Decimal(str(amount1)) < min_amount:
                        return TradeResult("error", f"Amount {amount1} below minimum {min_amount} for {pair}")

            return TradeResult("success", "Pre-execution validation passed")

        except Exception as e:
            logger.error(f"Validation error: {e}\n{traceback.format_exc()}")
            return TradeResult("error", f"Validation failed: {str(e)}")

    async def _verify_remaining_profitability(
        self, exchange, pair2: str, pair3: str, 
        asset2: str, asset3: str, amount2: float, 
        initial_amount: float
    ) -> bool:
        """Verify profitability of remaining legs after first execution."""
        try:
            # Get current market rates
            ob2 = await exchange.fetch_order_book(pair2)
            ob3 = await exchange.fetch_order_book(pair3)

            # Calculate expected outcomes with current rates
            rate2 = self._get_conversion_rate(pair2, asset3, asset2, ob2, is_buy=True)
            if not rate2:
                return False

            amount3_expected = Decimal(str(amount2)) * self._get_exchange_fee_multiplier(exchange.id)
            amount3_expected = amount3_expected / Decimal(str(rate2))

            rate3 = self._get_conversion_rate(pair3, asset3, asset2, ob3, is_buy=False)
            if not rate3:
                return False

            final_amount_expected = amount3_expected * Decimal(str(rate3))
            final_amount_after_fees = final_amount_expected * self._get_exchange_fee_multiplier(exchange.id)

            # Consider execution delay impact
            execution_delay_factor = Decimal('0.9995')  # 0.05% safety margin per remaining trade
            final_amount_with_delay = final_amount_after_fees * (execution_delay_factor ** 2)  # 2 remaining trades

            # Consider gas costs
            estimated_gas_cost = Decimal('0.5')
            final_amount_after_gas = final_amount_with_delay - estimated_gas_cost

            # Calculate expected profit
            profit_percentage = ((final_amount_after_gas - Decimal(str(initial_amount))) / Decimal(str(initial_amount))) * 100

            # Require higher profit threshold for partial execution
            return profit_percentage > Decimal(str(self.engine.min_profit_threshold)) * Decimal('1.5')

        except Exception as e:
            logger.error(f"Error in profitability verification: {e}")
            return False

    async def _verify_final_leg_profitability(
        self, exchange, pair3: str, asset3: str, 
        amount3: float, initial_amount: float
    ) -> bool:
        """Verify profitability of final leg before execution."""
        try:
            ob3 = await exchange.fetch_order_book(pair3)
            rate3 = self._get_conversion_rate(pair3, asset3, "USDT", ob3, is_buy=False)
            if not rate3:
                return False

            final_amount_expected = Decimal(str(amount3)) * Decimal(str(rate3))
            final_amount_after_fees = final_amount_expected * self._get_exchange_fee_multiplier(exchange.id)

            # Consider execution delay impact
            execution_delay_factor = Decimal('0.9995')  # 0.05% safety margin
            final_amount_with_delay = final_amount_after_fees * execution_delay_factor

            # Consider gas costs
            estimated_gas_cost = Decimal('0.5')
            final_amount_after_gas = final_amount_with_delay - estimated_gas_cost

            # Calculate expected profit
            profit_percentage = ((final_amount_after_gas - Decimal(str(initial_amount))) / Decimal(str(initial_amount))) * 100

            # Require even higher profit threshold for final leg
            return profit_percentage > Decimal(str(self.engine.min_profit_threshold)) * Decimal('2.0')

        except Exception as e:
            logger.error(f"Error in final leg profitability verification: {e}")
            return False

    async def start(self):
        logger.info("Starting Triangular Arbitrage Engine...")
        self.engine.running = True
        if not self.engine.exchanges:
            logger.error("No exchanges configured for triangular arbitrage")
            return
        logger.info(f"Initialized {len(self.engine.exchanges)} exchanges: {list(self.engine.exchanges.keys())}")
        await self.start_ops()
