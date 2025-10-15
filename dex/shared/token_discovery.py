# eth_discovery.py
import asyncio
import json
import logging
import os
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Dict, List, Optional, Set, Tuple

from web3 import AsyncWeb3
from web3.types import LogReceipt

# adapt these imports to your project structure
from .protocols.uniswap_v2_adapter import UniswapV2Adapter  # implements DexAdapter below
from .protocols.uniswap_v3_adapter import UniswapV3Adapter  # implements DexAdapter below
from .models.arbitrage_models import Token, DexPair
from dex.shared.abi_fetcher import get_contract_abi_with_fallback
from dex.shared.contract_addresses import get_base_tokens
from .utils.rate_limiter import DEFAULT_BATCH_PROCESSOR
logger = logging.getLogger(__name__)


# ------------------------------------------------------------
# Cache manager: persist/load tokens and pairs (dataclass -> dict via asdict)
# ------------------------------------------------------------
class CacheManager:
    def __init__(self, cache_dir: str, network: str):
        self.cache_dir = cache_dir
        os.makedirs(self.cache_dir, exist_ok=True)
        self.tokens_file = os.path.join(self.cache_dir, f"token_metadata_{network}.json")
        self.pairs_file = os.path.join(self.cache_dir, f"pair_metadata_{network}.json")

    async def save_tokens(self, token_metadata: Dict[str, dict]):
        tmp = self.tokens_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(token_metadata, f)
        os.replace(tmp, self.tokens_file)

    async def load_tokens(self) -> Dict[str, dict]:
        if not os.path.exists(self.tokens_file):
            return {}
        with open(self.tokens_file, "r") as f:
            return json.load(f)

    async def save_pairs(self, pair_metadata: Dict[str, List[dict]]):
        tmp = self.pairs_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(pair_metadata, f)
        os.replace(tmp, self.pairs_file)

    async def load_pairs(self) -> Dict[str, List[dict]]:
        if not os.path.exists(self.pairs_file):
            return {}
        with open(self.pairs_file, "r") as f:
            return json.load(f)


# ------------------------------------------------------------
# DexAdapter interface (abstract)
# - get_pairs_for_tokens(tokens): snapshot (existing)
# - discover_new_pairs(from_block, to_block): incremental (scan logs once)
# - optionally: start_event_listener(callback) to run a real-time listener (provider dependent)
# ------------------------------------------------------------
class DexAdapter(ABC):
    def __init__(self, adapter: 'DexAdapter', factory_address: str, dex_name: str, w3):
        self.adapter = adapter
        self.factory_address = factory_address
        self.dex_name = dex_name
        self.w3 = w3
        
        # Validate factory address
        if not factory_address or factory_address == "0x0000000000000000000000000000000000000000":
            logger.warning(f"[{self.dex_name}] Invalid factory address: {factory_address}. Skipping discovery.")

    @abstractmethod
    async def get_pairs_for_tokens(self, tokens: List[str]) -> Dict[str, DexPair]:
        """Return mapping pair_address -> DexPair dataclass for provided tokens (snapshot)."""

    @abstractmethod
    async def discover_new_pairs(self, from_block: int, to_block: int) -> List[DexPair]:
        """Return a list of DexPair objects for PairCreated/PoolCreated events in range."""


