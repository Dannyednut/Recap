import asyncio
import logging
from typing import Dict, List, Any, Optional, Tuple
from decimal import Decimal
import time

# Shared models
from dex.shared.models.arbitrage_models import SwapQuote
from dex.shared.protocols.uniswap_v2_adapter import UniswapV2Adapter
from dex.shared.protocols.uniswap_v3_adapter import UniswapV3Adapter
from dex.shared.protocols.curve_adapter import CurveAdapter

logger = logging.getLogger(__name__)

class ProtocolManager:
    """
    Multi-chain protocol manager for DEX adapters.
    Handles initialization, routing, quotes, liquidity, and arbitrage opportunities.
    """
    CONFIG = {
        "ethereum": {
            "dexes": {
                "uniswap_v2": {"type": "uniswap_v2"},
                "uniswap_v3": {"type": "uniswap_v3"},
                "sushiswap_v2": {"type": "uniswap_v2"},
                # "curve": {"type": "curve"}
                # optional: add balancer, dodo later
            },
            "protocol_priorities": {
                "uniswap_v2": 1,
                "uniswap_v3": 2,
                "sushiswap_v2": 3,
                # "curve": 4
            }
        },
        "bsc": {
            "dexes": {
                "pancakeswap_v2": {"type": "uniswap_v2"},
                "pancakeswap_v3": {"type": "uniswap_v3"},
                # "biswap": {"type": "uniswap_v2"},
                # "curve": {"type": "curve"}
            },
            "protocol_priorities": {
                "pancakeswap_v2": 1,
                "pancakeswap_v3": 2,
                # "biswap": 3,
                # "curve": 4
            }
        },
        "polygon": {
            "dexes": {
                "quickswap_v2": {"type": "uniswap_v2"},
                # "quickswap_v3": {"type": "uniswap_v3"},
                "sushiswap_v2": {"type": "uniswap_v2"},
                # "curve": {"type": "curve"}
            },
            "protocol_priorities": {
                "quickswap_v2": 1,
                "quickswap_v3": 2,
                "sushiswap_v2": 3,
                # "curve": 4
            }
        }
    }

    ADAPTER_TYPES = {
        "uniswap_v2": UniswapV2Adapter,
        "uniswap_v3": UniswapV3Adapter,
        "curve": CurveAdapter
    }

    def __init__(self, engine, chain: str, adapter_config: Dict[str, Any] = None):
        self.engine = engine
        self.chain = chain
        self.config = adapter_config or self.CONFIG.get(chain)

        # Dynamically load adapters based on config
        self.adapters: Dict[str, Any] = {}
        for dex_name, dex_cfg in self.config.get("dexes", {}).items():
            adapter_type = dex_cfg["type"]
            adapter_class = self.ADAPTER_TYPES.get(adapter_type)
            if not adapter_class:
                logger.warning(f"Unsupported adapter type '{adapter_type}' for {dex_name}")
                continue
            self.adapters[dex_name] = adapter_class(engine, chain, dex_name)

        # Protocol priorities (used in best-quote selection)
        self.protocol_priorities = self.config.get("protocol_priorities", {})

        # Health tracking
        self.adapter_health: Dict[str, Dict[str, Any]] = {
            dex: {"failures": 0, "last_checked": None, "status": "unknown"}
            for dex in self.adapters
        }

        self.is_initialized = False

    async def initialize(self) -> bool:
        """Initialize all adapters and their ABIs."""
        try:
            logger.info(f"Initializing Protocol Manager for {self.chain}...")
            init_tasks = [adapter.initialize() for adapter in self.adapters.values()]
            await asyncio.gather(*init_tasks, return_exceptions=True)

            self.is_initialized = True
            logger.info(f"{self.chain} Protocol Manager initialized with {len(self.adapters)} adapters")
            return True
        except Exception as e:
            logger.error(f"Initialization failed: {e}")
            return False

    async def get_all_quotes(self, amount_in: Decimal, token_in: str, token_out: str) -> List[SwapQuote]:
        """Get quotes concurrently from all adapters."""
        tasks = {
            name: asyncio.create_task(adapter.get_quote(amount_in, token_in, token_out))
            for name, adapter in self.adapters.items()
        }

        quotes: List[SwapQuote] = []
        for name, task in tasks.items():
            try:
                quote = await task
                if quote and quote.amount_out > 0:
                    quotes.append(quote)
                    self.adapter_health[name].update({
                        "status": "active",
                        "last_checked": time.time(),
                        "failures": 0
                    })
            except Exception as e:
                logger.warning(f"{name} failed to provide quote: {e}")
                self.adapter_health[name]["failures"] += 1
                self.adapter_health[name].update({
                    "status": "error",
                    "last_checked": time.time()
                })
        return sorted(quotes, key=lambda q: q.amount_out - q.gas_cost, reverse=True)

    async def get_best_quote(self, amount_in: Decimal, token_in: str, token_out: str) -> Optional[SwapQuote]:
        """Select best quote considering amount_out, gas cost, and priority weight."""
        quotes = await self.get_all_quotes(amount_in, token_in, token_out)
        if not quotes:
            return None

        def score(quote: SwapQuote):
            base = quote.amount_out - quote.gas_cost
            priority = self.protocol_priorities.get(quote.protocol, 10)
            return base / priority

        return max(quotes, key=score)

    async def execute_best_swap(self, amount_in: Decimal, min_amount_out: Decimal,
                                token_in: str, token_out: str, to_address: str) -> Dict[str, Any]:
        """Execute swap on protocol with best quote."""
        best_quote = await self.get_best_quote(amount_in, token_in, token_out)
        if not best_quote:
            return {"success": False, "error": "No viable quotes found"}

        adapter = self.adapters.get(best_quote.protocol)
        if not adapter:
            return {"success": False, "error": f"No adapter for {best_quote.protocol}"}

        return await adapter.execute_swap(token_in, token_out, int(amount_in), to_address, int(min_amount_out))

    async def find_arbitrage_opportunities(self, token_in: str, token_out: str,
                                           amount_in: Decimal) -> List[Dict[str, Any]]:
        """Cross-protocol arbitrage detection."""
        quotes = await self.get_all_quotes(amount_in, token_in, token_out)
        if len(quotes) < 2:
            return []

        opportunities = []
        for i, q1 in enumerate(quotes):
            for q2 in quotes[i + 1:]:
                profit = abs(q1.amount_out - q2.amount_out) - (q1.gas_cost + q2.gas_cost)
                if profit > 0:
                    opportunities.append({
                        "buy_protocol": q2.protocol if q1.amount_out > q2.amount_out else q1.protocol,
                        "sell_protocol": q1.protocol if q1.amount_out > q2.amount_out else q2.protocol,
                        "profit_usd": float(profit),
                        "buy_quote": q2 if q1.amount_out > q2.amount_out else q1,
                        "sell_quote": q1 if q1.amount_out > q2.amount_out else q2
                    })
        return sorted(opportunities, key=lambda x: x["profit_usd"], reverse=True)

    def get_adapter(self, dex_name):
        return self.adapters.get(dex_name)
    
    def get_protocol_status(self) -> Dict[str, Any]:
        """Returns health status for all adapters."""
        return self.adapter_health

    def get_supported_protocols(self) -> List[str]:
        return list(self.adapters.keys())

    def get_stats(self) -> Dict[str, Any]:
        return {
            "chain": self.chain,
            "total_protocols": len(self.adapters),
            "protocols": list(self.adapters.keys()),
            "is_initialized": self.is_initialized,
            "priorities": self.protocol_priorities,
            "health": self.adapter_health
        }
