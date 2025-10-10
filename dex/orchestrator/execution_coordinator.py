import asyncio
import logging
from typing import Dict, List, Any, Optional
from decimal import Decimal
from dataclasses import dataclass
from datetime import datetime
import time

# Shared imports
import sys
import os
sys.path.append(os.path.join(os.path.dirname(__file__), '..'))
from shared.models.arbitrage_models import ArbitrageOpportunity, ExecutionResult

logger = logging.getLogger(__name__)

@dataclass
class CoordinationMetrics:
    """Metrics for execution coordination"""
    total_coordinations: int
    successful_coordinations: int
    failed_coordinations: int
    total_profit_usd: Decimal
    total_gas_cost_usd: Decimal
    average_coordination_time: float
    success_rate: float

class ExecutionCoordinator:
    """Coordinates execution requests between orchestrators and chain services
    
    PROPER COORDINATION ROLE:
    - Delegates execution to arbitrage.py services (which coordinate strategies internally)
    - Delegates execution to arbitrage_pipeline.py services (which coordinate pipeline internally)
    - Tracks coordination metrics across all services
    - Handles service-level coordination errors
    - Provides unified coordination interface for orchestrators
    
    DOES NOT:
    - Execute strategies directly (that's done by arbitrage.py/pipeline services)
    - Implement execution modes (services handle that internally)
    - Manage individual strategy components (services coordinate those)
    """
    
    def __init__(self):
        self.coordination_history: List[ExecutionResult] = []
        
        # Coordination configuration
        self.config = {
            "max_concurrent_coordinations": 10,  # Max concurrent coordination requests
            "coordination_timeout": 300,  # 5 minutes timeout for coordination
            "retry_attempts": 2,  # Retry failed coordinations
            "min_success_rate": 70.0,  # Target coordination success rate
            "metrics_update_interval": 60,  # Update metrics every minute
            "cleanup_interval": 300  # Cleanup old records every 5 minutes
        }
        
        # Metrics
        self.metrics = CoordinationMetrics(
            total_coordinations=0,
            successful_coordinations=0,
            failed_coordinations=0,
            total_profit_usd=Decimal("0"),
            total_gas_cost_usd=Decimal("0"),
            average_coordination_time=0.0,
            success_rate=0.0
        )
    
    async def initialize(self) -> None:
        """Initialize execution coordinator"""
        logger.info("Initializing Execution Coordinator...")
        
        # Start background tasks
        asyncio.create_task(self._metrics_updater())
        asyncio.create_task(self._cleanup_old_records())
        
        logger.info("Execution Coordinator initialized")
    
    async def execute_opportunity(self, service: Any, opportunity: ArbitrageOpportunity) -> ExecutionResult:
        """Coordinate arbitrage opportunity execution with the appropriate service
        
        The coordinator's role is to:
        1. Coordinate execution requests between orchestrator and services
        2. Track coordination metrics and performance
        3. Handle service-level errors and provide fallbacks
        4. Maintain coordination statistics for optimization
        """
        start_time = time.time()
        
        try:
            logger.info(f"Coordinating opportunity {opportunity.opportunity_id} execution")
            
            # Coordinate execution based on service interface type
            is_arbitrage_service = hasattr(service, 'cross_arbitrage') and hasattr(service, 'triangular_arbitrage')
            is_pipeline_service = hasattr(service, 'pipeline') or hasattr(service, '_execute_opportunity')
            
            if is_arbitrage_service:
                # Advanced Orchestrator: Coordinate with arbitrage.py service
                logger.debug("Coordinating with arbitrage.py service")
                result = await self._coordinate_arbitrage_service(service, opportunity)
                    
            elif is_pipeline_service:
                # Simple Orchestrator: Coordinate with arbitrage_pipeline.py service
                logger.debug("Coordinating with arbitrage_pipeline.py service")
                result = await self._coordinate_pipeline_service(service, opportunity)
                
            else:
                # Unknown service type
                logger.warning(f"Unknown service interface for {type(service).__name__}")
                result = ExecutionResult(
                    opportunity_id=opportunity.opportunity_id,
                    success=False,
                    profit_usd=Decimal("0"),
                    gas_cost_usd=Decimal("0"),
                    execution_time=0.0,
                    error="Unknown service interface"
                )
            
            # Track coordination metrics
            coordination_time = time.time() - start_time
            result.execution_time = coordination_time
            
            await self._track_coordination_result(result)
            logger.info(f"Coordination completed for opportunity {opportunity.opportunity_id}: success={result.success}")
            return result
            
        except Exception as e:
            coordination_time = time.time() - start_time
            logger.error(f"Coordination failed for opportunity {opportunity.opportunity_id}: {e}")
            
            # Return coordination failure result
            result = ExecutionResult(
                opportunity_id=opportunity.opportunity_id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=coordination_time,
                error=f"Coordination failed: {str(e)}"
            )
            await self._track_coordination_result(result)
            return result
    
    async def _coordinate_arbitrage_service(self, service: Any, opportunity: ArbitrageOpportunity) -> ExecutionResult:
        """Coordinate execution via arbitrage.py service interface"""
        try:
            # arbitrage.py services have their own unified execute_opportunity method
            # that handles strategy routing internally
            logger.debug("Delegating to arbitrage service's execute_opportunity method")
            
            if hasattr(service, 'execute_opportunity'):
                # Use the service's unified execution method
                return await service.execute_opportunity(opportunity)
            else:
                # Fallback: try individual strategy components
                strategy_type = getattr(opportunity, 'strategy_type', getattr(opportunity, 'type', 'cross'))
                
                if strategy_type in ['cross', 'cross_exchange'] and hasattr(service, 'cross_arbitrage'):
                    return await service.cross_arbitrage.execute_opportunity(opportunity)
                elif strategy_type == 'triangular' and hasattr(service, 'triangular_arbitrage'):
                    return await service.triangular_arbitrage.execute_opportunity(opportunity)
                elif strategy_type in ['mempool_backrun', 'backrun'] and hasattr(service, 'mempool_monitor'):
                    return await service.mempool_monitor.execute_opportunity(opportunity)
                else:
                    return ExecutionResult(
                        opportunity_id=opportunity.opportunity_id,
                        success=False,
                        profit_usd=Decimal("0"),
                        gas_cost_usd=Decimal("0"),
                        execution_time=0.0,
                        error=f"No execution method available for strategy type: {strategy_type}"
                    )
                    
        except Exception as e:
            logger.error(f"Arbitrage service coordination failed: {e}")
            return ExecutionResult(
                opportunity_id=opportunity.opportunity_id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=0.0,
                error=str(e)
            )
    
    async def _coordinate_pipeline_service(self, service: Any, opportunity: ArbitrageOpportunity) -> ExecutionResult:
        """Coordinate execution via arbitrage_pipeline.py service interface"""
        try:
            # Use pipeline execution method
            if hasattr(service, 'pipeline') and service.pipeline:
                logger.debug("Coordinating via pipeline service interface")
                if hasattr(service.pipeline, '_execute_opportunity'):
                    return await service.pipeline._execute_opportunity(opportunity)
                else:
                    return ExecutionResult(
                        opportunity_id=opportunity.opportunity_id,
                        success=False,
                        profit_usd=Decimal("0"),
                        gas_cost_usd=Decimal("0"),
                        execution_time=0.0,
                        error="Pipeline does not support _execute_opportunity method"
                    )
            elif hasattr(service, '_execute_opportunity'):
                logger.debug("Coordinating via direct pipeline interface")
                return await service._execute_opportunity(opportunity)
            else:
                return ExecutionResult(
                    opportunity_id=opportunity.opportunity_id,
                    success=False,
                    profit_usd=Decimal("0"),
                    gas_cost_usd=Decimal("0"),
                    execution_time=0.0,
                    error="Pipeline execution methods not available"
                )
                
        except Exception as e:
            logger.error(f"Pipeline service coordination failed: {e}")
            return ExecutionResult(
                opportunity_id=opportunity.opportunity_id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=0.0,
                error=str(e)
            )
    
    async def _track_coordination_result(self, result: ExecutionResult):
        """Track coordination results for metrics"""
        try:
            self.metrics.total_coordinations += 1
            if result.success:
                self.metrics.successful_coordinations += 1
                self.metrics.total_profit_usd += result.profit_usd
            else:
                self.metrics.failed_coordinations += 1
            
            self.metrics.total_gas_cost_usd += result.gas_cost_usd
            
            # Update success rate
            if self.metrics.total_coordinations > 0:
                self.metrics.success_rate = (self.metrics.successful_coordinations / self.metrics.total_coordinations) * 100
            
            # Add to coordination history
            self.coordination_history.append(result)
            
            # Log coordination result
            logger.debug(f"Coordination completed: success={result.success}, profit=${result.profit_usd}")
                
        except Exception as e:
            logger.error(f"Error tracking coordination result: {e}")
    
    async def _metrics_updater(self):
        """Update coordination metrics periodically"""
        while True:
            try:
                # Update average coordination time
                if self.coordination_history:
                    total_time = sum(result.execution_time for result in self.coordination_history[-100:])  # Last 100
                    self.metrics.average_coordination_time = total_time / min(len(self.coordination_history), 100)
                
                # Log coordination statistics
                if self.metrics.total_coordinations > 0 and self.metrics.total_coordinations % 10 == 0:
                    logger.info(f"Coordination Stats: {self.metrics.total_coordinations} total, {self.metrics.success_rate:.1f}% success rate, ${self.metrics.total_profit_usd:.2f} profit")
                
                await asyncio.sleep(self.config["metrics_update_interval"])
                
            except Exception as e:
                logger.error(f"Error updating metrics: {e}")
                await asyncio.sleep(self.config["metrics_update_interval"])
    
    async def _cleanup_old_records(self):
        """Clean up old coordination records"""
        while True:
            try:
                # Keep only last 1000 coordination records
                if len(self.coordination_history) > 1000:
                    self.coordination_history = self.coordination_history[-1000:]
                
                await asyncio.sleep(self.config["cleanup_interval"])
                
            except Exception as e:
                logger.error(f"Error cleaning up records: {e}")
                await asyncio.sleep(self.config["cleanup_interval"])
    
    async def get_coordination_metrics(self) -> CoordinationMetrics:
        """Get current coordination metrics"""
        return self.metrics
    
    async def get_coordination_health(self) -> Dict[str, Any]:
        """Get coordination health status"""
        return {
            'total_coordinations': self.metrics.total_coordinations,
            'success_rate': self.metrics.success_rate,
            'average_coordination_time': self.metrics.average_coordination_time,
            'total_profit': float(self.metrics.total_profit_usd),
            'total_gas_cost': float(self.metrics.total_gas_cost_usd),
            'net_profit': float(self.metrics.total_profit_usd - self.metrics.total_gas_cost_usd),
            'configuration': {
                'max_concurrent': self.config['max_concurrent_coordinations'],
                'coordination_timeout': self.config['coordination_timeout'],
                'success_rate_target': self.config['min_success_rate']
            }
        }
    
    async def get_coordination_history(
        self, 
        limit: int = 100, 
        success_only: bool = False
    ) -> List[ExecutionResult]:
        """Get coordination history"""
        history = self.coordination_history[-limit:] if limit else self.coordination_history
        
        if success_only:
            history = [r for r in history if r.success]
        
        return history