# ------------------------------------------------------------
# Adapter wrappers for Uniswap V2 & V3 that implement DexAdapter.
# We assume your existing adapters (UniswapV2Adapter / UniswapV3Adapter) provide:
# - factory_address
# - dex_name
# - snapshot method(s) - if not, the wrapper calls the adapter's methods.
# ------------------------------------------------------------
class UniswapV2AdapterWrapper(DexAdapter):
    def __init__(self, adapter: UniswapV2Adapter):
        super().__init__(adapter, adapter.factory_address, adapter.dex_name, adapter.engine.public_w3)

    async def get_pairs_for_tokens(self, tokens: List[str]) -> Dict[str, DexPair]:
        # adapter should implement async get_pairs_for_tokens returning dict pair_address -> DexPair
        return await self.adapter.get_pairs_for_tokens(tokens)
    
    async def stream_pairs_for_tokens(self, tokens: List[str]):
        """
        Stream pair discovery results using batch processor
        Yields: (batch_number, batch_results) for each completed batch
        """
        
        # Get tasks from adapter
        tasks = await self.adapter.get_pairs_for_tokens(tokens, return_tasks=True)
        
        if not tasks:
            return
            
        # Stream results using batch processor
        total_batches = (len(tasks) - 1) // DEFAULT_BATCH_PROCESSOR.batch_size + 1 if tasks else 0
        async for batch_num, batch_results in DEFAULT_BATCH_PROCESSOR.stream_batches(
            tasks, return_exceptions=True, name=f"{self.dex_name}_pairs_streaming"
        ):
            logger.info(f"[{self.dex_name}] Processing batch {batch_num}/{total_batches} with {len(batch_results)} results")
            
            # Convert batch results to dict format
            batch_dict = {}
            for result in batch_results:
                if isinstance(result, Exception):
                    logger.debug(f"[{self.dex_name}] Expected exception in pair creation: {result}")
                elif result and hasattr(result, 'address'):
                    batch_dict[result.address] = result
            
            yield batch_num, batch_dict

    async def discover_new_pairs(self, from_block: int, to_block: int) -> List[DexPair]:
        """
        Scan PairCreated event logs once across factory to gather all new pairs in this block range.
        Returns list of DexPair (token-only metadata - address fields filled; other fields can be populated later).
        """
        # Skip discovery if factory address is invalid
        if not self.factory_address or self.factory_address == "0x0000000000000000000000000000000000000000":
            logger.warning(f"[{self.dex_name}] Skipping discovery - invalid factory address")
            return []
            
        # PairCreated(address indexed token0, address indexed token1, address pair, uint)
        pair_sig = self.w3.keccak(text="PairCreated(address,address,address,uint256)").hex()
        try:
            # Validate block range to prevent API errors
            if to_block - from_block > 2000:
                logger.warning(f"[{self.dex_name}] Block range too large ({from_block}-{to_block}), limiting to 2000 blocks")
                to_block = from_block + 2000
            
            # Debug logging for troubleshooting
            logger.info(f"[{self.dex_name}] Querying logs: factory={self.factory_address}, blocks={from_block}-{to_block}")
            
            # Ensure factory address is properly checksummed
            factory_address = self.w3.to_checksum_address(self.factory_address)
            
            logs: List[LogReceipt] = await self.w3.eth.get_logs(
                {
                    "fromBlock": hex(from_block),
                    "toBlock": hex(to_block),
                    "address": factory_address,
                    "topics": [pair_sig],
                }
            )
        except Exception as e:
            logger.error(f"[{self.dex_name}] error fetching logs from block {from_block} to {to_block}: {e}")
            # If it's a 400 error, the factory address might be wrong or block range invalid
            if "400" in str(e) or "Bad Request" in str(e):
                logger.error(f"[{self.dex_name}] Bad Request - check factory address: {self.factory_address}")
            return []

        results: List[DexPair] = []
        for log in logs:
            topics = log["topics"]
            # topics[1] = token0 indexed, topics[2] token1
            token0 = self.w3.to_checksum_address("0x" + topics[1].hex()[-40:])
            token1 = self.w3.to_checksum_address("0x" + topics[2].hex()[-40:])
            pair_addr = self.w3.to_checksum_address("0x" + log["data"].hex()[-40:])

            dp = DexPair(
                address=pair_addr,
                token_a=Token(address=token0),
                token_b=Token(address=token1),
                dex_name=self.dex_name,
                protocol_version="v2",
            )
            results.append(dp)
        return results


