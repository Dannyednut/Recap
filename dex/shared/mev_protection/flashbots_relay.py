"""
Upgraded Flashbots Relay implementation compatible with MEVBundle (universal interface).
- Accepts MEVBundle objects via submit_bundle()
- Uses raw signed transactions (hex strings) for bundle txs. If caller supplies a tx HASH instead of raw signed tx,
  the code will attempt to fetch the raw tx; if not available, it raises an informative error.
- Correct header signing using eth_account.messages.encode_defunct and sign_message.
- Added retry/backoff for relay submissions.
- Provides simulate_bundle() and get_bundle_stats() in Flashbots style.
"""

import asyncio
import json
import logging
import time
from typing import List, Dict, Optional, Any

import aiohttp
from eth_account import Account
from eth_account.messages import encode_defunct
from web3 import AsyncWeb3
from web3.types import TxParams

from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class FlashbotsBundle:
    transactions: List[str]  # raw signed tx hex strings
    block_number: int
    min_timestamp: Optional[int] = None
    max_timestamp: Optional[int] = None
    reverting_tx_hashes: Optional[List[str]] = None


@dataclass
class BundleStats:
    bundle_hash: str
    simulation_success: bool
    coinbase_diff: int
    eth_sent_to_coinbase: int
    gas_fees: int
    gas_used: int
    gas_price: int


