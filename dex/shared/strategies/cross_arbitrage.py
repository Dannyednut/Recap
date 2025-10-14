import asyncio
import logging
import traceback
import time
from decimal import Decimal
from typing import Dict, List, Any, Optional, Callable
from datetime import datetime
import sys
import os

# Add shared modules to path
sys.path.append(os.path.join(os.path.dirname(__file__), '..', '..'))
from dex.shared.interfaces.base_engine import BaseArbitrageStrategy
from dex.shared.models.arbitrage_models import ArbitrageOpportunity, DexPair, Token, ExecutionResult

from dex.shared.protocols.protocol_manager import ProtocolManager
from dex.shared.token_discovery import EVMTokenDiscoveryService
from dex.shared.executors.swap_orchestrator import SwapOrchestrator
from dex.shared.executors.contract_executor import ContractExecutor
from dex.shared.utils.optimality_solver import calcBorrowAmountV2, calcBorrowAmountV3

logger = logging.getLogger(__name__)

class CrossArbitrageEngine(BaseArbitrageStrategy):
    """Cross-DEX arbitrage between Uniswap V2/V3, SushiSwap, etc."""
    
    def __init__(
        self, 
        engine, 
        config, 
        protocol_manager: ProtocolManager, 
        token_discovery: EVMTokenDiscoveryService,
        contract_executor: ContractExecutor):

        self.engine = engine
        self.config = config
        self.chain = getattr(config, "CHAIN_NAME", "ethereum")

        self.token_discovery  = token_discovery
        self.pm = protocol_manager
        self.contract_executor = contract_executor
        self.swap_orchestrator: Optional[SwapOrchestrator] = None

        self.adapters: Dict[str, Any] = {}

        self.price_cache = {}  # dex_name -> {"token_pair": {"price": Decimal, "timestamp": float}}
        self.last_update = {}
        
        # Callback infrastructure for real-time notifications
        self.opportunity_callbacks: List[Callable] = []
        
        # Running state
        self.running = False
        self.is_initialized = False
        
        # Profit thresholds
        self.min_profit_threshold = Decimal("0.1")  # 0.1% minimum profit
        self.reconnect_delay = 30  # 30 seconds between price updates
        
    async def initialize(self) -> None:
        """Initialize the cross-arbitrage engine"""
        try:
            if self.is_initialized:
                return self.is_initialized

            logger.info(f"Initializing {self.chain.title()} Cross-Arbitrage Engine...")
            # Ensure protocol manager is initialized
            if not self.pm.is_initialized:
                await self.pm.initialize()

            # Populate adapters mapping
            self.adapters = self.pm.adapters
            
            # Swap orchestrator for router-level execution
            self.swap_orchestrator = SwapOrchestrator(self.engine, self.chain, self.pm)

            # Initialize price caches for real-time monitoring
            self.price_cache = {
                dex: {} for dex, _ in self.adapters.items()
            }
            
            self.is_initialized = True
            logger.info(f"{self.chain.title()} Cross-Arbitrage Engine initialized with real DEX integrations")
            return self.is_initialized
        except Exception as e:
            logger.error(f"Failed to initialize {self.chain.title()} Cross-Arbitrage Engine: {e}")
            raise
    
    async def start_monitoring(self):
        """Start continuous price monitoring like CEX system"""
        logger.info(f"[{self.chain.title()}] Starting cross-DEX price monitoring...")
        
        tasks = []
        
        # Start price monitoring for each DEX
        for dex_name, adapter in self.adapters.items():
            tasks.append(asyncio.create_task(self._monitor_prices(dex_name, adapter)))
        
        # Start opportunity detection loop
        tasks.append(asyncio.create_task(self._continuous_opportunity_detection()))
        
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    
    async def scan_opportunities(self) -> List[ArbitrageOpportunity]:
        """Scan for cross-DEX arbitrage opportunities (used by pipeline)"""
        opportunities = []
        monitoring_pairs = [(p.token_a.address, p.token_b.address) for p in self.token_discovery.get_active_pairs()]
        try:
            # Analyze current cached prices for opportunities
            for token_a, token_b in monitoring_pairs:
                opportunity = await self._analyze_pair_opportunities(token_a, token_b)
                if opportunity:
                    now_ts = time.time()
                    opp_ts = opportunity.detected_at.timestamp() if hasattr(opportunity.detected_at, 'timestamp') else now_ts
                    
                    if now_ts - opp_ts < 30:  # Only fresh opportunities
                        logger.info(f"Cross-DEX Opportunity: {token_a[:8]}.../{token_b[:8]}... | Profit: {opportunity.profit_percentage:.3f}%")
                    
                    opportunities.append(opportunity)
                    
        except Exception as e:
            logger.error(f"Error scanning cross-arbitrage opportunities: {e}")
        
        return opportunities
    
    async def pipeline_price_monitoring(self):
        """Scan for cross-DEX arbitrage opportunities (used by pipeline)"""
        tasks = []
        self.running = True
        # Start price monitoring for each DEX
        for dex_name, adapter in self.adapters.items():
            tasks.append(asyncio.create_task(self._monitor_prices(dex_name, adapter)))
        
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _monitor_prices(self, dex_name, adapter):
        """Monitor prices continuously"""
        while self.running:
            try:
                pairs = self.token_discovery.get_active_pairs(dex_name)
                if not pairs:
                    logger.warning(f"No pairs found for {adapter.dex_name}")
                    await asyncio.sleep(self.reconnect_delay)
                    continue
                logger.info(f"Monitoring {len(pairs)} pairs for {adapter.dex_name}")
                monitoring_pairs = [(p.token_a.address, p.token_b.address) for p in pairs]
                prices = await adapter.get_multiple_prices(monitoring_pairs)
                
                for pair_key, price in prices.items():
                    self.price_cache[dex_name][pair_key] = {
                        "price": price,
                        "timestamp": time.time()
                    }
                    
                logger.info(f"Updated {len(prices)} {adapter.protocol_name} prices")
                await asyncio.sleep(self.reconnect_delay)
            except Exception as e:
                logger.error(f"Error monitoring {adapter.protocol_name} prices: {e}")
                await asyncio.sleep(self.reconnect_delay)
    
    async def _continuous_opportunity_detection(self):
        """Continuously analyze cached prices for arbitrage opportunities with real-time callbacks"""
        while self.running:
            try:
                for token_a, token_b in self.monitoring_pairs:
                    opportunity = await self._analyze_pair_opportunities(token_a, token_b)
                    if opportunity:
                        # Apply same filtering as CEX system
                        now_ts = time.time()
                        opp_ts = opportunity.detected_at.timestamp() if hasattr(opportunity.detected_at, 'timestamp') else now_ts
                        
                        if now_ts - opp_ts < 30:  # Only fresh opportunities
                            logger.info(f"Cross-DEX Opportunity: {token_a[:8]}.../{token_b[:8]}... | Profit: {opportunity.profit_percentage:.3f}%")
                            
                            # REAL-TIME CALLBACK NOTIFICATION (immediate)
                            await self._notify_opportunity_callbacks(opportunity)
                            
                            # Save opportunity to engine (same as CEX)
                            await self.engine.save_opportunity(opportunity, 'ArbitrageOpportunity')
                
                await asyncio.sleep(2)  # Same frequency as CEX system
                
            except Exception as e:
                logger.error(f"Error in continuous DEX opportunity detection: {e}")
                logger.error(traceback.format_exc())
                await asyncio.sleep(10)
    
    async def calculate_profit(self, opportunity: ArbitrageOpportunity) -> Decimal:
        """Calculate potential profit including gas costs"""
        return opportunity.net_profit_usd
    
    async def _analyze_pair_opportunities(self, token_a: str, token_b: str) -> Optional[ArbitrageOpportunity]:
        """Analyze price differences for a token pair across DEXs"""
        try:
            pair_key = f"{token_a}/{token_b}"
            current_time = time.time()
            dex_prices = {}
            
            # Collect prices from all DEXs
            for dex_name, dex_cache in self.price_cache.items():
                if pair_key in dex_cache:
                    price_data = dex_cache[pair_key]
                    
                    # Skip stale prices (older than 2 minutes)
                    if current_time - price_data["timestamp"] < 120:
                        dex_prices[dex_name] = price_data["price"]
            
            if len(dex_prices) < 2:
                return None
            
            # Find best buy and sell prices
            min_price_dex = min(dex_prices.keys(), key=lambda x: dex_prices[x])
            max_price_dex = max(dex_prices.keys(), key=lambda x: dex_prices[x])
            
            min_price = dex_prices[min_price_dex]
            max_price = dex_prices[max_price_dex]
            logger.info(f"Cross-DEX:{token_a[:8]}.../{token_b[:8]}... | Min Price: {min_price:.6f} | Max Price: {max_price:.6f}")
            
            # Calculate profit percentage
            if min_price <= 0:
                return None
            
            profit_pct = ((max_price - min_price) / min_price) * 100
            logger.info(f"Cross-DEX Opportunity: {token_a[:8]}.../{token_b[:8]}... | Profit: {profit_pct:.3f}%")
            # Create opportunity if profitable
            if profit_pct > self.min_profit_threshold:
                dex = self.adapters[min_price_dex]
                tx_data = await dex.build_swap_tx(token_a, token_b, Decimal(str(self.config.MAX_TRADE_SIZE_ETH)), self.engine.wallet_address)
                if not tx_data:
                    # Estimate profit in USD
                    gas_cost = await self._estimate_arbitrage_gas_cost()
                else:
                    eth_price = await self._get_eth_price_usd()
                    gas = await self.engine.estimate_gas(tx_data)
                    gas_cost = gas/1e18 * eth_price
                trade_size_usd = Decimal(str(self.config.MAX_TRADE_SIZE_ETH)) * min_price
                gross_profit_usd = trade_size_usd * (profit_pct / 100)
                net_profit_usd = gross_profit_usd - gas_cost
                
                # Create tokens (simplified)
                token_a_obj = Token(address=token_a, symbol="TokenA", decimals=18, name="Token A")
                token_b_obj = Token(address=token_b, symbol="TokenB", decimals=18, name="Token B")
                
                # Create DexPair objects
                buy_pair = DexPair(
                    address="",  # Pool address would be fetched from adapter
                    token_a=token_a_obj,
                    token_b=token_b_obj,
                    dex_name=min_price_dex,
                    protocol_version="v2" if "v2" in min_price_dex else "v3"
                )
                
                sell_pair = DexPair(
                    address="",
                    token_a=token_a_obj,
                    token_b=token_b_obj,
                    dex_name=max_price_dex,
                    protocol_version="v2" if "v2" in max_price_dex else "v3"
                )
                
                opportunity = ArbitrageOpportunity(
                    opportunity_id=f"cross_{token_a[:8]}_{token_b[:8]}_{int(current_time)}",
                    strategy_type="cross",
                    chain=self.chain,
                    profit_percentage=profit_pct,
                    profit_amount_usd=gross_profit_usd,
                    gas_cost_usd=gas_cost,
                    net_profit_usd=net_profit_usd,
                    detected_at=datetime.now(),
                    buy_pair=buy_pair,
                    sell_pair=sell_pair,
                    buy_price=min_price,
                    sell_price=max_price,
                    tokens_path=[token_a, token_b, token_a],
                    trading_path=[min_price_dex, max_price_dex],
                    
                )
                
                return opportunity
            
            return None
            
        except Exception as e:
            logger.error(f"Error analyzing pair opportunities: {e}")
            return None
    
    async def _estimate_arbitrage_gas_cost(self) -> Decimal:
        """Estimate gas cost for arbitrage transaction"""
        try:
            # Get current gas price
            gas_info = await self.engine.get_gas_price()
            
            if gas_info["type"] == "eip1559":
                gas_price = gas_info["maxFeePerGas"]
            else:
                gas_price = gas_info["gasPrice"]
            
            # Estimate gas usage for cross-DEX arbitrage
            estimated_gas = 300000  # Conservative estimate for DEX arbitrage
            
            # Calculate cost in ETH
            gas_cost_wei = gas_price * estimated_gas
            gas_cost_eth = Decimal(gas_cost_wei) / Decimal(10**18)
            
            # Convert to USD (simplified - using ETH price from monitoring pairs)
            eth_price_usd = await self._get_eth_price_usd()
            gas_cost_usd = gas_cost_eth * eth_price_usd
            
            return gas_cost_usd
            
        except Exception as e:
            logger.error(f"Error estimating gas cost: {e}")
            return Decimal("50")  # Fallback to $50 gas cost
    
    async def _get_eth_price_usd(self) -> Decimal:
        """Get real ETH price in USD from DEX contracts"""
        try:
            weth_address = "0xfFf9976782d46CC05630D1f6eBAb18b2324d6B14"
            usdc_address = "0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984"
            
            # Try to get price from Uniswap V3 first (usually most accurate)
            eth_price = await self.adapters.get("uniswap_v3").get_token_price(weth_address, usdc_address)
            if eth_price and eth_price > 0:
                return eth_price
            
            # Fallback to Uniswap V2
            eth_price = await self.adapters.get("uniswap_v2").get_token_price(weth_address, usdc_address)
            if eth_price and eth_price > 0:
                return eth_price
            
            # Look in cached prices as final fallback
            for dex_cache in self.price_cache.values():
                for pair_key, price_data in dex_cache.items():
                    if "USDT" in pair_key or "USDC" in pair_key:
                        return price_data["price"]
            
            # Default fallback price
            return Decimal("3200.00")
            
        except Exception as e:
            logger.error(f"Error getting ETH price: {e}")
            return Decimal("3200.00")
    
    async def stop(self):
        """Stop price monitoring"""
        logger.info("Stopping cross-DEX price monitoring")
        self.running = False
    
    def add_opportunity_callback(self, callback: Callable):
        """Add callback for real-time opportunity notifications"""
        self.opportunity_callbacks.append(callback)
        logger.info(f"Added opportunity callback to cross arbitrage strategy")
    
    async def _notify_opportunity_callbacks(self, opportunity: ArbitrageOpportunity):
        """Notify all registered callbacks immediately when opportunity is found"""
        if self.opportunity_callbacks:
            for callback in self.opportunity_callbacks:
                try:
                    await callback(opportunity)
                except Exception as e:
                    logger.error(f"Error in cross arbitrage opportunity callback: {e}")
    
    async def execute_opportunity(self, opportunity: ArbitrageOpportunity, mode: str, amount_in: Decimal=None) -> ExecutionResult:
        """Execute cross arbitrage with specified execution mode (standardized method)"""
        try:
            if mode == 'contract_executor' and hasattr(self, 'contract_executor') and self.contract_executor:
                tokens = [token.address for token in opportunity.tokens_path]
                pools = [pool.address for pool in opportunity.tokens_path]
                fees = [x.fee_tier for x in opportunity.trading_path]
                borrowToken = tokens[0]
                profitToken = tokens[:-1]
                if opportunity.buy_pair.protocol_version == 'v2':
                    amountIn = await calcBorrowAmountV2(pools, borrowToken, profitToken, self.adapters.get('uniswap_v2'), 0)
                elif opportunity.buy_pair.protocol_version == 'v3':
                    amountIn = await calcBorrowAmountV3(pools, borrowToken, profitToken, self.adapters.get('uniswap_v3'), 0)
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

            elif mode == 'router_level':
                try:
                    result = await self.swap_orchestrator.execute_cross_chain_arbitrage(
                        {
                            "token_in": opportunity.tokens_path[0].address,
                            "token_out": opportunity.tokens_path[1].address,
                            "amount_in": amount_in,
                            "adapter_name": opportunity.buy_pair.dex_name
                        },
                        {
                            "token_in": opportunity.tokens_path[1].address,
                            "token_out": opportunity.tokens_path[0].address,
                            "amount_in": opportunity.amount_out,
                            "adapter_name": opportunity.sell_pair.dex_name
                        }
                    )
                    return ExecutionResult(
                        opportunity_id=opportunity.opportunity_id,
                        success=result.get("success", False),
                        profit_usd=Decimal(str(result.get("profit_realized", 0))),
                        gas_cost_usd=Decimal("0.01"),
                        execution_time=2.0,
                        transaction_hash=result.get("buy_transactions", [{}])[-1].get("hash", "")
                    )
                except Exception as orchestrator_error:
                    logger.warning(f"SwapOrchestrator failed: {orchestrator_error}, falling back to adapters")

            else:  # === Direct adapter execution ===
                buy_adapter = self.adapters.get(opportunity.buy_pair.dex_name)
                sell_adapter = self.adapters.get(opportunity.sell_pair.dex_name)

                if not buy_adapter or not sell_adapter:
                    raise Exception("Missing adapter for one of the DEXs")

                # Ensure approval for buy leg
                await self.engine.approve_spender(
                    token=opportunity.buy_pair.token_a.address,
                    owner=self.engine.wallet_address,
                    spender=buy_adapter.router_address,
                    amount=int(amount_in)
                )

                # Execute buy swap
                buy_tx = await buy_adapter.execute_swap(
                    token_in=opportunity.buy_pair.token_a.address,
                    token_out=opportunity.buy_pair.token_b.address,
                    amount_in=amount_in,
                    to_address=self.engine.wallet_address
                )

                # Execute sell swap
                sell_tx = await sell_adapter.execute_swap(
                    token_in=opportunity.sell_pair.token_a.address,
                    token_out=opportunity.sell_pair.token_b.address,
                    amount_in=opportunity.amount_out,
                    to_address=self.engine.wallet_address
                )

                return ExecutionResult(
                    opportunity_id=opportunity.id,
                    success=True,
                    profit_usd=opportunity.net_profit_usd,
                    gas_cost_usd=await self._estimate_arbitrage_gas_cost(),
                    execution_time=3.0,
                    transaction_hash=sell_tx.get("hash", "")
                )

        except Exception as e:
            logger.error(f"Error in {self.chain.title()} cross arbitrage execution: {e}")
            return ExecutionResult(
                opportunity_id=opportunity.id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=0.0,
                error=str(e)
            )
    
    