"""
Unified Adapter Interface for EVM Protocol Adapters

This module defines the standard interface that all V2, V3, and
specialized protocol adapters (Uniswap, Curve, Sushi, Balancer, etc.)
must implement to ensure consistency across all EVM chains.
"""

from abc import ABC, abstractmethod
from web3 import AsyncWeb3
from decimal import Decimal
from typing import Dict, Any, Optional, Tuple, List
import logging
from dataclasses import dataclass

# Models
from ..models.arbitrage_models import SwapQuote

logger = logging.getLogger(__name__)


@dataclass
class DexPool:
    dex_name: str
    address: str
    tokens: List[str]        # supports 2+ tokens (Curve pools can have many)
    extra: Optional[Dict] = None


class BaseDexAdapter(ABC):
    """
    Base class for all DEX integrations.
    Defines shared properties and abstract methods required by every DEX.
    """

    def __init__(self, engine, chain: str, dex_name: str):
        self.w3: AsyncWeb3 = engine.w3
        self.chain = chain
        self.dex_name = dex_name
        self._initialized: bool = False

    @property
    def name(self) -> str:
        return self.dex_name

    @property
    def protocol_name(self) -> str:
        return f"{self.chain}:{self.dex_name}"

    async def initialize(self):
        """
        Override if your adapter requires ABI/contract initialization.
        """
        if self._initialized:
            return self._initialized
        self._initialized = True
        logger.info(f"{self.protocol_name} adapter initialized")
        return self._initialized

    def to_checksum(self, address: str) -> str:
        try:
            return self.w3.to_checksum_address(address)
        except Exception:
            return address

    # ---------- Required Interface ----------
    @abstractmethod
    async def get_all_pools(self) -> List[DexPool]:
        """Discover all pools from registry/factory."""
        pass

    @abstractmethod
    async def get_pair_address(self, tokenA: str, tokenB: str) -> Optional[str]:
        """Return pool address for a token pair, if exists."""
        pass

    @abstractmethod
    async def get_amounts_out(
        self, pool: str, token_in: str, token_out: str, amount_in: int
    ) -> int:
        """Quote amount out for given token_in → token_out swap."""
        pass

    @abstractmethod
    async def get_amounts_in(
        self, pool: str, token_in: str, token_out: str, amount_out: int
    ) -> int:
        """Quote amount in required to get a given output."""
        pass

    @abstractmethod
    async def get_liquidity_info(self, pool: str) -> Dict[str, Any]:
        """Fetch liquidity/reserve data for a pool."""
        pass

    @abstractmethod
    async def estimate_swap_cost(
        self, pool: str, token_in: str, token_out: str, amount_in: int
    ) -> int:
        """Estimate gas cost for swap."""
        pass

    @abstractmethod
    async def execute_swap(
        self,
        pool: str,
        token_in: str,
        token_out: str,
        amount_in: int,
        min_out: int,
        from_address: str,
        private_key: str,
    ) -> str:
        """Perform a swap transaction and return tx hash."""
        pass

class UnifiedV2AdapterInterface(ABC):
    """Standard interface for all V2 protocol adapters (Uniswap V2, PancakeSwap V2, QuickSwap, SushiSwap)"""
    
    @abstractmethod
    def __init__(self, engine, config):
        """Initialize adapter with engine and config"""
        self.protocol_version = 'v2'
    
    @abstractmethod
    async def get_pair_address(self, token0: str, token1: str) -> Optional[str]:
        """Get pair address for two tokens"""
        pass
    
    @abstractmethod
    async def get_reserves(self, token0: str, token1: str) -> Tuple[Decimal, Decimal]:
        """Get reserves for a token pair (not pair address)"""
        pass
    
    @abstractmethod
    async def get_amounts_out(self, amount_in: Decimal, path: List[str]) -> List[Decimal]:
        """Get output amounts for a given input amount and token path"""
        pass
    
    @abstractmethod
    async def get_amounts_in(self, amount_out: Decimal, path: List[str]) -> List[Decimal]:
        """Get input amounts for a given output amount and token path"""
        pass
    
    
    @abstractmethod
    async def execute_swap(
        token_in: str,
        token_out: str,
        amount_in: int,
        to_address: str,
        min_amount_out: int = 0,
        fee: int = 3000,  # default 0.3%
        path: list = None,
    ) -> Dict[str, Any]:
        """Execute a swap transaction"""
        pass
    
    @abstractmethod
    # async def get_liquidity_info(self, token0: str, token1: str) -> Dict[str, Any]:
    #     """Get comprehensive liquidity information for a token pair"""
    #     pass
    
    @abstractmethod
    async def get_price_impact(self, amount_in: Decimal, token_in: str, token_out: str) -> Decimal:
        """Price impact for PancakeSwap V2"""
        pass

    @abstractmethod
    async def get_token_decimals(self, token_address: str) -> int:
        """Get token decimals"""
        pass
    
    @abstractmethod
    async def build_swap_tx(
        self,
        token_in: str,
        token_out: str,
        amount_in: Decimal,
        to_address: str,
        min_amount_out: Decimal = Decimal(0),
        **kwargs
    ) -> Dict[str, Any]:
        """Build swap transaction dict."""
        pass

    @abstractmethod
    async def _estimate_swap_gas_cost(self) -> Decimal:
        """Estimate gas cost for a swap in USD"""
        pass

    def get_protocol_info(self) -> Dict[str, Any]:
        """Get protocol information"""
        return {
            "name": self.protocol_name,
            "router_address": self.router_address,
            "factory_address": self.factory_address,
            "fee_rate": float(self.fee_rate)
        }


