import asyncio
import logging
from typing import Dict, List, Any, Optional
from decimal import Decimal
from dataclasses import dataclass
from enum import Enum
from datetime import datetime

# Shared imports
import sys
import os
sys.path.append(os.path.join(os.path.dirname(__file__), 'shared'))
from shared.models.arbitrage_models import ArbitrageOpportunity, ExecutionResult
from .chain_factory import ChainFactory

logger = logging.getLogger(__name__)

class PipelineStatus(Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    ERROR = "error"

@dataclass
class PipelineHealth:
    """Health status of a pipeline service"""
    chain: str
    status: PipelineStatus
    last_heartbeat: datetime
    opportunities_processed: int
    executions_completed: int
    error_count: int

class ArbitrageManager:
    """Simple orchestrator managing arbitrage_pipeline.py services across multiple chains
    
    PROPER ORCHESTRATOR ROLE:
    - Manages arbitrage_pipeline.py services (EthereumArbitragePipeline, BSCArbitragePipeline, etc.)
    - Each pipeline service coordinates its own strategy execution internally
    - Orchestrator coordinates PIPELINES, not strategies
    
    RESPONSIBILITIES:
    1. Pipeline Lifecycle: Start/stop/monitor pipeline services
    2. Cross-Chain Coordination: Aggregate opportunities from all pipelines
    3. Resource Management: Allocate resources between pipelines
    4. Health Monitoring: Monitor pipeline health and performance
    5. Opportunity Distribution: Route opportunities to appropriate pipelines
    
    DOES NOT:
    - Execute strategies (pipelines do that)
    - Manage individual strategy components (pipelines coordinate those)
    - Implement execution modes (pipelines handle internally)
    """
    
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        # Pipeline management
        self.chain_pipelines: Dict[str, Any] = {}
        self.pipeline_health: Dict[str, PipelineHealth] = {}
        
        # System state
        self.is_running = False
        
        # Pipeline coordination configuration (with defaults)
        default_config = {
            "scan_interval": 15.0,  # Pipeline opportunity aggregation interval
            "health_check_interval": 90,  # Pipeline health check interval
            "max_concurrent_pipelines": 4,  # Max concurrent pipelines
            "pipeline_startup_timeout": 60,  # Pipeline initialization timeout
            "opportunity_distribution_interval": 20,  # Opportunity distribution interval
            "pipeline_restart_attempts": 2,  # Pipeline restart attempts on failure
            "max_opportunities_per_scan": 50,  # Max opportunities per pipeline scan
            "pipeline_coordination_timeout": 30  # Pipeline coordination timeout
        }
        
        # Merge provided config with defaults
        self.config = default_config
        if config:
            # Update with global config if provided
            global_config = config.get('global', {})
            if global_config:
                self.config.update(global_config)
            
            # Store full config for chain initialization
            self.full_config = config
    
    async def initialize(self) -> bool:
        """Initialize arbitrage manager and all pipeline services"""
        try:
            logger.info("Initializing Arbitrage Manager...")
            
            # Initialize pipeline services
            await self._initialize_pipeline_services()
            
            # Start manager background tasks
            asyncio.create_task(self._pipeline_coordinator())
            asyncio.create_task(self._health_monitor())
            
            self.is_running = True
            logger.info("Arbitrage Manager initialized successfully")
            return True
            
        except Exception as e:
            logger.error(f"Failed to initialize arbitrage manager: {e}")
            return False
    
    async def _initialize_pipeline_services(self) -> None:
        """Initialize all available pipeline services"""
        chains_to_init = ["ethereum", "bsc", "polygon"]
        
        for chain_name in chains_to_init:
            try:
                logger.info(f"Initializing {chain_name} pipeline...")
                
                # Create pipeline using ChainFactory with config from NetworkConfig
                chain_config = self.full_config.get(chain_name) if hasattr(self, 'full_config') and self.full_config else None
                engine = ChainFactory.create_engine(chain_name, chain_config)
                if not engine:
                    logger.error(f"Failed to create {chain_name} engine")
                    continue
                await engine.initialize()

                protocol_manager = ChainFactory._create_protocol_manager(chain_name, engine, chain_config)
                if not protocol_manager:
                    logger.error(f"Failed to create {chain_name} protocol manager")
                    continue
                await protocol_manager.initialize()

                token_discovery = ChainFactory.create_token_discovery(chain_name, engine, chain_config, protocol_manager.adapters)
                if not token_discovery:
                    logger.error(f"Failed to create {chain_name} token discovery")
                    continue
                await token_discovery.initialize()
                
                contract_executor = ChainFactory.create_contract_executor(chain_name, engine, chain_config)
                if contract_executor and await contract_executor.initialize():
                    logger.info(f"{chain_name} contract executor initialized successfully")
                else:
                    logger.error(f"Failed to create {chain_name} contract executor")
                    pass
                
                cross_arbitrage = ChainFactory.create_arbitrage_strategy(chain_name, "cross", engine, chain_config, protocol_manager, token_discovery, contract_executor)
                if cross_arbitrage and await cross_arbitrage.initialize():
                    logger.info(f"{chain_name} cross arbitrage initialized successfully")
                else:
                    logger.error(f"Failed to create {chain_name} cross arbitrage")
                    pass

                triangular_arbitrage = ChainFactory.create_arbitrage_strategy(chain_name, "triangular", engine, chain_config, protocol_manager, token_discovery, contract_executor)
                if triangular_arbitrage and await triangular_arbitrage.initialize():
                    logger.info(f"{chain_name} triangular arbitrage initialized successfully")
                else:
                    logger.error(f"Failed to create {chain_name} triangular arbitrage")
                    pass

                mempool = ChainFactory.create_mempool_monitor(chain_name, engine, chain_config, protocol_manager, contract_executor)
                if mempool and await mempool.initialize():
                    logger.info(f"{chain_name} mempool monitor initialized successfully")
                else:
                    logger.error(f"Failed to create {chain_name} mempool monitor")
                    pass
                
                pipeline = ChainFactory.create_arbitrage_pipeline(
                    chain_name, engine, chain_config, protocol_manager, contract_executor, token_discovery, cross_arbitrage, triangular_arbitrage, mempool
                )
                if pipeline:
                    # Set up communication with pipeline (if it supports callbacks)
                    await self._setup_pipeline_communication(chain_name, pipeline)
                    
                    # Register pipeline
                    self.chain_pipelines[chain_name] = pipeline
                    self.pipeline_health[chain_name] = PipelineHealth(
                        chain=chain_name,
                        status=PipelineStatus.ACTIVE,
                        last_heartbeat=datetime.now(),
                        opportunities_processed=0,
                        executions_completed=0,
                        error_count=0
                    )
                    
                    logger.info(f"{chain_name} pipeline created successfully")
                else:
                    logger.warning(f"Failed to create {chain_name} pipeline")
                    
            except Exception as e:
                logger.error(f"Failed to initialize {chain_name} pipeline: {e}")
                self.pipeline_health[chain_name] = PipelineHealth(
                    chain=chain_name,
                    status=PipelineStatus.ERROR,
                    last_heartbeat=datetime.now(),
                    opportunities_processed=0,
                    executions_completed=0,
                    error_count=1
                )

        tasks = [asyncio.create_task(pipeline.start()) for pipeline in self.chain_pipelines.values()]
        await asyncio.gather(*tasks)
    
    async def _pipeline_coordinator(self) -> None:
        """Main pipeline coordination loop"""
        logger.info("Starting pipeline coordinator...")
        
        while self.is_running:
            try:
                # Process opportunities from all active pipelines
                for chain_name, pipeline in self.chain_pipelines.items():
                    if self.pipeline_health[chain_name].status == PipelineStatus.ACTIVE:
                        try:
                            # With callback-based communication (if supported), we don't need to actively manage
                            # Pipelines handle their own opportunity processing and notify us via callbacks
                            
                            # Just check if pipeline is still running
                            if hasattr(pipeline, 'is_running') and not pipeline.is_running:
                                logger.warning(f"{chain_name} pipeline stopped running")
                                self.pipeline_health[chain_name].status = PipelineStatus.ERROR
                            else:
                                # Update heartbeat
                                self.pipeline_health[chain_name].last_heartbeat = datetime.now()
                            
                        except Exception as e:
                            logger.error(f"Error coordinating {chain_name} pipeline: {e}")
                            self.pipeline_health[chain_name].error_count += 1
                
                await asyncio.sleep(self.config["scan_interval"])
                
            except Exception as e:
                logger.error(f"Error in pipeline coordinator: {e}")
                await asyncio.sleep(self.config["scan_interval"])
    
    async def _health_monitor(self) -> None:
        """Monitor health of all pipeline services"""
        while self.is_running:
            try:
                for chain_name, pipeline in self.chain_pipelines.items():
                    try:
                        # Check pipeline health
                        if hasattr(pipeline, 'get_health_status'):
                            health = await pipeline.get_health_status()
                            if health.get('status') == 'healthy':
                                self.pipeline_health[chain_name].status = PipelineStatus.ACTIVE
                            else:
                                self.pipeline_health[chain_name].status = PipelineStatus.ERROR
                        else:
                            # Basic health check
                            if hasattr(pipeline, 'is_running') and pipeline.is_running:
                                self.pipeline_health[chain_name].status = PipelineStatus.ACTIVE
                            else:
                                self.pipeline_health[chain_name].status = PipelineStatus.ERROR
                                
                    except Exception as e:
                        logger.error(f"Health check failed for {chain_name} pipeline: {e}")
                        self.pipeline_health[chain_name].status = PipelineStatus.ERROR
                        self.pipeline_health[chain_name].error_count += 1
                
                await asyncio.sleep(self.config["health_check_interval"])
                
            except Exception as e:
                logger.error(f"Error in health monitor: {e}")
                await asyncio.sleep(self.config["health_check_interval"])
    
    async def execute_opportunity(self, opportunity: ArbitrageOpportunity) -> ExecutionResult:
        """Execute opportunity through appropriate pipeline"""
        try:
            chain_name = opportunity.chain
            pipeline = self.chain_pipelines.get(chain_name)
            
            if not pipeline:
                return ExecutionResult(
                    opportunity_id=opportunity.opportunity_id,
                    success=False,
                    profit_usd=Decimal("0"),
                    gas_cost_usd=Decimal("0"),
                    execution_time=0.0,
                    error=f"No pipeline available for {chain_name}"
                )
            
            if self.pipeline_health[chain_name].status != PipelineStatus.ACTIVE:
                return ExecutionResult(
                    opportunity_id=opportunity.opportunity_id,
                    success=False,
                    profit_usd=Decimal("0"),
                    gas_cost_usd=Decimal("0"),
                    execution_time=0.0,
                    error=f"Pipeline for {chain_name} is not active"
                )
            
            # Execute through pipeline
            if hasattr(pipeline, 'execute_opportunity'):
                result = await pipeline.execute_opportunity(opportunity)
                
                if result.success:
                    self.pipeline_health[chain_name].executions_completed += 1
                
                return result
            else:
                return ExecutionResult(
                    opportunity_id=opportunity.opportunity_id,
                    success=False,
                    profit_usd=Decimal("0"),
                    gas_cost_usd=Decimal("0"),
                    execution_time=0.0,
                    error=f"Pipeline {chain_name} does not support execution"
                )
                
        except Exception as e:
            logger.error(f"Error executing opportunity through pipeline: {e}")
            return ExecutionResult(
                opportunity_id=opportunity.opportunity_id,
                success=False,
                profit_usd=Decimal("0"),
                gas_cost_usd=Decimal("0"),
                execution_time=0.0,
                error=str(e)
            )
    
    async def get_chain_status(self) -> Dict[str, Any]:
        """Get status of all chain pipelines"""
        active_pipelines = [name for name, health in self.pipeline_health.items() 
                           if health.status == PipelineStatus.ACTIVE]
        
        total_opportunities = sum(health.opportunities_processed for health in self.pipeline_health.values())
        total_executions = sum(health.executions_completed for health in self.pipeline_health.values())
        total_errors = sum(health.error_count for health in self.pipeline_health.values())
        
        return {
            "manager_status": "running" if self.is_running else "stopped",
            "active_pipelines": active_pipelines,
            "total_pipelines": len(self.chain_pipelines),
            "total_opportunities_processed": total_opportunities,
            "total_executions_completed": total_executions,
            "total_errors": total_errors,
            "pipeline_health": {name: {
                "status": health.status.value,
                "last_heartbeat": health.last_heartbeat.isoformat(),
                "opportunities_processed": health.opportunities_processed,
                "executions_completed": health.executions_completed,
                "error_count": health.error_count
            } for name, health in self.pipeline_health.items()}
        }
    
    async def start_pipeline(self, chain_name: str) -> bool:
        """Start a specific pipeline"""
        try:
            pipeline = self.chain_pipelines.get(chain_name)
            if pipeline and hasattr(pipeline, 'start'):
                await pipeline.start()
                self.pipeline_health[chain_name].status = PipelineStatus.ACTIVE
                logger.info(f"Started {chain_name} pipeline")
                return True
        except Exception as e:
            logger.error(f"Failed to start {chain_name} pipeline: {e}")
            self.pipeline_health[chain_name].status = PipelineStatus.ERROR
        return False
    
    async def stop_pipeline(self, chain_name: str) -> bool:
        """Stop a specific pipeline"""
        try:
            pipeline = self.chain_pipelines.get(chain_name)
            if pipeline and hasattr(pipeline, 'stop'):
                await pipeline.stop()
                self.pipeline_health[chain_name].status = PipelineStatus.INACTIVE
                logger.info(f"Stopped {chain_name} pipeline")
                return True
        except Exception as e:
            logger.error(f"Failed to stop {chain_name} pipeline: {e}")
        return False
    
    async def shutdown(self) -> None:
        """Gracefully shutdown the manager and all pipelines"""
        logger.info("Shutting down Arbitrage Manager...")
        self.is_running = False
        
        # Stop all pipelines
        for chain_name in self.chain_pipelines.keys():
            await self.stop_pipeline(chain_name)
        
        logger.info("Arbitrage Manager shutdown complete")
    
    async def _setup_pipeline_communication(self, chain_name: str, pipeline: Any) -> None:
        """Set up communication callbacks with pipeline service (if supported)"""
        try:
            # Check if pipeline supports callback communication (like arbitrage.py services)
            if hasattr(pipeline, 'add_opportunity_callback'):
                opportunity_callback = self._create_opportunity_callback(chain_name)
                pipeline.add_opportunity_callback(opportunity_callback)
                logger.info(f"Opportunity callback set up for {chain_name} pipeline")
            
            if hasattr(pipeline, 'add_execution_callback'):
                execution_callback = self._create_execution_callback(chain_name)
                pipeline.add_execution_callback(execution_callback)
                logger.info(f"Execution callback set up for {chain_name} pipeline")
            
            # Set telegram notifier if available
            if hasattr(pipeline, 'set_telegram_notifier') and hasattr(self, 'telegram_notifier') and self.telegram_notifier:
                pipeline.set_telegram_notifier(self.telegram_notifier)
                logger.info(f"Telegram notifier set for {chain_name} pipeline")
            
        except Exception as e:
            logger.error(f"Failed to set up communication with {chain_name} pipeline: {e}")
    
    def _create_opportunity_callback(self, chain_name: str):
        """Create opportunity callback for a specific chain pipeline"""
        async def opportunity_callback(opportunity: ArbitrageOpportunity):
            try:
                # Add chain metadata
                opportunity.chain = chain_name
                
                # Update pipeline health metrics
                self.pipeline_health[chain_name].opportunities_processed += 1
                self.pipeline_health[chain_name].last_heartbeat = datetime.now()
                
                # For simple orchestrator, we might just log the opportunity
                # or do basic filtering before letting pipeline handle execution
                logger.debug(f"Opportunity received from {chain_name} pipeline: {opportunity.opportunity_id}")
                
                # Pipeline will handle execution internally
                
            except Exception as e:
                logger.error(f"Error in opportunity callback for {chain_name}: {e}")
                self.pipeline_health[chain_name].error_count += 1
        
        return opportunity_callback
    
    def _create_execution_callback(self, chain_name: str):
        """Create execution callback for a specific chain pipeline"""
        async def execution_callback(opportunity: ArbitrageOpportunity, result: ExecutionResult):
            try:
                # Update pipeline health metrics
                if result.success:
                    self.pipeline_health[chain_name].executions_completed += 1
                    logger.info(f"Execution completed on {chain_name}: {opportunity.opportunity_id} - Profit: ${result.profit_usd}")
                else:
                    self.pipeline_health[chain_name].error_count += 1
                    logger.warning(f"Execution failed on {chain_name}: {opportunity.opportunity_id} - Error: {result.error}")
                
                self.pipeline_health[chain_name].last_heartbeat = datetime.now()
                
            except Exception as e:
                logger.error(f"Error in execution callback for {chain_name}: {e}")
                self.pipeline_health[chain_name].error_count += 1
        
        return execution_callback
    
    def set_telegram_notifier(self, telegram_notifier) -> None:
        """Set telegram notifier for the manager and all pipelines"""
        try:
            self.telegram_notifier = telegram_notifier
            
            # Propagate to all pipelines that support it
            for chain_name, pipeline in self.chain_pipelines.items():
                if hasattr(pipeline, 'set_telegram_notifier'):
                    pipeline.set_telegram_notifier(telegram_notifier)
            
            logger.info("Telegram notifier set for manager and all supporting pipelines")
            
        except Exception as e:
            logger.error(f"Error setting telegram notifier: {e}")
    
    def get_active_chains(self) -> List[str]:
        """Get list of active chain names"""
        return [
            chain_name for chain_name, health in self.pipeline_health.items()
            if health.status == PipelineStatus.ACTIVE
        ]
    
    def get_pipeline_health(self) -> Dict[str, PipelineHealth]:
        """Get health status of all pipelines"""
        return self.pipeline_health.copy()
    
    def get_pipeline_stats(self) -> Dict[str, Dict[str, Any]]:
        """Get statistics for all pipelines"""
        stats = {}
        for chain_name, health in self.pipeline_health.items():
            stats[chain_name] = {
                "status": health.status.value,
                "opportunities_processed": health.opportunities_processed,
                "executions_completed": health.executions_completed,
                "error_count": health.error_count,
                "last_heartbeat": health.last_heartbeat.isoformat() if health.last_heartbeat else None
            }
        return stats
