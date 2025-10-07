// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;
pragma abicoder v2;

import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/utils/ReentrancyGuard.sol";

import "./interfaces/IUniswapV2Pair.sol";
import "./interfaces/IUniswapV3Pool.sol";
import "./interfaces/IUniswapV3Quoter.sol";
import "./interfaces/IWETH.sol";
import "./interfaces/IAavePool.sol";
import "./interfaces/IBalancerVault.sol";

struct ArbitrageData {
    address[] tokens;
    address[] pools;
    uint256 amountIn;
    address borrowToken;
    address profitToken;
    uint24[] fees;
    uint256 minProfit;
    uint8 mode;
}

struct V2CallbackPayload {
    ArbitrageData arb;
    uint256 borrowed;
    address debtToken;
    uint256 debtAmount;
    address targetPool;
    uint256 expectedOut;
}

contract ArbitrageExecutor is Ownable, ReentrancyGuard {
    using SafeERC20 for IERC20;

    address public immutable WETH;
    address public immutable v3Quoter;
    address public immutable AAVE_POOL;
    address public immutable BALANCER_VAULT;

    event FlashloanInitiated(address indexed token, uint256 amount);
    event FlashSwapV2Initiated(address indexed pool, uint256 amount);
    event FlashSwapV3Initiated(address indexed pool, uint256 amount);
    event ArbitrageExecuted(address indexed profitToken, uint256 profitAmount);

    constructor(
        address _weth,
        address _v3Quoter,
        address _aave,
        address _balancer
    ) Ownable(msg.sender) {
        WETH = _weth;
        v3Quoter = _v3Quoter;
        AAVE_POOL = _aave;
        BALANCER_VAULT = _balancer;
    }

    function execute(
        ArbitrageData memory arb,
        bool forceAave,
        bool forceBalancer
    ) external onlyOwner nonReentrant {
        require(arb.tokens.length == 2, "Only 2-hop");
        require(arb.pools.length == 1, "Path mismatch");

        (ArbitrageData memory arbData, uint256 borrowAmt) = _determineBorrowAmount(arb);
        require(borrowAmt > 0, "Invalid borrowAmt");

        require(getProfitability(arbData, borrowAmt) > arb.minProfit, "Unprofitable");

        bytes memory payload = abi.encode(arbData, borrowAmt);

        if (forceAave) {
            _initiateAaveFlashloan(arbData, borrowAmt, payload);
        } else if (forceBalancer) {
            _initiateBalancerFlashloan(arbData, borrowAmt, payload);
        } else {
            _initiatePoolFlashswap(arbData, borrowAmt, payload);
        }
    }

    function _determineBorrowAmount(ArbitrageData memory arb) internal view returns (ArbitrageData memory, uint256) {
        IUniswapV2Pair pair0 = IUniswapV2Pair(arb.pools[0]);
        IUniswapV2Pair pair1 = IUniswapV2Pair(arb.pools[1]);

        require(pair0.token0() == arb.borrowToken || pair0.token1() == arb.borrowToken, "Invalid borrow token");
        require(pair0.token0() < pair0.token1() && pair1.token0() < pair1.token1(), "Non standard uniswap AMM pair");
        require(pair1.token0() == pair0.token0(), "Must be same pair");
        bool borrowTokenSmaller = (arb.borrowToken == pair0.token0());

        if (!borrowTokenSmaller) {
            (arb.pools[0], arb.pools[1]) = (arb.pools[1], arb.pools[0]);
            (arb.tokens[0], arb.tokens[1]) = (arb.tokens[1], arb.tokens[0]);
            if (arb.fees.length == 2) (arb.fees[0], arb.fees[1]) = (arb.fees[1], arb.fees[0]);
        }

        if (arb.amountIn > 0) return (arb, arb.amountIn);

        if (! _isV3(arb.pools[0])) {
            (uint112 r0, uint112 r1,) = pair0.getReserves();
            (uint112 rs0, ,) = pair1.getReserves();
            uint256 res0 = arb.borrowToken == pair0.token0() ? uint256(r0) : uint256(r1);
            return (arb, calcOptimalV2Borrow(res0, rs0));
        } else {
            return (arb, estimateOptimalV3Borrow(arb.tokens, arb.fees));
        }
    }

    function calcOptimalV2Borrow(uint256 res0, uint256 rs0) internal pure returns (uint256) {
        uint256 prod = res0 * rs0 * 997;
        uint256 sqrtProd = sqrt(prod);
        uint256 optimal = (sqrtProd * 1000 / 997) - (res0 * 1000 / 997);
        return optimal;
    }

    function estimateOptimalV3Borrow(address[] memory tokens, uint24[] memory fees) internal view returns (uint256) {
        uint256[3] memory samples = [uint256(1e18), 1e19, 1e20];
        uint256 best;
        uint256 bestOut;
        for (uint i = 0; i < 3; i++) {
            try IUniswapV3Quoter(v3Quoter).quoteExactInputSingle(tokens[0], tokens[1], fees[0], samples[i], 0) returns (uint256 out) {
                if (out > bestOut) {
                    bestOut = out;
                    best = samples[i];
                }
            } catch {}
        }
        return best;
    }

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

    function _isV3(address pool) internal view returns (bool) {
        try IUniswapV3Pool(pool).slot0() returns (uint160, int24, uint16, uint16, uint16, uint8, bool) {} catch { return false; }
        return true;
    }

    function getAmountOutV2(uint256 amountIn, uint256 reserveIn, uint256 reserveOut) internal pure returns (uint256 amountOut) {
        if (amountIn == 0) return 0;
        uint256 amountInWithFee = amountIn * 997;
        uint256 numerator = amountInWithFee * reserveOut;
        uint256 denominator = reserveIn * 1000 + amountInWithFee;
        amountOut = numerator / denominator;
    }

    function getAmountInV2(uint256 amountOut, uint256 reserveIn, uint256 reserveOut) internal pure returns (uint256 amountIn) {
        if (amountOut == 0) return 0;
        uint256 numerator = reserveIn * amountOut * 1000;
        uint256 denominator = reserveOut * 997 - amountOut * 997;
        amountIn = (numerator / denominator) + 1;
    }

    function _initiateAaveFlashloan(ArbitrageData memory arb, uint256 borrowAmt, bytes memory payload) internal {
        address[] memory assets = new address[](1);
        assets[0] = arb.borrowToken;
        uint256[] memory amts = new uint256[](1);
        amts[0] = borrowAmt;
        uint256[] memory modes = new uint256[](1);
        modes[0] = 0;

        IAavePool(AAVE_POOL).flashLoan(address(this), assets, amts, modes, address(this), payload, 0);

        emit FlashloanInitiated(arb.borrowToken, borrowAmt);
    }

    function _initiateBalancerFlashloan(ArbitrageData memory arb, uint256 borrowAmt, bytes memory payload) internal {
        address[] memory assets = new address[](1);
        assets[0] = arb.borrowToken;
        uint256[] memory amts = new uint256[](1);
        amts[0] = borrowAmt;

        IBalancerVault(BALANCER_VAULT).flashLoan(address(this), assets, amts, payload);
        emit FlashloanInitiated(arb.borrowToken, borrowAmt);
    }

    function _initiatePoolFlashswap(ArbitrageData memory arb, uint256 borrowAmt, bytes memory payload) internal {
        if (_isV3(arb.pools[0])) {
            if (arb.mode == 0) {
                IUniswapV3Pool(arb.pools[0]).flash(address(this), borrowAmt, 0, payload);
                emit FlashSwapV3Initiated(arb.pools[0], borrowAmt);
            } else {
                (ArbitrageData memory arbData, uint256 borrowAmount) = abi.decode(payload, (ArbitrageData, uint256));
                bytes memory data = abi.encode(uint8(1), arbData, borrowAmount);
                bool zeroForOne = (arb.borrowToken == IUniswapV3Pool(arb.pools[0]).token0());
                IUniswapV3Pool(arb.pools[0]).swap(address(this), zeroForOne, -int256(borrowAmt), 0, data);
                emit FlashSwapV3Initiated(arb.pools[0], borrowAmt);
            }
        } else {
            IUniswapV2Pair p = IUniswapV2Pair(arb.pools[0]);
            address token0 = p.token0();
            (uint112 r0, uint112 r1,) = p.getReserves();
            address debtToken = token0 == arb.borrowToken ? p.token1() : token0;
            uint256 debtAmount = arb.borrowToken == token0 ? getAmountInV2(uint256(borrowAmt), uint256(r0), uint256(r1)) : getAmountInV2(uint256(borrowAmt), uint256(r1), uint256(r0));

            V2CallbackPayload memory cb;
            address sellPool = arb.pools[1];
            uint256 expectedOut;
            if (_isV3(sellPool)) {
                expectedOut = IUniswapV3Quoter(v3Quoter).quoteExactInputSingle(arb.borrowToken, debtToken, arb.fees[1], borrowAmt, 0);
            } else {
                (uint112 rs0, uint112 rs1,) = IUniswapV2Pair(sellPool).getReserves();
                expectedOut = arb.borrowToken == token0 ? getAmountOutV2(borrowAmt, uint256(rs0), uint256(rs1)) : getAmountOutV2(borrowAmt, uint256(rs1), uint256(rs0));
            }
            cb.arb = arb;
            cb.borrowed = borrowAmt;
            cb.debtToken = debtToken;
            cb.debtAmount = debtAmount;
            cb.targetPool = sellPool;
            cb.expectedOut = expectedOut;
            bytes memory data = abi.encode(cb);
            (uint256 amount0Out, uint256 amount1Out) = arb.borrowToken == token0 ? (borrowAmt, uint256(0)) : (uint256(0), borrowAmt);
            
            p.swap(amount0Out, amount1Out, address(this), data);

            emit FlashSwapV2Initiated(address(p), borrowAmt);
        }
    }

    function executeOperation(address[] calldata assets, uint256[] calldata amounts, uint256[] calldata premiums, address initiator, bytes calldata params) external returns (bool) {
        require(msg.sender == AAVE_POOL, "AAVE: unauthorized");
        require(initiator == address(this), "AAVE: invalid initiator");

        (ArbitrageData memory arb, uint256 borrowed) = abi.decode(params, (ArbitrageData, uint256));

        _executeTrade(arb, borrowed);

        uint256 repay = amounts[0] + premiums[0];
        IERC20(assets[0]).safeTransfer(AAVE_POOL, repay);

        _processProfit(arb);
        emit ArbitrageExecuted(arb.profitToken, IERC20(arb.profitToken).balanceOf(address(this)));
        return true;
    }

    function receiveFlashLoan(address[] memory tokens, uint256[] memory amounts, uint256[] memory feeAmounts, bytes memory userData) external {
        require(msg.sender == BALANCER_VAULT, "BAL: unauthorized");
        (ArbitrageData memory arb, uint256 borrowed) = abi.decode(userData, (ArbitrageData, uint256));

        _executeTrade(arb, borrowed);

        uint256 repay = amounts[0] + feeAmounts[0];
        IERC20(tokens[0]).safeTransfer(BALANCER_VAULT, repay);

        _processProfit(arb);
        emit ArbitrageExecuted(arb.profitToken, IERC20(arb.profitToken).balanceOf(address(this)));
    }

    function uniswapV2Call(address sender, uint amount0, uint amount1, bytes calldata data) external {
        V2CallbackPayload memory cb = abi.decode(data, (V2CallbackPayload));
        require(msg.sender == cb.arb.pools[0], "V2 callback: unexpected pair");
        require(sender == address(this), "V2 callback: not from this contract");

        uint256 borrowed = amount0 > 0 ? amount0 : amount1;
        address borrowToken = cb.arb.borrowToken;
        address debtToken = cb.debtToken;
        address sellPool = cb.targetPool;
        uint256 debtAmount = cb.debtAmount;
        uint256 expectedOut = cb.expectedOut;

        if (cb.arb.mode == 0){
            _executeTrade(cb.arb, borrowed);
        }else{
            if (_isV3(sellPool)) {
                IUniswapV3Pool sellP = IUniswapV3Pool(sellPool);
                bool zeroForOne = borrowToken == sellP.token0();
                (int256 amountOut0, int256 amountOut1) = sellP.swap(address(this), zeroForOne, int256(borrowed), 0, abi.encode(uint8(1), borrowToken, debtToken));
                uint256 out = zeroForOne ? uint256(-int256(amountOut1)) : uint256(-int256(amountOut0));
                require(out >= expectedOut, "V3 swap: insufficient out");

            } else {
                IERC20(borrowToken).safeTransfer(sellPool, borrowed);

                IUniswapV2Pair sellP = IUniswapV2Pair(sellPool);

                uint256 amount0Out = debtToken == sellP.token0() ? expectedOut : 0;
                uint256 amount1Out = debtToken == sellP.token0() ? 0 : expectedOut;

                sellP.swap(amount0Out, amount1Out, address(this), "");
            }
        }
        if (cb.arb.mode == 0){
            uint256 fee = (debtAmount * 3)/ 1000;
            require(IERC20(borrowToken).balanceOf(address(this)) >= debtAmount + fee, "V2 callback: insufficient borrowToken");
            IERC20(borrowToken).safeTransfer(msg.sender, debtAmount + fee);
        }else{
            require(IERC20(debtToken).balanceOf(address(this)) >= debtAmount, "V2 callback: insufficient debtToken");
            IERC20(debtToken).safeTransfer(msg.sender, debtAmount);
        }
        _processProfit(cb.arb);
        emit ArbitrageExecuted(cb.arb.profitToken, IERC20(cb.arb.profitToken).balanceOf(address(this)));
    }

    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        uint8 mode = abi.decode(data, (uint8));
        if (mode == 1) {
            address tokenIn = abi.decode(data[32:], (address));
            
            address requiredToken = amount0Delta > 0 ? IUniswapV3Pool(msg.sender).token0() : IUniswapV3Pool(msg.sender).token1();
            
            uint256 requiredAmount = amount0Delta > 0 ? uint256(amount0Delta) : uint256(amount1Delta);

            require(requiredToken == tokenIn, "V3 simple swap: input mismatch");
            
            require(IERC20(requiredToken).balanceOf(address(this)) >= requiredAmount, "V3 simple swap: insufficient balance");
            IERC20(requiredToken).safeTransfer(msg.sender, requiredAmount);
            return;
        }
        (, ArbitrageData memory arb, ) = abi.decode(data, (uint8, ArbitrageData, uint256));
        require(msg.sender == arb.pools[0], "V3 swap callback: unexpected pool");

        bool borrowedIsToken0 = amount0Delta < 0;
        uint256 borrowedAmount = borrowedIsToken0 ? uint256(-amount0Delta) : uint256(-amount1Delta);
        address token0 = IUniswapV3Pool(arb.pools[0]).token0();
        address token1 = IUniswapV3Pool(arb.pools[0]).token1();
        address borrowedToken = borrowedIsToken0 ? token0 : token1;

        if (arb.mode == 0) {
            revert("V3 swap: SameTokenRepay not supported here");
        } else {
            require(arb.pools.length >= 2, "V3 swap repay-other needs poolOut");
            address poolOut = arb.pools[1];
            address tokenA = borrowedToken;
            address tokenB = arb.tokens[1];

            if (_isV3(poolOut)) {
                IUniswapV3Pool pOut = IUniswapV3Pool(poolOut);
                bool zeroForOneOut = (tokenA == pOut.token0());
                pOut.swap(address(this), zeroForOneOut, int256(borrowedAmount), 0, abi.encode(uint8(1), tokenA, tokenB));
            } else {
                IUniswapV2Pair sellPool = IUniswapV2Pair(poolOut);
                IERC20(tokenA).safeTransfer(poolOut, borrowedAmount);
                (uint112 r0s, uint112 r1s,) = sellPool.getReserves();
                (uint256 resInS, uint256 resOutS) = tokenA == sellPool.token0() ? (uint256(r0s), uint256(r1s)) : (uint256(r1s), uint256(r0s));
                uint256 amountBOut = getAmountOutV2(borrowedAmount, resInS, resOutS);
                uint256 out0 = tokenB == sellPool.token0() ? amountBOut : 0;
                uint256 out1 = tokenB == sellPool.token0() ? 0 : amountBOut;
                sellPool.swap(out0, out1, address(this), "");
            }

            if (amount0Delta > 0) {
                uint256 owe0 = uint256(amount0Delta);
                address oweToken0 = token0;
                require(IERC20(oweToken0).balanceOf(address(this)) >= owe0, "V3 swap: insufficient owe0");
                IERC20(oweToken0).safeTransfer(msg.sender, owe0);
            }
            if (amount1Delta > 0) {
                uint256 owe1 = uint256(amount1Delta);
                address oweToken1 = token1;
                require(IERC20(oweToken1).balanceOf(address(this)) >= owe1, "V3 swap: insufficient owe1");
                IERC20(oweToken1).safeTransfer(msg.sender, owe1);
            }
        }

        _processProfit(arb);
        emit ArbitrageExecuted(arb.profitToken, IERC20(arb.profitToken).balanceOf(address(this)));
    }

    function uniswapV3FlashCallback(uint256 fee0, uint256 fee1, bytes calldata data) external {
        (ArbitrageData memory arb, uint256 borrowed) = abi.decode(data, (ArbitrageData, uint256));
        require(msg.sender == arb.pools[0], "V3 flash: unexpected pool");

        _executeTrade(arb, borrowed);

        IUniswapV3Pool pool = IUniswapV3Pool(arb.pools[0]);
        address t0 = pool.token0();
        address t1 = pool.token1();

        if (fee0 > 0) {
            uint256 owe0 = borrowed + fee0;
            require(IERC20(t0).balanceOf(address(this)) >= owe0, "V3 flash: insufficient repay t0");
            IERC20(t0).safeTransfer(msg.sender, owe0);
        }
        if (fee1 > 0) {
            uint256 owe1 = borrowed + fee1;
            require(IERC20(t1).balanceOf(address(this)) >= owe1, "V3 flash: insufficient repay t1");
            IERC20(t1).safeTransfer(msg.sender, owe1);
        }

        _processProfit(arb);
        emit ArbitrageExecuted(arb.profitToken, IERC20(arb.profitToken).balanceOf(address(this)));
    }

    function _executeTrade(ArbitrageData memory arb, uint256 borrowedAmount) internal {
        _executeDirect(arb, borrowedAmount);
    }

    function _executeDirect(ArbitrageData memory arb, uint256 amountIn) internal {
        address currentToken = arb.tokens[0];
        uint256 curAmount = amountIn;

        for (uint i = 0; i < arb.pools.length; i++) {
            address pool = arb.pools[i];
            address nextToken = arb.tokens[i+1];
            curAmount = _swap(pool, currentToken, nextToken, curAmount);
            currentToken = nextToken;
        }
    }

    function _swap(address pool, address tokenIn, address tokenOut, uint256 amountIn) internal returns (uint256) {
        if (_isV3(pool)) {
            IUniswapV3Pool p = IUniswapV3Pool(pool);
            bool zeroForOne = (tokenIn == p.token0());
            (int256 amount0, int256 amount1) = p.swap(address(this), zeroForOne, int256(amountIn), 0, abi.encode(uint8(1), tokenIn, tokenOut));
            uint256 out = zeroForOne ? uint256(-int256(amount1)) : uint256(-int256(amount0));
            return out;
        } else {
            IUniswapV2Pair p = IUniswapV2Pair(pool);
            IERC20(tokenIn).safeTransfer(pool, amountIn);
            (uint112 r0, uint112 r1,) = p.getReserves();
            (uint256 reserveIn, uint256 reserveOut) = tokenIn == p.token0() ? (uint256(r0), uint256(r1)) : (uint256(r1), uint256(r0));
            uint256 amountOut = getAmountOutV2(amountIn, reserveIn, reserveOut);
            uint256 amount0Out = tokenOut == p.token0() ? amountOut : 0;
            uint256 amount1Out = tokenOut == p.token0() ? 0 : amountOut;
            p.swap(amount0Out, amount1Out, address(this), "");
            return amountOut;
        }
    }

    function _processProfit(ArbitrageData memory arb) internal {
        if (arb.profitToken == address(0)) return;
        uint256 bal = IERC20(arb.profitToken).balanceOf(address(this));
        require(bal >= arb.minProfit, "insufficient profit");

        if (arb.profitToken == WETH) {
            IWETH(WETH).withdraw(bal);
            payable(owner()).transfer(bal);
        } else {
            IERC20(arb.profitToken).safeTransfer(owner(), bal);
        }
    }

    function getProfitability(ArbitrageData memory arb, uint256 borrow) public view returns (uint256 profit) {
        if (! _isV3(arb.pools[0]) && ! _isV3(arb.pools[1])) {
            
            IUniswapV2Pair poolA = IUniswapV2Pair(arb.pools[0]);
            IUniswapV2Pair poolB = IUniswapV2Pair(arb.pools[1]);
            address tokenA = arb.tokens[0];
            address tokenB = arb.tokens[1];

            (uint112 rA0, uint112 rA1,) = poolA.getReserves();
            (uint112 rB0, uint112 rB1,) = poolB.getReserves();

            if (arb.mode == 0){
                uint256 outB = getAmountOutV2(borrow, uint256(rB0), uint256(rB1));

                uint256 outA = getAmountOutV2(outB, uint256(rA1), uint256(rA0));

                profit = outA > borrow ? outA - borrow : 0;
            } else {
                uint256 debtB = getAmountInV2(borrow, uint256(rA0), uint256(rA1));

                uint256 outB = getAmountOutV2(borrow, uint256(rB0), uint256(rB1));

                profit = outB > debtB ? outB - debtB : 0;
            }
        }

        if (address(v3Quoter) != address(0)) {
            address tokenA = arb.tokens[0];
            address tokenB = arb.tokens[1];
            uint24 fee0 = arb.fees.length > 0 ? arb.fees[0] : 3000;
            uint24 fee1 = arb.fees.length > 1 ? arb.fees[1] : 3000;

            if (arb.mode == 0){
                try IUniswapV3Quoter(v3Quoter).quoteExactInputSingle(tokenA, tokenB, fee1, borrow, 0) returns (uint256 out1) {
                    try IUniswapV3Quoter(v3Quoter).quoteExactInputSingle(tokenB, tokenA, fee0, out1, 0) returns (uint256 out2) {
                        profit = out2 > borrow ? out2 - borrow : 0;
                    } catch { profit = 0; }
                } catch { profit = 0; }
            } else {
                try IUniswapV3Quoter(v3Quoter).quoteExactInputSingle(tokenA, tokenB, fee0, borrow, 0) returns (uint256 debtB) {
                    try IUniswapV3Quoter(v3Quoter).quoteExactInputSingle(tokenA, tokenB, fee1, borrow, 0) returns (uint256 outB) {
                        profit = outB > debtB ? outB - debtB : 0;
                    } catch { profit = 0; }
                } catch { profit = 0; }
            }
            return profit;
        }

        return 0;
    }

    function emergencyWithdraw(address token, uint256 amount) external onlyOwner {
        if (token == address(0)) {
            payable(owner()).transfer(address(this).balance);
        } else {
            IERC20(token).safeTransfer(owner(), amount);
        }
    }

    receive() external payable {}
    fallback() external payable {}
}