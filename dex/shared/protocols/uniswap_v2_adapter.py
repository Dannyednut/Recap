import asyncio
import logging
import time
from decimal import Decimal
from typing import Dict, List, Optional, Tuple, Any
from web3 import AsyncWeb3
from eth_abi.abi import encode
from ...shared.interfaces.unified_adapter_interface import UnifiedV2AdapterInterface, STANDARD_V2_FEE_RATE
from ...shared.network_config import NetworkConfig
from ...shared.abi_fetcher import get_contract_abi_with_fallback, get_contract_abi
from ...shared.models.arbitrage_models import SwapQuote, Token, DexPair
from ...shared.utils.rate_limiter import dex_rate_limited, DEFAULT_BATCH_PROCESSOR
from web3.types import TxData

logger = logging.getLogger(__name__)

class UniswapV2Adapter(UnifiedV2AdapterInterface):
    """Uniswap V2-like DEX adapter"""
    SWAP_EXACT_TOKENS_FOR_TOKENS = "0x38ed1739"
    
    def __init__(self, engine, chain, dex_name="uniswap_v2"):
        self.engine = engine
        self.w3 = engine.w3
        self.dex_name = dex_name
        self.chain = chain
        self.protocol_version = "v2"
        self.protocol_name = dex_name.replace("_", " ").title()

        # Load network-aware config
        self.cfg = NetworkConfig.get_all_configs()[chain]
        self.dex_cfg = self.cfg["dexes"][dex_name]
        self.factory_address = self.dex_cfg["factory"]
        self.router_address = self.dex_cfg["router"]
        self.WETH = self.cfg["tokens"].get("WETH", self.cfg["tokens"].get("WBNB", self.cfg['tokens'].get("WMATIC", None)))
        self.USDC = self.cfg["tokens"].get("USDC", self.cfg["tokens"].get("USDT", self.cfg['tokens'].get("DAI", None)))

        # ABIs (lazy load in initialize)
        self.factory_abi = None
        self.pair_abi = None
        self.router_abi = None

        # Contracts
        self.factory_contract = None
        self.router_contract = None

        # Caches
        self.pool_cache: Dict[str, str] = {}          # "a-b" -> pair addr
        self.token_cache: Dict[str, Token] = {}       # addr -> Token
        self.pair_cache: Dict[str, DexPair] = {}      # addr -> DexPair
        self.token_decimals_cache: Dict[str, int] = {}
        self.price_cache: Dict[str, Decimal] = {}

        # Misc
        self.fee_rate = STANDARD_V2_FEE_RATE
        self._initialized = False

    # ----------------------------------------------------------------------
    # Initialization
    # ----------------------------------------------------------------------
    async def initialize(self):
        if self._initialized:
            return
        try:
            network = self.cfg["network_name"]

            self.factory_abi = await get_contract_abi_with_fallback(self.chain, network, self.factory_address, "uniswap_v2_factory")
            self.pair_abi = await get_contract_abi_with_fallback(self.chain, network, "0x0000000000000000000000000000000000000000", "uniswap_v2_pair")
            self.router_abi = await get_contract_abi_with_fallback(self.chain, network, self.router_address, "uniswap_v2_router")

        except Exception as e:
            logger.error(f"Error initializing {self.protocol_name}, using fallback ABIs: {e}")
            self.factory_abi = get_contract_abi("uniswap_v2_factory")
            self.pair_abi = get_contract_abi("uniswap_v2_pair")
            self.router_abi = get_contract_abi("uniswap_v2_router")

        # Setup contracts
        self.factory_contract = self.w3.eth.contract(address=self.factory_address, abi=self.factory_abi)
        self.router_contract = self.w3.eth.contract(address=self.router_address, abi=self.router_abi)
        self._initialized = True
        logger.info(f"{self.protocol_name} adapter initialized")
        
    # ----------------------------------------------------------------------
    # Token helpers
    # ----------------------------------------------------------------------
    async def _build_token(self, address: str) -> Token:
        if address in self.token_cache:
            return self.token_cache[address]

        token_info = await self.engine.erc20_helper.get_token_info(address)

        token = Token(address=self.w3.to_checksum_address(address), symbol=token_info["symbol"], name=token_info["name"], decimals=token_info["decimals"])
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
    # Pair discovery
    # ----------------------------------------------------------------------
    @dex_rate_limited
    async def get_pair_address(self, token_a: str, token_b: str) -> Optional[str]:
        # Remove initialization call from rate-limited method to prevent deadlocks
        key = (token_a, token_b, 3000)
        if key in self.pool_cache:
            return self.pool_cache[key]

        pair = await self.factory_contract.functions.getPair(token_a, token_b).call()
        if pair == "0x0000000000000000000000000000000000000000":
            return None
        self.pool_cache[key] = pair
        return pair

    async def get_pool(self, token_a: str, token_b: str, fee: int = None) -> Optional[str]:
        await self.initialize()
        return await self.get_pair_address(token_a, token_b)
    
    async def get_all_pairs(self, limit: Optional[int] = None) -> Dict[str, DexPair]:
        """Return all pairs from the factory"""
        await self.initialize()
        try:
            total = await self.factory_contract.functions.allPairsLength().call()
            if limit:
                total = min(total, limit)

            results: Dict[str, DexPair] = {}
            tasks = []
            for i in range(total):
                pair_address = await self.factory_contract.functions.allPairs(i).call()
                pair = self.w3.eth.contract(address=pair_address, abi=self.pair_abi)
                token0_addr = await pair.functions.token0().call()
                token1_addr = await pair.functions.token1().call()

                # Create the coroutine but don't await it yet - it will be awaited by the batch processor
                task = self._make_dexpair_task(token0_addr, token1_addr, pair_address)
                tasks.append(task)
            
            total_batches = (len(tasks) - 1) // DEFAULT_BATCH_PROCESSOR.batch_size + 1 if tasks else 0
            async for i, dexpairs in DEFAULT_BATCH_PROCESSOR.stream_batches(tasks, return_exceptions=True, name="UniswapV2Adapter.get_all_pairs"):
                logger.info(f"Processing batch {i}/{total_batches} with {len(dexpairs)} results from UniswapV2Adapter.get_all_pairs")
                for dp in dexpairs:
                    if isinstance(dp, DexPair):
                        results[dp.address] = dp
                    elif isinstance(dp, Exception):
                        logger.debug(f"Expected exception in pool creation: {dp}")
                    elif dp is not None:
                        logger.error(f"Unexpected result getting pairs: {dp}")
            return results
        except Exception as e:
            logger.error(f"Error getting all pairs: {e}")
            # Clean up any pending tasks to avoid unawaited coroutine warnings
            if 'tasks' in locals():
                for task in tasks:
                    if hasattr(task, 'close'):
                        task.close()
            return {}

    async def get_pairs_for_tokens(self, tokens: List[str], return_tasks: bool = False) -> Dict[str, DexPair]:
        """
        Get pairs for a list of tokens (snapshot API)
        tokens: list of token addresses (strings)
        return_tasks: if True, returns list of coroutine tasks instead of executing them
        Returns: dict of pair_address -> DexPair or list of tasks if return_tasks=True
        """
        await self.initialize()
        token_set = {t.lower() for t in tokens}
        try:
            total = await self.factory_contract.functions.allPairsLength().call()

            tasks = []
            for i in range(total):
                pair_address = await self.factory_contract.functions.allPairs(i).call()
                pair = self.w3.eth.contract(address=pair_address, abi=self.pair_abi)
                token0_addr = (await pair.functions.token0().call()).lower()
                token1_addr = (await pair.functions.token1().call()).lower()
                if token0_addr in token_set or token1_addr in token_set:
                    # Create the coroutine but don't await it yet - it will be awaited by the batch processor
                    task = self._make_dexpair_task(token0_addr, token1_addr, pair_address)
                    tasks.append(task)
            
            # If return_tasks is True, return the tasks for external processing
            if return_tasks:
                return tasks
            
            results: Dict[str, DexPair] = {}
            async for i, dexpairs in DEFAULT_BATCH_PROCESSOR.stream_batches(tasks, return_exceptions=True):
                for dp in dexpairs:
                    if isinstance(dp, DexPair):
                        results[dp.address] = dp
                    elif isinstance(dp, Exception):
                        logger.debug(f"Expected exception in pair creation: {dp}")
                    elif dp is not None:
                        logger.error(f"Unexpected result getting pairs: {dp}")
            return results
        except Exception as e:
            logger.error(f"Error getting pairs for tokens: {e}")
            # Clean up any pending tasks to avoid unawaited coroutine warnings
            if 'tasks' in locals():
                for task in tasks:
                    if hasattr(task, 'close'):
                        task.close()
            return {}

    async def _make_dexpair_task(self, token_a: str, token_b: str, pair_addr: str) -> Optional[DexPair]:
        pair_addr = self.w3.to_checksum_address(pair_addr)
        if pair_addr in self.pair_cache:
            return self.pair_cache[pair_addr]
            
        t0 = await self._build_token(token_a)
        t1 = await self._build_token(token_b)
        dp = DexPair(
            address=pair_addr,
            token_a=t0,
            token_b=t1,
            dex_name=self.dex_name,
            protocol_version=self.protocol_version,
        )
        self.pair_cache[pair_addr] = dp
        return dp
    # ----------------------------------------------------------------------
    # Reserves / price helpers (same signatures as your old file)
    # ----------------------------------------------------------------------
    async def get_reserves(self, token0: str, token1: str) -> Tuple[Decimal, Decimal]:
        try:
            pair_addr = await self.get_pair_address(token0, token1)
            if not pair_addr:
                return Decimal(0), Decimal(0)
            contract = self.w3.eth.contract(address=pair_addr, abi=self.pair_abi)
            r = await contract.functions.getReserves().call()
            return Decimal(r[0]), Decimal(r[1])
        except Exception as e:
            logger.debug(f"Error getting reserves: {e}")
            return Decimal(0), Decimal(0)
    

    # ----------------------------------------------------------------------
    # others
    # ----------------------------------------------------------------------
    @dex_rate_limited
    async def get_token_price(self, token_a: str, token_b: str) -> Optional[Decimal]:
        """Get price of token_a in terms of token_b from Uniswap V2 pool"""
        try:
            token_a = self.w3.to_checksum_address(token_a)
            token_b = self.w3.to_checksum_address(token_b)
            pair_address = await self.get_pair_address(token_a, token_b)
            if not pair_address:
                return None

            reserves = await self.get_reserves(token_a, token_b)
            if not reserves:
                return None

            reserve0, reserve1 = reserves

            # Get token order in pair
            pair_contract = self.w3.eth.contract(address=pair_address, abi=self.pair_abi)
            token0 = await pair_contract.functions.token0().call()

            # Calculate price based on token order
            if token0.lower() == token_a.lower():
                # token_a is token0, token_b is token1
                if reserve0 == 0:
                    return None
                price = Decimal(reserve1) / Decimal(reserve0)
            else:
                # token_a is token1, token_b is token0
                if reserve1 == 0:
                    return None
                price = Decimal(reserve0) / Decimal(reserve1)

            return price

        except Exception as e:
            logger.error(f"Error getting price for {token_a}/{token_b}: {e}")
            return None
    
    async def get_eth_price(self) -> Optional[Decimal]:
        try:
            return await self.get_token_price(self.WETH, self.USDC)
        except Exception as e:
            logger.error(f"Error getting ETH price: {e}")
            return Decimal("4000.00")

    # async def get_pair_price(self, pair_address: str) -> Optional[Decimal]:
    #     """Get price of token_a in terms of token_b from Uniswap V2 pool"""
    #     try:  
    #         # Get reserves directly from pair contract
    #         pair_contract = self.w3.eth.contract(address=pair_address, abi=self.pair_abi)
    #         reserves = await pair_contract.functions.getReserves().call()
    #         if not reserves:
    #             return None
                
    #         reserve0, reserve1, _ = reserves
            
    #         # Get token order in pair
    #         pair_contract = self.w3.eth.contract(address=pair_address, abi=self.pair_abi)
            
    #         price = Decimal(reserve0) / Decimal(reserve1)
                
    #         return price
            
    #     except Exception as e:
    #         logger.error(f"Error getting price for {pair_address}: {e}")
    #         return None
        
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
    
    async def get_pool_liquidity(self, token_a: str, token_b: str) -> Optional[Tuple[Decimal, Decimal]]:
        """Get pool liquidity for a pair"""
        try:
            reserves = await self.get_reserves(token_a, token_b)
            if not reserves:
                return None
                
            reserve0, reserve1 = reserves
            return Decimal(reserve0), Decimal(reserve1)
            
        except Exception as e:
            logger.error(f"Error getting liquidity for {token_a}/{token_b}: {e}")
            return None
    
    async def get_amounts_out(self, amount_in: Decimal, path: List[str]) -> List[Decimal]:
        """Get output amounts for a given input amount and token path"""
        try:
            # Get token decimals for proper conversion
            token_in_decimals = await self.get_token_decimals(path[0])
            
            # Convert amount to wei using actual token decimals
            amount_in_wei = int(amount_in * Decimal(10**token_in_decimals))
            
            # Get amounts out
            amounts = await self.router_contract.functions.getAmountsOut(amount_in_wei, path).call()
            
            # Convert back to decimal amounts using respective token decimals
            decimal_amounts = []
            for i, amount in enumerate(amounts):
                token_decimals = await self.get_token_decimals(path[i])
                decimal_amounts.append(Decimal(amount) / Decimal(10**token_decimals))
            
            return decimal_amounts
            
        except Exception as e:
            logger.error(f"Error getting amounts out: {e}")
            return [Decimal("0")] * len(path)
        
    
    async def get_amounts_in(self, amount_out: Decimal, path: List[str]) -> List[Decimal]:
        """Get input amounts for a given output amount and token path"""
        try:
            # Convert amount to wei (assuming 18 decimals for simplicity)
            amount_out_wei = int(amount_out * Decimal(10**18))
            
            # Get amounts in
            amounts = await self.router_contract.functions.getAmountsIn(amount_out_wei, path).call()
            
            # Convert back to decimal amounts
            return [Decimal(amount) / Decimal(10**18) for amount in amounts]
            
        except Exception as e:
            logger.error(f"Error getting amounts in: {e}")
            return [Decimal("0")] * len(path)
    
    
    def calculate_amount_out(self, amount_in: int, reserve_in: int, reserve_out: int) -> int:
        """Calculate output amount using Uniswap V2 formula with 0.3% fee"""
        if amount_in <= 0 or reserve_in <= 0 or reserve_out <= 0:
            return 0
            
        # Apply 0.3% fee
        amount_in_with_fee = amount_in * 997
        numerator = amount_in_with_fee * reserve_out
        denominator = (reserve_in * 1000) + amount_in_with_fee
        
        return numerator // denominator
    
    def calculate_amount_in(self, amount_out: int, reserve_in: int, reserve_out: int) -> int:
        """Calculate input amount needed for desired output amount"""
        if amount_out <= 0 or reserve_in <= 0 or reserve_out <= 0:
            return 0
            
        if amount_out >= reserve_out:
            return 0  # Not enough liquidity
            
        numerator = reserve_in * amount_out * 1000
        denominator = (reserve_out - amount_out) * 997
        
        return (numerator // denominator) + 1
    
    async def get_price_impact(self, amount_in: Decimal, token_in: str, token_out: str) -> Decimal:
        """
        Calculate price impact for a swap (V2).
        """
        try:
            reserve_in, reserve_out = await self.get_reserves(token_in, token_out)
            if reserve_in == 0 or reserve_out == 0:
                return Decimal("100")

            # Mid price (no trade)
            mid_price = reserve_out / reserve_in

            # Execution price (with trade)
            amounts_out = await self.get_amounts_out(amount_in, [token_in, token_out])
            if len(amounts_out) < 2 or amounts_out[1] == 0:
                return Decimal("100")

            execution_price = amounts_out[1] / amount_in

            impact = (mid_price - execution_price) / mid_price * 100
            return max(Decimal("0"), impact.quantize(Decimal("0.0001")))
        except Exception as e:
            logger.error(f"Error calculating price impact: {e}")
            return Decimal("100")

    async def get_quote(self, amount_in: Decimal, token_in: str, token_out: str) -> SwapQuote:
        """Get quote for a V2 swap using get_amounts_out"""
        try:
            # Use get_amounts_out to get the quote (V2 method)
            path = [token_in, token_out]
            amounts = await self.get_amounts_out(amount_in, path)
            
            if len(amounts) < 2:
                raise Exception("Invalid amounts returned")
            
            amount_out = amounts[1]
            
            # Calculate price impact (simplified for V2)
            
            price_impact = await self.get_price_impact(amount_in, token_in, token_out)
            
            # Calculate gas cost
            gas_cost = await self._estimate_swap_gas_cost()
            
            return SwapQuote(
                amount_in=amount_in,
                amount_out=amount_out,
                price_impact=price_impact,
                gas_cost=gas_cost,
                protocol="uniswap_v2",
                route=[token_in, token_out]
            )
            
        except Exception as e:
            logger.error(f"Error getting {self.protocol_name} quote: {e}")
            return SwapQuote(
                amount_in=amount_in,
                amount_out=Decimal("0"),
                price_impact=Decimal("100"),
                gas_cost=Decimal("0"),
                protocol="uniswap_v2",
                route=[token_in, token_out]
            )
    
    async def execute_swap(
        self,
        token_in: str,
        token_out: str,
        amount_in: int,
        to_address: str,
        min_amount_out: int = 0,
        path: list = None,
        fee: int = None,  # kept for compatibility, unused in V2
    ) -> dict:
        """
        Unified swap interface for Uniswap V2.
        token_in, token_out: token addresses
        amount_in, min_amount_out: integer amounts (already in wei)
        to_address: recipient
        path: optional multi-hop route (defaults to [token_in, token_out])
        """

        try:
            deadline = int(time.time()) + 600  # 10 min safety buffer

            if not path:
                path = [self.w3.to_checksum_address(token_in),
                        self.w3.to_checksum_address(token_out)]

            tx = self.router_contract.functions.swapExactTokensForTokens(
                amount_in,
                min_amount_out,
                path,
                self.w3.to_checksum_address(to_address),
                deadline
            ).build_transaction({
                "from": self.w3.to_checksum_address(to_address),
                "gas": 200000,
                "gasPrice": await self.w3.eth.gas_price,
                "nonce": await self.w3.eth.get_transaction_count(to_address),
            })


            tx_hash = await self.engine.send_transaction(tx)
            
            return {
                "success": True,
                "transaction": tx_hash,
                "protocol": "uniswap_v2",
                "path": path,
                "amount_in": amount_in,
                "min_amount_out": min_amount_out,
            }

        except Exception as e:
            return {
                "success": False,
                "error": str(e),
                "protocol": "uniswap_v2",
            }


    
    
    async def build_swap_tx(
        self,
        token_in: str,
        token_out: str,
        amount_in: Decimal,
        to_address: str,
        min_amount_out: Decimal = Decimal(0),
        token_in_decimals: int = 18,
        token_out_decimals: int = 18,
        deadline_offset: int = 1200
    ) -> Dict[str, Any]:
        try:
            amount_in_wei = int(amount_in * Decimal(f"1e{token_in_decimals}"))
            min_amount_out_wei = int(min_amount_out * Decimal(f"1e{token_out_decimals}"))
            deadline = int(time.time()) + deadline_offset

            path = [
                self.w3.to_checksum_address(token_in),
                self.w3.to_checksum_address(token_out),
            ]

            encoded_params = encode(
                ['uint256', 'uint256', 'address[]', 'address', 'uint256'],
                [amount_in_wei, min_amount_out_wei, path, self.w3.to_checksum_address(to_address), deadline]
            )

            return {
                "to": self.w3.to_checksum_address(self.router_address),
                "value": 0,
                "data": self.SWAP_EXACT_TOKENS_FOR_TOKENS + encoded_params.hex(),
                "gas": 150000
            }

        except Exception as e:
            logger.error(f"[{self.dex_name}] build_swap_tx failed: {e}")
            return {}

    async def _get_pool_info(self, pool_address: str) -> Dict[str, Any]:
        """Get liquidity information for a V2 token pair"""
        try:
            pool_contract = self.w3.eth.contract(address=pool_address, abi=self.pair_abi)
            
            # Get reserves
            reserve0, reserve1, _ = await pool_contract.functions.getReserves().call()
            token0 = await pool_contract.functions.token0().call()
            token1 = await pool_contract.functions.token1().call()
            
            # Estimate liquidity in USD (simplified)
            # In production, you'd use price oracles
            liquidity_usd = (Decimal(reserve0) + Decimal(reserve1)) / 10**18 * 1000  # Rough estimate
            
            return {
                "liquidity_usd": liquidity_usd,
                "volume_24h": liquidity_usd * Decimal(0.1),  # Estimate 10% of liquidity as daily volume
                "pair_address": pool_address,
                "reserve0": Decimal(reserve0),
                "reserve1": Decimal(reserve1),
                "token0": token0,
                "token1": token1,
                "fee_tier": 0.003,  # V2 has fixed 0.3% fee
                "type": "v2"
            }
            
        except Exception as e:
            logger.error(f"Error getting {self.protocol_name} liquidity info: {e}")
            return {"liquidity_usd": 0, "volume_24h": 0}
        
    
    async def get_price(self, token_in: str, token_out: str, fee: int = 3000) -> Optional[Decimal]:
        """
        Fetch spot price from reserves: price = reserve_out / reserve_in
        """
        try:
            pair_address = await self.get_pair_address(token_in, token_out)
            if pair_address is None:
                return None
            pair = self.w3.eth.contract(address=pair_address, abi=self.abi_pair)
            reserves = await pair.functions.getReserves().call()
            reserve0, reserve1 = reserves[0], reserves[1]
            token0 = await pair.functions.token0().call()
            if token_in.lower() == token0.lower():
                return Decimal(reserve1) / Decimal(reserve0) if reserve0 > 0 else None
            else:
                return Decimal(reserve0) / Decimal(reserve1) if reserve1 > 0 else None
        except Exception as e:
            print(f"[{self.dex_name}] get_price failed: {e}")
            return None
        
    async def _estimate_swap_gas_cost(self) -> Decimal:
        """Estimate gas cost for a V2 swap"""
        try:
            gas_price = await self.w3.eth.gas_price
            gas_limit = 150000  # V2 swaps typically use less gas than V3
            
            # Get ETH price in USD
            eth_price_usd = Decimal("2000")  # Simplified
            
            gas_cost_eth = Decimal(gas_price * gas_limit) / Decimal(10**18)
            gas_cost_usd = gas_cost_eth * eth_price_usd
            
            return gas_cost_usd
            
        except Exception as e:
            logger.error(f"Error estimating V2 gas cost: {e}")
            return Decimal("8")  # Default $8 estimate
        
    def decode_swap(self, tx: TxData):
        """Fetches a transaction and decodes its input data."""
        try:
            func_obj, params = self.router_contract.decode_function_input(tx.input)

            if func_obj.fn_name in ['swapExactTokensForTokens', 'swapTokensForExactTokens', 'swapExactTokensForTokensSupportingFeeOnTransferTokens']:
                swap_params = params
                token_in = params['path'][0]
                token_out = params['path'][-1]
                amount_in = params['amountIn'] if 'amountIn' in params else params.get('amountInMax', 0)
                amount_out = params['amountOut'] if 'amountOut' in params else params.get('amountOutMin', 0)

            elif func_obj.fn_name in ['swapExactETHForTokens', 'swapETHForExactTokens', 'swapExactETHForTokensSupportingFeeOnTransferTokens']:
                swap_params = params
                token_in = self.WETH
                token_out = params['path'][-1]
                amount_in = tx.value
                amount_out = params['amountOut'] if 'amountOut' in params else params.get('amountOutMin', 0)

            elif func_obj.fn_name in ['swapExactTokensForETH', 'swapTokensForExactETH', 'swapExactTokensForETHSupportingFeeOnTransferTokens']:
                swap_params = params
                token_in = params['path'][0]
                token_out = self.WETH
                amount_in = params['amountIn'] if 'amountIn' in params else params.get('amountInMax', 0)
                amount_out = params['amountOut'] if 'amountOut' in params else params.get('amountOutMin', 0)

            else:
                return {"error": "Unknown function name", "function": func_obj.fn_name}
            return {
                "function": func_obj.fn_name,
                "token_in": token_in,
                "token_out": token_out,
                "amount_in": amount_in,
                "amount_out": amount_out,
                "raw_params": swap_params
            }
        except Exception as e:
            logger.error(f"Error decoding function input. It might be a complex tx (multicall) or the wrong ABI: {e}")
            return {"error": f"decoding_swap V2 failed : {str(e)}"}
            
    async def get_pool_state(self, pool_address, token_in, token_out=None):
        info = await self._get_pool_info(pool_address)
        reserve0 = info["reserve0"]
        reserve1 = info["reserve1"]
        token0 = info["token0"]
        if token_in and token_out:
            # Align direction to token_in -> token_out
            if token_in.lower() == token0.lower():
                price = reserve1 / reserve0 if reserve0 > 0 else None
            else:
                price = reserve0 / reserve1 if reserve1 > 0 else None
        else:
            price = reserve1 / reserve0 if reserve0 > 0 else None

        return {
            "type": "v2",
            "reserves": (reserve0, reserve1),
            "price": price
        }

    async def simulate_swap(self, token_in, token_out, amount_in, fee):
        """
        Simulate constant-product AMM swap, update reserves, return future price.
        """
        r0, r1 = await self.get_reserves(token_in, token_out)
        amt_in = Decimal(amount_in)

        # determine swap direction
        pair = await self.get_pool(token_in, token_out)
        token0 = await self.w3.contract(address=pair, abi=self.pair_abi).functions.token0().call()
        reserve_in, reserve_out = r0, r1 if token_in.lower() == token0.lower() else r1, r0

        amount_in_with_fee = amt_in * Decimal("997")  # 0.3% fee
        numerator = amount_in_with_fee * reserve_out
        denominator = reserve_in * Decimal("1000") + amount_in_with_fee
        amount_out = numerator / denominator

        # new reserves after swap
        new_reserve_in = reserve_in + amt_in
        new_reserve_out = reserve_out - amount_out

        future_price = new_reserve_out / new_reserve_in

        return {
            "type": "v2",
            "reserves": (new_reserve_in, new_reserve_out),
            "price": future_price
        }