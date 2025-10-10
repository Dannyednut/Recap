from dex.ethereum_service.engine import EthereumEngine
from dex.ethereum_service.config import EthereumConfig
import asyncio

config = EthereumConfig()
engine = EthereumEngine(config)

async def main():
    await engine.initialize()
    meta = await engine.erc20_helper.get_token_info("0xfFf9976782d46CC05630D1f6eBAb18b2324d6B14")
    print(f"Token Metadata: {meta}")

if __name__ == "__main__":
    asyncio.run(main())