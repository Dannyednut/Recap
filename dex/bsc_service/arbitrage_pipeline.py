import asyncio
import logging
from typing import Dict, List, Any, Optional, Callable
from decimal import Decimal
import time
import json

# Import shared models
import sys
import os
sys.path.append(os.path.join(os.path.dirname(__file__), '..', 'shared'))
from dex.shared.models.arbitrage_models import ArbitrageOpportunity, ExecutionResult

# Import local modules
from .config import BSCConfig
from .engine import BSCEngine
from dex.shared.strategies.cross_arbitrage import CrossArbitrageEngine
from dex.shared.strategies.triangular_arbitrage import TriangularArbitrageEngine
from dex.shared.strategies.mempool_monitor import MempoolMonitor
from dex.shared.executors.contract_executor import ContractExecutor
from dex.shared.protocols.protocol_manager import ProtocolManager
from dex.shared.token_discovery import EVMTokenDiscoveryService
from dex.shared.telegram_notifier import DEXTelegramNotifier


logger = logging.getLogger(__name__)

class BSCArbitragePipeline:
    """Unified execution pipeline for all BSC arbitrage strategies"""
    
    def __init__(
        self,
        engine: BSCEngine,
        config: BSCConfig,
        protocol_manager: ProtocolManager,
        contract_executor: ContractExecutor,
        token_discovery: EVMTokenDiscoveryService,
        cross_arbitrage: CrossArbitrageEngine,
        triangular_arbitrage: TriangularArbitrageEngine,
        mempool_monitor: MempoolMonitor,
    ):
        
        self.config = config
        self.engine = engine
        self.contract_executor = contract_executor
        self.token_discovery = token_discovery
        self.cross_arbitrage = cross_arbitrage
        self.triangular_arbitrage = triangular_arbitrage
        self.mempool_monitor = mempool_monitor

        self.telegram_notifier: DEXTelegramNotifier = None
        
        # Execution settings
        self.min_profit_threshold = Decimal(str(config.MIN_PROFIT_THRESHOLD))
        self.max_trade_size = Decimal(str(config.MAX_TRADE_SIZE_ETH))
        
        # Opportunity queues
        self.cross_opportunities = asyncio.Queue()
        self.triangular_opportunities = asyncio.Queue()
        self.mempool_opportunities = asyncio.Queue()
        
        # Execution stats
        self.execution_stats = {
            "cross": {"attempts": 0, "successes": 0, "failures": 0, "profit": Decimal("0")},
            "triangular": {"attempts": 0, "successes": 0, "failures": 0, "profit": Decimal("0")},
            "mempool": {"attempts": 0, "successes": 0, "failures": 0, "profit": Decimal("0")}
        }
        
        # Callbacks
        self.opportunity_callbacks = []
        self.execution_callbacks = []
        
        # Telegram notifier for trade results
        self.telegram_notifier = None
        
    def set_telegram_notifier(self, notifier):
        """Set the Telegram notifier for trade results"""
        self.telegram_notifier = notifier
        
    async def initialize(self):
        """Initialize the arbitrage pipeline"""
        logger.info("Initializing arbitrage pipeline...")
        
        # Register opportunity handlers

        self.mempool_monitor.add_opportunity_callback(self._handle_mempool_opportunity)
        
    async def start(self):
        """Start the arbitrage pipeline"""
        logger.info(f"Started {self.config.CHAIN_NAME} arbitrage pipeline")
        
        # Start token discovery service in background (non-blocking)
        asyncio.create_task(self.token_discovery.start())
        # Start internal monitor
        self.triangular_monitor_task = asyncio.create_task(self.triangular_arbitrage.start_scanning())
        self.cross_monitor_task = asyncio.create_task(self.cross_arbitrage.pipeline_price_monitoring())

        if getattr(self.config, "MEMPOOL_MONITOR_ENABLED", True):
            self.mempool_pooling_task = asyncio.create_task(self.mempool_monitor.start_polling())
            self.mempool_processor_task = asyncio.create_task(self._process_mempool_opportunities())
        else:
            self.mempool_pooling_task = None
            self.mempool_processor_task = None
        
        # Start opportunity processors
        self.cross_processor_task = asyncio.create_task(self._process_cross_opportunities())
        self.triangular_processor_task = asyncio.create_task(self._process_triangular_opportunities())
        
        # Start opportunity scanners
        self.cross_scanner_task = asyncio.create_task(self._scan_cross_opportunities())
        self.triangular_scanner_task = asyncio.create_task(self._scan_triangular_opportunities())
        
        # Store tasks for later management
        self.running_tasks = [
            self.cross_monitor_task,
            self.triangular_monitor_task, 
            self.cross_processor_task, 
            self.triangular_processor_task,
            self.cross_scanner_task, 
            self.triangular_scanner_task
        ]

        if self.mempool_processor_task and self.mempool_pooling_task:
            self.running_tasks.extend([self.mempool_processor_task, self.mempool_pooling_task])
        
        # Don't await - let tasks run in background
        logger.info(f"[SUCCESS] {self.config.CHAIN_NAME} arbitrage pipeline started with {len(self.running_tasks)} background tasks")

    async def stop(self):
        """Stop all running tasks and cleanup"""
        logger.info(f"Stopping {self.config.CHAIN_NAME} arbitrage pipeline...")
        
        # Stop mempool monitoring
        if hasattr(self, 'mempool_monitor'):
            self.mempool_monitor.is_monitoring = False
            
        # Cancel all running tasks
        if hasattr(self, 'running_tasks'):
            for task in self.running_tasks:
                if task and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    except Exception as e:
                        logger.warning(f"Error stopping task: {e}")
                        
        # Stop token discovery
        if hasattr(self, 'token_discovery'):
            try:
                await self.token_discovery.stop()
            except Exception as e:
                logger.warning(f"Error stopping token discovery: {e}")
                
        logger.info(f"{self.config.CHAIN_NAME} arbitrage pipeline stopped")
    
    def add_opportunity_callback(self, callback: Callable):
        """Add callback for when opportunities are found"""
        self.opportunity_callbacks.append(callback)
        
    def add_execution_callback(self, callback: Callable):
        """Add callback for when executions complete"""
        self.execution_callbacks.append(callback)
    
    async def _scan_cross_opportunities(self):
        """Continuously scan for cross-exchange arbitrage opportunities"""
        while True:
            try:
                # Scan for opportunities
                opportunities = await self.cross_arbitrage.scan_opportunities()
                
                # Filter and queue profitable opportunities
                for opportunity in opportunities:
                    profit = await self.cross_arbitrage.calculate_profit(opportunity)
                    
                    if profit > self.min_profit_threshold:
                        opportunity.estimated_profit = float(profit)
                        await self.cross_opportunities.put(opportunity)
                        
                        # Notify callbacks
                        for callback in self.opportunity_callbacks:
                            await callback(opportunity)
                
                # Sleep before next scan
                await asyncio.sleep(1)  # 1 second between scans
                
            except Exception as e:
                logger.error(f"Error scanning cross opportunities: {e}")
                await asyncio.sleep(5)  # Wait before retry
    
    async def _scan_triangular_opportunities(self):
        """Continuously scan for triangular arbitrage opportunities"""
        while True:
            try:
                # Scan for opportunities
                opportunities = await self.triangular_arbitrage.scan_opportunities()
                
                # Filter and queue profitable opportunities
                for opportunity in opportunities:
                    profit = await self.triangular_arbitrage.calculate_profit(opportunity)
                    
                    if profit > self.min_profit_threshold:
                        opportunity.estimated_profit = float(profit)
                        await self.triangular_opportunities.put(opportunity)
                        
                        # Notify callbacks
                        for callback in self.opportunity_callbacks:
                            await callback(opportunity)
                
                # Sleep before next scan
                await asyncio.sleep(1)  # 1 second between scans
                
            except Exception as e:
                logger.error(f"Error scanning triangular opportunities: {e}")
                await asyncio.sleep(5)  # Wait before retry
    
    async def _handle_mempool_opportunity(self, opportunity: ArbitrageOpportunity):
        """Handle mempool opportunity from monitor"""
        try:
            # Queue the opportunity
            await self.mempool_opportunities.put(opportunity)
            
            # Notify callbacks
            for callback in self.opportunity_callbacks:
                await callback(opportunity)
                
        except Exception as e:
            logger.error(f"Error handling mempool opportunity: {e}")
    
    async def _process_cross_opportunities(self):
        """Process cross-exchange arbitrage opportunities"""
        while True:
            try:
                # Get opportunity from queue
                opportunity = await self.cross_opportunities.get()
                
                if not opportunity:
                    continue

                # Check if opportunity is still valid
                profit = await self.cross_arbitrage.calculate_profit(opportunity)
                if profit < self.min_profit_threshold:
                    logger.info(f"Cross opportunity {opportunity.opportunity_id} no longer profitable")
                    continue
                
                # Execute the opportunity
                self.execution_stats["cross"]["attempts"] += 1
                
                # Use standardized execution mode methods
                result = await self.execute_opportunity(opportunity)
                
                # Update stats
                if result.success:
                    self.execution_stats["cross"]["successes"] += 1
                    self.execution_stats["cross"]["profit"] += Decimal(str(result["profit_realized"]))
                else:
                    self.execution_stats["cross"]["failures"] += 1
                
                # Notify callbacks
                for callback in self.execution_callbacks:
                    await callback(opportunity, result)
                
                # Send Telegram notification for completed trade
                if self.telegram_notifier:
                    # execution_result = await self._convert_to_execution_result(opportunity, result)
                    await self.telegram_notifier.send_trade_result(opportunity, result)
                    
            except Exception as e:
                logger.error(f"Error processing cross opportunity: {e}")
                await asyncio.sleep(1)  # Wait before next opportunity
    
    async def _process_triangular_opportunities(self):
        """Process triangular arbitrage opportunities"""
        while True:
            try:
                # Get opportunity from queue
                opportunity = await self.triangular_opportunities.get()
                
                if not opportunity:
                    continue

                # Check if opportunity is still valid
                profit = await self.triangular_arbitrage.calculate_profit(opportunity)
                if profit < self.min_profit_threshold:
                    logger.info(f"Triangular opportunity {opportunity.opportunity_id} no longer profitable")
                    continue
                
                # Execute the opportunity
                self.execution_stats["triangular"]["attempts"] += 1
                
                # Use standardized execution mode methods
                result = await self.execute_opportunity(opportunity)
                
                # Update stats
                if result.success:
                    self.execution_stats["triangular"]["successes"] += 1
                    self.execution_stats["triangular"]["profit"] += Decimal(str(result["profit_realized"]))
                else:
                    self.execution_stats["triangular"]["failures"] += 1
                
                # Notify callbacks
                for callback in self.execution_callbacks:
                    await callback(opportunity, result)
                
                # Send Telegram notification for completed trade
                if self.telegram_notifier:
                    # execution_result = await self._convert_to_execution_result(opportunity, result)
                    await self.telegram_notifier.send_trade_result(opportunity, result)
                    
            except Exception as e:
                logger.error(f"Error processing triangular opportunity: {e}")
                await asyncio.sleep(1)  # Wait before next opportunity
    
    async def _process_mempool_opportunities(self):
        """Process mempool arbitrage opportunities"""
        while True:
            try:
                # Get opportunity from queue
                opportunity = await self.mempool_opportunities.get()
                
                if not opportunity:
                    continue
                # Execute the opportunity (mempool opportunities need immediate execution)
                self.execution_stats["mempool"]["attempts"] += 1
                result = await self.execute_opportunity(opportunity)
                
                # Update stats
                if result.success:
                    self.execution_stats["mempool"]["successes"] += 1
                    self.execution_stats["mempool"]["profit"] += Decimal(str(result["profit_realized"]))
                else:
                    self.execution_stats["mempool"]["failures"] += 1
                
                # Notify callbacks
                for callback in self.execution_callbacks:
                    await callback(opportunity, result)
                
                # Send Telegram notification for completed trade
                if self.telegram_notifier:
                    # execution_result = await self._convert_to_execution_result(opportunity, result)
                    await self.telegram_notifier.send_trade_result(opportunity, result)
                    
            except Exception as e:
                logger.error(f"Error processing mempool opportunity: {e}")
                await asyncio.sleep(0.1)  # Minimal wait for mempool opportunities
    
    async def execute_opportunity(self, opportunity: ArbitrageOpportunity) -> ExecutionResult:
        """Execute an arbitrage opportunity with standardized execution mode logic"""
        
        try:
            logger.info(f"Executing BSC opportunity {opportunity.opportunity_id} of type {opportunity.strategy_type}")
            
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
            
            return result
    
    def _normalize_execution_result_dict(self, exec_res: ExecutionResult) -> Dict[str, Any]:
        """Normalize an ExecutionResult into the dict schema used by pipeline internals."""
        try:
            if not exec_res:
                return {"status": "failed", "error": "No result"}
                
            status = "success" if getattr(exec_res, 'success', False) else "failed"
            tx_hashes = getattr(exec_res, 'transaction_hashes', None)
            tx_hash = tx_hashes[0] if isinstance(tx_hashes, list) and tx_hashes else getattr(exec_res, 'transaction_hash', None)
            profit_usd = getattr(exec_res, 'profit_usd', 0)
            gas_cost_usd = getattr(exec_res, 'gas_cost_usd', 0)
            error = getattr(exec_res, 'error', None) or getattr(exec_res, 'error_message', None)
            return {
                "status": status,
                "tx_hash": tx_hash,
                "profit_realized": Decimal(str(profit_usd / 2500)) if profit_usd else Decimal("0"),  # Convert USD to ETH
                "gas_used": 0,  # not always available
                "error": error
            }
        except Exception as e:
            logger.error(f"Error normalizing ExecutionResult: {e}")
            return {"status": "failed", "error": str(e)}
    

    def get_stats(self) -> Dict[str, Any]:
        """Get execution statistics"""
        return {
            "cross": {
                "attempts": self.execution_stats["cross"]["attempts"],
                "successes": self.execution_stats["cross"]["successes"],
                "failures": self.execution_stats["cross"]["failures"],
                "profit": float(self.execution_stats["cross"]["profit"])
            },
            "triangular": {
                "attempts": self.execution_stats["triangular"]["attempts"],
                "successes": self.execution_stats["triangular"]["successes"],
                "failures": self.execution_stats["triangular"]["failures"],
                "profit": float(self.execution_stats["triangular"]["profit"])
            },
            "mempool": {
                "attempts": self.execution_stats["mempool"]["attempts"],
                "successes": self.execution_stats["mempool"]["successes"],
                "failures": self.execution_stats["mempool"]["failures"],
                "profit": float(self.execution_stats["mempool"]["profit"])
            },
            "total_profit": float(self.execution_stats["cross"]["profit"] + 
                                self.execution_stats["triangular"]["profit"] + 
                                self.execution_stats["mempool"]["profit"])
        }
    
    async def execute_opportunity_by_id(self, opportunity_id: str) -> ExecutionResult:
        """Execute a specific opportunity by ID"""
        try:
            # Find opportunity in queues
            opportunity = None
            
            # Check cross opportunities
            temp_cross_opportunities = []
            while not self.cross_opportunities.empty():
                opp = await self.cross_opportunities.get()
                if opp.opportunity_id == opportunity_id:
                    opportunity = opp
                    # Put back other opportunities
                    for temp_opp in temp_cross_opportunities:
                        await self.cross_opportunities.put(temp_opp)
                    break
                temp_cross_opportunities.append(opp)
            
            # Put back opportunities if not found
            for temp_opp in temp_cross_opportunities:
                await self.cross_opportunities.put(temp_opp)
            
            if not opportunity:
                # Check triangular opportunities
                temp_triangular_opportunities = []
                while not self.triangular_opportunities.empty():
                    opp = await self.triangular_opportunities.get()
                    if opp.opportunity_id == opportunity_id:
                        opportunity = opp
                        # Put back other opportunities
                        for temp_opp in temp_triangular_opportunities:
                            await self.triangular_opportunities.put(temp_opp)
                        break
                    temp_triangular_opportunities.append(opp)
                
                # Put back opportunities if not found
                for temp_opp in temp_triangular_opportunities:
                    await self.triangular_opportunities.put(temp_opp)
            
            if not opportunity:
                # Check mempool opportunities
                temp_mempool_opportunities = []
                while not self.mempool_opportunities.empty():
                    opp = await self.mempool_opportunities.get()
                    if opp.opportunity_id == opportunity_id:
                        opportunity = opp
                        # Put back other opportunities
                        for temp_opp in temp_mempool_opportunities:
                            await self.mempool_opportunities.put(temp_opp)
                        break
                    temp_mempool_opportunities.append(opp)
                
                # Put back opportunities if not found
                for temp_opp in temp_mempool_opportunities:
                    await self.mempool_opportunities.put(temp_opp)
            
            if not opportunity:
                return ExecutionResult(
                    opportunity_id=opportunity_id,
                    success=False,
                    profit_usd=Decimal("0"),
                    gas_cost_usd=Decimal("0"),
                    execution_time=0.0,
                    error=f"Opportunity {opportunity_id} not found"
                )
            
            # Execute based on opportunity type
            if opportunity.strategy_type == "cross_exchange":
                result = await self.cross_arbitrage.execute_opportunity(opportunity)
            elif opportunity.strategy_type == "triangular":
                result = await self.triangular_arbitrage.execute_opportunity(opportunity)
            elif opportunity.strategy_type == "mempool":
                result = await self.mempool_monitor.execute_opportunity(opportunity)
            else:
                return ExecutionResult(
                    opportunity_id=opportunity_id,
                    success=False,
                    profit_usd=Decimal("0"),
                    gas_cost_usd=Decimal("0"),
                    execution_time=0.0,
                    error=f"Unknown opportunity type: {opportunity.strategy_type}"
                )
            
            # Convert dict result to ExecutionResult
            return result
            
        except Exception as e:
            logger.error(f"Error executing opportunity {opportunity_id}: {e}")
            return ExecutionResult(
                opportunity_id=opportunity_id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=0.0,
                error=str(e)
            )
    
    async def get_current_opportunities(self) -> List[ArbitrageOpportunity]:
        """Get all current opportunities from all queues"""
        opportunities = []
        
        try:
            # Get opportunities from cross queue
            temp_cross = []
            while not self.cross_opportunities.empty():
                opp = await self.cross_opportunities.get()
                opportunities.append(opp)
                temp_cross.append(opp)
            
            # Put back cross opportunities
            for opp in temp_cross:
                await self.cross_opportunities.put(opp)
            
            # Get opportunities from triangular queue
            temp_triangular = []
            while not self.triangular_opportunities.empty():
                opp = await self.triangular_opportunities.get()
                opportunities.append(opp)
                temp_triangular.append(opp)
            
            # Put back triangular opportunities
            for opp in temp_triangular:
                await self.triangular_opportunities.put(opp)
            
            # Get opportunities from mempool queue
            temp_mempool = []
            while not self.mempool_opportunities.empty():
                opp = await self.mempool_opportunities.get()
                opportunities.append(opp)
                temp_mempool.append(opp)
            
            # Put back mempool opportunities
            for opp in temp_mempool:
                await self.mempool_opportunities.put(opp)
            
            return opportunities
            
        except Exception as e:
            logger.error(f"Error getting current opportunities: {e}")
            return []
    
    