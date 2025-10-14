"""
Enhanced Execution Decision Engine with Mempool Priority
Provides intelligent execution decisions based on multiple factors including
special priority handling for time-sensitive mempool opportunities.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import Dict, Any, Optional, Callable, List
from decimal import Decimal
from datetime import datetime, timezone
from enum import Enum

from .models.arbitrage_models import ArbitrageOpportunity, ExecutionResult

logger = logging.getLogger(__name__)


class ExecutionPriority(Enum):
    """Execution priority levels"""
    CRITICAL = 10    # Mempool opportunities - must execute immediately
    HIGH = 8         # High-profit opportunities
    MEDIUM = 5       # Standard opportunities
    LOW = 2          # Low-profit opportunities
    SKIP = 0         # Skip execution


@dataclass
class ExecutionDecision:
    """Comprehensive execution decision with all factors"""
    should_execute: bool
    priority: ExecutionPriority
    execution_mode: str  # "contract_executor", "router_level", "standard_strategy"
    resource_allocation: Dict[str, Any]
    risk_assessment: Dict[str, Any]
    timing_constraints: Dict[str, Any]
    reason: str  # Human-readable reason for decision
    
    # Mempool-specific fields
    is_mempool_opportunity: bool = False
    target_block_deadline: Optional[int] = None
    max_execution_delay_ms: Optional[int] = None


class ExecutionDecisionEngine:
    """
    Advanced execution decision engine with multi-factor analysis
    and special handling for time-sensitive mempool opportunities.
    """
    
    def __init__(self, config: Dict[str, Any] = None):
        self.config = config or {}
        
        # Execution thresholds
        self.min_profit_usd = Decimal(self.config.get("min_profit_usd", "10.0"))
        self.mempool_min_profit_usd = Decimal(self.config.get("mempool_min_profit_usd", "5.0"))
        self.high_profit_threshold = Decimal(self.config.get("high_profit_threshold", "100.0"))
        
        # Resource limits
        self.max_concurrent_executions = self.config.get("max_concurrent_executions", 3)
        self.max_mempool_executions = self.config.get("max_mempool_executions", 5)
        
        # Timing constraints
        self.mempool_max_delay_ms = self.config.get("mempool_max_delay_ms", 2000)  # 2 seconds
        self.standard_max_delay_ms = self.config.get("standard_max_delay_ms", 30000)  # 30 seconds
        
        # Current state
        self.active_executions: Dict[str, ArbitrageOpportunity] = {}
        self.mempool_executions: Dict[str, ArbitrageOpportunity] = {}
        
        logger.info("ExecutionDecisionEngine initialized with enhanced mempool priority")
    
    async def evaluate(self, opportunity: ArbitrageOpportunity) -> ExecutionDecision:
        """
        Evaluate opportunity and make intelligent execution decision
        with special priority for mempool opportunities.
        """
        try:
            # CRITICAL: Mempool opportunities get highest priority
            if opportunity.strategy_type == "mempool_backrun":
                return await self._evaluate_mempool_opportunity(opportunity)
            
            # Standard opportunity evaluation
            return await self._evaluate_standard_opportunity(opportunity)
            
        except Exception as e:
            logger.error(f"Error evaluating execution decision: {e}")
            return ExecutionDecision(
                should_execute=False,
                priority=ExecutionPriority.SKIP,
                execution_mode="standard_strategy",
                resource_allocation={},
                risk_assessment={"error": str(e)},
                timing_constraints={},
                reason=f"Evaluation error: {e}"
            )
    
    async def _evaluate_mempool_opportunity(self, opportunity: ArbitrageOpportunity) -> ExecutionDecision:
        """
        Special evaluation for mempool opportunities with CRITICAL priority.
        These must be executed immediately before target transaction is mined.
        """
        # MEMPOOL OPPORTUNITIES ARE ALWAYS CRITICAL PRIORITY
        priority = ExecutionPriority.CRITICAL
        
        # Lower profit threshold for mempool (time-sensitive)
        profit_check = opportunity.net_profit_usd >= self.mempool_min_profit_usd
        
        # Check if we have capacity for mempool executions
        capacity_check = len(self.mempool_executions) < self.max_mempool_executions
        
        # Determine execution mode (prefer contract executor for speed)
        execution_mode = self._select_mempool_execution_mode(opportunity)
        
        # Calculate timing constraints (very tight for mempool)
        timing_constraints = {
            "max_delay_ms": self.mempool_max_delay_ms,
            "deadline_type": "block_inclusion",
            "target_block": getattr(opportunity, 'target_block', None),
            "urgency": "critical"
        }
        
        # Resource allocation (prioritize mempool)
        resource_allocation = {
            "gas_multiplier": 1.5,  # Higher gas for faster inclusion
            "priority_queue": True,
            "execution_timeout": 5,  # 5 second timeout
            "retry_attempts": 1  # No retries for mempool (too time-sensitive)
        }
        
        # Risk assessment (accept higher risk for MEV)
        risk_assessment = {
            "profit_certainty": "medium",  # MEV profits can be uncertain
            "execution_risk": "high",  # Time pressure increases risk
            "acceptable_slippage": 0.05,  # 5% slippage acceptable for MEV
            "risk_tolerance": "high"
        }
        
        should_execute = profit_check and capacity_check
        reason = self._generate_mempool_decision_reason(
            profit_check, capacity_check, opportunity.net_profit_usd
        )
        
        return ExecutionDecision(
            should_execute=should_execute,
            priority=priority,
            execution_mode=execution_mode,
            resource_allocation=resource_allocation,
            risk_assessment=risk_assessment,
            timing_constraints=timing_constraints,
            reason=reason,
            is_mempool_opportunity=True,
            target_block_deadline=getattr(opportunity, 'target_block', None),
            max_execution_delay_ms=self.mempool_max_delay_ms
        )
    
    async def _evaluate_standard_opportunity(self, opportunity: ArbitrageOpportunity) -> ExecutionDecision:
        """Evaluate standard (non-mempool) opportunities with normal priority."""
        
        # Multi-factor analysis
        profit_score = await self._analyze_profit_potential(opportunity)
        risk_score = await self._analyze_risk_factors(opportunity)
        timing_score = await self._analyze_timing_factors(opportunity)
        resource_score = await self._analyze_resource_requirements(opportunity)
        
        # Weighted decision matrix
        total_score = (
            profit_score * 0.4 +
            risk_score * 0.2 +
            timing_score * 0.3 +
            resource_score * 0.1
        )
        
        # Determine priority based on total score
        if total_score >= 8.0:
            priority = ExecutionPriority.HIGH
        elif total_score >= 5.0:
            priority = ExecutionPriority.MEDIUM
        elif total_score >= 2.0:
            priority = ExecutionPriority.LOW
        else:
            priority = ExecutionPriority.SKIP
        
        # Basic profit check
        profit_check = opportunity.net_profit_usd >= self.min_profit_usd
        capacity_check = len(self.active_executions) < self.max_concurrent_executions
        
        should_execute = profit_check and capacity_check and priority != ExecutionPriority.SKIP
        
        return ExecutionDecision(
            should_execute=should_execute,
            priority=priority,
            execution_mode=self._select_execution_mode(opportunity),
            resource_allocation=self._calculate_resource_allocation(opportunity, total_score),
            risk_assessment={"score": risk_score, "factors": []},
            timing_constraints={"max_delay_ms": self.standard_max_delay_ms},
            reason=self._generate_decision_reason(profit_check, capacity_check, total_score),
            is_mempool_opportunity=False
        )
    
    def _select_mempool_execution_mode(self, opportunity: ArbitrageOpportunity) -> str:
        """Select optimal execution mode for mempool opportunities (prioritize speed)."""
        # For mempool, prioritize speed over capital efficiency
        if opportunity.net_profit_usd >= Decimal("50.0"):
            return "contract_executor"  # Fast smart contract execution
        else:
            return "router_level"  # Direct DEX router calls
    
    def _select_execution_mode(self, opportunity: ArbitrageOpportunity) -> str:
        """Select optimal execution mode for standard opportunities."""
        if opportunity.net_profit_usd >= Decimal("100.0"):
            return "contract_executor"
        elif opportunity.strategy_type in ["cross", "simple_arbitrage"]:
            return "router_level"
        else:
            return "standard_strategy"
    
    async def _analyze_profit_potential(self, opportunity: ArbitrageOpportunity) -> float:
        """Analyze profit potential (0-10 scale)."""
        profit_usd = float(opportunity.net_profit_usd)
        
        if profit_usd >= 500:
            return 10.0
        elif profit_usd >= 100:
            return 8.0
        elif profit_usd >= 50:
            return 6.0
        elif profit_usd >= 20:
            return 4.0
        elif profit_usd >= 10:
            return 2.0
        else:
            return 0.0
    
    async def _analyze_risk_factors(self, opportunity: ArbitrageOpportunity) -> float:
        """Analyze risk factors (0-10 scale, higher = lower risk)."""
        # Simple risk assessment based on strategy type and profit margin
        base_score = 5.0
        
        # Strategy-specific risk adjustments
        if opportunity.strategy_type == "cross":
            base_score += 2.0  # Cross-exchange is generally safer
        elif opportunity.strategy_type == "triangular":
            base_score += 1.0  # Triangular has moderate risk
        elif opportunity.strategy_type == "mempool_backrun":
            base_score -= 1.0  # MEV has higher execution risk
        
        # Profit margin risk adjustment
        profit_margin = float(opportunity.profit_percentage)
        if profit_margin > 5.0:
            base_score += 2.0  # High margin = lower risk
        elif profit_margin > 2.0:
            base_score += 1.0
        elif profit_margin < 0.5:
            base_score -= 2.0  # Low margin = higher risk
        
        return max(0.0, min(10.0, base_score))
    
    async def _analyze_timing_factors(self, opportunity: ArbitrageOpportunity) -> float:
        """Analyze timing factors (0-10 scale)."""
        # Check opportunity freshness
        now = datetime.now(timezone.utc)
        detected_at = opportunity.detected_at
        
        if hasattr(detected_at, 'tzinfo') and detected_at.tzinfo is None:
            detected_at = detected_at.replace(tzinfo=timezone.utc)
        
        age_seconds = (now - detected_at).total_seconds()
        
        if age_seconds < 5:
            return 10.0  # Very fresh
        elif age_seconds < 15:
            return 8.0   # Fresh
        elif age_seconds < 30:
            return 6.0   # Acceptable
        elif age_seconds < 60:
            return 4.0   # Getting stale
        else:
            return 2.0   # Stale
    
    async def _analyze_resource_requirements(self, opportunity: ArbitrageOpportunity) -> float:
        """Analyze resource requirements (0-10 scale, higher = fewer resources needed)."""
        # Simple resource analysis based on complexity
        if opportunity.strategy_type == "cross":
            return 8.0  # Simple cross-exchange
        elif opportunity.strategy_type == "triangular":
            return 6.0  # More complex triangular
        elif opportunity.strategy_type == "mempool_backrun":
            return 7.0  # MEV requires fast execution but is relatively simple
        else:
            return 5.0  # Unknown complexity
    
    def _calculate_resource_allocation(self, opportunity: ArbitrageOpportunity, score: float) -> Dict[str, Any]:
        """Calculate resource allocation based on opportunity score."""
        return {
            "gas_multiplier": 1.2 if score >= 7.0 else 1.0,
            "priority_queue": score >= 8.0,
            "execution_timeout": 30 if score >= 6.0 else 60,
            "retry_attempts": 3 if score >= 5.0 else 1
        }
    
    def _generate_mempool_decision_reason(self, profit_check: bool, capacity_check: bool, profit_usd: Decimal) -> str:
        """Generate human-readable reason for mempool decision."""
        if not profit_check:
            return f"Mempool opportunity profit ${profit_usd} below threshold ${self.mempool_min_profit_usd}"
        elif not capacity_check:
            return f"Mempool execution capacity exceeded ({len(self.mempool_executions)}/{self.max_mempool_executions})"
        else:
            return f"CRITICAL: Mempool opportunity ${profit_usd} approved for immediate execution"
    
    def _generate_decision_reason(self, profit_check: bool, capacity_check: bool, score: float) -> str:
        """Generate human-readable reason for standard decision."""
        if not profit_check:
            return f"Profit below minimum threshold"
        elif not capacity_check:
            return f"Execution capacity exceeded"
        elif score >= 8.0:
            return f"High-priority opportunity (score: {score:.1f})"
        elif score >= 5.0:
            return f"Medium-priority opportunity (score: {score:.1f})"
        elif score >= 2.0:
            return f"Low-priority opportunity (score: {score:.1f})"
        else:
            return f"Opportunity score too low (score: {score:.1f})"
    
    async def register_execution(self, opportunity: ArbitrageOpportunity, decision: ExecutionDecision):
        """Register an opportunity as being executed."""
        if decision.is_mempool_opportunity:
            self.mempool_executions[opportunity.opportunity_id] = opportunity
        else:
            self.active_executions[opportunity.opportunity_id] = opportunity
        
        logger.info(f"Registered execution: {opportunity.opportunity_id} "
                   f"(Priority: {decision.priority.name}, Mode: {decision.execution_mode})")
    
    async def unregister_execution(self, opportunity_id: str, was_mempool: bool = False):
        """Unregister an opportunity execution."""
        if was_mempool:
            self.mempool_executions.pop(opportunity_id, None)
        else:
            self.active_executions.pop(opportunity_id, None)
        
        logger.debug(f"Unregistered execution: {opportunity_id}")
    
    def get_execution_stats(self) -> Dict[str, Any]:
        """Get current execution statistics."""
        return {
            "active_executions": len(self.active_executions),
            "mempool_executions": len(self.mempool_executions),
            "total_executions": len(self.active_executions) + len(self.mempool_executions),
            "mempool_capacity_used": f"{len(self.mempool_executions)}/{self.max_mempool_executions}",
            "standard_capacity_used": f"{len(self.active_executions)}/{self.max_concurrent_executions}"
        }
