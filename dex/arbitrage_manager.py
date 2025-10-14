import asyncio
import logging
from typing import Dict, List, Any, Optional, Callable
from decimal import Decimal
from .chain_factory import ChainFactory
from dataclasses import dataclass
from enum import Enum
from datetime import datetime

# Import enhanced execution decision engine
from .shared.execution_decision import ExecutionDecisionEngine, ExecutionDecision, ExecutionPriority
from .shared.opportunity_stream import OpportunityStreamManager, StreamFilter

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
    
    - Execute strategies (pipelines do that)
    - Manage individual strategy components (pipelines coordinate those)
    - Implement execution modes (pipelines handle internally)
    """
    
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        # Pipeline management
        self.chain_pipelines: Dict[str, Any] = {}
        self.pipeline_health: Dict[str, PipelineHealth] = {}
        
        # Enhanced execution decision engine with mempool priority
        self.execution_engine = ExecutionDecisionEngine({
            "min_profit_usd": "10.0",
            "mempool_min_profit_usd": "5.0",  # Lower threshold for mempool
            "high_profit_threshold": "100.0",
            "max_concurrent_executions": 3,
            "max_mempool_executions": 5,  # Higher limit for mempool
            "mempool_max_delay_ms": 2000,  # 2 seconds for mempool
            "standard_max_delay_ms": 30000  # 30 seconds for standard
        })
        
        # Priority opportunity queues
        self.critical_queue = asyncio.PriorityQueue()  # Mempool opportunities
        self.standard_queue = asyncio.PriorityQueue()  # Regular opportunities
        
        # Execution coordination
        self.execution_semaphore = asyncio.Semaphore(3)  # Max 3 concurrent executions
        self.mempool_semaphore = asyncio.Semaphore(5)    # Max 5 mempool executions
        
        # Real-time opportunity streaming
        self.stream_manager = OpportunityStreamManager()
        self.default_streams = {}
        
        # System state
        self.is_running = False
        
        # Configuration
        self.config = {
            "scan_interval": 30.0,
            "health_check_interval": 60,
            "max_concurrent_pipelines": 5,
            "pipeline_startup_timeout": 120,
            "pipeline_restart_attempts": 3
        }
        
        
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
                # Initialize token discovery in background (non-blocking)
                asyncio.create_task(token_discovery.initialize())
                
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

        # tasks = [asyncio.create_task(pipeline.start()) for pipeline in self.chain_pipelines.values()]
        # await asyncio.gather(*tasks)
    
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
                
                # ENHANCED EXECUTION DECISION WITH MEMPOOL PRIORITY
                decision = await self.execution_engine.evaluate(opportunity)
                
                logger.info(f"Opportunity {opportunity.opportunity_id} from {chain_name}: "
                          f"Priority={decision.priority.name}, Decision={decision.should_execute}, "
                          f"Reason={decision.reason}")
                
                if decision.should_execute:
                    # Queue opportunity based on priority
                    await self._queue_opportunity_for_execution(opportunity, decision)
                else:
                    logger.debug(f"Skipping opportunity {opportunity.opportunity_id}: {decision.reason}")
                
                # Stream opportunity to all active streams (regardless of execution decision)
                await self.stream_manager.broadcast_opportunity(opportunity, decision.priority)
                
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
    
    def get_health(self) -> Dict[str, PipelineHealth]:
        """Get health status of all pipelines"""
        return self.pipeline_health.copy()
    
    def get_stats(self) -> Dict[str, Any]:
        """Get comprehensive statistics for all pipelines and systems"""
        # Pipeline health stats
        pipeline_stats = {}
        for chain_name, health in self.pipeline_health.items():
            pipeline_stats[chain_name] = {
                "status": health.status.value,
                "opportunities_processed": health.opportunities_processed,
                "executions_completed": health.executions_completed,
                "error_count": health.error_count,
                "last_heartbeat": health.last_heartbeat.isoformat() if health.last_heartbeat else None
            }
        
        # Execution engine stats
        execution_stats = self.execution_engine.get_execution_stats() if hasattr(self, 'execution_engine') else {}
        
        # Queue stats
        queue_stats = {
            "critical_queue_size": self.critical_queue.qsize(),
            "standard_queue_size": self.standard_queue.qsize(),
            "execution_semaphore_available": self.execution_semaphore._value,
            "mempool_semaphore_available": self.mempool_semaphore._value
        }
        
        # Cross-chain coordination stats
        cross_chain_stats = {
            "active_cross_chain_opportunities": len(getattr(self, 'cross_chain_opportunities', {})),
            "cross_chain_detected": sum(1 for data in getattr(self, 'cross_chain_opportunities', {}).values() 
                                      if data.get('status') == 'detected')
        }
        
        # Streaming stats
        streaming_stats = {}
        if hasattr(self, 'stream_manager'):
            try:
                streaming_stats = self.stream_manager.get_global_stats()
            except Exception as e:
                streaming_stats = {"error": str(e)}
        
        # Global summary
        total_opportunities = sum(health.opportunities_processed for health in self.pipeline_health.values())
        total_executions = sum(health.executions_completed for health in self.pipeline_health.values())
        total_errors = sum(health.error_count for health in self.pipeline_health.values())
        active_pipelines = len([h for h in self.pipeline_health.values() if h.status == PipelineStatus.ACTIVE])
        
        return {
            "global": {
                "active_pipelines": active_pipelines,
                "total_pipelines": len(self.pipeline_health),
                "total_opportunities_processed": total_opportunities,
                "total_executions_completed": total_executions,
                "total_errors": total_errors,
                "success_rate": (total_executions / max(total_opportunities, 1)) * 100,
                "is_running": self.is_running
            },
            "pipelines": pipeline_stats,
            "execution": execution_stats,
            "queues": queue_stats,
            "cross_chain": cross_chain_stats,
            "streaming": streaming_stats
        }

    async def start(self) -> bool:
        """Start all initialized pipelines"""
        logger.info("Starting all arbitrage pipelines...")
        
        success_count = 0
        for chain_name, pipeline in self.chain_pipelines.items():
            try:
                logger.info(f"Starting {chain_name} pipeline...")
                await pipeline.start()
                logger.info(f"Started {chain_name} arbitrage pipeline")
                success_count += 1
                
                # Update pipeline health status
                if chain_name in self.pipeline_health:
                    self.pipeline_health[chain_name].status = PipelineStatus.ACTIVE
                    self.pipeline_health[chain_name].last_heartbeat = datetime.now()
                    
            except Exception as e:
                logger.error(f"Failed to start {chain_name} pipeline: {e}")
                if chain_name in self.pipeline_health:
                    self.pipeline_health[chain_name].status = PipelineStatus.ERROR
                    self.pipeline_health[chain_name].error_count += 1
                
        logger.info(f"Started {success_count}/{len(self.chain_pipelines)} arbitrage pipelines")
        
        # Start execution coordinators if any pipelines started successfully
        if success_count > 0:
            await self._start_execution_coordinators()
            
            # Initialize default opportunity streams
            await self._initialize_default_streams()
            
            # Start cross-pipeline coordination if multiple chains are active
            if success_count > 1:
                asyncio.create_task(self._coordinate_cross_pipeline_opportunities())
                logger.info("Cross-pipeline opportunity coordination started")
            
            logger.info("Execution coordinators started with enhanced mempool priority")
        
        return success_count > 0  # Return True if at least one pipeline started successfully

    async def stop(self):
        """Stop all running pipelines"""
        logger.info("Stopping all arbitrage pipelines...")
        
        for chain_name, pipeline in self.chain_pipelines.items():
            try:
                if hasattr(pipeline, 'stop'):
                    await pipeline.stop()
                    logger.info(f"Stopped {chain_name} pipeline")
                    
                # Update pipeline health status
                if chain_name in self.pipeline_health:
                    self.pipeline_health[chain_name].status = PipelineStatus.INACTIVE
                    
            except Exception as e:
                logger.error(f"Failed to stop {chain_name} pipeline: {e}")
                
        logger.info("All pipelines stopped")
    
    async def _queue_opportunity_for_execution(self, opportunity: ArbitrageOpportunity, decision: ExecutionDecision):
        """Queue opportunity for execution based on priority."""
        try:
            # Register execution with decision engine
            await self.execution_engine.register_execution(opportunity, decision)
            
            # Priority-based queuing with special handling for mempool
            if decision.is_mempool_opportunity:
                # CRITICAL: Mempool opportunities go to high-priority queue
                priority_value = 0  # Highest priority (lower number = higher priority)
                await self.critical_queue.put((priority_value, opportunity, decision))
                logger.warning(f"CRITICAL: Mempool opportunity {opportunity.opportunity_id} queued for immediate execution")
            else:
                # Standard opportunities use priority-based ordering
                priority_value = 10 - decision.priority.value  # Convert to queue priority
                await self.standard_queue.put((priority_value, opportunity, decision))
                logger.info(f"{opportunity.strategy_type} Opportunity {opportunity.opportunity_id} queued with priority {decision.priority.name}")
            
        except Exception as e:
            logger.error(f"Error queuing opportunity {opportunity.opportunity_id}: {e}")
    
    async def _start_execution_coordinators(self):
        """Start background execution coordination tasks."""
        # Critical mempool execution coordinator (highest priority)
        asyncio.create_task(self._mempool_execution_coordinator())
        
        # Standard execution coordinator
        asyncio.create_task(self._standard_execution_coordinator())
        
        logger.info("Execution coordinators started with mempool priority")
    
    async def _mempool_execution_coordinator(self):
        """Coordinate execution of critical mempool opportunities."""
        logger.info("Mempool execution coordinator started")
        
        while self.is_running:
            try:
                # Wait for critical mempool opportunities
                priority, opportunity, decision = await self.critical_queue.get()
                
                # Execute immediately with mempool semaphore
                async with self.mempool_semaphore:
                    logger.critical(f"EXECUTING MEMPOOL OPPORTUNITY: {opportunity.opportunity_id}")
                    await self._execute_opportunity_with_priority(opportunity, decision)
                
                # Mark task as done
                self.critical_queue.task_done()
                
            except Exception as e:
                logger.error(f"Error in mempool execution coordinator: {e}")
                await asyncio.sleep(0.1)  # Brief pause before retry
    
    async def _standard_execution_coordinator(self):
        """Coordinate execution of standard opportunities."""
        logger.info("Standard execution coordinator started")
        
        while self.is_running:
            try:
                # Wait for standard opportunities
                priority, opportunity, decision = await self.standard_queue.get()
                
                # Execute with standard semaphore
                async with self.execution_semaphore:
                    logger.info(f"Executing opportunity: {opportunity.opportunity_id}")
                    await self._execute_opportunity_with_priority(opportunity, decision)
                
                # Mark task as done
                self.standard_queue.task_done()
                
            except Exception as e:
                logger.error(f"Error in standard execution coordinator: {e}")
                await asyncio.sleep(1)  # Longer pause for standard opportunities
    
    async def _execute_opportunity_with_priority(self, opportunity: ArbitrageOpportunity, decision: ExecutionDecision):
        """Execute opportunity with priority-based resource allocation."""
        start_time = asyncio.get_event_loop().time()
        
        try:
            # Get the appropriate pipeline for this chain
            pipeline = self.chain_pipelines.get(opportunity.chain)
            if not pipeline:
                logger.error(f"No pipeline found for chain {opportunity.chain}")
                return
            
            # Execute with timeout based on priority
            timeout = decision.timing_constraints.get("max_delay_ms", 30000) / 1000.0
            
            result = await asyncio.wait_for(
                pipeline.execute_opportunity(opportunity),
                timeout=timeout
            )
            
            execution_time = asyncio.get_event_loop().time() - start_time
            
            if result.success:
                logger.info(f"✅ Executed {opportunity.opportunity_id} in {execution_time:.2f}s: "
                          f"Profit=${result.profit_usd}")
            else:
                logger.warning(f"❌ Failed {opportunity.opportunity_id} in {execution_time:.2f}s: "
                             f"Error={result.error}")
            
        except asyncio.TimeoutError:
            execution_time = asyncio.get_event_loop().time() - start_time
            logger.error(f"⏰ Timeout executing {opportunity.opportunity_id} after {execution_time:.2f}s")
            
        except Exception as e:
            execution_time = asyncio.get_event_loop().time() - start_time
            logger.error(f"💥 Error executing {opportunity.opportunity_id} after {execution_time:.2f}s: {e}")
            
        finally:
            # Unregister execution
            await self.execution_engine.unregister_execution(
                opportunity.opportunity_id, 
                decision.is_mempool_opportunity
            )
    
    async def _coordinate_cross_pipeline_opportunities(self):
        """Coordinate opportunities across different pipelines for cross-chain arbitrage."""
        logger.info("Starting cross-pipeline opportunity coordination")
        
        # Track opportunities by token pair for cross-chain detection
        self.cross_chain_opportunities = {}
        
        while self.is_running:
            try:
                # Analyze opportunities from all pipelines for cross-chain potential
                await self._analyze_cross_chain_opportunities()
                
                # Clean up stale opportunities
                await self._cleanup_stale_cross_chain_opportunities()
                
                await asyncio.sleep(5)  # Check every 5 seconds
                
            except Exception as e:
                logger.error(f"Error in cross-pipeline coordination: {e}")
                await asyncio.sleep(10)
    
    async def _analyze_cross_chain_opportunities(self):
        """Analyze opportunities across chains for cross-chain arbitrage potential."""
        try:
            # Group opportunities by token pair
            opportunities_by_pair = {}
            
            for chain_name, pipeline in self.chain_pipelines.items():
                if hasattr(pipeline, 'get_current_opportunities'):
                    opportunities = await pipeline.get_current_opportunities()
                    
                    for opp in opportunities:
                        # Create token pair key (normalized)
                        if hasattr(opp, 'tokens_path') and len(opp.tokens_path) >= 2:
                            token_a = opp.tokens_path[0].address.lower()
                            token_b = opp.tokens_path[1].address.lower()
                            pair_key = f"{min(token_a, token_b)}-{max(token_a, token_b)}"
                            
                            if pair_key not in opportunities_by_pair:
                                opportunities_by_pair[pair_key] = []
                            
                            opportunities_by_pair[pair_key].append({
                                'opportunity': opp,
                                'chain': chain_name,
                                'timestamp': datetime.now()
                            })
            
            # Look for cross-chain arbitrage opportunities
            for pair_key, pair_opportunities in opportunities_by_pair.items():
                if len(pair_opportunities) > 1:
                    await self._evaluate_cross_chain_arbitrage(pair_key, pair_opportunities)
                    
        except Exception as e:
            logger.error(f"Error analyzing cross-chain opportunities: {e}")
    
    async def _evaluate_cross_chain_arbitrage(self, pair_key: str, opportunities: List[Dict]):
        """Evaluate potential cross-chain arbitrage between opportunities."""
        try:
            # Sort by profit to find best opportunities on each chain
            opportunities.sort(key=lambda x: x['opportunity'].net_profit_usd, reverse=True)
            
            # Look for profitable cross-chain combinations
            for i, opp1 in enumerate(opportunities):
                for opp2 in opportunities[i+1:]:
                    if opp1['chain'] != opp2['chain']:  # Different chains
                        # Calculate potential cross-chain profit
                        price_diff = abs(opp1['opportunity'].buy_price - opp2['opportunity'].sell_price)
                        
                        if price_diff > 0.01:  # Significant price difference
                            logger.info(f"Cross-chain opportunity detected: {pair_key} "
                                      f"between {opp1['chain']} and {opp2['chain']} "
                                      f"(price diff: {price_diff:.4f})")
                            
                            # Create cross-chain opportunity notification
                            await self._notify_cross_chain_opportunity(pair_key, opp1, opp2)
                            
        except Exception as e:
            logger.error(f"Error evaluating cross-chain arbitrage for {pair_key}: {e}")
    
    async def _notify_cross_chain_opportunity(self, pair_key: str, opp1: Dict, opp2: Dict):
        """Notify about potential cross-chain arbitrage opportunity."""
        try:
            # Log the cross-chain opportunity
            logger.warning(f"🌉 CROSS-CHAIN ARBITRAGE DETECTED: {pair_key}")
            logger.warning(f"   Chain 1: {opp1['chain']} - Profit: ${opp1['opportunity'].net_profit_usd}")
            logger.warning(f"   Chain 2: {opp2['chain']} - Profit: ${opp2['opportunity'].net_profit_usd}")
            
            # Store for potential coordination
            coordination_key = f"{opp1['chain']}-{opp2['chain']}-{pair_key}"
            self.cross_chain_opportunities[coordination_key] = {
                'pair_key': pair_key,
                'opportunities': [opp1, opp2],
                'detected_at': datetime.now(),
                'status': 'detected'
            }
            
        except Exception as e:
            logger.error(f"Error notifying cross-chain opportunity: {e}")
    
    async def _cleanup_stale_cross_chain_opportunities(self):
        """Clean up stale cross-chain opportunity tracking."""
        try:
            current_time = datetime.now()
            stale_keys = []
            
            for key, data in self.cross_chain_opportunities.items():
                # Remove opportunities older than 2 minutes
                if (current_time - data['detected_at']).total_seconds() > 120:
                    stale_keys.append(key)
            
            for key in stale_keys:
                del self.cross_chain_opportunities[key]
                
            if stale_keys:
                logger.debug(f"Cleaned up {len(stale_keys)} stale cross-chain opportunities")
                
        except Exception as e:
            logger.error(f"Error cleaning up cross-chain opportunities: {e}")
    
    def get_cross_chain_stats(self) -> Dict[str, Any]:
        """Get cross-chain coordination statistics."""
        return {
            'active_cross_chain_opportunities': len(self.cross_chain_opportunities),
            'execution_stats': self.execution_engine.get_execution_stats(),
            'pipeline_health': {
                chain: {
                    'status': health.status.value,
                    'opportunities_processed': health.opportunities_processed,
                    'error_count': health.error_count
                }
                for chain, health in self.pipeline_health.items()
            }
        }
    
    async def _initialize_default_streams(self):
        """Initialize default opportunity streams for common use cases."""
        try:
            # Create default streams
            self.default_streams = self.stream_manager.create_default_streams()
            
            # Start stream cleanup task
            asyncio.create_task(self._stream_cleanup_task())
            
            logger.info(f"Initialized {len(self.default_streams)} default opportunity streams")
            
        except Exception as e:
            logger.error(f"Error initializing default streams: {e}")
    
    async def _stream_cleanup_task(self):
        """Background task to clean up inactive streams."""
        while self.is_running:
            try:
                await self.stream_manager.cleanup_inactive_streams(max_age_hours=24.0)
                await asyncio.sleep(3600)  # Clean up every hour
                
            except Exception as e:
                logger.error(f"Error in stream cleanup task: {e}")
                await asyncio.sleep(600)  # Wait 10 minutes on error
    
    def create_custom_stream(self, stream_id: str, filters: set = None, 
                           min_profit_usd: float = 0.0, chains: set = None):
        """Create a custom opportunity stream with specific filters."""
        try:
            return self.stream_manager.create_stream(
                stream_id=stream_id,
                filters=filters or {StreamFilter.ALL},
                min_profit_usd=min_profit_usd,
                chains=chains or set()
            )
        except Exception as e:
            logger.error(f"Error creating custom stream {stream_id}: {e}")
            return None
    
    def get_stream(self, stream_id: str):
        """Get an existing stream by ID."""
        return self.stream_manager.get_stream(stream_id)
    
    def remove_stream(self, stream_id: str) -> bool:
        """Remove a stream by ID."""
        return self.stream_manager.remove_stream(stream_id)
    
    def get_streaming_stats(self) -> Dict[str, Any]:
        """Get comprehensive streaming statistics."""
        return {
            **self.stream_manager.get_global_stats(),
            'cross_chain_stats': self.get_cross_chain_stats(),
            'execution_stats': self.execution_engine.get_execution_stats()
        }
