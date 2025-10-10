import asyncio
import logging
from decimal import Decimal
from typing import Dict, List, Any, Optional

from ..protocols.protocol_manager import ProtocolManager

logger = logging.getLogger(__name__)


class SwapOrchestrator:
    """Generic orchestrator for swap flows across EVM chains."""

    def __init__(self, engine, chain: str, protocol_manager: ProtocolManager):
        self.engine = engine
        self.protocol_manager = protocol_manager


    # ------------------- ERC20 Approval Helpers -------------------

    async def _get_token_allowance(self, token_address: str, spender: str) -> Decimal:
        """Get current ERC20 allowance of this wallet to a spender."""
        try:
            allowance_call = self.engine.w3.keccak(text="allowance(address,address)")[:4]
            owner_padded = self.engine.wallet_address[2:].zfill(64)
            spender_padded = spender[2:].zfill(64)
            call_data = allowance_call.hex() + owner_padded + spender_padded

            result = await self.engine.w3.eth.call({
                "to": token_address,
                "data": call_data
            })

            allowance_wei = int(result.hex(), 16)
            return Decimal(allowance_wei) / Decimal(10**18)
        except Exception as e:
            logger.error(f"Error getting token allowance: {e}")
            return Decimal("0")

    async def _build_approve_transaction(
        self,
        token_address: str,
        spender: str,
        amount: Decimal
    ) -> Dict[str, Any]:
        """Build ERC20 approve transaction."""
        try:
            approve_call = self.engine.w3.keccak(text="approve(address,uint256)")[:4]
            spender_padded = spender[2:].zfill(64)
            amount_wei = int(amount * Decimal(10**18))
            amount_padded = hex(amount_wei)[2:].zfill(64)
            call_data = approve_call.hex() + spender_padded + amount_padded

            return {
                "to": token_address,
                "value": 0,
                "data": call_data,
                "gas": 60000
            }
        except Exception as e:
            logger.error(f"Error building approve transaction: {e}")
            return {}

    async def _wait_for_confirmation(self, tx_hash: str, max_wait: int = 60) -> bool:
        """Wait for transaction confirmation."""
        for _ in range(max_wait):
            try:
                receipt = await self.engine.w3.eth.get_transaction_receipt(tx_hash)
                if receipt and receipt.blockNumber:
                    return receipt.status == 1
            except Exception:
                pass
            await asyncio.sleep(1)

        logger.warning(f"Transaction {tx_hash} not confirmed in {max_wait}s")
        return False

    # ------------------- Swap Orchestration -------------------

    async def execute_swap_with_approval(
        self,
        token_in: str,
        token_out: str,
        amount_in: Decimal,
        adapter_name: str,
        min_allowance: Optional[Decimal] = None,
        min_amount_out: Optional[Decimal] = None
    ) -> Dict[str, Any]:
        """
        Execute a swap through the given adapter, handling approval if needed.
        """
        try:
            if self.engine.get_balance(token_in) < amount_in:
                return {"success": False, "error": "Insufficient balance"}
            
            adapter = self.protocol_manager.get_adapter(adapter_name)
            if not adapter:
                return {"success": False, "error": f"Adapter {adapter_name} not found"}
            
            # Approval check & approve if needed
            await self.engine.approve_spender(
                token=token_in,
                owner=self.engine.wallet_address,
                spender=adapter.router_address,
                amount=int(amount_in)  # raw wei
            )


            # Build swap tx from adapter
            swap_tx = await adapter.build_swap_tx(
                token_in=token_in,
                token_out=token_out,
                amount_in=amount_in,
                to_address=self.engine.wallet_address,
                min_amount_out=min_amount_out
            )
            tx_hash = await self.engine.send_transaction(swap_tx)

            return {
                "success": True,
                "tx_hash": tx_hash,
                "protocol": adapter.dex_name
            }

        except Exception as e:
            logger.error(f"Swap execution failed: {e}")
            return {"success": False, "error": str(e)}

    # ------------------- Arbitrage Helpers -------------------

    async def execute_cross_chain_arbitrage(
        self,
        buy_params: Dict[str, Any],
        sell_params: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Execute arbitrage between two adapters (could be cross-chain).
        """
        try:
            logger.info("Executing cross-chain arbitrage")

            buy_result = await self.execute_swap_with_approval(**buy_params)
            if not buy_result["success"]:
                return {"success": False, "error": "Buy leg failed", "stage": "buy"}

            sell_result = await self.execute_swap_with_approval(**sell_params)
            if not sell_result["success"]:
                return {"success": False, "error": "Sell leg failed", "stage": "sell"}

            return {
                "success": True,
                "buy": buy_result,
                "sell": sell_result
            }

        except Exception as e:
            logger.error(f"Cross-chain arbitrage failed: {e}")
            return {"success": False, "error": str(e)}

    async def execute_triangular_arbitrage(
        self,
        legs: List[Dict[str, Any]],
        amount_in: Decimal,
        wallet_address: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Execute triangular arbitrage in either sequential mode (multi-adapter)
        or batched multicall (single adapter with multicall support).

        legs format:
        [
            {"adapter": "uniswap_v2", "token_in": A, "token_out": B},
            {"adapter": "sushiswap_v2", "token_in": B, "token_out": C},
            {"adapter": "uniswap_v3", "token_in": C, "token_out": A},
        ]
        """
        try:
            if self.engine.get_balance(legs[0]["token_in"]) < amount_in:
                return {"success": False, "error": "Insufficient balance"}
            logger.info("Executing triangular arbitrage")

            wallet_address = wallet_address or self.engine.wallet_address

            # Check if all legs use the same adapter
            adapters = [leg["adapter"] for leg in legs]
            single_adapter = len(set(adapters)) == 1
            adapter = self.protocol_manager.get_adapter(adapters[0]) if single_adapter else None

            # ----------------- Multicall path (v3 style) -----------------
            if single_adapter and hasattr(adapter, "encode_multicall"):
                logger.info(f"Executing multicall triangular arbitrage on {adapter.dex_name}")

                calls = []
                for i, leg in enumerate(legs):
                    tx = await adapter.build_swap_tx(
                        token_in=leg["token_in"],
                        token_out=leg["token_out"],
                        amount_in=amount_in if i == 0 else 0,
                        min_amount_out=0,
                        to_address=wallet_address
                    )
                    calls.append(tx["data"])

                multicall_data = await adapter.encode_multicall(calls)
                multicall_tx = {
                    "to": adapter.router_address,
                    "data": multicall_data,
                    "value": 0,
                    "gas": 600000
                }
                tx_hash = await self.engine.send_transaction(multicall_tx)

                return {
                    "success": True,
                    "mode": "multicall",
                    "tx_hash": tx_hash,
                    "legs": legs
                }

            # ----------------- Sequential path (v2 style) -----------------
            logger.info("Executing sequential triangular arbitrage")
            current_amount = amount_in
            results = []

            for i, leg in enumerate(legs):
                result = await self.execute_swap_with_approval(
                    token_in=leg["token_in"],
                    token_out=leg["token_out"],
                    amount_in=current_amount,
                    adapter_name=leg["adapter"]
                )
                if not result["success"]:
                    return {
                        "success": False,
                        "error": f"Leg {i+1} failed",
                        "stage": f"leg_{i+1}"
                    }
                results.append(result)
                # TODO: update `current_amount` from actual swap receipt
                # For now we just pass it through

            return {
                "success": True,
                "mode": "sequential",
                "legs": results,
                "final_amount": current_amount
            }

        except Exception as e:
            logger.error(f"Triangular arbitrage failed: {e}")
            return {"success": False, "error": str(e)}
