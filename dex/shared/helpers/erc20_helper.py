import asyncio
import logging
from decimal import Decimal
from typing import Dict, Any, Optional
from web3 import Web3
from eth_abi import encode, decode
from ...shared.utils.rate_limiter import rate_limited
from ...shared.abi_fetcher import fetch_abi_with_chainId

logger = logging.getLogger(__name__)

class ERC20Helper:
    """Helper class for ERC20 token operations""" 
    
    def __init__(self, w3, wallet_address: str):
        self.w3 = w3
        self.wallet_address = wallet_address
        self.abi = self.load_abi()

    def load_abi(self):
        import os
        import json
        try:
            # Try to load from shared abis directory
            abi_path = os.path.join(os.path.dirname(__file__), "..", "abis" "erc20.json")
            with open(abi_path, "r") as f:
                return json.load(f)
        except Exception:
            # Fallback to minimal ERC20 ABI
            return [
                {"constant": True, "inputs": [], "name": "name", "outputs": [{"name": "", "type": "string"}], "type": "function"},
                {"constant": True, "inputs": [], "name": "symbol", "outputs": [{"name": "", "type": "string"}], "type": "function"},
                {"constant": True, "inputs": [], "name": "decimals", "outputs": [{"name": "", "type": "uint8"}], "type": "function"},
                {"constant": True, "inputs": [{"name": "_owner", "type": "address"}], "name": "balanceOf", "outputs": [{"name": "balance", "type": "uint256"}], "type": "function"},
                {"constant": True, "inputs": [{"name": "_owner", "type": "address"}, {"name": "_spender", "type": "address"}], "name": "allowance", "outputs": [{"name": "remaining", "type": "uint256"}], "type": "function"},
                {"constant": False, "inputs": [{"name": "_spender", "type": "address"}, {"name": "_value", "type": "uint256"}], "name": "approve", "outputs": [{"name": "success", "type": "bool"}], "type": "function"},
                {"constant": False, "inputs": [{"name": "_to", "type": "address"}, {"name": "_value", "type": "uint256"}], "name": "transfer", "outputs": [{"name": "success", "type": "bool"}], "type": "function"}
            ]

    async def get_balance(self, token_address: str) -> Decimal:
        """Get ERC20 token balance"""
        try:
            if token_address.lower() == "0x0" or token_address.upper() == "ETH":
                # Native ETH balance
                balance_wei = await self.w3.eth.get_balance(self.wallet_address)
                return Decimal(str(balance_wei)) / Decimal("1e18")
            
            # Get token contract
            contract = self.w3.eth.contract(
                address=Web3.to_checksum_address(token_address),
                abi=self.abi
            )
            
            # Get balance
            balance = await contract.functions.balanceOf(self.wallet_address).call()
            
            # Get decimals
            decimals = await contract.functions.decimals().call()
            
            # Convert to decimal with proper scaling
            return Decimal(str(balance)) / Decimal(f"1e{decimals}")
            
        except Exception as e:
            logger.error(f"Error getting ERC20 balance for {token_address}: {e}")
            return Decimal("0")
    
    async def get_allowance(self, token_address: str, spender_address: str) -> Decimal:
        """Get ERC20 allowance for spender"""
        try:
            contract = self.w3.eth.contract(
                address=Web3.to_checksum_address(token_address),
                abi=self.abi
            )
            
            allowance = await contract.functions.allowance(
                self.wallet_address,
                spender_address
            ).call()
            
            # Get decimals for proper scaling
            decimals = await contract.functions.decimals().call()
            
            return Decimal(str(allowance)) / Decimal(f"1e{decimals}")
            
        except Exception as e:
            logger.error(f"Error getting allowance: {e}")
            return Decimal("0")
    
    async def build_approve_transaction(self, token_address: str, spender_address: str, amount: Decimal) -> Dict[str, Any]:
        """Build approve transaction data"""
        try:
            contract = self.w3.eth.contract(
                address=Web3.to_checksum_address(token_address),
                abi=self.abi
            )
            
            # Get decimals
            decimals = await contract.functions.decimals().call()
            
            # Convert amount to wei
            amount_wei = int(amount * Decimal(f"1e{decimals}"))
            
            # Build transaction
            transaction = contract.functions.approve(
                spender_address,
                amount_wei
            ).build_transaction({
                'from': self.wallet_address,
                'gas': 60000,  # Standard approve gas
                'gasPrice': 0,  # Will be set by engine
                'nonce': 0      # Will be set by engine
            })
            
            return transaction
            
        except Exception as e:
            logger.error(f"Error building approve transaction: {e}")
            return {}
    
    @rate_limited()
    async def get_token_info(self, token_address: str) -> Dict[str, Any]:
        """Get basic token information"""
        try:
            # chainId = await self.w3.eth.chain_id
            # abi = await fetch_abi_with_chainId(chainId, token_address)
            
            contract = self.w3.eth.contract(
                address=Web3.to_checksum_address(token_address),
                abi=self.abi
            )
            try:
                symbol = await contract.functions.symbol().call()
            except Exception:
                symbol = "Unknown"
            try:
                decimals = await contract.functions.decimals().call()
            except Exception:
                decimals = 18
            try:
                name = await contract.functions.name().call()
            except Exception:
                name = "???"
            
            return {
                "address": token_address,
                "symbol": symbol,
                "decimals": decimals,
                "name": name
            }
            
        except Exception as e:
            logger.error(f"Error getting token info: {e}")
            return {}
    
    def encode_transfer_data(self, to_address: str, amount: int) -> str:
        """Encode transfer function call data"""
        try:
            # transfer(address,uint256) function selector
            function_selector = "0xa9059cbb"
            
            # Encode parameters
            encoded_params = encode(['address', 'uint256'], [to_address, amount])
            
            return function_selector + encoded_params.hex()
            
        except Exception as e:
            logger.error(f"Error encoding transfer data: {e}")
            return ""