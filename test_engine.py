from dex.ethereum_service.engine import EthereumEngine
from dex.ethereum_service.config import EthereumConfig
from dex.shared.protocols.uniswap_v3_adapter import UniswapV3Adapter
from dex.shared.protocols.uniswap_v2_adapter import UniswapV2Adapter
from dex.shared.strategies.triangular_arbitrage import TriangularArbitrageEngine
from dex.shared.protocols.protocol_manager import ProtocolManager
from dex.shared.token_discovery import EVMTokenDiscoveryService
from dex.shared.executors.contract_executor import ContractExecutor
import asyncio
from decimal import Decimal

config = EthereumConfig()
engine = EthereumEngine(config)

async def helper_test():
    await engine.initialize()
    meta = await engine.erc20_helper.get_token_info("0xfFf9976782d46CC05630D1f6eBAb18b2324d6B14")
    print(f"Token Metadata: {meta}")


class AdapterTest:
    def __init__(self, engine):
        self.engine = engine
        self.adapterV3 = UniswapV3Adapter(self.engine, config.CHAIN_NAME, "uniswap_v3")
        self.adapterV2 = UniswapV2Adapter(self.engine, config.CHAIN_NAME, "uniswap_v2")

    async def test_get_token_decimals(self):
        await self.adapterV3.initialize()
        decimals = await self.adapterV3.get_token_decimals("0xfFf9976782d46CC05630D1f6eBAb18b2324d6B14")
        print(f"Token Decimals: {decimals}")

    async def test_get_pool_address(self):
        await self.adapterV3.initialize()
        pool_address = await self.adapterV3.get_pool_address("0xFa60D973F7642B748046464e165A65B7323b0DEE","0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984",10000)
        print(f"Pool Address: {pool_address}")

    async def test_get_pools_for_tokens(self):
        await self.adapterV3.initialize()
        tokens = ["0xfFf9976782d46CC05630D1f6eBAb18b2324d6B14","0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984"]
        pools = await self.adapterV3.get_pools_for_tokens(tokens)
        print(f"Pools: {pools}")

    async def test_make_dexpair_task(self):
        await self.adapterV3.initialize()
        dexpair = await self.adapterV3._make_dexpair_task("0xfFf9976782d46CC05630D1f6eBAb18b2324d6B14","0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984",10000)
        print(f"Dexpair: {dexpair}")

    async def test_get_pool_info(self):
        await self.adapterV3.initialize()
        info = await self.adapterV3._get_pool_info("0x224Cc4e5b50036108C1d862442365054600c260C")
        print(f"Pool Info: {info}")

    async def test_decode_swap(self):
        await self.adapterV3.initialize()
        tx = await self.engine.get_transaction("0x6455d216b0c1897ad93551784d4835507d61cc79730bce8bf1d5ef290cbcd9d9")
        swap_info = await self.adapterV3.decode_swap(tx['input'])
        print(f"Swap Info: {swap_info}")

    async def test_decode_swap_v2(self):
        await self.adapterV2.initialize()
        tx = await self.engine.get_transaction("0xd0e9aa8e096e65166624bfc59268d615e8cbde11eadff3920996f341312cde1b")
        swap_info = self.adapterV2.decode_swap(tx)
        if swap_info:
            print(f"Swap Info: {swap_info}")
        else:
            print("No swap info found")
    
    async def test_get_token_decimals_v2(self):
        await self.adapterV2.initialize()
        decimals = await self.adapterV2.get_token_decimals("0xfFf9976782d46CC05630D1f6eBAb18b2324d6B14")
        print(f"Token Decimals: {decimals}")

    
class TriangularArbitrageTest:
    def __init__(self, engine):
        self.engine = engine
        self.adapterV2 = UniswapV2Adapter(self.engine, config.CHAIN_NAME, "uniswap_v2")
        self.adapterV3 = UniswapV3Adapter(self.engine, config.CHAIN_NAME, "uniswap_v3")
        self.adapter_config = {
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
            }
        }
        self.protocol_manager = ProtocolManager(self.engine, config.CHAIN_NAME, self.adapter_config)
        self.token_discovery = None
        self.contract_executor = ContractExecutor(self.engine, config)
        self.triangular_arbitrage_engine = TriangularArbitrageEngine(
            self.engine, 
            config, 
            self.protocol_manager, 
            self.token_discovery, 
            self.contract_executor
        )

    async def test_initialize(self):
        await self.protocol_manager.initialize()
        self.token_discovery = EVMTokenDiscoveryService(self.engine, config, self.protocol_manager.adapters)
        await self.token_discovery.initialize()
        self.triangular_arbitrage_engine.token_discovery = self.token_discovery
        await self.triangular_arbitrage_engine.initialize()
        print(f"Triangular Arbitrage Engine initialized.")

    async def test_discover_all_adapter_paths(self):
        await self.triangular_arbitrage_engine._discover_all_adapter_paths()
        print(f"Discover All Adapter Paths: {self.triangular_arbitrage_engine.paths_by_dex}")

async def main():
    await engine.initialize()
    # triangular_arbitrage_test = TriangularArbitrageTest(engine)
    # await triangular_arbitrage_test.test_initialize()
    # await triangular_arbitrage_test.test_discover_all_adapter_paths()
    adapter_test = AdapterTest(engine)
    # await adapter_test.test_get_token_decimals()
    # await adapter_test.test_get_pool_address()
    # await adapter_test.test_get_pools_for_tokens()
    # await adapter_test.test_make_dexpair_task()
    # await adapter_test.test_get_pool_info()
    # await adapter_test.test_decode_swap()
    await adapter_test.test_get_token_decimals_v2()

if __name__ == "__main__":
    # asyncio.run(main())
    asyncio.run(main())