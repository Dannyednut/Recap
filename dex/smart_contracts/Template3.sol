// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

/*
  AdvancedDirectArbitrageExecutor.sol (upgraded)

  Features:
  - Aave flashLoan support (executeOperation callback)
  - Balancer Vault flashLoan support (receiveFlashLoan callback)
  - UniswapV2 flash-swap fallback (uniswapV2Call)
    -> FlashBot style: precompute debt/expected amounts and pass to callback
  - UniswapV3 flash() (uniswapV3FlashCallback) and swap exact-output (uniswapV3SwapCallback)
  - ExecutionMode: SameTokenRepay (repay borrowed token) or ProfitTokenRepay (repay with other token)
  - V2 optimal borrow uses ArbitrageMath.calcOptimalV2Borrow
  - V3 borrow estimation via Quoter sampling (coarse)
  - Triangular V2 execution
*/

import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";

import "./ArbitrageMath.sol";

interface IAavePool {
    // simplified unified flashLoan
    function flashLoan(address receiverAddress, address[] calldata assets, uint256[] calldata amounts, uint256[] calldata modes, address onBehalfOf, bytes calldata params, uint16 referralCode) external;
}

interface IBalancerVault {
    // simplified vault flash interface
    function flashLoan(address recipient, address[] calldata tokens, uint256[] calldata amounts, bytes calldata userData) external;
}

interface IUniswapV2Pair {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function getReserves() external view returns (uint112 reserve0, uint112 reserve1, uint32 blockTimestampLast);
    function swap(uint amount0Out, uint amount1Out, address to, bytes calldata data) external;
}

interface IWETH {
    function withdraw(uint256) external;
}

interface IUniswapV3Quoter {
    function quoteExactInputSingle(address tokenIn, address tokenOut, uint24 fee, uint256 amountIn, uint160 sqrtPriceLimitX96) external view returns (uint256 amountOut);
}

interface IUniswapV3Pool {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function fee() external view returns (uint24);
    function slot0() external view returns (uint160 sqrtPriceX96, int24 tick, uint16 observationIndex, uint16 obsCardinality, uint16 obsCardinalityNext, uint8 feeProtocol, bool unlocked);

    // swap: amountSpecified > 0 exact in, amountSpecified < 0 exact out (pool will send -amountSpecified to recipient)
    function swap(address recipient, bool zeroForOne, int256 amountSpecified, uint160 sqrtPriceLimitX96, bytes calldata data) external returns (int256 amount0, int256 amount1);

    // flash: pool sends amount0/amount1 to recipient and later calls back uniswapV3FlashCallback
    function flash(address recipient, uint256 amount0, uint256 amount1, bytes calldata data) external;
}