class UniswapV3AdapterWrapper(DexAdapter):
    def __init__(self, adapter: UniswapV3Adapter):
        super().__init__(adapter, adapter.factory_address, adapter.dex_name, adapter.engine.public_w3)

    async def get_pairs_for_tokens(self, tokens: List[str]) -> Dict[str, DexPair]:
        pools_by_pair = await self.adapter.get_pools_for_tokens(tokens)
        results: Dict[str, DexPair] = {}
        for pair_pools in pools_by_pair.values():
            for pool in pair_pools:
                results[pool.address] = pool
        return results
    
    async def stream_pairs_for_tokens(self, tokens: List[str]):
        """
        Stream pool discovery results using batch processor
        Yields: (batch_number, batch_results) for each completed batch
        """        
        # Get tasks from adapter
        tasks = await self.adapter.get_pools_for_tokens(tokens, return_tasks=True)
        
        if not tasks:
            return
            
        # Stream results using batch processor
        total_batches = (len(tasks) - 1) // DEFAULT_BATCH_PROCESSOR.batch_size + 1 if tasks else 0
        async for batch_num, batch_results in DEFAULT_BATCH_PROCESSOR.stream_batches(
            tasks, return_exceptions=True, name=f"{self.dex_name}_pools_streaming"
        ):
            logger.info(f"[{self.dex_name}] Processing batch {batch_num}/{total_batches} with {len(batch_results)} results")
            
            # Convert batch results to dict format (V3 returns pools, flatten to pair dict)
            batch_dict = {}
            for result in batch_results:
                if isinstance(result, Exception):
                    logger.debug(f"[{self.dex_name}] Expected exception in pool creation: {result}")
                elif result and hasattr(result, 'address'):
                    batch_dict[result.address] = result
            
            yield batch_num, batch_dict

    async def discover_new_pairs(self, from_block: int, to_block: int) -> List[DexPair]:
        """
        Scan PoolCreated(address token0, address token1, uint24 fee, int24 tickSpacing, address pool)
        Data layout: non-indexed fields appear in 'data' (ABI-packed, 32-byte slots).
        """
        # Skip discovery if factory address is invalid
        if not self.factory_address or self.factory_address == "0x0000000000000000000000000000000000000000":
            logger.warning(f"[{self.dex_name}] Skipping discovery - invalid factory address")
            return []
            
        pool_sig = self.w3.keccak(text="PoolCreated(address,address,uint24,int24,address)").hex()
        try:
            # Validate block range to prevent API errors
            if to_block - from_block > 2000:
                logger.warning(f"[{self.dex_name}] Block range too large ({from_block}-{to_block}), limiting to 2000 blocks")
                to_block = from_block + 2000
            
            # Debug logging for troubleshooting
            logger.info(f"[{self.dex_name}] Querying logs: factory={self.factory_address}, blocks={from_block}-{to_block}")
            
            # Ensure factory address is properly checksummed
            factory_address = self.w3.to_checksum_address(self.factory_address)
                
            logs: List[LogReceipt] = await self.w3.eth.get_logs(
                {
                    "fromBlock": hex(from_block),
                    "toBlock": hex(to_block),
                    "address": factory_address,
                    "topics": [pool_sig],
                }
            )
        except Exception as e:
            logger.error(f"[{self.dex_name}] error fetching logs from block {from_block} to {to_block}: {e}")
            # If it's a 400 error, the factory address might be wrong or block range invalid
            if "400" in str(e) or "Bad Request" in str(e):
                logger.error(f"[{self.dex_name}] Bad Request - check factory address: {self.factory_address}")
            return []

        results: List[DexPair] = []
        for log in logs:
            topics = log["topics"]
            token0 = self.w3.to_checksum_address("0x" + topics[1].hex()[-40:])
            token1 = self.w3.to_checksum_address("0x" + topics[2].hex()[-40:])

            # decode data: fee (32b), tickSpacing (32b), pool (last 20b)
            d = log["data"].hex()
            # remove '0x' if present
            if d.startswith("0x"):
                d = d[2:]
            fee = int(d[0:64], 16)
            # tickSpacing is next 32 bytes
            # tick_spacing = int(d[64:64 + 64], 16)
            pool_addr = self.w3.to_checksum_address("0x" + d[-40:])

            dp = DexPair(
                address=pool_addr,
                token_a=Token(address=token0),
                token_b=Token(address=token1),
                dex_name=self.dex_name,
                protocol_version="v3",
                fee_tier=fee
            )
            results.append(dp)
        return results


