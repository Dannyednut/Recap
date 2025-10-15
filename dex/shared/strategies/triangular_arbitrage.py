import asyncio
import logging
import time
import traceback
from decimal import Decimal
from typing import Dict, List, Tuple, Any, Optional, Set, Callable
from datetime import datetime

logger = logging.getLogger(__name__)

# Models (assume these exist in your shared models)
from dex.shared.models.arbitrage_models import (
    ArbitrageOpportunity,
    DexPair,
    Token,
    ExecutionResult
)
from dex.shared.interfaces.base_engine import BaseArbitrageStrategy

# Protocol utilities
from dex.shared.protocols.protocol_manager import ProtocolManager
from dex.shared.executors.swap_orchestrator import SwapOrchestrator
from dex.shared.token_discovery import EVMTokenDiscoveryService
from dex.shared.executors.contract_executor import ContractExecutor
from dex.shared.utils.optimality_solver import calcBorrowAmountV2, calcBorrowAmountV3

PRIORITY_TOKENS = {"USDT", "USDC", "WETH", "WBTC", "DAI", "BUSD", "WBNB", "WMATIC"}  # used to filter/score triangles


class TriangularArbitrageEngine(BaseArbitrageStrategy):
    """
    Triangular arbitrage engine that:
      - discovers triangular paths per adapter/dex,
      - monitors prices continuously,
      - exposes a scan_opportunities() poller,
      - executes found opportunities via contract, router, or adapter.
    """

    def __init__(
        self, 
        engine, 
        config, 
        protocol_manager: ProtocolManager, 
        token_discovery: EVMTokenDiscoveryService, 
        contract_executor: ContractExecutor
    ):
        """
        engine: EthereumEngine (or similar) instance
        chain: "ethereum", "bsc", "polygon", ...
        protocol_manager: ProtocolManager instance (provides adapters map)
        """
        self.engine = engine
        self.chain = getattr(config, "CHAIN_NAME", "ethereum")
        self.pm = protocol_manager  # ProtocolManager instance
        self.token_discovery = token_discovery
        self.adapters: Dict[str, Any] = {}  # dex_name -> adapter instance (populated during initialize)
        self.swap_orchestrator: Optional[SwapOrchestrator] = None
        self.contract_executor = contract_executor

        # Monitoring state
        # price_cache[dex_name][path_key] = {"rates": {...}, "timestamp": float}
        self.price_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.paths_by_dex: Dict[str, List[Tuple[str, str, str]]] = {}  # dex -> list of (A,B,C)
        self.path_lookup: Dict[str, List[Tuple[str, str, str]]] = {}  # token -> paths that include it
        self.reconnect_delay = getattr(self.engine, "reconnect_delay", 30)
        self.running = False
        self.scanning = False
        self.is_initialized = False

        # parameters
        self.min_profit_pct = Decimal("0.2")  # 0.2% default triangular profit threshold

        # concurrency
        self._monitor_tasks: List[asyncio.Task] = []
        
        # Callback infrastructure for real-time notifications
        self.opportunity_callbacks: List[Callable] = []

    # ---------------------------
    # initialization / discovery
    # ---------------------------
    async def initialize(self) -> None:
        """Initialize adapters from protocol manager and prepare discovery"""
        if self.is_initialized:
            return self.is_initialized

        logger.info("Initializing TriangularArbitrageEngine...")
        # Ensure protocol manager is initialized
        if not self.pm.is_initialized:
            await self.pm.initialize()

        # Populate adapters mapping
        self.adapters = self.pm.adapters

        # Swap orchestrator for router-level execution
        self.swap_orchestrator = SwapOrchestrator(self.engine, self.chain, self.pm)

        logger.info("TriangularArbitrageEngine initialized.")
        self.is_initialized = True
        return self.is_initialized

    async def _discover_all_adapter_paths(self) -> None:
        """
        Discover tokens/pairs for each adapter and generate triangular paths.
        We'll create simplified paths (A->B->C->A) using pairs discovered by adapter.
        """
        logger.info("Discovering triangular paths for each adapter...")
        self.paths_by_dex = {}
        self.path_lookup = {}

        for dex_name, adapter in self.adapters.items():
            try:
                # try to find tokens via adapter-specific methods
                # Prefer adapter.get_all_pairs() or get_pairs_for_tokens()
                paths = await self._generate_triangular_paths_for_adapter(adapter, dex_name)
                self.paths_by_dex[dex_name] = paths

                # build lookup map
                for triple in paths:
                    a, b, c = triple
                    self.path_lookup.setdefault(a, []).append((dex_name, a, b, c))
                    self.path_lookup.setdefault(b, []).append((dex_name, a, b, c))
                    self.path_lookup.setdefault(c, []).append((dex_name, a, b, c))

                # init price cache
                self.price_cache.setdefault(dex_name, {})
                logger.info(f"[{dex_name}] discovered {len(paths)} triangular paths")
            except Exception as e:
                logger.warning(f"Failed to discover paths for {dex_name}: {e}")

    async def _generate_triangular_paths_for_adapter(self, adapter, dex_name: str) -> List[Tuple[str, str, str]]:
        """
        Generate triangular paths for adapter.
        Approach:
          - get list of active pairs from adapter (limited) or tokens from discovery service
          - build graph (token -> set(tokens)) and then find triangles (A-B-C-A)
          - filter using priority tokens and liquidity heuristics
        """

        # Try to fetch some pairs: prefer adapter.get_all_pairs(limit) if available
        token_pairs = []  # list of (token0, token1)
        try:
            # adapter may have get_all_pairs or get_pairs_for_tokens; attempt both
            if hasattr(adapter, "get_all_pairse"):
                pairs_map = await adapter.get_all_pairs()
                logger.info(f"[{dex_name}] fetched {len(pairs_map)} pairs")
                for dp in pairs_map.values():
                    token_pairs.append((dp.token_a.address.lower(), dp.token_b.address.lower()))
            else:
                token_addresses = self.token_discovery.get_discovered_token_addresses()
                # get pairs for tokens subset
                pair_map = [self.token_discovery.get_pairs_for_token(t, dex_name) for t in token_addresses]
                pair_map = [p for sublist in pair_map for p in sublist if p is not None]
                logger.info(f"[{dex_name}] fetched {len(pair_map)} pairs")
                for dp in pair_map:
                    token_pairs.append((dp.token_a.address.lower(), dp.token_b.address.lower()))
        except Exception as e:
            logger.error(f"[{dex_name}] pair discovery fallback: {e}")

        # Build adjacency
        adj: Dict[str, Set[str]] = {}
        for a, b in token_pairs:
            adj.setdefault(a, set()).add(b)
            adj.setdefault(b, set()).add(a)

        # Find triangles (A-B-C-A). Use simple algorithm; avoid duplicates
        triangles: Set[Tuple[str, str, str]] = set()
        tokens = list(adj.keys())
        for a in tokens:
            for b in adj.get(a, []):
                for c in adj.get(b, []):
                    if c == a:
                        continue
                    if a in adj.get(c, set()):  # triangle found
                        # canonical ordering to avoid permutations (smallest address first)
                        triple = tuple(sorted([a, b, c]))
                        triangles.add(triple)

        # Filter and select triads: prefer triads containing priority tokens
        filtered = []
        for a, b, c in triangles:
            # revert to an oriented path A->B->C such that we can express A->B, B->C, C->A trades.
            # pick an orientation that includes at least one priority token when possible
            orientation_found = False
            for perm in [(a, b, c), (b, c, a), (c, a, b)]:
                if any(tok.upper() for tok in perm):
                    filtered.append(perm)
                    orientation_found = True
                    break
            if not orientation_found:
                # keep one orientation for non-priority
                filtered.append((a, b, c))

        # Limit count per adapter to keep monitoring manageable
        max_paths = 500
        return filtered[:max_paths]

    # ---------------------------
    # Monitoring / scanning
    # ---------------------------
    async def start_monitoring(self):
        """Start background monitoring tasks for each adapter and a scanner."""
        if self.running:
            return
        self.running = True
        logger.info(f"[{self.chain.title()}] Starting triangular monitoring tasks...")

        # discover token lists & candidate triangular paths for each adapter
        await self._discover_all_adapter_paths()

        # Tasks per adapter
        for dex_name, adapter in self.adapters.items():
            task = asyncio.create_task(self._adapter_monitor_loop(dex_name, adapter))
            self._monitor_tasks.append(task)

        # Continuous scanning loop (aggregates opportunities from price cache)
        scan_task = asyncio.create_task(self._continuous_scan_loop())
        self._monitor_tasks.append(scan_task)

        if self._monitor_tasks:
            await asyncio.gather(*self._monitor_tasks, return_exceptions=True)

    async def start_scanning(self):
        """Start background scanning tasks. (used by pipeline)"""
        if self.scanning:
            logger.info(f"[{self.chain.title()}] Already scanning, returning early")
            return
        self.scanning = True
        
        logger.info(f"[{self.chain.title()}] Triangular arbitrage starting {len(self.adapters)} adapters")

        # discover token lists & candidate triangular paths for each adapter
        await self._discover_all_adapter_paths()

        for dex_name, adapter in self.adapters.items():
            task = asyncio.create_task(self._adapter_monitor_loop(dex_name, adapter))
            self._monitor_tasks.append(task)
            logger.info(f"[{self.chain.title()}] Started triangular monitoring task for {dex_name}")
        
        logger.info(f"[{self.chain.title()}] Triangular arbitrage started {len(self._monitor_tasks)} monitoring tasks")
        # Don't await - let tasks run in background

    async def stop_monitoring(self):
        """Stop background tasks."""
        self.running = False
        for t in self._monitor_tasks:
            t.cancel()
        self._monitor_tasks = []

    async def _adapter_monitor_loop(self, dex_name: str, adapter) -> None:
        """
        Periodically update prices for the adapter's paths.
        Strategy:
           - build a list of token pairs from paths and call adapter.get_multiple_prices()
           - store top-of-book rates in price_cache
        """
        logger.info(f"[{self.chain.title()}] [{dex_name}] monitor loop started")
        while self.running:
            try:
                paths = self.paths_by_dex.get(dex_name, [])[:200]  # limit per interval
                if not paths:
                    await asyncio.sleep(self.reconnect_delay)
                    continue

                token_pairs = []
                for a, b, c in paths:
                    token_pairs.append((a, b))
                    token_pairs.append((b, c))
                    token_pairs.append((c, a))

                # dedupe token_pairs
                token_pairs = list({(x, y) for x, y in token_pairs})
                # call adapter to fetch multiple prices
                if not token_pairs:
                    await asyncio.sleep(self.reconnect_delay)
                    continue

                try:
                    prices = await adapter.get_multiple_prices(token_pairs)
                except Exception:
                    # Some adapters expect different param names; try fallback per-pair
                    prices = {}
                    for t0, t1 in token_pairs:
                        try:
                            p = await adapter.get_token_price(t0, t1)
                            if p:
                                prices[f"{t0}/{t1}"] = p
                        except Exception:
                            continue
                
                logger.info(f"[{self.chain.title()}] [{dex_name}] Fetched {len(prices)} prices")
                # write into cache as rates per path
                now_ts = time.time()
                for a, b, c in paths:
                    rate_ab = prices.get(f"{a}/{b}") or prices.get(f"{b}/{a}")
                    rate_bc = prices.get(f"{b}/{c}") or prices.get(f"{c}/{b}")
                    rate_ca = prices.get(f"{c}/{a}") or prices.get(f"{a}/{c}")
                    if not rate_ab or not rate_bc or not rate_ca:
                        continue

                    # compute triangular synthetic result: start with 1 unit of A
                    # A -> B at rate_ab (if price is tokenA in terms of tokenB, ensure correct direction)
                    # Note: adapters return price as token_a in terms of token_b (we assume format tokenA/tokenB => price)
                    # We'll treat price strings as Decimal already
                    try:
                        # Normalize: price mapping keys used above follow tokenA/tokenB convention
                        # so rate_ab is price A->B (units of B per A). Similarly for others.
                        synthetic = Decimal("1")
                        synthetic = synthetic * Decimal(str(rate_ab))  # A -> B
                        synthetic = synthetic * Decimal(str(rate_bc))  # B -> C
                        synthetic = synthetic * Decimal(str(rate_ca))  # C -> A
                    except Exception:
                        continue

                    # profit percentage = (synthetic - 1) * 100
                    profit_pct = (synthetic - Decimal("1")) * Decimal("100")
                    path_key = f"{dex_name}:{a}|{b}|{c}"
                    self.price_cache.setdefault(dex_name, {})[path_key] = {
                        "synthetic": synthetic,
                        "profit_pct": profit_pct,
                        "rates": {"ab": rate_ab, "bc": rate_bc, "ca": rate_ca},
                        "timestamp": now_ts,
                        "tokens": (a, b, c),
                    }

                await asyncio.sleep(self.reconnect_delay)

            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.error(f"[{dex_name}] monitor loop error: {e}\n{traceback.format_exc()}")
                await asyncio.sleep(self.reconnect_delay)

    async def _continuous_scan_loop(self):
        """Continuously scan cached paths for opportunities and persist them to engine."""
        logger.info("Starting triangular continuous scan loop...")
        while self.running:
            try:
                now_ts = time.time()
                for dex_name, cache in self.price_cache.items():
                    for path_key, info in list(cache.items()):
                        # skip stale
                        if now_ts - info["timestamp"] > 120:
                            continue
                        profit_pct: Decimal = Decimal(info["profit_pct"])
                        if profit_pct > self.min_profit_pct:
                            gas_cost_usd = 0
                            for i in range(3):
                                tx_data = await self.adapters[dex_name].build_swap_tx(info["tokens"][i], info["tokens"][i+1], Decimal(str(self.config.MAX_TRADE_SIZE_ETH)), self.engine.wallet_address)
                                if not tx_data:
                                    # Estimate profit in USD
                                    gas_cost = await self._estimate_arbitrage_gas_cost()
                                else:
                                    eth_price = await self.adapters[dex_name].get_eth_price()
                                    gas = await self.engine.estimate_gas(tx_data)
                                    gas_cost = Decimal(gas/1e18) * eth_price
                                gas_cost_usd += gas_cost
                                profit_amount_usd = Decimal(str(self.config.MAX_TRADE_SIZE_ETH)) * profit_pct / 100
                                net_profit_usd = profit_amount_usd - gas_cost_usd
                            # build ArbitrageOpportunity model
                            a, b, c = info["tokens"]
                            # create DexPair minimal objects
                            tokenA = Token(address=a, symbol="T", name="TokenA", decimals=18)
                            tokenB = Token(address=b, symbol="T", name="TokenB", decimals=18)
                            tokenC = Token(address=c, symbol="T", name="TokenC", decimals=18)
                            buy_pair = DexPair(address="", token_a=tokenA, token_b=tokenB, dex_name=dex_name, protocol_version=getattr(self.adapters[dex_name], "protocol_version", "v2"))
                            mid_pair = DexPair(address="", token_a=tokenB, token_b=tokenC, dex_name=dex_name, protocol_version=getattr(self.adapters[dex_name], "protocol_version", "v2"))
                            sell_pair = DexPair(address="", token_a=tokenC, token_b=tokenA, dex_name=dex_name, protocol_version=getattr(self.adapters[dex_name], "protocol_version", "v2"))
                            opp = ArbitrageOpportunity(
                                opportunity_id=f"tri_{dex_name}_{a[:8]}_{b[:8]}_{int(now_ts)}",
                                strategy_type="triangular",
                                chain=self.chain,
                                profit_percentage=float(profit_pct),
                                profit_amount_usd=profit_amount_usd,
                                gas_cost_usd=gas_cost_usd,
                                net_profit_usd=net_profit_usd,
                                detected_at=datetime.now(),
                                # tokens_path: A->B->C
                                buy_pair=buy_pair,
                                sell_pair=sell_pair,
                                buy_price=float(info["rates"]["ab"]) if info["rates"].get("ab") else 0.0,
                                sell_price=float(info["rates"]["bc"]) if info["rates"].get("bc") else 0.0,
                                # add tokens_path & amounts for execution stage
                                trading_path=[buy_pair, mid_pair, sell_pair],
                                tokens_path=[tokenA, tokenB, tokenC],
                            )
                            
                            # REAL-TIME CALLBACK NOTIFICATION (immediate)
                            await self._notify_opportunity_callbacks(opp)
                            
                            # persist opportunity (engine handles caching/storage)
                            await self.engine.save_opportunity(opp, "TriangularOpportunity")
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.error(f"Triangular scan loop error: {e}\n{traceback.format_exc()}")
                await asyncio.sleep(5)

    # ---------------------------
    # Polling (manual scan)
    # ---------------------------
    async def scan_opportunities(self) -> List[ArbitrageOpportunity]:
        """
        Synchronous scanning method that inspects current cached paths and returns
        a list of fresh opportunities (useful for REST endpoints or on-demand).
        """
        out = []
        now_ts = time.time()
        for dex_name, cache in self.price_cache.items():
            for path_key, info in cache.items():
                if now_ts - info["timestamp"] > 120:
                    continue
                profit_pct = Decimal(info["profit_pct"])
                if profit_pct > self.min_profit_pct:
                    a, b, c = info["tokens"]
                    tokenA = Token(address=a, symbol="T", name="TokenA", decimals=18)
                    tokenB = Token(address=b, symbol="T", name="TokenB", decimals=18)
                    tokenC = Token(address=c, symbol="T", name="TokenC", decimals=18)
                    buy_pair = DexPair(address="", token_a=tokenA, token_b=tokenB, dex_name=dex_name, protocol_version=getattr(self.adapters[dex_name], "protocol_version", "v2"))
                    mid_pair = DexPair(address="", token_a=tokenB, token_b=tokenC, dex_name=dex_name, protocol_version=getattr(self.adapters[dex_name], "protocol_version", "v2"))
                    sell_pair = DexPair(address="", token_a=tokenC, token_b=tokenA, dex_name=dex_name, protocol_version=getattr(self.adapters[dex_name], "protocol_version", "v2"))
                    opp = ArbitrageOpportunity(
                        opportunity_id=f"tri_{dex_name}_{a[:8]}_{b[:8]}_{int(now_ts)}",
                        strategy_type="triangular",
                        chain=self.chain,
                        profit_percentage=float(profit_pct),
                        profit_amount_usd=0.0,
                        gas_cost_usd=0.0,
                        net_profit_usd=0.0,
                        detected_at=datetime.now(),
                        buy_pair=buy_pair,
                        sell_pair=sell_pair,
                        buy_price=float(info["rates"]["ab"]) if info["rates"].get("ab") else 0.0,
                        sell_price=float(info["rates"]["bc"]) if info["rates"].get("bc") else 0.0,
                        trading_path=[buy_pair, mid_pair, sell_pair],
                        tokens_path=[tokenA, tokenB, tokenC, tokenA],
                    ) 
                    out.append(opp)
        return out

    # ---------------------------
    # Execution
    # ---------------------------
    async def execute_opportunity(self, opportunity: ArbitrageOpportunity, amount_in: Decimal = None, mode: str = "contract_executor") -> ExecutionResult:
        """
        Execute a triangular opportunity.
        mode:
          - contract_executor: use flashloan/atomic contract (if available)
          - router_level: use SwapOrchestrator to build router-level multicall (if available)
          - adapter_level: call adapter.execute_swap sequentially (supports same-dex multi-hop where supported)
        """
        try:
            # mode contract
            if mode == "contract_executor" and hasattr(self, "contract_executor") and self.contract_executor:
                tokens = [token.address for token in opportunity.tokens_path]
                pools = [pool.address for pool in opportunity.tokens_path]
                fees = [x.fee_tier for x in opportunity.trading_path]
                borrowToken = tokens[0]
                profitToken = tokens[:-1]

                # Use arbitrary amountIn
                if opportunity.buy_pair.protocol_version == 'v2':
                    amountIn = await calcBorrowAmountV2(pools, borrowToken, profitToken, self.adapters.get('uniswap_v2'), 1)
                elif opportunity.buy_pair.protocol_version == 'v3':
                    amountIn = await calcBorrowAmountV3(pools, borrowToken, profitToken, self.adapters.get('uniswap_v3'), 1)
                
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
                    
            # router level (SwapOrchestrator)
            if mode == "router_level" and self.swap_orchestrator:
                wallet_address = self.engine.wallet_address

                # Build legs from opportunity
                tokens = opportunity.tokens  # [tokenA, tokenB, tokenC]
                legs = [
                    {
                        "adapter": opportunity.trading_path[0].dex_name,
                        "token_in": tokens[0].address,
                        "token_out": tokens[1].address,
                    },
                    {
                        "adapter": opportunity.trading_path[1].dex_name,
                        "token_in": tokens[1].address,
                        "token_out": tokens[2].address,
                    },
                    {
                        "adapter": opportunity.trading_path[2].dex_name,
                        "token_in": tokens[2].address,
                        "token_out": tokens[0].address,
                    },
                ]

                # Delegate execution to orchestrator
                result = await self.swap_orchestrator.execute_triangular_arbitrage(
                    legs=legs,
                    amount_in = amount_in,
                    wallet_address=wallet_address,
                )
                return ExecutionResult(opportunity_id=opportunity.opportunity_id, success=result['sucess'], tx=result['legs'], gas_used=0, gas_price=0)
            

            # === adapter_level execution ===
            # If entire triangle is on single dex and adapter supports multi-hop, call adapter.execute_swap with path.
            tokens = opportunity.tokens_path
            if not tokens or len(tokens) < 3:
                raise Exception("Invalid token path in opportunity")

            # detect if all legs are same dex
            dex_candidates = set()
            # try find adapters for each hop
            hop_adapters = []
            for i in range(3):
                hop_from = tokens[i].address
                hop_to = tokens[(i + 1) % 3].address
                # try find adapter that has pair for this hop (prefer same dex as buy_pair)
                # Use ProtocolManager.get_adapter() or local adapters map
                found_adapter = None
                # prefer adapter from opportunity buy_pair.dex_name
                pref = opportunity.buy_pair.dex_name
                if pref and pref in self.adapters:
                    found_adapter = self.adapters[pref]
                    # confirm pair exists
                    try:
                        addr = await found_adapter.get_pair_address(hop_from, hop_to)
                        if not addr:
                            found_adapter = None
                    except Exception:
                        found_adapter = None

                if not found_adapter:
                    # fallback: check every adapter for pair availability
                    for name, ad in self.adapters.items():
                        try:
                            addr = await ad.get_pair_address(hop_from, hop_to)
                            if addr:
                                found_adapter = ad
                                break
                        except Exception:
                            continue

                if not found_adapter:
                    # allow execution even if pair lookup failed; we'll try calling adapter.execute_swap directly
                    # default to buy_pair adapter for first hop
                    found_adapter = self.adapters.get(opportunity.buy_pair.dex_name)

                hop_adapters.append(found_adapter)
                dex_candidates.add(getattr(found_adapter, "dex_name", "unknown"))

            # if all hops on same adapter and adapter supports multi-hop path, use single adapter.execute_swap with path list
            if len(dex_candidates) == 1:
                adapter = hop_adapters[0]
                path_addresses = [t.address for t in tokens]
                # ensure approval for first token to adapter router
                await self.engine.approve_spender(token=tokens[0].address, owner=self.engine.wallet_address, spender=adapter.router_address, amount=int(amount_in))
                # call adapter.execute_swap with multi-hop path
                result = await adapter.execute_swap(amount_in=amount_in, min_amount_out=Decimal(0), path=path_addresses, to_address=self.engine.wallet_address)
                # result expected to contain tx hash or transaction object
                tx_hash = None
                if isinstance(result, dict):
                    tx_hash = result.get("transaction", {}).get("hash") or result.get("tx_hash") or result.get("transaction")
                return ExecutionResult(opportunity_id=opportunity.opportunity_id, success=True, tx_hash=tx_hash or "", gas_used=0, gas_price=0)

            # else: cross-dex sequential execution (adapter per hop)
            current_amount = amount_in
            tx_hashes = []
            for i in range(3):
                ad = hop_adapters[i]
                if ad is None:
                    raise Exception("No adapter available for hop")

                from_addr = tokens[i].address
                to_addr = tokens[(i + 1) % 3].address

                # ensure approval for adapter router
                await self.engine.approve_spender(token=from_addr, owner=self.engine.wallet_address, spender=ad.router_address, amount=int(current_amount))

                # if adapter supports path list we can pass a two-token path (single-hop)
                path = [from_addr, to_addr]
                swap_res = await ad.execute_swap(amount_in=current_amount, min_amount_out=Decimal(0), path=path, to_address=self.engine.wallet_address)
                # extract resulting amount for next hop if adapter returns it; otherwise, assume no change (best-effort)
                next_amount = None
                if isinstance(swap_res, dict):
                    # expected keys: "amount_out", "transaction", "tx_hash"
                    next_amount = swap_res.get("amount_out") or swap_res.get("amounts_out") or None
                    tx = swap_res.get("transaction") or swap_res.get("tx_hash") or swap_res.get("tx")
                    if tx:
                        # if transaction object returned, attempt to extract hash field if present
                        if isinstance(tx, dict) and tx.get("hash"):
                            tx_hashes.append(tx.get("hash"))
                        elif isinstance(tx, str):
                            tx_hashes.append(tx)
                if next_amount:
                    try:
                        current_amount = Decimal(next_amount)
                    except Exception:
                        # if adapter returned int wei convert that to Decimal (best-effort - adapters should return Decimal)
                        current_amount = Decimal(str(next_amount))
                # small sleep to avoid mempool congestion
                await asyncio.sleep(0.5)

            # done cross-dex sequential
            return ExecutionResult(opportunity_id=opportunity.opportunity_id, success=True, tx_hash=tx_hashes[-1] if tx_hashes else "", gas_used=0, gas_price=0)

        except Exception as e:
            logger.error(f"Triangular execution failed: {e}\n{traceback.format_exc()}")
            return ExecutionResult(opportunity_id=getattr(opportunity, "opportunity_id", "unknown"), success=False, tx_hash="", gas_used=0, gas_price=0, error_message=str(e))

    async def calculate_profit(self, opportunity: ArbitrageOpportunity) -> Decimal:
        """Calculate potential profit including gas costs"""
        return opportunity.net_profit_usd

    async def _estimate_arbitrage_gas_cost(self) -> Decimal:
        """Estimate gas cost for arbitrage transaction"""
        try:
            # Get current gas price
            gas_price    = await self.engine.get_gas_price()
        
            # Estimate gas usage for cross-DEX arbitrage
            estimated_gas = 300000  # Conservative estimate for DEX arbitrage
            
            # Calculate cost in ETH
            gas_cost_wei = gas_price * estimated_gas
            gas_cost_eth = Decimal(gas_cost_wei) / Decimal(10**18)
            
            # Convert to USD (simplified - using ETH price from monitoring pairs)
            eth_price_usd = await self.adapters.get("uniswap_v2").get_eth_price()
            gas_cost_usd = gas_cost_eth * eth_price_usd
            
            return gas_cost_usd
            
        except Exception as e:
            logger.error(f"Error estimating gas cost: {e}")
            return Decimal("50")  # Fallback to $50 gas cost
    
    # async def _get_eth_price_usd(self) -> Decimal:
    #     """Get real ETH price in USD from DEX contracts"""
    #     try:
    #         # WETH and USDC addresses on Ethereum mainnet
    #         weth_address = "0xfFf9976782d46CC05630D1f6eBAb18b2324d6B14"
    #         usdc_address = "0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984"
            
    #         # Try to get price from Uniswap V3 first (usually most accurate)
    #         eth_price = await self.adapters.get("uniswap_v3").get_token_price(weth_address, usdc_address)
    #         if eth_price and eth_price > 0:
    #             return eth_price
            
    #         # Fallback to Uniswap V2
    #         eth_price = await self.adapters.get("uniswap_v2").get_token_price(weth_address, usdc_address)
    #         if eth_price and eth_price > 0:
    #             return eth_price
            
    #         # Look in cached prices as final fallback
    #         for dex_cache in self.price_cache.values():
    #             for pair_key, price_data in dex_cache.items():
    #                 if "USDT" in pair_key or "USDC" in pair_key:
    #                     return price_data["price"]
            
    #         # Default fallback price
    #         return Decimal("3200.00")
            
        except Exception as e:
            logger.error(f"Error getting ETH price: {e}")
            return Decimal("3200.00")
    
    def add_opportunity_callback(self, callback: Callable):
        """Add callback for real-time opportunity notifications"""
        self.opportunity_callbacks.append(callback)
        logger.info(f"Added opportunity callback to triangular arbitrage strategy")
    
    async def _notify_opportunity_callbacks(self, opportunity: ArbitrageOpportunity):
        """Notify all registered callbacks immediately when opportunity is found"""
        if self.opportunity_callbacks:
            for callback in self.opportunity_callbacks:
                try:
                    await callback(opportunity)
                except Exception as e:
                    logger.error(f"Error in triangular arbitrage opportunity callback: {e}")