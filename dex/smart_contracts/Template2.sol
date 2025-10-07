// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

/*
  AdvancedDirectArbitrageExecutor.sol
  - Supports Aave flashLoan, Balancer flashLoan, UniswapV2 flash-swap, UniswapV3 flash & swap borrow
  - Execution modes: repay with borrowed token OR repay with other token
  - Uses ArbitrageMath library for V2 optimal borrow & V2 math helpers
*/

import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";

import "./ArbitrageMath.sol";

/// Minimal interfaces used in this contract (self-contained)
interface IAavePool {
    // Aave v2 / v3 style unified flashLoan (simplified for contract)
    function flashLoan(
        address receiverAddress,
        address[] calldata assets,
        uint256[] calldata amounts,
        uint256[] calldata modes,
        address onBehalfOf,
        bytes calldata params,
        uint16 referralCode
    ) external;
}

interface IBalancerVault {
    function flashLoan(address recipient, address[] calldata tokens, uint256[] calldata amounts, bytes calldata userData) external;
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
    function quoteExactOutputSingle(address tokenIn, address tokenOut, uint24 fee, uint256 amountOut, uint160 sqrtPriceLimitX96) external view returns (uint256 amountIn);
}

interface IUniswapV3Pool {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function fee() external view returns (uint24);

    // swap: amountSpecified > 0 => exact input; amountSpecified < 0 => exact output (you receive -amountSpecified)
    function swap(address recipient, bool zeroForOne, int256 amountSpecified, uint160 sqrtPriceLimitX96, bytes calldata data) external returns (int256 amount0, int256 amount1);

    // flash: pool sends amount0/amount1 to recipient and expects repayment + fee in callback
    function flash(address recipient, uint256 amount0, uint256 amount1, bytes calldata data) external;
}

/* ---------------------------
   Library
--------------------------- */
library SafeCast {
    function toUint256(int256 x) internal pure returns (uint256) {
        require(x >= 0, "neg");
        return uint256(x);
    }
}

