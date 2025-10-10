from typing import Callable
import math
from decimal import Decimal

MIN_TICK = -887272
MAX_TICK = 887272
Q96 = 2**96


class UniswapTickMath:
    """Implements core V3 tick calculations, including tick <-> price conversion and tick lookup."""

    @staticmethod
    def get_sqrt_price_at_tick(tick: int) -> int:
        """
        Converts a tick index to its corresponding sqrtPriceX96 value.
        Uses the formula: sqrt(P) = 1.0001^(tick / 2) * 2^96
        Now uses Decimal for improved precision over standard floats.
        """
        if tick < MIN_TICK or tick > MAX_TICK:
            raise ValueError("Tick index out of bounds")

        # Use Decimal for high precision calculation
        base = Decimal('1.0001')
        exponent = Decimal(tick) / Decimal(2)
        Q96_DECIMAL = Decimal(Q96)

        # Calculate sqrt(P) using Decimal power
        # Note: In a production setting, you'd use a fixed-point library or the precise
        # integer implementation from the Uniswap periphery contracts for exact matches.
        sqrt_price_decimal = base ** exponent
        
        # Calculate sqrtPriceX96 and convert back to int
        sqrt_price_x96_decimal = sqrt_price_decimal * Q96_DECIMAL
        
        # The result should be cast back to a standard Python integer
        return int(sqrt_price_x96_decimal)

    @staticmethod
    def get_tick_at_sqrt_price(sqrt_price_x96: int) -> int:
        """Approximate inverse of get_sqrt_price_at_tick for debugging."""
        if sqrt_price_x96 == 0: return 0
        price_float = (float(sqrt_price_x96) / Q96) ** 2
        return round(math.log(price_float) / math.log(1.0001))
    
    @staticmethod
    def _msb(x: int) -> int:
        """Finds the index of the Most Significant Bit (Solidity's msb or clz equivalent)."""
        if x == 0:
            return 0 # Should not happen if masked != 0
        return x.bit_length() - 1

    @staticmethod
    def _lsb(x: int) -> int:
        """Finds the index of the Least Significant Bit (Solidity's lsb)."""
        if x == 0:
            return 0 # Should not happen if masked != 0
        # This works by isolating the LSB (x & -x) and finding its position.
        return (x & -x).bit_length() - 1

    @staticmethod
    async def next_initialized_tick_within_one_word(
        tick: int, 
        tick_spacing: int, 
        zero_for_one: bool, 
        tick_bitmap_func: Callable[[int], int]
    ) -> int:
        """
        Python equivalent of Uniswap's _nextInitializedTickWithinOneWord function.
        Finds the nearest initialized tick boundary from the current tick.
        
        :param tick: The current tick from slot0.
        :param tick_spacing: The pool's tick spacing (e.g., 60 for 0.3%).
        :param zero_for_one: True if swapping token0 for token1 (price moves down/left).
        :param tick_bitmap_func: A function that simulates `pool.tickBitmap(wordPos)`.
        :returns: The tick index of the next initialized tick boundary.
        """
        # 1. Compress the current tick
        compressed = tick // tick_spacing
        if tick < 0 and tick % tick_spacing != 0:
            compressed -= 1 # Solves for floored division on negative numbers

        if zero_for_one:
            # Search to left (price moves down, wordPosition decreases)
            word_pos = compressed >> 8
            bit_pos = compressed % 256
            
            # For simplicity, we only check the current word and assume it contains the next tick
            # In Solidity, this loops up to 256 words, but we rely on the adapter for multi-word fetches.
            
            word = await tick_bitmap_func(word_pos)
            
            # Build mask to zero out bits to the right of current bit within this word
            mask = (1 << (bit_pos + 1)) - 1
            masked = word & mask
            
            if masked != 0:
                # Find most significant set bit (leftmost within mask)
                msb_index = UniswapTickMath._msb(masked) # 0..255
                next_compressed = (word_pos << 8) + msb_index
                return next_compressed * tick_spacing
            
            # Fallback if next tick is in the previous word (simplified)
            # In a real bot, we would loop word_pos-- and call tick_bitmap_func again.
            return MIN_TICK # Represents no initialized tick found in range
            
        else:
            # Search to right (price moves up, wordPosition increases)
            word_pos = compressed >> 8
            bit_pos = compressed % 256
            
            word = await tick_bitmap_func(word_pos)
            
            # Mask out bits to the left of current bit
            mask = ~((1 << (bit_pos + 1)) - 1)
            masked = word & mask
            
            if masked != 0:
                # Find least significant set bit (rightmost within mask)
                lsb_index = UniswapTickMath._lsb(masked)
                next_compressed = (word_pos << 8) + lsb_index
                return next_compressed * tick_spacing

            # Fallback if next tick is in the next word (simplified)
            # In a real bot, we would loop word_pos++ and call tick_bitmap_func again.
            return MAX_TICK # Represents no initialized tick found in range

