"""
Dynamic ABI fetching from blockchain explorers
Supports Etherscan, BSCScan, PolygonScan with caching
"""
import asyncio
import json
import logging
import os
import time
from typing import Dict, Any, Optional, List 
import aiohttp
from decimal import Decimal

logger = logging.getLogger(__name__)

class ABIFetcher:
    """Fetch contract ABIs from blockchain explorers"""
    
    # Explorer API endpoints
    CHAINS = {
        'ethereum': {
            'mainnet': 1,
            'sepolia': 11155111
        },
        'bsc': {
            'mainnet': 56,
            'testnet': 97
        },
        'polygon': {
            'mainnet': 137,
            'mumbai': 80001,
            'amoy': 80002
        }
    }
    
    EXPLORER = 'https://api.etherscan.io/v2/api'

    # API Keys (should be set via environment variables)
    API_KEY = os.getenv('EXPLORER_API_KEY', 'YourApiKeyToken')
    
    def __init__(self):
        self.cache_dir = os.path.join(os.path.dirname(__file__), 'abi_cache')
        os.makedirs(self.cache_dir, exist_ok=True)
        self.session = None
        
    async def __aenter__(self):
        self.session = aiohttp.ClientSession()
        return self
        
    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.session:
            await self.session.close()
    
    def _get_cache_path(self, chain: str, network: str, address: str) -> str:
        """Get cache file path for contract ABI"""
        return os.path.join(self.cache_dir, f"{chain}_{network}_{address.lower()}.json")
    
    def _is_cache_valid(self, cache_path: str, max_age_hours: int = 24) -> bool:
        """Check if cached ABI is still valid"""
        if not os.path.exists(cache_path):
            return False
        
        file_age = time.time() - os.path.getmtime(cache_path)
        return file_age < (max_age_hours * 3600)
    
    async def fetch_abi(self, 
                       chain: str, 
                       network: str, 
                       address: str, 
                       use_cache: bool = True) -> Optional[Dict[str, Any]]:
        """Fetch contract ABI from blockchain explorer
        
        Args:
            chain: blockchain name (ethereum, bsc, polygon)
            network: network name (mainnet, testnet, sepolia, mumbai)
            address: contract address
            use_cache: whether to use cached ABI if available
            
        Returns:
            Contract ABI as dict or None if failed
        """
        try:
            address = address.lower()
            cache_path = self._get_cache_path(chain, network, address)
            
            # Check cache first
            if use_cache and self._is_cache_valid(cache_path):
                try:
                    with open(cache_path, 'r') as f:
                        cached_data = json.load(f)
                    logger.info(f"Using cached ABI for {chain}:{address}")
                    return cached_data['abi']
                except Exception as e:
                    logger.warning(f"Failed to load cached ABI: {e}")
            
            # Fetch from explorer
            abi = await self._fetch_from_explorer(chain, network, address)
            
            if abi:
                # Cache the result
                cache_data = {
                    'address': address,
                    'chain': chain,
                    'network': network,
                    'abi': abi,
                    'timestamp': time.time()
                }
                
                try:
                    with open(cache_path, 'w') as f:
                        json.dump(cache_data, f, indent=2)
                    logger.info(f"Cached ABI for {chain}:{address}")
                except Exception as e:
                    logger.warning(f"Failed to cache ABI: {e}")
            
            return abi
            
        except Exception as e:
            logger.error(f"Error fetching ABI for {chain}:{address}: {e}")
            return None
    
    async def _fetch_from_explorer(self, chain: str, network: str, address: str) -> Optional[Dict[str, Any]]:
        """Fetch ABI from blockchain explorer API"""
        try:
            # if chain not in self.EXPLORERS:
            #     logger.error(f"Unsupported chain: {chain}")
            #     return None
            
            # if network not in self.EXPLORERS[chain]:
            #     logger.error(f"Unsupported network {network} for chain {chain}")
            #     return None
            
            base_url = self.EXPLORER
            api_key = self.API_KEY
            chain_id = self.CHAINS[chain][network]
            params = {
                'chainid': chain_id,
                'module': 'contract',
                'action': 'getabi',
                'address': address,
                'apikey': api_key
            }
            
            if not self.session:
                self.session = aiohttp.ClientSession()
            
            async with self.session.get(base_url, params=params) as response:
                if response.status != 200:
                    logger.error(f"HTTP {response.status} fetching ABI for {address}")
                    return None
                
                data = await response.json()
                
                if data.get('status') != '1':
                    logger.error(f"API error fetching ABI: {data.get('message', 'Unknown error')}")
                    return None
                
                abi_json = data.get('result')
                if not abi_json:
                    logger.error(f"No ABI found for {address}")
                    return None
                
                # Parse ABI JSON
                try:
                    abi = json.loads(abi_json)
                    logger.info(f"Successfully fetched ABI for {chain}:{address}")
                    return abi
                except json.JSONDecodeError as e:
                    logger.error(f"Invalid ABI JSON for {address}: {e}")
                    return None
                
        except Exception as e:
            logger.error(f"Error fetching from {chain} explorer: {e}")
            return None
    
    async def fetch_random(self, chainId: int, address: str) -> Optional[Dict[str, Any]]:
        """Fetch ABI from blockchain explorer API"""
        try:
            # if chain not in self.EXPLORERS:
            #     logger.error(f"Unsupported chain: {chain}")
            #     return None
            
            # if network not in self.EXPLORERS[chain]:
            #     logger.error(f"Unsupported network {network} for chain {chain}")
            #     return None
            
            base_url = self.EXPLORER
            api_key = self.API_KEY
            chain_id = chainId
            params = {
                'chainid': chain_id,
                'module': 'contract',
                'action': 'getabi',
                'address': address,
                'apikey': api_key
            }
            
            if not self.session:
                self.session = aiohttp.ClientSession()
            
            async with self.session.get(base_url, params=params) as response:
                if response.status != 200:
                    logger.error(f"HTTP {response.status} fetching ABI for {address}")
                    return None
                
                data = await response.json()
                
                if data.get('status') != '1':
                    logger.error(f"API error fetching ABI: {data.get('message', 'Unknown error')}")
                    return None
                
                abi_json = data.get('result')
                if not abi_json:
                    logger.error(f"No ABI found for {address}")
                    return None
                
                # Parse ABI JSON
                try:
                    abi = json.loads(abi_json)
                    logger.info(f"Successfully fetched ABI for {chainId}:{address}")
                    return abi
                except json.JSONDecodeError as e:
                    logger.error(f"Invalid ABI JSON for {address}: {e}")
                    return None
                
        except Exception as e:
            logger.error(f"Error fetching from {chainId} explorer: {e}")
            return None

    async def fetch_contract_info(self, 
                                 chain: str, 
                                 network: str, 
                                 address: str) -> Optional[Dict[str, Any]]:
        """Fetch complete contract information including ABI, name, etc."""
        try:
            # if chain not in self.EXPLORERS:
            #     return None
            
            # if network not in self.EXPLORERS[chain]:
            #     return None
            
            base_url = self.EXPLORER
            api_key = self.API_KEY
            chain_id = self.CHAINS[chain][network]
            
            # Fetch contract source code (includes ABI, name, etc.)
            params = {
                'chainid': chain_id,
                'module': 'contract',
                'action': 'getsourcecode',
                'address': address,
                'apikey': api_key
            }
            
            if not self.session:
                self.session = aiohttp.ClientSession()
            
            async with self.session.get(base_url, params=params) as response:
                if response.status != 200:
                    return None
                
                data = await response.json()
                
                if data.get('status') != '1' or not data.get('result'):
                    return None
                
                result = data['result'][0]
                
                contract_info = {
                    'address': address,
                    'name': result.get('ContractName', 'Unknown'),
                    'compiler_version': result.get('CompilerVersion', ''),
                    'optimization_used': result.get('OptimizationUsed', '0') == '1',
                    'source_code': result.get('SourceCode', ''),
                    'abi': None
                }
                
                # Parse ABI if available
                abi_json = result.get('ABI')
                if abi_json and abi_json != 'Contract source code not verified':
                    try:
                        contract_info['abi'] = json.loads(abi_json)
                    except json.JSONDecodeError:
                        pass
                
                return contract_info
                
        except Exception as e:
            logger.error(f"Error fetching contract info: {e}")
            return None
    
    async def get_token_info(self, 
                           chain: str, 
                           network: str, 
                           address: str) -> Optional[Dict[str, Any]]:
        """Get token information (name, symbol, decimals) from contract"""
        try:
            abi = await self.fetch_abi(chain, network, address)
            if not abi:
                return None
            
            # Standard ERC20 functions we need
            required_functions = ['name', 'symbol', 'decimals']
            
            # Check if ABI has required functions
            available_functions = [func['name'] for func in abi if func.get('type') == 'function']
            
            if not all(func in available_functions for func in required_functions):
                logger.warning(f"Contract {address} missing required ERC20 functions")
                return None
            
            return {
                'address': address,
                'abi': abi,
                'is_erc20': True
            }
            
        except Exception as e:
            logger.error(f"Error getting token info: {e}")
            return None

