// SPDX-License-Identifier: GPL-2.0-or-later
pragma solidity ^0.8.0;

/**
 * Production-ready Reserves & Swap Simulator for Uniswap V2 & V3
 * -----------------------------------------------------------------
 * Features:
 * - getReservesV2: returns Uniswap V2 pair reserves (uses getReserves())
 * - getEffectiveReservesV3: returns effective virtual reserves for pricing derived from liquidity + slot0
 * - getBalancesV3: raw ERC20 balances in pool
 * - getPriceV2: returns price token1/token0 and token0/token1 encoded as Q96 fixed point
 * - getPriceV3: returns sqrtPriceX96 from slot0 and derived price token1/token0 encoded as Q96
 * - getAmountsOutV2 / getAmountsInV2: canonical V2 path helpers
 * - getAmountsOutV3 / getAmountsInV3: accurate V3 exact-in / exact-out simulations that iterate initialized ticks using tickBitmap for efficient searching
 * - simulateSwapExactInputV3 / simulateSwapExactOutputV3: top-level simulation functions
 *
 * Important production notes (read carefully):
 * - This contract is intended to be deployed on mainnet as a read-only helper (view functions). Many functions are gas-heavy if executed on-chain (they iterate ticks). Intended for off-chain eth_call usage by frontends/backends.
 * - Extensive unit testing and an external security audit are REQUIRED before relying on it for on-chain execution decisions.
 * - The contract uses interfaces from Uniswap v3-core. Ensure your project has matching v3-core versions.
 * - The V3 simulation attempts to faithfully implement Uniswap V3 swap math (fees, tick crossing, tickBitmap traversal). Edge-cases should be fuzz-tested against actual pools.
 */

import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@uniswap/v3-core/contracts/libraries/FixedPoint96.sol";
import "./interfaces/IUniswapV3Pool.sol";
import "./interfaces/IUniswapV2Pair.sol";
import "./interfaces/IUniswapV3Quoter.sol";
import "./Decimal.sol";
// import "./TickMath.sol";


/// @notice Extended pool interface to access tickBitmap getter and fee/tickSpacing
interface IUniswapV3PoolExt is IUniswapV3Pool {
    // Intentionally left empty - inherits from IUniswapV3Pool
}