contract AdvancedDirectArbitrageExecutor is Ownable, ReentrancyGuard {
    using SafeERC20 for IERC20;
    using ArbitrageMath for uint256;

    enum ExecutionMode { SameTokenRepay, ProfitTokenRepay }

    struct ArbitrageData {
        address[] pools;        // pool path; for Direct trades pools.length>=2; triangular length==3
        address[] tokens;       // token path (tokens[0] is borrowed token)
        uint256 amountIn;       // optional precomputed borrow amount; if 0 contract will attempt to compute
        address borrowToken;    // token to borrow (optional: if zero, contract will attempt to pick for V2)
        address profitToken;    // token to deliver profit in
        ExecutionMode mode;     // repay mode
        uint256 minProfit;      // minimum profit required (in profitToken units)
        uint24[] fees;          // v3 fee tiers for quoting (optional)
    }

    // Callback payloads (encoded into bytes when calling swap/flash)
    struct V2CallbackPayload {
        ArbitrageData Arb;
        uint256 borrowed;       // borrowed amount
        address debtToken;      // token expected as debt for borrow pool (token to repay borrow pool)
        uint256 debtAmount;     // amount of debtToken to transfer to borrow pool in callback
        address targetPool;     // pool where borrowed token will be sold
        uint256 expectedOut;    // expected output of selling borrowed token on targetPool
    }

    // Immutable connectors
    address public immutable WETH;
    IUniswapV3Quoter public immutable v3Quoter;
    address public immutable AAVE_POOL;
    address public immutable BALANCER_VAULT;

    // Events
    event FlashloanInitiated(address provider, address borrowedToken, uint256 amount);
    event FlashSwapV2Initiated(address pair, address borrowedToken, uint256 amount);
    event FlashSwapV3Initiated(address pool, address borrowedToken, uint256 amount, ExecutionMode mode);
    event ArbitrageExecuted(address initiator, uint256 borrowed, uint256 profit, address profitToken);

    constructor(address _weth, address _v3Quoter, address _aavePool, address _balancerVault) Ownable(msg.sender) {
        require(_weth != address(0), "weth=0");
        WETH = _weth;
        v3Quoter = IUniswapV3Quoter(_v3Quoter);
        AAVE_POOL = _aavePool;
        BALANCER_VAULT = _balancerVault;
    }

    // ----------------------
    // ENTRY: unified
    // ----------------------
    // Caller supplies an ArbitrageData and optional flags to choose provider; if provider address present inside arb (borrowToken) it will be used
    function executeArbitrage(ArbitrageData calldata arb, bool forceAave, bool forceBalancer) external onlyOwner nonReentrant {
        require(arb.pools.length >= 2, "need pools");
        require(arb.tokens.length >= 2, "need tokens");

        // compute borrow amount (caller may provide)
        uint256 borrowAmt = arb.amountIn;
        if (borrowAmt == 0) {
            if (arb.pools.length == 2) {
                // V2 direct two-pool: try optimal
                // caller must provide borrowToken or we attempt to pick using V2 reserves selection
                address poolA = arb.pools[0];
                address poolB = arb.pools[1];
                address tokenA = arb.tokens[0];
                address tokenB = arb.tokens[1];

                // compute optimal with ArbitrageMath
                // The library expects rA (tokenA reserve in poolA), rC (tokenB reserve in poolB), rD (tokenA reserve in poolB)
                (uint112 rA0, uint112 rA1,) = IUniswapV2Pair(poolA).getReserves();
                (uint112 rB0, uint112 rB1,) = IUniswapV2Pair(poolB).getReserves();

                uint256 rA = tokenA == IUniswapV2Pair(poolA).token0() ? uint256(rA0) : uint256(rA1);
                uint256 rC = tokenB == IUniswapV2Pair(poolB).token0() ? uint256(rB0) : uint256(rB1);
                uint256 rD = tokenB == IUniswapV2Pair(poolB).token0() ? uint256(rB1) : uint256(rB0);

                borrowAmt = ArbitrageMath.calcOptimalV2Borrow(rA, rC, rD);
            } else {
                // V3 or mixed - use coarse quoter sampling
                borrowAmt = _estimateOptimalV3Borrow(arb);
            }
        }
        require(borrowAmt > 0, "borrowAmt==0");

        // quick profitability check before starting heavy flows
        uint256 estimatedProfit = getProfitability(arb, borrowAmt);
        // approximate Aave fee if using Aave (conservative)
        uint256 feeEst = 0;
        if (forceAave || arb.amountIn == 0 && AAVE_POOL != address(0) && forceAave) {
            feeEst = (borrowAmt * 9) / 10000;
        }
        require(estimatedProfit > feeEst && estimatedProfit >= arb.minProfit, "not profitable");

        bytes memory payload = abi.encode(arb, borrowAmt);

        // Choose provider / fallback logic:
        if (forceAave && AAVE_POOL != address(0)) {
            // Use Aave flashLoan
            address[] memory assets = new address[](1);
            assets[0] = arb.borrowToken;
            uint256[] memory amounts = new uint256[](1);
            amounts[0] = borrowAmt;
            uint256[] memory modes = new uint256[](1);
            modes[0] = 0;
            emit FlashloanInitiated(AAVE_POOL, arb.borrowToken, borrowAmt);
            IAavePool(AAVE_POOL).flashLoan(address(this), assets, amounts, modes, address(this), payload, 0);
            return;
        }
        if (forceBalancer && BALANCER_VAULT != address(0)) {
            address[] memory tokens = new address[](1);
            tokens[0] = arb.borrowToken;
            uint256[] memory amounts = new uint256[](1);
            amounts[0] = borrowAmt;
            emit FlashloanInitiated(BALANCER_VAULT, arb.borrowToken, borrowAmt);
            IBalancerVault(BALANCER_VAULT).flashLoan(address(this), tokens, amounts, payload);
            return;
        }

        // Fallback to on-chain pools:
        address firstPool = arb.pools[0];

        // V2 fallback: requires ProfitTokenRepay mode (flash-swap semantics)
        if (!_isUniswapV3(firstPool)) {
            require(arb.mode == ExecutionMode.ProfitTokenRepay, "V2 fallback requires ProfitTokenRepay");
            // prepare precomputed data for V2 callback (FlashBot style).
            // compute debt token (the other token in borrow-pair) and debt amount (how much of debt token needed to settle borrowed)
            address borrowPair = firstPool;
            address borrowToken = arb.borrowToken;
            address token0 = IUniswapV2Pair(borrowPair).token0();
            address token1 = IUniswapV2Pair(borrowPair).token1();
            address debtToken = borrowToken == token0 ? token1 : token0;

            // compute reserves for borrow pair
            (uint112 rb0, uint112 rb1,) = IUniswapV2Pair(borrowPair).getReserves();
            (uint256 reserveBorrowToken, uint256 reserveDebtToken) = borrowToken == token0 ? (uint256(rb0), uint256(rb1)) : (uint256(rb1), uint256(rb0));

            // debtAmount = amount of debtToken required to obtain `borrowAmt` of borrowToken on borrowPair
            uint256 debtAmount = ArbitrageMath.getV2AmountIn(borrowAmt, reserveDebtToken, reserveBorrowToken); // amountIn (debtToken) required to get borrowed

            // target sell pool:
            // require(arb.pools.length >= 2, "V2: need target pool to sell");
            address sellPool = arb.pools[1];

            // compute expected out on sellPool (conservative)
            (uint112 rs0, uint112 rs1,) = IUniswapV2Pair(sellPool).getReserves();
            (uint256 resInS, uint256 resOutS) = borrowToken == IUniswapV2Pair(sellPool).token0() ? (uint256(rs0), uint256(rs1)) : (uint256(rs1), uint256(rs0));
            uint256 expectedOut = ArbitrageMath.getV2AmountOut(borrowAmt, resInS, resOutS);

            // ensure we expect enough to cover debt + minProfit (note profit denominated in debtToken units)
            require(expectedOut > debtAmount, "V2: no profit");
            require(expectedOut - debtAmount >= arb.minProfit, "V2: below minProfit");

            V2CallbackPayload memory cb;
            cb.Arb = arb;
            cb.borrowed = borrowAmt;
            cb.debtToken = debtToken;
            cb.debtAmount = debtAmount;
            cb.targetPool = sellPool;
            cb.expectedOut = expectedOut;

            bytes memory cbEncoded = abi.encode(cb);

            // compute amount0Out / amount1Out for initial swap: borrowed token out
            uint256 amount0Out = borrowToken == token0 ? borrowAmt : 0;
            uint256 amount1Out = borrowToken == token0 ? 0 : borrowAmt;

            emit FlashSwapV2Initiated(borrowPair, borrowToken, borrowAmt);
            IUniswapV2Pair(borrowPair).swap(amount0Out, amount1Out, address(this), cbEncoded);
            return;
        } else {
            // V3 fallback: handle both ExecutionModes
            address pool = firstPool;
            if (arb.mode == ExecutionMode.SameTokenRepay) {
                // use V3.flash() -> pool will send tokens and expect repayment (borrowed token + fee) in uniswapV3FlashCallback
                (address t0, address t1) = (IUniswapV3Pool(pool).token0(), IUniswapV3Pool(pool).token1());
                uint256 amt0 = arb.borrowToken == t0 ? borrowAmt : 0;
                uint256 amt1 = arb.borrowToken == t1 ? borrowAmt : 0;
                emit FlashSwapV3Initiated(pool, arb.borrowToken, borrowAmt, arb.mode);
                IUniswapV3Pool(pool).flash(address(this), amt0, amt1, payload);
                return;
            } else {
                // Exact-output swap: request exact output from pool by calling swap with negative amountSpecified.
                address poolToken0 = IUniswapV3Pool(pool).token0();
                bool zeroForOne = (arb.borrowToken == poolToken0); // borrowed token is token0 => zeroForOne true
                int256 amountSpecified = -int256(borrowAmt); // negative means "give me exactly borrowAmt" and pool will call callback for what we owe.
                emit FlashSwapV3Initiated(pool, arb.borrowToken, borrowAmt, arb.mode);
                IUniswapV3Pool(pool).swap(address(this), zeroForOne, amountSpecified, 0, payload);
                return;
            }
        }
    }

    // ---------------------------
    // AAVE callback
    // executeOperation for Aave (common signature)
    // ---------------------------
    function executeOperation(address[] calldata assets, uint256[] calldata amounts, uint256[] calldata premiums, address initiator, bytes calldata params) external returns (bool) {
        require(msg.sender == AAVE_POOL, "AAVE: unauthorized");
        require(initiator == address(this), "AAVE: invalid initiator");

        (ArbitrageData memory arb, uint256 borrowed) = abi.decode(params, (ArbitrageData, uint256));

        // Execute the arbitrage using borrowed token (Aave requires repay in same token)
        _executeTrade(arb, borrowed);

        // repay loan
        uint256 repay = amounts[0] + premiums[0];
        IERC20(assets[0]).safeTransfer(AAVE_POOL, repay);

        _processProfit(arb);
        emit ArbitrageExecuted(msg.sender, borrowed, IERC20(arb.profitToken).balanceOf(address(this)), arb.profitToken);
        return true;
    }

    // ---------------------------
    // Balancer callback
    // function signature varies by vault implementation; a common recipient signature:
    // receiveFlashLoan(address[] memory tokens, uint256[] memory amounts, uint256[] memory feeAmounts, bytes memory userData)
    // ---------------------------
    function receiveFlashLoan(address[] memory tokens, uint256[] memory amounts, uint256[] memory feeAmounts, bytes memory userData) external {
        require(msg.sender == BALANCER_VAULT, "BAL: unauthorized");
        (ArbitrageData memory arb, uint256 borrowed) = abi.decode(userData, (ArbitrageData, uint256));

        _executeTrade(arb, borrowed);

        uint256 repay = amounts[0] + feeAmounts[0];
        IERC20(tokens[0]).safeTransfer(BALANCER_VAULT, repay);

        _processProfit(arb);
        emit ArbitrageExecuted(msg.sender, borrowed, IERC20(arb.profitToken).balanceOf(address(this)), arb.profitToken);
    }

    // ---------------------------
    // Uniswap V2 flash-swap callback (FlashBot style: no reserve math here)
    // signature: uniswapV2Call(address sender, uint amount0, uint amount1, bytes calldata data)
    // ---------------------------
    function uniswapV2Call(address sender, uint amount0, uint amount1, bytes calldata data) external {
        // msg.sender is the pair that called us
        (V2CallbackPayload memory cb) = abi.decode(data, (V2CallbackPayload));
        // validate origin
        require(msg.sender == cb.Arb.pools[0], "V2 callback: unexpected pair");
        require(sender == address(this), "V2 callback: not from this contract");

        // borrowed amount
        uint256 borrowed = cb.borrowed;
        address borrowToken = cb.Arb.borrowToken;
        address debtToken = cb.debtToken;
        address sellPool = cb.targetPool;
        uint256 debtAmount = cb.debtAmount;
        uint256 expectedOut = cb.expectedOut;

        // 1) Send borrowed token to sellPool to realize debtToken
        // For V2: needed to transfer borrowed token into sellPool then call swap to receive debtToken
        IERC20(borrowToken).safeTransfer(sellPool, borrowed);

        IUniswapV2Pair sellP = IUniswapV2Pair(sellPool);

        // compute expected amounts out (we already did check in outer function, but still must call swap)
        // identify token ordering for out argument
        
        // (uint112 r0s, uint112 r1s,) = sellP.getReserves();
        // (uint256 resInS, uint256 resOutS) = borrowToken == sellP.token0() ? (uint256(r0s), uint256(r1s)) : (uint256(r1s), uint256(r0s));
        // uint256 amountOut = ArbitrageMath.getV2AmountOut(borrowed, resInS, resOutS);

        uint256 amount0Out = debtToken == sellP.token0() ? expectedOut : 0;
        uint256 amount1Out = debtToken == sellP.token0() ? 0 : expectedOut;

        // perform swap on sellPool to get debtToken
        sellP.swap(amount0Out, amount1Out, address(this), "");

        // 2) Transfer debtAmount (precomputed) to the borrow pair (msg.sender)
        require(IERC20(debtToken).balanceOf(address(this)) >= debtAmount, "V2 callback: insufficient debtToken");
        IERC20(debtToken).safeTransfer(msg.sender, debtAmount);

        // Any leftover debtToken or borrowToken is profit
        _processProfit(cb.Arb);
        emit ArbitrageExecuted(msg.sender, borrowed, IERC20(cb.Arb.profitToken).balanceOf(address(this)), cb.Arb.profitToken);
    }

    // ---------------------------
    // Uniswap V3 swap callback (exact-output path) and flash callback
    // - swap(): if amountSpecified < 0 the pool sent us tokens (we borrowed) and we need to transfer in the owed tokens (positive deltas) back to pool
    // - flash(): pool sent bytes and calls back uniswapV3FlashCallback with fees
    // ---------------------------

    // swap callback
    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        // decode parameters: (ArbitrageData arb, uint256 borrowed)
        (ArbitrageData memory arb, uint256 borrowed) = abi.decode(data, (ArbitrageData, uint256));
        // ensure caller is the pool we used
        require(msg.sender == arb.pools[0], "V3 swap callback: unexpected pool");

        // determine which token was borrowed (negative delta)
        bool borrowedIsToken0 = amount0Delta < 0;
        uint256 borrowedAmount = borrowedIsToken0 ? uint256(-amount0Delta) : uint256(-amount1Delta);
        address token0 = IUniswapV3Pool(arb.pools[0]).token0();
        address token1 = IUniswapV3Pool(arb.pools[0]).token1();
        address borrowedToken = borrowedIsToken0 ? token0 : token1;

        if (arb.mode == ExecutionMode.SameTokenRepay) {
            // should not normally hit this path for swap() because swap exact-output is repay-with-other
            revert("V3 swap: SameTokenRepay not supported here");
        } else {
            // RepayWithOtherToken mode:
            // We borrowed token A (borrowedToken). Sell borrowedToken on arb.pools[1] to get the owed token(s) and then transfer owed positives to msg.sender.
            require(arb.pools.length >= 2, "V3 swap repay-other needs poolOut");
            address poolOut = arb.pools[1];
            address tokenA = borrowedToken;
            address tokenB = arb.tokens[1]; // assume tokens[1] is desired other token

            // 1) Sell A on poolOut (V2 or V3 supported)
            if (_isUniswapV3(poolOut)) {
                IUniswapV3Pool pOut = IUniswapV3Pool(poolOut);
                bool zeroForOneOut = (tokenA == pOut.token0());
                // exact-input swap: call swap with positive amount (amountA)
                // This swap will call uniswapV3SwapCallback again (for poolOut) during execution — but since data="" and we have tokens we will transfer them accordingly.
                // To keep things simple we will transfer tokenA to poolOut and then call swap (some pools accept pre-transfer),
                // but standard behavior is callback-based. We'll call swap with amountSpecified = int256(borrowedAmount)
                pOut.swap(address(this), zeroForOneOut, int256(borrowedAmount), 0, "");
            } else {
                // V2 poolOut
                IUniswapV2Pair sellPool = IUniswapV2Pair(poolOut);
                IERC20(tokenA).safeTransfer(poolOut, borrowedAmount);
                (uint112 r0s, uint112 r1s,) = sellPool.getReserves();
                (uint256 resInS, uint256 resOutS) = tokenA == sellPool.token0() ? (uint256(r0s), uint256(r1s)) : (uint256(r1s), uint256(r0s));
                uint256 amountBOut = ArbitrageMath.getV2AmountOut(borrowedAmount, resInS, resOutS);
                uint256 out0 = tokenB == sellPool.token0() ? amountBOut : 0;
                uint256 out1 = tokenB == sellPool.token0() ? 0 : amountBOut;
                sellPool.swap(out0, out1, address(this), "");
            }

            // 2) Transfer owed tokens to msg.sender (pool0) as indicated by positive deltas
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
        emit ArbitrageExecuted(msg.sender, borrowedAmount, IERC20(arb.profitToken).balanceOf(address(this)), arb.profitToken);
    }

    // V3 flash callback
    // signature: uniswapV3FlashCallback(uint256 fee0, uint256 fee1, bytes calldata data)
    function uniswapV3FlashCallback(uint256 fee0, uint256 fee1, bytes calldata data) external {
        // decode
        (ArbitrageData memory arb, uint256 borrowed) = abi.decode(data, (ArbitrageData, uint256));
        require(msg.sender == arb.pools[0], "V3 flash: unexpected pool");

        // We were given borrowed tokens from pool; execute trade and repay borrowed + fee
        _executeTrade(arb, borrowed);

        // repay: determine which token had non-zero amount (we requested one side)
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
        emit ArbitrageExecuted(msg.sender, borrowed, IERC20(arb.profitToken).balanceOf(address(this)), arb.profitToken);
    }

    // ---------------------------
    // Core trade execution used inside callbacks and flash handlers
    // For Aave/Balancer (repay in borrowed token) this will perform swaps and leave funds for repayment.
    // ---------------------------
    function _executeTrade(ArbitrageData memory arb, uint256 borrowedAmount) internal {
        if (arb.pools.length == 2) {
            // direct 2-hop
            _executeDirect(arb, borrowedAmount);
        } else if (arb.pools.length == 3) {
            // triangular
            _executeTriangularV2(arb, borrowedAmount);
        } else {
            revert("unsupported path");
        }
    }

    // direct swap chain A->B->A (2-hop)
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

    // triangular V2 (A->B->C->A) - assume V2 pools
    function _executeTriangularV2(ArbitrageData memory arb, uint256 amountIn) internal {
        uint256 cur = amountIn;
        address curToken = arb.tokens[0];
        for (uint i = 0; i < 3; i++) {
            address pool = arb.pools[i];
            address nextToken = arb.tokens[i+1];
            cur = _swap(pool, curToken, nextToken, cur);
            curToken = nextToken;
        }
    }

    // Generic swap helper (supports V2 and V3)
    // Returns amount of tokenOut received
    function _swap(address pool, address tokenIn, address tokenOut, uint256 amountIn) internal returns (uint256) {
        if (_isUniswapV3(pool)) {
            // For V3 exact-in: call swap with positive amountSpecified; the pool will callback to have recipient transfer tokenIn
            IUniswapV3Pool p = IUniswapV3Pool(pool);
            bool zeroForOne = (tokenIn == p.token0());
            // We will rely on pool calling uniswapV3SwapCallback and our callback to transfer tokenIn when requested.
            // Encode nothing (callbacks will decode from state if needed)
            (int256 amount0, int256 amount1) = p.swap(address(this), zeroForOne, int256(amountIn), 0, abi.encode(tokenIn, tokenOut));
            // amountX returned is positive if pool received net (?), but the convention used earlier:
            // When swapping exact-in tokenIn->tokenOut:
            // returned amount for tokenOut is positive number received (amount > 0)
            // Here we'll compute output as absolute of the other delta
            uint256 out = zeroForOne ? uint256(uint256(uint256(-amount1))) : uint256(uint256(uint256(-amount0)));
            // However to avoid confusion prefer reading balance of tokenOut
            return IERC20(tokenOut).balanceOf(address(this));
        } else {
            // V2: transfer tokenIn to pair and call swap for expected output
            IUniswapV2Pair p = IUniswapV2Pair(pool);
            IERC20(tokenIn).safeTransfer(pool, amountIn);
            // compute amountOut via reserves to know which out param to use
            (uint112 r0, uint112 r1,) = p.getReserves();
            (uint256 reserveIn, uint256 reserveOut) = tokenIn == p.token0() ? (uint256(r0), uint256(r1)) : (uint256(r1), uint256(r0));
            uint256 amountOut = ArbitrageMath.getV2AmountOut(amountIn, reserveIn, reserveOut);
            uint256 amount0Out = tokenOut == p.token0() ? amountOut : 0;
            uint256 amount1Out = tokenOut == p.token0() ? 0 : amountOut;
            p.swap(amount0Out, amount1Out, address(this), "");
            return IERC20(tokenOut).balanceOf(address(this));
        }
    }

    // ---------------------------
    // Profit processing: enforce minProfit and transfer profit to owner; unwrap WETH if configured.
    // ---------------------------
    function _processProfit(ArbitrageData memory arb) internal {
        if (arb.profitToken == address(0)) return;
        uint256 bal = IERC20(arb.profitToken).balanceOf(address(this));
        require(bal >= arb.minProfit, "insufficient profit");

        if (arb.profitToken == WETH) {
            // unwrap to ETH and send
            IWETH(WETH).withdraw(bal);
            payable(owner()).transfer(bal);
        } else {
            IERC20(arb.profitToken).safeTransfer(owner(), bal);
        }
    }

    // ---------------------------
    // Profit / estimation helpers
    // ---------------------------
    function getProfitability(ArbitrageData calldata arb, uint256 borrow) public view returns (uint256 profit) {
        // For V2 direct, compute path A->B->A profit denominated in borrowed token
        if (arb.pools.length >= 2 && !_isUniswapV3(arb.pools[0]) && !_isUniswapV3(arb.pools[1])) {
            // poolA (pool0): borrow token = arb.tokens[0]; poolB (pool1): other pair
            IUniswapV2Pair poolA = IUniswapV2Pair(arb.pools[0]);
            IUniswapV2Pair poolB = IUniswapV2Pair(arb.pools[1]);
            address tokenA = arb.tokens[0];
            address tokenB = arb.tokens[1];

            (uint112 rA0, uint112 rA1,) = poolA.getReserves();
            (uint256 resInA, uint256 resOutA) = tokenA == poolA.token0() ? (uint256(rA0), uint256(rA1)) : (uint256(rA1), uint256(rA0));
            uint256 outB = ArbitrageMath.getV2AmountOut(borrow, resInA, resOutA);

            (uint112 rB0, uint112 rB1,) = poolB.getReserves();
            (uint256 resInB, uint256 resOutB) = tokenB == poolB.token0() ? (uint256(rB0), uint256(rB1)) : (uint256(rB1), uint256(rB0));
            uint256 outA = ArbitrageMath.getV2AmountOut(outB, resInB, resOutB);

            profit = outA > borrow ? outA - borrow : 0;
            return profit;
        }

        // For V3 direct use quoter (if configured)
        if (address(v3Quoter) != address(0) && arb.pools.length >= 2) {
            address tokenA = arb.tokens[0];
            address tokenB = arb.tokens[1];
            uint24 fee0 = arb.fees.length > 0 ? arb.fees[0] : 3000;
            uint24 fee1 = arb.fees.length > 1 ? arb.fees[1] : 3000;

            try v3Quoter.quoteExactInputSingle(tokenA, tokenB, fee0, borrow, 0) returns (uint256 out1) {
                try v3Quoter.quoteExactInputSingle(tokenB, tokenA, fee1, out1, 0) returns (uint256 out2) {
                    profit = out2 > borrow ? out2 - borrow : 0;
                } catch { profit = 0; }
            } catch { profit = 0; }
            return profit;
        }

        return 0;
    }

    // coarse V3 borrow estimation (sampling)
    function _estimateOptimalV3Borrow(ArbitrageData calldata arb) internal view returns (uint256 bestAmount) {
        if (address(v3Quoter) == address(0)) return 0;
        address tokenA = arb.tokens[0];
        address tokenB = arb.tokens[1];
        uint24 fee0 = arb.fees.length > 0 ? arb.fees[0] : 3000;
        uint24 fee1 = arb.fees.length > 1 ? arb.fees[1] : 3000;

        uint256 bestProfit = 0;
        bestAmount = 0;

        // sample geometric steps (adjust range as desired)
        uint256[] memory samples = new uint256[](5);
        samples[0] = 1e16; // 0.01 token (depends on decimals)
        samples[1] = 1e17;
        samples[2] = 1e18;
        samples[3] = 1e19;
        samples[4] = 1e20;
        samples[5] = 1e21;

        for (uint i = 0; i < samples.length; i++) {
            uint256 a = samples[i];
            try v3Quoter.quoteExactInputSingle(tokenA, tokenB, fee0, a, 0) returns (uint256 o1) {
                try v3Quoter.quoteExactInputSingle(tokenB, tokenA, fee1, o1, 0) returns (uint256 o2) {
                    if (o2 > a) {
                        uint256 p = o2 - a;
                        if (p > bestProfit) {
                            bestProfit = p;
                            bestAmount = a;
                        }
                    }
                } catch {}
            } catch {}
        }
    }

    // ---------------------------
    // Small util helpers
    // ---------------------------
    function _isUniswapV3(address pool) internal view returns (bool) {
        // Try reading slot0 to detect V3 pools
        try IUniswapV3Pool(pool).slot0() returns (uint160, int24, uint16, uint16, uint16, uint8, bool) {
            return true;
        } catch {
            return false;
        }
    }

    // Emergency withdraw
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
