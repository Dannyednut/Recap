// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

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
import {Helper} from "./UniswapV3Helper.sol";


struct ArbitrageData {
    address[] tokens;
    address[] pools;
    uint256 amountIn;
    address borrowToken;
    address profitToken;
    uint24[] fees;
    uint256 minProfit;
    uint8 mode; // 0=SameTokenRepay,1=ProfitTokenRepay
}

struct V2CallbackPayload {
    ArbitrageData arb;
    uint256 borrowed;
    address debtToken;
    uint256 debtAmount;
    address targetPool;
    uint256 expectedOut;
}

// -----------------------------------------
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

    // ---------------- executeArbitrage -----------------
    function execute(
        ArbitrageData memory arb,
        bool forceAave,
        bool forceBalancer
    ) external onlyOwner nonReentrant {
        require(arb.tokens.length >= 2, "Invalid path");
        require(arb.pools.length == arb.tokens.length - 1, "Path mismatch");

        (ArbitrageData memory arbData, uint256 borrowAmt) = _determineBorrowAmount(arb);
        require(borrowAmt > 0, "Invalid borrowAmt");

        // quick sim check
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

    // ---------------- Borrow helpers -------------------
    
    function _determineBorrowAmount(ArbitrageData memory arb) internal view returns (ArbitrageData memory, uint256) {
        IUniswapV2Pair pair0 = IUniswapV2Pair(arb.pools[0]);
        IUniswapV2Pair pair1 = IUniswapV2Pair(arb.pools[1]);

        require(pair0.token0() == arb.borrowToken || pair0.token1() == arb.borrowToken, "Invalid borrow token");
        require(pair0.token0() < pair0.token1() && pair1.token0() < pair1.token1(), "Non standard uniswap AMM pair");
        require(pair1.token0() == pair0.token0(), "Must be same pair");
        bool borrowTokenSmaller = (arb.borrowToken == pair0.token0());

        (arb.pools, arb.tokens) = Helper.sortPools(arb.pools, arb.tokens, borrowTokenSmaller, arb.mode); 

        if (arb.amountIn > 0) return (arb, arb.amountIn);

        if (arb.pools.length == 2 && !Helper._isUniswapV3(arb.pools[0])) {
            // V2 optimal borrow

            (uint112 r0, uint112 r1,) = IUniswapV2Pair(arb.pools[0]).getReserves();
            (uint112 rs0, uint112 rs1,) = IUniswapV2Pair(arb.pools[1]).getReserves();
            (uint256 res0, ) = arb.borrowToken == pair0.token0() ? (r0, r1) : (r1, r0);
            return (arb, Helper.calcOptimalV2Borrow(res0, rs0, rs1));
        } else {
            return (arb, Helper.estimateOptimalV3Borrow(arb.pools, arb.fees, v3Quoter));
        }
    }

    // --------------- Flashloan initiators ---------------
    function _initiateAaveFlashloan(ArbitrageData memory arb, uint256 borrowAmt, bytes memory payload) internal {
        address[] memory assets = new address[](1);
        assets[0] = arb.borrowToken;
        uint256[] memory amts = new uint256[](1) ;
        amts[0] = borrowAmt;
        uint256[] memory modes = new uint256[](1);
        modes[0] = 0;

        IAavePool(AAVE_POOL).flashLoan(address(this),assets,amts,modes,address(this),payload,0);

        emit FlashloanInitiated(arb.borrowToken, borrowAmt);
    }

    function _initiateBalancerFlashloan(ArbitrageData memory arb,uint256 borrowAmt,bytes memory payload) internal {
        address[] memory assets = new address[](1);
        assets[0] = arb.borrowToken;
        uint256[] memory amts = new uint256[](1);
        amts[0] = borrowAmt;

        IBalancerVault(BALANCER_VAULT).flashLoan(address(this), assets, amts, payload);
        emit FlashloanInitiated(arb.borrowToken, borrowAmt);
    }

    function _initiatePoolFlashswap(ArbitrageData memory arb, uint256 borrowAmt, bytes memory payload) internal {
        if (Helper._isUniswapV3(arb.pools[0])) {
            // Uniswap V3 path
            if (arb.mode == 0) {
                IUniswapV3Pool(arb.pools[0]).flash(address(this), borrowAmt, 0, payload);
                emit FlashSwapV3Initiated(arb.pools[0], borrowAmt);
            } else {
                // Decode payload
                (ArbitrageData memory arbData, uint256 borrowAmount) = abi.decode(payload, (ArbitrageData, uint256));
                // Re-encode with mode
                bytes memory data = abi.encode(uint8(2), arbData, borrowAmount);
                bool zeroForOne = (arb.borrowToken == IUniswapV3Pool(arb.pools[0]).token0());
                IUniswapV3Pool(arb.pools[0]).swap(address(this), zeroForOne, -int256(borrowAmt), 0, data);
                emit FlashSwapV3Initiated(arb.pools[0], borrowAmt);
            }
        } else {
            // Uniswap V2 path
            IUniswapV2Pair p = IUniswapV2Pair(arb.pools[0]);
            address token0 = p.token0();
            (uint112 r0, uint112 r1,) = p.getReserves();
            address debtToken = (token0 == arb.borrowToken) ? p.token1() : token0;
            uint256 debtAmount;
            if (arb.mode == 0) {
                debtAmount = borrowAmt; // repay same token -> repay borrowed + fee later
            } else {
                // repay-with-other: how much debtToken required to cover borrowAmt of borrowToken
                debtAmount = arb.borrowToken == token0 ? Helper.getAmountInV2(borrowAmt, r1, r0) : Helper.getAmountInV2(borrowAmt, r0, r1);
            }

            V2CallbackPayload memory cb;

            {
                address sellPool = arb.pools[1];
                uint256 expectedOut;
                if (Helper._isUniswapV3(sellPool)) {
                    expectedOut = IUniswapV3Quoter(v3Quoter).quoteExactInputSingle(arb.borrowToken, debtToken, arb.fees[1], borrowAmt, 0);
                } else {
                    address s0 = IUniswapV2Pair(sellPool).token0();
                    (uint112 rs0, uint112 rs1,) = IUniswapV2Pair(sellPool).getReserves();
                    expectedOut = arb.borrowToken == s0 
                        ? Helper.getAmountOutV2(borrowAmt, rs0, rs1)
                        : Helper.getAmountOutV2(borrowAmt, rs1, rs0);
                }
                cb.arb = arb;
                cb.borrowed = borrowAmt;
                cb.debtToken = debtToken;
                cb.debtAmount = debtAmount;
                cb.targetPool = sellPool;
                cb.expectedOut = expectedOut;
            }
            bytes memory data = abi.encode(cb);
            (uint256 amount0Out, uint256 amount1Out) = (arb.borrowToken == token0) ? (borrowAmt, uint256(0)) : (uint256(0), borrowAmt);
            
            p.swap(amount0Out, amount1Out, address(this), data);

            emit FlashSwapV2Initiated(address(p), borrowAmt);
        }
    }


    // --------------- Flashloan callbacks ---------------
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
        emit ArbitrageExecuted(arb.profitToken, IERC20(arb.profitToken).balanceOf(address(this)));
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
        emit ArbitrageExecuted(arb.profitToken, IERC20(arb.profitToken).balanceOf(address(this)));
    }

    // ---------------------------
    // Uniswap V2 flash-swap callback (FlashBot style: no reserve math here)
    // signature: uniswapV2Call(address sender, uint amount0, uint amount1, bytes calldata data)
    // ---------------------------
    function uniswapV2Call(address sender, uint amount0, uint amount1, bytes calldata data) external {
        // msg.sender is the pair that called us
        (V2CallbackPayload memory cb) = abi.decode(data, (V2CallbackPayload));
        // validate origin
        require(msg.sender == cb.arb.pools[0], "V2 callback: unexpected pair");
        require(sender == address(this), "V2 callback: not from this contract");

        // borrowed amount
        uint256 borrowed = amount0 > 0 ? amount0 : amount1;
        address borrowToken = cb.arb.borrowToken;
        address debtToken = cb.debtToken;
        address sellPool = cb.targetPool;
        uint256 debtAmount = cb.debtAmount;
        uint256 expectedOut = cb.expectedOut;

        if (cb.arb.mode == 0){
            _executeTrade(cb.arb, borrowed);
        }else{
            // 1) Send borrowed token to sellPool to realize debtToken
            // For V2: needed to transfer borrowed token into sellPool then call swap to receive debtToken

            if (Helper._isUniswapV3(sellPool)) {
                IUniswapV3Pool sellP = IUniswapV3Pool(sellPool);
                bool zeroForOne = (borrowToken == sellP.token0());
                // exact-input swap: call swap with positive amount (borrowed)
                // This swap will call uniswapV3SwapCallback again (for sellPool) during execution — but since data="" and we have tokens we will transfer them accordingly.
                // To keep things simple we will transfer borrowed to
                (int256 amountOut0, int256 amountOut1) = sellP.swap(address(this), zeroForOne, int256(borrowed), 0, abi.encode(uint8(1), borrowToken, debtToken));
                uint256 out = zeroForOne ? uint256(uint256(-amountOut1)) : uint256(uint256(-amountOut0));
                require(out >= expectedOut, "V3 swap: insufficient out");

            } else {
                IERC20(borrowToken).safeTransfer(sellPool, borrowed);

                IUniswapV2Pair sellP = IUniswapV2Pair(sellPool);

                // compute expected amounts out (we already did check in outer function, but still must call swap)
                // identify token ordering for out argument
                
                // (uint112 r0s, uint112 r1s,) = sellP.getReserves();
                // (uint256 resInS, uint256 resOutS) = borrowToken == sellP.token0() ? (uint256(r0s), uint256(r1s)) : (uint256(r1s), uint256(r0s));
                // uint256 amountOut = Helper.getAmountOutV2(borrowed, resInS, resOutS);

                uint256 amount0Out = debtToken == sellP.token0() ? expectedOut : 0;
                uint256 amount1Out = debtToken == sellP.token0() ? 0 : expectedOut;

                // perform swap on sellPool to get debtToken
                sellP.swap(amount0Out, amount1Out, address(this), "");
            }
        }
        // 2) Transfer debtAmount (precomputed) to the borrow pair (msg.sender)
        if (cb.arb.mode == 0){
            uint256 fee = (borrowed * 3)/ 1000; // 0.3% fee
            require(IERC20(borrowToken).balanceOf(address(this)) >= borrowed + fee, "V2 callback: insufficient borrowToken");
            IERC20(borrowToken).safeTransfer(msg.sender, borrowed + fee);
        }else{
            require(IERC20(debtToken).balanceOf(address(this)) >= debtAmount, "V2 callback: insufficient debtToken");
            IERC20(debtToken).safeTransfer(msg.sender, debtAmount);
        }
        // Any leftover debtToken or borrowToken is profit
        _processProfit(cb.arb);
        emit ArbitrageExecuted(cb.arb.profitToken, IERC20(cb.arb.profitToken).balanceOf(address(this)));
    }

    // ---------------------------
    // Uniswap V3 swap callback (exact-output path) and flash callback
    // - swap(): if amountSpecified < 0 the pool sent us tokens (we borrowed) and we need to transfer in the owed tokens (positive deltas) back to pool
    // - flash(): pool sent bytes and calls back uniswapV3FlashCallback with fees
    // ---------------------------

    // swap callback
    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        // 1. Check for the simple, internal swap (e.g., from _swap or profit leg)
        uint8 mode = abi.decode(data, (uint8));
        if (mode == 1) {
            // Decode the tokens from the simple swap
            (, address tokenIn, ) = abi.decode(data, (uint8, address, address)); 
            
            // Determine which token the pool needs (the one with the positive delta)
            address requiredToken = amount0Delta > 0 ? IUniswapV3Pool(msg.sender).token0() : IUniswapV3Pool(msg.sender).token1();
            
            // Determine the required amount
            uint256 requiredAmount = amount0Delta > 0 ? uint256(amount0Delta) : uint256(amount1Delta);

            require(requiredToken == tokenIn, "V3 simple swap: input mismatch");
            
            // Transfer the required token to the pool (msg.sender)
            require(IERC20(requiredToken).balanceOf(address(this)) >= requiredAmount, "V3 simple swap: insufficient balance");
            IERC20(requiredToken).safeTransfer(msg.sender, requiredAmount);
            return;
        }
        // decode parameters: (ArbitrageData arb, uint256 borrowed)
        (, ArbitrageData memory arb, ) = abi.decode(data, (uint8, ArbitrageData, uint256));
        // ensure caller is the pool we used
        require(msg.sender == arb.pools[0], "V3 swap callback: unexpected pool");

        // determine which token was borrowed (negative delta)
        bool borrowedIsToken0 = amount0Delta < 0;
        uint256 borrowedAmount = borrowedIsToken0 ? uint256(-amount0Delta) : uint256(-amount1Delta);
        address token0 = IUniswapV3Pool(arb.pools[0]).token0();
        address token1 = IUniswapV3Pool(arb.pools[0]).token1();
        address borrowedToken = borrowedIsToken0 ? token0 : token1;

        if (arb.mode == 0) {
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
            if (Helper._isUniswapV3(poolOut)) {
                IUniswapV3Pool pOut = IUniswapV3Pool(poolOut);
                bool zeroForOneOut = (tokenA == pOut.token0());
                // exact-input swap: call swap with positive amount (amountA)
                // This swap will call uniswapV3SwapCallback again (for poolOut) during execution — but since data="" and we have tokens we will transfer them accordingly.
                // To keep things simple we will transfer tokenA to poolOut and then call swap (some pools accept pre-transfer),
                // but standard behavior is callback-based. We'll call swap with amountSpecified = int256(borrowedAmount)
                pOut.swap(address(this), zeroForOneOut, int256(borrowedAmount), 0, abi.encode(uint(1), tokenA, tokenB));
            } else {
                // V2 poolOut
                IUniswapV2Pair sellPool = IUniswapV2Pair(poolOut);
                IERC20(tokenA).safeTransfer(poolOut, borrowedAmount);
                (uint112 r0s, uint112 r1s,) = sellPool.getReserves();
                (uint256 resInS, uint256 resOutS) = tokenA == sellPool.token0() ? (uint256(r0s), uint256(r1s)) : (uint256(r1s), uint256(r0s));
                uint256 amountBOut = Helper.getAmountOutV2(borrowedAmount, resInS, resOutS);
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
        emit ArbitrageExecuted(arb.profitToken, IERC20(arb.profitToken).balanceOf(address(this)));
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
        emit ArbitrageExecuted(arb.profitToken, IERC20(arb.profitToken).balanceOf(address(this)));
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
        if (Helper._isUniswapV3(pool)) {
            // For V3 exact-in: call swap with positive amountSpecified; the pool will callback to have recipient transfer tokenIn
            IUniswapV3Pool p = IUniswapV3Pool(pool);
            bool zeroForOne = (tokenIn == p.token0());
            // We will rely on pool calling uniswapV3SwapCallback and our callback to transfer tokenIn when requested.
            // Encode nothing (callbacks will decode from state if needed)
            (int256 amount0, int256 amount1) = p.swap(address(this), zeroForOne, int256(amountIn), 0, abi.encode(uint8(1), tokenIn, tokenOut));
            // p.swap(address(this), zeroForOne, int256(amountIn), 0, abi.encode(uint8(1), tokenIn, tokenOut));
            // amountX returned is positive if pool received net (?), but the convention used earlier:
            // When swapping exact-in tokenIn->tokenOut:
            // returned amount for tokenOut is positive number received (amount > 0)
            // Here we'll compute output as absolute of the other delta
            uint256 out = zeroForOne ? uint256(uint256(uint256(-amount1))) : uint256(uint256(uint256(-amount0)));
            // However to avoid confusion prefer reading balance of tokenOut
            return out; // IERC20(tokenOut).balanceOf(address(this));
        } else {
            // V2: transfer tokenIn to pair and call swap for expected output
            IUniswapV2Pair p = IUniswapV2Pair(pool);
            IERC20(tokenIn).safeTransfer(pool, amountIn);
            // compute amountOut via reserves to know which out param to use
            (uint112 r0, uint112 r1,) = p.getReserves();
            (uint256 reserveIn, uint256 reserveOut) = tokenIn == p.token0() ? (uint256(r0), uint256(r1)) : (uint256(r1), uint256(r0));
            uint256 amountOut = Helper.getAmountOutV2(amountIn, reserveIn, reserveOut);
            uint256 amount0Out = tokenOut == p.token0() ? amountOut : 0;
            uint256 amount1Out = tokenOut == p.token0() ? 0 : amountOut;
            p.swap(amount0Out, amount1Out, address(this), "");
            return amountOut; // IERC20(tokenOut).balanceOf(address(this));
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
    function getProfitability(ArbitrageData memory arb, uint256 borrow) public view returns (uint256 profit) {
        // For V2 direct and single hop (A->B), compute path A->B->A profit denominated in borrowed token
        if (arb.pools.length >= 2 && !Helper._isUniswapV3(arb.pools[0]) && !Helper._isUniswapV3(arb.pools[1])) {
            
            // poolA (pool0): borrow token = arb.tokens[0]; poolB (pool1): other pair
            IUniswapV2Pair poolA = IUniswapV2Pair(arb.pools[0]);
            IUniswapV2Pair poolB = IUniswapV2Pair(arb.pools[1]);
            address tokenA = arb.tokens[0];
            address tokenB = arb.tokens[1];

            (uint112 rA0, uint112 rA1,) = poolA.getReserves();
            (uint112 rB0, uint112 rB1,) = poolB.getReserves();

            // PoolA = low price, PoolB = high price
            if (arb.mode == 0){
                // Step 1: Sell A -> B on poolB
                uint256 outB = Helper.getAmountOutV2(borrow, uint256(rB0), uint256(rB1));

                // Step 2: Sell B -> A on poolA
                uint256 outA = Helper.getAmountOutV2(outB, uint256(rA1), uint256(rA0));

                // Step 3: Profit check
                profit = outA > borrow ? outA - borrow : 0;
            } else {
                // Step 1: Debt in B for borrowed A
                uint256 debtB = Helper.getAmountInV2(borrow, uint256(rA0), uint256(rA1));

                // Step 2: OutB from selling borrowed A in high pool
                uint256 outB = Helper.getAmountOutV2(borrow, uint256(rB0), uint256(rB1));

                // Step 3: Profit
                profit = outB > debtB ? outB - debtB : 0;
            }
        }

        // For V3 direct use quoter (if configured)
        if (address(v3Quoter) != address(0) && arb.pools.length >= 2) {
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
                // RepayWithOtherToken mode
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