library Helper {
    using FixedPoint96 for uint224;
    using Decimal for Decimal.D256;

    // Standard Uniswap V2 fee structure
    uint256 internal constant FEE_MULTIPLIER = 997; // gamma (0.997)
    uint256 internal constant BASIS_POINTS = 1000;  // Denominator (1000)

    uint256 private constant Q96 = 2**96;
    uint256 private constant FEE_DENOMINATOR = 1_000_000; // we use 1e6 to keep integer math consistent with earlier helpers

    // struct StepStateOut {
    //     uint160 sqrtP;
    //     uint160 sqrtPNext;
    //     int24 nextTick;
    //     uint128 L;
    //     uint256 remainingOut;
    //     uint256 inAccum;
    // }

    // struct StepStateIn {
    //     uint160 sqrtP;
    //     uint160 sqrtPNext;
    //     int24 nextTick;
    //     uint128 L;
    //     uint256 remaining;
    //     uint256 outAccum;
    // }
    // -------------------------------
    // V2 helpers
    // -------------------------------

    /// @notice Get reserves from Uniswap V2 pair (native getReserves)
    // function getReservesV2(address pair) public view returns (uint112 reserve0, uint112 reserve1) {
    //     (reserve0, reserve1,) = IUniswapV2Pair(pair).getReserves();
    // }

    // /// @notice Get price for V2 as Q96 fixed point: returns priceToken1PerToken0 and priceToken0PerToken1
    // /// priceToken1PerToken0 = (reserve1 << 96) / reserve0
    // function getPriceV2(address pair) public view returns (uint256 price1Per0Q96, uint256 price0Per1Q96) {
    //     (uint112 r0, uint112 r1) = getReservesV2(pair);
    //     require(r0 > 0 && r1 > 0, "empty reserves");
    //     price1Per0Q96 = (uint256(r1) << 96) / uint256(r0);
    //     price0Per1Q96 = (uint256(r0) << 96) / uint256(r1);
    // }


    function getAmountOutV2(uint256 amountIn, uint256 reserveIn, uint256 reserveOut) internal pure returns (uint256) {
        require(amountIn > 0, "Insufficient input");
        require(reserveIn > 0 && reserveOut > 0, "Insufficient liquidity");
        uint256 amountInWithFee = amountIn * 997; // Uniswap V2 fee 0.3%
        uint256 numerator = amountInWithFee * reserveOut;
        uint256 denominator = reserveIn * 1000 + amountInWithFee;
        return numerator / denominator;
    }

    function getAmountInV2(uint256 amountOut, uint256 reserveIn, uint256 reserveOut) internal pure returns (uint256) {
        require(amountOut > 0, "Insufficient output");
        require(reserveIn > 0 && reserveOut > 0 && reserveOut > amountOut, "Insufficient liquidity");
        uint256 numerator = reserveIn * amountOut * 1000;
        uint256 denominator = (reserveOut - amountOut) * 997;
        return (numerator / denominator) + 1;
    }

    /// @dev NOTE: _pairForV2 is a placeholder. In prod you should pass the pair address directly rather than deriving
    function _pairForV2(address, address) internal pure returns (address) {
        revert("derive pair off-chain; pass pair address into V2 functions");
    }

    // -------------------------------
    // V3 helpers
    // -------------------------------

    function _isUniswapV3(address pool) internal view returns (bool) {
        try IUniswapV3Pool(pool).slot0() { return true; }
        catch { return false; }
    }

    /// @notice Raw ERC20 balances inside V3 pool (not for pricing)
    // function getBalancesV3(address pool) public view returns (uint256 balance0, uint256 balance1) {
    //     IUniswapV3Pool p = IUniswapV3Pool(pool);
    //     balance0 = IERC20(p.token0()).balanceOf(pool);
    //     balance1 = IERC20(p.token1()).balanceOf(pool);
    // }

    /// @notice Effective reserves derived from liquidity and sqrtPriceX96.
    /// reserve0 = L * 2^96 / sqrtPriceX96
    /// reserve1 = L * sqrtPriceX96 / 2^96
    // function getEffectiveReservesV3(address pool) public view returns (uint256 reserve0, uint256 reserve1) {
    //     IUniswapV3Pool p = IUniswapV3Pool(pool);
    //     (uint160 sqrtPriceX96,,,,,,) = p.slot0();
    //     uint128 liquidity = p.liquidity();
    //     require(liquidity > 0, "no liquidity");
    //     reserve0 = (uint256(liquidity) << 96) / uint256(sqrtPriceX96);
    //     reserve1 = (uint256(liquidity) * uint256(sqrtPriceX96)) >> 96;
    // }

    /// @notice Get V3 pool price two ways: returns sqrtPriceX96 and price token1/token0 in Q96
    function getPriceV3(address pool) public view returns (uint160 sqrtPriceX96, uint256 price1Per0Q96, uint256 price0Per1Q96) {
        IUniswapV3Pool p = IUniswapV3Pool(pool);
        (sqrtPriceX96,,,,,,) = p.slot0();
        // priceX192 = sqrtPriceX96^2 (Q192)
        uint256 priceX192 = uint256(sqrtPriceX96) * uint256(sqrtPriceX96);
        // convert to Q96 by shifting right 96
        price1Per0Q96 = priceX192 >> 96;
        // reciprocal for 0 per 1: compute safely
        if (price1Per0Q96 > 0) {
            price0Per1Q96 = (uint256(1) << 192) / price1Per0Q96;
        } else {
            price0Per1Q96 = 0;
        }
    }

    function sortPools(
        address[] memory pools,
        address[] memory tokens,
        bool borrowTokenSmaller,
        uint8 mode
    ) internal view returns (address[] memory, address[] memory) {
        if (pools.length > 2) return (pools, tokens);

        bool isV3_0 = _isUniswapV3(pools[0]);
        bool isV3_1 = _isUniswapV3(pools[1]);

        Decimal.D256 memory price0;
        Decimal.D256 memory price1;
        address t0;
        address t1;

        if (isV3_0 && isV3_1) {
            (price0, price1, t0, t1) = _getV3Prices(pools, borrowTokenSmaller);
        } else if (!isV3_0 && !isV3_1) {
            (price0, price1, t0, t1) = _getV2Prices(pools, borrowTokenSmaller);
        } else {
            // Cross protocol case
            (price0, price1, t0, t1) = _getCrossProtocolPrices(pools, borrowTokenSmaller);
        }

        bool pool0Higher = !price0.lessThan(price1);

        if (mode == 0) {
            // A→B→A (sell high first)
            (pools[0], pools[1]) = pool0Higher ? (pools[0], pools[1]) : (pools[1], pools[0]);
        } else {
            // borrow low, sell high
            (pools[0], pools[1]) = pool0Higher ? (pools[1], pools[0]) : (pools[0], pools[1]);
        }

        tokens[0] = t0;
        tokens[1] = t1;
        if (mode == 0) tokens[2] = tokens[0];

        return (pools, tokens);
    }


    function _getV2Prices(address[] memory pools, bool borrowTokenSmaller)
        internal
        view
        returns (Decimal.D256 memory price0, Decimal.D256 memory price1, address t0, address t1){
        
        address token0 = IUniswapV2Pair(pools[0]).token0();
        address token1 = IUniswapV2Pair(pools[0]).token1();

        (uint256 r00, uint256 r01, ) = IUniswapV2Pair(pools[0]).getReserves();
        (uint256 r10, uint256 r11, ) = IUniswapV2Pair(pools[1]).getReserves();

        (price0, price1, t0, t1) = borrowTokenSmaller
            ? (Decimal.from(r00).div(r01), Decimal.from(r10).div(r11), token0, token1)
            : (Decimal.from(r01).div(r00), Decimal.from(r11).div(r10), token1, token0);
    }

    function _getV3Prices(address[] memory pools, bool borrowTokenSmaller)
        internal
        view
        returns (Decimal.D256 memory price0, Decimal.D256 memory price1, address t0, address t1)
    {
        address token0 = IUniswapV3Pool(pools[0]).token0();
        address token1 = IUniswapV3Pool(pools[0]).token1();

        (, uint256 p0Price1Per0Q96, uint256 p0Price0Per1Q96) = getPriceV3(pools[0]);
        (, uint256 p1Price1Per0Q96, uint256 p1Price0Per1Q96) = getPriceV3(pools[1]);

        if (borrowTokenSmaller) {
            return (
                Decimal.from(p0Price1Per0Q96),
                Decimal.from(p1Price1Per0Q96),
                token0,
                token1
            );
        } else {
            return (
                Decimal.from(p0Price0Per1Q96),
                Decimal.from(p1Price0Per1Q96),
                token1,
                token0
            );
        }
    }

    function _getCrossProtocolPrices(address[] memory pools, bool borrowTokenSmaller)
        internal
        view
        returns (Decimal.D256 memory price0, Decimal.D256 memory price1, address t0, address t1)
    {
        bool isV3_0 = _isUniswapV3(pools[0]);

        // Get common token pair reference
        address token0;
        address token1;

        if (isV3_0) {
            token0 = IUniswapV3Pool(pools[0]).token0();
            token1 = IUniswapV3Pool(pools[0]).token1();
        } else {
            token0 = IUniswapV2Pair(pools[0]).token0();
            token1 = IUniswapV2Pair(pools[0]).token1();
        }

        uint256 p0Q96;
        uint256 p1Q96;

        if (isV3_0) {
            (, uint256 p1Per0, uint256 p0Per1) = getPriceV3(pools[0]);
            p0Q96 = borrowTokenSmaller ? p1Per0 : p0Per1;
        } else {
            (uint112 r0, uint112 r1, ) = IUniswapV2Pair(pools[0]).getReserves();
            p0Q96 = borrowTokenSmaller
                ? (uint256(r1) << 96) / uint256(r0)
                : (uint256(r0) << 96) / uint256(r1);
        }

        if (_isUniswapV3(pools[1])) {
            (, uint256 p1Per0, uint256 p0Per1) = getPriceV3(pools[1]);
            p1Q96 = borrowTokenSmaller ? p1Per0 : p0Per1;
        } else {
            (uint112 r0, uint112 r1, ) = IUniswapV2Pair(pools[1]).getReserves();
            p1Q96 = borrowTokenSmaller
                ? (uint256(r1) << 96) / uint256(r0)
                : (uint256(r0) << 96) / uint256(r1);
        }

        return (
            Decimal.from(p0Q96),
            Decimal.from(p1Q96),
            borrowTokenSmaller ? token0 : token1,
            borrowTokenSmaller ? token1 : token0
        );
    }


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
    // -------------------------------
    // V3: Full simulation (exact-in and exact-out)
    // - Uses tickBitmap scanning for next initialized tick (efficient)
    // - Implements swap step math similar to Uniswap V3 SwapMath
    // - IMPORTANT: heavy; intended for off-chain eth_call
    // -------------------------------

    /// @notice Simulate an exact-input swap on V3 pool. Returns amountOut.
//     function simulateSwapExactInputV3(
//         address pool,
//         address tokenIn,
//         uint256 amountIn
//     ) external view returns (uint256 amountOut) {
//         require(amountIn > 0, "zero amountIn");
//         IUniswapV3PoolExt p = IUniswapV3PoolExt(pool);
//         (uint160 sqrtPX96, int24 tick,,,,,) = p.slot0();
//         uint128 liquidity = p.liquidity();
//         require(liquidity > 0, "no liquidity");

//         bool zeroForOne = tokenIn == p.token0();
//         uint24 fee = p.fee();

//         uint160 sqrtP = sqrtPX96;
//         int24 currentTick = tick;
//         uint128 L = liquidity;
//         uint256 remaining = amountIn;
//         uint256 outAccum = 0;

//         while (remaining > 0 && L > 0) {
//             int24 nextTick = _nextInitializedTickWithinOneWord(p, currentTick, zeroForOne);
//             uint160 sqrtPNext = TickMath.getSqrtRatioAtTick(nextTick);
//             StepStateIn memory param = StepStateIn(sqrtP, sqrtPNext, nextTick, L, remaining, outAccum);
//             if (zeroForOne) {
//                 (remaining, outAccum, sqrtP, L, currentTick) =
//                     _stepExactInputZeroForOne(p, param, fee);
//             } else {
//                 (remaining, outAccum, sqrtP, L, currentTick) =
//                     _stepExactInputOneForZero(p, param, fee);
//             }
//         }

//         return outAccum;
//     }

//     function _stepExactInputZeroForOne(
//         IUniswapV3PoolExt p,
//         StepStateIn memory param,
//         uint24 fee
//     ) private view returns (uint256, uint256, uint160, uint128, int24) {
//         // simplify by delegating whole-tick and partial-tick cases to small helpers
//         uint256 amount0Max = _amount0Delta(param.L, param.sqrtPNext, param.sqrtP, true);
//         uint256 remainingAfterFee = (param.remaining * (FEE_DENOMINATOR - fee)) / FEE_DENOMINATOR;

//         if (remainingAfterFee >= amount0Max) {
//             return _stepExactInputZeroForOneWhole(p, param, amount0Max, remainingAfterFee);
//         } else {
//             return _stepExactInputZeroForOnePartial(param, remainingAfterFee);
//         }
//     }

//     function _stepExactInputZeroForOneWhole(
//         IUniswapV3PoolExt p,
//         StepStateIn memory param,
//         uint256 amount0Max,
//         uint256 remainingAfterFee
//     ) private view returns (uint256 remaining, uint256 outAccum, uint160 sqrtP, uint128 L, int24 nextTick) {
//         uint256 feeAmount = param.remaining - remainingAfterFee;
//         uint256 amount1 = _amount1Delta(param.L, param.sqrtPNext, param.sqrtP, false);

//         remaining = param.remaining - amount0Max - feeAmount;
//         outAccum = param.outAccum + amount1;
//         sqrtP = param.sqrtPNext;
//         int128 liquidityNet = _tickLiquidityNet(p, param.nextTick);
//         L = _updateLiquidityCross(param.L, liquidityNet, false);
//         nextTick = param.nextTick - 1;
//     }

//     function _stepExactInputZeroForOnePartial(
//         StepStateIn memory param,
//         uint256 remainingAfterFee
//     ) private pure returns (uint256 remaining, uint256 outAccum, uint160 sqrtP, uint128 L, int24 nextTick) {
//         uint160 newSqrtP = _getNewSqrtPriceFromAmount0(param.L, param.sqrtP, remainingAfterFee);
//         uint256 amount1 = _amount1Delta(param.L, newSqrtP, param.sqrtP, false);

//         remaining = 0;
//         outAccum = param.outAccum + amount1;
//         sqrtP = newSqrtP;
//         L = param.L;
//         nextTick = TickMath.getTickAtSqrtRatio(sqrtP);
//     }

//     function _stepExactInputOneForZero(
//         IUniswapV3PoolExt p,
//         StepStateIn memory param,
//         uint24 fee
//     ) private view returns (uint256, uint256, uint160, uint128, int24) {
//         // scoping blocks to reduce live variables
//         uint256 amount1Max;
//         uint256 remainingAfterFee;
//         {
//             amount1Max = _amount1Delta(param.L, param.sqrtP, param.sqrtPNext, true);
//             remainingAfterFee = (param.remaining * (FEE_DENOMINATOR - fee)) / FEE_DENOMINATOR;
//         }

//         if (remainingAfterFee >= amount1Max) {
//             uint256 feeAmount;
//             uint256 amount0;
//             {
//                 feeAmount = param.remaining - remainingAfterFee;
//                 amount0 = _amount0Delta(param.L, param.sqrtP, param.sqrtPNext, false);
//             }

//             param.remaining = param.remaining - amount1Max - feeAmount;
//             param.outAccum += amount0;
//             param.sqrtP = param.sqrtPNext;
//             int128 liquidityNet = _tickLiquidityNet(p, param.nextTick);
//             param.L = _updateLiquidityCross(param.L, liquidityNet, true);
//             return (param.remaining, param.outAccum, param.sqrtP, param.L, param.nextTick);
//         } else {
//             uint160 newSqrtP;
//             uint256 amount0;
//             {
//                 newSqrtP = _getNewSqrtPriceFromAmount1(param.L, param.sqrtP, remainingAfterFee);
//                 amount0 = _amount0Delta(param.L, param.sqrtP, newSqrtP, false);
//             }

//             param.remaining = 0;
//             param.outAccum += amount0;
//             param.sqrtP = newSqrtP;
//             int24 newTick = TickMath.getTickAtSqrtRatio(param.sqrtP);
//             return (param.remaining, param.outAccum, param.sqrtP, param.L, newTick);
//         }
//     }

//     /// @notice Simulate an exact-output swap on V3 pool. Returns amountIn required (gross, before fee)
//     function simulateSwapExactOutputV3(
//         address pool,
//         address tokenOut,
//         uint256 amountOutDesired
//     ) external view returns (uint256 amountInRequired) {
//         require(amountOutDesired > 0, "zero amountOut");
//         IUniswapV3PoolExt p = IUniswapV3PoolExt(pool);
//         (uint160 sqrtPX96, int24 tick,,,,,) = p.slot0();
//         uint128 liquidity = p.liquidity();
//         require(liquidity > 0, "no liquidity");

//         bool zeroForOne = tokenOut == p.token1();
//         uint24 fee = p.fee();

//         uint160 sqrtP = sqrtPX96;
//         int24 currentTick = tick;
//         uint128 L = liquidity;
//         uint256 remainingOut = amountOutDesired;
//         uint256 inAccum = 0;

//         while (remainingOut > 0 && L > 0) {
//             int24 nextTick = _nextInitializedTickWithinOneWord(p, currentTick, zeroForOne);
//             uint160 sqrtPNext = TickMath.getSqrtRatioAtTick(nextTick);
//             StepStateOut memory param = StepStateOut(sqrtP, sqrtPNext, nextTick, L, remainingOut, inAccum);
//             if (zeroForOne) {
//                 (remainingOut, inAccum, sqrtP, L, currentTick) =
//                     _stepZeroForOne(p, param, fee);
//             } else {
//                 (remainingOut, inAccum, sqrtP, L, currentTick) =
//                     _stepOneForZero(p, param, fee);
//             }
//         }

//         require(remainingOut == 0, "insufficient liquidity to satisfy desired output");
//         return inAccum;
//     }

//     function _stepZeroForOne(
//         IUniswapV3PoolExt p,
//         StepStateOut memory param,
//         uint24 fee
//     ) private view returns (uint256, uint256, uint160, uint128, int24) {
//         // scoping blocks to avoid stack-too-deep
//         uint256 amount1Max;
//         {
//             amount1Max = _amount1Delta(param.L, param.sqrtPNext, param.sqrtP, false);
//         }

//         if (amount1Max >= param.remainingOut) {
//             uint160 newSqrtP;
//             uint256 amount0AfterFee;
//             uint256 amount0Gross;
//             {
//                 newSqrtP = _getSqrtPriceForAmount1(param.L, param.sqrtP, param.remainingOut);
//                 amount0AfterFee = _amount0Delta(param.L, newSqrtP, param.sqrtP, true);
//                 amount0Gross = _grossUp(amount0AfterFee, fee);
//             }

//             param.inAccum += amount0Gross;
//             param.remainingOut = 0;
//             return (param.remainingOut, param.inAccum, param.sqrtP, param.L, param.nextTick);
//         } else {
//             uint256 amount0MaxAfterFee;
//             uint256 amount0Gross;
//             {
//                 amount0MaxAfterFee = _amount0Delta(param.L, param.sqrtPNext, param.sqrtP, true);
//                 amount0Gross = _grossUp(amount0MaxAfterFee, fee);
//             }

//             param.inAccum += amount0Gross;
//             param.remainingOut -= amount1Max;
//             param.sqrtP = param.sqrtPNext;
//             int128 liquidityNet = _tickLiquidityNet(p, param.nextTick);
//             param.L = _updateLiquidityCross(param.L, liquidityNet, false);
//             return (param.remainingOut, param.inAccum, param.sqrtP, param.L, param.nextTick - 1);
//         }
//     }

//     function _stepOneForZero(
//         IUniswapV3PoolExt p,
//         StepStateOut memory param,
//         uint24 fee
//     ) private view returns (uint256, uint256, uint160, uint128, int24) {
//         // scoping blocks to avoid stack-too-deep
//         uint256 amount0Max;
//         {
//             amount0Max = _amount0Delta(param.L, param.sqrtP, param.sqrtPNext, false);
//         }

//         if (amount0Max >= param.remainingOut) {
//             uint160 newSqrtP;
//             uint256 amount1AfterFee;
//             uint256 amount1Gross;
//             {
//                 newSqrtP = _getSqrtPriceForAmount0(param.L, param.sqrtP, param.remainingOut);
//                 amount1AfterFee = _amount1Delta(param.L, param.sqrtP, newSqrtP, true);
//                 amount1Gross = _grossUp(amount1AfterFee, fee);
//             }

//             param.inAccum += amount1Gross;
//             param.remainingOut = 0;
//             return (param.remainingOut, param.inAccum, param.sqrtP, param.L, param.nextTick);
//         } else {
//             uint256 amount1MaxAfterFee;
//             uint256 amount1Gross;
//             {
//                 amount1MaxAfterFee = _amount1Delta(param.L, param.sqrtP, param.sqrtPNext, true);
//                 amount1Gross = _grossUp(amount1MaxAfterFee, fee);
//             }

//             param.inAccum += amount1Gross;
//             param.remainingOut -= amount0Max;
//             param.sqrtP = param.sqrtPNext;
//             int128 liquidityNet = _tickLiquidityNet(p, param.nextTick);
//             param.L = _updateLiquidityCross(param.L, liquidityNet, true);
//             return (param.remainingOut, param.inAccum, param.sqrtP, param.L, param.nextTick);
//         }
//     }

//     function _grossUp(uint256 amountAfterFee, uint24 fee) private pure returns (uint256) {
//         return (amountAfterFee * FEE_DENOMINATOR + (FEE_DENOMINATOR - fee) - 1) / (FEE_DENOMINATOR - fee);
//     }

//     // -------------------------------
//     // Tick bitmap walker (efficient search for next initialized tick)
//     // This code adapts the logic from Uniswap V3 periphery's TickBitmap library.
//     // It uses tickSpacing and tickBitmap(wordPosition) to find the next initialized tick word and bit.
//     // -------------------------------

//     function _nextInitializedTickWithinOneWord(IUniswapV3PoolExt pool, int24 tick, bool zeroForOne) internal view returns (int24) {
//         int24 tickSpacing = pool.tickSpacing();
//         int24 compressed = tick / tickSpacing;
//         if (tick < 0 && tick % tickSpacing != 0) compressed--; // floored division

//         if (zeroForOne) {
//             // search to left => wordPosition decreases
//             int16 wordPos = int16(compressed >> 8);
//             uint256 mask;
//             uint256 word;
//             // int24 leastSignificantBitIndex;
//             // scan words downward until we find a non-zero word
//             for (int i = 0; i < 256; i++) {
//                 // careful conversion
//                 word = pool.tickBitmap(wordPos);
//                 // build mask to zero out bits to the right of current bit within this word
//                 uint8 bitPos = uint8(uint24(compressed) % 256);
//                 mask = (uint256(1) << (bitPos + 1)) - 1; // lower bits set
//                 uint256 masked = word & mask;
//                 if (masked != 0) {
//                     // find most significant set bit (leftmost within mask)
//                     // convert masked to find msb index
//                     uint256 msbIndex = _msb(masked); // 0..255
//                     int24 nextCompressed = (int24(wordPos) << 8) + int24(msbIndex);
//                     return nextCompressed * tickSpacing;
//                 }
//                 wordPos--;
//             }
//             return TickMath.MIN_TICK;
//         } else {
//             // search to right => wordPosition increases
//             int16 wordPos = int16(compressed >> 8);
//             uint256 word;
//             for (int i = 0; i < 256; i++) {
//                 word = pool.tickBitmap(wordPos);
//                 uint8 bitPos = uint8(uint24(compressed) % 256);
//                 // mask out bits to the left of current bit
//                 uint256 mask = ~((uint256(1) << (bitPos + 1)) - 1);
//                 uint256 masked = word & mask;
//                 if (masked != 0) {
//                     uint256 lsbIndex = _lsb(masked);
//                     int24 nextCompressed = (int24(wordPos) << 8) + int24(lsbIndex);
//                     return nextCompressed * tickSpacing;
//                 }
//                 wordPos++;
//             }
//             return TickMath.MAX_TICK;
//         }
//     }

//     // Returns index of least significant set bit (0-based) for non-zero x
//     function _lsb(uint256 x) internal pure returns (uint8) {
//         require(x > 0, "lsb of zero");
//         uint8 idx = 0;
//         while ((x & 1) == 0) {
//             x >>= 1;
//             idx++;
//         }
//         return idx;
//     }

//     // find most significant bit index 0..255
//     function _msb(uint256 x) internal pure returns (uint8) {
//         require(x > 0, "msb of zero");
//         uint8 r = 0;
//         if (x >= 2**128) { x >>= 128; r += 128; }
//         if (x >= 2**64) { x >>= 64; r += 64; }
//         if (x >= 2**32) { x >>= 32; r += 32; }
//         if (x >= 2**16) { x >>= 16; r += 16; }
//         if (x >= 2**8) { x >>= 8; r += 8; }
//         if (x >= 2**4) { x >>= 4; r += 4; }
//         if (x >= 2**2) { x >>= 2; r += 2; }
//         if (x >= 2**1) { /* x >>= 1; */ r += 1; }
//         return r;
//     }

//     // count trailing zero bits (for lsb). We'll implement by scanning
//     function _trailingZeroBits(uint256 x) internal pure returns (uint8) {
//         uint8 n = 0;
//         if (x & type(uint128).max == 0) { n += 128; x >>= 128; }
//         if (x & type(uint64).max == 0) { n += 64; x >>= 64; }
//         if (x & type(uint32).max == 0) { n += 32; x >>= 32; }
//         if (x & type(uint16).max == 0) { n += 16; x >>= 16; }
//         if (x & type(uint8).max == 0) { n += 8; x >>= 8; }
//         while ((x & 1) == 0) { n++; x >>= 1; }
//         return n;
//     }

//     // -------------------------------
//     // V3 math helpers (deltas and sqrt updates)
//     // -------------------------------

//     function _amount0Delta(uint128 liquidity, uint160 sqrtA, uint160 sqrtB, bool roundUp) internal pure returns (uint256) {
//         if (sqrtA >= sqrtB) return 0;
//         // amount0 = L * (sqrtB - sqrtA) / (sqrtB * sqrtA) * Q96
//         uint256 num = uint256(liquidity) * (uint256(sqrtB) - uint256(sqrtA)) * Q96;
//         uint256 den = uint256(sqrtB) * uint256(sqrtA);
//         if (roundUp) return (num + den - 1) / den;
//         return num / den;
//     }

//     function _amount1Delta(uint128 liquidity, uint160 sqrtA, uint160 sqrtB, bool roundUp) internal pure returns (uint256) {
//         if (sqrtA >= sqrtB) return 0;
//         uint256 diff = uint256(sqrtB) - uint256(sqrtA);
//         uint256 res = uint256(liquidity) * diff;
//         if (roundUp) return res;
//         return res;
//     }

//     function _getNewSqrtPriceFromAmount0(uint128 liquidity, uint160 sqrtP, uint256 amount0) internal pure returns (uint160) {
//         if (amount0 == 0) return sqrtP;
//         uint256 numerator = uint256(liquidity) * uint256(sqrtP) * Q96;
//         uint256 denom = amount0 * uint256(sqrtP) + uint256(liquidity) * Q96;
//         uint256 newSqrt = (numerator + denom - 1) / denom;
//         require(newSqrt < type(uint160).max, "overflow sqrt");
//         return uint160(newSqrt);
//     }

//     function _getNewSqrtPriceFromAmount1(uint128 liquidity, uint160 sqrtP, uint256 amount1) internal pure returns (uint160) {
//         if (amount1 == 0) return sqrtP;
//         uint256 newSqrt = uint256(sqrtP) + (amount1 / uint256(liquidity));
//         require(newSqrt < type(uint160).max, "overflow sqrt");
//         return uint160(newSqrt);
//     }

//     // For exact-output path helpers: compute sqrt price that would produce amount1 (or amount0)
//     function _getSqrtPriceForAmount1(uint128 liquidity, uint160 sqrtP, uint256 amount1) internal pure returns (uint160) {
//         // we want sqrtP' such that amount1 = L * (sqrtP' - sqrtP)
//         uint256 newSqrt = uint256(sqrtP) + (amount1 / uint256(liquidity));
//         require(newSqrt < type(uint160).max, "overflow");
//         return uint160(newSqrt);
//     }

//     function _getSqrtPriceForAmount0(uint128 liquidity, uint160 sqrtP, uint256 amount0) internal pure returns (uint160) {
//         // solve for sqrtP' in amount0 = L * (sqrtP - sqrtP') / (sqrtP * sqrtP') * Q96
//         if (amount0 == 0) return sqrtP;
//         uint256 numerator = uint256(liquidity) * uint256(sqrtP) * Q96;
//         uint256 denom = amount0 * uint256(sqrtP) + uint256(liquidity) * Q96;
//         uint256 newSqrt = (numerator + denom - 1) / denom;
//         require(newSqrt < type(uint160).max, "overflow");
//         return uint160(newSqrt);
//     }

//     function _tickLiquidityNet(IUniswapV3PoolExt pool, int24 tick) internal view returns (int128 liquidityNet) {
//         (, liquidityNet, , , , , ,) = pool.ticks(tick);
//     }

//     function _updateLiquidityCross(uint128 current, int128 liquidityNet, bool add) internal pure returns (uint128) {
//         if (liquidityNet == 0) return current;
//         if (liquidityNet > 0) {
//             return add ? current + uint128(uint128(liquidityNet)) : current - uint128(uint128(liquidityNet));
//         } else {
//             return add ? current - uint128(uint128(-liquidityNet)) : current + uint128(uint128(-liquidityNet));
//         }
//     }

}