/* ---------------------------
   Contract
--------------------------- */
contract AdvancedDirectArbitrageExecutor is ReentrancyGuard, Ownable {
    using SafeERC20 for IERC20;
    using ArbitrageMath for uint256;

    // Immutable connectors
    address public immutable WETH;
    address public immutable AAVE_POOL;
    address public immutable BALANCER_VAULT;
    address public immutable UNISWAP_V3_QUOTER;

    // Trade types & modes
    enum TradeType { DirectV2, DirectV3, TriangularV2 }
    enum ExecutionMode { RepayBorrowedToken, RepayWithOtherToken }

    struct ArbitrageData {
        TradeType tradeType;
        ExecutionMode execMode;
        address[] pools;        // length >= 2 for direct trades
        address[] tokens;       // tokens involved; tokens[0] is borrowed
        uint256 amountIn;       // if >0 used directly (off-chain precomputed), else contract tries to compute optimal
        uint24[] fees;          // v3 fee tiers if relevant (fees[0] = pool0 fee, fees[1] = pool1 fee)
        address profitToken;    // token to unwrap to WETH maybe
        address flashloanProvider; // if provided and equals AAVE_POOL or BALANCER_VAULT use it, else fallback
    }

    // Events
    event FlashloanInitiated(address provider, address borrowedToken, uint256 amount);
    event BalancerFlashloanInitiated(address provider, address borrowedToken, uint256 amount);
    event FlashSwapV2Initiated(address pair, address borrowedToken, uint256 amount);
    event FlashSwapV3Initiated(address pool, address borrowedToken, uint256 amount, ExecutionMode mode);
    event ArbitrageExecuted(address indexed initiator, uint256 borrowed, uint256 profit, address profitToken);

    constructor(address _WETH, address _aavePool, address _balancerVault, address _v3Quoter) Ownable(msg.sender) {
        require(_WETH != address(0), "weth=0");
        WETH = _WETH;
        AAVE_POOL = _aavePool;
        BALANCER_VAULT = _balancerVault;
        UNISWAP_V3_QUOTER = _v3Quoter;
    }

    // --------- Entry point (single function) ----------
    // Caller may pass params.amountIn > 0 (off-chain computed) or set amountIn == 0 to let contract compute:
    //  - For DirectV2, contract uses ArbitrageMath.calcOptimalV2Borrow
    //  - For DirectV3, contract uses lightweight sampling via Uniswap V3 quoter (if configured) — limited iterations
    function initiateFlashArbitrage(ArbitrageData calldata params) external onlyOwner nonReentrant {
        require(params.pools.length >= 1, "Invalid pools length");
        require(params.tokens.length >= 2, "Invalid tokens length");
        // No longer force amountIn > 0: allow off-chain or on-chain computation

        // compute borrow amount: if caller provided use that, otherwise attempt to compute best candidate
        uint256 optimalBorrowAmount;
        if (params.amountIn > 0) {
            optimalBorrowAmount = params.amountIn;
        } else {
            // compute fallback depending on tradeType
            if (params.tradeType == TradeType.DirectV2) {
                optimalBorrowAmount = _getOptimalV2BorrowAmount(params);
            } else if (params.tradeType == TradeType.DirectV3) {
                optimalBorrowAmount = _estimateOptimalV3Borrow(params);
            } else if (params.tradeType == TradeType.TriangularV2) {
                // triangular optimization is complex; require off-chain precompute for now
                revert("Triangular requires amountIn (off-chain)");
            } else {
                revert("Unknown tradeType");
            }
        }

        require(optimalBorrowAmount > 0, "Optimal amount is zero");

        // For Aave/Balancer we only support repay-with-borrowed-token mode (they require same-token repayment)
        if (params.flashloanProvider != address(0)) {
            if (params.flashloanProvider == AAVE_POOL) {
                require(params.execMode == ExecutionMode.RepayBorrowedToken, "Aave needs repayBorrowed");
            } else if (params.flashloanProvider == BALANCER_VAULT) {
                require(params.execMode == ExecutionMode.RepayBorrowedToken, "Balancer needs repayBorrowed");
            }
        }

        // Estimate profitability (basic)
        uint256 estimatedProfit = getProfitability(params, optimalBorrowAmount);
        // Loan fee estimate - only meaningful for Aave; for V2/V3 fallbacks fee may be 0 or implicit
        uint256 loanFeeEstimate = 0;
        if (params.flashloanProvider == AAVE_POOL) {
            // Aave V3 typical fee ~ 0.09% (9 / 10000). Use conservative estimate. In real deploy, read Aave constant if available.
            loanFeeEstimate = (optimalBorrowAmount * 9) / 10000;
        }

        require(estimatedProfit > loanFeeEstimate, "Insufficient profit");

        bytes memory encoded = abi.encode(params, optimalBorrowAmount);

        // If explicit flashloan provider provided and matches AAVE_POOL -> use Aave
        if (params.flashloanProvider != address(0) && params.flashloanProvider == AAVE_POOL && AAVE_POOL != address(0)) {
            address[] memory assets = new address[](1);
            assets[0] = params.tokens[0];
            uint256[] memory amounts = new uint256[](1);
            amounts[0] = optimalBorrowAmount;
            uint256[] memory modes = new uint256[](1);
            modes[0] = 0;
            emit FlashloanInitiated(AAVE_POOL, params.tokens[0], optimalBorrowAmount);
            IAavePool(AAVE_POOL).flashLoan(address(this), assets, amounts, modes, address(this), encoded, 0);
            return;
        }

        // If explicit balancer vault requested
        if (params.flashloanProvider != address(0) && params.flashloanProvider == BALANCER_VAULT && BALANCER_VAULT != address(0)) {
            address[] memory tokens = new address[](1);
            tokens[0] = params.tokens[0];
            uint256[] memory amounts = new uint256[](1);
            amounts[0] = optimalBorrowAmount;
            emit BalancerFlashloanInitiated(BALANCER_VAULT, params.tokens[0], optimalBorrowAmount);
            IBalancerVault(BALANCER_VAULT).flashLoan(address(this), tokens, amounts, encoded);
            return;
        }

        // Otherwise fallback to on-chain pool mechanisms:
        if (params.tradeType == TradeType.DirectV2 || params.tradeType == TradeType.TriangularV2) {
            // Uniswap V2 flash-swap on pool[0]
            address pair = params.pools[0];
            address token0 = IUniswapV2Pair(pair).token0();

            (uint256 amount0Out, uint256 amount1Out) = params.tokens[0] == token0
                ? (optimalBorrowAmount, uint256(0))
                : (uint256(0), optimalBorrowAmount);

            emit FlashSwapV2Initiated(pair, params.tokens[0], optimalBorrowAmount);
            IUniswapV2Pair(pair).swap(amount0Out, amount1Out, address(this), encoded);
            return;
        } else if (params.tradeType == TradeType.DirectV3) {
            // Choose between V3.flash() (repay borrowed token) or V3.swap(amountSpecified < 0) (repay with other token)
            address pool0 = params.pools[0];
            if (params.execMode == ExecutionMode.RepayBorrowedToken) {
                // flash()
                address poolToken0 = IUniswapV3Pool(pool0).token0();
                uint256 amt0 = params.tokens[0] == poolToken0 ? optimalBorrowAmount : 0;
                uint256 amt1 = params.tokens[0] == poolToken0 ? 0 : optimalBorrowAmount;
                emit FlashSwapV3Initiated(pool0, params.tokens[0], optimalBorrowAmount, params.execMode);
                IUniswapV3Pool(pool0).flash(address(this), amt0, amt1, encoded);
                return;
            } else {
                // exact-output swap: request exact output (borrowed token) from pool0 by calling swap with negative amountSpecified.
                address poolToken0 = IUniswapV3Pool(pool0).token0();
                bool zeroForOne = (params.tokens[0] == poolToken0); // token0 is borrowed -> zeroForOne true (0 -> 1)
                int256 amountSpecified = -int256(optimalBorrowAmount); // negative => exact output (pool will send borrowed token)
                uint160 sqrtPriceLimit = 0;
                emit FlashSwapV3Initiated(pool0, params.tokens[0], optimalBorrowAmount, params.execMode);
                IUniswapV3Pool(pool0).swap(address(this), zeroForOne, amountSpecified, sqrtPriceLimit, encoded);
                return;
            }
        } else {
            revert("Unsupported tradeType fallback");
        }
    }

    // ---------------------------
    // Aave callback
    // executeOperation must match Aave's receiver interface; many Aave versions differ —
    // user originally used executeOperation(address[] assets, uint256[] amounts, uint256[] premiums, address initiator, bytes calldata params)
    // We'll implement the handler expected by that.
    // ---------------------------
    function executeOperation(address[] calldata assets, uint256[] calldata amounts, uint256[] calldata premiums, address initiator, bytes calldata params) external returns (bool) {
        require(msg.sender == AAVE_POOL, "AAVE: Unauthorized");
        require(initiator == address(this), "AAVE: Invalid initiator");

        // decode params passed earlier
        (ArbitrageData memory arb, uint256 borrowedAmount) = abi.decode(params, (ArbitrageData, uint256));

        // execute trade
        _executeTrade(arb, borrowedAmount);

        // repay loan + premium
        uint256 repay = amounts[0] + premiums[0];
        require(IERC20(assets[0]).balanceOf(address(this)) >= repay, "AAVE: insufficient repay");
        IERC20(assets[0]).safeTransfer(AAVE_POOL, repay);

        _processProfit(arb.profitToken);
        emit ArbitrageExecuted(msg.sender, amounts[0], IERC20(arb.profitToken).balanceOf(address(this)), arb.profitToken);
        return true;
    }

    // ---------------------------
    // Balancer callback
    // Balancer Vault will call receiveFlashLoan(recipient, tokens, amounts, feeAmounts, userData) on recipient
    // Many vault implementations vary; commonly recipient must implement:
    // function receiveFlashLoan(address[] memory tokens, uint256[] memory amounts, uint256[] memory feeAmounts, bytes memory userData) external;
    // We'll support a common signature where Vault calls this contract with tokens, amounts, feeAmounts and userData.
    // ---------------------------
    function receiveFlashLoan(address[] memory tokens, uint256[] memory amounts, uint256[] memory feeAmounts, bytes memory userData) external {
        require(msg.sender == BALANCER_VAULT, "BAL: only vault");
        // decode
        (ArbitrageData memory arb, uint256 borrowedAmount) = abi.decode(userData, (ArbitrageData, uint256));

        _executeTrade(arb, borrowedAmount);

        // repay + fee
        uint256 repay = amounts[0] + feeAmounts[0];
        IERC20(tokens[0]).safeTransfer(BALANCER_VAULT, repay);

        _processProfit(arb.profitToken);
        emit ArbitrageExecuted(msg.sender, amounts[0], IERC20(arb.profitToken).balanceOf(address(this)), arb.profitToken);
    }

    // ---------------------------
    // Uniswap V2 callback (flash-swap)
    // signature: uniswapV2Call(address sender, uint amount0, uint amount1, bytes calldata data)
    // ---------------------------
    function uniswapV2Call(address sender, uint amount0, uint amount1, bytes calldata data) external {
        // ensure callback comes from the pair we invoked (we will check in decode)
        require(sender == address(this), "V2: invalid sender");

        (ArbitrageData memory arb, uint256 borrowedAmount) = abi.decode(data, (ArbitrageData, uint256));

        // ensure msg.sender is expected pair
        require(msg.sender == arb.pools[0], "V2 callback: unexpected pair");

        // borrow token
        uint256 borrowed = amount0 > 0 ? amount0 : amount1;
        address borrowedToken = arb.tokens[0];

        // handle modes
        if (arb.execMode == ExecutionMode.RepayBorrowedToken) {
            // Old behavior: sell borrowed on poolA then buy back on poolB to repay in borrowed token
            _executeDirectV2(arb, borrowed);
            // repay: compute required repay amount precisely (derive from reserves) OR use conservative approximation
            // For correctness, compute required repay as per UniswapV2 formula:
            // required repay is borrowed + fee (0.3%). But simpler: pay back borrowed + 1 to be safe
            uint256 fee = (borrowed * 3) / 997 + 1; // conservative approx
            uint256 repay = borrowed + fee;
            require(IERC20(borrowedToken).balanceOf(address(this)) >= repay, "V2: insufficient repay");
            IERC20(borrowedToken).safeTransfer(msg.sender, repay);
        } else {
            // Repay with other token: borrow A from pair0, send A to poolOut, receive B, compute required B to repay pair0 and send it.
            require(arb.pools.length >= 2, "V2 repay-other needs poolOut");
            address poolBorrow = arb.pools[0];
            address poolSell = arb.pools[1];
            address tokenA = arb.tokens[0]; // borrowed
            address tokenB = arb.tokens[1]; // other token (we expect to receive this after selling A)

            // 1) send borrowed A to poolSell
            IERC20(tokenA).safeTransfer(poolSell, borrowed);

            // 2) get reserves of poolSell to compute expected out
            IUniswapV2Pair sellPool = IUniswapV2Pair(poolSell);
            (uint112 r0s, uint112 r1s, ) = sellPool.getReserves();
            (uint256 resInS, uint256 resOutS) = tokenA == sellPool.token0() ? (uint256(r0s), uint256(r1s)) : (uint256(r1s), uint256(r0s));
            uint256 amountBOut = borrowed.getV2AmountOut(resInS, resOutS);

            // 3) call swap on poolSell to receive tokenB
            uint256 amount0OutS = tokenB == sellPool.token0() ? amountBOut : 0;
            uint256 amount1OutS = tokenB == sellPool.token0() ? 0 : amountBOut;
            sellPool.swap(amount0OutS, amount1OutS, address(this), "");

            // 4) compute how much B required to "buy" borrowed A on poolBorrow (i.e., amountIn needed)
            IUniswapV2Pair borrowPool = IUniswapV2Pair(poolBorrow);
            (uint112 r0b, uint112 r1b, ) = borrowPool.getReserves();
            (uint256 borrowReserveA, uint256 borrowReserveB) = tokenA == borrowPool.token0() ? (uint256(r0b), uint256(r1b)) : (uint256(r1b), uint256(r0b));

            // we need B_required such that swapping B_required into borrowPool yields borrowed A
            if (borrowReserveA <= borrowed) revert("V2 borrow pool insufficient");
            uint256 bRequired = ArbitrageMath.getV2AmountIn(borrowed, borrowReserveB, borrowReserveA);

            // 5) send required B to borrow pool (repay)
            uint256 haveB = IERC20(tokenB).balanceOf(address(this));
            require(haveB >= bRequired, "V2: insufficient B to repay borrow pool");
            IERC20(tokenB).safeTransfer(msg.sender, bRequired); // msg.sender is borrowPool

            // any leftover tokenB or tokenA remains as profit
        }

        // finalize profit processing
        _processProfit(arb.profitToken);
        emit ArbitrageExecuted(msg.sender, borrowed, IERC20(arb.profitToken).balanceOf(address(this)), arb.profitToken);
    }

    // ---------------------------
    // Uniswap V3 swap callback
    // signature: uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data)
    // Called after V3 swap() with amountSpecified >0 (exact input) or <0 (exact output)
    // ---------------------------
    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        // decode
        (ArbitrageData memory arb, uint256 borrowedAmount) = abi.decode(data, (ArbitrageData, uint256));
        // ensure callback from expected pool
        require(msg.sender == arb.pools[0], "V3 callback: unexpected pool");

        // Determine borrowed token (negative delta indicates tokens sent to us)
        address pool0 = arb.pools[0];
        IUniswapV3Pool pool = IUniswapV3Pool(pool0);
        address token0 = pool.token0();
        address token1 = pool.token1();

        // amount0Delta > 0 means we owe token0; amount0Delta < 0 means pool sent token0 to us (we borrowed token0)
        bool borrowedIsToken0 = (amount0Delta < 0);
        uint256 borrowed = borrowedIsToken0 ? uint256(-amount0Delta) : uint256(-amount1Delta);
        address borrowedToken = borrowedIsToken0 ? token0 : token1;

        // If repay borrowed token mode: just run normal path (we likely initiated V3.flash earlier and are here to repay)
        if (arb.execMode == ExecutionMode.RepayBorrowedToken) {
            // We have borrowed token in hand. Execute trade using borrowed amount (sell on other pools) and then repay owed tokens (positive deltas)
            _executeDirectV3_swapFlow(arb, borrowed);

            // Now repay owed tokens indicated by positive deltas
            if (amount0Delta > 0) {
                uint256 owe0 = uint256(amount0Delta);
                address oweToken0 = token0;
                require(IERC20(oweToken0).balanceOf(address(this)) >= owe0, "V3: insufficient repay token0");
                IERC20(oweToken0).safeTransfer(msg.sender, owe0);
            }
            if (amount1Delta > 0) {
                uint256 owe1 = uint256(amount1Delta);
                address oweToken1 = token1;
                require(IERC20(oweToken1).balanceOf(address(this)) >= owe1, "V3: insufficient repay token1");
                IERC20(oweToken1).safeTransfer(msg.sender, owe1);
            }
        } else {
            // RepayWithOtherToken mode: we borrowed token A (pool sent to us), now we should send token A to poolOut to get token B,
            // then transfer token B to msg.sender (the pool) to satisfy the positive delta (what pool expects).
            require(arb.pools.length >= 2, "V3 repay-other needs poolOut");
            address poolSell = arb.pools[1];
            address tokenA = borrowedToken;
            address tokenB = arb.tokens[1];

            // 1) Send borrowed token A to poolSell and call swap on poolSell to receive B (assume poolSell is V3 or V2 based on tradeType)
            if (arb.tradeType == TradeType.DirectV2 || arb.tradeType == TradeType.TriangularV2) {
                // poolSell is V2
                IUniswapV2Pair sellPool = IUniswapV2Pair(poolSell);
                // transfer A to poolSell and call swap with amountOut computed
                IERC20(tokenA).safeTransfer(poolSell, borrowed);

                (uint112 r0s, uint112 r1s,) = sellPool.getReserves();
                (uint256 resInS, uint256 resOutS) = tokenA == sellPool.token0() ? (uint256(r0s), uint256(r1s)) : (uint256(r1s), uint256(r0s));
                uint256 amountBOut = borrowed.getV2AmountOut(resInS, resOutS);

                uint256 amount0OutS = tokenB == sellPool.token0() ? amountBOut : 0;
                uint256 amount1OutS = tokenB == sellPool.token0() ? 0 : amountBOut;
                sellPool.swap(amount0OutS, amount1OutS, address(this), "");
            } else {
                // poolSell is V3 - perform exact-input swap via swap() by sending tokenA to pool and calling swap with amountSpecified = int256(borrowed)
                IUniswapV3Pool sellPool = IUniswapV3Pool(poolSell);
                bool zeroForOneSell = (tokenA == sellPool.token0());
                // transfer borrowed A to poolSell if needed by the pool per V3 model? For V3 exact-input we usually call swap with positive amountSpecified and do not pre-transfer.
                // We'll call swap to do exact-input using amountSpecified = int256(borrowed)
                int256 amountSpecifiedSell = int256(borrowed);
                sellPool.swap(address(this), zeroForOneSell, amountSpecifiedSell, 0, "");
            }

            // 2) Now compute what pool0 expects (positive delta). It told us in amount0Delta/amount1Delta. For repay we should transfer the owed token(s) to msg.sender
            if (amount0Delta > 0) {
                uint256 owe0 = uint256(amount0Delta);
                address oweToken0 = token0;
                require(IERC20(oweToken0).balanceOf(address(this)) >= owe0, "V3: not enough token0 to repay");
                IERC20(oweToken0).safeTransfer(msg.sender, owe0);
            }
            if (amount1Delta > 0) {
                uint256 owe1 = uint256(amount1Delta);
                address oweToken1 = token1;
                require(IERC20(oweToken1).balanceOf(address(this)) >= owe1, "V3: not enough token1 to repay");
                IERC20(oweToken1).safeTransfer(msg.sender, owe1);
            }
        }

        // finalize
        _processProfit(arb.profitToken);
        emit ArbitrageExecuted(msg.sender, borrowed, IERC20(arb.profitToken).balanceOf(address(this)), arb.profitToken);
    }

    // ---------------------------
    // Uniswap V3 flash callback (from pool.flash)
    // signature: uniswapV3FlashCallback(uint256 fee0, uint256 fee1, bytes calldata data)
    // After pool.flash sends tokens, it calls recipient.uniswapV3FlashCallback(...)
    // ---------------------------
    function uniswapV3FlashCallback(uint256 fee0, uint256 fee1, bytes calldata data) external {
        (ArbitrageData memory arb, uint256 borrowedAmount) = abi.decode(data, (ArbitrageData, uint256));
        // ensure this callback is from the pool we asked
        require(msg.sender == arb.pools[0], "V3 flash: unexpected pool");

        // When using flash(), pool already sent borrowed tokens to us. We need to execute trade and repay borrowed + fee
        // borrowedAmount is the amount we requested; fee0/fee1 correspond to fee owed by tokens; determine which token owes fee
        IUniswapV3Pool pool = IUniswapV3Pool(arb.pools[0]);
        address token0 = pool.token0();
        address token1 = pool.token1();

        // execute trade
        _executeTrade(arb, borrowedAmount);

        // repay: determine which token(s) must be paid back (we requested only one side to be non-zero)
        // if we requested token0, then fee0 > 0 and we owe borrowedAmount + fee0 of token0
        // if we requested token1, then fee1 > 0 and we owe borrowedAmount + fee1 of token1
        if (fee0 > 0) {
            uint256 owe0 = borrowedAmount + fee0;
            require(IERC20(token0).balanceOf(address(this)) >= owe0, "V3 flash: insufficient repay token0");
            IERC20(token0).safeTransfer(msg.sender, owe0);
        }
        if (fee1 > 0) {
            uint256 owe1 = borrowedAmount + fee1;
            require(IERC20(token1).balanceOf(address(this)) >= owe1, "V3 flash: insufficient repay token1");
            IERC20(token1).safeTransfer(msg.sender, owe1);
        }

        _processProfit(arb.profitToken);
        emit ArbitrageExecuted(msg.sender, borrowedAmount, IERC20(arb.profitToken).balanceOf(address(this)), arb.profitToken);
    }

    // ---------------------------
    // Core execution dispatch (non-callback case - used by Aave/Balancer handler)
    // ---------------------------
    function _executeTrade(ArbitrageData memory params, uint256 borrowedAmount) internal {
        if (params.tradeType == TradeType.DirectV2) {
            if (params.execMode == ExecutionMode.RepayBorrowedToken) {
                _executeDirectV2(params, borrowedAmount);
            } else {
                _executeDirectV2RepayOther(params, borrowedAmount);
            }
        } else if (params.tradeType == TradeType.TriangularV2) {
            _executeTriangularV2(params, borrowedAmount);
        } else if (params.tradeType == TradeType.DirectV3) {
            if (params.execMode == ExecutionMode.RepayBorrowedToken) {
                _executeDirectV3(params, borrowedAmount);
            } else {
                _executeDirectV3RepayOther(params, borrowedAmount);
            }
        } else {
            revert("Unknown trade type");
        }
    }

    // ---------------------------
    // V2 execution where we borrow tokenA and repay in tokenA (classic)
    // ---------------------------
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

    // ---------------------------
    // V2 repay-with-other-token (borrow A from pool0, send to pool1 to get B, repay pool0 with B)
    // ---------------------------
    function _executeDirectV2RepayOther(ArbitrageData memory params, uint256 borrowed) internal {
        require(params.pools.length >= 2, "V2: need poolOut");
        address poolBorrow = params.pools[0];
        address poolSell = params.pools[1];
        address tokenA = params.tokens[0];
        address tokenB = params.tokens[1];

        // send borrowed A to sell pool
        IERC20(tokenA).safeTransfer(poolSell, borrowed);

        IUniswapV2Pair sellPool = IUniswapV2Pair(poolSell);
        (uint112 r0s, uint112 r1s,) = sellPool.getReserves();
        (uint256 resInS, uint256 resOutS) = tokenA == sellPool.token0() ? (uint256(r0s), uint256(r1s)) : (uint256(r1s), uint256(r0s));
        uint256 amountBOut = borrowed.getV2AmountOut(resInS, resOutS);

        uint256 amount0OutS = tokenB == sellPool.token0() ? amountBOut : 0;
        uint256 amount1OutS = tokenB == sellPool.token0() ? 0 : amountBOut;
        sellPool.swap(amount0OutS, amount1OutS, address(this), "");

        // compute required B to repay borrow pool for borrowed A
        IUniswapV2Pair borrowPool = IUniswapV2Pair(poolBorrow);
        (uint112 r0b, uint112 r1b,) = borrowPool.getReserves();
        (uint256 reserveA_b, uint256 reserveB_b) = tokenA == borrowPool.token0() ? (uint256(r0b), uint256(r1b)) : (uint256(r1b), uint256(r0b));

        require(reserveA_b > borrowed, "V2 borrow pool insufficient");

        uint256 bRequired = ArbitrageMath.getV2AmountIn(borrowed, reserveB_b, reserveA_b);

        uint256 haveB = IERC20(tokenB).balanceOf(address(this));
        require(haveB >= bRequired, "V2: insufficient B for repay");

        // pay required B to borrow pool (msg.sender is not borrowPool here; we must transfer directly)
        IERC20(tokenB).safeTransfer(poolBorrow, bRequired);

        // leftover B is profit
    }

    // ---------------------------
    // Triangular V2 (A->B->C->A)
    // ---------------------------
    function _executeTriangularV2(ArbitrageData memory params, uint256 borrowedAmount) internal {
        uint256 currentAmount = borrowedAmount;
        address currentToken = params.tokens[0];

        for (uint i = 0; i < params.pools.length; i++) {
            address nextToken = params.tokens[i+1];
            IUniswapV2Pair pool = IUniswapV2Pair(params.pools[i]);

            IERC20(currentToken).safeTransfer(address(pool), currentAmount);

            (uint112 r0, uint112 r1,) = pool.getReserves();
            (uint256 reserveIn, uint256 reserveOut) = currentToken == pool.token0() ? (uint256(r0), uint256(r1)) : (uint256(r1), uint256(r0));

            uint256 amountOutEst = currentAmount.getV2AmountOut(reserveIn, reserveOut);

            uint256 amount0Out = nextToken == pool.token0() ? amountOutEst : 0;
            uint256 amount1Out = nextToken == pool.token0() ? 0 : amountOutEst;

            pool.swap(amount0Out, amount1Out, address(this), "");

            currentToken = nextToken;
            currentAmount = IERC20(currentToken).balanceOf(address(this));
        }
    }

    // ---------------------------
    // V3 direct execution (repay borrowed token). For V3 we usually used swap() with positive amount (exact-in)
    // This function handles the typical path when we were granted borrowed token by flash or other mechanism,
    // we then swap on another V3/V2 pool and then repay the owed token(s) in callback.
    // ---------------------------
    function _executeDirectV3(ArbitrageData memory params, uint256 borrowedAmount) internal {
        // Default behavior: just execute exact-in swap on pool0->pool1 path using borrowed token as input (like previous implementation)
        address tokenA = params.tokens[0];
        address tokenB = params.tokens[1];

        // If pool0 expects an exact-in path, typically we already sent borrowed token to pool0; but here this path is used when control is outside callback (Aave)
        // So we do: transfer tokenA to pool0 and call swap on pool0 as exact input if pool0 is V3; then take result and swap on pool1 etc.
        address pool0 = params.pools[0];
        address pool1 = params.pools[1];

        // Transfer tokenA to pool0
        IERC20(tokenA).safeTransfer(pool0, borrowedAmount);

        IUniswapV3Pool p0 = IUniswapV3Pool(pool0);
        bool zeroForOne0 = (tokenA == p0.token0());
        int256 amountSpecified0 = int256(borrowedAmount);
        p0.swap(address(this), zeroForOne0, amountSpecified0, 0, "");

        uint256 amountTokenBReceived = IERC20(tokenB).balanceOf(address(this));
        require(amountTokenBReceived > 0, "V3: First swap failed");

        // Then swap tokenB on pool1 (could be V3 or V2). We assume pool1 is V3 for DirectV3 flow
        address poolB = params.pools[1];
        // If poolB is V3
        IUniswapV3Pool p1 = IUniswapV3Pool(poolB);
        bool zeroForOne1 = (tokenB == p1.token0());
        int256 amountSpecified1 = int256(amountTokenBReceived);
        p1.swap(address(this), zeroForOne1, amountSpecified1, 0, "");
    }

    // ---------------------------
    // V3 repay-with-other-token: borrow via exact-output on poolIn, then in callback you'll be required to send some input tokens (which we achieve by selling borrowed on poolOut).
    // This function helps perform sale on poolOut in the contexts where we already got borrowed tokens outside of callback (Aave path).
    // ---------------------------
    function _executeDirectV3RepayOther(ArbitrageData memory params, uint256 borrowedAmount) internal {
        // borrowedAmount is the amount we borrowed from poolIn (e.g., A). We need to sell A on poolOut to obtain B and pay poolIn in B.
        require(params.pools.length >= 2, "V3 repay-other needs poolOut");
        address poolOut = params.pools[1];
        address tokenA = params.tokens[0];
        address tokenB = params.tokens[1];

        // Determine poolOut type: we assume DirectV3 => poolOut is V3. For safety you could add flags to indicate pool types.
        IUniswapV3Pool pOut = IUniswapV3Pool(poolOut);
        bool zeroForOneOut = (tokenA == pOut.token0());
        int256 amountSpecifiedOut = int256(borrowedAmount);
        // Use exact input swap on poolOut
        pOut.swap(address(this), zeroForOneOut, amountSpecifiedOut, 0, "");
        // Now tokenB is present in contract; compute required B to repay poolIn externally if required and transfer.
        // Note: When using V3 swap exact-output to borrow from poolIn, the poolIn will expect input tokens (positive deltas) in callback and we should have done the sell inside the callback path to provide funds.
        // This helper is used when borrowed tokens are given outside callback (e.g., Aave), so after selling we might need to swap B->A back or otherwise handle repay — Aave requires repay in A (so this flow usually not used with Aave).
    }

    // helper used inside V3 swap callback for the repay-borrowed-token path
    function _executeDirectV3_swapFlow(ArbitrageData memory params, uint256 borrowedAmount) internal {
        // This function is invoked inside V3 swap callback where we have borrowed tokens available and can do the selling.
        // We'll send borrowed tokens to poolOut and call poolOut.swap to get the other token, etc.
        if (params.pools.length < 2) {
            // nothing to do
            return;
        }
        address tokenA = params.tokens[0];
        address tokenB = params.tokens[1];
        address poolOut = params.pools[1];

        // detect whether poolOut is V2 or V3 by probing code size? We'll assume based on tradeType
        if (params.tradeType == TradeType.DirectV2 || params.tradeType == TradeType.TriangularV2) {
            IUniswapV2Pair sellPool = IUniswapV2Pair(poolOut);
            IERC20(tokenA).safeTransfer(poolOut, borrowedAmount);

            (uint112 r0s, uint112 r1s,) = sellPool.getReserves();
            (uint256 resInS, uint256 resOutS) = tokenA == sellPool.token0() ? (uint256(r0s), uint256(r1s)) : (uint256(r1s), uint256(r0s));
            uint256 amountBOut = borrowedAmount.getV2AmountOut(resInS, resOutS);

            uint256 amount0OutS = tokenB == sellPool.token0() ? amountBOut : 0;
            uint256 amount1OutS = tokenB == sellPool.token0() ? 0 : amountBOut;
            sellPool.swap(amount0OutS, amount1OutS, address(this), "");
        } else {
            // poolOut is V3
            IUniswapV3Pool pOut = IUniswapV3Pool(poolOut);
            bool zeroForOneOut = (tokenA == pOut.token0());
            pOut.swap(address(this), zeroForOneOut, int256(borrowedAmount), 0, "");
        }
    }

    // ---------------------------
    // Profit & helpers
    // ---------------------------

    function _processProfit(address profitToken) internal {
        if (profitToken == address(0)) return;
        if (profitToken == WETH) {
            uint256 wethBalance = IERC20(WETH).balanceOf(address(this));
            if (wethBalance > 0) {
                IWETH(WETH).withdraw(wethBalance);
            }
        }
    }

    // Returns estimated profit denominated in borrowed token (conservative)
    function getProfitability(ArbitrageData calldata params, uint256 borrow) public view returns (uint256 profit) {
        // For DirectV2 repay-borrowed use _getDirectV2Profit
        if (params.tradeType == TradeType.DirectV2) {
            // If borrowed amount is provided, compute using reserves directly
            IUniswapV2Pair poolA = IUniswapV2Pair(params.pools[0]);
            IUniswapV2Pair poolB = IUniswapV2Pair(params.pools[1]);
            address tokenA = params.tokens[0];
            address tokenB = params.tokens[1];

            (uint112 rA0, uint112 rA1,) = poolA.getReserves();
            (uint256 resInA, uint256 resOutA) = tokenA == poolA.token0() ? (uint256(rA0), uint256(rA1)) : (uint256(rA1), uint256(rA0));
            uint256 amountBOut = borrow.getV2AmountOut(resInA, resOutA);

            (uint112 rB0, uint112 rB1,) = poolB.getReserves();
            (uint256 resInB, uint256 resOutB) = tokenB == poolB.token0() ? (uint256(rB0), uint256(rB1)) : (uint256(rB1), uint256(rB0));
            uint256 amountAOut = amountBOut.getV2AmountOut(resInB, resOutB);

            profit = amountAOut > borrow ? amountAOut - borrow : 0;
        } else if (params.tradeType == TradeType.DirectV3) {
            // Use quoter if available to estimate chained swaps
            if (UNISWAP_V3_QUOTER == address(0)) return 0;
            IUniswapV3Quoter quoter = IUniswapV3Quoter(UNISWAP_V3_QUOTER);
            address tokenA = params.tokens[0];
            address tokenB = params.tokens[1];
            uint24 fee0 = params.fees.length > 0 ? params.fees[0] : 3000;
            uint24 fee1 = params.fees.length > 1 ? params.fees[1] : 3000;

            uint256 amountOut1 = quoter.quoteExactInputSingle(tokenA, tokenB, fee0, borrow, 0);
            uint256 amountOut2 = quoter.quoteExactInputSingle(tokenB, tokenA, fee1, amountOut1, 0);
            profit = amountOut2 > borrow ? amountOut2 - borrow : 0;
        } else {
            profit = 0;
        }
    }

    // Internal wrapper uses params.amountIn==0 logic for V2
    function _getOptimalV2BorrowAmount(ArbitrageData memory params) internal view returns (uint256 amount) {
        // read reserves and call ArbitrageMath
        IUniswapV2Pair poolA = IUniswapV2Pair(params.pools[0]);
        IUniswapV2Pair poolB = IUniswapV2Pair(params.pools[1]);
        address tokenA = params.tokens[0];
        address tokenB = params.tokens[1];

        (uint112 rA0, uint112 rA1,) = poolA.getReserves();
        (uint112 rB0, uint112 rB1,) = poolB.getReserves();

        (uint256 rA, ) = tokenA == poolA.token0()
            ? (uint256(rA0), uint256(rA1))
            : (uint256(rA1), uint256(rA0));

        (uint256 rC, uint256 rD) = tokenB == poolB.token0()
            ? (uint256(rB0), uint256(rB1))
            : (uint256(rB1), uint256(rB0));

        amount = ArbitrageMath.calcOptimalV2Borrow(rA, rC, rD);
    }

    // Estimate V3 optimal borrow using quoter sampling (coarse). Use off-chain precompute for best results.
    function _estimateOptimalV3Borrow(ArbitrageData calldata params) internal view returns (uint256 best) {
        if (UNISWAP_V3_QUOTER == address(0)) return 0;
        IUniswapV3Quoter quoter = IUniswapV3Quoter(UNISWAP_V3_QUOTER);

        address tokenA = params.tokens[0];
        address tokenB = params.tokens[1];
        uint24 fee0 = params.fees.length > 0 ? params.fees[0] : 3000;
        uint24 fee1 = params.fees.length > 1 ? params.fees[1] : 3000;

        // sample geometric progression from 1e15 to 1e24 (units depend on token decimals)
        // limited iterations to keep gas reasonable (13 steps)
        uint256 startExp = 15;
        uint256 endExp = 24;
        uint256 bestProfit = 0;
        best = 0;
        for (uint256 e = startExp; e <= endExp; e++) {
            uint256 amount = 10 ** e;
            // try-catch quoter calls to avoid revert propagation (quoter view should not revert in normal cases)
            try quoter.quoteExactInputSingle(tokenA, tokenB, fee0, amount, 0) returns (uint256 out1) {
                try quoter.quoteExactInputSingle(tokenB, tokenA, fee1, out1, 0) returns (uint256 out2) {
                    if (out2 > amount) {
                        uint256 profit = out2 - amount;
                        if (profit > bestProfit) {
                            bestProfit = profit;
                            best = amount;
                        }
                    }
                } catch { /* ignore */ }
            } catch { /* ignore */ }
        }
    }

    // Owner rescue
    function emergencyWithdraw(address token, uint256 amount) external onlyOwner {
        if (token == address(0)) {
            uint256 bal = address(this).balance;
            if (bal > 0) payable(owner()).transfer(bal);
        } else {
            IERC20(token).safeTransfer(owner(), amount);
        }
    }

    receive() external payable {}
}
