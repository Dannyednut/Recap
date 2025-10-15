import asyncio
import logging
import time
from decimal import Decimal
from typing import Dict, List, Optional, Tuple, Any
from web3.types import TxData
from eth_abi.abi import encode
from ...shared.interfaces.unified_adapter_interface import UnifiedV3AdapterInterface, STANDARD_V3_FEE_TIERS
from ...shared.models.arbitrage_models import SwapQuote, Token, DexPair
from ...shared.network_config import NetworkConfig
from ...shared.abi_fetcher import get_contract_abi_with_fallback, get_contract_abi, fetch_contract_abi
from ...shared.utils.rate_limiter import dex_rate_limited, DEFAULT_BATCH_PROCESSOR

logger = logging.getLogger(__name__)


class UniswapV3Adapter(UnifiedV3AdapterInterface):
    """Uniswap V3 protocol adapter for price fetching and pool monitoring"""
    EXACT_INPUT_SINGLE = "0x04e45aaf"
    MULTICALL_SELECTOR = "0xac9650d8"  # multicall(bytes[])

    def __init__(self, engine, chain, dex_name: str = "uniswap_v3"):
        self.engine = engine
        self.w3 = engine.w3
        self.dex_name = dex_name
        self.chain = chain
        self.protocol_version = "v3"
        self.protocol_name = dex_name.replace("_", " ").title()

        # Load network-aware config
        self.cfg = NetworkConfig.get_all_configs()[self.chain]
        self.dex_cfg = self.cfg["dexes"][dex_name]
        self.factory_address = self.dex_cfg["factory"]
        self.router_address = self.dex_cfg["router"]
        self.quoter_address = self.dex_cfg["quoter"]

        self.WETH = self.cfg["tokens"].get("WETH", self.cfg["tokens"].get("WBNB", self.cfg['tokens'].get("WMATIC", None)))
        self.USDC = self.cfg["tokens"].get("USDC", self.cfg["tokens"].get("USDT", self.cfg['tokens'].get("DAI", None)))

        # Fee tiers
        self.fee_tiers = STANDARD_V3_FEE_TIERS

        # ABIs (lazy init)
        self.factory_abi = None
        self.router_abi = None
        self.quoter_abi = None
        self.pool_abi = None

        self.factory_contract = None
        self.router_contract = None
        self.quoter_contract = None

        # Caches
        self.pool_cache: Dict[str, str] = {}          # "a-b-fee" -> pool addr
        self.token_cache: Dict[str, Token] = {}       # addr -> Token
        self.pair_cache: Dict[str, DexPair] = {}      # addr -> DexPair
        self.token_decimals_cache: Dict[str, int] = {}
        self.price_cache: Dict[str, Decimal] = {}

        # Misc
        self._initialized = False

    # ----------------------------------------------------------------------
    # Init
    # ----------------------------------------------------------------------
    async def initialize(self):
        if self._initialized:
            return
        try:
            network = self.cfg["network_name"]

            self.factory_abi = await get_contract_abi_with_fallback(self.chain, network, self.factory_address, "uniswap_v3_factory")
            self.router_abi = await get_contract_abi_with_fallback(self.chain, network, self.router_address, "uniswap_v3_router")
            self.quoter_abi = await get_contract_abi_with_fallback(self.chain, network, self.quoter_address, "uniswap_v3_quoter")
            self.pool_abi = await get_contract_abi_with_fallback(self.chain, network, "0x0000000000000000000000000000000000000000", "uniswap_v3_pool")

        except Exception as e:
            logger.error(f"Error initializing {self.protocol_name}, using fallback ABIs: {e}")
            self.factory_abi = get_contract_abi("uniswap_v3_factory")
            self.router_abi = get_contract_abi("uniswap_v3_router")
            self.quoter_abi = get_contract_abi("uniswap_v3_quoter")
            self.pool_abi = get_contract_abi("uniswap_v3_pool")

        # Setup contracts
        self.factory_contract = self.w3.eth.contract(address=self.factory_address, abi=self.factory_abi)
        self.router_contract = self.w3.eth.contract(address=self.router_address, abi=self.router_abi)
        self.quoter_contract = self.w3.eth.contract(address=self.quoter_address, abi=self.quoter_abi)

        self._initialized = True
        logger.info(f"{self.protocol_name} adapter initialized")

    # ----------------------------------------------------------------------
    # Token helpers
    # ----------------------------------------------------------------------
    async def _build_token(self, address: str) -> Token:
        if address in self.token_cache:
            return self.token_cache[address]

        token_info = await self.engine.erc20_helper.get_token_info(address)

        token = Token(address=address, symbol=token_info["symbol"], name=token_info["name"], decimals=token_info["decimals"])
        self.token_cache[address] = token
        return token

    async def get_token_decimals(self, address: str) -> int:
        if address in self.token_decimals_cache:
            return self.token_decimals_cache[address]
        try:
            info = await self.engine.erc20_helper.get_token_info(address)
            decimals = info['decimals']
        except Exception:
            decimals = 18
        self.token_decimals_cache[address] = decimals
        return decimals

    # ----------------------------------------------------------------------
    # Pool discovery
    # ----------------------------------------------------------------------
    @dex_rate_limited
    async def get_pool_address(self, token_a: str, token_b: str, fee: int) -> Optional[str]:
        # Remove initialization call from rate-limited method to prevent deadlocks
        if not token_a or not token_b or not fee:
            return None
        key = (token_a, token_b, fee)
        if key in self.pool_cache:
            return self.pool_cache[key]

        try:
            pool_address = await self.factory_contract.functions.getPool(token_a, token_b, fee).call()
            if pool_address == "0x0000000000000000000000000000000000000000":
                return None
            self.pool_cache[key] = pool_address
            return pool_address
        except Exception as e:
            # Reduce log level for rate limit errors to prevent spam
            if "429" in str(e) or "Too Many Requests" in str(e):
                logger.debug(f"Rate limited getting pool for {token_a}/{token_b} fee {fee}: {e}")
            else:
                logger.error(f"Error getting pool for {token_a}/{token_b} fee {fee}: {e}")
            return None

    async def get_pool(self, token_a: str, token_b: str, fee: int) -> Optional[str]:
        await self.initialize()
        return await self.get_pool_address(token_a, token_b, fee)
    
    async def get_pools_for_tokens(self, tokens: List[str], return_tasks: bool = False) -> Dict[Tuple[str, str], List[DexPair]]:
        """Get pools for a list of tokens across all fee tiers
        tokens: list of token addresses (strings)
        return_tasks: if True, returns list of coroutine tasks instead of executing them
        Returns: dict of (token_a, token_b) -> List[DexPair] or list of tasks if return_tasks=True"""
        await self.initialize()
        try:
            results: Dict[Tuple[str, str], List[DexPair]] = {}
            tasks = []
            for i, token_a in enumerate(tokens):
                for token_b in tokens[i + 1:]:
                    for fee in self.fee_tiers:
                        # Create the coroutine but don't await it yet - it will be awaited by the batch processor
                        task = self._make_dexpair_task(token_a, token_b, fee)
                        tasks.append(task)

            # If return_tasks is True, return the tasks for external processing
            if return_tasks:
                return tasks

            # Use batch processor to avoid overwhelming RPC
            async for i, dexpairs in DEFAULT_BATCH_PROCESSOR.stream_batches(tasks, return_exceptions=True):
                for dp in dexpairs:
                    if isinstance(dp, DexPair):
                        key = (dp.token_a.address, dp.token_b.address)
                        results.setdefault(key, []).append(dp)
                    elif isinstance(dp, Exception):
                        logger.debug(f"Expected exception in pool creation: {dp}")
                    elif dp is not None:
                        logger.error(f"Unexpected result getting pool: {dp}")
                    # Skip None results silently as they indicate no pool exists
                        
            return results
        except Exception as e:
            logger.error(f"Error getting pools for tokens: {e}")
            # Clean up any pending tasks to avoid unawaited coroutine warnings
            if 'tasks' in locals():
                for task in tasks:
                    if hasattr(task, 'close'):
                        task.close()
            return {}

    async def _make_dexpair_task(self, token_a: str, token_b: str, fee: int) -> Optional[DexPair]:
        pool_address = await self.get_pool_address(token_a, token_b, fee)
        if not pool_address:
            return None
        pool_address = self.w3.to_checksum_address(pool_address)
        if pool_address in self.pair_cache:
            return self.pair_cache[pool_address]
        t0 = await self._build_token(token_a)
        t1 = await self._build_token(token_b)
        dp = DexPair(
            address=pool_address,
            token_a=t0,
            token_b=t1,
            dex_name=self.dex_name,
            protocol_version=self.protocol_version,
        )
        self.pair_cache[pool_address] = dp
        return dp

    # ----------------------------------------------------------------------
    # others
    # ----------------------------------------------------------------------
    def sqrt_price_to_price(self, sqrt_price_x96: int, decimals_token0: int = 18, decimals_token1: int = 18) -> Decimal:
        try:
            sqrt_price = sqrt_price_x96 / (2 ** 96)
            price = sqrt_price ** 2
            decimal_adjustment = 10 ** (decimals_token1 - decimals_token0)
            return Decimal(str(price * decimal_adjustment))
        except Exception as e:
            logger.error(f"Error converting sqrt price: {e}")
            return Decimal("0")

    @dex_rate_limited
    async def get_token_price(self, token_a: str, token_b: str, fee: Optional[int] = None) -> Optional[Decimal]:
        """Get price of token_a in terms of token_b from Uniswap V3 pool"""
        try:
            # Try different fee tiers if none specified
            fee_tiers = [fee] if fee else self.fee_tiers
            token_a = self.w3.to_checksum_address(token_a)
            token_b = self.w3.to_checksum_address(token_b)
            for fee_tier in fee_tiers:
                pool_address = await self.get_pool_address(token_a, token_b, fee_tier)
                if not pool_address:
                    continue

                slot0_data = await self._get_pool_slot0(pool_address)
                if not slot0_data:
                    continue

                sqrt_price_x96, _ = slot0_data

                # Get token order in pool
                pool_contract = self.w3.eth.contract(address=pool_address, abi=self.pool_abi)
                token0 = await pool_contract.functions.token0().call()

                # Convert sqrt price to actual price
                price = self.sqrt_price_to_price(sqrt_price_x96)

                # Adjust price based on token order
                if token0.lower() != token_a.lower():
                    price = Decimal("1") / price if price > 0 else Decimal("0")

                return price

            return None

        except Exception as e:
            logger.error(f"Error getting price for {token_a}/{token_b}: {e}")
            return None
    
    async def get_pool_price(self, pool_address: str) -> Optional[Decimal]:
        """Get price of token_a in terms of token_b from Uniswap V3 pool"""
        try:
                  
            slot0_data = await self._get_pool_slot0(pool_address)
            if not slot0_data:
                return

            sqrt_price_x96, _ = slot0_data
    
            # Convert sqrt price to actual price
            price = self.sqrt_price_to_price(sqrt_price_x96)
                
            return price   
        except Exception as e:
            logger.error(f"Error getting price for {pool_address}: {e}")
            return None

    async def get_eth_price(self) -> Optional[Decimal]:
        """Get price of ETH in terms of USDC from Uniswap V3 pool"""
        try:
            pool_address = await self.get_pool_address(self.WETH, self.USDC, 3000)
            if not pool_address:
                return Decimal("4000.00")
            return await self.get_pool_price(pool_address)
        except Exception as e:
            logger.error(f"Error getting ETH price: {e}")
            return Decimal("4000.00")
    
    async def get_price_impact(self, amount_in: Decimal, token_in: str, token_out: str, fee: int) -> Decimal:
        """Price impact for PancakeSwap V3"""
        try:
            # Get pool address
            pool_address = await self.get_pool_address(token_in, token_out, fee).call()
            if pool_address == "0x0000000000000000000000000000000000000000":
                return Decimal("100")

            # slot0 contains sqrtPriceX96
            slot0 = await self._get_pool_slot0(pool_address)
            sqrtPriceX96 = slot0[0]

            # Convert to price
            price = (Decimal(sqrtPriceX96) / (2 ** 96)) ** 2

            # Adjust for token decimals
            decimals_in = await self.get_token_decimals(token_in)
            decimals_out = await self.get_token_decimals(token_out)
            mid_price = price * (Decimal(10) ** decimals_in) / (Decimal(10) ** decimals_out)

            # Execution price from quoter
            amount_out = await self.get_quote(amount_in, token_in, token_out)
            execution_price = Decimal(amount_out) / amount_in

            impact = (mid_price - execution_price) / mid_price * 100
            return max(Decimal("0"), impact.quantize(Decimal("0.0001")))
        except Exception as e:
            logger.error(f"V3 price impact error: {e}")
            return Decimal("100")

    async def get_quote(self, amount_in: Decimal, token_in: str, token_out: str) -> SwapQuote:
        """Get quote for a swap (automatically selects best fee tier)"""
        try:
            best_amount_out = Decimal("0")
            best_fee = 3000  # Default to 0.3%
            
            # Try different fee tiers to find best quote
            for fee in self.fee_tiers:
                try:
                    amount_out = await self.quoter_contract.functions.quoteExactInputSingle(
                        token_in, token_out, fee, int(amount_in), 0
                    ).call()
                    
                    if Decimal(amount_out) > best_amount_out:
                        best_amount_out = Decimal(amount_out)
                        best_fee = fee
                        
                except Exception:
                    continue
            
            # Calculate price impact (simplified)
            price_impact = await self.get_price_impact(amount_in, token_in, token_out, best_fee)
            
            # Calculate gas cost
            gas_cost = await self._estimate_swap_gas_cost()
            
            return SwapQuote(
                amount_in=amount_in,
                amount_out=best_amount_out,
                price_impact=price_impact,
                gas_cost=gas_cost,
                protocol=self.protocol_name,
                route=[token_in, token_out]
            )
            
        except Exception as e:
            logger.error(f"Error getting {self.protocol_name} quote: {e}")
            return SwapQuote(
                amount_in=amount_in,
                amount_out=Decimal("0"),
                price_impact=Decimal("100"),
                gas_cost=Decimal("0"),
                protocol=self.protocol_name,
                route=[token_in, token_out]
            )
    
    async def get_best_pool(self, token_in: str, token_out: str) -> Optional[Tuple[str, int, int]]:
        """
        Find the best Uniswap V3 pool for a token pair by checking common fee tiers.
        Returns (pool_address, fee, liquidity) or None if no pool is found.
        """
        try:
            fee_tiers = [500, 3000, 10000]  # 0.05%, 0.3%, 1%
            best_pool = None
            best_liquidity = 0

            for fee in fee_tiers:
                pool_address = await self.factory_contract.functions.getPool(
                    token_in, token_out, fee
                ).call()

                if pool_address == "0x0000000000000000000000000000000000000000":
                    continue  # pool doesn’t exist for this fee tier

                pool_contract = self.get_pool_contract(pool_address)

                # Try to fetch liquidity
                try:
                    liquidity = await pool_contract.functions.liquidity().call()
                except Exception:
                    liquidity = 0

                if liquidity > best_liquidity:
                    best_liquidity = liquidity
                    best_pool = (pool_address, fee, liquidity)

            return best_pool if best_pool else None

        except Exception as e:
            logger.error(f"Error fetching best pool for {token_in}->{token_out}: {e}")
            return None

    
    async def get_multiple_prices(self, token_pairs: List[Tuple[str, str]]) -> Dict[str, Decimal]:
        """Get prices for multiple token pairs efficiently"""
        try:
            tasks = []
            for token_a, token_b in token_pairs:
                task = self.get_token_price(token_a, token_b)
                tasks.append(task)
            
            results = await asyncio.gather(*tasks, return_exceptions=True)
            
            prices = {}
            for i, result in enumerate(results):
                if not isinstance(result, Exception) and result is not None:
                    token_a, token_b = token_pairs[i]
                    prices[f"{token_a}/{token_b}"] = result
                    
            return prices
        except Exception as e:
            logger.error(f"Error getting multiple prices for {token_pairs}: {e}")
            return {}
    
    async def execute_swap(self,
        token_in: str,
        token_out: str,
        amount_in: int,
        to_address: str,
        min_amount_out: int = 0,
        fee: int = 3000,  # default 0.3%
        path: list = None,  # optional multi-hop
    ) -> Dict[str, Any]:
        """Execute a V3 swap transaction with support for multi-hop paths"""
        try:
            deadline = int(time.time()) + 60

            # Convert Decimal to int (wei amount)
            amount_in_wei = int(amount_in)
            min_amount_out_wei = int(min_amount_out)

            if not path or len(path) == 2:
                # Single hop → exactInputSingle
                
                best_pool_info = await self.get_best_pool(token_in, token_out)
                if not best_pool_info:
                    return {
                        "success": False,
                        "error": "No suitable pool found",
                        "protocol": "uniswap_v3"
                    }

                pool_address, best_fee, _ = best_pool_info

                params = {
                    'tokenIn': token_in,
                    'tokenOut': token_out,
                    'fee': best_fee,
                    'recipient': to_address,
                    'deadline': deadline,
                    'amountIn': amount_in_wei,
                    'amountOutMinimum': min_amount_out_wei,
                    'sqrtPriceLimitX96': 0
                }

                transaction = self.router_contract.functions.exactInputSingle(
                    params
                ).build_transaction({
                    'from': to_address,
                    'gas': 250000,
                    'gasPrice': await self.w3.eth.gas_price,
                    'nonce': await self.w3.eth.get_transaction_count(to_address)
                })

                return {
                    "success": True,
                    "transaction": transaction,
                    "pool_address": pool_address,
                    "fee_tier": best_fee,
                    "estimated_gas": transaction['gas'],
                    "protocol": "uniswap_v3"
                }

            else:
                # Multi-hop path → exactInput with multicall
                # Encode path: tokenIn + fee + tokenMid + fee + tokenOut (packed)
                # Example: WETH (0x...) + 0x000bb8 (3000) + USDC (0x...) + 0x0001f4 (500) + DAI (0x...)
                # We'll call get_best_pool for each hop to fetch fee tier
                encoded_path = b""
                for i in range(len(path) - 1):
                    token_in = self.w3.to_bytes(hexstr=path[i])
                    token_out = self.w3.to_bytes(hexstr=path[i + 1])

                    best_pool_info = await self.get_best_pool(path[i], path[i + 1])
                    if not best_pool_info:
                        return {
                            "success": False,
                            "error": f"No pool found for {path[i]}->{path[i+1]}",
                            "protocol": "uniswap_v3"
                        }
                    _, fee, _ = best_pool_info
                    encoded_path += token_in.rjust(20, b'\0') + fee.to_bytes(3, "big")

                    # Only append token_out at the very end
                    if i == len(path) - 2:
                        encoded_path += token_out.rjust(20, b'\0')

                params = {
                    'path': encoded_path,
                    'recipient': to_address,
                    'deadline': deadline,
                    'amountIn': amount_in_wei,
                    'amountOutMinimum': min_amount_out_wei,
                }

                transaction = self.router_contract.functions.exactInput(
                    params
                ).build_transaction({
                    'from': to_address,
                    'gas': 500000,  # multicall is more expensive
                    'gasPrice': await self.w3.eth.gas_price,
                    'nonce': await self.w3.eth.get_transaction_count(to_address)
                })

            tx_hash = await self.engine.send_transaction(transaction)
            return {
                "success": True,
                "tx_hash": tx_hash,
                "path": path,
                "estimated_gas": transaction['gas'],
                "protocol": "uniswap_v3"
            }

        except Exception as e:
            logger.error(f"Error executing {self.protocol_name} swap: {e}")
            return {
                "success": False,
                "error": str(e),
                "protocol": "uniswap_v3"
            }
    
    async def build_swap_tx(
        self,
        token_in: str,
        token_out: str,
        amount_in: Decimal,
        to_address: str,
        min_amount_out: Decimal = Decimal(0),
        fee_tier: int = 3000,
        token_in_decimals: int = 18,
        token_out_decimals: int = 18,
        deadline_offset: int = 1200
    ) -> Dict[str, Any]:
        try:
            import time
            amount_in_wei = int(amount_in * Decimal(f"1e{token_in_decimals}"))
            min_amount_out_wei = int(min_amount_out * Decimal(f"1e{token_out_decimals}"))
            deadline = int(time.time()) + deadline_offset

            params_tuple = (
                self.w3.to_checksum_address(token_in),
                self.w3.to_checksum_address(token_out),
                fee_tier,
                self.w3.to_checksum_address(to_address),
                deadline,
                amount_in_wei,
                min_amount_out_wei,
                0  # sqrtPriceLimitX96
            )

            encoded_params = encode(
                ['(address,address,uint24,address,uint256,uint256,uint256,uint160)'],
                [params_tuple]
            )

            return {
                "to": self.w3.to_checksum_address(self.router_address),
                "value": 0,
                "data": self.EXACT_INPUT_SINGLE + encoded_params.hex(),
                "gas": 180000
            }

        except Exception as e:
            logger.error(f"[{self.dex_name}] build_swap_tx failed: {e}")
            return {}


    async def encode_multicall(self,calls: list[str]) -> str:
        # Ensure all call data are bytes
        calls_bytes = [bytes.fromhex(c[2:]) if c.startswith("0x") else bytes.fromhex(c) for c in calls]
        encoded = encode(['bytes[]'], [calls_bytes])
        return self.MULTICALL_SELECTOR + encoded.hex()
 
    async def get_reserves(self, token0: str, token1: str) -> Tuple[Decimal, Decimal]:
        """Get liquidity for a V3 pool (V3 doesn't have traditional reserves)"""
        try:
            # V3 pools don't have simple reserves like V2
            # Instead, we get the total liquidity from the most liquid pool
            best_pool_info = await self.get_best_pool(token0, token1)
            if best_pool_info:
                pool_address, fee, liquidity = best_pool_info
                # For V3, we return liquidity as both values (simplified)
                return liquidity, liquidity
            
            return Decimal("0"), Decimal("0")
            
        except Exception as e:
            logger.error(f"Error getting {self.protocol_name} liquidity: {e}")
            return Decimal("0"), Decimal("0")
    
    async def get_liquidity_info(self, token0: str, token1: str) -> Dict[str, Any]:
        """Get liquidity information for a V3 token pair"""
        try:
            total_liquidity_usd = Decimal("0")
            best_pool_info = {}
            
            # Check all fee tiers for this token pair
            for fee in self.fee_tiers:
                pool_address = await self.get_pool_address(token0, token1, fee)
                if pool_address:
                    # Get pool liquidity
                    liquidity = await self._get_pool_liquidity(pool_address)
                    
                    if liquidity > 0:
                        # Get additional pool info
                        pool_info = await self._get_pool_info(pool_address)
                        
                        # Estimate liquidity in USD (simplified)
                        # In production, you'd use price oracles
                        liquidity_usd = Decimal(liquidity) / 10**18 * 2000  # Rough estimate for Ethereum
                        
                        total_liquidity_usd += liquidity_usd
                        
                        best_pool_info[f"fee_{fee}"] = {
                            "pool_address": pool_address,
                            "liquidity": liquidity,
                            "liquidity_usd": liquidity_usd,
                            "fee_tier": fee / 10000,  # Convert to percentage
                            **pool_info
                        }
            
            return {
                "total_liquidity_usd": float(total_liquidity_usd),
                "volume_24h": float(total_liquidity_usd) * 0.1,  # Estimate 10% of liquidity as daily volume
                "pools": best_pool_info,
                "fee_tiers": [fee / 10000 for fee in self.fee_tiers]
            }
            
        except Exception as e:
            logger.error(f"Error getting {self.protocol_name} liquidity info: {e}")
            return {"total_liquidity_usd": 0, "volume_24h": 0, "pools": {}}
    
    async def _get_pool_liquidity(self, pool_address: str) -> Decimal:
        """Get total liquidity from a V3 pool"""
        try:
            pool_abi = [
                {
                    "inputs": [],
                    "name": "liquidity",
                    "outputs": [{"internalType": "uint128", "name": "", "type": "uint128"}],
                    "stateMutability": "view",
                    "type": "function"
                }
            ]
            
            pool_contract = self.w3.eth.contract(
                address=pool_address,
                abi=pool_abi
            )
            
            liquidity = await pool_contract.functions.liquidity().call()
            return Decimal(liquidity)
            
        except Exception as e:
            logger.error(f"Error getting pool liquidity: {e}")
            return Decimal("0")
    
    @dex_rate_limited
    async def _get_pool_info(self, pool_address: str) -> Dict[str, Any]:
        """Get additional pool information"""
        try:
            pool_contract = self.w3.eth.contract(address=pool_address, abi=self.pool_abi)
            token0 = await pool_contract.functions.token0().call()
            token1 = await pool_contract.functions.token1().call()
            liquidity = await pool_contract.functions.liquidity().call()
            fee = await pool_contract.functions.fee().call()
            slot0_data = await pool_contract.functions.slot0().call()
            if slot0_data:
                sqrt_price, tick = slot0_data[0],slot0_data[1]
                return {
                    "token0": token0,
                    "token1": token1,
                    "liquidity": Decimal(liquidity),
                    "fee": fee,
                    "sqrt_price_x96": Decimal(sqrt_price),
                    "sqrtPriceX96": Decimal(sqrt_price),
                    "tick": tick,
                    "unlocked": True,  # Simplified
                    "type": "v3"
                }
            return {}

        except Exception as e:
            logger.error(f"Error getting pool info: {e}")
            return {}
    
    async def _get_pool_slot0(self, pool_address: str) -> Optional[Tuple[int, int]]:
        try:
            pool_contract = self.w3.eth.contract(address=pool_address, abi=self.pool_abi)
            slot0 = await pool_contract.functions.slot0().call()
            
            # Handle different return formats
            if isinstance(slot0, (list, tuple)) and len(slot0) >= 2:
                return slot0[0], slot0[1]  # sqrtPriceX96, tick
            else:
                logger.warning(f"Unexpected slot0 format for pool {pool_address}: {slot0}")
                return None
                
        except Exception as e:
            logger.debug(f"slot0() call failed for pool {pool_address}, trying alternative approaches: {e}")
            
            # Fallback 1: Try with minimal slot0 ABI
            try:
                minimal_slot0_abi = [
                    {
                        "inputs": [],
                        "name": "slot0",
                        "outputs": [
                            {"name": "sqrtPriceX96", "type": "uint160"},
                            {"name": "tick", "type": "int24"}
                        ],
                        "stateMutability": "view",
                        "type": "function"
                    }
                ]
                
                minimal_contract = self.w3.eth.contract(address=pool_address, abi=minimal_slot0_abi)
                slot0_minimal = await minimal_contract.functions.slot0().call()
                
                if isinstance(slot0_minimal, (list, tuple)) and len(slot0_minimal) >= 2:
                    logger.debug(f"Minimal ABI decode successful for pool {pool_address}")
                    return slot0_minimal[0], slot0_minimal[1]
                    
            except Exception as minimal_error:
                logger.debug(f"Minimal ABI approach failed for pool {pool_address}: {minimal_error}")
            
            # Fallback 2: Manual raw call with data decoding
            try:
                # slot0() function selector: 0x3850c7bd
                call_data = "0x3850c7bd"
                result = await self.w3.eth.call({
                    "to": pool_address,
                    "data": call_data
                })
                
                if len(result) >= 64:  # At least 2 32-byte words for sqrtPriceX96 and tick
                    # Decode first 32 bytes as uint160 (sqrtPriceX96)
                    sqrt_price_x96 = int.from_bytes(result[12:32], byteorder='big')  # Skip first 12 bytes for uint160
                    # Decode next 32 bytes as int24 (tick) - but it's stored as int256
                    tick_bytes = result[32:64]
                    tick = int.from_bytes(tick_bytes, byteorder='big', signed=True)
                    # Convert to int24 range
                    if tick > 2**23 - 1:
                        tick = tick - 2**256
                    
                    logger.debug(f"Manual decode successful for pool {pool_address}: sqrtPriceX96={sqrt_price_x96}, tick={tick}")
                    return sqrt_price_x96, tick
                    
            except Exception as manual_error:
                logger.debug(f"Manual decoding also failed for pool {pool_address}: {manual_error}")
            
            # Fallback 3: Return None but don't spam error logs
            logger.warning(f"All slot0 decoding methods failed for pool {pool_address}, skipping")
            return None

    async def get_tickBitmap(self, pool_address: str, wordPosition: int) -> Optional[int]:
        try:
            pool_contract = self.w3.eth.contract(address=pool_address, abi=self.pool_abi)
            tickBitmap = await pool_contract.functions.tickBitmap(wordPosition).call()
            return tickBitmap
        except Exception as e:
            logger.error(f"Error getting tickBitmap for pool {pool_address}: {e}")
            return None

    async def get_price(self, token_in: str, token_out: str, fee: int = 3000) -> Optional[Decimal]:
        """
        Use slot0 sqrtPriceX96 for exact spot price.
        price = (sqrtPriceX96 / 2^96)^2
        """
        try:
            # locate pool
            factory = self.w3.eth.contract(address=self.factory_address, abi=self.factory_abi)
            pool_address = factory.functions.getPool(token_in, token_out, fee).call()
            if int(pool_address, 16) == 0:
                return None

            pool = self.w3.eth.contract(address=pool_address, abi=self.abi_pool)
            slot0 = await pool.functions.slot0().call()
            sqrtPriceX96 = slot0[0]
            price = (Decimal(sqrtPriceX96) / (1 << 96)) ** 2

            # Ensure correct token orientation
            token0 = await pool.functions.token0().call()
            if token_in.lower() != token0.lower():
                price = Decimal(1) / price
            return price
        except Exception as e:
            print(f"[{self.dex_name}] get_price failed: {e}")
            return None
        
    async def _estimate_swap_gas_cost(self) -> Decimal:
        """Estimate gas cost for a V3 swap"""
        try:
            gas_price = await self.w3.eth.gas_price
            gas_limit = 200000  # V3 swaps typically use more gas
            
            # Get ETH price in USD
            eth_price_usd = Decimal("2000")  # Simplified
            
            gas_cost_eth = Decimal(gas_price * gas_limit) / Decimal(10**18)
            gas_cost_usd = gas_cost_eth * eth_price_usd
            
            return gas_cost_usd
            
        except Exception as e:
            logger.error(f"Error estimating V3 gas cost: {e}")
            return Decimal("10")  # Default $10 estimate
        
    def decode_swap(self, tx: TxData) -> Dict[str, Any]:
        try:
            func_obj, func_params = self.router_contract.decode_function_input(tx.input)
            method = func_obj.fn_name
            token_in, token_out, fee, path, amount_in, recipient = None, None, None, [], Decimal(0), None

            if method == "exactInputSingle":
                params = func_params["params"]
                token_in = params["tokenIn"]
                token_out = params["tokenOut"]
                fee = params["fee"]
                amount_in = Decimal(params["amountIn"])
                recipient = params["recipient"]
                path = [token_in, token_out]

            elif method == "exactInput":
                params = func_params["params"]
                encoded_path = params["path"]
                # decode path: (tokenIn, fee, tokenOut) repeating
                path = self._decode_v3_path(encoded_path)
                token_in, token_out = path[0][0], path[0][-1]
                fee = path[1]
                amount_in = Decimal(params["amountIn"])
                recipient = params["recipient"]

            elif method in ["exactOutputSingle", "exactOutput"]:
                # Similar decoding, but focuses on amountOut
                params = func_params["params"]
                token_in = params["tokenIn"] if "tokenIn" in params else None
                token_out = params["tokenOut"] if "tokenOut" in params else None
                fee = params["fee"] if "fee" in params else None
                amount_in = Decimal(params.get("amountInMaximum", 0))
                recipient = params["recipient"]
            
            else:
                return {"error": "Unknown function name", "function": func_obj.fn_name}

            return {
                "function": method,
                "token_in": token_in,
                "token_out": token_out,
                "fee": fee,
                "path": path,
                "amount_in": amount_in,
                "recipient": recipient
            }
        except Exception as e:
            logger.error(f"decode_swap V3 failed: {str(e)}")
            return {"error": f"decode_swap V3 failed: {str(e)}"}

    def _decode_v3_path(self, encoded_path: str) -> list[str]:
        """
        Decodes the Uniswap V3 path (tokenIn, fee, tokenOut...) into a token list.
        """
        if isinstance(encoded_path, bytes):
            encoded_path = encoded_path.hex()

        raw = bytes.fromhex(encoded_path[2:] if encoded_path.startswith("0x") else encoded_path)
        tokens = []
        fees = None
        i = 0
        while i < len(raw):
            token = "0x" + raw[i:i+20].hex()
            tokens.append(token)
            i += 20
            if i < len(raw):
                fees = int.from_bytes(raw[i:i+3], byteorder='big')
                i += 3
        return tokens, fees

    async def get_pool_state(self, pool, token_in=None, token_out=None):
        info = await self._get_pool_info(pool)
        sqrt_price_x96 = Decimal(info["sqrtPriceX96"])
        price_token1_per_token0 = (sqrt_price_x96 / (1 << 96)) ** 2
        liquidity = Decimal(info["liquidity"])
        token0 = info["token0"]

        if token_in and token_out:
            if token_in.lower() == token0.lower():
                price = price_token1_per_token0  # token0→token1
            else:
                price = Decimal(1) / price_token1_per_token0  # token1→token0
        else:
            price = price_token1_per_token0

        return {
            "type": "v3",
            "sqrt_price_x96": sqrt_price_x96,
            "price": price,
            "liquidity": liquidity
        }

    async def simulate_swap(self, token_in: str, token_out: str, amount_in: Decimal, fee: int):
        """
        Approximate V3 swap impact using Δ(1/sqrt(P)) ≈ dx/L.
        This ignores multi-tick crossing but works for small pending tx backrun detection.
        """
        pool = await self.get_pool(token_in, token_out, fee)
        pool_cont = await self.w3.contract(address=pool, abi=self.pool_abi)
        sqrt_price_x96 = pool_cont.functions.slot0().call()[0]
        liquidity = pool_cont.functions.liquidity().call()
        token0 = await pool_cont.functions.token0().call()
        amt_in = Decimal(amount_in)

        sqrt_price = sqrt_price_x96 / (1 << 96)
        price_before = sqrt_price ** 2

        if token_in.lower() == token0.lower():
            # token0 -> token1 swap
            delta = amt_in / liquidity
            new_sqrt_price = sqrt_price + delta
        else:
            # token1 -> token0 swap
            delta = amt_in / liquidity
            new_sqrt_price = sqrt_price - delta

        price_after = new_sqrt_price ** 2

        return {
            "type": "v3",
            "sqrt_price_x96": Decimal(int(new_sqrt_price * (1 << 96))),
            "price": price_after,
            "liquidity": liquidity
        }