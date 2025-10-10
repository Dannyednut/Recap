import math
from typing import Dict, Any, NamedTuple, Optional, Callable
from decimal import Decimal, getcontext
from functools import partial 
import logging

from .tickMath import UniswapTickMath
from ..protocols.uniswap_v2_adapter import UniswapV2Adapter
from ..protocols.uniswap_v3_adapter import UniswapV3Adapter

logger = logging.getLogger(__name__)
getcontext().prec = 50

# --- Constants ---
PHI = (1 + math.sqrt(5)) / 2
RES_PHI = 2 - PHI
MAX_ITERATIONS = 50
TOLERANCE = 1.0
DECIMALS = 18
Q96 = 2**96
MAX_FLOAT_AMOUNT = 50000.0
TICK_SPACING = 60


# ==========================================================
# --- Pool State Structures ---
# ==========================================================

class V3PoolState(NamedTuple):
    pool_address: str
    token_in_address: str
    token_out_address: str
    is_token0_in: bool
    liquidity_L: float
    sqrt_price_p_current: float
    sqrt_price_p_next: float
    current_tick_idx: int
    fee_bps: int

class V2PoolState(NamedTuple):
    pool_address: str
    token_in_address: str
    token_out_address: str
    reserve_in: float
    reserve_out: float
    fee_multiplier: float


# ==========================================================
# --- Adapters & Fetchers ---
# ==========================================================

class Adapter:
    def __init__(self, adapter):
        self.adapter = adapter

    async def get_decimals(self, token_address: str) -> int:
        decimals = await self.adapter.engine.erc20_helper.get_token_info(token_address)["decimals"]
        return decimals

        
    async def get_pool_info(self, pool_address: str):
        pool_info = await self.adapter._get_pool_info(pool_address)
        return pool_info

    def sqrt_price_x96_to_float(self, sqrt_price_x96: int) -> float:
        return float(sqrt_price_x96) / Q96

    async def get_tickBitmap(self, pool_address: str, word_pos: int) -> int:
        bitmap = await self.adapter.get_tickBitmap(pool_address, word_pos)
        return bitmap

    async def get_nearest_initialized_tick_price(self, pool_address: str, current_tick: int, is_token0_in: bool) -> int:
        zero_for_one = is_token0_in
        async def tick_bitmap_func(word_pos):
            return await self.get_tickBitmap(pool_address, word_pos)
        next_tick_index = await UniswapTickMath.next_initialized_tick_within_one_word(
            tick=current_tick,
            tick_spacing=TICK_SPACING,
            zero_for_one=zero_for_one,
            tick_bitmap_func=tick_bitmap_func
        )
        return UniswapTickMath.get_sqrt_price_at_tick(next_tick_index)


async def fetch_live_v3_pool_state(pool_address: str, token_in: str, token_out: str, adapter_protocol: UniswapV3Adapter) -> Optional[V3PoolState]:
    adapter = Adapter(adapter_protocol)
    pool_info = await adapter.get_pool_info(pool_address)
    if not pool_info or pool_info["type"] != "v3":
        return None

    token0 = pool_info["token0"]
    is_token0_in = (token_in.lower() == token0.lower())

    current_tick = pool_info["tick"]
    sqrt_price_x96_current = pool_info["sqrtPriceX96"]
    sqrt_price_x96_next = await adapter.get_nearest_initialized_tick_price(pool_address, current_tick, is_token0_in)

    liquidity_L = pool_info["liquidity"] / (10**DECIMALS)
    sqrt_price_p_current = adapter.sqrt_price_x96_to_float(sqrt_price_x96_current)
    sqrt_price_p_next = adapter.sqrt_price_x96_to_float(sqrt_price_x96_next)

    return V3PoolState(
        pool_address=pool_address,
        token_in_address=token_in,
        token_out_address=token_out,
        is_token0_in=is_token0_in,
        liquidity_L=liquidity_L,
        sqrt_price_p_current=sqrt_price_p_current,
        sqrt_price_p_next=sqrt_price_p_next,
        current_tick_idx=current_tick,
        fee_bps=pool_info["fee_bps"]
    )


async def fetch_live_v2_pool_state(pool_address: str, token_in: str, token_out: str, adapter_protocol: UniswapV2Adapter) -> Optional[V2PoolState]:
    adapter = Adapter(adapter_protocol)
    pool_info = await adapter.get_pool_info(pool_address)
    if not pool_info or pool_info["type"] != "v2":
        return None

    token0 = pool_info["token0"]
    token1 = pool_info["token1"]
    decimals0 = await adapter.get_decimals(token0)
    decimals1 = await adapter.get_decimals(token1)
    reserve0 = pool_info["reserve0"] / (10**decimals0)
    reserve1 = pool_info["reserve1"] / (10**decimals1)
    is_token0_in = (token_in.lower() == token0.lower())

    reserve_in = reserve0 if is_token0_in else reserve1
    reserve_out = reserve1 if is_token0_in else reserve0

    return V2PoolState(
        pool_address=pool_address,
        token_in_address=token_in,
        token_out_address=token_out,
        reserve_in=reserve_in,
        reserve_out=reserve_out,
        fee_multiplier=0.997
    )


# ==========================================================
# --- Core Math (V2 + V3) ---
# ==========================================================

def calculate_max_input_in_range(state: V3PoolState) -> float:
    L = state.liquidity_L
    P_current = state.sqrt_price_p_current
    P_next = state.sqrt_price_p_next

    if state.is_token0_in:
        if P_next >= P_current:
            return 0.0
        return L * ((1.0 / P_current) - (1.0 / P_next))
    else:
        if P_next <= P_current:
            return 0.0
        return L * (P_next - P_current)


