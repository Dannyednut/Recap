// SPDX-License-Identifier: MIT
pragma solidity ^0.8.0;

/// @title ArbitrageMath - extended helpers for V2 arbitrage and V3 effective reserves
/// @notice Provides UniswapV2 amountIn/amountOut, optimal V2 borrow (A->B->A), and cross-repay helpers (borrow A, sell on X, repay B on Y).
/// @dev Some functions (findOptimalBorrowCrossRepay) perform iterative search and are intended to be called off-chain via eth_call for heavy usage.
library ArbitrageMath {
    // Standard Uniswap V2 fee structure
    uint256 internal constant FEE_MULTIPLIER = 997; // gamma (0.997)
    uint256 internal constant BASIS_POINTS = 1000;  // Denominator (1000)

    // Q96 constant used by v3 helper
    uint256 internal constant Q96 = 2**96;

    // --- Safe Square Root (Remains the same) ---
    function sqrt(uint256 y) internal pure returns (uint256 z) {
        if (y > 3) {
            z = y;
            uint256 x = y / 2 + 1;
            while (x < z) {
                z = x;
                x = (y / x + x) / 2;
            }
        } else if (y != 0) {
            z = 1;
        }
    }

    // --- V2 Standard Math (Remains the same) ---

    /// @notice Uniswap V2 getAmountOut (with 0.3% fee)
    function getV2AmountOut(uint256 amountIn, uint256 reserveIn, uint256 reserveOut) internal pure returns (uint256 amountOut) {
        require(amountIn > 0 && reserveIn > 0 && reserveOut > 0, "DSMath: INVALID_INPUT");
        uint256 amountInWithFee = amountIn * FEE_MULTIPLIER;
        uint256 numerator = amountInWithFee * reserveOut;
        uint256 denominator = reserveIn * BASIS_POINTS + amountInWithFee;
        amountOut = numerator / denominator;
    }

    /// @notice Uniswap V2 getAmountIn (inverse of getAmountOut). Returns the required input in `reserveIn` to obtain `amountOut`.
    function getV2AmountIn(uint256 amountOut, uint256 reserveIn, uint256 reserveOut) internal pure returns (uint256 amountIn) {
        require(amountOut > 0 && reserveIn > 0 && reserveOut > 0 && reserveOut > amountOut, "DSMath: INVALID_INPUT_IN");
        // numerator = reserveIn * amountOut * 1000
        // denominator = (reserveOut - amountOut) * 997
        uint256 numerator = reserveIn * amountOut * BASIS_POINTS;
        uint256 denominator = (reserveOut - amountOut) * FEE_MULTIPLIER;
        // add 1 as Uniswap's getAmountIn does
        amountIn = (numerator / denominator) + 1;
    }

    // ------------------- Optimal Borrow Math (Existing) -------------------

    /// @dev Finds the single non-negative solution (x1) for the quadratic equation Ax^2 + Bx + C = 0.
    /// Returns 0 if none found.
    function _getOptimalAmountSolution(int256 a, int256 b, int256 c) internal pure returns (uint256 x1) {
        // D = b^2 - 4ac
        uint256 bSquared = uint256(b * b);
        int256 fourAC = 4 * a * c;
        uint256 m;
        if (fourAC >= 0) {
            require(bSquared >= uint256(fourAC), "Quad: Negative Discriminant");
            m = bSquared - uint256(fourAC);
        } else {
            m = bSquared + uint256(-fourAC);
            require(m >= bSquared, "Quad: overflow");
        }
        uint256 sqrtM = sqrt(m);

        int256 den = 2 * a;
        if (den == 0) return 0;
        int256 num1 = -b + int256(sqrtM);

        if (den > 0) {
            if (num1 > 0) {
                x1 = uint256(num1) / uint256(den);
            }
        } else {
            if (num1 < 0) {
                x1 = uint256(-num1) / uint256(-den);
            }
        }
    }

    /// @notice Calculates the optimal amount to borrow for a two-pool A->B->A arbitrage (existing behavior)
    /// @param rA Reserve of token A in pool A-B (pool where we put initial amount)
    /// @param rC Reserve of token A in pool C-D (pool we swap into / other pool)
    /// @param rD Reserve of token D in pool C-D (pool we swap into)
    function calcOptimalV2Borrow(uint256 rA, uint256 rC, uint256 rD) internal pure returns (uint256 amount) {
        uint256 d;
        {
            uint256 minReserves = rA < rC ? rA : rC;
            if (minReserves > 1e24) { d = 1e20; } 
            else if (minReserves > 1e23) { d = 1e19; } 
            else if (minReserves > 1e22) { d = 1e18; } 
            else if (minReserves > 1e21) { d = 1e17; } 
            else if (minReserves > 1e20) { d = 1e16; } 
            else if (minReserves > 1e19) { d = 1e15; } 
            else if (minReserves > 1e18) { d = 1e14; } 
            else if (minReserves > 1e17) { d = 1e13; } 
            else if (minReserves > 1e16) { d = 1e12; } 
            else if (minReserves > 1e15) { d = 1e11; } 
            else { d = 1e10; }
        }

        if (d == 0) return 0;

        int256 srA; int256 srC; int256 srD;
        {
            srA = int256(rA / d);
            srC = int256(rC / d);
            srD = int256(rD / d);
        }

        if (srA == 0 || srC == 0 || srD == 0) return 0;

        uint256 optimalAmountScaled;
        {
            int256 a = int256(FEE_MULTIPLIER * FEE_MULTIPLIER); 

            int256 b_term1 = srC * int256(2 * BASIS_POINTS * BASIS_POINTS);
            int256 b_term2 = srA * int256(FEE_MULTIPLIER * BASIS_POINTS);
            int256 b = int256(FEE_MULTIPLIER) * (b_term1 + b_term2);

            int256 c_term_inner = srD * int256(FEE_MULTIPLIER) - srA * int256(BASIS_POINTS);
            int256 c = -srC * int256(BASIS_POINTS) * c_term_inner;

            optimalAmountScaled = _getOptimalAmountSolution(a, b, c);
        }

        uint256 optimalAmount = optimalAmountScaled * d;
        if (optimalAmount == 0 || optimalAmount > rA || optimalAmount > rC) return 0;
        return optimalAmount;
    }

    // ------------------- Cross-Repay (Borrow A, Sell on X, Repay in B to Y) -------------------

    /// @notice Compute profit in token B when borrowing `borrowA` of token A, selling on poolSell (A->B),
    /// and repaying token A on poolBorrow by providing token B to the borrow pool.
    ///
    /// @param borrowA amount of token A borrowed (ΔA)
    /// @param sellReserveA reserveA of pool where we sell borrowed A (reserveIn)
    /// @param sellReserveB reserveB of pool where we sell borrowed A (reserveOut)
    /// @param borrowReserveA reserveA of the pool we borrowed from (reserveOut when repaying A)
    /// @param borrowReserveB reserveB of the pool we borrowed from (reserveIn when repaying in B)
    /// @return profitInB (may be zero if not profitable)
    function calcProfitBorrowARepayB(
        uint256 borrowA,
        uint256 sellReserveA,
        uint256 sellReserveB,
        uint256 borrowReserveA,
        uint256 borrowReserveB
    ) internal pure returns (int256 profitInB) {
        if (borrowA == 0) return 0;

        // ΔB_out from selling borrowA into poolSell (A -> B)
        uint256 deltaBOut = getV2AmountOut(borrowA, sellReserveA, sellReserveB);

        // B_required to obtain borrowA from borrowPool: getAmountIn(amountOut = borrowA, reserveIn = borrowReserveB, reserveOut = borrowReserveA)
        // this is how much B we need to send to borrowPool so that it would (conceptually) provide borrowA back.
        // This matches UniswapV2Library.getAmountIn usage.
        // Note: requires borrowReserveA > borrowA
        if (borrowReserveA <= borrowA) return 0;
        uint256 bRequired = getV2AmountIn(borrowA, borrowReserveB, borrowReserveA);

        // profit in token B (signed)
        if (deltaBOut >= bRequired) {
            profitInB = int256(deltaBOut - bRequired);
        } else {
            profitInB = -int256(bRequired - deltaBOut);
        }
    }

    /// @notice Wrapper returning whether a proposed borrow amount yields positive profit (in B).
    function isProfitableBorrowARepayB(
        uint256 borrowA,
        uint256 sellReserveA,
        uint256 sellReserveB,
        uint256 borrowReserveA,
        uint256 borrowReserveB
    ) internal pure returns (bool) {
        int256 p = calcProfitBorrowARepayB(borrowA, sellReserveA, sellReserveB, borrowReserveA, borrowReserveB);
        return p > 0;
    }

    /// @notice Find approximate optimal borrowA that maximizes profitInB for cross-repay case using ternary search.
    /// @dev This function is intended to be used as a view (off-chain eth_call). It's an integer ternary search over [1, maxSearch].
    /// @param sellReserveA reserveA of sell pool (A -> B)
    /// @param sellReserveB reserveB of sell pool
    /// @param borrowReserveA reserveA of borrow pool
    /// @param borrowReserveB reserveB of borrow pool
    /// @param maxSearch upper bound for borrowA (should be <= min(sellReserveA/2, borrowReserveA/2) ideally)
    /// @param iterations number of ternary search iterations (e.g., 64). More iterations -> better precision but more gas.
    /// @return bestBorrowA and bestProfitInB (profit expressed in token B)
    function findOptimalBorrowARepayB(
        uint256 sellReserveA,
        uint256 sellReserveB,
        uint256 borrowReserveA,
        uint256 borrowReserveB,
        uint256 maxSearch,
        uint256 iterations
    ) internal pure returns (uint256 bestBorrowA, int256 bestProfitInB) {
        // simple guards
        if (maxSearch == 0) return (0, 0);
        if (borrowReserveA <= 1) return (0, 0);
        if (sellReserveA == 0 || sellReserveB == 0 || borrowReserveB == 0) return (0, 0);

        // ensure maxSearch won't exceed borrowReserveA-1 and sellReserveA-1 to avoid invalid inputs
        uint256 high = maxSearch;
        uint256 low = 1;
        if (high >= borrowReserveA) high = borrowReserveA - 1;
        if (high >= sellReserveA) high = sellReserveA - 1;
        if (low > high) return (0, 0);

        // ternary search on integers
        for (uint256 i = 0; i < iterations; i++) {
            uint256 oneThird = low + (high - low) / 3;
            uint256 twoThird = high - (high - low) / 3;

            int256 p1 = calcProfitBorrowARepayB(oneThird, sellReserveA, sellReserveB, borrowReserveA, borrowReserveB);
            int256 p2 = calcProfitBorrowARepayB(twoThird, sellReserveA, sellReserveB, borrowReserveA, borrowReserveB);

            if (p1 < p2) {
                low = oneThird + 1;
            } else {
                // p1 >= p2
                if (twoThird == 0) break;
                high = twoThird - 1;
            }

            if (low >= high) break;
        }

        // linear scan in final small interval to get exact integer optimum
        uint256 start = low;
        uint256 end = high;
        if (end < start) (start, end) = (end, start);
        if (end - start > 256) {
            // bound the scan size to avoid extreme gas — this should not happen after ternary search
            end = start + 256;
        }

        bestBorrowA = 0;
        bestProfitInB = 0;
        for (uint256 x = start; x <= end; x++) {
            int256 p = calcProfitBorrowARepayB(x, sellReserveA, sellReserveB, borrowReserveA, borrowReserveB);
            if (p > bestProfitInB) {
                bestProfitInB = p;
                bestBorrowA = x;
            }
        }
    }

    // ------------------- Small V3 helper for marginal price comparison -------------------

    /// @notice Compute effective "virtual" reserves for a Uniswap V3 pool from liquidity and sqrtPriceX96
    /// reserve0 = L * 2^96 / sqrtP
    /// reserve1 = L * sqrtP / 2^96
    /// @dev This allows price comparisons between V2 and V3 in a simple manner (useful for choosing cheaper pool).
    function calcV3EffectiveReserves(uint128 liquidity, uint160 sqrtPriceX96) internal pure returns (uint256 reserve0, uint256 reserve1) {
        require(liquidity > 0, "no liquidity");
        reserve0 = (uint256(liquidity) << 96) / uint256(sqrtPriceX96);
        reserve1 = (uint256(liquidity) * uint256(sqrtPriceX96)) >> 96;
    }

    /// @notice Compute price token1 per token0 expressed in Q96 using sqrtPriceX96
    function calcV3PriceQ96(uint160 sqrtPriceX96) internal pure returns (uint256 price1Per0Q96) {
        uint256 priceX192 = uint256(sqrtPriceX96) * uint256(sqrtPriceX96); // Q192
        price1Per0Q96 = priceX192 >> 96; // shift to Q96
    }

    // ------------------- Utility: compute V2 marginal price in Q96 -------------------

    /// @notice Compute V2 price token1/token0 expressed in Q96: (reserve1 << 96) / reserve0
    function calcV2PriceQ96(uint256 reserve0, uint256 reserve1) internal pure returns (uint256 price1Per0Q96) {
        require(reserve0 > 0 && reserve1 > 0, "empty reserves");
        price1Per0Q96 = (reserve1 << 96) / reserve0;
    }
}