class UnifiedV3AdapterInterface(ABC):
    """Standard interface for all V3 protocol adapters (Uniswap V3, PancakeSwap V3)"""
    
    @abstractmethod
    def __init__(self, engine, config):
        """Initialize adapter with engine and config"""
        self.protocol_version = 'v3'
    
    @abstractmethod
    async def get_pool_address(self, token0: str, token1: str, fee: int) -> Optional[str]:
        """Get pool address for two tokens and fee tier"""
        pass
    
    @abstractmethod
    async def get_reserves(self, token0: str, token1: str) -> Tuple[Decimal, Decimal]:
        """Get liquidity for a token pair (V3 returns total liquidity across fee tiers)"""
        pass
    
    @abstractmethod
    async def get_quote(self, amount_in: Decimal, token_in: str, token_out: str) -> SwapQuote:
        """Get quote for a swap (automatically selects best fee tier)"""
        pass
    
    @abstractmethod
    async def execute_swap(
        token_in: str,
        token_out: str,
        amount_in: int,
        to_address: str,
        min_amount_out: int = 0,
        fee: int = 3000,  # default 0.3%
        path: list = None,
    ) -> Dict[str, Any]:
        """
        Execute a swap transaction (auto-selects best pool/fee tier).
        Should:
        1. Find best pool via get_best_pool() or get_quote()
        2. Build transaction using build_swap_tx()
        3. Send tx through engine/web3 and return tx receipt
        """
        pass
    
    @abstractmethod
    async def get_liquidity_info(self, token0: str, token1: str) -> Dict[str, Any]:
        """Get comprehensive liquidity information across all fee tiers"""
        pass
    
    @abstractmethod
    async def get_best_pool(self, token_a: str, token_b: str) -> Optional[Tuple[str, int, Decimal]]:
        """Find the pool with best liquidity for a token pair"""
        pass
    
    @abstractmethod
    async def get_multiple_prices(self, token_pairs: List[Tuple[str, str]]) -> Dict[str, Decimal]:
        """Get prices for multiple token pairs efficiently"""
        pass
    
    @abstractmethod
    async def get_token_price(self, token_a: str, token_b: str, fee: Optional[int] = None) -> Optional[Decimal]:
        """Get price of token_a in terms of token_b"""
        pass
    
    @abstractmethod
    async def sqrt_price_to_price(self, sqrt_price_x96: int, decimals_token0: int = 18, decimals_token1: int = 18) -> Decimal:
        """Convert sqrt price X96 to human readable price"""
        pass
    
    @abstractmethod
    async def _get_pool_slot0(self, pool_address: str) -> Optional[Tuple[int, int]]:
        """Get slot0 data (sqrt price and tick) from pool"""
        pass
    
    @abstractmethod
    async def _get_pool_liquidity(self, pool_address: str) -> Decimal:
        """Get total liquidity from a V3 pool"""
        pass
    
    @abstractmethod
    async def get_token_decimals(self, token_address: str) -> int:
        """Get token decimals"""
        pass

    @abstractmethod
    async def _estimate_swap_gas_cost(self) -> Decimal:
        """Estimate gas cost for a swap in USD"""
        pass
    
    @abstractmethod
    async def build_swap_tx(
        self,
        token_in: str,
        token_out: str,
        amount_in: Decimal,
        to_address: str,
        min_amount_out: Decimal = Decimal(0),
        **kwargs
    ) -> Dict[str, Any]:
        """Build swap transaction dict."""
        pass

    @abstractmethod
    async def get_price_impact(self, amount_in: Decimal, token_in: str, token_out: str, fee: int) -> Decimal:
        """Price impact for PancakeSwap V3"""
        pass

    def get_protocol_info(self) -> Dict[str, Any]:
        """Get protocol information"""
        return {
            "name": self.protocol_name,
            "router_address": self.router_address,
            "factory_address": self.factory_address,
            "fee_rate": float(self.fee_rate)
        }

# Standard fee tiers for V3 protocols
STANDARD_V3_FEE_TIERS = [500, 3000, 10000]  # 0.05%, 0.3%, 1.0%

# Standard V2 fee rate
STANDARD_V2_FEE_RATE = Decimal("0.003")  # 0.3%