# Global ABI fetcher instance
_abi_fetcher = None

async def get_abi_fetcher() -> ABIFetcher:
    """Get global ABI fetcher instance"""
    global _abi_fetcher
    if _abi_fetcher is None:
        _abi_fetcher = ABIFetcher()
        await _abi_fetcher.__aenter__()
    return _abi_fetcher

async def fetch_contract_abi(chain: str, network: str, address: str) -> Optional[Dict[str, Any]]:
    """Convenience function to fetch contract ABI"""
    async with ABIFetcher() as fetcher:
        return await fetcher.fetch_abi(chain, network, address)

async def fetch_abi_with_chainId(chainId: int, address: str) -> Optional[Dict[str, Any]]:
    """Convenience function to fetch contract ABI"""
    async with ABIFetcher() as fetcher:
        return await fetcher.fetch_random(chainId, address)

def get_contract_abi(contract_type: str) -> Optional[List[Dict[str, Any]]]:
    """Get ABI for a specific contract type from fallbacks"""
    try:
        abi = None
        with open(f"abis/{contract_type}.json", "r") as f:
            abi = json.load(f)
        if abi:
            return abi
        return FALLBACK_ABIS.get(contract_type)
    except Exception:
        return FALLBACK_ABIS.get(contract_type)

async def get_contract_abi_with_fallback(chain: str, network: str, address: str, contract_type: str) -> Optional[List[Dict[str, Any]]]:
    """
    Get contract ABI by first trying to fetch from API, then falling back to hardcoded ABIs
    
    Args:
        chain: blockchain name (ethereum, bsc, polygon)
        network: network name (mainnet, testnet)
        address: contract address
        contract_type: type of contract for fallback (uniswap_v2_factory, uniswap_v2_router, etc.)
    
    Returns:
        Contract ABI or None if not found
    """
    try:
        # First try to fetch from API
        abi = None
        try:
            abi_path = os.path.join(os.path.dirname(__file__), "abis", f"{contract_type}.json")
            with open(abi_path, "r") as f:
                abi = json.load(f)
        except Exception as e:
            logger.info(f"Fetching ABI for {chain}:{network}:{address}")
            abi = await fetch_contract_abi(chain, network, address)
        
        if abi:
            logger.info(f"Successfully fetched ABI for {address}")
            return abi
        
        # If API fetch fails, use fallback
        logger.warning(f"API fetch failed for {address}, using fallback ABI for {contract_type}")
        fallback_abi = get_contract_abi(contract_type)
        
        if fallback_abi:
            logger.info(f"Using fallback ABI for {contract_type}")
            return fallback_abi
        
        logger.error(f"No fallback ABI available for contract type: {contract_type}")
        return None
        
    except Exception as e:
        logger.error(f"Error getting ABI for {address}: {e}")
        # Try fallback on any error
        fallback_abi = get_contract_abi(contract_type)
        if fallback_abi:
            logger.info(f"Using fallback ABI due to error for {contract_type}")
            return fallback_abi
        return None

