"""
Upgraded Universal MEV Relay module that uses a consistent MEVBundle interface and integrates FlashbotsRelay.
- Provides BaseMEVRelay and chain-specific relays (BSC/Polygon/Solana simplified) and a factory.
- Uses MEVBundle dataclass as the canonical input for submit_bundle across all relays.
- FlashbotsRelay is imported and adapted to the submit_bundle interface.
"""

import asyncio
import logging
import aiohttp
from typing import Dict, Any, Optional, List
from abc import ABC, abstractmethod
from dataclasses import dataclass
import time

from web3 import AsyncWeb3

logger = logging.getLogger(__name__)


@dataclass
class MEVBundle:
    transactions: List[str]
    target_block: int
    chain_id: int
    priority_fee: int = 0
    max_fee: int = 0
    bundle_type: str = "generic"
    min_timestamp: Optional[int] = None
    max_timestamp: Optional[int] = None


class BaseMEVRelay(ABC):
    def __init__(self, w3: AsyncWeb3, private_key: str, chain_id: int):
        self.w3 = w3
        self.chain_id = chain_id
        self.private_key = private_key

    @abstractmethod
    async def submit_bundle(self, bundle: MEVBundle) -> Optional[Any]:
        pass

    @abstractmethod
    async def simulate_bundle(self, bundle: MEVBundle) -> Dict[str, Any]:
        pass


# For brevity, BSC/Polygon/Solana implementations are kept minimal and consistent with interface.
class BSCMEVRelay(BaseMEVRelay):
    RELAY_URLS = [
        "https://rpc.48.club",
        "https://bsc-mev.48.club/relay"
    ]

    VALIDATOR_ENDPOINTS = [
        "https://bsc-dataseed1.binance.org",
        "https://bsc-dataseed2.binance.org",
        "https://bsc-dataseed3.binance.org",
        "https://bsc-dataseed4.binance.org"
    ]

    def __init__(self, w3: AsyncWeb3, private_key: str):
        super().__init__(w3, private_key, 56)
        self.use_48club = True
        
    async def submit_bundle(self, bundle: MEVBundle) -> Optional[str]:
        # Expect bundle.transactions to be raw signed tx hex strings
        if self.use_48club:
            return await self._submit_to_48club(bundle)
        for tx in bundle.transactions:
            # naive multi-rpc send; in production you might prefer parallel sends
            for endpoint in self.VALIDATOR_ENDPOINTS:
                try:
                    # use provider to send raw transactions
                    res = await self.w3.provider.make_request("eth_sendRawTransaction", [tx])
                    if res and res.get("result"):
                        return res["result"]
                except Exception:
                    continue
        return None

    async def _submit_to_48club(self, bundle: MEVBundle) -> Optional[str]:
        """Submit to 48Club MEV relay"""
        try:
            payload = {
                "jsonrpc": "2.0",
                "method": "eth_sendBundle",
                "params": [{
                    "txs": bundle.transactions,
                    "blockNumber": hex(bundle.target_block),
                    "minTimestamp": int(time.time()),
                    "maxTimestamp": int(time.time()) + 60
                }],
                "id": 1
            }
            
            for relay_url in self.RELAY_URLS:
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.post(
                            relay_url,
                            json=payload,
                            timeout=aiohttp.ClientTimeout(total=10)
                        ) as response:
                            if response.status == 200:
                                result = await response.json()
                                logger.info(f"48Club bundle submitted: {result}")
                                return result.get("result", {}).get("bundleHash")
                except Exception as e:
                    logger.warning(f"48Club relay {relay_url} failed: {e}")
                    continue
            
            return None
            
        except Exception as e:
            logger.error(f"48Club submission error: {e}")
            return None

    async def simulate_bundle(self, bundle: MEVBundle) -> Dict[str, Any]:
        # minimal simulation: return success; replace with eth_callBundle style if available
        return {"simulation_success": True, "estimated_profit": 0}


class PolygonMEVRelay(BaseMEVRelay):
    FLASHLANE_URL = "https://polygon-mev.flashlane.org"

    def __init__(self, w3: AsyncWeb3, private_key: str):
        super().__init__(w3, private_key, 137)

    async def submit_bundle(self, bundle: MEVBundle) -> Optional[str]:
        # try flashlane via simple RPC call, or fallback to normal send_raw
        try:
            payload = {
                "jsonrpc": "2.0",
                "method": "polygon_sendBundle",
                "params": [
                    {
                        "txs": bundle.transactions,
                        "blockNumber": hex(bundle.target_block),
                        "priorityFee": hex(bundle.priority_fee)
                    }
                ],
                "id": 1
            }
            res = await self.w3.provider.make_request("POST", [self.FLASHLANE_URL, payload])
            if res and res.get("result"):
                return res["result"].get("bundleHash")
        except Exception:
            pass
        # fallback: send first tx raw
        try:
            resp = await self.w3.provider.make_request("eth_sendRawTransaction", [bundle.transactions[0]])
            return resp.get("result")
        except Exception:
            return None

    async def simulate_bundle(self, bundle: MEVBundle) -> Dict[str, Any]:
        return {"simulation_success": True, "estimated_profit": 0}