class FlashbotsRelay:
    MAINNET_RELAY_URL = "https://relay.flashbots.net"
    GOERLI_RELAY_URL = "https://relay-goerli.flashbots.net"

    def __init__(self, w3: AsyncWeb3, private_key: str, relay_url: Optional[str] = None):
        self.w3 = w3
        self.account = Account.from_key(private_key)
        self.relay_url = relay_url or self.MAINNET_RELAY_URL

        # Flashbots authentication key (different from the signing key for txs)
        self.flashbots_signer = Account.create()

        logger.info(f"FlashbotsRelay initialized for {self.relay_url}; identity={self.flashbots_signer.address}")

    async def submit_bundle(self, bundle) -> Dict[str, Any]:
        """
        Compatibility wrapper to accept a generic MEVBundle-like object.
        Expects `bundle.transactions` to be a list of raw signed tx hex strings.
        If some entries look like tx hashes, the method will attempt to fetch raw tx;
        if unavailable, it raises an error instructing the caller to provide raw tx hexes.
        """
        # Normalize transactions -> ensure raw signed tx hexes
        normalized_txs = []
        for tx in bundle.transactions:
            if isinstance(tx, str) and tx.startswith("0x") and len(tx) > 200:
                # heuristic: raw signed tx hex strings are long (>200 chars). Accept directly.
                normalized_txs.append(tx)
            elif isinstance(tx, str) and tx.startswith("0x"):
                # Could be a tx hash. Try to fetch raw if node supports it; otherwise fail with guidance.
                raw = await self._try_fetch_raw_tx(tx)
                if raw:
                    normalized_txs.append(raw)
                else:
                    raise ValueError(
                        "FlashbotsRelay.submit_bundle requires raw signed tx hex strings. "
                        f"Transaction {tx} appears to be a hash and raw tx could not be fetched from the node. "
                        "Provide raw signed tx hex (signed by the tx sender) or a signed replacement."
                    )
            else:
                raise ValueError("Transaction entries must be hex strings starting with '0x'")

        fbundle = FlashbotsBundle(
            transactions=normalized_txs,
            block_number=bundle.target_block if hasattr(bundle, 'target_block') else bundle.block_number,
            min_timestamp=getattr(bundle, "min_timestamp", int(time.time())),
            max_timestamp=getattr(bundle, "max_timestamp", int(time.time()) + 60),
            reverting_tx_hashes=getattr(bundle, "reverting_tx_hashes", None)
        )

        # Use simulation if available
        try:
            sim = await self.simulate_bundle(fbundle)
            if not sim.simulation_success:
                logger.warning("Flashbots simulation indicates bundle will not succeed; aborting submission")
                return {"success": False, "error": "simulation_failed", "stats": sim}
        except Exception as e:
            # If simulation fails due to relay issues, still attempt to submit (optionally configurable)
            logger.warning(f"Simulation failed with error: {e}; will attempt submission anyway")

        # Submit
        result = await self._send_bundle_with_retries(fbundle)
        return result

    async def _try_fetch_raw_tx(self, tx_hash: str) -> Optional[str]:
        """
        Attempt to fetch a raw signed transaction from the node.
        Many nodes do NOT expose the raw signed tx via RPC; in that case this function returns None.
        Some custom archive nodes / mempool indexers might provide additional RPCs; extend here if needed.
        """
        try:
            # Try eth_getTransactionByHash and see if provider returned 'raw' or 'rawTransaction'
            tx = await self.w3.provider.make_request("eth_getTransactionByHash", [tx_hash])
            # make_request returns dict like {'jsonrpc':'2.0','id':..., 'result': {...}}
            if tx and isinstance(tx, dict):
                res = tx.get("result")
                if res:
                    # Some providers may include 'raw' or 'rawTransaction' keys; prefer those.
                    raw = res.get("raw") or res.get("rawTransaction") or res.get("raw_tx") or res.get("rawTx")
                    if raw and isinstance(raw, str) and raw.startswith("0x"):
                        return raw
            # Fallback: try eth_getRawTransactionByHash (non-standard)
            raw_resp = await self.w3.provider.make_request("eth_getRawTransactionByHash", [tx_hash])
            if raw_resp and isinstance(raw_resp, dict):
                r = raw_resp.get("result")
                if isinstance(r, str) and r.startswith("0x"):
                    return r
        except Exception:
            pass
        return None

    async def _get_signed_headers(self, payload: Dict[str, Any]) -> Dict[str, str]:
        """
        Sign the flashbots payload using the flashbots_signer and produce headers.
        Uses eth_account.messages.encode_defunct + sign_message for compatibility.
        """
        message = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        # Compute keccak hash of payload
        payload_hash = self.w3.keccak(text=message)
        # encode_defunct accepts hexstr or text; use hexstr representation
        msg = encode_defunct(hexstr=payload_hash.hex())
        signed = self.flashbots_signer.sign_message(msg)
        signature = signed.signature.hex()
        return {
            "Content-Type": "application/json",
            "X-Flashbots-Signature": f"{self.flashbots_signer.address}:{signature}"
        }

    async def _send_bundle_with_retries(self, fbundle: FlashbotsBundle, retries: int = 3, backoff: float = 0.5) -> Dict[str, Any]:
        """
        Send to Flashbots with exponential backoff, returning parsed result or raising after retries.
        """
        payload = {
            "jsonrpc": "2.0",
            "id": int(time.time()),
            "method": "eth_sendBundle",
            "params": [
                {
                    "txs": fbundle.transactions,
                    "blockNumber": hex(fbundle.block_number),
                    "minTimestamp": fbundle.min_timestamp,
                    "maxTimestamp": fbundle.max_timestamp,
                    "revertingTxHashes": fbundle.reverting_tx_hashes or []
                }
            ]
        }

        last_exc = None
        for attempt in range(retries):
            try:
                headers = await self._get_signed_headers(payload)
                async with aiohttp.ClientSession() as session:
                    async with session.post(self.relay_url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                        text = await resp.text()
                        try:
                            result = json.loads(text)
                        except Exception:
                            result = {"raw_text": text}

                        if resp.status == 200 and "result" in result:
                            logger.info("Flashbots bundle submitted successfully")
                            return {"success": True, "result": result}
                        else:
                            logger.warning(f"Flashbots submit returned status={resp.status}, body={result}")
                            last_exc = Exception(f"Flashbots submit error: {result}")
            except Exception as e:
                logger.warning(f"Flashbots submission attempt {attempt+1} failed: {e}")
                last_exc = e
            await asyncio.sleep(backoff * (2 ** attempt))

        logger.error("Flashbots submission exhausted retries")
        raise last_exc if last_exc is not None else Exception("Flashbots submission failed without exception")

    async def simulate_bundle(self, bundle: FlashbotsBundle) -> BundleStats:
        payload = {
            "jsonrpc": "2.0",
            "id": int(time.time()),
            "method": "eth_callBundle",
            "params": [
                {
                    "txs": bundle.transactions,
                    "blockNumber": hex(bundle.block_number),
                    "stateBlockNumber": "latest"
                }
            ]
        }

        headers = await self._get_signed_headers(payload)
        async with aiohttp.ClientSession() as session:
            async with session.post(self.relay_url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                result = await resp.json()
                if resp.status == 200 and "result" in result:
                    sim = result["result"]
                    def parse_hex_int(x):
                        try:
                            if isinstance(x, str) and x.startswith("0x"):
                                return int(x, 16)
                        except Exception:
                            pass
                        return 0

                    return BundleStats(
                        bundle_hash=sim.get("bundleHash", ""),
                        simulation_success=not sim.get("firstRevert", False),
                        coinbase_diff=parse_hex_int(sim.get("coinbaseDiff", "0x0")),
                        eth_sent_to_coinbase=parse_hex_int(sim.get("ethSentToCoinbase", "0x0")),
                        gas_fees=parse_hex_int(sim.get("gasFees", "0x0")),
                        gas_used=parse_hex_int(sim.get("gasUsed", "0x0")),
                        gas_price=parse_hex_int(sim.get("gasPrice", "0x0"))
                    )
                else:
                    logger.error(f"Flashbots simulation failed: {result}")
                    return BundleStats("", False, 0, 0, 0, 0, 0)

    async def get_bundle_stats(self, bundle_hash: str, block_number: int) -> Optional[Dict[str, Any]]:
        payload = {
            "jsonrpc": "2.0",
            "id": int(time.time()),
            "method": "flashbots_getBundleStats",
            "params": [
                {
                    "bundleHash": bundle_hash,
                    "blockNumber": hex(block_number)
                }
            ]
        }
        headers = await self._get_signed_headers(payload)
        async with aiohttp.ClientSession() as session:
            async with session.post(self.relay_url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                try:
                    result = await resp.json()
                    if resp.status == 200 and "result" in result:
                        return result["result"]
                except Exception as e:
                    logger.warning(f"get_bundle_stats parsing error: {e}; raw={await resp.text()}")
        return None

    async def create_backrun_bundle(
        self,
        target_tx_hash: str,
        backrun_tx: TxParams,
        target_block: int,
        max_priority_fee: int = 2 * 10**9,  # 2 gwei
        tip_percentage: float = 0.1  # 10% tip to miner
    ) -> FlashbotsBundle:
        """
        Create a backrun bundle with target transaction and backrun transaction
        
        Args:
            target_tx_hash: Hash of transaction to backrun
            backrun_tx: Backrun transaction parameters
            target_block: Target block number
            max_priority_fee: Maximum priority fee per gas
            tip_percentage: Percentage of profit to tip miner
            
        Returns:
            FlashbotsBundle ready for submission
        """
        try:
            # Get target transaction
            target_tx = await self.w3.eth.get_transaction(target_tx_hash)
            if not target_tx:
                raise ValueError(f"Target transaction not found: {target_tx_hash}")
            
            # Calculate competitive gas price
            base_fee = await self._get_base_fee(target_block)
            target_gas_price = target_tx.get('gasPrice', 0)
            target_max_fee = target_tx.get('maxFeePerGas', 0)
            
            # Set backrun transaction gas to be slightly higher than target
            if target_max_fee > 0:
                # EIP-1559 transaction
                backrun_tx['maxFeePerGas'] = min(target_max_fee + 1 * 10**9, base_fee + max_priority_fee)
                backrun_tx['maxPriorityFeePerGas'] = min(max_priority_fee, backrun_tx['maxFeePerGas'] - base_fee)
            else:
                # Legacy transaction
                backrun_tx['gasPrice'] = target_gas_price + 1 * 10**9
            
            # Set nonce
            backrun_tx['nonce'] = await self.w3.eth.get_transaction_count(self.account.address)
            
            # Sign backrun transaction
            signed_backrun = self.account.sign_transaction(backrun_tx)
            
            # Create bundle with target tx first, then backrun
            bundle = FlashbotsBundle(
                transactions=[
                    target_tx_hash,  # Include target transaction by hash
                    signed_backrun.rawTransaction.hex()
                ],
                block_number=target_block,
                min_timestamp=int(time.time()),
                max_timestamp=int(time.time()) + 120  # 2 minute window
            )
            
            logger.info(f"Created backrun bundle for block {target_block}")
            return bundle
            
        except Exception as e:
            logger.error(f"Error creating backrun bundle: {e}")
            raise
    
    async def create_arbitrage_bundle(
        self,
        arbitrage_txs: List[TxParams],
        target_block: int,
        miner_tip: int = 0
    ) -> FlashbotsBundle:
        """
        Create arbitrage bundle with multiple transactions
        
        Args:
            arbitrage_txs: List of arbitrage transaction parameters
            target_block: Target block number
            miner_tip: Additional tip to miner in wei
            
        Returns:
            FlashbotsBundle ready for submission
        """
        try:
            signed_txs = []
            nonce = await self.w3.eth.get_transaction_count(self.account.address)
            
            for i, tx in enumerate(arbitrage_txs):
                tx['nonce'] = nonce + i
                signed_tx = self.account.sign_transaction(tx)
                signed_txs.append(signed_tx.rawTransaction.hex())
            
            # Add miner tip transaction if specified
            if miner_tip > 0:
                tip_tx = {
                    'to': '0x0000000000000000000000000000000000000000',  # Burn address
                    'value': miner_tip,
                    'gas': 21000,
                    'gasPrice': await self.w3.eth.gas_price,
                    'nonce': nonce + len(arbitrage_txs)
                }
                signed_tip = self.account.sign_transaction(tip_tx)
                signed_txs.append(signed_tip.rawTransaction.hex())
            
            bundle = FlashbotsBundle(
                transactions=signed_txs,
                block_number=target_block,
                min_timestamp=int(time.time()),
                max_timestamp=int(time.time()) + 60
            )
            
            logger.info(f"Created arbitrage bundle with {len(signed_txs)} transactions")
            return bundle
            
        except Exception as e:
            logger.error(f"Error creating arbitrage bundle: {e}")
            raise
    
    async def _build_backrun_transaction(self, arbitrage_params: Dict[str, Any]) -> Dict[str, Any]:
        """Build backrun transaction without sending to mempool"""
        # This method should be implemented by the contract executor
        # For now, return the params as transaction data
        return {
            'to': arbitrage_params.get('contractAddress'),
            'data': arbitrage_params.get('calldata', '0x'),
            'gas': arbitrage_params.get('gasLimit', 600000),
            'gasPrice': arbitrage_params.get('gasPrice', 0),
            'maxFeePerGas': arbitrage_params.get('maxGasPrice', 0),
            'maxPriorityFeePerGas': arbitrage_params.get('priorityFee', 2000000000),
            'value': arbitrage_params.get('value', 0)
        }
    
    async def _get_base_fee(self, block_number: int) -> int:
        """Get base fee for target block"""
        try:
            if block_number == 0:
                block = await self.w3.eth.get_block('latest')
            else:
                block = await self.w3.eth.get_block(block_number)
            
            return block.get('baseFeePerGas', 0)
        except Exception:
            # Fallback to current base fee
            latest_block = await self.w3.eth.get_block('latest')
            return latest_block.get('baseFeePerGas', 0)

class FlashbotsIntegration:
    """
    High-level Flashbots integration for ArbitrageWise
    Manages bundle creation, submission, and monitoring
    """
    
    def __init__(self, w3: AsyncWeb3, private_key: str, relay_url: Optional[str] = None):
        self.relay = FlashbotsRelay(w3, private_key, relay_url)
        self.w3 = w3
        
    async def submit_backrun_arbitrage(
        self,
        target_tx_hash: str,
        arbitrage_params: Dict[str, Any],
        contract_executor
    ) -> Optional[str]:
        """
        Submit backrun arbitrage via Flashbots bundle
        
        Args:
            target_tx_hash: Transaction to backrun
            arbitrage_params: Arbitrage parameters
            contract_executor: Contract executor instance
            
        Returns:
            Bundle hash if successful, None otherwise
        """
        try:
            # Get current block number
            current_block = await self.w3.eth.block_number
            target_block = current_block + 1
            
            # Build backrun transaction (without sending)
            backrun_tx = await contract_executor._build_backrun_transaction(arbitrage_params)
            
            # Create bundle
            bundle = await self.relay.create_backrun_bundle(
                target_tx_hash,
                backrun_tx,
                target_block
            )
            
            # Simulate bundle first
            stats = await self.relay.simulate_bundle(bundle)
            if not stats.simulation_success:
                logger.warning("Bundle simulation failed, skipping submission")
                return None
            
            if stats.coinbase_diff <= 0:
                logger.warning("Bundle not profitable, skipping submission")
                return None
            
            # Submit bundle
            result = await self.relay.send_bundle(bundle)
            bundle_hash = result.get('result', {}).get('bundleHash')
            
            logger.info(f"Backrun bundle submitted: {bundle_hash}")
            return bundle_hash
            
        except Exception as e:
            logger.error(f"Error submitting backrun bundle: {e}")
            return None
    
    async def monitor_bundle_inclusion(
        self,
        bundle_hash: str,
        target_block: int,
        timeout: int = 300
    ) -> bool:
        """
        Monitor bundle inclusion in target block
        
        Args:
            bundle_hash: Hash of submitted bundle
            target_block: Target block number
            timeout: Timeout in seconds
            
        Returns:
            True if bundle was included, False otherwise
        """
        start_time = time.time()
        
        while time.time() - start_time < timeout:
            try:
                current_block = await self.w3.eth.block_number
                
                if current_block >= target_block:
                    # Check if bundle was included
                    stats = await self.relay.get_bundle_stats(bundle_hash, target_block)
                    if stats:
                        logger.info(f"Bundle included in block {target_block}: {stats}")
                        return True
                    else:
                        logger.warning(f"Bundle not included in block {target_block}")
                        return False
                
                await asyncio.sleep(1)
                
            except Exception as e:
                logger.error(f"Error monitoring bundle: {e}")
                await asyncio.sleep(1)
        
        logger.warning(f"Bundle monitoring timeout for {bundle_hash}")
        return False