# Common contract ABIs that can be used as fallbacks
FALLBACK_ABIS = {
    'erc20': [
        {"constant": True, "inputs": [], "name": "name", "outputs": [{"name": "", "type": "string"}], "type": "function"},
        {"constant": True, "inputs": [], "name": "symbol", "outputs": [{"name": "", "type": "string"}], "type": "function"},
        {"constant": True, "inputs": [], "name": "decimals", "outputs": [{"name": "", "type": "uint8"}], "type": "function"},
        {"constant": True, "inputs": [], "name": "totalSupply", "outputs": [{"name": "", "type": "uint256"}], "type": "function"},
        {"constant": True, "inputs": [{"name": "_owner", "type": "address"}], "name": "balanceOf", "outputs": [{"name": "balance", "type": "uint256"}], "type": "function"},
        {"constant": False, "inputs": [{"name": "_to", "type": "address"}, {"name": "_value", "type": "uint256"}], "name": "transfer", "outputs": [{"name": "", "type": "bool"}], "type": "function"}
    ],
    'uniswap_v2_factory': [
        {
            "constant": True,
            "inputs": [
                {"internalType": "address", "name": "tokenA", "type": "address"},
                {"internalType": "address", "name": "tokenB", "type": "address"}
            ],
            "name": "getPair",
            "outputs": [{"internalType": "address", "name": "pair", "type": "address"}],
            "payable": False,
            "stateMutability": "view",
            "type": "function"
        }
    ],
    'uniswap_v2_pair': [
        {
            "constant": True,
            "inputs": [],
            "name": "getReserves",
            "outputs": [
                {"internalType": "uint112", "name": "_reserve0", "type": "uint112"},
                {"internalType": "uint112", "name": "_reserve1", "type": "uint112"},
                {"internalType": "uint32", "name": "_blockTimestampLast", "type": "uint32"}
            ],
            "payable": False,
            "stateMutability": "view",
            "type": "function"
        },
        {
            "constant": True,
            "inputs": [],
            "name": "token0",
            "outputs": [{"internalType": "address", "name": "", "type": "address"}],
            "payable": False,
            "stateMutability": "view",
            "type": "function"
        },
        {
            "constant": True,
            "inputs": [],
            "name": "token1",
            "outputs": [{"internalType": "address", "name": "", "type": "address"}],
            "payable": False,
            "stateMutability": "view",
            "type": "function"
        }
    ],
    'uniswap_v2_router': [
        {"inputs": [{"name": "amountIn", "type": "uint256"}, {"name": "path", "type": "address[]"}], "name": "getAmountsOut", "outputs": [{"name": "amounts", "type": "uint256[]"}], "type": "function"},
        {"inputs": [{"name": "amountOut", "type": "uint256"}, {"name": "path", "type": "address[]"}], "name": "getAmountsIn", "outputs": [{"name": "amounts", "type": "uint256[]"}], "type": "function"},
        {"inputs": [{"name": "amountIn", "type": "uint256"}, {"name": "amountOutMin", "type": "uint256"}, {"name": "path", "type": "address[]"}, {"name": "to", "type": "address"}, {"name": "deadline", "type": "uint256"}], "name": "swapExactTokensForTokens", "outputs": [{"name": "amounts", "type": "uint256[]"}], "type": "function"}
    ],
    'uniswap_v3_factory': [
        {
            "inputs": [
                {"internalType": "address", "name": "tokenA", "type": "address"},
                {"internalType": "address", "name": "tokenB", "type": "address"},
                {"internalType": "uint24", "name": "fee", "type": "uint24"}
            ],
            "name": "getPool",
            "outputs": [{"internalType": "address", "name": "pool", "type": "address"}],
            "stateMutability": "view",
            "type": "function"
        }
    ],
    'uniswap_v3_quoter': [
        {
            "inputs": [
                {"internalType": "address", "name": "tokenIn", "type": "address"},
                {"internalType": "address", "name": "tokenOut", "type": "address"},
                {"internalType": "uint24", "name": "fee", "type": "uint24"},
                {"internalType": "uint256", "name": "amountIn", "type": "uint256"},
                {"internalType": "uint160", "name": "sqrtPriceLimitX96", "type": "uint160"}
            ],
            "name": "quoteExactInputSingle",
            "outputs": [{"internalType": "uint256", "name": "amountOut", "type": "uint256"}],
            "stateMutability": "nonpayable",
            "type": "function"
        }
    ],
    'uniswap_v3_pool': [
        {
            "inputs": [],
            "name": "slot0",
            "outputs": [
                {"internalType": "uint160", "name": "sqrtPriceX96", "type": "uint160"},
                {"internalType": "int24", "name": "tick", "type": "int24"},
                {"internalType": "uint16", "name": "observationIndex", "type": "uint16"},
                {"internalType": "uint16", "name": "observationCardinality", "type": "uint16"},
                {"internalType": "uint16", "name": "observationCardinalityNext", "type": "uint16"},
                {"internalType": "uint8", "name": "feeProtocol", "type": "uint8"},
                {"internalType": "bool", "name": "unlocked", "type": "bool"}
            ],
            "stateMutability": "view",
            "type": "function"
        },
        {
            "inputs": [],
            "name": "liquidity",
            "outputs": [{"internalType": "uint128", "name": "", "type": "uint128"}],
            "stateMutability": "view",
            "type": "function"
        },
        {
            "inputs": [],
            "name": "token0",
            "outputs": [{"internalType": "address", "name": "", "type": "address"}],
            "stateMutability": "view",
            "type": "function"
        },
        {
            "inputs": [],
            "name": "token1",
            "outputs": [{"internalType": "address", "name": "", "type": "address"}],
            "stateMutability": "view",
            "type": "function"
        },
        {
            "inputs": [],
            "name": "fee",
            "outputs": [{"internalType": "uint24", "name": "", "type": "uint24"}],
            "stateMutability": "view",
            "type": "function"
        }
    ],
    'uniswap_v3_router': [
        {
            "inputs": [
            {
                "components": [
                { "internalType": "address", "name": "tokenIn", "type": "address" },
                { "internalType": "address", "name": "tokenOut", "type": "address" },
                { "internalType": "uint24", "name": "fee", "type": "uint24" },
                { "internalType": "address", "name": "recipient", "type": "address" },
                { "internalType": "uint256", "name": "amountIn", "type": "uint256" },
                { "internalType": "uint256", "name": "amountOutMinimum", "type": "uint256" },
                { "internalType": "uint160", "name": "sqrtPriceLimitX96", "type": "uint160" }
                ],
                "internalType": "struct ISwapRouter.ExactInputSingleParams",
                "name": "params",
                "type": "tuple"
            }
            ],
            "name": "exactInputSingle",
            "outputs": [
            { "internalType": "uint256", "name": "amountOut", "type": "uint256" }
            ],
            "stateMutability": "payable",
            "type": "function"
        },
        {
            "inputs": [
            {
                "components": [
                { "internalType": "bytes", "name": "path", "type": "bytes" },
                { "internalType": "address", "name": "recipient", "type": "address" },
                { "internalType": "uint256", "name": "amountIn", "type": "uint256" },
                { "internalType": "uint256", "name": "amountOutMinimum", "type": "uint256" }
                ],
                "internalType": "struct ISwapRouter.ExactInputParams",
                "name": "params",
                "type": "tuple"
            }
            ],
            "name": "exactInput",
            "outputs": [
            { "internalType": "uint256", "name": "amountOut", "type": "uint256" }
            ],
            "stateMutability": "payable",
            "type": "function"
        },
        {
            "inputs": [
            {
                "components": [
                { "internalType": "address", "name": "tokenIn", "type": "address" },
                { "internalType": "address", "name": "tokenOut", "type": "address" },
                { "internalType": "uint24", "name": "fee", "type": "uint24" },
                { "internalType": "address", "name": "recipient", "type": "address" },
                { "internalType": "uint256", "name": "amountOut", "type": "uint256" },
                { "internalType": "uint256", "name": "amountInMaximum", "type": "uint256" },
                { "internalType": "uint160", "name": "sqrtPriceLimitX96", "type": "uint160" }
                ],
                "internalType": "struct ISwapRouter.ExactOutputSingleParams",
                "name": "params",
                "type": "tuple"
            }
            ],
            "name": "exactOutputSingle",
            "outputs": [
            { "internalType": "uint256", "name": "amountIn", "type": "uint256" }
            ],
            "stateMutability": "payable",
            "type": "function"
        },
        {
            "inputs": [
            {
                "components": [
                { "internalType": "bytes", "name": "path", "type": "bytes" },
                { "internalType": "address", "name": "recipient", "type": "address" },
                { "internalType": "uint256", "name": "amountOut", "type": "uint256" },
                { "internalType": "uint256", "name": "amountInMaximum", "type": "uint256" }
                ],
                "internalType": "struct ISwapRouter.ExactOutputParams",
                "name": "params",
                "type": "tuple"
            }
            ],
            "name": "exactOutput",
            "outputs": [
            { "internalType": "uint256", "name": "amountIn", "type": "uint256" }
            ],
            "stateMutability": "payable",
            "type": "function"
        },
        {
            "inputs": [],
            "name": "factory",
            "outputs": [
            { "internalType": "address", "name": "", "type": "address" }
            ],
            "stateMutability": "view",
            "type": "function"
        },
        {
            "inputs": [],
            "name": "WETH9",
            "outputs": [
            { "internalType": "address", "name": "", "type": "address" }
            ],
            "stateMutability": "view",
            "type": "function"
        },
        {
            "inputs": [
            { "internalType": "int256", "name": "amount0Delta", "type": "int256" },
            { "internalType": "int256", "name": "amount1Delta", "type": "int256" },
            { "internalType": "bytes", "name": "data", "type": "bytes" }
            ],
            "name": "uniswapV3SwapCallback",
            "outputs": [],
            "stateMutability": "nonpayable",
            "type": "function"
        }
    ],
    'curve_registry': [
            {
                "name": "pool_count",
                "outputs": [{"type": "uint256", "name": ""}],
                "inputs": [],
                "stateMutability": "view",
                "type": "function",
            },
            {
                "name": "pool_list",
                "outputs": [{"type": "address", "name": ""}],
                "inputs": [{"type": "uint256", "name": "i"}],
                "stateMutability": "view",
                "type": "function",
            },
            {
                "name": "get_coins",
                "outputs": [{"type": "address[8]", "name": ""}],
                "inputs": [{"type": "address", "name": "pool"}],
                "stateMutability": "view",
                "type": "function",
            },
            {
                "name": "get_decimals",
                "outputs": [{"type": "uint256[8]", "name": ""}],
                "inputs": [{"type": "address", "name": "pool"}],
                "stateMutability": "view",
                "type": "function",
            },
        ],
    'curve_pool': [
        {
            "name": "get_dy",
            "outputs": [{"type": "uint256"}],
            "inputs": [
                {"type": "int128", "name": "i"},
                {"type": "int128", "name": "j"},
                {"type": "uint256", "name": "dx"},
            ],
            "stateMutability": "view",
            "type": "function",
        },
        {
            "name": "exchange",
            "outputs": [],
            "inputs": [
                {"type": "int128", "name": "i"},
                {"type": "int128", "name": "j"},
                {"type": "uint256", "name": "dx"},
                {"type": "uint256", "name": "min_dy"},
            ],
            "stateMutability": "nonpayable",
            "type": "function",
        },
        {
            "name": "balances",
            "outputs": [{"type": "uint256"}],
            "inputs": [{"type": "uint256"}],
            "stateMutability": "view",
            "type": "function",
        },
    ],
    'curve_address_provider': [
        {
            "name": "get_registry",
            "outputs": [
            {
                "type": "address",
                "name": ""
            }
            ],
            "inputs": [],
            "stateMutability": "view",
            "type": "function"
        },
        {
            "name": "get_address",
            "outputs": [
            {
                "type": "address",
                "name": ""
            }
            ],
            "inputs": [
            {
                "type": "uint256",
                "name": "_id"
            }
            ],
            "stateMutability": "view",
            "type": "function"
        },
        {
            "name": "admin",
            "outputs": [
            {
                "type": "address",
                "name": ""
            }
            ],
            "inputs": [],
            "stateMutability": "view",
            "type": "function"
        },
        {
            "name": "get_id_info",
            "outputs": [
            {
                "type": "string",
                "name": "name"
            },
            {
                "type": "address",
                "name": "addr"
            }
            ],
            "inputs": [
            {
                "type": "uint256",
                "name": "_id"
            }
            ],
            "stateMutability": "view",
            "type": "function"
        }
    ]

}
