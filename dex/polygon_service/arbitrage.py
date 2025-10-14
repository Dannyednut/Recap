import asyncio
import logging
from typing import Dict, List, Optional
from decimal import Decimal
from datetime import datetime

from .engine import PolygonEngine
from .config import PolygonConfig
from dex.shared.strategies.cross_arbitrage import CrossArbitrageEngine
from dex.shared.strategies.triangular_arbitrage import TriangularArbitrageEngine
from dex.shared.strategies.mempool_monitor import MempoolMonitor
from dex.shared.executors.contract_executor import ContractExecutor
from dex.shared.protocols.protocol_manager import ProtocolManager
from dex.shared.token_discovery import EVMTokenDiscoveryService


# Shared imports
import sys
import os
sys.path.append(os.path.join(os.path.dirname(__file__), '..', 'shared'))
from dex.shared.models.arbitrage_models import ArbitrageOpportunity, ExecutionResult
from dex.shared.utils.utils import decide_execution_mode
from dex.shared.telegram_notifier import DEXTelegramNotifier

logger = logging.getLogger(__name__)

class PolygonArbitrageService:
    """Main Polygon arbitrage service coordinating all arbitrage engines"""
    
    def __init__(self, config: PolygonConfig = None):
        self.config = config or PolygonConfig()
        self.chain = "polygon"
        self.chain_id = self.config.CHAIN_ID
        
        # Core engine
        self.engine = PolygonEngine(self.config)
        
        self.protocol_manager = ProtocolManager(self.engine, self.config)
        self.contract_executor = ContractExecutor(self.engine, self.config)
        
        self.token_discovery = None
        # Arbitrage engines
        self.cross_arbitrage = None
        self.triangular_arbitrage = None
        self.mempool_monitor = None
                
        #Callbacks    
        self.opportunity_callbacks = []
        self.execution_callbacks = []

        # Telegram notifier for trade results
        self.telegram_notifier: DEXTelegramNotifier = None
        
        self.min_profit_threshold = 0
        
        self.is_initialized = False
        self.last_health_check = datetime.now()
        self.is_running = False
        
    async def initialize(self) -> None:
        """Initialize all components"""
        try:
            logger.info("Initializing Polygon Arbitrage Service...")
            
            # Initialize core engine
            await self.engine.initialize()
            
            # Initialize protocol manager
            await self.protocol_manager.initialize()
            
            # Initialize token discovery service
            self.token_discovery = EVMTokenDiscoveryService(self.engine, self.config, self.protocol_manager.adapters)
            # Initialize token discovery in background (non-blocking)
            asyncio.create_task(self.token_discovery.initialize())
            await self.contract_executor.initialize()

            # Initialize arbitrage engines
            self.cross_arbitrage = CrossArbitrageEngine(self.engine, self.config, self.protocol_manager, self.token_discovery, self.contract_executor)
            self.triangular_arbitrage = TriangularArbitrageEngine(self.engine, self.config, self.protocol_manager, self.token_discovery, self.contract_executor)
            self.mempool_monitor = MempoolMonitor(self.engine, self.config, self.protocol_manager, self.contract_executor)

            await self.cross_arbitrage.initialize()
            await self.triangular_arbitrage.initialize()
            
            # Initialize mempool monitor
            if self.config.MEMPOOL_MONITOR_ENABLED:
                await self.mempool_monitor.initialize()
                # Register callback to receive mempool opportunities
                self.mempool_monitor.add_opportunity_callback(self._handle_mempool_opportunity)
                logger.info("Mempool monitor initialized with callback")
        
            self.is_initialized = True
            logger.info("Polygon Arbitrage Service initialized successfully")
            
        except Exception as e:
            logger.error(f"Failed to initialize Polygon Arbitrage Service: {e}")
            raise
    
    def set_telegram_notifier(self, notifier):
        """Set the Telegram notifier for trade results"""
        self.telegram_notifier = notifier

    def add_opportunity_callback(self, callback: Callable):
        """Add callback for when opportunities are found"""
        self.opportunity_callbacks.append(callback)
        
    def add_execution_callback(self, callback: Callable):
        """Add callback for when executions complete"""
        self.execution_callbacks.append(callback)

    async def start(self):
        """Start the arbitrage service"""
        try:
            if self.is_running:
                logger.warning("Service already running")
                return
            
            self.is_running = True
            logger.info("Starting Polygon arbitrage service...")
            
            # Start background tasks
            tasks = [
                asyncio.create_task(self.mempool_monitor.start_monitoring()),
                asyncio.create_task(self.triangular_arbitrage.start_monitoring()),
                asyncio.create_task(self.cross_arbitrage.start_price_monitoring()),
                asyncio.create_task(self.scan_opportunities()),
            ]
            
            # Wait for all tasks
            await asyncio.gather(*tasks)
            
        except Exception as e:
            logger.error(f"Error in Polygon service: {e}")
            self.is_running = False

    async def scan_opportunities(self) -> List[ArbitrageOpportunity]:
        """Scan for all types of arbitrage opportunities"""
        if not self.is_initialized:
            logger.warning("Service not initialized")
            return []
        try:
            all_opportunities = []
            
            # Get cross-exchange opportunities
            
            cross_ops, triangular_ops = asyncio.gather(
                self.get_cross_opportunities(),
                self.get_triangular_opps(),
                return_exceptions=True
            )
            all_opportunities.extend(cross_ops)
            all_opportunities.extend(triangular_ops)
            
            # Mempool opportunities are now handled via callbacks
            # No need to poll - opportunities come through _handle_mempool_opportunity callback
            
            logger.info(f"Found {len(all_opportunities)} opportunities on Ethereum")
            return all_opportunities
            
        except Exception as e:
            logger.error(f"Error scanning opportunities: {e}")
            return []

    async def get_cross_opportunities(self) -> List[ArbitrageOpportunity]:
        """Get cross-exchange opportunities"""
        if not self.is_initialized:
            logger.warning("Service not initialized")
            return []
        
        try:
            cross_ops = await self.engine.get_opportunities("cross_exchange")
            if not cross_ops:
                return cross_ops
            for ops in cross_ops:
                profit = await self.cross_arbitrage.calculate_profit(ops)
                if profit < self.min_profit_threshold:
                    continue
                
                # Notify callback
                for callback in self.opportunity_callbacks:
                    await callback(ops)
            return cross_ops
            
        except Exception as e:
            logger.error(f"Error getting cross-exchange opportunities: {e}")
            return []
    
    async def get_triangular_opps(self) -> List[ArbitrageOpportunity]:
        """Get triangular arbitrage opportunities"""
        if not self.is_initialized:
            logger.warning("Service not initialized")
            return []
        
        try:
            triangular_ops = await self.engine.get_opportunities("triangular")
            if not triangular_ops:
                return triangular_ops
            for ops in triangular_ops:
                profit = await self.triangular_arbitrage.calculate_profit(ops)
                if profit < self.min_profit_threshold:
                    continue
                
                # Notify callback
                for callback in self.opportunity_callbacks:
                    await callback(ops)
            return triangular_ops
            
        except Exception as e:
            logger.error(f"Error getting triangular arbitrage opportunities: {e}")
            return []

    async def _handle_mempool_opportunity(self, opportunity: ArbitrageOpportunity):
        """Handle mempool opportunity from monitor callback"""
        try:
            logger.info(f"Received mempool opportunity: {opportunity.opportunity_id}")
            
            # Execute the opportunity immediately (mempool opportunities are time-critical)
            result = await self.execute_opportunity(opportunity)
            
            if result.success:
                logger.info(f"Successfully executed mempool opportunity: {opportunity.opportunity_id}, profit: ${result.profit_usd}")
            else:
                logger.warning(f"Failed to execute mempool opportunity: {opportunity.opportunity_id}, error: {result.error}")
                
        except Exception as e:
            logger.error(f"Error handling Polygon mempool opportunity: {e}")
    
    async def execute_opportunity(self, opportunity: ArbitrageOpportunity) -> ExecutionResult:
        """Execute an arbitrage opportunity with standardized execution mode logic"""
        if not self.is_initialized:
            raise RuntimeError("Service not initialized")
        
        try:
            logger.info(f"Executing Polygon opportunity {opportunity.opportunity_id} of type {opportunity.strategy_type}")
            
            # Use standardized execution mode decision
            mode = decide_execution_mode(self, opportunity)
            
            if opportunity.strategy_type == "cross":
                result = await self.cross_arbitrage.execute_opportunity(opportunity, mode)
            elif opportunity.strategy_type == "triangular":
                result = await self.triangular_arbitrage.execute_opportunity(opportunity, mode)
            elif opportunity.strategy_type == "mempool_backrun":
                result = await self.mempool_monitor.execute_opportunity(opportunity)
            else:
                return ExecutionResult(
                    opportunity_id=opportunity.opportunity_id,
                    success=False,
                    profit_usd=Decimal("0"),
                    gas_cost_usd=Decimal("0"),
                    execution_time=0.0,
                    error=f"Unknown opportunity type: {opportunity.strategy_type}"
                )
            
            # Notify callbacks
            for callback in self.execution_callbacks:
                await callback(opportunity, result)

            # Send Telegram notification for completed trade
            if self.telegram_notifier and result:
                await self.telegram_notifier.send_trade_result(opportunity, result)
            
            return result
                
        except Exception as e:
            logger.error(f"Error executing opportunity {opportunity.opportunity_id}: {e}")
            result = ExecutionResult(
                opportunity_id=opportunity.opportunity_id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=0.0,
                error=str(e)
            )
            
            # Send Telegram notification for failed trade
            if self.telegram_notifier:
                await self.telegram_notifier.send_trade_result(opportunity, result)
            
            return result
    
    async def get_health_status(self) -> Dict[str, Any]:
        """Get service health status"""
        try:
            self.last_health_check = datetime.now()
            
            # Check engine health
            engine_health = await self._check_engine_health()
            
            # Check component health
            components_health = await self._check_components_health()
            
            overall_healthy = (
                engine_health["status"] == "healthy" and
                all(comp["status"] == "healthy" for comp in components_health.values())
            )
            
            return {
                "status": "healthy" if overall_healthy else "degraded",
                "timestamp": self.last_health_check.isoformat(),
                "chain": self.chain,
                "chain_id": self.chain_id,
                "engine": engine_health,
                "components": components_health,
                "initialized": self.is_initialized
            }
            
        except Exception as e:
            logger.error(f"Health check failed: {e}")
            return {
                "status": "unhealthy",
                "error": str(e),
                "timestamp": datetime.now().isoformat()
            }
    
    async def _check_engine_health(self) -> Dict[str, Any]:
        """Check core engine health"""
        try:
            if not self.engine or not self.engine.w3:
                return {"status": "unhealthy", "error": "Engine not initialized"}
            
            # Test connection
            is_connected = await self.engine.w3.is_connected()
            if not is_connected:
                return {"status": "unhealthy", "error": "Web3 connection failed"}
            
            # Test wallet
            if self.engine.wallet_address:
                balance = await self.engine.get_balance("0x0")  # Matic balance
                return {
                    "status": "healthy",
                    "wallet_address": self.engine.wallet_address,
                    "matic_balance": str(balance)
                }
            else:
                return {"status": "degraded", "warning": "No wallet configured"}
                
        except Exception as e:
            return {"status": "unhealthy", "error": str(e)}
    
    async def _check_components_health(self) -> Dict[str, Dict[str, Any]]:
        """Check arbitrage components health"""
        components = {
            "cross_arbitrage": self.cross_arbitrage,
            "triangular_arbitrage": self.triangular_arbitrage,
            "mempool_monitor": self.mempool_monitor
        }
        
        health_status = {}
        
        for name, component in components.items():
            try:
                if hasattr(component, 'get_health_status'):
                    health_status[name] = await component.get_health_status()
                else:
                    # Basic health check
                    health_status[name] = {
                        "status": "healthy" if hasattr(component, 'initialized') else "unknown",
                        "initialized": getattr(component, 'initialized', False)
                    }
            except Exception as e:
                health_status[name] = {
                    "status": "unhealthy",
                    "error": str(e)
                }
        
        return health_status
    
    async def ping(self) -> bool:
        """Simple ping for heartbeat monitoring"""
        try:
            if not self.is_initialized:
                return False
            
            # Quick Web3 connection test
            if self.engine and self.engine.w3:
                return await self.engine.w3.is_connected()
            
            return False
            
        except Exception:
            return False
    
    async def shutdown(self) -> None:
        """Graceful shutdown"""
        try:
            logger.info("Shutting down Polygon Arbitrage Service...")
            
            # Shutdown components
            if hasattr(self.mempool_monitor, 'shutdown'):
                await self.mempool_monitor.shutdown()
            
            # Close engine connections
            if self.engine:
                if hasattr(self.engine, 'shutdown'):
                    await self.engine.shutdown()
            
            self.is_initialized = False
            logger.info("Polygon Arbitrage Service shutdown complete")
            
        except Exception as e:
            logger.error(f"Error during shutdown: {e}")
    
    async def restart(self) -> None:
        """Restart the service"""
        await self.shutdown()
        await self.initialize()
        logger.info("Polygon Arbitrage Service restarted")
    
    
    
    
    
    