# ------------------------------------------------------------
# Main discovery service (modular)
# ------------------------------------------------------------
class EVMTokenDiscoveryService:
    def __init__(self, engine, config, adapters: Dict[str, str]):
        """
        engine: chain-specific execution engine with .w3
        config: chain config (with .chain_name, etc.)
        adapters: list of (adapter_type, dex_name)
            adapter_type: "v2" or "v3"
            dex_name: string, e.g. "uniswap_v2", "sushiswap_v2", "pancakeswap"
        """
        self.engine = engine
        self.w3: AsyncWeb3 = engine.w3
        self.config = config
        self.chain = config.CHAIN_NAME
        self.network = config.NETWORK

        # adapters registry (dex_name -> DexAdapter)
        self.adapters: Dict[str, DexAdapter] = {}

        # data stores
        self.discovered_tokens: Set[str] = set()
        self.token_metadata: Dict[str, dict] = {}
        self.active_pairs: Dict[str, Set[str]] = {}
        self.pair_metadata: Dict[str, Dict[str, dict]] = {}
        self.last_scanned_block: Dict[str, int] = {}

        # cache manager (chain-aware)
        cache_dir = os.path.join(os.path.dirname(__file__), "cache", self.chain)
        self.cache = CacheManager(cache_dir, self.network)

        # liquidity and concurrency settings
        self.min_liquidity_usd = Decimal("10000")
        self.metadata_concurrency = 20

        # internal locks
        self._pair_lock = asyncio.Lock()
        self._token_lock = asyncio.Lock()

        # register adapters
        self.register_adapters_from_config(adapters)

    # -------------------------
    # initialization
    # -------------------------
    async def initialize(self):
        """
        Load cached data for tokens/pairs.
        Adapters must be registered before calling this.
        """
        logger.info("Initializing discovery service")
        await self._load_cached_data()

    # -------------------------
    # adapters setup
    # -------------------------
    def register_adapters_from_config(self, adapters: Dict[str, DexAdapter]):
        for dex_name, adapter in adapters.items():
            if adapter.protocol_version == "v2":
                # Reuse existing adapter instead of creating new instance
                wrapper = UniswapV2AdapterWrapper(adapter)
            elif adapter.protocol_version == "v3":
                # Reuse existing adapter instead of creating new instance
                wrapper = UniswapV3AdapterWrapper(adapter)
            else:
                raise ValueError(f"Unsupported adapter type: {adapter.protocol_version}")

            self.register_adapter(wrapper)

    def register_adapter(self, adapter: DexAdapter):
        self.adapters[adapter.dex_name] = adapter
        self.active_pairs.setdefault(adapter.dex_name, set())
        self.pair_metadata.setdefault(adapter.dex_name, {})
        self.last_scanned_block.setdefault(adapter.dex_name, 0)

    # -------------------------
    # caching helpers
    # -------------------------
    async def _load_cached_data(self):
        try:
            tokens = await self.cache.load_tokens()
            pairs = await self.cache.load_pairs()

            # load tokens
            for addr, meta in tokens.items():
                addr_chk = self.w3.to_checksum_address(addr)
                self.token_metadata[addr_chk] = meta
                self.discovered_tokens.add(addr_chk)

            # load pairs (pairs is expected to be dict dex -> list of pair dicts)
            for dex, pair_list in pairs.items():
                for p in pair_list:
                    addr = self.w3.to_checksum_address(p["address"])
                    self.active_pairs.setdefault(dex, set()).add(addr)
                    self.pair_metadata.setdefault(dex, {})[addr] = p

            logger.info(
                f"Loaded {len(self.discovered_tokens)} tokens and "
                f"{sum(len(v) for v in self.active_pairs.values())} pairs from cache"
            )
        except Exception as e:
            logger.warning(f"Failed to load cache: {e}")

    async def _save_cached_data(self):
        try:
            await self.cache.save_tokens(self.token_metadata)
            # transform pair_metadata into dex -> list of dicts
            p_dump = {dex: list(m.values()) for dex, m in self.pair_metadata.items()}
            await self.cache.save_pairs(p_dump)
        except Exception as e:
            logger.error(f"Failed to save cache: {e}")

    # -------------------------
    # metadata helpers
    # -------------------------
    async def get_token_metadata(self, token_address: str) -> dict:
        """Fetch token metadata if absent and cache. Thread-safe and concurrent-friendly."""
        addr = self.w3.to_checksum_address(token_address)
        if addr in self.token_metadata:
            return self.token_metadata[addr]

        async with self._token_lock:
            # double-check after acquiring lock
            if addr in self.token_metadata:
                return self.token_metadata[addr]

            # attempt to read local abi and fallback
            try:
                abi_path = os.path.join(os.path.dirname(__file__), "abis", "erc20.json")
                with open(abi_path, "r") as f:
                    abi = json.load(f)
            except Exception:
                abi = await get_contract_abi_with_fallback(self.chain, self.config.NETWORK, addr, "erc20")

            try:
                contract = self.w3.eth.contract(address=addr, abi=abi)
                # token name/symbol/decimals may revert for some tokens; handle gracefully
                name = await contract.functions.name().call()
                symbol = await contract.functions.symbol().call()
                decimals = await contract.functions.decimals().call()
            except Exception as e:
                logger.error(f"Error fetching token metadata for {addr}: {e}")
                name = "Unknown"
                symbol = "???"
                decimals = 18

            token = Token(address=addr, symbol=symbol, decimals=int(decimals), name=name)
            meta = asdict(token)
            self.token_metadata[addr] = meta
            self.discovered_tokens.add(addr)
            # persist asynchronously (fire-and-forget)
            asyncio.create_task(self._save_cached_data())
            return meta

    # -------------------------
    # pair processing
    # -------------------------    
    async def _process_discovered_pairs(self, dex: str, new_pairs: List[DexPair]):
        """
        Accepts DexPair dataclasses, deduplicate and store metadata, trigger token metadata fetches.
        """
        if not new_pairs:
            return

        added_tokens: Set[str] = set()
        added_pairs: List[dict] = []

        async with self._pair_lock:
            for p in new_pairs:
                addr = self.w3.to_checksum_address(p.address)
                # dedupe by address
                if addr in self.active_pairs.get(dex, set()):
                    continue
                # store
                self.active_pairs.setdefault(dex, set()).add(addr)
                pmeta = asdict(p)
                self.pair_metadata.setdefault(dex, {})[addr] = pmeta
                added_pairs.append(pmeta)

                # collect tokens to enrich
                ta = self.w3.to_checksum_address(p.token_a.address)
                tb = self.w3.to_checksum_address(p.token_b.address)
                if ta not in self.discovered_tokens:
                    added_tokens.add(ta)
                if tb not in self.discovered_tokens:
                    added_tokens.add(tb)

        # fetch metadata in parallel (bounded concurrency)
        if added_tokens:
            sem = asyncio.Semaphore(self.metadata_concurrency)

            async def _fetch_and_release(tok):
                async with sem:
                    await self.get_token_metadata(tok)

            await asyncio.gather(*(_fetch_and_release(t) for t in added_tokens))

        # persist cache
        await self._save_cached_data()
        logger.info(f"[{dex}] added {len(added_pairs)} pairs, {len(added_tokens)} new tokens")

    # -------------------------
    # snapshot discovery (for initial load or periodic full scan)
    # -------------------------
    async def discover_pairs_for_tokens_snapshot(self, tokens: List[str]):
        """
        Use adapters' snapshot API to find pairs/pools for an input token list with streaming.
        tokens: list of checksum addresses (strings)
        """
        logger.info(f"Starting streaming snapshot discovery for {len(tokens)} tokens across {len(self.adapters)} adapters")

        # Create streaming tasks for each adapter with timeout protection
        streaming_tasks = []
        for adapter in self.adapters.values():
            if hasattr(adapter, 'stream_pairs_for_tokens'):
                # Use streaming method with timeout
                task = asyncio.create_task(self._stream_adapter_results_with_timeout(adapter, tokens))
                streaming_tasks.append(task)
            else:
                # Fallback to traditional method for adapters without streaming
                task = asyncio.create_task(self._process_adapter_traditional_with_timeout(adapter, tokens))
                streaming_tasks.append(task)

        # Wait for all streaming tasks to complete with timeout protection
        try:
            await asyncio.wait_for(
                asyncio.gather(*streaming_tasks, return_exceptions=True),
                timeout=300.0  # 5 minute timeout for entire discovery
            )
        except asyncio.TimeoutError:
            logger.warning("Snapshot discovery timed out after 5 minutes, some results may be incomplete")

        logger.info("Streaming snapshot discovery completed")
    
    async def _stream_adapter_results_with_timeout(self, adapter, tokens: List[str]):
        """Stream results from a single adapter with timeout protection"""
        try:
            logger.info(f"[{adapter.dex_name}] Streaming snapshot discovery for {len(tokens)} tokens")
            total_pairs_processed = 0

            # Add timeout to the streaming operation
            async def _stream_with_timeout():
                async for batch_num, batch_results in adapter.stream_pairs_for_tokens(tokens):
                    logger.info(f"[{adapter.dex_name}] Streaming batch {batch_num} results: {batch_results}")
                    if batch_results:
                        # Process batch immediately
                        pairs = list(batch_results.values())
                        await self._process_discovered_pairs(adapter.dex_name, pairs)
                        total_pairs_processed += len(pairs)

                        logger.debug(f"[{adapter.dex_name}] Processed batch {batch_num} with {len(pairs)} pairs (total: {total_pairs_processed})")

            await asyncio.wait_for(_stream_with_timeout(), timeout=120.0)  # 2 minute timeout per adapter
            logger.info(f"[{adapter.dex_name}] Streaming completed: {total_pairs_processed} pairs processed")

        except asyncio.TimeoutError:
            logger.warning(f"[{adapter.dex_name}] Streaming timed out after 2 minutes")
        except Exception as e:
            logger.error(f"[{adapter.dex_name}] Streaming snapshot failed: {e}")

    async def _process_adapter_traditional_with_timeout(self, adapter, tokens: List[str]):
        """Fallback to traditional processing for adapters without streaming with timeout"""
        try:
            # Add timeout to traditional processing
            result = await asyncio.wait_for(
                adapter.get_pairs_for_tokens(tokens),
                timeout=60.0  # 1 minute timeout
            )

            if isinstance(result, Exception):
                logger.error(f"[{adapter.dex_name}] Traditional snapshot failed: {result}")
                return

            pairs = list(result.values())
            await self._process_discovered_pairs(adapter.dex_name, pairs)
            logger.info(f"[{adapter.dex_name}] Traditional processing completed: {len(pairs)} pairs")

        except asyncio.TimeoutError:
            logger.warning(f"[{adapter.dex_name}] Traditional processing timed out after 1 minute")
        except Exception as e:
            logger.error(f"[{adapter.dex_name}] Traditional snapshot failed: {e}")

    # -------------------------
    # incremental discovery scanning logs (single block-range scan)
    # -------------------------
    async def scan_new_pairs_range(self, from_block: int, to_block: int):
        """
        For each adapter, call discover_new_pairs(from_block, to_block) once,
        then process results.
        """
        logger.info(f"Scanning new pairs from {from_block} to {to_block}")
        tasks = []
        adapters = list(self.adapters.values())
        for a in adapters:
            tasks.append(a.discover_new_pairs(from_block, to_block))

        results = await asyncio.gather(*tasks, return_exceptions=True)

        for adapter, res in zip(adapters, results):
            dex = adapter.dex_name
            if isinstance(res, Exception):
                logger.error(f"[{dex}] incremental scan failed: {res}")
                continue
            await self._process_discovered_pairs(dex, res)
            self.last_scanned_block[dex] = to_block

    # -------------------------
    # continuous tasks
    # -------------------------
    async def _continuous_snapshot_task(self, interval_sec: int = 3600):
        """Periodic full snapshot for tokens (fallback refresh)"""
        while True:
            try:
                tokens = list(self.discovered_tokens)
                # convert to addresses if they are Token dataclass instances (defensive)
                tokens = [t if isinstance(t, str) else t.address for t in tokens]
                if not tokens:
                    await asyncio.sleep(interval_sec)
                    continue
                await self.discover_pairs_for_tokens_snapshot(tokens)
            except Exception as e:
                logger.error(f"snapshot error: {e}")
            await asyncio.sleep(interval_sec)

    async def _continuous_incremental_task(self, poll_interval: int = 60):
        """
        Poll new block height and scan event logs once per block-range for all adapters.
        This is more efficient than scanning per token (single get_logs per adapter per poll).
        """
        while True:
            try:
                latest_block = await self.w3.eth.block_number
                # determine from_block per adapter
                tasks = []
                ranges: List[Tuple[DexAdapter, int, int]] = []
                for dex, adapter in self.adapters.items():
                    last = self.last_scanned_block.get(dex, 0)
                    # if last is 0, pick a reasonable default (e.g., factory deployment) or last-1000
                    if last == 0:
                        # conservative default: scan last 5000 blocks to pick up recent creations
                        from_block = max(0, latest_block - 5000)
                    else:
                        from_block = last + 1
                    to_block = latest_block
                    ranges.append((adapter, from_block, to_block))

                # perform scans in parallel (adapter.discover_new_pairs)
                # Add small delay between requests to avoid rate limiting
                tasks = [adapter.discover_new_pairs(fb, tb) for adapter, fb, tb in ranges]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                
                # Add delay after batch to prevent overwhelming the API
                if len(tasks) > 1:
                    await asyncio.sleep(0.5)

                for (adapter, fb, tb), res in zip(ranges, results):
                    dex = adapter.dex_name
                    if isinstance(res, Exception):
                        logger.error(f"{dex} incremental scan error: {res}")
                        continue
                    await self._process_discovered_pairs(dex, res)
                    self.last_scanned_block[dex] = tb
            except Exception as e:
                logger.error(f"incremental discovery loop error: {e}")
            await asyncio.sleep(poll_interval)

    async def load_v2_pairs(self, limit: Optional[int] = None):
        """
        Load all V2 pairs from available V2 adapters (Uniswap V2, PancakeSwap V2, etc.)
        
        Args:
            limit: Optional limit on number of pairs to load per adapter
        """
        total_pairs_loaded = 0
        
        for adapter in self.adapters.values():
            if hasattr(adapter.adapter, 'protocol_version') and adapter.adapter.protocol_version == 'v2':
                try:
                    logger.info(f"Loading {adapter.dex_name} V2 pairs...")
                    pairs = await adapter.adapter.get_all_pairs(limit=limit)
                    
                    if pairs:
                        logger.info(f"Discovered {len(pairs)} pairs for {adapter.dex_name}")
                        await self._process_discovered_pairs(adapter.dex_name, pairs.values())
                        total_pairs_loaded += len(pairs)
                    else:
                        logger.warning(f"No pairs found for {adapter.dex_name}")
                        
                except Exception as e:
                    logger.error(f"Error loading V2 pairs for {adapter.dex_name}: {e}")
                    continue
        
        logger.info(f"Total V2 pairs loaded across all adapters: {total_pairs_loaded}")
        return total_pairs_loaded

    async def _event_poller_task(self, poll_interval: int = 2):
        """
        Lightweight poller which attempts to read new entries from per-dex filters if the provider supports fast filters.
        This function is optional and may be replaced with proper websocket subscription if your node supports it.
        """
        # NOTE: This is an optional optimization and only works if you create and maintain filters
        # Not implemented generically here - left as a placeholder for your environment.
        while True:
            try:
                # if you create filters via self.w3.eth.filter you can call get_new_entries() on them here
                await asyncio.sleep(poll_interval)
            except Exception as e:
                logger.error(f"event poller error: {e}")
                await asyncio.sleep(1)

    #----------------------------------------------------
    # Accessors
    #----------------------------------------------------
    def get_discovered_tokens(self) -> List[Token]:
        """
        Returns all tokens currently discovered as Token objects.
        """
        tokens = []
        for token_addr in self.discovered_tokens:
            if token_addr in self.token_metadata:
                meta = self.token_metadata[token_addr]
                token = Token(
                    address=meta.get('address', token_addr),
                    symbol=meta.get('symbol', 'UNKNOWN'),
                    decimals=meta.get('decimals', 18),
                    name=meta.get('name', 'Unknown Token')
                )
                tokens.append(token)
        return tokens

    def get_discovered_token_addresses(self) -> List[str]:
        """
        Returns all discovered token addresses as strings.
        Useful for adapter methods that expect token addresses.
        """
        return list(self.discovered_tokens)

    def get_active_pairs(self, dex_name: str = None) -> List[DexPair]:
        """
        Returns all active pairs as DexPair objects.
        If dex_name is provided, only return pairs for that DEX.
        """
        pairs = []
        
        if dex_name:
            # Get pairs for specific DEX
            pair_addresses = self.active_pairs.get(dex_name, set())
            pair_meta = self.pair_metadata.get(dex_name, {})
            for pair_addr in pair_addresses:
                if pair_addr in pair_meta:
                    meta = pair_meta[pair_addr]
                    pair = self._reconstruct_dexpair_from_meta(meta)
                    if pair:
                        pairs.append(pair)
        else:
            # Get pairs from all DEXes
            for dex, pair_addresses in self.active_pairs.items():
                pair_meta = self.pair_metadata.get(dex, {})
                for pair_addr in pair_addresses:
                    if pair_addr in pair_meta:
                        meta = pair_meta[pair_addr]
                        pair = self._reconstruct_dexpair_from_meta(meta)
                        if pair:
                            pairs.append(pair)
        
        return pairs

    def _reconstruct_dexpair_from_meta(self, meta: dict) -> Optional[DexPair]:
        """Reconstruct DexPair object from metadata dictionary"""
        try:
            # Reconstruct Token objects
            token_a_meta = meta.get('token_a', {})
            token_b_meta = meta.get('token_b', {})
            
            token_a = Token(
                address=token_a_meta.get('address', ''),
                symbol=token_a_meta.get('symbol', 'UNKNOWN'),
                decimals=token_a_meta.get('decimals', 18),
                name=token_a_meta.get('name', 'Unknown Token')
            )
            
            token_b = Token(
                address=token_b_meta.get('address', ''),
                symbol=token_b_meta.get('symbol', 'UNKNOWN'),
                decimals=token_b_meta.get('decimals', 18),
                name=token_b_meta.get('name', 'Unknown Token')
            )
            
            # Reconstruct DexPair object
            pair = DexPair(
                address=meta.get('address', ''),
                token_a=token_a,
                token_b=token_b,
                dex_name=meta.get('dex_name', ''),
                protocol_version=meta.get('protocol_version', 'v2')
            )
            
            return pair
        except Exception as e:
            logger.error(f"Failed to reconstruct DexPair from meta: {e}")
            return None

    def get_pairs_for_token(self, token_address: str, dex_name: str = None) -> List[DexPair]:
        """
        Returns all pairs involving a given token.
        Optionally filter by DEX.
        """
        token_address = self.w3.to_checksum_address(token_address).lower()
        pairs = self.get_active_pairs(dex_name)

        # if dex_name:
        #     pair_addresses = self.active_pairs.get(dex_name, set())
        #     pairs_meta = self.pair_metadata.get(dex_name, {})
        #     for pair_addr in pair_addresses:
        #         if pair_addr in pairs_meta:
        #             meta = pairs_meta[pair_addr]
        #             pair = self._reconstruct_dexpair_from_meta(meta)
        #             if pair:
        #                 pairs.append(pair)
        # else:
        #     for dex_name, pair_addresses in self.active_pairs.items():
        #         pairs_meta = self.pair_metadata.get(dex_name, {})
        #         for pair_addr in pair_addresses:
        #             if pair_addr in pairs_meta:
        #                 meta = pairs_meta[pair_addr]
        #                 pair = self._reconstruct_dexpair_from_meta(meta)
        #                 if pair:
        #                     pairs.append(pair)

        return [
            pair for pair in pairs
            if pair.token_a.address.lower() == token_address
            or pair.token_b.address.lower() == token_address
        ]

    def get_pair_metadata(self, dex_name: str = None) -> Dict:
        """
        Returns cached metadata for pairs.
        """
        if dex_name:
            return self.pair_metadata.get(dex_name, [])
        return self.pair_metadata

    # -------------------------
    # public runner
    # -------------------------
    async def start(self):
        """Start background tasks and return task handles"""
        # initial set of base tokens
        base_tokens = get_base_tokens(self.chain)
        # convert map of symbol->address to list of addresses
        initial = list(base_tokens.values())

        # seed tokens (will fetch metadata)
        for addr in initial:
            if addr in self.token_metadata:
                continue
            await self.get_token_metadata(addr)

        # start background tasks
        tasks = []
        # tasks.append(asyncio.create_task(self.discover_pairs_for_tokens_snapshot(initial)))
        # tasks.append(asyncio.create_task(self.load_v2_pairs()))
        tasks.append(asyncio.create_task(self._continuous_incremental_task()))
        tasks.append(asyncio.create_task(self._continuous_snapshot_task()))
        # optional event poller (WS-based real-time subscription recommended)
        # tasks.append(asyncio.create_task(self._event_poller_task()))
        logger.info("Discovery service started with background tasks")

    async def stop(self):
        """Stop all background tasks and cleanup"""
        logger.info("Stopping token discovery service...")
        
        # Cancel background tasks
        if hasattr(self, 'discovery_task') and self.discovery_task:
            self.discovery_task.cancel()
            try:
                await self.discovery_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.warning(f"Error stopping discovery task: {e}")
                
        # Save current state before stopping
        try:
            await self._save_cached_data()
        except Exception as e:
            logger.warning(f"Error saving cache during stop: {e}")
            
        logger.info("Token discovery service stopped")
