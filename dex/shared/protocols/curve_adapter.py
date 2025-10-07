import logging
from typing import Dict, List, Optional, Tuple, Any

from ...shared.interfaces.unified_adapter_interface import BaseDexAdapter
from ...shared.network_config import NetworkConfig
from ...shared.abi_fetcher import get_contract_abi_with_fallback, get_contract_abi
from ...shared.models.arbitrage_models import DexPair

logger = logging.getLogger(__name__)

class CurveAdapter(BaseDexAdapter):
    def __init__(self, engine, chain, dex_name="curve"):
        super().__init__(engine, chain, dex_name)

        cfg = NetworkConfig.get_all_configs()[chain]
        dex_cfg = cfg["dexes"][dex_name]
        self.registry_address = dex_cfg['registry_address']
        self.registry_abi = None
        self.pool_abi = None
        self.registry = None
        self._initialized = False

    async def initialize(self):
        if self._initialized:
            return self._initialized
        
        try:
            cfg = NetworkConfig.is_mainnet()
            network = "mainnet" if cfg else "testnet"

            self.registry_abi = get_contract_abi_with_fallback(self.chain, network, self.registry_address, "curve_registry")
            self.address_provider_abi = get_contract_abi_with_fallback(self.chain, network, self.registry_address, "curve_address_provider")
            self.pool_abi = get_contract_abi_with_fallback(self.chain, network, "0x0000000000000000000000000000000000000000", "curve_pool")
        except Exception as e:
            logger.error(f"Error initializing {self.protocol_name}, using fallback ABIs: {e}")
            self.registry_abi = get_contract_abi("curve_registry")
            self.address_provider_abi = get_contract_abi("curve_address_provider")
            self.pool_abi = get_contract_abi("curve_pool")

        address_provider = self.w3.eth.contract(
            address=self.w3.to_checksum_address(self.registry_address),
            abi=get_contract_abi("curve_address_provider")
        )
        registry_addr = await address_provider.functions.get_registry().call()
        self.registry = self.w3.eth.contract(
            address=self.w3.to_checksum_address(registry_addr),
            abi=self.registry_abi,
        )

        self._initialized = True
        logger.info(f"{self.protocol_name} adapter initialized")

    async def get_all_pools(self) -> List[DexPair]:
        pool_count = await self.registry.functions.pool_count().call()
        pairs = []
        for i in range(pool_count):
            pool = await self.registry.functions.pool_list(i).call()
            coins = await self.registry.functions.get_coins(pool).call()
            coins = [c for c in coins if c != "0x0000000000000000000000000000000000000000"]

            pairs.append(DexPair(
                dex_name=self.name,
                address=self.w3.to_checksum_address(pool),
                token0=self.w3.to_checksum_address(coins[0]) if len(coins) > 0 else None,
                token1=self.w3.to_checksum_address(coins[1]) if len(coins) > 1 else None,
                extra={"tokens": coins}
            ))
        return pairs

    async def get_quote(self, pool_address: str, token_in: str, token_out: str, amount_in: int) -> int:
        pool = self.w3.eth.contract(address=pool_address, abi=self.pool_abi)
        coins = await self.registry.functions.get_coins(pool_address).call()
        idx_in, idx_out = None, None
        for idx, addr in enumerate(coins):
            if int(addr, 16) == 0:
                continue
            chk = self.w3.to_checksum_address(addr)
            if chk.lower() == token_in.lower():
                idx_in = idx
            if chk.lower() == token_out.lower():
                idx_out = idx
        if idx_in is None or idx_out is None:
            raise ValueError("Tokens not in pool")
        return await pool.functions.get_dy(idx_in, idx_out, amount_in).call()
    
    async def get_pair_address(self, tokenA: str, tokenB: str) -> Optional[str]:
        pool_count = await self.registry.functions.pool_count().call()
        for i in range(pool_count):
            pool = await self.registry.functions.pool_list(i).call()
            coins = await self.registry.functions.get_coins(pool).call()
            if tokenA in coins and tokenB in coins:
                return pool
        return None

    async def get_amounts_out(self, pool: str, token_in: str, token_out: str, amount_in: int) -> int:
        pool_contract = self.w3.eth.contract(address=pool, abi=self.pool_abi)
        coins = await self.registry.functions.get_coins(pool).call()
        i, j = coins.index(token_in), coins.index(token_out)
        return await pool_contract.functions.get_dy(i, j, amount_in).call()

    async def get_amounts_in(self, pool: str, token_in: str, token_out: str, amount_out: int) -> int:
        pool_contract = self.w3.eth.contract(address=pool, abi=self.pool_abi)
        coins = await self.registry.functions.get_coins(pool).call()
        i, j = coins.index(token_in), coins.index(token_out)
        return await pool_contract.functions.get_dx(i, j, amount_out).call()

    async def get_liquidity_info(self, pool: str) -> Dict[str, Any]:
        pool_contract = self.w3.eth.contract(address=pool, abi=self.pool_abi)
        balances = await pool_contract.functions.get_balances().call()
        coins = await self.registry.functions.get_coins(pool).call()
        return {
            "pool": pool,
            "coins": coins,
            "balances": dict(zip(coins, balances))
        }

    async def estimate_swap_cost(self, pool: str, token_in: str, token_out: str, amount_in: int) -> int:
        pool_contract = self.w3.eth.contract(address=pool, abi=self.pool_abi)
        coins = await self.registry.functions.get_coins(pool).call()
        i, j = coins.index(token_in), coins.index(token_out)
        gas_estimate = await pool_contract.functions.exchange(i, j, amount_in, 0).estimate_gas({
            "from": self.w3.eth.default_account
        })
        return gas_estimate

    async def execute_swap(self, pool: str, token_in: str, token_out: str, amount_in: int, min_out: int, from_address: str):
        pool_contract = self.w3.eth.contract(address=pool, abi=self.pool_abi)
        coins = await self.registry.functions.get_coins(pool).call()
        i, j = coins.index(token_in), coins.index(token_out)
        tx = pool_contract.functions.exchange(i, j, amount_in, min_out).build_transaction({
            "from": from_address,
            "nonce": await self.w3.eth.get_transaction_count(from_address),
            "gas": 500000,
            "gasPrice": await self.w3.eth.gas_price
        })

        # Send transaction (in production, this would be signed and sent)
        # For now, return the transaction data
        return {
            "success": True,
            "transaction": tx,
            "path": [token_in, token_out],
            "estimated_gas": tx['gas'],
            "protocol": "curve"
        }
        # signed = self.w3.eth.account.sign_transaction(tx, private_key)
        # tx_hash = await self.w3.eth.send_raw_transaction(signed.rawTransaction)
        # return tx_hash.hex()
