import importlib
import logging
from typing import Dict, Any, Optional, List, Type

# Import base classes
from .shared.base_engine import BaseEngine
from .shared.base_arbitrage import BaseArbitrageStrategy
from .shared.models.chain_models import ChainConfig

logger = logging.getLogger(__name__)

class ChainFactory:
    """Factory for creating chain-specific components"""
    
    # Supported chains and their module paths
    SUPPORTED_CHAINS = {
        "ethereum": "dex.ethereum_service",
        "bsc": "dex.bsc_service",
        # "polygon": "dex.polygon_service",
        # "solana": "dex.solana_service",
        # Add more chains as needed
    }
    
    @classmethod
    def _get_config_class_name(cls, chain_id: str) -> str:
        """Get the correct config class name for a chain"""
        if chain_id == "bsc":
            return "BSCConfig"
        elif chain_id == "ethereum":
            return "EthereumConfig"
        elif chain_id == "polygon":
            return "PolygonConfig"
        elif chain_id == "solana":
            return "SolanaConfig"
        else:
            return f"{chain_id.capitalize()}Config"
    
    @classmethod
    def create_engine(cls, chain_id: str, config: Dict[str, Any]) -> Optional[BaseEngine]:
        """Create a chain-specific engine"""
        try:
            if chain_id not in cls.SUPPORTED_CHAINS:
                logger.error(f"Unsupported chain: {chain_id}")
                return None
            
            # Import the chain-specific module
            module_path = cls.SUPPORTED_CHAINS[chain_id]
            module = importlib.import_module(f"{module_path}.engine")
            
            # Get the engine class
            if chain_id == "bsc":
                engine_class_name = "BSCEngine"
            elif chain_id == "ethereum":
                engine_class_name = "EthereumEngine"
            elif chain_id == "polygon":
                engine_class_name = "PolygonEngine"
            elif chain_id == "solana":
                engine_class_name = "SolanaEngine"
            else:
                engine_class_name = f"{chain_id.capitalize()}Engine"
            
            engine_class = getattr(module, engine_class_name)

            # Create config object
            config_module = importlib.import_module(f"{module_path}.config")
            config_class_name = cls._get_config_class_name(chain_id)
            config_class = getattr(config_module, config_class_name)
            
            # Check if config class needs instantiation or is static
            try:
                # Try to instantiate with config parameters
                chain_config = config_class(**config)
            except TypeError:
                # If it fails, use the class directly (static config)
                chain_config = config_class
            
            # Create and return engine instance
            engine = engine_class(chain_config)
            return engine
            
        except Exception as e:
            logger.error(f"Error creating engine for chain {chain_id}: {e}")
            return None
    
    @classmethod
    def create_arbitrage_strategy(cls, chain_id: str, strategy_type: str, engine: BaseEngine, config: Dict[str, Any], protocol_manager: Any = None, token_discovery: Any = None, contract_executor: Any = None) -> Optional[BaseArbitrageStrategy]:
        """Create a shared arbitrage strategy (now in shared/strategies)"""
        try:
            # Create config object
            module_path = cls.SUPPORTED_CHAINS[chain_id]
            config_module = importlib.import_module(f"{module_path}.config")
            config_class_name = cls._get_config_class_name(chain_id)
            config_class = getattr(config_module, config_class_name)
            
            # Check if config class needs instantiation or is static
            try:
                chain_config = config_class(**config)
            except TypeError:
                chain_config = config_class
            
            # Import shared strategy classes
            if strategy_type == "cross":
                from dex.shared.strategies.cross_arbitrage import CrossArbitrageEngine
                return CrossArbitrageEngine(engine, chain_config, protocol_manager, token_discovery, contract_executor)
            elif strategy_type == "triangular":
                from dex.shared.strategies.triangular_arbitrage import TriangularArbitrageEngine
                return TriangularArbitrageEngine(engine, chain_config, protocol_manager, token_discovery, contract_executor)
            elif strategy_type == "mempool_backrun":
                from dex.shared.strategies.mempool_monitor import MempoolMonitor
                return MempoolMonitor(engine, chain_config, protocol_manager, contract_executor)
            else:
                logger.error(f"Unknown strategy type: {strategy_type}")
                return None
            
        except Exception as e:
            logger.error(f"Error creating {strategy_type} strategy for chain {chain_id}: {e}")
            return None
    
    @classmethod
    def create_mempool_monitor(cls, chain_id: str, engine: BaseEngine, config: Dict[str, Any], protocol_manager: Any = None, contract_executor: Any = None) -> Optional[Any]:
        """Create a shared mempool monitor (now in shared/strategies)"""
        try:
            # Import the shared mempool monitor
            from dex.shared.strategies.mempool_monitor import MempoolMonitor
            
            # Create config object
            module_path = cls.SUPPORTED_CHAINS[chain_id]
            config_module = importlib.import_module(f"{module_path}.config")
            config_class_name = cls._get_config_class_name(chain_id)
            config_class = getattr(config_module, config_class_name)
            
            # Check if config class needs instantiation or is static
            try:
                chain_config = config_class(**config)
            except TypeError:
                chain_config = config_class
            
            # Create and return shared mempool monitor instance
            monitor = MempoolMonitor(engine, chain_config, protocol_manager, contract_executor)
            return monitor
            
        except Exception as e:
            logger.error(f"Error creating mempool monitor for chain {chain_id}: {e}")
            return None
    
    # REMOVED: Flash loan engines are deprecated in the new architecture
    # Flash loan functionality is now handled by ContractExecutor internally
    
    @classmethod
    def create_contract_executor(cls, chain_id: str, engine: BaseEngine, config: Dict[str, Any]) -> Optional[Any]:
        """Create a shared contract executor (now in shared/executors)"""
        try:
            # Import the shared contract executor
            from dex.shared.executors.contract_executor import ContractExecutor
            
            # Create config object
            module_path = cls.SUPPORTED_CHAINS[chain_id]
            config_module = importlib.import_module(f"{module_path}.config")
            config_class_name = cls._get_config_class_name(chain_id)
            config_class = getattr(config_module, config_class_name)
            
            # Check if config class needs instantiation or is static
            try:
                chain_config = config_class(**config)
            except TypeError:
                chain_config = config_class
            
            # Create and return shared contract executor instance
            executor = ContractExecutor(engine, chain_config)
            return executor
            
        except Exception as e:
            logger.error(f"Error creating contract executor for chain {chain_id}: {e}")
            return None
    
    @classmethod
    def create_token_discovery(cls, chain_id: str, engine: BaseEngine, config: Dict[str, Any], adapters: Dict[str, Any] = None) -> Optional[Any]:
        """Create a shared EVM token discovery service (now in shared/)"""
        try:
            # Import the shared token discovery service
            from dex.shared.token_discovery import EVMTokenDiscoveryService
            
            # Create config object
            module_path = cls.SUPPORTED_CHAINS[chain_id]
            config_module = importlib.import_module(f"{module_path}.config")
            config_class_name = cls._get_config_class_name(chain_id)
            config_class = getattr(config_module, config_class_name)
            
            # Check if config class needs instantiation or is static
            try:
                chain_config = config_class(**config)
            except TypeError:
                chain_config = config_class
            
            # Create and return shared token discovery instance
            adapters = adapters or {}
            discovery = EVMTokenDiscoveryService(engine, chain_config, adapters)
            return discovery
            
        except Exception as e:
            logger.error(f"Error creating token discovery for chain {chain_id}: {e}")
            return None
    
    @classmethod
    def create_arbitrage_pipeline(
        cls, 
        chain_id: str,
        engine,
        config,
        protocol_manager,
        contract_executor,
        token_discovery,
        cross_arbitrage,
        triangular_arbitrage,
        mempool_monitor
    ) -> Optional[Any]:
        """Create a chain-specific arbitrage pipeline with all required components"""
        try:
            if chain_id not in cls.SUPPORTED_CHAINS:
                logger.error(f"Unsupported chain: {chain_id}")
                return None
            
            # Create config object
            module_path = cls.SUPPORTED_CHAINS[chain_id]
            config_module = importlib.import_module(f"{module_path}.config")
            config_class_name = cls._get_config_class_name(chain_id)
            config_class = getattr(config_module, config_class_name)

            # Check if config class needs instantiation or is static
            try:
                chain_config = config_class(**config)
            except TypeError:
                chain_config = config_class

            # Import the pipeline module
            module = importlib.import_module(f"{module_path}.arbitrage_pipeline")
            pipeline_class_name = f"{chain_id.capitalize()}ArbitragePipeline"
            # Get the engine class
            if chain_id == "bsc":
                pipeline_class_name = "BSCArbitragePipeline"
            elif chain_id == "ethereum":
                pipeline_class_name = "EthereumArbitragePipeline"
            elif chain_id == "polygon":
                pipeline_class_name = "PolygonArbitragePipeline"
            elif chain_id == "solana":
                pipeline_class_name = "SolanaArbitragePipeline"
            else:
                pipeline_class_name = f"{chain_id.capitalize()}ArbitragePipeline"
                
            pipeline_class = getattr(module, pipeline_class_name)
            
            # Create pipeline with all components
            pipeline = pipeline_class(
                engine=engine,
                config=chain_config,
                protocol_manager=protocol_manager,
                contract_executor=contract_executor,
                token_discovery=token_discovery,
                cross_arbitrage=cross_arbitrage,
                triangular_arbitrage=triangular_arbitrage,
                mempool_monitor=mempool_monitor
            )
            
            logger.info(f"Created {chain_id} arbitrage pipeline with all components")
            return pipeline
            
        except Exception as e:
            logger.error(f"Error creating arbitrage pipeline for chain {chain_id}: {e}")
            return None
    
    @classmethod
    def _create_protocol_manager(cls, chain_id: str, engine: Any, config: Any) -> Optional[Any]:
        try:
            from dex.shared.protocols.protocol_manager import ProtocolManager
            return ProtocolManager(engine, chain_id)
        except ImportError:
            logger.warning(f"No protocol manager found for {chain_id}")
            return None
        
    
    @classmethod
    def _create_token_discovery_for_pipeline(cls, chain_id: str, engine: Any, config: Any, protocol_manager: Any) -> Optional[Any]:
        """Create token discovery service for pipeline"""
        try:
            # Use shared EVMTokenDiscoveryService with protocol manager adapters
            from dex.shared.token_discovery import EVMTokenDiscoveryService
            adapters = protocol_manager.adapters if protocol_manager else {}
            return EVMTokenDiscoveryService(engine, config, adapters)
        except Exception as e:
            logger.error(f"Error creating token discovery for {chain_id}: {e}")
            return None
    
    @classmethod
    def _create_cross_arbitrage_engine(cls, chain_id: str, engine: Any, config: Any, protocol_manager: Any, token_discovery: Any, contract_executor: Any) -> Optional[Any]:
        """Create cross arbitrage engine for pipeline"""
        try:
            # Use shared CrossArbitrageEngine
            from dex.shared.strategies.cross_arbitrage import CrossArbitrageEngine
            return CrossArbitrageEngine(engine, config, protocol_manager, token_discovery, contract_executor)
        except Exception as e:
            logger.error(f"Error creating cross arbitrage engine for {chain_id}: {e}")
            return None
    
    @classmethod
    def _create_triangular_arbitrage_engine(cls, chain_id: str, engine: Any, config: Any, protocol_manager: Any, token_discovery: Any, contract_executor: Any) -> Optional[Any]:
        """Create triangular arbitrage engine for pipeline"""
        try:
            # Use shared TriangularArbitrageEngine
            from dex.shared.strategies.triangular_arbitrage import TriangularArbitrageEngine
            return TriangularArbitrageEngine(engine, config, protocol_manager, token_discovery, contract_executor)
        except Exception as e:
            logger.error(f"Error creating triangular arbitrage engine for {chain_id}: {e}")
            return None
    
    @classmethod
    def _create_mempool_monitor_for_pipeline(cls, chain_id: str, engine: Any, config: Any, protocol_manager: Any, contract_executor: Any) -> Optional[Any]:
        """Create mempool monitor for pipeline"""
        try:
            # Use shared MempoolMonitor
            from dex.shared.strategies.mempool_monitor import MempoolMonitor
            return MempoolMonitor(engine, config, protocol_manager, contract_executor)
        except Exception as e:
            logger.error(f"Error creating mempool monitor for {chain_id}: {e}")
            return None
