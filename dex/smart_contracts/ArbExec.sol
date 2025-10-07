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

struct ArbData {
    address[] tokens;
    address[] pools;
    uint256 amountIn;
    address borrowToken;
    address profitToken;
    uint24[] fees;
    uint256 minProfit;
    uint8 mode; // 0 = same-token repay, 1 = repay-with-other
}

struct V2CB {
    ArbData arb;
    uint256 borrowed;
    address debtToken;
    uint256 debtAmount;
    address targetPool;
    uint256 expectedOut;
}

contract ArbExec is Ownable, ReentrancyGuard {
    using SafeERC20 for IERC20;

    address public immutable WETH;
    address public immutable v3Quoter;
    address public immutable AAVE_POOL;
    address public immutable BALANCER_VAULT;

    event FLA(address indexed t, uint256 a);
    event FSV2(address indexed p, uint256 a);
    event FSV3(address indexed p, uint256 a);
    event DONE(address indexed profitToken, uint256 amt);

    constructor(address _w, address _q, address _a, address _b) Ownable(msg.sender) {
        WETH = _w;
        v3Quoter = _q;
        AAVE_POOL = _a;
        BALANCER_VAULT = _b;
    }

    // -------- execute entry --------
    function execute(ArbData memory arb, bool forceAave, bool forceBalancer) external onlyOwner nonReentrant {
        require(arb.tokens.length >= 2, "bad path");
        require(arb.pools.length == arb.tokens.length - 1, "path mismatch");

        (ArbData memory ad, uint256 borrowAmt) = _determineBorrowAmount(arb);
        require(borrowAmt > 0, "bad amt");

        require(getProfitability(ad, borrowAmt) > ad.minProfit, "no profit");

        bytes memory payload = abi.encode(ad, borrowAmt);

        if (forceAave && AAVE_POOL != address(0)) _initiateAaveFlashloan(ad, borrowAmt, payload);
        else if (forceBalancer && BALANCER_VAULT != address(0)) _initiateBalancerFlashloan(ad, borrowAmt, payload);
        else _initiatePoolFlashswap(ad, borrowAmt, payload);
    }

    // -------- borrow amount & prep -------
    function _determineBorrowAmount(ArbData memory arb) internal view returns (ArbData memory, uint256) {
        // minimal assumptions: V2 pairs for checks; for V3 path rely on Helper
        IUniswapV2Pair p0 = IUniswapV2Pair(arb.pools[0]);
        IUniswapV2Pair p1 = IUniswapV2Pair(arb.pools[1]);

        require(p0.token0() == arb.borrowToken || p0.token1() == arb.borrowToken, "bad borrow token");
        require(p0.token0() < p0.token1() && p1.token0() < p1.token1(), "nonstandard pair");
        require(p1.token0() == p0.token0(), "mismatch pair");

        bool borrowSmaller = (arb.borrowToken == p0.token0());
        (arb.pools, arb.tokens) = Helper.sortPools(arb.pools, arb.tokens, borrowSmaller, arb.mode);

        if (arb.amountIn > 0) return (arb, arb.amountIn);

        if (arb.pools.length == 2 && !Helper._isUniswapV3(arb.pools[0])) {
            (uint112 r0, uint112 r1,) = IUniswapV2Pair(arb.pools[0]).getReserves();
            (uint112 rs0, uint112 rs1,) = IUniswapV2Pair(arb.pools[1]).getReserves();
            (uint256 res0,) = arb.borrowToken == p0.token0() ? (r0, r1) : (r1, r0);
            return (arb, Helper.calcOptimalV2Borrow(res0, rs0, rs1));
        }
        return (arb, Helper.estimateOptimalV3Borrow(arb.pools, arb.fees, v3Quoter));
    }

    // -------- initiators --------
    function _initiateAaveFlashloan(ArbData memory arb, uint256 amt, bytes memory payload) internal {
        address[] memory a = new address[](1); a[0] = arb.borrowToken;
        uint256[] memory am = new uint256[](1); am[0] = amt;
        uint256[] memory m = new uint256[](1); m[0] = 0;
        IAavePool(AAVE_POOL).flashLoan(address(this), a, am, m, address(this), payload, 0);
        emit FLA(arb.borrowToken, amt);
    }

    function _initiateBalancerFlashloan(ArbData memory arb, uint256 amt, bytes memory payload) internal {
        address[] memory a = new address[](1); a[0] = arb.borrowToken;
        uint256[] memory am = new uint256[](1); am[0] = amt;
        IBalancerVault(BALANCER_VAULT).flashLoan(address(this), a, am, payload);
        emit FLA(arb.borrowToken, amt);
    }

    function _initiatePoolFlashswap(ArbData memory arb, uint256 borrowAmt, bytes memory payload) internal {
        if (Helper._isUniswapV3(arb.pools[0])) {
            if (arb.mode == 0) {
                IUniswapV3Pool(arb.pools[0]).flash(address(this), borrowAmt, 0, payload);
                emit FSV3(arb.pools[0], borrowAmt);
            } else {
                (ArbData memory ad, uint256 b) = abi.decode(payload, (ArbData, uint256));
                bytes memory data = abi.encode(uint8(2), ad, b);
                bool z = (arb.borrowToken == IUniswapV3Pool(arb.pools[0]).token0());
                IUniswapV3Pool(arb.pools[0]).swap(address(this), z, -int256(borrowAmt), 0, data);
                emit FSV3(arb.pools[0], borrowAmt);
            }
            return;
        }

        // V2 path
        IUniswapV2Pair pair = IUniswapV2Pair(arb.pools[0]);
        address token0 = pair.token0();
        (uint112 r0, uint112 r1,) = pair.getReserves();
        address debtToken = (token0 == arb.borrowToken) ? pair.token1() : token0;

        uint256 debtAmount;
        if (arb.mode == 0) debtAmount = borrowAmt;
        else debtAmount = arb.borrowToken == token0 ? Helper.getAmountInV2(borrowAmt, r1, r0) : Helper.getAmountInV2(borrowAmt, r0, r1);

        V2CB memory cb;
        {
            address sellPool = arb.pools[1];
            uint256 expectedOut;
            if (Helper._isUniswapV3(sellPool)) {
                expectedOut = IUniswapV3Quoter(v3Quoter).quoteExactInputSingle(arb.borrowToken, debtToken, arb.fees[1], borrowAmt, 0);
            } else {
                IUniswapV2Pair sp = IUniswapV2Pair(sellPool);
                (uint112 sr0, uint112 sr1,) = sp.getReserves();
                (address s0,) = (sp.token0(), sp.token1());
                expectedOut = arb.borrowToken == s0 ? Helper.getAmountOutV2(borrowAmt, sr0, sr1) : Helper.getAmountOutV2(borrowAmt, sr1, sr0);
            }
            cb.arb = arb;
            cb.borrowed = borrowAmt;
            cb.debtToken = debtToken;
            cb.debtAmount = debtAmount;
            cb.targetPool = sellPool;
            cb.expectedOut = expectedOut;
        }

        bytes memory dat = abi.encode(cb);
        (uint256 a0out, uint256 a1out) = (arb.borrowToken == token0) ? (borrowAmt, uint256(0)) : (uint256(0), borrowAmt);
        pair.swap(a0out, a1out, address(this), dat);
        emit FSV2(address(pair), borrowAmt);
    }

    // -------- AAVE callback --------
    function executeOperation(address[] calldata assets, uint256[] calldata amounts, uint256[] calldata premiums, address initiator, bytes calldata params) external returns (bool) {
        require(msg.sender == AAVE_POOL, "auth");
        require(initiator == address(this), "initiator");
        (ArbData memory arb, uint256 borrowed) = abi.decode(params, (ArbData, uint256));
        _executeTrade(arb, borrowed);
        uint256 repay = amounts[0] + premiums[0];
        IERC20(assets[0]).safeTransfer(AAVE_POOL, repay);
        _processProfit(arb);
        emit DONE(arb.profitToken, IERC20(arb.profitToken).balanceOf(address(this)));
        return true;
    }

    // -------- Balancer callback --------
    function receiveFlashLoan(address[] memory tokens, uint256[] memory amounts, uint256[] memory feeAmounts, bytes memory userData) external {
        require(msg.sender == BALANCER_VAULT, "auth");
        (ArbData memory arb, uint256 borrowed) = abi.decode(userData, (ArbData, uint256));
        _executeTrade(arb, borrowed);
        uint256 repay = amounts[0] + feeAmounts[0];
        IERC20(tokens[0]).safeTransfer(BALANCER_VAULT, repay);
        _processProfit(arb);
        emit DONE(arb.profitToken, IERC20(arb.profitToken).balanceOf(address(this)));
    }

    // -------- V2 flashswap callback --------
    function uniswapV2Call(address sender, uint amount0, uint amount1, bytes calldata data) external {
        V2CB memory cb = abi.decode(data, (V2CB));
        require(msg.sender == cb.arb.pools[0], "pair");
        require(sender == address(this), "sender");

        uint256 borrowed = amount0 > 0 ? amount0 : amount1;
        address borrowToken = cb.arb.borrowToken;
        address debtToken = cb.debtToken;
        address sellPool = cb.targetPool;
        uint256 debtAmt = cb.debtAmount;
        uint256 expected = cb.expectedOut;

        if (cb.arb.mode == 0) {
            // round-trip: A->B->A : arb.pools expected = [high, low]
            _executeTrade(cb.arb, borrowed);
        } else {
            // sell borrowed on sellPool to obtain debtToken
            if (Helper._isUniswapV3(sellPool)) {
                IUniswapV3Pool sp = IUniswapV3Pool(sellPool);
                bool z = (borrowToken == sp.token0());
                (int256 out0, int256 out1) = sp.swap(address(this), z, int256(borrowed), 0, abi.encode(uint8(1), borrowToken, debtToken));
                uint256 got = z ? uint256(uint256(-out1)) : uint256(uint256(-out0));
                require(got >= expected, "insuf out");
            } else {
                IERC20(borrowToken).safeTransfer(sellPool, borrowed);
                IUniswapV2Pair sp = IUniswapV2Pair(sellPool);
                // (uint256 res0, uint256 res1, ) = sp.getReserves();
                (address s0,) = (sp.token0(), sp.token1());
                // expected out param precomputed; use it to request correct side
                uint256 out0 = debtToken == s0 ? expected : 0;
                uint256 out1 = debtToken == s0 ? 0 : expected;
                sp.swap(out0, out1, address(this), "");
            }
        }

        // repay borrow pair
        if (cb.arb.mode == 0) {
            uint256 fee = (borrowed * 3) / 1000;
            uint256 repay = borrowed + fee;
            require(IERC20(borrowToken).balanceOf(address(this)) >= repay, "insuf");
            IERC20(borrowToken).safeTransfer(msg.sender, repay);
        } else {
            require(IERC20(debtToken).balanceOf(address(this)) >= debtAmt, "insuf debt");
            IERC20(debtToken).safeTransfer(msg.sender, debtAmt);
        }

        _processProfit(cb.arb);
        emit DONE(cb.arb.profitToken, IERC20(cb.arb.profitToken).balanceOf(address(this)));
    }

    // -------- V3 swap callback -------
    function uniswapV3SwapCallback(int256 a0, int256 a1, bytes calldata data) external {
        uint8 mode = abi.decode(data, (uint8));
        if (mode == 1) {
            // simple internal swap path
            (, address tokenIn, ) = abi.decode(data, (uint8, address, address));
            address req = a0 > 0 ? IUniswapV3Pool(msg.sender).token0() : IUniswapV3Pool(msg.sender).token1();
            uint256 need = a0 > 0 ? uint256(a0) : uint256(a1);
            require(req == tokenIn, "mismatch");
            require(IERC20(req).balanceOf(address(this)) >= need, "bal low");
            IERC20(req).safeTransfer(msg.sender, need);
            return;
        }

        (, ArbData memory arb, ) = abi.decode(data, (uint8, ArbData, uint256));
        require(msg.sender == arb.pools[0], "pool0");

        bool borrowedIs0 = a0 < 0;
        uint256 borrowed = borrowedIs0 ? uint256(-a0) : uint256(-a1);
        address t0 = IUniswapV3Pool(arb.pools[0]).token0();
        address t1 = IUniswapV3Pool(arb.pools[0]).token1();
        address borrowedToken = borrowedIs0 ? t0 : t1;

        if (arb.mode == 0) revert("not sup"); // not supported here
        // repay-with-other: sell borrowedToken on poolOut
        require(arb.pools.length >= 2, "no out");
        address poolOut = arb.pools[1];
        address tokenA = borrowedToken;
        address tokenB = arb.tokens[1];

        if (Helper._isUniswapV3(poolOut)) {
            IUniswapV3Pool p = IUniswapV3Pool(poolOut);
            bool z = (tokenA == p.token0());
            p.swap(address(this), z, int256(borrowed), 0, abi.encode(uint8(1), tokenA, tokenB));
        } else {
            IUniswapV2Pair sp = IUniswapV2Pair(poolOut);
            IERC20(tokenA).safeTransfer(poolOut, borrowed);
            (uint112 r0s, uint112 r1s,) = sp.getReserves();
            (uint256 inS, uint256 outS) = tokenA == sp.token0() ? (uint256(r0s), uint256(r1s)) : (uint256(r1s), uint256(r0s));
            uint256 out = Helper.getAmountOutV2(borrowed, inS, outS);
            uint256 o0 = tokenB == sp.token0() ? out : 0;
            uint256 o1 = tokenB == sp.token0() ? 0 : out;
            sp.swap(o0, o1, address(this), "");
        }

        if (a0 > 0) {
            uint256 owe0 = uint256(a0);
            require(IERC20(t0).balanceOf(address(this)) >= owe0, "insuf0");
            IERC20(t0).safeTransfer(msg.sender, owe0);
        }
        if (a1 > 0) {
            uint256 owe1 = uint256(a1);
            require(IERC20(t1).balanceOf(address(this)) >= owe1, "insuf1");
            IERC20(t1).safeTransfer(msg.sender, owe1);
        }

        _processProfit(arb);
        emit DONE(arb.profitToken, IERC20(arb.profitToken).balanceOf(address(this)));
    }

    // -------- V3 flash callback -------
    function uniswapV3FlashCallback(uint256 f0, uint256 f1, bytes calldata data) external {
        (ArbData memory arb, uint256 borrowed) = abi.decode(data, (ArbData, uint256));
        require(msg.sender == arb.pools[0], "pool0");
        _executeTrade(arb, borrowed);
        IUniswapV3Pool pool = IUniswapV3Pool(arb.pools[0]);
        address t0 = pool.token0();
        address t1 = pool.token1();
        if (f0 > 0) { uint256 owe0 = borrowed + f0; require(IERC20(t0).balanceOf(address(this)) >= owe0, "insuf"); IERC20(t0).safeTransfer(msg.sender, owe0); }
        if (f1 > 0) { uint256 owe1 = borrowed + f1; require(IERC20(t1).balanceOf(address(this)) >= owe1, "insuf"); IERC20(t1).safeTransfer(msg.sender, owe1); }
        _processProfit(arb);
        emit DONE(arb.profitToken, IERC20(arb.profitToken).balanceOf(address(this)));
    }

    // -------- Core execution --------
    function _executeTrade(ArbData memory arb, uint256 borrowed) internal {
        if (arb.pools.length == 2) _executeDirect(arb, borrowed);
        else if (arb.pools.length == 3) _executeTri(arb, borrowed);
        else revert("unsupported");
    }

    function _executeDirect(ArbData memory arb, uint256 amountIn) internal {
        address cur = arb.tokens[0];
        uint256 amt = amountIn;
        for (uint i = 0; i < arb.pools.length; i++) {
            address pool = arb.pools[i];
            address next = arb.tokens[i+1];
            amt = _swap(pool, cur, next, amt);
            cur = next;
        }
    }

    function _executeTri(ArbData memory arb, uint256 amountIn) internal {
        address cur = arb.tokens[0];
        uint256 amt = amountIn;
        for (uint i = 0; i < 3; i++) {
            address pool = arb.pools[i];
            address next = arb.tokens[i+1];
            amt = _swap(pool, cur, next, amt);
            cur = next;
        }
    }

    function _swap(address pool, address tokenIn, address tokenOut, uint256 amountIn) internal returns (uint256 out) {
        if (Helper._isUniswapV3(pool)) {
            IUniswapV3Pool p = IUniswapV3Pool(pool);
            bool z = (tokenIn == p.token0());
            (int256 a0, int256 a1) = p.swap(address(this), z, int256(amountIn), 0, abi.encode(uint8(1), tokenIn, tokenOut));
            out = z ? uint256(uint256(-a1)) : uint256(uint256(-a0));
            return out;
        }
        IUniswapV2Pair p2 = IUniswapV2Pair(pool);
        IERC20(tokenIn).safeTransfer(pool, amountIn);
        (uint112 r0, uint112 r1,) = p2.getReserves();
        (uint256 rin, uint256 rout) = tokenIn == p2.token0() ? (uint256(r0), uint256(r1)) : (uint256(r1), uint256(r0));
        out = Helper.getAmountOutV2(amountIn, rin, rout);
        uint256 o0 = tokenOut == p2.token0() ? out : 0;
        uint256 o1 = tokenOut == p2.token0() ? 0 : out;
        p2.swap(o0, o1, address(this), "");
    }

    // -------- Profit handling --------
    function _processProfit(ArbData memory arb) internal {
        if (arb.profitToken == address(0)) return;
        uint256 bal = IERC20(arb.profitToken).balanceOf(address(this));
        require(bal >= arb.minProfit, "min profit");
        if (arb.profitToken == WETH) {
            IWETH(WETH).withdraw(bal);
            payable(owner()).transfer(bal);
        } else {
            IERC20(arb.profitToken).safeTransfer(owner(), bal);
        }
    }

    // -------- Profitability sim --------
    function getProfitability(ArbData memory arb, uint256 borrow)
        public
        view
        returns (uint256 profit)
    {
        uint256 current = borrow;
        uint256 outAmount;
        uint256 debtAmount;

        // Handle single-hop edge case
        if (arb.pools.length == 0 || arb.tokens.length < 2) return 0;

        // Loop through all pools (V2/V3 mixed allowed)
        for (uint i = 0; i < arb.pools.length; i++) {
            address pool = arb.pools[i];
            address tokenIn = arb.tokens[i];
            address tokenOut = arb.tokens[i + 1];

            if (Helper._isUniswapV3(pool)) {
                // --- V3 path ---
                uint24 fee = arb.fees.length > i ? arb.fees[i] : 3000;
                try IUniswapV3Quoter(v3Quoter).quoteExactInputSingle(
                    tokenIn,
                    tokenOut,
                    fee,
                    current,
                    0
                ) returns (uint256 outV3) {
                    current = outV3;
                } catch {
                    return 0; // failed quote
                }
            } else {
                // --- V2 path ---
                (uint112 r0, uint112 r1,) = IUniswapV2Pair(pool).getReserves();
                address t0 = IUniswapV2Pair(pool).token0();
                if (tokenIn == t0) {
                    current = Helper.getAmountOutV2(current, r0, r1);
                } else {
                    current = Helper.getAmountOutV2(current, r1, r0);
                }
            }
        }

        outAmount = current;

        // --- Mode-specific profitability ---
        if (arb.mode == 0) {
            // mode 0: direct profit comparison
            profit = outAmount > borrow ? outAmount - borrow : 0;
        } else {
            // mode 1: repay-with-corresponding token
            // We compute how much debt token (tokenOut of first pool)
            // is needed to cover borrowed token (borrow)
            address pool0 = arb.pools[0];
            if (Helper._isUniswapV3(pool0)) {
                uint24 fee0 = arb.fees.length > 0 ? arb.fees[0] : 3000;
                try IUniswapV3Quoter(v3Quoter).quoteExactInputSingle(
                    arb.tokens[0],
                    arb.tokens[1],
                    fee0,
                    borrow,
                    0
                ) returns (uint256 debt) {
                    debtAmount = debt;
                } catch {
                    return 0;
                }
            } else {
                (uint112 r0, uint112 r1,) = IUniswapV2Pair(pool0).getReserves();
                address t0 = IUniswapV2Pair(pool0).token0();
                if (arb.tokens[0] == t0) {
                    debtAmount = Helper.getAmountInV2(borrow, r1, r0);
                } else {
                    debtAmount = Helper.getAmountInV2(borrow, r0, r1);
                }
            }

            profit = outAmount > debtAmount ? outAmount - debtAmount : 0;
        }

        return profit;
    }


    // emergency
    function emergencyWithdraw(address token, uint256 amount) external onlyOwner {
        if (token == address(0)) payable(owner()).transfer(address(this).balance);
        else IERC20(token).safeTransfer(owner(), amount);
    }

    receive() external payable {}
    fallback() external payable {}
}