def calculate_v3_swap_output(amount_in: float, state: V3PoolState) -> float:
    if amount_in <= 0.0:
        return 0.0

    fee_multiplier = (10000.0 - state.fee_bps) / 10000.0
    amount_in_after_fee = amount_in * fee_multiplier

    L = state.liquidity_L
    P_current = state.sqrt_price_p_current
    P_next = state.sqrt_price_p_next
    max_input_in_range = calculate_max_input_in_range(state)

    if amount_in_after_fee >= max_input_in_range:
        amount_in_effective = max_input_in_range
        if state.is_token0_in:
            amount_out = L * (P_current - P_next)
        else:
            amount_out = L * ((1.0 / P_current) - (1.0 / P_next))
    else:
        amount_in_effective = amount_in_after_fee
        if state.is_token0_in:
            inv_p_prime = (1.0 / P_current) - (amount_in_effective / L)
            P_prime = 1.0 / inv_p_prime
            amount_out = L * (P_current - P_prime)
        else:
            P_prime = P_current + (amount_in_effective / L)
            amount_out = L * ((1.0 / P_current) - (1.0 / P_prime))

    return amount_out


def get_v2_amount_out(amount_in: float, reserve_in: float, reserve_out: float, fee_multiplier: float) -> float:
    if amount_in <= 0.0:
        return 0.0
    amount_in_with_fee = amount_in * fee_multiplier
    return (amount_in_with_fee * reserve_out) / (reserve_in + amount_in_with_fee)


# ==========================================================
# --- Profit Functions ---
# ==========================================================

def v2_profit_function(borrow_amount: float, pool_1: V2PoolState, pool_2: Optional[V2PoolState]) -> float:
    if not pool_2:
        # mode 1 (A->B)
        out_b = get_v2_amount_out(borrow_amount, pool_1.reserve_in, pool_1.reserve_out, pool_1.fee_multiplier)
        fee = (borrow_amount * 9) / 10000.0
        return out_b - borrow_amount - fee
    # mode 0 (A->B->A)
    out_b = get_v2_amount_out(borrow_amount, pool_1.reserve_in, pool_1.reserve_out, pool_1.fee_multiplier)
    out_a = get_v2_amount_out(out_b, pool_2.reserve_in, pool_2.reserve_out, pool_2.fee_multiplier)
    fee = (borrow_amount * 9) / 10000.0
    return out_a - borrow_amount - fee


def v3_profit_function(borrow_amount: float, pool_1: V3PoolState, pool_2: Optional[V3PoolState]) -> float:
    if not pool_2:
        # mode 1 (A->B)
        out_b = calculate_v3_swap_output(borrow_amount, pool_1)
        fee = (borrow_amount * 9) / 10000.0
        return out_b - borrow_amount - fee
    # mode 0 (A->B->A)
    out_b = calculate_v3_swap_output(borrow_amount, pool_1)
    out_a = calculate_v3_swap_output(out_b, pool_2)
    fee = (borrow_amount * 9) / 10000.0
    return out_a - borrow_amount - fee


# ==========================================================
# --- Solver Core ---
# ==========================================================

def find_optimal_borrow_amount(max_amount: float, profit_func: Callable[[float], float]) -> float:
    a, b = 1.0, max_amount
    c = b - (b - a) * RES_PHI
    d = a + (b - a) * RES_PHI
    pc, pd = profit_func(c), profit_func(d)

    if pc < 0 and pd < 0 and profit_func(a) < 0:
        return 0.0

    for _ in range(MAX_ITERATIONS):
        if abs(b - a) < (TOLERANCE / (10**DECIMALS)):
            break
        if pc > pd:
            b, d, pd = d, c, pc
            c = b - RES_PHI * (b - a)
            pc = profit_func(c)
        else:
            a, c, pc = c, d, pd
            d = a + RES_PHI * (b - a)
            pd = profit_func(d)

    opt = (a + b) / 2.0
    return opt if profit_func(opt) > 0 else 0.0


# ==========================================================
# --- Unified Entry Points ---
# ==========================================================

async def calcBorrowAmountV2(pools: list, borrow_token: str, intermediate_token: str, adapter: UniswapV2Adapter, mode: int):
    pool1 = await fetch_live_v2_pool_state(pools[0], borrow_token, intermediate_token, adapter)
    pool2 = await fetch_live_v2_pool_state(pools[1], intermediate_token, borrow_token, adapter) if mode == 0 else None
    if not pool1:
        logger.error("❌ V2 pool1 missing.")
        return 0.0, 0.0

    v2_func = partial(v2_profit_function, pool_1=pool1, pool_2=pool2)
    max_input = pool1.reserve_in * 0.9
    opt_amt = find_optimal_borrow_amount(max_input, v2_func)
    return opt_amt, v2_func(opt_amt)


async def calcBorrowAmountV3(pools: list, borrow_token: str, intermediate_token: str, adapter: UniswapV3Adapter, mode: int):
    pool1 = await fetch_live_v3_pool_state(pools[0], borrow_token, intermediate_token, adapter)
    pool2 = await fetch_live_v3_pool_state(pools[1], intermediate_token, borrow_token, adapter) if mode == 0 else None
    if not pool1:
        logger.error("❌ V3 pool1 missing.")
        return 0.0, 0.0

    v3_func = partial(v3_profit_function, pool_1=pool1, pool_2=pool2)
    max_input = calculate_max_input_in_range(pool1)
    opt_amt = find_optimal_borrow_amount(max_input, v3_func)
    return opt_amt, v3_func(opt_amt)
