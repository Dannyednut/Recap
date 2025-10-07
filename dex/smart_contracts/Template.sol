// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";

import "./ArbitrageMath.sol";

interface IAavePool {
    function flashLoan(address receiverAddress, address[] calldata assets, uint256[] calldata amounts, uint256[] calldata modes, address onBehalfOf, bytes calldata params, uint16 referralCode) external;
}
interface IUniswapV2Pair {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function getReserves() external view returns (uint112 reserve0, uint112 reserve1, uint32 blockTimestampLast);
    function swap(uint amount0Out, uint amount1Out, address to, bytes calldata data) external;
}
interface IWETH {
    function withdraw(uint256 amount) external;
}
interface IUniswapV3Quoter {
    function quoteExactInputSingle(address tokenIn, address tokenOut, uint24 fee, uint256 amountIn, uint160 sqrtPriceLimitX96) external view returns (uint256 amountOut);
}
interface IUniswapV3Pool {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function fee() external view returns (uint24);
    function swap(address recipient, bool zeroForOne, int256 amountSpecified, uint160 sqrtPriceLimitX96, bytes calldata data) external returns (int256 amount0, int256 amount1);
}

/// @notice Upgraded contract implementing Aave flashloan, V2 flash-swap and V3 exact-output swap fallback
contract AdvancedDirectArbitrageExecutor is ReentrancyGuard, Ownable {
    using SafeERC20 for IERC20;
    using ArbitrageMath for uint256;

    address public immutable WETH;
    address public immutable AAVE_POOL;
    address public immutable BALANCER_VAULT;
    address public immutable UNISWAP_V3_QUOTER;

    enum TradeType { DirectV2, DirectV3, TriangularV2 }

    struct ArbitrageData {
        TradeType tradeType;
        address[] pools;        // length >= 2 for direct trades
        address[] tokens;       // tokens involved; tokens[0] is borrowed
        uint256 amountIn;       // fallback amount if not optimal computed
        uint24[] fees;          // v3 fee tiers if relevant
        address profitToken;    // token to unwrap to WETH maybe
        address flashloanProvider; // if provided, use that (e.g. AAVE_POOL); else fallback
    }

    // EVENTS
    event FlashloanInitiated(address provider, address borrowedToken, uint256 amount);
    event FlashSwapV2Initiated(address pair, address borrowedToken, uint256 amount);
    event FlashSwapV3Initiated(address pool, address borrowedToken, uint256 amount);
    event ArbitrageExecuted(address indexed initiator, uint256 borrowed, uint256 profit, address profitToken);

    constructor(address _WETH, address _aavePool, address _balancerVault, address _v3Quoter) Ownable(msg.sender) {
        WETH = _WETH;
        AAVE_POOL = _aavePool;
        BALANCER_VAULT = _balancerVault;
        UNISWAP_V3_QUOTER = _v3Quoter;
    }

    // ------------------- Entry point -------------------
    function initiateFlashArbitrage(ArbitrageData calldata params) external onlyOwner nonReentrant {
        require(params.pools.length >= 2, "Invalid pools length");
        require(params.tokens.length >= 2, "Invalid tokens length");
        require(params.amountIn > 0, "Invalid amount");

        // choose optimal borrow amount: for V2 we try to compute optimal
        uint256 optimalBorrowAmount = (params.tradeType == TradeType.DirectV2)
            ? _getOptimalV2BorrowAmount(params)
            : params.amountIn;

        require(optimalBorrowAmount > 0, "Optimal amount is zero");

        // estimate profit (conservative)
        uint256 estimatedProfit = getProfitability(params);
        uint256 loanFeeEstimate = (optimalBorrowAmount * 9) / 10000; // rough Aave fee estimate
        require(estimatedProfit > loanFeeEstimate, "Insufficient profit");

        bytes memory encodedParams = abi.encode(params);

        // If caller explicitly provided AAVE address AND it matches our configured AAVE_POOL, use it.
        if (params.flashloanProvider != address(0) && params.flashloanProvider == AAVE_POOL && AAVE_POOL != address(0)) {
            address[] memory assets = new address[](1);
            assets[0] = params.tokens[0];
            uint256[] memory amounts = new uint256[](1);
            amounts[0] = optimalBorrowAmount;
            uint256[] memory modes = new uint256[](1);
            modes[0] = 0;

            emit FlashloanInitiated(AAVE_POOL, params.tokens[0], optimalBorrowAmount);
            IAavePool(AAVE_POOL).flashLoan(address(this), assets, amounts, modes, address(this), encodedParams, 0);
            return;
        }

        // Otherwise fall back to Uniswap-based flash-swap behavior.
        // For DirectV2 and TriangularV2 use V2 flash-swap; for DirectV3 use V3 exact-output swap path.
        if (params.tradeType == TradeType.DirectV2 || params.tradeType == TradeType.TriangularV2) {
            // Perform V2 flash swap from pool[0] (we borrow tokens[0] amount)
            address pair = params.pools[0];
            address token0 = IUniswapV2Pair(pair).token0();

            (uint256 amount0Out, uint256 amount1Out) = params.tokens[0] == token0
                ? (optimalBorrowAmount, uint256(0))
                : (uint256(0), optimalBorrowAmount);

            // non-empty data triggers uniswapV2Call callback on this contract
            emit FlashSwapV2Initiated(pair, params.tokens[0], optimalBorrowAmount);
            IUniswapV2Pair(pair).swap(amount0Out, amount1Out, address(this), encodedParams);
            return;
        } else if (params.tradeType == TradeType.DirectV3) {
            // For V3, initiate an exact-output swap by passing negative amountSpecified.
            // Here we request "optimalBorrowAmount" of tokenA (tokens[0]) from pool[0].
            address pool = params.pools[0];
            // Determine zeroForOne using pool.token0()
            bool zeroForOne;
            {
                address poolToken0 = IUniswapV3Pool(pool).token0();
                zeroForOne = (params.tokens[0] == poolToken0); // borrow token0 => zeroForOne true (0->1)
            }
            int256 amountSpecified = -int256(optimalBorrowAmount); // negative to request exact output (borrow first)
            uint160 sqrtPriceLimit = 0;
            emit FlashSwapV3Initiated(pool, params.tokens[0], optimalBorrowAmount);
            IUniswapV3Pool(pool).swap(address(this), zeroForOne, amountSpecified, sqrtPriceLimit, encodedParams);
            return;
        } else {
            revert("Unsupported trade type for fallback");
        }
    }

    // Aave callback
    function executeOperation(address[] calldata assets, uint256[] calldata amounts, uint256[] calldata premiums, address initiator, bytes calldata params) external returns (bool) {
        require(msg.sender == AAVE_POOL, "AAVE: Unauthorized");
        require(initiator == address(this), "AAVE: Invalid initiator");

        ArbitrageData memory trade = abi.decode(params, (ArbitrageData));
        _executeTrade(trade, amounts[0]);

        uint256 repay = amounts[0] + premiums[0];
        require(IERC20(assets[0]).balanceOf(address(this)) >= repay, "AAVE: insufficient repay");
        IERC20(assets[0]).safeTransfer(AAVE_POOL, repay);

        _processProfit(trade.profitToken);
        emit ArbitrageExecuted(msg.sender, amounts[0], IERC20(trade.profitToken).balanceOf(address(this)), trade.profitToken);
        return true;
    }

    // ------------------- V2 callback (flash-swap) -------------------
    // This is called by Uniswap V2 pair when swap(..., data) is non-empty.
    // signature: function uniswapV2Call(address sender, uint amount0, uint amount1, bytes calldata data)
    function uniswapV2Call(address sender, uint amount0, uint amount1, bytes calldata data) external {
        // msg.sender must be the pair that called us
        // decode params
        ArbitrageData memory trade = abi.decode(data, (ArbitrageData));

        // ensure caller is the pool we expected (pool[0])
        require(msg.sender == trade.pools[0], "V2 callback: unexpected pair");
        require(sender == address(this), "Not from this contract");

        uint256 borrowedAmount = amount0 > 0 ? amount0 : amount1;
        address borrowedToken = trade.tokens[0];

        // execute trade using borrowedAmount
        _executeTrade(trade, borrowedAmount);

        // Attempt to repay the pair. Uniswap V2 fee model is 0.3% (997/1000). The exact amount required by the pair
        // is a function of reserves; here we compute a conservative fee and require the contract to have enough funds.
        // NOTE: For exact correctness, compute required repay using the pair formula off-chain or derive exact required
        // repay by inspecting reserves: simplest production approach is to transfer what the pair expects in the pair's code.
        uint256 fee = (borrowedAmount * 3) / 997; // approximate
        uint256 repay = borrowedAmount + fee;

        // We prefer to repay in the borrowed token. If not available, try to use profit token to swap (not implemented here).
        require(IERC20(borrowedToken).balanceOf(address(this)) >= repay, "V2: insufficient repay balance");
        IERC20(borrowedToken).safeTransfer(msg.sender, repay);

        _processProfit(trade.profitToken);
        emit ArbitrageExecuted(msg.sender, borrowedAmount, IERC20(trade.profitToken).balanceOf(address(this)), trade.profitToken);
    }

    // ------------------- V3 swap callback -------------------
    // Uniswap V3 expects: function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data)
    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        ArbitrageData memory trade = abi.decode(data, (ArbitrageData));
        // ensure caller is pool[0]
        require(msg.sender == trade.pools[0], "V3 callback: unexpected pool");

        // Determine which token was sent to us (amount0Delta<0 or amount1Delta<0 indicates pool sent token)
        // Amounts d is positive when we need to pay; negative when pool sent to us.
        uint256 borrowedAmount;
        if (amount0Delta < 0) {
            borrowedAmount = uint256(-amount0Delta); // pool sent token0
        } else if (amount1Delta < 0) {
            borrowedAmount = uint256(-amount1Delta); // pool sent token1
        } else {
            revert("V3 callback: nothing borrowed");
        }

        // execute trade using borrowedAmount
        _executeTrade(trade, borrowedAmount);

        // Repayment: the swap callback requires that the contract pay amounts where amountXDelta > 0.
        // amountXDelta > 0 is what we owe to the pool. We must transfer those owed tokens to the pool (msg.sender)
        // Note: amount0Delta > 0 means we must send token0; amount1Delta > 0 means we must send token1.
        if (amount0Delta > 0) {
            uint256 owe0 = uint256(amount0Delta);
            address token0 = IUniswapV3Pool(msg.sender).token0();
            require(IERC20(token0).balanceOf(address(this)) >= owe0, "V3: insufficient repay token0");
            IERC20(token0).safeTransfer(msg.sender, owe0);
        }
        if (amount1Delta > 0) {
            uint256 owe1 = uint256(amount1Delta);
            address token1 = IUniswapV3Pool(msg.sender).token1();
            require(IERC20(token1).balanceOf(address(this)) >= owe1, "V3: insufficient repay token1");
            IERC20(token1).safeTransfer(msg.sender, owe1);
        }

        _processProfit(trade.profitToken);
        emit ArbitrageExecuted(msg.sender, borrowedAmount, IERC20(trade.profitToken).balanceOf(address(this)), trade.profitToken);
    }

    // ------------------- Trade execution handlers (unchanged) -------------------
    function _executeTrade(ArbitrageData memory params, uint256 borrowedAmount) internal {
        if (params.tradeType == TradeType.DirectV2) {
            _executeDirectV2(params, borrowedAmount);
        } else if (params.tradeType == TradeType.TriangularV2) {
            _executeTriangularV2(params, borrowedAmount);
        } else if (params.tradeType == TradeType.DirectV3) {
             _executeDirectV3(params, borrowedAmount);
        } else {
            revert("Unknown Trade Type");
        }
    }

    // keep your implementations; I reuse your scoped-block versions to avoid stack-too-deep
    function _executeDirectV2(ArbitrageData memory params, uint256 amountToSell) internal {
        address tokenA = params.tokens[0];
        address tokenB = params.tokens[1];

        uint256 amountTokenBReceived;
        {
            address poolA = params.pools[0];
            IERC20(tokenA).safeTransfer(poolA, amountToSell);

            IUniswapV2Pair iPoolA = IUniswapV2Pair(poolA);
            (uint112 r0A, uint112 r1A, ) = iPoolA.getReserves();

            (uint256 resInA, uint256 resOutA) = tokenA == iPoolA.token0()
                ? (uint256(r0A), uint256(r1A))
                : (uint256(r1A), uint256(r0A));

            uint256 amountBOutEst = amountToSell.getV2AmountOut(resInA, resOutA);

            uint256 amount0OutA = tokenB == iPoolA.token0() ? amountBOutEst : 0;
            uint256 amount1OutA = tokenB == iPoolA.token0() ? 0 : amountBOutEst;
            iPoolA.swap(amount0OutA, amount1OutA, address(this), "");

            amountTokenBReceived = IERC20(tokenB).balanceOf(address(this));
            require(amountTokenBReceived > 0, "V2: First swap failed");
        }

        {
            address poolB = params.pools[1];
            IUniswapV2Pair iPoolB = IUniswapV2Pair(poolB);
            IERC20(tokenB).safeTransfer(poolB, amountTokenBReceived);

            (uint112 r0B, uint112 r1B, ) = iPoolB.getReserves();

            (uint256 resInB, uint256 resOutB) = tokenB == iPoolB.token0()
                ? (uint256(r0B), uint256(r1B))
                : (uint256(r1B), uint256(r0B));

            uint256 amountAOutEst = amountTokenBReceived.getV2AmountOut(resInB, resOutB);

            uint256 amount0OutB = tokenA == iPoolB.token0() ? amountAOutEst : 0;
            uint256 amount1OutB = tokenA == iPoolB.token0() ? 0 : amountAOutEst;
            iPoolB.swap(amount0OutB, amount1OutB, address(this), "");
        }
    }

    function _executeTriangularV2(ArbitrageData memory params, uint256 borrowedAmount) internal {
        uint256 currentAmount = borrowedAmount;
        address currentToken = params.tokens[0];

        for (uint i = 0; i < params.pools.length; i++) {
            address nextToken = params.tokens[i+1];
            IUniswapV2Pair pool = IUniswapV2Pair(params.pools[i]);

            IERC20(currentToken).safeTransfer(address(pool), currentAmount);

            (uint112 r0, uint112 r1, ) = pool.getReserves();
            (uint256 reserveIn, uint256 reserveOut) = currentToken == pool.token0() ? (uint256(r0), uint256(r1)) : (uint256(r1), uint256(r0));

            uint256 amountOutEst = currentAmount.getV2AmountOut(reserveIn, reserveOut);

            uint256 amount0Out = nextToken == pool.token0() ? amountOutEst : 0;
            uint256 amount1Out = nextToken == pool.token0() ? 0 : amountOutEst;

            pool.swap(amount0Out, amount1Out, address(this), "");

            currentToken = nextToken;
            currentAmount = IERC20(currentToken).balanceOf(address(this));
        }
    }

    function _executeDirectV3(ArbitrageData memory params, uint256 borrowedAmount) internal {
        address tokenA = params.tokens[0];
        address tokenB = params.tokens[1];

        // transfer tokenA to pool0 as input for exact-input flows (but typically negative amountSpecified path used for borrow)
        IERC20(tokenA).safeTransfer(params.pools[0], borrowedAmount);

        // prefer token0() matching rather than lexical ordering
        IUniswapV3Pool poolA = IUniswapV3Pool(params.pools[0]);
        bool zeroForOneA = (tokenA == poolA.token0());
        int256 amountSpecifiedA = int256(borrowedAmount);
        uint160 sqrtPriceLimitA = 0;
        poolA.swap(address(this), zeroForOneA, amountSpecifiedA, sqrtPriceLimitA, "");

        uint256 amountTokenBReceived = IERC20(tokenB).balanceOf(address(this));
        require(amountTokenBReceived > 0, "V3: First swap failed");

        IERC20(tokenB).safeTransfer(params.pools[1], amountTokenBReceived);

        IUniswapV3Pool poolB = IUniswapV3Pool(params.pools[1]);
        bool zeroForOneB = (tokenB == poolB.token0());
        int256 amountSpecifiedB = int256(amountTokenBReceived);
        uint160 sqrtPriceLimitB = 0;
        poolB.swap(address(this), zeroForOneB, amountSpecifiedB, sqrtPriceLimitB, "");
    }

    // ------------------- Profit & optimal helpers -------------------
    function getProfitability(ArbitrageData calldata params) public view returns (uint256 profit) {
        if (params.tradeType == TradeType.DirectV2) {
            return _getDirectV2Profit(params);
        } else if (params.tradeType == TradeType.TriangularV2) {
            return _getTriangularV2Profit(params);
        } else if (params.tradeType == TradeType.DirectV3) {
            return _getDirectV3Profit(params);
        }
        return 0;
    }

    function _getDirectV2Profit(ArbitrageData memory params) internal view returns (uint256 profit) {
        uint256 amount = _getOptimalV2BorrowAmount(params);

        IUniswapV2Pair poolA = IUniswapV2Pair(params.pools[0]);
        IUniswapV2Pair poolB = IUniswapV2Pair(params.pools[1]);
        address tokenA = params.tokens[0];
        address tokenB = params.tokens[1];

        (uint112 rA0, uint112 rA1, ) = poolA.getReserves();
        (uint256 resInA, uint256 resOutA) = tokenA == poolA.token0() ? (uint256(rA0), uint256(rA1)) : (uint256(rA1), uint256(rA0));
        uint256 amountBOut = amount.getV2AmountOut(resInA, resOutA);

        (uint112 rB0, uint112 rB1, ) = poolB.getReserves();
        (uint256 resInB, uint256 resOutB) = tokenB == poolB.token0() ? (uint256(rB0), uint256(rB1)) : (uint256(rB1), uint256(rB0));
        uint256 amountAOut = amountBOut.getV2AmountOut(resInB, resOutB);

        profit = amountAOut > amount ? amountAOut - amount : 0;
    }

    function _getTriangularV2Profit(ArbitrageData memory params) internal view returns (uint256 profit) {
        uint256 currentAmount = params.amountIn;
        address currentToken = params.tokens[0];

        for (uint i = 0; i < params.pools.length; i++) {
            IUniswapV2Pair pool = IUniswapV2Pair(params.pools[i]);
            address nextToken = params.tokens[i+1];

            (uint112 r0, uint112 r1, ) = pool.getReserves();
            (uint256 reserveIn, uint256 reserveOut) = currentToken == pool.token0() ? (uint256(r0), uint256(r1)) : (uint256(r1), uint256(r0));

            currentAmount = currentAmount.getV2AmountOut(reserveIn, reserveOut);
            currentToken = nextToken;
        }

        profit = currentAmount > params.amountIn ? currentAmount - params.amountIn : 0;
    }

    function _getDirectV3Profit(ArbitrageData memory params) internal view returns (uint256 profit) {
        require(UNISWAP_V3_QUOTER != address(0), "V3 Quoter not set");

        address tokenA = params.tokens[0];
        address tokenB = params.tokens[1];
        uint24 feeA = params.fees[0];
        uint24 feeB = params.fees[1];
        uint256 amountIn = params.amountIn;

        uint256 amountOut1 = IUniswapV3Quoter(UNISWAP_V3_QUOTER).quoteExactInputSingle(tokenA, tokenB, feeA, amountIn, 0);
        uint256 amountOut2 = IUniswapV3Quoter(UNISWAP_V3_QUOTER).quoteExactInputSingle(tokenB, tokenA, feeB, amountOut1, 0);

        profit = amountOut2 > amountIn ? amountOut2 - amountIn : 0;
    }

    function _getOptimalV2BorrowAmount(ArbitrageData memory params) internal view returns (uint256 amount) {
        IUniswapV2Pair poolA = IUniswapV2Pair(params.pools[0]);
        IUniswapV2Pair poolB = IUniswapV2Pair(params.pools[1]);
        address tokenA = params.tokens[0];
        address tokenB = params.tokens[1];

        (uint112 rA0, uint112 rA1, ) = poolA.getReserves();
        (uint112 rB0, uint112 rB1, ) = poolB.getReserves();

        (uint256 rA, ) = tokenA == poolA.token0()
            ? (uint256(rA0), uint256(rA1))
            : (uint256(rA1), uint256(rA0));

        (uint256 rC, uint256 rD) = tokenB == poolB.token0()
            ? (uint256(rB0), uint256(rB1))
            : (uint256(rB1), uint256(rB0));

        amount = ArbitrageMath.calcOptimalV2Borrow(rA, rC, rD);
    }

    function _processProfit(address profitToken) internal {
        if (profitToken == WETH) {
            uint256 wethBalance = IERC20(WETH).balanceOf(address(this));
            if (wethBalance > 0) {
                IWETH(WETH).withdraw(wethBalance);
            }
        }
    }

    // Owner rescue
    function emergencyWithdraw(address token, uint256 amount) external onlyOwner {
        if (token == address(0)) {
            uint256 balance = address(this).balance;
            if (balance > 0) {
                payable(owner()).transfer(balance);
            }
        } else {
            IERC20(token).safeTransfer(owner(), amount);
        }
    }

    receive() external payable {}
}
