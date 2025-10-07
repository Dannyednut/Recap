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

contract ArbitrageExecutor is Ownable, ReentrancyGuard {
    using SafeERC20 for IERC20;

    // immutables (cheap reads)
    address public immutable WETH;
    address public immutable v3Quoter;
    address public immutable AAVE_POOL;
    address public immutable BALANCER_VAULT;

    // profit pull pattern
    mapping(address => uint256) public pendingProfit; // token => amount

    // events (kept)
    event FlashloanInitiated(address indexed token, uint256 amount);
    event FlashSwapV2Initiated(address indexed pool, uint256 amount);
    event FlashSwapV3Initiated(address indexed pool, uint256 amount);
    event ArbitrageExecuted(address indexed profitToken, uint256 profitAmount);
    event ProfitWithdrawn(address indexed owner, address indexed token, uint256 amount);

    constructor(address _weth, address _v3Quoter, address _aave, address _balancer) Ownable(msg.sender) {
        WETH = _weth;
        v3Quoter = _v3Quoter;
        AAVE_POOL = _aave;
        BALANCER_VAULT = _balancer;
    }

    // ---------------- External entry ----------------
    function execute(ArbitrageData memory arb, bool forceAave, bool forceBalancer) external onlyOwner nonReentrant {
        require(arb.tokens.length >= 2, "Invalid path");
        require(arb.pools.length == arb.tokens.length - 1, "Path mismatch");

        (ArbitrageData memory arbData, uint256 borrowAmt) = _determineBorrowAmount(arb);
        require(borrowAmt > 0, "Invalid borrowAmt");

        // simulate profitability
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

    // ---------------- Borrow determination ----------------
    function _determineBorrowAmount(ArbitrageData memory arb) internal view returns (ArbitrageData memory, uint256) {
        // minimal sanity checks assuming pools length >=2 for direct flow
        IUniswapV2Pair pair0 = IUniswapV2Pair(arb.pools[0]);
        IUniswapV2Pair pair1 = IUniswapV2Pair(arb.pools[1]);

        require(pair0.token0() == arb.borrowToken || pair0.token1() == arb.borrowToken, "Invalid borrow token");
        // enforce canonical pairs (token0 < token1)
        require(pair0.token0() < pair0.token1() && pair1.token0() < pair1.token1(), "Non standard pair");
        require(pair1.token0() == pair0.token0(), "Pairs mismatch"); // your earlier invariant

        bool borrowTokenSmaller = (arb.borrowToken == pair0.token0());

        // Helper.sortPools returns pools/tokens arranged for mode
        (arb.pools, arb.tokens) = Helper.sortPools(arb.pools, arb.tokens, borrowTokenSmaller, arb.mode);

        if (arb.amountIn > 0) return (arb, arb.amountIn);

        // choose optimal borrow
        if (arb.pools.length == 2 && !Helper._isUniswapV3(arb.pools[0])) {
            (uint112 r0, uint112 r1,) = IUniswapV2Pair(arb.pools[0]).getReserves();
            (uint112 rs0, uint112 rs1,) = IUniswapV2Pair(arb.pools[1]).getReserves();
            (uint256 res0,) = arb.borrowToken == pair0.token0() ? (r0, r1) : (r1, r0);
            return (arb, Helper.calcOptimalV2Borrow(res0, rs0, rs1));
        } else {
            return (arb, Helper.estimateOptimalV3Borrow(arb.pools, arb.fees, v3Quoter));
        }
    }

    // ---------------- Flash initiators ----------------
    function _initiateAaveFlashloan(ArbitrageData memory arb, uint256 borrowAmt, bytes memory payload) internal {
        address[] memory assets = new address[](1);
        assets[0] = arb.borrowToken;
        uint256[] memory amts = new uint256[](1) ;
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
        if (Helper._isUniswapV3(arb.pools[0])) {
            if (arb.mode == 0) {
                // V3 flash: borrow one side
                IUniswapV3Pool(arb.pools[0]).flash(address(this), borrowAmt, 0, payload);
                emit FlashSwapV3Initiated(arb.pools[0], borrowAmt);
            } else {
                // V3 swap-based borrow (we request via swap with negative amount)
                (ArbitrageData memory arbData, uint256 borrowAmount) = abi.decode(payload, (ArbitrageData, uint256));
                bytes memory data = abi.encode(uint8(2), arbData, borrowAmount);
                bool zeroForOne = (arb.borrowToken == IUniswapV3Pool(arb.pools[0]).token0());
                IUniswapV3Pool(arb.pools[0]).swap(address(this), zeroForOne, -int256(borrowAmt), 0, data);
                emit FlashSwapV3Initiated(arb.pools[0], borrowAmt);
            }
            return;
        }

        // V2 flash-swap
        IUniswapV2Pair p = IUniswapV2Pair(arb.pools[0]);
        address token0 = p.token0();
        (uint112 r0, uint112 r1,) = p.getReserves();
        address debtToken = (token0 == arb.borrowToken) ? p.token1() : token0;

        uint256 debtAmount;
        if (arb.mode == 0) {
            // same-token repay: debtAmount is amount borrowed (fee applied later on borrowed)
            debtAmount = borrowAmt;
        } else {
            // repay-with-other: compute amount of debtToken required to obtain borrowAmt of borrowToken
            // IMPORTANT: Helper.getAmountInV2(amountOut, reserveIn, reserveOut) must use the UniswapV2 formula (including fees)
            debtAmount = arb.borrowToken == token0
                ? Helper.getAmountInV2(borrowAmt, uint256(r1), uint256(r0))
                : Helper.getAmountInV2(borrowAmt, uint256(r0), uint256(r1));
        }

        // prepare callback payload with expectedOut from sellPool
        address sellPool = arb.pools[1];
        uint256 expectedOut;
        if (Helper._isUniswapV3(sellPool)) {
            expectedOut = IUniswapV3Quoter(v3Quoter).quoteExactInputSingle(arb.borrowToken, debtToken, arb.fees[1], borrowAmt, 0);
        } else {
            IUniswapV2Pair sp = IUniswapV2Pair(sellPool);
            (uint112 rs0, uint112 rs1,) = sp.getReserves();
            address s0 = sp.token0();
            expectedOut = arb.borrowToken == s0
                ? Helper.getAmountOutV2(borrowAmt, uint256(rs0), uint256(rs1))
                : Helper.getAmountOutV2(borrowAmt, uint256(rs1), uint256(rs0));
        }

        V2CallbackPayload memory cb;
        cb.arb = arb;
        cb.borrowed = borrowAmt;
        cb.debtToken = debtToken;
        cb.debtAmount = debtAmount;
        cb.targetPool = sellPool;
        cb.expectedOut = expectedOut;

        bytes memory data = abi.encode(cb);
        (uint256 amount0Out, uint256 amount1Out) = (arb.borrowToken == token0) ? (borrowAmt, uint256(0)) : (uint256(0), borrowAmt);
        p.swap(amount0Out, amount1Out, address(this), data);

        emit FlashSwapV2Initiated(address(p), borrowAmt);
    }

    // ---------------- Flash callbacks ----------------

    // Aave
    function executeOperation(address[] calldata assets, uint256[] calldata amounts, uint256[] calldata premiums, address initiator, bytes calldata params) external returns (bool) {
        require(msg.sender == AAVE_POOL, "AAVE: unauthorized");
        require(initiator == address(this), "AAVE: invalid initiator");

        (ArbitrageData memory arb, uint256 borrowed) = abi.decode(params, (ArbitrageData, uint256));
        _executeTrade(arb, borrowed);

        uint256 repay = amounts[0] + premiums[0];
        IERC20(assets[0]).safeTransfer(AAVE_POOL, repay);

        _finalizeProfit(arb);
        return true;
    }

    // Balancer
    function receiveFlashLoan(address[] memory tokens, uint256[] memory amounts, uint256[] memory feeAmounts, bytes memory userData) external {
        require(msg.sender == BALANCER_VAULT, "BAL: unauthorized");
        (ArbitrageData memory arb, uint256 borrowed) = abi.decode(userData, (ArbitrageData, uint256));
        _executeTrade(arb, borrowed);

        uint256 repay = amounts[0] + feeAmounts[0];
        IERC20(tokens[0]).safeTransfer(BALANCER_VAULT, repay);

        _finalizeProfit(arb);
    }

    // Uniswap V2 flash callback
    function uniswapV2Call(address sender, uint amount0, uint amount1, bytes calldata data) external {
        // callback from pair
        V2CallbackPayload memory cb = abi.decode(data, (V2CallbackPayload));
        require(msg.sender == cb.arb.pools[0], "V2 callback: unexpected pair");
        require(sender == address(this), "V2 callback: unauthorized");

        uint256 borrowed = amount0 > 0 ? amount0 : amount1;
        address borrowToken = cb.arb.borrowToken;
        address debtToken = cb.debtToken;
        address sellPool = cb.targetPool;
        uint256 expectedOut = cb.expectedOut;

        if (cb.arb.mode == 0) {
            // Roundtrip path: execute full trade chain A->B->A using borrowed
            _executeTrade(cb.arb, borrowed);
        } else {
            // repay-with-other: send borrowed to sellPool to get debtToken
            if (Helper._isUniswapV3(sellPool)) {
                IUniswapV3Pool sp = IUniswapV3Pool(sellPool);
                bool zeroForOne = (borrowToken == sp.token0());
                (int256 ao0, int256 ao1) = sp.swap(address(this), zeroForOne, int256(borrowed), 0, abi.encode(uint8(1), borrowToken, debtToken));
                uint256 out = zeroForOne ? uint256(-ao1) : uint256(-ao0);
                require(out >= expectedOut, "V3 swap: insufficient out");
            } else {
                IERC20(borrowToken).safeTransfer(sellPool, borrowed);
                IUniswapV2Pair sp = IUniswapV2Pair(sellPool);
                uint256 amount0Out = debtToken == sp.token0() ? expectedOut : 0;
                uint256 amount1Out = debtToken == sp.token0() ? 0 : expectedOut;
                sp.swap(amount0Out, amount1Out, address(this), "");
            }
        }

        // repay:
        if (cb.arb.mode == 0) {
            // repay borrowed + 0.3% fee (UniswapV2)
            uint256 fee = (borrowed * 3) / 1000;
            uint256 repay = borrowed + fee;
            require(IERC20(borrowToken).balanceOf(address(this)) >= repay, "V2 callback: insufficient repay");
            IERC20(borrowToken).safeTransfer(msg.sender, repay);
        } else {
            // repay with debtToken (we computed debtAmount earlier using Helper.getAmountInV2 which *must* include fee)
            require(IERC20(debtToken).balanceOf(address(this)) >= cb.debtAmount, "V2 callback: insufficient debtToken");
            IERC20(debtToken).safeTransfer(msg.sender, cb.debtAmount);
        }

        _finalizeProfit(cb.arb);
    }

    // Uniswap V3 swap callback (handles two modes: internal simple swap or repay-with-other)
    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        // first byte indicates small-mode or repay-mode
        uint8 callbackMode = abi.decode(data, (uint8));
        if (callbackMode == 1) {
            // simple internal swap: data=(uint8, tokenIn, tokenOut)
            (, address tokenIn, ) = abi.decode(data, (uint8, address, address));
            address required = amount0Delta > 0 ? IUniswapV3Pool(msg.sender).token0() : IUniswapV3Pool(msg.sender).token1();
            uint256 requiredAmt = amount0Delta > 0 ? uint256(amount0Delta) : uint256(amount1Delta);
            require(required == tokenIn, "V3 simple swap mismatch");
            require(IERC20(required).balanceOf(address(this)) >= requiredAmt, "V3 simple swap insuff");
            IERC20(required).safeTransfer(msg.sender, requiredAmt);
            return;
        }

        // repay-with-other path encoded as (uint8, ArbitrageData, uint256)
        (, ArbitrageData memory arb, ) = abi.decode(data, (uint8, ArbitrageData, uint256));
        require(msg.sender == arb.pools[0], "V3 swap callback: unexpected pool");

        bool borrowedIs0 = amount0Delta < 0;
        uint256 borrowedAmount = borrowedIs0 ? uint256(-amount0Delta) : uint256(-amount1Delta);
        address t0 = IUniswapV3Pool(arb.pools[0]).token0();
        address t1 = IUniswapV3Pool(arb.pools[0]).token1();
        address borrowedToken = borrowedIs0 ? t0 : t1;

        require(arb.pools.length >= 2, "V3 repay-other needs poolOut");
        address poolOut = arb.pools[1];
        address tokenA = borrowedToken;
        address tokenB = arb.tokens[1];

        if (Helper._isUniswapV3(poolOut)) {
            IUniswapV3Pool pOut = IUniswapV3Pool(poolOut);
            bool zeroForOneOut = (tokenA == pOut.token0());
            pOut.swap(address(this), zeroForOneOut, int256(borrowedAmount), 0, abi.encode(uint8(1), tokenA, tokenB));
        } else {
            IUniswapV2Pair sp = IUniswapV2Pair(poolOut);
            IERC20(tokenA).safeTransfer(poolOut, borrowedAmount);
            (uint112 r0s, uint112 r1s,) = sp.getReserves();
            (uint256 inS, uint256 outS) = tokenA == sp.token0() ? (uint256(r0s), uint256(r1s)) : (uint256(r1s), uint256(r0s));
            uint256 amountBOut = Helper.getAmountOutV2(borrowedAmount, inS, outS);
            uint256 o0 = tokenB == sp.token0() ? amountBOut : 0;
            uint256 o1 = tokenB == sp.token0() ? 0 : amountBOut;
            sp.swap(o0, o1, address(this), "");
        }

        // transfer owed tokens to pool0 as indicated by positive deltas
        if (amount0Delta > 0) {
            uint256 owe0 = uint256(amount0Delta);
            require(IERC20(t0).balanceOf(address(this)) >= owe0, "V3 swap owe0 insuff");
            IERC20(t0).safeTransfer(msg.sender, owe0);
        }
        if (amount1Delta > 0) {
            uint256 owe1 = uint256(amount1Delta);
            require(IERC20(t1).balanceOf(address(this)) >= owe1, "V3 swap owe1 insuff");
            IERC20(t1).safeTransfer(msg.sender, owe1);
        }

        _finalizeProfit(arb);
    }

    // V3 flash callback
    function uniswapV3FlashCallback(uint256 fee0, uint256 fee1, bytes calldata data) external {
        (ArbitrageData memory arb, uint256 borrowed) = abi.decode(data, (ArbitrageData, uint256));
        require(msg.sender == arb.pools[0], "V3 flash unexpected");

        _executeTrade(arb, borrowed);

        IUniswapV3Pool pool = IUniswapV3Pool(arb.pools[0]);
        address t0 = pool.token0();
        address t1 = pool.token1();

        if (fee0 > 0) {
            uint256 owe0 = borrowed + fee0;
            require(IERC20(t0).balanceOf(address(this)) >= owe0, "V3 flash repay0 insuff");
            IERC20(t0).safeTransfer(msg.sender, owe0);
        }
        if (fee1 > 0) {
            uint256 owe1 = borrowed + fee1;
            require(IERC20(t1).balanceOf(address(this)) >= owe1, "V3 flash repay1 insuff");
            IERC20(t1).safeTransfer(msg.sender, owe1);
        }

        _finalizeProfit(arb);
    }

    // ---------------- Core execution ----------------
    function _executeTrade(ArbitrageData memory arb, uint256 borrowedAmount) internal {
        if (arb.pools.length == 2) {
            _executeDirect(arb, borrowedAmount);
        } else if (arb.pools.length == 3) {
            _executeTriangularV2(arb, borrowedAmount);
        } else revert("unsupported path");
    }

    function _executeDirect(ArbitrageData memory arb, uint256 amountIn) internal {
        address cur = arb.tokens[0];
        uint256 amt = amountIn;
        for (uint256 i = 0; i < arb.pools.length; ++i) {
            address pool = arb.pools[i];
            address next = arb.tokens[i + 1];
            amt = _swap(pool, cur, next, amt);
            cur = next;
        }
    }

    function _executeTriangularV2(ArbitrageData memory arb, uint256 amountIn) internal {
        uint256 curAmt = amountIn;
        address curTok = arb.tokens[0];
        for (uint i = 0; i < 3; ++i) {
            address pool = arb.pools[i];
            address next = arb.tokens[i + 1];
            curAmt = _swap(pool, curTok, next, curAmt);
            curTok = next;
        }
    }

    function _swap(address pool, address tokenIn, address tokenOut, uint256 amountIn) internal returns (uint256) {
        if (Helper._isUniswapV3(pool)) {
            IUniswapV3Pool p = IUniswapV3Pool(pool);
            bool zeroForOne = (tokenIn == p.token0());
            (int256 a0, int256 a1) = p.swap(address(this), zeroForOne, int256(amountIn), 0, abi.encode(uint8(1), tokenIn, tokenOut));
            uint256 out = zeroForOne ? uint256(-a1) : uint256(-a0);
            return out;
        } else {
            IUniswapV2Pair p = IUniswapV2Pair(pool);
            IERC20(tokenIn).safeTransfer(pool, amountIn);
            (uint112 r0, uint112 r1,) = p.getReserves();
            (uint256 rIn, uint256 rOut) = tokenIn == p.token0() ? (uint256(r0), uint256(r1)) : (uint256(r1), uint256(r0));
            uint256 outAmt = Helper.getAmountOutV2(amountIn, rIn, rOut);
            uint256 out0 = tokenOut == p.token0() ? outAmt : 0;
            uint256 out1 = tokenOut == p.token0() ? 0 : outAmt;
            p.swap(out0, out1, address(this), "");
            return outAmt;
        }
    }

    // ---------------- Profit handling ----------------
    // do not transfer owner funds inside callbacks. Record profit and allow withdraw.
    function _finalizeProfit(ArbitrageData memory arb) internal {
        if (arb.profitToken == address(0)) return;
        uint256 bal = IERC20(arb.profitToken).balanceOf(address(this));
        require(bal >= arb.minProfit, "insufficient profit");
        // accumulate for owner
        pendingProfit[arb.profitToken] += bal;
        emit ArbitrageExecuted(arb.profitToken, bal);
    }

    function withdrawProfit(address token) external onlyOwner nonReentrant {
        uint256 amt = pendingProfit[token];
        require(amt > 0, "no profit");
        pendingProfit[token] = 0;
        if (token == WETH) {
            IWETH(WETH).withdraw(amt);
            payable(owner()).transfer(amt);
        } else {
            IERC20(token).safeTransfer(owner(), amt);
        }
        emit ProfitWithdrawn(owner(), token, amt);
    }

    // ---------------- Simulation helpers ----------------
    function getProfitability(ArbitrageData memory arb, uint256 borrow) public view returns (uint256 profit) {
        // V2 direct
        if (arb.pools.length >= 2 && !Helper._isUniswapV3(arb.pools[0]) && !Helper._isUniswapV3(arb.pools[1])) {
            IUniswapV2Pair poolA = IUniswapV2Pair(arb.pools[0]);
            IUniswapV2Pair poolB = IUniswapV2Pair(arb.pools[1]);
            address tokenA = arb.tokens[0];
            // reserves
            (uint112 rA0, uint112 rA1,) = poolA.getReserves();
            (uint112 rB0, uint112 rB1,) = poolB.getReserves();

            if (arb.mode == 0) {
                // sell A on high pool (poolB) then buy back on poolA
                uint256 outB = Helper.getAmountOutV2(borrow, uint256(rB0), uint256(rB1));
                uint256 outA = Helper.getAmountOutV2(outB, uint256(rA1), uint256(rA0));
                profit = outA > borrow ? outA - borrow : 0;
            } else {
                // repay with other token: debtB required and outB from selling in high pool
                uint256 debtB = Helper.getAmountInV2(borrow, uint256(rA0), uint256(rA1));
                uint256 outB = Helper.getAmountOutV2(borrow, uint256(rB0), uint256(rB1));
                profit = outB > debtB ? outB - debtB : 0;
            }
            return profit;
        }

        // V3 via quoter
        if (address(v3Quoter) != address(0) && arb.pools.length >= 2) {
            address tokenA = arb.tokens[0];
            address tokenB = arb.tokens[1];
            uint24 fee0 = arb.fees.length > 0 ? arb.fees[0] : 3000;
            uint24 fee1 = arb.fees.length > 1 ? arb.fees[1] : 3000;

            if (arb.mode == 0) {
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

    // ---------------- Emergency ----------------
    function emergencyWithdraw(address token, uint256 amount) external onlyOwner {
        if (token == address(0)) payable(owner()).transfer(amount);
        else IERC20(token).safeTransfer(owner(), amount);
    }

    receive() external payable {}
    fallback() external payable {}
}
