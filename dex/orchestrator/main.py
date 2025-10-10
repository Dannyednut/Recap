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
sys.path.append(os.path.join(os.path.dirname(__file__), '..', 'shared'))
from ..shared.models.arbitrage_models import ArbitrageOpportunity, ExecutionResult

# Orchestrator components
from .service_registry import ServiceRegistry
from .opportunity_agregator import OpportunityAggregator
from .execution_coordinator import ExecutionCoordinator

logger = logging.getLogger(__name__)

class ChainStatus(Enum):
    ACTIVE = "active"
    INACTIVE = "inactive" 
    MAINTENANCE = "maintenance"
    ERROR = "error"

@dataclass
class ServiceHealth:
    """Health status of a blockchain service"""
    chain: str
    status: ChainStatus
    last_heartbeat: datetime
    opportunities_scanned: int
    executions_completed: int
    error_count: int

class DEXArbitrageOrchestrator:
    """Advanced orchestrator managing arbitrage.py services across multiple chains
    
    PROPER ORCHESTRATOR ROLE:
    - Manages arbitrage.py services (EthereumArbitrageService, BSCArbitrageService, etc.)
    - Each arbitrage.py service coordinates its own strategies internally
    - Orchestrator coordinates SERVICES, not strategies
    
    RESPONSIBILITIES:
    1. Service Lifecycle: Start/stop/monitor arbitrage.py services
    2. Cross-Chain Coordination: Aggregate opportunities from all services
    3. Resource Management: Allocate resources between services
    4. Health Monitoring: Monitor service health and performance
    5. Opportunity Distribution: Route opportunities to appropriate services
    
    DOES NOT:
    - Execute strategies (services do that)
    - Manage individual strategy components (services coordinate those)
    - Implement execution modes (services handle internally)
    """
    
    def __init__(self):
        # Core orchestrator components
        self.service_registry = ServiceRegistry()
        self.opportunity_aggregator = OpportunityAggregator()
        self.execution_coordinator = ExecutionCoordinator()
        
        # Service management
        self.blockchain_services: Dict[str, Any] = {}
        self.service_health: Dict[str, ServiceHealth] = {}
        
        # System state
        self.is_running = False
        
        # Service coordination configuration
        self.config = {
            "scan_interval": 10.0,  # Service opportunity aggregation interval
            "health_check_interval": 60,  # Service health check interval
            "max_concurrent_services": 5,  # Max concurrent services
            "service_startup_timeout": 120,  # Service initialization timeout
            "cross_chain_analysis_interval": 30,  # Cross-chain opportunity analysis
            "service_restart_attempts": 3,  # Service restart attempts on failure
            "opportunity_aggregation_limit": 100,  # Max opportunities to aggregate per scan
            "service_coordination_timeout": 60  # Service coordination timeout
        }
    
    async def initialize(self) -> None:
        """Initialize orchestrator and all blockchain services"""
        try:
            logger.info("Initializing DEX Arbitrage Orchestrator...")
            
            # Initialize orchestrator components
            await self.service_registry.initialize()
            await self.opportunity_aggregator.initialize()
            await self.execution_coordinator.initialize()
            
            # Initialize blockchain services
            await self._initialize_blockchain_services()
            
            # Start orchestrator background tasks
            asyncio.create_task(self._service_coordinator())
            asyncio.create_task(self._health_monitor())
            asyncio.create_task(self._cross_chain_analyzer())
            
            self.is_running = True
            logger.info("DEX Arbitrage Orchestrator initialized successfully")
            
        except Exception as e:
            logger.error(f"Failed to initialize orchestrator: {e}")
            raise
    
    async def _initialize_blockchain_services(self) -> None:
        """Initialize all available blockchain services"""
        services_to_init = []
        
        # Try to import arbitrage.py services
        try:
            from ..ethereum_service.arbitrage import EthereumArbitrageService
            services_to_init.append(("ethereum", EthereumArbitrageService))
        except ImportError:
            logger.warning("Ethereum arbitrage service not available")
        
        try:
            from ..bsc_service.arbitrage import BSCArbitrageService
            services_to_init.append(("bsc", BSCArbitrageService))
        except ImportError:
            logger.warning("BSC arbitrage service not available")
        
        try:
            from ..polygon_service.arbitrage import PolygonArbitrageService
            services_to_init.append(("polygon", PolygonArbitrageService))
        except ImportError:
            logger.warning("Polygon arbitrage service not available")
        
        # Initialize each service
        for chain_name, service_class in services_to_init:
            try:
                logger.info(f"Initializing {chain_name} arbitrage service...")
                service = service_class()
                await service.initialize()
                
                # Set up communication with service
                await self._setup_service_communication(chain_name, service)
                
                # Register service
                self.blockchain_services[chain_name] = service
                self.service_health[chain_name] = ServiceHealth(
                    chain=chain_name,
                    status=ChainStatus.ACTIVE,
                    last_heartbeat=datetime.now(),
                    opportunities_scanned=0,
                    executions_completed=0,
                    error_count=0
                )
                
                await self.service_registry.register_service(chain_name, service)
                logger.info(f"{chain_name} arbitrage service initialized successfully")
                
            except Exception as e:
                logger.error(f"Failed to initialize {chain_name} service: {e}")
                self.service_health[chain_name] = ServiceHealth(
                    chain=chain_name,
                    status=ChainStatus.ERROR,
                    last_heartbeat=datetime.now(),
                    opportunities_scanned=0,
                    executions_completed=0,
                    error_count=1
                )
    
    async def _service_coordinator(self) -> None:
        """Main service coordination loop"""
        logger.info("Starting service coordinator...")
        
        while self.is_running:
            try:
                # Aggregate opportunities from all active services
                all_opportunities = []
                
                # With callback-based communication, we don't need to actively scan
                # Services will notify us via callbacks when opportunities are found
                # This loop now just maintains service health checks
                
                for chain_name, service in self.blockchain_services.items():
                    if self.service_health[chain_name].status == ChainStatus.ACTIVE:
                        try:
                            # Just update heartbeat - opportunities come via callbacks
                            self.service_health[chain_name].last_heartbeat = datetime.now()
                            
                        except Exception as e:
                            logger.error(f"Error in service coordinator for {chain_name}: {e}")
                            self.service_health[chain_name].error_count += 1
                
                await asyncio.sleep(self.config["scan_interval"])
                
            except Exception as e:
                logger.error(f"Error in service coordinator: {e}")
                await asyncio.sleep(self.config["scan_interval"])
    
    # Removed: _distribute_opportunities_to_services
    # With callback-based communication, opportunities are processed immediately when received
    
    async def _health_monitor(self) -> None:
        """Monitor health of all blockchain services"""
        while self.is_running:
            try:
                for chain_name, service in self.blockchain_services.items():
                    try:
                        # Check if service is responsive
                        if hasattr(service, 'get_health_status'):
                            health = await service.get_health_status()
                            if health.get('status') == 'healthy':
                                self.service_health[chain_name].status = ChainStatus.ACTIVE
                            else:
                                self.service_health[chain_name].status = ChainStatus.ERROR
                        else:
                            # Basic health check - see if service is initialized
                            if hasattr(service, 'is_initialized') and service.is_initialized:
                                self.service_health[chain_name].status = ChainStatus.ACTIVE
                            else:
                                self.service_health[chain_name].status = ChainStatus.ERROR
                                
                    except Exception as e:
                        logger.error(f"Health check failed for {chain_name}: {e}")
                        self.service_health[chain_name].status = ChainStatus.ERROR
                        self.service_health[chain_name].error_count += 1
                
                await asyncio.sleep(self.config["health_check_interval"])
                
            except Exception as e:
                logger.error(f"Error in health monitor: {e}")
                await asyncio.sleep(self.config["health_check_interval"])
    
    async def _cross_chain_analyzer(self) -> None:
        """Analyze cross-chain arbitrage opportunities"""
        while self.is_running:
            try:
                # This would analyze opportunities across different chains
                # For now, just log that cross-chain analysis is running
                active_chains = [name for name, health in self.service_health.items() 
                               if health.status == ChainStatus.ACTIVE]
                
                if len(active_chains) > 1:
                    logger.debug(f"Cross-chain analysis: {len(active_chains)} active chains")
                
                await asyncio.sleep(self.config["cross_chain_analysis_interval"])
                
            except Exception as e:
                logger.error(f"Error in cross-chain analyzer: {e}")
                await asyncio.sleep(self.config["cross_chain_analysis_interval"])
    
    async def get_system_health(self) -> Dict[str, Any]:
        """Get overall system health status"""
        active_services = [name for name, health in self.service_health.items() 
                          if health.status == ChainStatus.ACTIVE]
        
        total_opportunities = sum(health.opportunities_scanned for health in self.service_health.values())
        total_executions = sum(health.executions_completed for health in self.service_health.values())
        total_errors = sum(health.error_count for health in self.service_health.values())
        
        return {
            "orchestrator_status": "running" if self.is_running else "stopped",
            "active_services": active_services,
            "total_services": len(self.blockchain_services),
            "total_opportunities_scanned": total_opportunities,
            "total_executions_completed": total_executions,
            "total_errors": total_errors,
            "service_health": {name: {
                "status": health.status.value,
                "last_heartbeat": health.last_heartbeat.isoformat(),
                "opportunities_scanned": health.opportunities_scanned,
                "executions_completed": health.executions_completed,
                "error_count": health.error_count
            } for name, health in self.service_health.items()}
        }
    
    async def start_service(self, chain_name: str) -> bool:
        """Start a specific blockchain service"""
        try:
            service = self.blockchain_services.get(chain_name)
            if service and hasattr(service, 'start'):
                await service.start()
                self.service_health[chain_name].status = ChainStatus.ACTIVE
                logger.info(f"Started {chain_name} service")
                return True
        except Exception as e:
            logger.error(f"Failed to start {chain_name} service: {e}")
            self.service_health[chain_name].status = ChainStatus.ERROR
        return False
    
    async def stop_service(self, chain_name: str) -> bool:
        """Stop a specific blockchain service"""
        try:
            service = self.blockchain_services.get(chain_name)
            if service and hasattr(service, 'stop'):
                await service.stop()
                self.service_health[chain_name].status = ChainStatus.INACTIVE
                logger.info(f"Stopped {chain_name} service")
                return True
        except Exception as e:
            logger.error(f"Failed to stop {chain_name} service: {e}")
        return False
    
    async def shutdown(self) -> None:
        """Gracefully shutdown the orchestrator and all services"""
        logger.info("Shutting down DEX Arbitrage Orchestrator...")
        self.is_running = False
        
        # Stop all blockchain services
        for chain_name in self.blockchain_services.keys():
            await self.stop_service(chain_name)
        
        logger.info("DEX Arbitrage Orchestrator shutdown complete")
    
    async def _setup_service_communication(self, chain_name: str, service: Any) -> None:
        """Set up communication callbacks with arbitrage service"""
        try:
            # Set up opportunity callback - service will notify us when opportunities are found
            opportunity_callback = self._create_opportunity_callback(chain_name)
            service.add_opportunity_callback(opportunity_callback)
            
            # Set up execution callback - service will notify us when executions complete
            execution_callback = self._create_execution_callback(chain_name)
            service.add_execution_callback(execution_callback)
            
            # Set telegram notifier if available
            if hasattr(self, 'telegram_notifier') and self.telegram_notifier:
                service.set_telegram_notifier(self.telegram_notifier)
            
            logger.info(f"Communication callbacks set up for {chain_name} service")
            
        except Exception as e:
            logger.error(f"Failed to set up communication with {chain_name} service: {e}")
    
    def _create_opportunity_callback(self, chain_name: str):
        """Create opportunity callback for a specific chain service"""
        async def opportunity_callback(opportunity: ArbitrageOpportunity):
            try:
                # Add chain metadata
                opportunity.chain = chain_name
                
                # Update service health metrics
                self.service_health[chain_name].opportunities_scanned += 1
                self.service_health[chain_name].last_heartbeat = datetime.now()
                
                # Process opportunity through aggregator
                processed_opportunities = await self.opportunity_aggregator.process_opportunities([opportunity])
                
                # If opportunity passes aggregator filters, coordinate execution
                if processed_opportunities:
                    for processed_opp in processed_opportunities:
                        await self._coordinate_opportunity_execution(chain_name, processed_opp)
                
                logger.debug(f"Processed opportunity callback from {chain_name}: {opportunity.opportunity_id}")
                
            except Exception as e:
                logger.error(f"Error in opportunity callback for {chain_name}: {e}")
                self.service_health[chain_name].error_count += 1
        
        return opportunity_callback
    
    def _create_execution_callback(self, chain_name: str):
        """Create execution callback for a specific chain service"""
        async def execution_callback(opportunity: ArbitrageOpportunity, result: ExecutionResult):
            try:
                # Update service health metrics
                if result.success:
                    self.service_health[chain_name].executions_completed += 1
                    logger.info(f"Execution completed on {chain_name}: {opportunity.opportunity_id} - Profit: ${result.profit_usd}")
                else:
                    self.service_health[chain_name].error_count += 1
                    logger.warning(f"Execution failed on {chain_name}: {opportunity.opportunity_id} - Error: {result.error}")
                
                self.service_health[chain_name].last_heartbeat = datetime.now()
                
                # Could add additional orchestrator-level processing here
                # e.g., cross-chain opportunity analysis, performance tracking, etc.
                
            except Exception as e:
                logger.error(f"Error in execution callback for {chain_name}: {e}")
                self.service_health[chain_name].error_count += 1
        
        return execution_callback
    
    async def _coordinate_opportunity_execution(self, chain_name: str, opportunity: ArbitrageOpportunity) -> None:
        """Coordinate execution of a processed opportunity"""
        try:
            service = self.blockchain_services.get(chain_name)
            if service and self.service_health[chain_name].status == ChainStatus.ACTIVE:
                # Use execution coordinator to handle the execution
                result = await self.execution_coordinator.execute_opportunity(service, opportunity)
                
                # The execution callback will be triggered by the service automatically
                # so we don't need to do additional processing here
                
            else:
                logger.warning(f"Cannot execute opportunity on {chain_name}: service not available or inactive")
                
        except Exception as e:
            logger.error(f"Error coordinating execution on {chain_name}: {e}")
            self.service_health[chain_name].error_count += 1
    
    def set_telegram_notifier(self, telegram_notifier) -> None:
        """Set telegram notifier for the orchestrator and all services"""
        try:
            self.telegram_notifier = telegram_notifier
            
            # Propagate to all services
            for chain_name, service in self.blockchain_services.items():
                service.set_telegram_notifier(telegram_notifier)
            
            logger.info("Telegram notifier set for orchestrator and all services")
            
        except Exception as e:
            logger.error(f"Error setting telegram notifier: {e}")
