import asyncio
import logging
import json
from typing import List, Callable, Set, Dict, Tuple, Optional, Any
from decimal import Decimal, getcontext
from datetime import datetime, timezone
import time

from web3 import Web3
from hexbytes import HexBytes
from web3.types import TxData

from dex.shared.models.arbitrage_models import ArbitrageOpportunity, Token, DexPair
from dex.shared.interfaces.base_engine import BaseArbitrageStrategy
from dex.shared.executors.contract_executor import ContractExecutor
from dex.shared.utils.optimality_solver import calcBorrowAmountV2, calcBorrowAmountV3

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

# increase decimal precision for price math
getcontext().prec = 42


class MempoolMonitor:
    """
    Mempool monitor upgraded with V2 + V3-aware pool handling.

    Key improvements for V3:
    - Accepts adapter.get_pool_state(pool, token_in, token_out) returning V2 or V3 shapes.
    - Normalizes price to always mean: "token_out per 1 token_in".
    - Uses adapter.simulate_swap(token_in, token_out, amount_in, fee) when available.
    """

    def __init__(
        self, 
        engine, 
        config, 
        protocol_manager,
        contract_executor: ContractExecutor):
       
        self.engine = engine
        self.config = config
        self.protocol_manager = protocol_manager
        self.contract_executor = contract_executor
        self.w3: Web3 = getattr(engine, "w3", None)
        self.chain = getattr(self.config, "CHAIN_NAME", "ethereum")

        # router -> adapter
        self.router_map: Dict[str, Any] = {
            adapter.router_address.lower(): adapter
            for adapter in self.protocol_manager.adapters.values()
        }

        # pool cache: key -> dict with normalized fields
        # key: (adapter.dex_name, token_in.lower(), token_out.lower(), fee)
        # value: {
        #   "reserve_in": Decimal | None,  # when available for V2
        #   "reserve_out": Decimal | None,
        #   "price": Decimal,               # token_out per 1 token_in
        #   "liquidity": Decimal | None,    # for V3
        #   "last_updated": float
        # }
        self.pool_cache: Dict[Tuple[str, str, str, Optional[int]], Dict[str, Any]] = {}
        self.pool_cache_ttl = getattr(self.config, "POOL_CACHE_TTL", 1.5)

        # runtime controls
        self.websocket = None
        self.is_monitoring = False
        self.ws_url = getattr(self.config, "WSS_URL", None)

        # callbacks
        self.opportunity_callbacks: List[Callable] = []

        # dedupe
        self.processed_txs: Set[str] = set()
        self.max_processed_txs = getattr(self.config, "MAX_PROCESSED_TXS", 20_000)

        # queue + workers
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=getattr(self.config, "QUEUE_MAXSIZE", 2000))
        self.worker_count = getattr(self.config, "ANALYZER_WORKERS", 1)
        self.workers: List[asyncio.Task] = []

        # concurrency for RPC-like calls
        self.rpc_semaphore = asyncio.Semaphore(getattr(self.config, "RPC_CONCURRENCY", 50))

        # thresholds
        self.min_swap_size = Decimal(getattr(self.config, "MIN_SWAP_SIZE", 0))
        self.min_price_impact = Decimal(getattr(self.config, "MIN_PRICE_IMPACT", "0.001"))
        self.min_backrun_profit = Decimal(getattr(self.config, "MIN_BACKRUN_PROFIT", 0))

        # gas buffer multiplier
        self.gas_price_buffer = Decimal(getattr(self.config, "GAS_PRICE_BUFFER_MULT", 1.15))

        self.is_initialized = False

    async def initialize(self):
        if self.is_initialized:
            return self.is_initialized
        if not getattr(self.config, "MEMPOOL_MONITOR_ENABLED", True):
            logger.info("Mempool monitoring disabled.")
            return
        await self._connect_websocket()
        asyncio.create_task(self._pool_cache_refresher())
        self.is_initialized = True
        return self.is_initialized

    async def start_monitoring(self):
        self.is_monitoring = True
        logger.info("Starting mempool backrun monitoring...")
        for _ in range(self.worker_count):
            t = asyncio.create_task(self._analyzer_worker())
            self.workers.append(t)
        
        # Start monitoring task in background
        self.monitoring_task = asyncio.create_task(self._monitor_pending_transactions())
        logger.info(f"Mempool monitor started with {len(self.workers)} analyzer workers")

    async def stop_monitoring(self):
        self.is_monitoring = False
        if self.websocket:
            await self.websocket.close()
        for w in self.workers:
            w.cancel()
        logger.info("Mempool monitoring stopped.")

    def add_opportunity_callback(self, callback: Callable):
        self.opportunity_callbacks.append(callback)

    async def start_polling(self):
        self.is_monitoring = True
        logger.info("Starting mempool backrun scanning...")
        for _ in range(self.worker_count):
            t = asyncio.create_task(self._analyzer_worker())
            self.workers.append(t)
        
        # Start monitoring task in background
        self.monitoring_task = asyncio.create_task(self._polling_monitoring())
        logger.info(f"Mempool monitor started with {len(self.workers)} analyzer workers")
    
    async def stop_polling(self):
        self.is_monitoring = False
        
        for w in self.workers:
            w.cancel()
        logger.info("Mempool polling stopped.")
    # -------------------------
    # WebSocket / polling
    # -------------------------
    async def _connect_websocket(self):
        import websockets
        if not self.ws_url:
            logger.error("WSS_URL missing in config")
            return
        self.websocket = await websockets.connect(self.ws_url)
        logger.info(f"Connected to WebSocket: {self.ws_url}")

    async def _monitor_pending_transactions(self):
        if self.websocket:
            await self._websocket_monitoring()
        else:
            await self._polling_monitoring()

    async def _websocket_monitoring(self):
        subscribe_msg = {"id": 1, "method": "eth_subscribe", "params": ["newPendingTransactions"]}
        await self.websocket.send(json.dumps(subscribe_msg))
        while self.is_monitoring:
            try:
                message = await asyncio.wait_for(self.websocket.recv(), timeout=30.0)
                data = json.loads(message)
                tx_hash = None
                if "params" in data and "result" in data["params"]:
                    tx_hash = data["params"]["result"]
                elif "result" in data and isinstance(data["result"], str):
                    tx_hash = data["result"]
                if tx_hash:
                    try:
                        tx = await self.w3.eth.get_transaction(tx_hash)
                        self.queue.put_nowait(tx)
                    except asyncio.QueueFull:
                        logger.warning("Queue full; dropping tx %s", tx_hash)
            except asyncio.TimeoutError:
                try:
                    await self.websocket.send(json.dumps({"id": 999, "method": "eth_chainId", "params": []}))
                except Exception:
                    pass
            except Exception as e:
                logger.error("WebSocket error: %s", e)
                await asyncio.sleep(0.5)

    async def _polling_monitoring(self):
        while self.is_monitoring:
            # logger.info(f"[{self.chain.title()}] Polling for pending transactions...")
            try:
                if self.w3:
                    latest_block = await self.w3.eth.get_block("pending", full_transactions=True)
                    for tx in latest_block.transactions[-50:]:
                        try:
                            # logger.info("Found pending tx: %s", tx.hash.hex())
                            self.queue.put_nowait(tx)
                        except asyncio.QueueFull:
                            break
                await asyncio.sleep(0.5)
            except Exception as e:
                logger.error(f"Polling error: {e}")
                await asyncio.sleep(1.0)

    # -------------------------
    # Worker / Analyzer
    # -------------------------
    async def _analyzer_worker(self):
        while True:
            tx = await self.queue.get()
            try:
                await self._analyze_transaction(tx)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug("Analyzer worker error: %s", e)
            finally:
                self.queue.task_done()

    async def _analyze_transaction(self, tx: TxData):
        # dedupe
        tx_hash = tx.hash.hex()
        if tx_hash in self.processed_txs:
            return
        self.processed_txs.add(tx_hash)
        if len(self.processed_txs) > self.max_processed_txs:
            self.processed_txs.clear()

        # tx = await self._get_transaction_details(tx_hash)
        # if not tx or not tx.to:
        #     return

        to_addr = tx.get("to")
        if not to_addr:
            return
        adapter = self.router_map.get(to_addr.lower())
        if not adapter:
            return

        # decode
        try:
            logger.info(f"[{self.chain.title()}] - Analyzing tx: {tx_hash[:6]}... to {adapter.dex_name}")
            swap_info = adapter.decode_swap(tx)
        except Exception as e:
            logger.debug("Adapter decode failed: %s", e)
            swap_info = None
        if not swap_info or "error" in swap_info:
            return

        logger.info(f"Swap Info: {swap_info['function']}")
        token_in = swap_info["token_in"]
        token_out = swap_info["token_out"]
        amount_in_raw = swap_info["amount_in"]
        fee = swap_info.get("fee", None)

        # normalize amount by decimals if adapter provides helper
        try:
            logger.info(f"Token In: {token_in}")
            decimals = await maybe_await(adapter.get_token_decimals(token_in))
            logger.info(f"Decimals: {decimals}")
            if decimals is None:
                decimals = 18
        except Exception:
            decimals = 18
        amount_in = Decimal(amount_in_raw) / (Decimal(10) ** Decimal(decimals))

        # cheap filter by absolute size
        if amount_in < self.min_swap_size:
            logger.info(f"Swap size too small: {amount_in} < {self.min_swap_size}")
            return
        logger.info(f"Amount In: {amount_in}")

        # get pool contract/object
        pool = await maybe_await(adapter.get_pool(token_in, token_out, fee))
        logger.info(f"Pool: {pool}")
        if not pool:
            logger.info(f"Pool not found for {token_in} -> {token_out} ({fee})")
            return
        # get cached directional state (handles V2 & V3 internally)
        pool_state = await self._get_cached_pool_state(adapter, pool, token_in, token_out, fee)
        if not pool_state:
            logger.info(f"Pool state not found for {token_in} -> {token_out} ({fee})")
            return
        logger.info(f"Pool State: {pool_state}")

        reserve_in = pool_state.get("reserve_in")    # may be None for V3
        reserve_out = pool_state.get("reserve_out")  # may be None for V3
        pre_price = pool_state.get("price")
        liquidity = pool_state.get("liquidity")      # present for V3

        # estimate impact using reserve_in when available, otherwise liquidity
        denom = reserve_in if (reserve_in and reserve_in > 0) else (liquidity if liquidity and liquidity > 0 else Decimal("1e-12"))
        impact_est = amount_in / denom
        logger.info(f"Impact Est: {impact_est}")
        if impact_est < self.min_price_impact:
            return

        # simulate post-swap price: prefer adapter-level simulator (handles V3 correctly)
        post_price = None
        try:
            if hasattr(adapter, "simulate_swap"):
                sim = await maybe_await(adapter.simulate_swap(token_in, token_out, amount_in, fee))
                if sim and "price" in sim:
                    # adapter should return price as token_out per token_in oriented
                    post_price = Decimal(sim["price"])
                else:
                    post_price = None
            else:
                # fallback simulation: V2 constant product if reserves exist
                if reserve_in and reserve_out:
                    amount_in_with_fee = amount_in * Decimal("0.997")
                    numerator = amount_in_with_fee * reserve_out
                    denominator = reserve_in + amount_in_with_fee
                    amount_out = numerator / denominator
                    new_res_in = reserve_in + amount_in
                    new_res_out = reserve_out - amount_out
                    post_price = new_res_out / new_res_in
                else:
                    # fallback for V3 without adapter simulator: approximate by price change ~ amount_in / liquidity
                    if liquidity and pre_price:
                        # small delta approximation; conservative (direction-aware)
                        delta_frac = amount_in / (liquidity + Decimal("1e-12"))
                        # if token_in -> token_out buying (removes token_out) price goes down
                        post_price = pre_price * (1 - delta_frac)
                    else:
                        post_price = None
        except Exception as e:
            logger.debug("Simulation failed for adapter %s: %s", getattr(adapter, "dex_name", "unknown"), e)
            post_price = None

        if post_price is None:
            return

        # check directionally-correct price move: price decreased (token_out per token_in) => buy-low
        if post_price >= pre_price:
            return

        # cross-DEX best sell price: check other adapters' cached directional price
        best_sell_price = None
        best_sell_adapter = None
        best_sell_pool = None

        for other_adapter in self.protocol_manager.adapters.values():
            if other_adapter.dex_name == adapter.dex_name:
                continue
            try:
                other_pool = await maybe_await(other_adapter.get_pool(token_in, token_out, fee))
                if not other_pool:
                    continue
                other_state = await self._get_cached_pool_state(other_adapter, other_pool, token_in, token_out, fee)
                if not other_state:
                    continue
                other_price = other_state.get("price")
            except Exception:
                continue

            if other_price is None:
                continue

            if best_sell_price is None or other_price > best_sell_price:
                best_sell_price = other_price
                best_sell_adapter = other_adapter
                best_sell_pool = other_pool

        if not best_sell_adapter or best_sell_price is None:
            return

        # compute crude profit estimate in token_in-equivalent units:
        # amount_out (token_out) * best_sell_price (token_in per token_out) -> token_in-equivalent proceeds
        # but we need amount_out from simulation; try to get it from adapter.simulate_swap if provided
        amount_out = None
        try:
            if hasattr(adapter, "simulate_swap"):
                sim = await maybe_await(adapter.simulate_swap(token_in, token_out, amount_in, fee))
                amount_out = Decimal(sim.get("amount_out")) if sim and sim.get("amount_out") is not None else None
        except Exception:
            amount_out = None

        # If adapter didn't return amount_out, estimate using constant-product with reserves (only if available)
        if amount_out is None and reserve_in and reserve_out:
            amount_in_with_fee = amount_in * Decimal("0.997")
            numerator = amount_in_with_fee * reserve_out
            denominator = reserve_in + amount_in_with_fee
            amount_out = numerator / denominator

        if amount_out is None:
            # can't estimate trade size; bail out to avoid false positives
            return

        # gross sell value in token_in units:
        gross_sell_value_token_in = amount_out * best_sell_price
        buy_value_token_in = amount_in * post_price
        est_profit_token_in = gross_sell_value_token_in - buy_value_token_in

        # gas estimation (best-effort)
        estimated_gas = Decimal(getattr(self.config, "DEFAULT_ESTIMATED_GAS", 150_000))
        try:
            gas_price = await asyncio.wait_for(
                self._get_gas_price(),
                timeout=5.0
            )
        except asyncio.TimeoutError:
            logger.debug("Gas price lookup timed out, using fallback")
            gas_price = Decimal(getattr(self.config, "FALLBACK_GAS_PRICE_WEI", 100_000_000_000))
        except Exception as e:
            logger.debug(f"Gas price lookup failed: {e}")
            gas_price = Decimal(getattr(self.config, "FALLBACK_GAS_PRICE_WEI", 100_000_000_000))

        # convert gas cost to token_in-equivalent: tough to convert generically here; we keep native estimate
        estimated_gas_cost_native = estimated_gas * Decimal(gas_price) * self.gas_price_buffer

        # net profit naive (native token units mixed with token_in units — executor should do a precise simulation)
        net_profit_token_in = est_profit_token_in - estimated_gas_cost_native

        # threshold check (conservative)
        if net_profit_token_in <= 0 and self.min_backrun_profit <= 0:
            return

        # Create tokens (simplified)
        token_in_obj = Token(address=token_in, symbol="TokenA", decimals=18, name="Token A")
        token_out_obj = Token(address=token_out, symbol="TokenB", decimals=18, name="Token B")

        buy_pool = DexPair(
            address=pool,  # Pool address would be fetched from adapter
            token_a=token_in_obj,
            token_b=token_out_obj,
            dex_name=adapter.dex_name,
            protocol_version="v2" if "v2" in adapter.dex_name else "v3"
        )
        
        sell_pool = DexPair(
            address=best_sell_pool,
            token_a=token_out_obj,
            token_b=token_in_obj,
            dex_name=best_sell_adapter.dex_name,
            protocol_version="v2" if "v2" in best_sell_adapter.dex_name else "v3"
        )
        # build opportunity object
        opportunity = ArbitrageOpportunity(
            opportunity_id=f"{tx.hash.hex()}_{int(time.time())}",
            strategy_type="mempool_backrun",
            chain=self.chain,
            profit_percentage=Decimal("0"),
            profit_amount_usd=Decimal("0"),
            gas_cost_usd=Decimal("0"),
            net_profit_usd=Decimal("0"),
            detected_at=datetime.now(timezone.utc),
            trading_path=[buy_pool, sell_pool],
            tokens_path=[token_in_obj, token_out_obj],
            target_tx_hash=tx,
            backrun_strategy="buy-impacted-sell-high"
        )

        # attach helper fields for executor to run accurate bundle sims
        setattr(opportunity, "amount_in", amount_in)
        setattr(opportunity, "amount_out_est", amount_out)
        setattr(opportunity, "pre_price", pre_price)
        setattr(opportunity, "post_price", post_price)
        setattr(opportunity, "best_sell_price", best_sell_price)
        setattr(opportunity, "best_sell_adapter", best_sell_adapter)
        setattr(opportunity, "best_sell_pool", sell_pool)
        setattr(opportunity, "impacted_pool", buy_pool)
        setattr(opportunity, "impacted_pool_state", pool_state)
        setattr(opportunity, "est_profit_token_in", est_profit_token_in)
        setattr(opportunity, "estimated_gas", int(estimated_gas))
        setattr(opportunity, "estimated_gas_cost_native", estimated_gas_cost_native)
        setattr(opportunity, "net_profit_token_in", net_profit_token_in)
        setattr(opportunity, "raw_tx", tx)

        # notify callbacks (executor should perform an accurate eth_callBundle simulation and convert to USD)
        try:
            await self._notify_callbacks(opportunity)
        except Exception as e:
            logger.debug("Error notifying callbacks: %s", e)

    # -------------------------
    # Pool state helpers (V2 & V3-aware)
    # -------------------------
    async def _get_cached_pool_state(self, adapter, pool, token_in, token_out, fee):
        """
        Returns a dict:
        {
            "reserve_in": Decimal|None,
            "reserve_out": Decimal|None,
            "price": Decimal,            # token_out per 1 token_in
            "liquidity": Decimal|None,   # for V3
            "last_updated": float
        }
        This function is robust: adapters may return v2 or v3 shapes. We normalize.
        """
        key = (adapter.dex_name, token_in.lower(), token_out.lower(), fee)
        now = time.time()
        entry = self.pool_cache.get(key)
        if entry and (now - entry["last_updated"]) < self.pool_cache_ttl:
            return entry

        try:
            async with AsyncSemaphoreContext(self.rpc_semaphore):
                # ensure we have a pool object/contract
                # 'pool' is passed in from caller
                if not pool:
                    pool = await maybe_await(adapter.get_pool(token_in, token_out, fee))
                    if not pool:
                        return None

                # prefer adapter.get_pool_state(pool, token_in, token_out) if available
                pool_state_raw = None
                if hasattr(adapter, "get_pool_state"):
                    try:
                        pool_state_raw = await maybe_await(adapter.get_pool_state(pool, token_in, token_out))
                    except TypeError:
                        # adapter.get_pool_state may accept different signature; try without direction
                        pool_state_raw = await maybe_await(adapter.get_pool_state(pool, token_in, token_out))
                # If adapter returned None, try alternative adapter helpers
                if not pool_state_raw:
                    # Try lower-level helpers on adapter
                    if hasattr(adapter, "get_reserves"):
                        r0, r1 = await maybe_await(adapter.get_reserves(token_in, token_out))
                        token0 = await maybe_await(adapter.get_token0(pool))
                        # decimals
                        d_in = await maybe_await(adapter.get_token_decimals(token_in)) or 18
                        d_out = await maybe_await(adapter.get_token_decimals(token_out)) or 18
                        # normalize decimals
                        r0_d = Decimal(r0) / (Decimal(10) ** Decimal(d_in if token_in.lower() == token0.lower() else d_out))
                        r1_d = Decimal(r1) / (Decimal(10) ** Decimal(d_out if token_in.lower() == token0.lower() else d_in))
                        # If token_in == token0, reserve_in = r0, reserve_out = r1
                        if token_in.lower() == token0.lower():
                            reserve_in = r0_d
                            reserve_out = r1_d
                        else:
                            reserve_in = r1_d
                            reserve_out = r0_d
                        price = reserve_out / (reserve_in if reserve_in != 0 else Decimal("1e-18"))
                        entry = {"reserve_in": reserve_in, "reserve_out": reserve_out, "price": price, "liquidity": None, "last_updated": now}
                        self.pool_cache[key] = entry
                        return entry
                    # last resort: ask adapter.get_pool_state(pool) without direction and adapt below
                # Now normalize adapter's raw pool_state
                if pool_state_raw:
                    ptype = pool_state_raw.get("type")
                    if ptype == "v2":
                        # raw reserves likely in pool_state_raw["reserves"] as (r0, r1)
                        r0, r1 = pool_state_raw.get("reserves", (0, 0))
                        # try to get token0 for ordering
                        token0 = None
                        if "token0" in pool_state_raw:
                            token0 = pool_state_raw["token0"]
                        else:
                            try:
                                token0 = await maybe_await(adapter.get_token0(pool))
                            except Exception:
                                token0 = None
                        # decimals
                        try:
                            d_in = await maybe_await(adapter.get_token_decimals(token_in)) or 18
                            d_out = await maybe_await(adapter.get_token_decimals(token_out)) or 18
                        except Exception:
                            d_in = d_out = 18
                        r0_d = Decimal(r0) / (Decimal(10) ** Decimal(d_in if token_in and token0 and token_in.lower() == token0.lower() else d_out))
                        r1_d = Decimal(r1) / (Decimal(10) ** Decimal(d_out if token_in and token0 and token_in.lower() == token0.lower() else d_in))
                        # Now align reserves: if token_in==token0 -> reserve_in = r0_d else reserve_in = r1_d
                        if token0 and token_in.lower() == token0.lower():
                            reserve_in = r0_d
                            reserve_out = r1_d
                        else:
                            reserve_in = r1_d
                            reserve_out = r0_d
                        price = reserve_out / (reserve_in if reserve_in != 0 else Decimal("1e-18"))
                        entry = {"reserve_in": reserve_in, "reserve_out": reserve_out, "price": price, "liquidity": None, "last_updated": now}
                        self.pool_cache[key] = entry
                        return entry
                    elif ptype == "v3":
                        # pool_state_raw expected to have sqrt_price_x96, price (token1/token0), liquidity
                        sqrt_price = pool_state_raw.get("sqrt_price_x96")
                        p_token1_per_token0 = Decimal(pool_state_raw.get("price")) if pool_state_raw.get("price") is not None else None
                        liquidity = Decimal(pool_state_raw.get("liquidity")) if pool_state_raw.get("liquidity") is not None else None
                        # need token0 to determine orientation
                        token0 = None
                        if "token0" in pool_state_raw:
                            token0 = pool_state_raw["token0"]
                        else:
                            try:
                                token0 = await maybe_await(adapter.get_token0(pool))
                            except Exception:
                                token0 = None
                        if p_token1_per_token0 is None:
                            # derive from sqrt if available
                            if sqrt_price is not None:
                                p_token1_per_token0 = (Decimal(sqrt_price) / (1 << 96)) ** 2
                        if token0 and token_in.lower() == token0.lower():
                            # token_in == token0 -> price (token_out per token_in) = p_token1_per_token0
                            price = p_token1_per_token0
                        else:
                            # token_in == token1 -> invert
                            price = (Decimal(1) / p_token1_per_token0) if p_token1_per_token0 and p_token1_per_token0 != 0 else None
                        entry = {"reserve_in": None, "reserve_out": None, "price": price, "liquidity": liquidity, "last_updated": now}
                        self.pool_cache[key] = entry
                        return entry
                    else:
                        # unknown type: try to use 'price' field directly if present
                        if "price" in pool_state_raw:
                            price = Decimal(pool_state_raw["price"])
                            entry = {"reserve_in": None, "reserve_out": None, "price": price, "liquidity": pool_state_raw.get("liquidity"), "last_updated": now}
                            self.pool_cache[key] = entry
                            return entry
        except Exception as e:
            logger.debug("Failed to fetch pool state from adapter %s: %s", getattr(adapter, "dex_name", "unknown"), e)
            return None

        return None

    async def _pool_cache_refresher(self):
        """Background pool cache refresher with proper async handling"""
        while True:
            try:
                refresh_tasks = []
                for adapter in self.protocol_manager.adapters.values():
                    tracked = getattr(adapter, "pool_cache", None)
                    if not tracked:
                        continue

                    # Limit concurrent refreshes to prevent overwhelming
                    semaphore = asyncio.Semaphore(5)  # Max 5 concurrent per adapter

                    # Create a snapshot to avoid "dictionary changed size during iteration"
                    tracked_snapshot = list(tracked.keys()) if hasattr(tracked, 'keys') else list(tracked)
                    tracked_snapshot = tracked_snapshot[:20]  # Limit to 20 pools per adapter

                    for (token_in, token_out, fee) in tracked_snapshot:
                        async def refresh_pool(adapter=adapter, token_in=token_in, token_out=token_out, fee=fee):
                            async with semaphore:
                                try:
                                    pool = await asyncio.wait_for(
                                        maybe_await(adapter.get_pool(token_in, token_out, fee)),
                                        timeout=5.0
                                    )
                                    if pool:
                                        await asyncio.wait_for(
                                            self._get_cached_pool_state(adapter, pool, token_in, token_out, fee),
                                            timeout=10.0
                                        )
                                except asyncio.TimeoutError:
                                    logger.debug(f"Pool refresh timeout for {adapter.dex_name}: {token_in}/{token_out}")
                                except Exception as e:
                                    logger.debug(f"Pool refresh error for {adapter.dex_name}: {e}")

                        refresh_tasks.append(refresh_pool())

                if refresh_tasks:
                    # Execute in smaller batches to prevent overwhelming
                    batch_size = 10
                    for i in range(0, len(refresh_tasks), batch_size):
                        batch = refresh_tasks[i:i + batch_size]
                        await asyncio.gather(*batch, return_exceptions=True)
                        await asyncio.sleep(0.1)  # Small delay between batches

            except Exception as e:
                logger.debug(f"Pool refresher cycle error: {e}")
                await asyncio.sleep(5.0)  # Longer sleep on error

            await asyncio.sleep(self.pool_cache_ttl)

    async def execute_opportunity(self, opportunity: ArbitrageOpportunity):
        """
        Execute an opportunity using the contract executor.
        """
        if self.contract_executor:
            tokens = [token.address for token in opportunity.tokens_path]
            pools = [pool.address for pool in opportunity.tokens_path]
            fees = [x.fee_tier for x in opportunity.trading_path]
            borrowToken = tokens[0]
            profitToken = tokens[:-1]
            if opportunity.buy_pair.protocol_version == 'v2':
                amountIn = await calcBorrowAmountV2(pools, borrowToken, profitToken, self.adapters.get('uniswap_v2'), 1)
            elif opportunity.buy_pair.protocol_version == 'v3':
                amountIn = await calcBorrowAmountV3(pools, borrowToken, profitToken, self.adapters.get('uniswap_v3'), 1)
            else:
                amountIn = 0
            
            try:
                tx_hash = await self.contract_executor.execute_arbitrage(
                    tokens, pools, fees, amountIn, borrowToken, profitToken, 0, 0
                )
                receipt = await self.engine.wait_for_transaction(tx_hash)
                profit = await self.contract_executor.extract_profit(receipt)
                return ExecutionResult(
                    opportunity_id=opportunity.opportunity_id,
                    success=True,
                    profit_usd=profit,
                    gas_cost_usd=Decimal("0.01"),
                    execution_time=2.0,
                    transaction_hash=tx_hash
                )
            except Exception as e:
                logger.error(f"Error executing cross arbitrage via contract executor: {e}")
                return ExecutionResult(
                    opportunity_id=opportunity.opportunity_id,
                    success=False,
                    profit_usd=Decimal("0.00"),
                    gas_cost_usd=Decimal("0.01"),
                    execution_time=2.0,
                    transaction_hash=""
                )
        return None
    # -------------------------
    # Util
    # -------------------------

    async def _get_transaction_details(self, tx_hash: str):
        try:
            if hasattr(self.engine, "get_pending_transaction"):
                return await maybe_await(self.engine.get_pending_transaction(tx_hash))
        except Exception:
            pass
        try:
            async with AsyncSemaphoreContext(self.rpc_semaphore):
                return self.w3.eth.get_transaction(tx_hash) if self.w3 else None
        except Exception as e:
            logger.debug("Failed to fetch tx %s: %s", tx_hash, e)
            return None

    async def _notify_callbacks(self, opportunity: ArbitrageOpportunity):
        for cb in self.opportunity_callbacks:
            try:
                await cb(opportunity)
            except Exception as e:
                logger.error("Callback error: %s", e)


# ---- Helpers ----
async def maybe_await(x):
    if asyncio.iscoroutine(x):
        return await x
    return x


class AsyncSemaphoreContext:
    def __init__(self, sem: asyncio.Semaphore):
        self.sem = sem

    async def __aenter__(self):
        await self.sem.acquire()

    async def __aexit__(self, exc_type, exc, tb):
        try:
            self.sem.release()
        except Exception:
            pass
