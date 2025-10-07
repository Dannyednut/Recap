// SPDX-License-Identifier: MIT
pragma solidity ^0.8.0;

import "./interfaces/IUniswapV3Quoter.sol";

library ArbitrageMath {
    // Standard Uniswap V2 fee structure
    uint256 internal constant FEE_MULTIPLIER = 997; // gamma (0.997)
    uint256 internal constant BASIS_POINTS = 1000;  // Denominator (1000)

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

    function getV2AmountOut(uint256 amountIn, uint256 reserveIn, uint256 reserveOut) internal pure returns (uint256 amountOut) {
        require(amountIn > 0 && reserveIn > 0 && reserveOut > 0, "DSMath: INVALID_INPUT");
        uint256 amountInWithFee = amountIn * FEE_MULTIPLIER;
        uint256 numerator = amountInWithFee * reserveOut;
        uint256 denominator = reserveIn * BASIS_POINTS + amountInWithFee;
        amountOut = numerator / denominator;
    }

     /// @notice Given an output amount of an asset and pair reserves, returns the minimum input amount of the other asset
    /// @param amountOut The desired output token amount
    /// @param reserveIn Reserve of the input token in the pair
    /// @param reserveOut Reserve of the output token in the pair
    /// @return amountIn Minimum input token required
    function getV2AmountIn(
        uint256 amountOut,
        uint256 reserveIn,
        uint256 reserveOut
    ) internal pure returns (uint256 amountIn) {
        require(amountOut > 0, "ArbMath: INSUFFICIENT_OUTPUT_AMOUNT");
        require(reserveIn > 0 && reserveOut > 0, "ArbMath: INSUFFICIENT_LIQUIDITY");

        uint256 numerator = reserveIn * amountOut * BASIS_POINTS;
        uint256 denominator = (reserveOut - amountOut) * FEE_MULTIPLIER;
        amountIn = (numerator / denominator) + 1; // +1 ensures rounding up
    }
    // ------------------- Optimal Borrow Math (Fixed with Scaling) -------------------

    /// @dev Finds the single non-negative solution (x1) for the quadratic equation $Ax^2 + Bx + C = 0$.
    /// Since reserves are scaled down, we rely on standard int256 math for the discriminant.
    function _getOptimalAmountSolution(int256 a, int256 b, int256 c) 
        internal pure returns (uint256 x1) 
    {
        // 1. Calculate Discriminant: D = B^2 - 4AC
        
        // Since the inputs (a, b, c) use SCALED reserves, the terms should fit within int256/uint256.
        // D is calculated using standard Solidity math, relying on the scaling factor to prevent overflow.
        
        uint256 bSquared = uint256(b * b); // Safe due to scaling
        
        // Calculate 4AC. We must handle the sign of 4AC correctly
        int256 fourAC = 4 * a * c;
        
        uint256 m; // Discriminant D
        
        if (fourAC >= 0) {
            // D = B^2 - (+|4AC|)
            require(bSquared >= uint256(fourAC), "Quad: Negative Discriminant");
            m = bSquared - uint256(fourAC);
        } else {
            // D = B^2 - (-|4AC|) = B^2 + |4AC|
            m = bSquared + uint256(-fourAC);
            // Safety check for overflow, highly unlikely with scaled inputs
            require(m >= bSquared, "Quad: B^2 + 4AC overflow"); 
        }
        
        uint256 sqrtM = sqrt(m);

        // 2. Calculate Solution: x = (-B + sqrt(D)) / 2A
        // We only care about the single positive root
        int256 den = 2 * a;
        require(den != 0, "Quad: Denom zero");

        int256 num1 = -b + int256(sqrtM);

        if (den > 0) {
            // Case: 2A is positive. Need -B + sqrt(D) > 0 for a positive root.
            if (num1 > 0) x1 = uint256(num1) / uint256(den);
        } else {
            // Case: 2A is negative. Need -B + sqrt(D) < 0 for a positive root.
            if (num1 < 0) x1 = uint256(-num1) / uint256(-den);
        }
        
        // Return the single non-negative root (0 if none found)
    }

    /// @dev Calculates the optimal amount to borrow (x) for a two-pool A->B->A arbitrage.
    /// **Uses dynamic scaling of reserves to prevent overflow in coefficient calculation.**
    /// @param rA Reserve of token A in pool A-B
    /// @param rC Reserve of token C in pool C-D
    /// @param rD Reserve of token D in pool C-D
    function calcOptimalV2Borrow(uint256 rA, uint256 rC, uint256 rD) 
        internal pure returns (uint256 amount) 
    {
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

    // coarse V3 borrow estimation (sampling)
    function estimateOptimalV3Borrow(address[] memory tokens, uint24[] memory fees, address v3Quoter) internal view returns (uint256) {
        require(fees.length > 0, "Missing fees");

        uint256[] memory samples = new uint256[](6);
        samples[0]=1e16; samples[1]=1e18; samples[2]=1e19;
        samples[3]=1e20; samples[4]=5e20; samples[5]=1e21;
        uint256 best; uint256 bestOut;
        for (uint i=0;i<samples.length;i++) {
            try IUniswapV3Quoter(v3Quoter).quoteExactInputSingle(
                tokens[0], tokens[1], fees[0], samples[i], 0
            ) returns (uint256 out) {
                if (out>bestOut) { bestOut=out; best=samples[i]; }
            } catch {}
        }
        return best;
    }
}