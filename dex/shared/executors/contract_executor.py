"""
ContractExecutor — integrated for ArbExec.sol
Handles dynamic arbitrage execution, flashloan modes, and MEV protection
"""
import logging
from typing import Dict, Any, Optional, List
from web3 import AsyncWeb3

from ...shared.contract_addresses import get_chain_addresses
from ...shared.utils.serializer import serialize, default_serializer
from ...shared.mev_protection.chain_specific_relays import UniversalMEVProtection
from ...smart_contracts.deploy import ContractDeployer

logger = logging.getLogger(__name__)


class ContractExecutor:
    """High-level interface to deploy and interact with ArbExec.sol"""

    NULL_ADDRESS = "0x0000000000000000000000000000000000000000"

    def __init__(self, engine, config):
        self.engine = engine
        self.config = config
        self.w3: AsyncWeb3 = engine.w3
        self.account = engine.account
        self.wallet_address = engine.wallet_address
        self.chain = getattr(config, "CHAIN_NAME", "ethereum")
        self.chain_id = getattr(config, "CHAIN_ID", 1)

        # Network info
        self.chain_addresses = get_chain_addresses(self.chain)
        self.flashloan_providers = self.chain_addresses.get("flash_loan_providers", {})
        self.router_addresses = self.chain_addresses.get("routers", {})

        # Deploy/Attach contract
        self.deployer = ContractDeployer(self.w3, config.PRIVATE_KEY)
        self.arbexec_contract = None

        # MEV protection
        self.mev_protection = UniversalMEVProtection(
            chain_id=self.chain_id,
            w3=self.w3,
            private_key=config.PRIVATE_KEY,
        )

        self.is_initialized = False
        
    async def initialize(self):
        """Initialize the contract executor and attach ABI"""
        logger.info("Initializing ArbExec contract executor...")

        # Try to find contract deployment
        try:
            contract_name = f"{self.chain.title()}_ArbExec"
            if contract_name in self.deployer.deployed_contracts:
                self.arbexec_contract = await self.deployer.get_contract(contract_name)
            else:
                logger.warning("ArbExec not available. You may need to deploy it first.")

                constructor_args = [
                    self.chain_addresses.get("tokens", {}).values()[0],
                    self.chain_addresses.get("quoters", {}).values()[0],
                    self.chain_addresses.get("flash_loan_providers", {}).get("aave_v3", self.NULL_ADDRESS),
                    self.chain_addresses.get("flash_loan_providers", {}).get("balancer", self.NULL_ADDRESS),
                ]
                address = await self.deployer.deploy_arbitrage_executor(self.chain, constructor_args)
                logger.info(f"ArbExec contract loaded at {address}")
                self.arbexec_contract = await self.deployer.get_contract(contract_name)
        except Exception as e:
            logger.warning("Unable to deploy. Proceeding with contract executor.")
            return

        self.is_initialized = True

    # -------------------- Core Execution -------------------- #
    async def build_arb_tx(
        self,
        tokens: List[str],
        pools: List[str],
        fees: List[int],
        amount_in: int,
        borrow_token: str,
        profit_token: str,
        min_profit: int,
        mode: int = 0,
        use_aave: bool = False,
        use_balancer: bool = False,
        gas_limit: int = 1_000_000,
    ):
        logger.info("Building ArbData struct for contract call...")

        # Prepare the ArbData struct
        arb_data = (
            tokens,
            pools,
            amount_in,
            borrow_token,
            profit_token,
            fees,
            min_profit,
            mode,
        )

        nonce = await self.w3.eth.get_transaction_count(self.wallet_address)

        tx = await self.arbexec_contract.functions.execute(
            arb_data,
            use_aave,
            use_balancer
        ).build_transaction({
            "from": self.wallet_address,
            "nonce": nonce,
            "gas": gas_limit,
            "maxFeePerGas": await self.engine.get_gas_price(),
        })
        return tx

    async def execute_arbitrage(
        self,
        tokens: List[str],
        pools: List[str],
        fees: List[int],
        amount_in: int,
        borrow_token: str,
        profit_token: str,
        min_profit: int,
        mode: int = 0,
        use_aave: bool = False,
        use_balancer: bool = False,
        gas_limit: int = 1_000_000,
    ):
        """
        Executes an arbitrage path using ArbExec contract.
        Can optionally enable flashloan mode (Aave/Balancer)
        """
        try:
            tx = await self.build_arb_tx(
                tokens,
                pools,
                fees,
                amount_in,
                borrow_token,
                profit_token,
                min_profit,
                mode,
                use_aave,
                use_balancer,
                gas_limit,
            )
            signed_tx = self.account.sign_transaction(tx)
            tx_hash = await self.w3.eth.send_raw_transaction(signed_tx.rawTransaction)

            logger.info(f"✅ Arbitrage tx sent: {tx_hash.hex()}")
            return tx_hash.hex()

        except Exception as e:
            logger.error(f"Error executing ArbExec arbitrage: {e}")
            raise

    # -------------------- Simulation -------------------- #

    async def get_profitability(
        self,
        pools: List[str],
        tokens: List[str],
        fees: List[int],
        amount_in: int,
        borrow_token: str,
        profit_token: str,
        mode: int,
    ) -> int:
        """Queries on-chain profitability via ArbExec.getProfitability()"""
        try:
            arb_data = (
                tokens,
                pools,
                amount_in,
                borrow_token,
                profit_token,
                fees,
                0,
                mode,
            )
            result = await self.arbexec_contract.functions.getProfitability(
                arb_data,
                amount_in
            ).call()
            logger.info(f"Estimated profit: {result}")
            return result
        except Exception as e:
            logger.error(f"Error fetching on-chain profitability: {e}")
            return 0

    # -------------------- Flashloan Auto Selection -------------------- #

    async def auto_execute(self, arb_data: Dict[str, Any], providers_priority: List[str] = None):
        """
        Auto-select flashloan source (Aave, Balancer, or native pool flash-swap)
        """
        providers_priority = providers_priority or ["aave", "balancer", "uniswap"]

        for provider in providers_priority:
            try:
                if provider == "aave":
                    logger.info("Attempting execution via Aave flashloan...")
                    return await self.execute_arbitrage(**arb_data, use_aave=True)

                elif provider == "balancer":
                    logger.info("Attempting execution via Balancer flashloan...")
                    return await self.execute_arbitrage(**arb_data, use_balancer=True)

                else:
                    logger.info("Attempting native pool flash-swap arbitrage...")
                    return await self.execute_arbitrage(**arb_data)

            except Exception as e:
                logger.warning(f"{provider.upper()} execution failed: {e}")
                continue

        raise RuntimeError("All execution modes failed.")

    # -------------------- Event Parsing -------------------- #

    async def extract_profit(self, receipt):
        """Extract profit from transaction receipt"""
        try:
            event = self.arbexec_contract.events.Done().process_receipt(receipt)
            if event:
                args = event[0].args
                logger.info(f"Profit: {args.profit}, token: {args.token}")
                return args.profit
            return 0
        except Exception as e:
            logger.error(f"Error parsing profit event: {e}")
            return 0

    # -------------------- MEV Safe Backrun -------------------- #
    async def create_bundle(self, target_tx: Dict[str, Any], arb_data: Dict[str, Any]):
        if isinstance(target_tx, str) and tx.startswith("0x"):
            # Probably a tx hash
            target_tx = self.engine.get_transaction(target_tx)

        transaction = default_serializer(target_tx)
        targetTransactionWithChainId = {
                self.config.CHAIN_ID,
                *transaction
            } if not 'chainId' in transaction else {
                *transaction
            }
        signedTargetTransaction = serialize(targetTransactionWithChainId)

        arbTransaction = await self.build_arb_tx(**arb_data)
        signedArbTransaction = self.account.sign_transaction(arbTransaction)

        return signedTargetTransaction.hex(), signedArbTransaction.hex()

    

        
    async def execute_backrun_safe(self, arb_data: Dict[str, Any], target_tx: str, gas_price: int):
        """Execute with Flashbots MEV protection"""
        try:
            raw_target, raw_arb = await self.create_bundle(target_tx, arb_data)
            bundle_hash = await self.mev_protection.submit_backrun_bundle(
                raw_target,
                raw_arb,
                self.w3.block_number
            )
            if bundle_hash:
                logger.info(f"Bundle submitted via Flashbots relay: {bundle_hash}")
                return bundle_hash
            else:
                logger.warning("Flashbots submission failed; fallback to mempool.")
                return await self.execute_arbitrage(**arb_data)
        except Exception as e:
            logger.error(f"MEV-protected execution failed: {e}")
            return None