class SolanaMEVRelay(BaseMEVRelay):
    # Placeholder; real Solana integration requires solana-py and a different approach
    def __init__(self, w3: AsyncWeb3, private_key: str):
        super().__init__(w3, private_key, 101)

    async def submit_bundle(self, bundle: MEVBundle) -> Optional[str]:
        # Not implemented for Solana here
        raise NotImplementedError("Solana relay requires a Solana-specific implementation")

    async def simulate_bundle(self, bundle: MEVBundle) -> Dict[str, Any]:
        return {"simulation_success": True, "estimated_profit": 0}


# Import upgraded FlashbotsRelay (assumes in same package)
from .flashbots_relay import FlashbotsRelay


class MEVRelayFactory:
    @staticmethod
    def create_relay(chain_id: int, w3: AsyncWeb3, private_key: str) -> BaseMEVRelay:
        # Mainnet chains
        if chain_id == 1:
            # Use upgraded FlashbotsRelay wrapped to BaseMEVRelay interface
            return FlashbotsRelayAdapter(w3, private_key)
        elif chain_id == 56:
            return BSCMEVRelay(w3, private_key)
        elif chain_id == 137:
            return PolygonMEVRelay(w3, private_key)
        elif chain_id == 101:
            return SolanaMEVRelay(w3, private_key)
        # Testnet chains - use same relay implementations but with testnet configurations
        elif chain_id == 11155111:  # Ethereum Sepolia
            return FlashbotsRelayAdapter(w3, private_key)  # Flashbots supports Sepolia
        elif chain_id == 97:  # BSC Testnet
            return BSCMEVRelay(w3, private_key)  # BSC MEV relay for testnet
        elif chain_id == 80001:  # Polygon Mumbai
            return PolygonMEVRelay(w3, private_key)  # Polygon MEV relay for testnet
        elif chain_id == 80002: # Polygon Amoy
            return PolygonMEVRelay(w3, private_key)
        else:
            raise ValueError(f"Unsupported chain ID: {chain_id}")


class FlashbotsRelayAdapter(BaseMEVRelay):
    """
    Adapter that wraps the FlashbotsRelay implementation and exposes the BaseMEVRelay interface.
    """
    def __init__(self, w3: AsyncWeb3, private_key: str):
        # Note: FlashbotsRelay also needs AsyncWeb3 + private key
        super().__init__(w3, private_key, 1)
        self._fb = FlashbotsRelay(w3, private_key)

    async def submit_bundle(self, bundle: MEVBundle) -> Optional[Dict[str, Any]]:
        # Convert MEVBundle -> FlashbotsRelay.submit_bundle compatible call
        class _Tmp:
            pass
        tmp = _Tmp()
        tmp.transactions = bundle.transactions
        tmp.target_block = bundle.target_block
        tmp.min_timestamp = bundle.min_timestamp or int(time.time())
        tmp.max_timestamp = bundle.max_timestamp or int(time.time()) + 60
        tmp.reverting_tx_hashes = None
        return await self._fb.submit_bundle(tmp)

    async def simulate_bundle(self, bundle: MEVBundle) -> Dict[str, Any]:
        # Build FlashbotsBundle for simulation and call underlying simulate_bundle
        from flashbots_relay import FlashbotsBundle
        fbundle = FlashbotsBundle(
            transactions=bundle.transactions,
            block_number=bundle.target_block,
            min_timestamp=bundle.min_timestamp or int(time.time()),
            max_timestamp=bundle.max_timestamp or int(time.time()) + 60,
        )
        stats = await self._fb.simulate_bundle(fbundle)
        return {"simulation_success": stats.simulation_success, "estimated_profit": stats.coinbase_diff}


class UniversalMEVProtection:
    def __init__(self, chain_id: int, w3: AsyncWeb3, private_key: str):
        self.chain_id = chain_id
        self.relay = MEVRelayFactory.create_relay(chain_id, w3, private_key)

    async def submit_backrun_bundle(self, target_raw_tx_or_hash: str, backrun_raw_tx: str, target_block: int) -> Optional[Any]:
        """
        Expects raw signed backrun transaction hex. The target tx can be either a raw signed tx hex (recommended)
        or a tx hash (attempts to fetch raw; may fail depending on node).
        """
        bundle = MEVBundle(
            transactions=[target_raw_tx_or_hash, backrun_raw_tx],
            target_block=target_block,
            chain_id=self.chain_id,
            bundle_type="backrun"
        )
        return await self.relay.submit_bundle(bundle)

    async def submit_arbitrage_bundle(self, arbitrage_raw_txs: List[str], target_block: int) -> Optional[Any]:
        bundle = MEVBundle(
            transactions=arbitrage_raw_txs,
            target_block=target_block,
            chain_id=self.chain_id,
            bundle_type="arbitrage"
        )
        return await self.relay.submit_bundle(bundle)

    def get_chain_name(self) -> str:
        chain_names = {1: "Ethereum", 56: "BSC", 137: "Polygon", 101: "Solana"}
        return chain_names.get(self.chain_id, f"Chain-{self.chain_id}")