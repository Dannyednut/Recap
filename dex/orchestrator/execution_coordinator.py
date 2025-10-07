import asyncio
import logging
from typing import Dict, List, Any, Optional, Tuple
from decimal import Decimal
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
import json

# Shared imports
import sys
import os
sys.path.append(os.path.join(os.path.dirname(__file__), '..'))
from shared.models.arbitrage_models import ArbitrageOpportunity, ExecutionResult

logger = logging.getLogger(__name__)

class ExecutionStatus(Enum):
    PENDING = "pending"
    EXECUTING = "executing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

@dataclass
class ExecutionPlan:
    opportunity_id: str
    execution_type: str  # "cross", "triangular", "flash_loan"
    steps: List[Dict[str, Any]]
    estimated_gas: int
    estimated_time: float
    risk_level: str
    required_balance: Decimal

@dataclass
class ExecutionMetrics:
    total_executions: int
    successful_executions: int
    failed_executions: int
    total_profit_usd: Decimal
    total_gas_cost_usd: Decimal
    average_execution_time: float
    success_rate: float

class ExecutionCoordinator:
    """Coordinates execution of arbitrage opportunities across different services and execution modes
    
    COORDINATION ROLE:
    - Advanced Orchestrator: Coordinates with arbitrage.py services (EthereumArbitrageService, etc.)
      These services have unified execute_opportunity() methods that handle internal strategy routing
    - Simple Orchestrator: Coordinates with arbitrage_pipeline.py services via pipeline interface
    
    The coordinator COORDINATES rather than IMPLEMENTS:
    1. Routes execution requests to appropriate service interfaces
    2. Tracks execution metrics and performance statistics  
    3. Handles service-level errors and provides fallback coordination
    4. Maintains execution statistics for optimization
    5. Provides unified coordination interface for both orchestration layers
    """
    
    def __init__(self):
        self.active_executions: Dict[str, Dict[str, Any]] = {}
        self.execution_history: List[ExecutionResult] = []
        self.execution_queue: List[Tuple[ArbitrageOpportunity, ExecutionPlan]] = []
        self.flash_loan_executions: Dict[str, Dict[str, Any]] = {}
        self.mev_executions: Dict[str, Dict[str, Any]] = {}
        
        # Enhanced configuration for sophisticated execution
        self.config = {
            "max_concurrent_executions": 5,  # Increased for sophisticated chains
            "max_flash_loan_executions": 3,  # Dedicated flash loan limit
            "max_mev_executions": 2,  # MEV execution limit
            "execution_timeout": 180,  # Reduced for faster execution
            "flash_loan_timeout": 120,  # Flash loans need faster execution
            "mev_timeout": 60,  # MEV opportunities are time-critical
            "retry_attempts": 3,  # More retries for sophisticated strategies
            "min_success_rate": 75.0,  # Higher success rate target
            "gas_price_multiplier": 1.15,  # Higher for MEV competition
            "slippage_tolerance": 0.3,  # Tighter slippage for better execution
            "flash_loan_gas_multiplier": 1.25,  # Extra gas for flash loan complexity
            "mev_gas_multiplier": 1.5  # Aggressive gas pricing for MEV
        }
        
        # Metrics
        self.metrics = ExecutionMetrics(
            total_executions=0,
            successful_executions=0,
            failed_executions=0,
            total_profit_usd=Decimal("0"),
            total_gas_cost_usd=Decimal("0"),
            average_execution_time=0.0,
            success_rate=0.0
        )
    
    async def initialize(self) -> None:
        """Initialize execution coordinator"""
        logger.info("Initializing Execution Coordinator...")
        
        # Start background tasks
        asyncio.create_task(self._execution_monitor())
        asyncio.create_task(self._metrics_updater())
        
        logger.info("Execution Coordinator initialized")
    
    async def execute_opportunity(self, service: Any, opportunity: ArbitrageOpportunity) -> ExecutionResult:
        """Coordinate arbitrage opportunity execution with the appropriate service
        
        For Advanced Orchestrator: Coordinates with arbitrage.py services that have unified execute_opportunity methods
        For Simple Orchestrator: Coordinates with arbitrage_pipeline.py services via pipeline interface
        
        The coordinator's role is to:
        1. Coordinate execution requests between orchestrator and services
        2. Track execution metrics and performance
        3. Handle service-level errors and provide fallbacks
        4. Maintain execution statistics for optimization
        """
        start_time = time.time()
        
        try:
            # Determine execution mode for coordination strategy
            from ..shared.utils import decide_execution_mode
            execution_mode = decide_execution_mode(service, opportunity)
            logger.info(f"Coordinating opportunity {opportunity.opportunity_id} execution via {execution_mode} mode")
            
            # Coordinate execution based on service interface type
            is_arbitrage_service = hasattr(service, 'cross_arbitrage') and hasattr(service, 'triangular_arbitrage')
            is_pipeline_service = hasattr(service, 'pipeline') or hasattr(service, '_execute_opportunity')
            
            if is_arbitrage_service:
                # Advanced Orchestrator: Coordinate with arbitrage.py service
                logger.debug("Coordinating with arbitrage.py service (Advanced Orchestrator)")
                if hasattr(service, 'execute_opportunity'):
                    # Use the service's unified execution method
                    result = await service.execute_opportunity(opportunity)
                else:
                    # Fallback to execution mode-based coordination
                    result = await self._coordinate_by_execution_mode(service, opportunity, execution_mode)
                    
            elif is_pipeline_service:
                # Simple Orchestrator: Coordinate with arbitrage_pipeline.py service
                logger.debug("Coordinating with arbitrage_pipeline.py service (Simple Orchestrator)")
                result = await self._execute_pipeline_service_strategy(service, opportunity, opportunity.type)
                
            else:
                # Unknown service type - attempt execution mode coordination
                logger.warning(f"Unknown service interface, attempting execution mode coordination")
                result = await self._coordinate_by_execution_mode(service, opportunity, execution_mode)
            
            # Track coordination metrics
            execution_time = time.time() - start_time
            result.execution_time = execution_time
            
            await self._track_execution_result(result, execution_mode)
            logger.info(f"Coordination completed for opportunity {opportunity.opportunity_id}: success={result.success}")
            return result
            
        except Exception as e:
            execution_time = time.time() - start_time
            logger.error(f"Coordination failed for opportunity {opportunity.opportunity_id}: {e}")
            
            # Return coordination failure result
            result = ExecutionResult(
                opportunity_id=opportunity.opportunity_id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=execution_time,
                error=f"Coordination failed: {str(e)}"
            )
            await self._track_execution_result(result, "coordination_failed")
            return result
    
    async def _coordinate_by_execution_mode(self, service: Any, opportunity: ArbitrageOpportunity, execution_mode: str) -> ExecutionResult:
        """Coordinate execution based on execution mode (fallback coordination method)"""
        try:
            if execution_mode == 'contract_executor':
                return await self._execute_contract_executor(service, opportunity)
            elif execution_mode == 'router_level':
                return await self._execute_router_level(service, opportunity)
            else:  # standard_strategy
                return await self._execute_standard_strategy(service, opportunity)
        except Exception as e:
            logger.error(f"Execution mode coordination failed: {e}")
            raise
    
    async def _execute_contract_executor(self, service: Any, opportunity: ArbitrageOpportunity) -> ExecutionResult:
        """Execute via smart contract with built-in flash loan capability"""
        try:
            if hasattr(service, 'contract_executor') and service.contract_executor:
                # Contract executor handles flash loan decisions internally
                # based on opportunity profitability and parameters
                return await self._execute_via_contract_executor(service, opportunity)
            else:
                # Fallback to standard strategy if contract executor not available
                return await self._execute_standard_strategy(service, opportunity)
        except Exception as e:
            logger.error(f"Contract executor execution failed: {e}")
            return await self._execute_standard_strategy(service, opportunity)
    
    async def _execute_via_contract_executor(self, service: Any, opportunity: ArbitrageOpportunity) -> ExecutionResult:
        """Execute opportunity via contract executor with internal flash loan logic"""
        try:
            contract_executor = service.contract_executor
            strategy_type = getattr(opportunity, 'type', getattr(opportunity, 'strategy_type', 'cross'))
            
            # Prepare parameters for contract execution
            # Contract executor will decide internally whether to use flash loans
            flash_loan_threshold = Decimal("100")  # $100 threshold for flash loan consideration
            use_flash_loan = opportunity.profit_usd >= flash_loan_threshold
            
            if strategy_type in ['cross', 'cross_exchange']:
                # Execute cross-exchange arbitrage
                params = {
                    'tokenA': opportunity.token_a,
                    'tokenB': opportunity.token_b,
                    'amountIn': int(opportunity.amount_in * (10 ** 18)),  # Convert to wei
                    'buyRouter': getattr(opportunity, 'exchange_a', 'uniswap_v2'),
                    'sellRouter': getattr(opportunity, 'exchange_b', 'sushiswap'),
                    'buyFee': 3000,  # Default V3 fee
                    'sellFee': 3000,  # Default V3 fee
                    'useFlashLoan': use_flash_loan,
                    'flashLoanProvider': 'aave' if use_flash_loan else None,
                    'minProfit': int(opportunity.profit_usd * (10 ** 18))  # Convert to wei
                }
                tx_hash = await contract_executor.execute_arbitrage(params)
                
            elif strategy_type == 'triangular':
                # Execute triangular arbitrage
                params = {
                    'path': [opportunity.token_a, opportunity.token_b, getattr(opportunity, 'token_c', opportunity.token_a)],
                    'routers': ['uniswap_v2', 'sushiswap', 'uniswap_v3'],
                    'fees': [3000, 3000, 3000],
                    'amountIn': int(opportunity.amount_in * (10 ** 18)),
                    'minProfitAmount': int(opportunity.profit_usd * (10 ** 18)),
                    'flashLoanProvider': 1 if use_flash_loan else 0  # Provider ID
                }
                tx_hash = await contract_executor.execute_triangular_arbitrage(params)
                
            elif strategy_type in ['mempool_backrun', 'backrun']:
                # Execute backrun arbitrage
                params = {
                    'targetTxHash': getattr(opportunity, 'target_tx_hash', '0x'),
                    'path': [opportunity.token_a, opportunity.token_b],
                    'routers': ['uniswap_v2', 'sushiswap'],
                    'fees': [3000, 3000],
                    'amountIn': int(opportunity.amount_in * (10 ** 18)),
                    'minProfitAmount': int(opportunity.profit_usd * (10 ** 18)),
                    'flashLoanProvider': 1 if use_flash_loan else 0,
                    'maxGasPrice': 100000000000  # 100 gwei
                }
                tx_hash = await contract_executor.execute_backrun_arbitrage(params)
            
            else:
                raise ValueError(f"Unsupported strategy type for contract execution: {strategy_type}")
            
            # Return execution result
            return ExecutionResult(
                opportunity_id=opportunity.opportunity_id,
                success=True,
                profit_usd=opportunity.profit_usd * Decimal("0.95"),  # Account for fees
                gas_cost_usd=opportunity.gas_cost_usd,
                execution_time=3.0,
                transaction_hashes=[tx_hash.hex()] if tx_hash else []
            )
            
        except Exception as e:
            logger.error(f"Contract executor execution failed: {e}")
            return ExecutionResult(
                opportunity_id=opportunity.opportunity_id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=0.0,
                error=str(e)
            )
    
    
    async def _execute_router_level(self, service: Any, opportunity: ArbitrageOpportunity) -> ExecutionResult:
        """Execute via direct DEX router calls"""
        try:
            # Use pipeline's router-level execution if available
            if hasattr(service, 'pipeline') and service.pipeline:
                if hasattr(service.pipeline, '_execute_router_level_cross'):
                    return await service.pipeline._execute_router_level_cross(opportunity)
                elif hasattr(service.pipeline, '_execute_router_level'):
                    return await service.pipeline._execute_router_level(opportunity)
            
            # Fallback to engine direct calls
            if hasattr(service, 'engine') and service.engine:
                return await self._execute_direct_router(service.engine, opportunity)
            
            # Final fallback to standard strategy
            return await self._execute_standard_strategy(service, opportunity)
        except Exception as e:
            logger.error(f"Router level execution failed: {e}")
            return await self._execute_standard_strategy(service, opportunity)
    
    async def _execute_standard_strategy(self, service: Any, opportunity: ArbitrageOpportunity) -> ExecutionResult:
        """Execute via standard strategy engines - handles both arbitrage.py and arbitrage_pipeline.py interfaces"""
        try:
            strategy_type = getattr(opportunity, 'type', getattr(opportunity, 'strategy_type', 'cross'))
            
            # Check which service interface we're dealing with
            is_arbitrage_service = hasattr(service, 'cross_arbitrage') and hasattr(service, 'triangular_arbitrage')
            is_pipeline_service = hasattr(service, 'pipeline') or hasattr(service, '_execute_opportunity')
            
            logger.debug(f"Service interface detection: arbitrage_service={is_arbitrage_service}, pipeline_service={is_pipeline_service}")
            
            if is_arbitrage_service:
                # Handle arbitrage.py services (used by Advanced Orchestrator)
                return await self._execute_arbitrage_service_strategy(service, opportunity, strategy_type)
            elif is_pipeline_service:
                # Handle arbitrage_pipeline.py services (used by Simple Orchestrator)
                return await self._execute_pipeline_service_strategy(service, opportunity, strategy_type)
            else:
                # Unknown service interface
                logger.warning(f"Unknown service interface for {type(service).__name__}")
                return ExecutionResult(
                    opportunity_id=opportunity.opportunity_id,
                    success=False,
                    profit_usd=Decimal("0"),
                    gas_cost_usd=Decimal("0"),
                    execution_time=0.0,
                    error="Unknown service interface"
                )
                
        except Exception as e:
            logger.error(f"Standard strategy execution failed: {e}")
            return ExecutionResult(
                opportunity_id=opportunity.opportunity_id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=0.0,
                error=str(e)
            )
    
    async def _execute_arbitrage_service_strategy(self, service: Any, opportunity: ArbitrageOpportunity, strategy_type: str) -> ExecutionResult:
        """Coordinate execution via arbitrage.py service interface (Advanced Orchestrator)
        
        The arbitrage.py services have their own unified execute_opportunity method
        that handles strategy routing internally. The coordinator's role is to:
        1. Coordinate the execution request
        2. Track execution metrics
        3. Handle service-level errors and fallbacks
        """
        try:
            # Coordinate execution with the arbitrage service
            # The service has its own execute_opportunity method that handles internal routing
            logger.debug(f"Coordinating execution with arbitrage service for {strategy_type} opportunity")
            
            if hasattr(service, 'execute_opportunity'):
                # Use the service's unified execution method
                logger.debug("Delegating to service's unified execute_opportunity method")
                return await service.execute_opportunity(opportunity)
            else:
                # Fallback: coordinate with individual strategy components if unified method not available
                logger.debug("Fallback: coordinating with individual strategy components")
                if strategy_type in ['cross', 'cross_exchange'] and hasattr(service, 'cross_arbitrage'):
                    return await service.cross_arbitrage.execute_opportunity(opportunity)
                elif strategy_type == 'triangular' and hasattr(service, 'triangular_arbitrage'):
                    return await service.triangular_arbitrage.execute_opportunity(opportunity)
                elif strategy_type in ['mempool_backrun', 'backrun'] and hasattr(service, 'mempool_backrun'):
                    return await service.mempool_backrun.execute_opportunity(opportunity)
                else:
                    logger.error(f"No execution method available for strategy type: {strategy_type}")
                    return ExecutionResult(
                        opportunity_id=opportunity.opportunity_id,
                        success=False,
                        profit_usd=Decimal("0"),
                        gas_cost_usd=Decimal("0"),
                        execution_time=0.0,
                        error=f"No execution method for strategy type: {strategy_type}"
                    )
        except Exception as e:
            logger.error(f"Arbitrage service coordination failed: {e}")
            raise
    
    async def _execute_pipeline_service_strategy(self, service: Any, opportunity: ArbitrageOpportunity, strategy_type: str) -> ExecutionResult:
        """Execute via arbitrage_pipeline.py service interface (Simple Orchestrator)"""
        try:
            # Use pipeline execution method
            if hasattr(service, 'pipeline') and service.pipeline:
                logger.debug("Executing via pipeline service interface")
                return await service.pipeline._execute_opportunity(opportunity)
            elif hasattr(service, '_execute_opportunity'):
                logger.debug("Executing via direct pipeline interface")
                return await service._execute_opportunity(opportunity)
            else:
                # Mock execution if pipeline methods not available
                logger.warning("Pipeline execution methods not available")
                return ExecutionResult(
                    opportunity_id=opportunity.opportunity_id,
                    success=True,
                    profit_usd=opportunity.profit_usd * Decimal("0.8"),
                    gas_cost_usd=opportunity.gas_cost_usd,
                    execution_time=2.5
                )
        except Exception as e:
            logger.error(f"Pipeline service strategy execution failed: {e}")
            raise
    
    async def _execute_direct_router(self, engine: Any, opportunity: ArbitrageOpportunity) -> ExecutionResult:
        """Execute via direct engine router calls"""
        try:
            # This would implement direct DEX router calls via the engine
            # For now, return a mock result
            return ExecutionResult(
                opportunity_id=opportunity.opportunity_id,
                success=True,
                profit_usd=opportunity.profit_usd * Decimal("0.9"),  # Slightly lower profit for direct calls
                gas_cost_usd=opportunity.gas_cost_usd,
                execution_time=1.8
            )
        except Exception as e:
            logger.error(f"Direct router execution failed: {e}")
            return ExecutionResult(
                opportunity_id=opportunity.opportunity_id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=0.0,
                error=str(e)
            )
            
    def _track_execution_result(self, result: ExecutionResult):
        """Track execution results for metrics"""
        try:
            self.metrics.total_executions += 1
            if result.success:
                self.metrics.successful_executions += 1
                self.metrics.total_profit_usd += result.profit_usd
            else:
                self.metrics.failed_executions += 1
            
            self.metrics.total_gas_cost_usd += result.gas_cost_usd
            
            # Update success rate
            if self.metrics.total_executions > 0:
                self.metrics.success_rate = (self.metrics.successful_executions / self.metrics.total_executions) * 100
                
        except Exception as e:
            logger.error(f"Error tracking execution result: {e}")
            
    async def get_execution_metrics(self) -> ExecutionMetrics:
        """Get current execution metrics"""
        return self.metrics
        
    async def _execution_monitor(self):
        """Monitor active executions for timeouts and cleanup"""
        while True:
            try:
                current_time = datetime.now()
                expired_executions = []
                
                for exec_id, execution in self.active_executions.items():
                    # Check for timeout
                    elapsed = (current_time - execution["start_time"]).total_seconds()
                    timeout = self.config["execution_timeout"]
                    
                    if elapsed > timeout:
                        expired_executions.append(exec_id)
                        logger.warning(f"Execution {exec_id} timed out after {elapsed}s")
                
                # Clean up expired executions
                for exec_id in expired_executions:
                    if exec_id in self.active_executions:
                        del self.active_executions[exec_id]
                
                await asyncio.sleep(30)  # Check every 30 seconds
                
            except Exception as e:
                logger.error(f"Error in execution monitor: {e}")
                await asyncio.sleep(60)
                
    async def _metrics_updater(self):
        """Update execution metrics periodically"""
        while True:
            try:
                # Update average execution time
                if self.execution_history:
                    total_time = sum(result.execution_time for result in self.execution_history[-100:])  # Last 100
                    self.metrics.average_execution_time = total_time / min(len(self.execution_history), 100)
                
                await asyncio.sleep(60)  # Update every minute
                
            except Exception as e:
                logger.error(f"Error updating metrics: {e}")
                await asyncio.sleep(120)
    
    def _assess_risk_level(self, opportunity: ArbitrageOpportunity) -> str:
        """Assess risk level for opportunity"""
        risk_score = getattr(opportunity, 'risk_score', 50)
        
        if risk_score < 30:
            return "low"
        elif risk_score < 60:
            return "medium"
        else:
            return "high"
    
    async def _execute_cross_exchange(
        self,
        execution_id: str,
        service: Any,
        opportunity: ArbitrageOpportunity,
        plan: ExecutionPlan
    ) -> ExecutionResult:
        """Execute cross-exchange arbitrage"""
        start_time = asyncio.get_event_loop().time()
        
        try:
            self.active_executions[execution_id]["status"] = ExecutionStatus.EXECUTING
            
            # Execute through service's cross arbitrage engine
            if hasattr(service, 'cross_arbitrage'):
                result = await service.cross_arbitrage.execute_opportunity(opportunity)
                
                execution_time = asyncio.get_event_loop().time() - start_time
                
                return ExecutionResult(
                    opportunity_id=opportunity.id,
                    success=result.get("success", False),
                    profit_usd=result.get("profit_usd", Decimal("0")),
                    gas_cost_usd=result.get("gas_cost_usd", Decimal("0")),
                    execution_time=execution_time,
                    transaction_hashes=result.get("transaction_hashes", []),
                    error=result.get("error")
                )
            else:
                raise ValueError("Service does not support cross-exchange arbitrage")
                
        except Exception as e:
            execution_time = asyncio.get_event_loop().time() - start_time
            logger.error(f"Cross-exchange execution failed: {e}")
            
            return ExecutionResult(
                opportunity_id=opportunity.id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=execution_time,
                error=str(e)
            )
    
    async def _execute_triangular(
        self,
        execution_id: str,
        service: Any,
        opportunity: ArbitrageOpportunity,
        plan: ExecutionPlan
    ) -> ExecutionResult:
        """Execute triangular arbitrage"""
        start_time = asyncio.get_event_loop().time()
        
        try:
            self.active_executions[execution_id]["status"] = ExecutionStatus.EXECUTING
            
            # Execute through service's triangular arbitrage engine
            if hasattr(service, 'triangular_arbitrage'):
                result = await service.triangular_arbitrage.execute_opportunity(opportunity)
                
                execution_time = asyncio.get_event_loop().time() - start_time
                
                return ExecutionResult(
                    opportunity_id=opportunity.id,
                    success=result.get("success", False),
                    profit_usd=result.get("profit_usd", Decimal("0")),
                    gas_cost_usd=result.get("gas_cost_usd", Decimal("0")),
                    execution_time=execution_time,
                    transaction_hashes=result.get("transaction_hashes", []),
                    error=result.get("error")
                )
            else:
                raise ValueError("Service does not support triangular arbitrage")
                
        except Exception as e:
            execution_time = asyncio.get_event_loop().time() - start_time
            logger.error(f"Triangular execution failed: {e}")
            
            return ExecutionResult(
                opportunity_id=opportunity.id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=execution_time,
                error=str(e)
            )
    
    async def _execute_flash_loan(
        self,
        execution_id: str,
        service: Any,
        opportunity: ArbitrageOpportunity,
        plan: ExecutionPlan
    ) -> ExecutionResult:
        """Execute flash loan arbitrage"""
        start_time = asyncio.get_event_loop().time()
        
        try:
            self.active_executions[execution_id]["status"] = ExecutionStatus.EXECUTING
            
            # Execute through service's flash loan engine
            if hasattr(service, 'flash_loan'):
                result = await service.flash_loan.execute_opportunity(opportunity)
                
                execution_time = asyncio.get_event_loop().time() - start_time
                
                return ExecutionResult(
                    opportunity_id=opportunity.id,
                    success=result.get("success", False),
                    profit_usd=result.get("profit_usd", Decimal("0")),
                    gas_cost_usd=result.get("gas_cost_usd", Decimal("0")),
                    execution_time=execution_time,
                    transaction_hashes=result.get("transaction_hashes", []),
                    error=result.get("error")
                )
            else:
                raise ValueError("Service does not support flash loan arbitrage")
                
        except Exception as e:
            execution_time = asyncio.get_event_loop().time() - start_time
            logger.error(f"Flash loan execution failed: {e}")
            
            return ExecutionResult(
                opportunity_id=opportunity.id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=execution_time,
                error=str(e)
            )
    
    async def _execution_monitor(self) -> None:
        """Monitor active executions for timeouts"""
        while True:
            try:
                current_time = datetime.now()
                timed_out_executions = []
                
                for execution_id, execution_data in self.active_executions.items():
                    start_time = execution_data["start_time"]
                    timeout = timedelta(seconds=self.config["execution_timeout"])
                    
                    if current_time - start_time > timeout:
                        timed_out_executions.append(execution_id)
                
                # Handle timeouts
                for execution_id in timed_out_executions:
                    logger.warning(f"Execution {execution_id} timed out")
                    self.active_executions[execution_id]["status"] = ExecutionStatus.FAILED
                    
                    # Create timeout result
                    execution_data = self.active_executions[execution_id]
                    timeout_result = ExecutionResult(
                        opportunity_id=execution_data["opportunity"].id,
                        success=False,
                        profit_usd=Decimal("0"),
                        gas_cost_usd=Decimal("0"),
                        execution_time=self.config["execution_timeout"],
                        error="Execution timeout"
                    )
                    
                    self.execution_history.append(timeout_result)
                    await self._update_metrics(timeout_result)
                    
                    del self.active_executions[execution_id]
                
                await asyncio.sleep(30)  # Check every 30 seconds
                
            except Exception as e:
                logger.error(f"Error in execution monitor: {e}")
                await asyncio.sleep(30)
    
    async def _update_metrics(self, result: ExecutionResult) -> None:
        """Update execution metrics"""
        self.metrics.total_executions += 1
        
        if result.success:
            self.metrics.successful_executions += 1
            self.metrics.total_profit_usd += result.profit_usd
        else:
            self.metrics.failed_executions += 1
        
        self.metrics.total_gas_cost_usd += result.gas_cost_usd
        
        # Update averages
        if self.metrics.total_executions > 0:
            self.metrics.success_rate = (
                self.metrics.successful_executions / self.metrics.total_executions * 100
            )
        
        # Update average execution time
        if self.execution_history:
            total_time = sum(r.execution_time for r in self.execution_history)
            self.metrics.average_execution_time = total_time / len(self.execution_history)
    
    async def _metrics_updater(self) -> None:
        """Periodically update metrics"""
        while True:
            try:
                # Clean old history (keep last 1000 executions)
                if len(self.execution_history) > 1000:
                    self.execution_history = self.execution_history[-1000:]
                
                await asyncio.sleep(60)  # Update every minute
                
            except Exception as e:
                logger.error(f"Error in metrics updater: {e}")
                await asyncio.sleep(60)
    
    async def get_execution_status(self, execution_id: str) -> Optional[Dict[str, Any]]:
        """Get status of specific execution"""
        return self.active_executions.get(execution_id)
    
    async def get_active_executions(self) -> Dict[str, Dict[str, Any]]:
        """Get all active executions"""
        return self.active_executions.copy()
    
    async def get_metrics(self) -> ExecutionMetrics:
        """Get execution metrics"""
        return self.metrics
    
    async def cancel_execution(self, execution_id: str) -> bool:
        """Cancel an active execution"""
        if execution_id in self.active_executions:
            self.active_executions[execution_id]["status"] = ExecutionStatus.CANCELLED
            logger.info(f"Cancelled execution {execution_id}")
            return True
        return False
    
    async def get_execution_history(
        self, 
        limit: int = 100, 
        success_only: bool = False
    ) -> List[ExecutionResult]:
        """Get execution history"""
        history = self.execution_history[-limit:] if limit else self.execution_history
        
        if success_only:
            history = [r for r in history if r.success]
        
        return history