import asyncio
import logging
from typing import List, Dict, Any, Optional, Tuple
from decimal import Decimal
from dataclasses import dataclass
from datetime import datetime, timedelta
import json

# Shared imports
import sys
import os
sys.path.append(os.path.join(os.path.dirname(__file__), '..', 'shared'))
from models.arbitrage_models import ArbitrageOpportunity, CrossChainOpportunity

logger = logging.getLogger(__name__)

@dataclass
class OpportunityMetrics:
    total_opportunities: int
    profitable_opportunities: int
    average_profit_usd: Decimal
    max_profit_usd: Decimal
    average_execution_time: float
    success_rate: float

class OpportunityAggregator:
    """Advanced aggregator for arbitrage opportunities with MEV integration and cross-chain coordination"""
    
    def __init__(self):
        self.opportunity_history: List[ArbitrageOpportunity] = []
        self.cross_chain_opportunities: List[CrossChainOpportunity] = []
        self.mev_opportunities: List[ArbitrageOpportunity] = []
        self.profitability_cache: Dict[str, Decimal] = {}
        self.flash_loan_enhanced_opportunities: List[ArbitrageOpportunity] = []
        
        # Enhanced configuration for sophisticated operations
        self.config = {
            "min_profit_threshold_usd": 25.0,  # Lower threshold for MEV opportunities
            "max_gas_cost_percentage": 40.0,  # Higher tolerance for flash loan opportunities
            "min_liquidity_usd": 5000.0,  # Lower for faster chains like Polygon
            "max_price_impact": 3.0,  # Higher tolerance for MEV extraction
            "opportunity_ttl": 30,  # Shorter TTL for MEV opportunities
            "history_retention": 7200,  # 2 hours for better analysis
            "mev_profit_multiplier": 1.5,  # MEV opportunities get priority
            "flash_loan_profit_threshold": 100.0,  # Higher threshold for flash loan execution
            "cross_chain_min_profit": 200.0  # Cross-chain arbitrage minimum
        }
        
        # Metrics tracking
        self.metrics: OpportunityMetrics = OpportunityMetrics(
            total_opportunities=0,
            profitable_opportunities=0,
            average_profit_usd=Decimal("0"),
            max_profit_usd=Decimal("0"),
            average_execution_time=0.0,
            success_rate=0.0
        )
        
        # MEV and flash loan tracking
        self.mev_callback_registered = False
        self.flash_loan_services: Dict[str, Any] = {}
        
    async def initialize(self):
        """Initialize the opportunity aggregator with MEV integration"""
        logger.info("Initializing advanced opportunity aggregator with MEV support...")
        # Initialize MEV opportunity tracking
        self.mev_opportunities = []
        self.flash_loan_enhanced_opportunities = []
        logger.info("Opportunity aggregator initialized with MEV and flash loan support")
        
    async def process_opportunities(self, opportunities: List[ArbitrageOpportunity]) -> List[ArbitrageOpportunity]:
        """Process and filter opportunities with MEV enhancement and flash loan integration"""
        try:
            logger.debug(f"Processing {len(opportunities)} opportunities...")
            
            # Filter by basic profitability
            profitable_opportunities = await self._filter_profitable_opportunities(opportunities)
            
            # Enhance with flash loan potential
            enhanced_opportunities = await self._enhance_with_flash_loans(profitable_opportunities)
            
            # Detect and prioritize MEV opportunities
            mev_prioritized = await self._prioritize_mev_opportunities(enhanced_opportunities)
            
            # Cross-chain opportunity detection
            cross_chain_ops = await self._detect_cross_chain_opportunities(mev_prioritized)
            
            # Final ranking and selection
            final_opportunities = await self._rank_and_select_opportunities(
                mev_prioritized + cross_chain_ops
            )
            
            # Update metrics
            await self._update_metrics(opportunities, final_opportunities)
            
            # Apply sophisticated optimization
            optimized_opportunities = await self.optimize_opportunity_selection(final_opportunities)
            
            logger.info(f"Processed {len(opportunities)} → {len(optimized_opportunities)} opportunities (sophisticated)")
            return optimized_opportunities
            
        except Exception as e:
            logger.error(f"Error processing opportunities: {e}")
            return []
            
    async def _filter_profitable_opportunities(self, opportunities: List[ArbitrageOpportunity]) -> List[ArbitrageOpportunity]:
        """Filter opportunities by profitability with dynamic thresholds"""
        profitable = []
        
        for opportunity in opportunities:
            try:
                # Dynamic profit threshold based on chain
                min_profit = self.config["min_profit_threshold_usd"]
                if opportunity.chain == "polygon":
                    min_profit *= 0.5  # Lower threshold for Polygon due to low gas costs
                elif opportunity.chain == "ethereum":
                    min_profit *= 2.0  # Higher threshold for Ethereum due to high gas costs
                
                # Check profitability
                if (opportunity.profit_usd >= min_profit and 
                    opportunity.gas_cost_usd <= opportunity.profit_usd * (self.config["max_gas_cost_percentage"] / 100) and
                    opportunity.total_liquidity_usd >= self.config["min_liquidity_usd"] and
                    opportunity.price_impact <= self.config["max_price_impact"]):
                    
                    profitable.append(opportunity)
                    
            except Exception as e:
                logger.debug(f"Error filtering opportunity {opportunity.id}: {e}")
                
        return profitable
        
    async def _enhance_with_flash_loans(self, opportunities: List[ArbitrageOpportunity]) -> List[ArbitrageOpportunity]:
        """Enhance opportunities with flash loan potential analysis"""
        enhanced = []
        
        for opportunity in opportunities:
            try:
                # Check if opportunity qualifies for flash loan enhancement
                if opportunity.profit_usd >= self.config["flash_loan_profit_threshold"]:
                    # Mark as flash loan candidate
                    opportunity.execution_mode = "flash_loan_preferred"
                    opportunity.estimated_profit_with_flash_loan = opportunity.profit_usd * Decimal("1.3")  # 30% boost
                    self.flash_loan_enhanced_opportunities.append(opportunity)
                    logger.debug(f"Enhanced opportunity {opportunity.id} with flash loan potential")
                
                enhanced.append(opportunity)
                
            except Exception as e:
                logger.debug(f"Error enhancing opportunity {opportunity.id}: {e}")
                enhanced.append(opportunity)
                
        return enhanced
        
    async def _prioritize_mev_opportunities(self, opportunities: List[ArbitrageOpportunity]) -> List[ArbitrageOpportunity]:
        """Prioritize MEV opportunities with higher profit potential"""
        mev_prioritized = []
        
        for opportunity in opportunities:
            try:
                # Check if this is a MEV opportunity
                if (hasattr(opportunity, 'type') and 
                    opportunity.type.startswith('mev_') or
                    opportunity.type in ['backrun', 'sandwich_protection', 'frontrun_protection']):
                    
                    # Boost MEV opportunity priority
                    opportunity.priority_score = float(opportunity.profit_usd) * self.config["mev_profit_multiplier"]
                    opportunity.execution_mode = "mev_priority"
                    self.mev_opportunities.append(opportunity)
                    logger.debug(f"Prioritized MEV opportunity {opportunity.id} with score {opportunity.priority_score}")
                else:
                    # Standard opportunity priority
                    opportunity.priority_score = float(opportunity.profit_usd)
                
                mev_prioritized.append(opportunity)
                
            except Exception as e:
                logger.debug(f"Error prioritizing opportunity {opportunity.id}: {e}")
                opportunity.priority_score = float(opportunity.profit_usd) if hasattr(opportunity, 'profit_usd') else 0.0
                mev_prioritized.append(opportunity)
                
        return mev_prioritized
        
    async def _detect_cross_chain_opportunities(self, opportunities: List[ArbitrageOpportunity]) -> List[ArbitrageOpportunity]:
        """Detect cross-chain arbitrage opportunities"""
        cross_chain_ops = []
        
        # Group opportunities by token pair
        token_pairs = {}
        for opportunity in opportunities:
            pair_key = f"{opportunity.token_a}_{opportunity.token_b}"
            if pair_key not in token_pairs:
                token_pairs[pair_key] = []
            token_pairs[pair_key].append(opportunity)
        
        # Look for cross-chain arbitrage
        for pair_key, pair_opportunities in token_pairs.items():
            if len(pair_opportunities) >= 2:
                # Check for price differences across chains
                chains = list(set(op.chain for op in pair_opportunities))
                if len(chains) >= 2:
                    # Calculate potential cross-chain profit
                    max_price_op = max(pair_opportunities, key=lambda x: x.price_a)
                    min_price_op = min(pair_opportunities, key=lambda x: x.price_a)
                    
                    price_diff = max_price_op.price_a - min_price_op.price_a
                    potential_profit = price_diff * min_price_op.amount_in
                    
                    if potential_profit >= self.config["cross_chain_min_profit"]:
                        # Create cross-chain opportunity
                        cross_chain_op = ArbitrageOpportunity(
                            id=f"cross_chain_{pair_key}_{int(datetime.now().timestamp())}",
                            type="cross_chain",
                            chain="multi_chain",
                            token_a=max_price_op.token_a,
                            token_b=max_price_op.token_b,
                            exchange_a=min_price_op.exchange_a,
                            exchange_b=max_price_op.exchange_a,
                            price_a=min_price_op.price_a,
                            price_b=max_price_op.price_a,
                            price_difference=price_diff,
                            profit_usd=potential_profit,
                            gas_cost_usd=Decimal("50"),  # Estimated cross-chain gas cost
                            amount_in=min_price_op.amount_in,
                            amount_out=min_price_op.amount_in + potential_profit,
                            total_liquidity_usd=min(max_price_op.total_liquidity_usd, min_price_op.total_liquidity_usd),
                            price_impact=max(max_price_op.price_impact, min_price_op.price_impact),
                            timestamp=datetime.now(),
                            priority_score=float(potential_profit) * 2.0  # Higher priority for cross-chain
                        )
                        cross_chain_ops.append(cross_chain_op)
                        logger.info(f"Detected cross-chain opportunity: {cross_chain_op.id} with ${potential_profit} profit")
        
        return cross_chain_ops
        
    async def _rank_and_select_opportunities(self, opportunities: List[ArbitrageOpportunity]) -> List[ArbitrageOpportunity]:
        """Rank and select the best opportunities for execution"""
        try:
            # Sort by priority score (highest first)
            ranked_opportunities = sorted(
                opportunities, 
                key=lambda x: getattr(x, 'priority_score', float(x.profit_usd)), 
                reverse=True
            )
            
            # Select top opportunities (limit to prevent overload)
            max_opportunities = 20  # Configurable limit
            selected = ranked_opportunities[:max_opportunities]
            
            logger.debug(f"Ranked and selected {len(selected)} top opportunities")
            return selected
            
        except Exception as e:
            logger.error(f"Error ranking opportunities: {e}")
            return opportunities[:10]  # Fallback to first 10
            
    async def _update_metrics(self, original_opportunities: List[ArbitrageOpportunity], final_opportunities: List[ArbitrageOpportunity]):
        """Update aggregator metrics"""
        try:
            self.metrics.total_opportunities = len(original_opportunities)
            self.metrics.profitable_opportunities = len(final_opportunities)
            
            if final_opportunities:
                profits = [float(op.profit_usd) for op in final_opportunities]
                self.metrics.average_profit_usd = Decimal(str(sum(profits) / len(profits)))
                self.metrics.max_profit_usd = Decimal(str(max(profits)))
            
            logger.debug(f"Updated metrics: {self.metrics.total_opportunities} total, {self.metrics.profitable_opportunities} profitable")
            
        except Exception as e:
            logger.error(f"Error updating metrics: {e}")
            
    async def register_mev_callback(self, chain: str, callback):
        """Register MEV opportunity callback from mempool monitors"""
        try:
            if not self.mev_callback_registered:
                # This would be called by the orchestrator to register MEV callbacks
                logger.info(f"Registered MEV callback for {chain}")
                self.mev_callback_registered = True
        except Exception as e:
            logger.error(f"Error registering MEV callback: {e}")
            
    async def get_metrics(self) -> OpportunityMetrics:
        """Get current aggregator metrics"""
        return self.metrics
    
    async def _validate_opportunity(self, opportunity: ArbitrageOpportunity) -> bool:
        """Validate if opportunity meets criteria"""
        try:
            # Check minimum profit threshold
            if opportunity.profit_usd < Decimal(str(self.config["min_profit_threshold_usd"])):
                return False
            
            # Check gas cost ratio
            if opportunity.gas_cost_usd > 0:
                gas_percentage = (opportunity.gas_cost_usd / opportunity.profit_usd) * 100
                if gas_percentage > self.config["max_gas_cost_percentage"]:
                    return False
            
            # Check liquidity requirements
            if opportunity.total_liquidity_usd < Decimal(str(self.config["min_liquidity_usd"])):
                return False
            
            # Check price impact
            if opportunity.price_impact > self.config["max_price_impact"]:
                return False
            
            # Check opportunity freshness
            if hasattr(opportunity, 'timestamp'):
                age_seconds = (datetime.now() - opportunity.timestamp).total_seconds()
                if age_seconds > self.config["opportunity_ttl"]:
                    return False
            
            return True
            
        except Exception as e:
            logger.error(f"Error validating opportunity: {e}")
            return False
    
    async def _enhance_opportunity(
        self, 
        opportunity: ArbitrageOpportunity
    ) -> Optional[ArbitrageOpportunity]:
        """Enhance opportunity with additional data"""
        try:
            # Calculate risk score
            risk_score = await self._calculate_risk_score(opportunity)
            opportunity.risk_score = risk_score
            
            # Calculate execution priority
            priority = await self._calculate_priority(opportunity)
            opportunity.priority = priority
            
            # Add profitability confidence
            confidence = await self._calculate_confidence(opportunity)
            opportunity.confidence = confidence
            
            return opportunity
            
        except Exception as e:
            logger.error(f"Error enhancing opportunity: {e}")
            return opportunity
    
    async def _calculate_risk_score(self, opportunity: ArbitrageOpportunity) -> float:
        """Calculate risk score for opportunity (0-100, lower is better)"""
        risk_factors = []
        
        # Gas cost risk
        if opportunity.gas_cost_usd > 0:
            gas_ratio = float(opportunity.gas_cost_usd / opportunity.profit_usd)
            risk_factors.append(gas_ratio * 30)  # Weight: 30
        
        # Price impact risk
        risk_factors.append(opportunity.price_impact * 10)  # Weight: 10
        
        # Liquidity risk
        if opportunity.total_liquidity_usd > 0:
            liquidity_score = min(50000, float(opportunity.total_liquidity_usd)) / 50000
            risk_factors.append((1 - liquidity_score) * 20)  # Weight: 20
        
        # Chain congestion risk (placeholder)
        chain_risk = 10  # Would be calculated based on network conditions
        risk_factors.append(chain_risk)
        
        return min(100, sum(risk_factors))
    
    async def _calculate_priority(self, opportunity: ArbitrageOpportunity) -> int:
        """Calculate execution priority (1-10, higher is better)"""
        # Base priority on profit
        profit_score = min(10, float(opportunity.profit_usd) / 100)
        
        # Adjust for risk
        risk_adjustment = (100 - opportunity.risk_score) / 100
        
        # Adjust for confidence
        confidence_adjustment = opportunity.confidence / 100
        
        priority = profit_score * risk_adjustment * confidence_adjustment
        return max(1, min(10, int(priority * 10)))
    
    async def _calculate_confidence(self, opportunity: ArbitrageOpportunity) -> float:
        """Calculate confidence in opportunity (0-100)"""
        confidence_factors = []
        
        # Historical success rate for similar opportunities
        historical_success = await self._get_historical_success_rate(opportunity)
        confidence_factors.append(historical_success * 0.4)
        
        # Liquidity depth confidence
        liquidity_confidence = min(100, float(opportunity.total_liquidity_usd) / 100000 * 100)
        confidence_factors.append(liquidity_confidence * 0.3)
        
        # Gas price stability
        gas_confidence = 80  # Would be calculated based on gas price volatility
        confidence_factors.append(gas_confidence * 0.2)
        
        # Market conditions
        market_confidence = 75  # Would be calculated based on market volatility
        confidence_factors.append(market_confidence * 0.1)
        
        return sum(confidence_factors)
    
    async def _get_historical_success_rate(self, opportunity: ArbitrageOpportunity) -> float:
        """Get historical success rate for similar opportunities"""
        # This would analyze historical data
        # For now, return a reasonable default
        return 85.0
    
    async def _update_profitability_cache(
        self, 
        opportunities: List[ArbitrageOpportunity]
    ) -> None:
        """Update profitability cache for fast lookups"""
        for opportunity in opportunities:
            cache_key = f"{opportunity.chain}_{opportunity.type}_{opportunity.token_a}_{opportunity.token_b}"
            self.profitability_cache[cache_key] = opportunity.profit_usd
    
    async def _cleanup_expired_opportunities(self) -> None:
        """Clean up expired opportunities from history"""
        while True:
            try:
                cutoff_time = datetime.now() - timedelta(seconds=self.config["history_retention"])
                
                # Clean up history
                self.opportunity_history = [
                    op for op in self.opportunity_history
                    if hasattr(op, 'timestamp') and op.timestamp > cutoff_time
                ]
                
                # Clean up cache
                expired_keys = []
                for key in self.profitability_cache.keys():
                    # Simple expiration logic - would be enhanced with timestamps
                    if len(self.profitability_cache) > 1000:  # Max cache size
                        expired_keys.append(key)
                
                for key in expired_keys[:100]:  # Remove oldest 100 entries
                    del self.profitability_cache[key]
                
                await asyncio.sleep(300)  # Clean up every 5 minutes
                
            except Exception as e:
                logger.error(f"Error in cleanup task: {e}")
                await asyncio.sleep(300)
    
    async def _cross_chain_analyzer(self) -> None:
        """Analyze cross-chain arbitrage opportunities"""
        while True:
            try:
                # Look for arbitrage opportunities across different chains
                # This would compare prices between Ethereum, BSC, Polygon, etc.
                
                # Group opportunities by token pair
                token_pairs = {}
                for opportunity in self.opportunity_history[-100:]:  # Recent opportunities
                    pair_key = f"{opportunity.token_a}_{opportunity.token_b}"
                    if pair_key not in token_pairs:
                        token_pairs[pair_key] = []
                    token_pairs[pair_key].append(opportunity)
                
                # Find cross-chain opportunities
                for pair_key, opportunities in token_pairs.items():
                    if len(opportunities) > 1:
                        # Check for price differences across chains
                        chain_prices = {}
                        for op in opportunities:
                            if op.chain not in chain_prices:
                                chain_prices[op.chain] = []
                            chain_prices[op.chain].append(op.price_difference)
                        
                        # If we have multiple chains for the same pair
                        if len(chain_prices) > 1:
                            await self._create_cross_chain_opportunity(pair_key, chain_prices)
                
                await asyncio.sleep(60)  # Analyze every minute
                
            except Exception as e:
                logger.error(f"Error in cross-chain analyzer: {e}")
                await asyncio.sleep(60)
    
    async def _create_cross_chain_opportunity(
        self, 
        pair_key: str, 
        chain_prices: Dict[str, List[Decimal]]
    ) -> None:
        """Create cross-chain arbitrage opportunity"""
        try:
            # Find the chains with highest and lowest prices
            avg_prices = {
                chain: sum(prices) / len(prices) 
                for chain, prices in chain_prices.items()
            }
            
            min_chain = min(avg_prices, key=avg_prices.get)
            max_chain = max(avg_prices, key=avg_prices.get)
            
            price_diff = avg_prices[max_chain] - avg_prices[min_chain]
            
            # If price difference is significant
            if price_diff > Decimal("0.01"):  # 1% difference
                cross_chain_op = CrossChainOpportunity(
                    id=f"cross_{pair_key}_{datetime.now().timestamp()}",
                    buy_chain=min_chain,
                    sell_chain=max_chain,
                    token_pair=pair_key,
                    price_difference=price_diff,
                    estimated_profit=price_diff * Decimal("1000"),  # Assuming $1000 trade
                    confidence=75.0,
                    timestamp=datetime.now()
                )
                
                self.cross_chain_opportunities.append(cross_chain_op)
                logger.info(f"Found cross-chain opportunity: {cross_chain_op.id}")
        
        except Exception as e:
            logger.error(f"Error creating cross-chain opportunity: {e}")
    
    async def _metrics_updater(self) -> None:
        """Update aggregator metrics"""
        while True:
            try:
                if self.opportunity_history:
                    profitable_ops = [
                        op for op in self.opportunity_history 
                        if op.profit_usd > 0
                    ]
                    
                    self.metrics.total_opportunities = len(self.opportunity_history)
                    self.metrics.profitable_opportunities = len(profitable_ops)
                    
                    if profitable_ops:
                        profits = [float(op.profit_usd) for op in profitable_ops]
                        self.metrics.average_profit_usd = Decimal(str(sum(profits) / len(profits)))
                        self.metrics.max_profit_usd = Decimal(str(max(profits)))
                    
                    self.metrics.success_rate = (
                        len(profitable_ops) / len(self.opportunity_history) * 100
                        if self.opportunity_history else 0
                    )
                
                await asyncio.sleep(30)  # Update every 30 seconds
                
            except Exception as e:
                logger.error(f"Error updating metrics: {e}")
                await asyncio.sleep(30)
    
    async def get_metrics(self) -> OpportunityMetrics:
        """Get current aggregator metrics"""
        return self.metrics
    
    async def get_cross_chain_opportunities(self) -> List[CrossChainOpportunity]:
        """Get current cross-chain opportunities"""
        return self.cross_chain_opportunities.copy()
    
    async def get_opportunity_history(
        self, 
        limit: int = 100, 
        chain: Optional[str] = None
    ) -> List[ArbitrageOpportunity]:
        """Get recent opportunity history"""
        history = self.opportunity_history[-limit:] if limit else self.opportunity_history
        
        if chain:
            history = [op for op in history if op.chain == chain]
        
        return history
    
    # ===== ENHANCED SOPHISTICATED OPPORTUNITY MANAGEMENT =====
    
    async def analyze_opportunity_patterns(self) -> Dict[str, Any]:
        """Analyze patterns in opportunity data for optimization"""
        try:
            analysis = {
                'chain_performance': {},
                'strategy_effectiveness': {},
                'time_patterns': {},
                'profit_distribution': {},
                'recommendations': []
            }
            
            if not self.opportunity_history:
                return analysis
            
            # Chain performance analysis
            chain_stats = {}
            for op in self.opportunity_history:
                if op.chain not in chain_stats:
                    chain_stats[op.chain] = {'count': 0, 'total_profit': Decimal('0'), 'avg_execution_time': 0.0}
                
                chain_stats[op.chain]['count'] += 1
                chain_stats[op.chain]['total_profit'] += op.profit_usd
                if hasattr(op, 'execution_time'):
                    chain_stats[op.chain]['avg_execution_time'] += op.execution_time
            
            for chain, stats in chain_stats.items():
                analysis['chain_performance'][chain] = {
                    'opportunity_count': stats['count'],
                    'total_profit': float(stats['total_profit']),
                    'average_profit': float(stats['total_profit'] / stats['count']) if stats['count'] > 0 else 0,
                    'average_execution_time': stats['avg_execution_time'] / stats['count'] if stats['count'] > 0 else 0
                }
            
            # Strategy effectiveness analysis
            strategy_stats = {}
            for op in self.opportunity_history:
                strategy = getattr(op, 'type', 'unknown')
                if strategy not in strategy_stats:
                    strategy_stats[strategy] = {'count': 0, 'total_profit': Decimal('0'), 'success_count': 0}
                
                strategy_stats[strategy]['count'] += 1
                strategy_stats[strategy]['total_profit'] += op.profit_usd
                if getattr(op, 'success', True):  # Assume success if not specified
                    strategy_stats[strategy]['success_count'] += 1
            
            for strategy, stats in strategy_stats.items():
                analysis['strategy_effectiveness'][strategy] = {
                    'opportunity_count': stats['count'],
                    'total_profit': float(stats['total_profit']),
                    'success_rate': (stats['success_count'] / stats['count'] * 100) if stats['count'] > 0 else 0,
                    'average_profit': float(stats['total_profit'] / stats['count']) if stats['count'] > 0 else 0
                }
            
            # Generate recommendations
            best_chain = max(analysis['chain_performance'].items(), key=lambda x: x[1]['average_profit'])[0] if analysis['chain_performance'] else None
            best_strategy = max(analysis['strategy_effectiveness'].items(), key=lambda x: x[1]['average_profit'])[0] if analysis['strategy_effectiveness'] else None
            
            if best_chain:
                analysis['recommendations'].append(f"Focus on {best_chain} chain for highest average profit")
            if best_strategy:
                analysis['recommendations'].append(f"Prioritize {best_strategy} strategy for best returns")
            
            return analysis
            
        except Exception as e:
            logger.error(f"Error analyzing opportunity patterns: {e}")
            return {'error': str(e)}
    
    async def optimize_opportunity_selection(self, opportunities: List[ArbitrageOpportunity]) -> List[ArbitrageOpportunity]:
        """Optimize opportunity selection based on historical patterns and current market conditions"""
        try:
            if not opportunities:
                return []
            
            # Enhanced scoring system
            scored_opportunities = []
            
            for op in opportunities:
                score = await self._calculate_sophisticated_score(op)
                op.sophisticated_score = score
                scored_opportunities.append(op)
            
            # Sort by sophisticated score
            scored_opportunities.sort(key=lambda x: x.sophisticated_score, reverse=True)
            
            # Apply diversification strategy
            diversified = await self._apply_diversification_strategy(scored_opportunities)
            
            # Final selection with risk management
            final_selection = await self._apply_risk_management(diversified)
            
            logger.info(f"Optimized selection: {len(opportunities)} → {len(final_selection)} opportunities")
            return final_selection
            
        except Exception as e:
            logger.error(f"Error optimizing opportunity selection: {e}")
            return opportunities[:10]  # Fallback
    
    async def _calculate_sophisticated_score(self, opportunity: ArbitrageOpportunity) -> float:
        """Calculate sophisticated scoring for opportunity selection"""
        try:
            base_score = float(opportunity.profit_usd)
            
            # Historical performance multiplier
            chain_multiplier = await self._get_chain_performance_multiplier(opportunity.chain)
            strategy_multiplier = await self._get_strategy_performance_multiplier(getattr(opportunity, 'type', 'cross'))
            
            # Market condition adjustments
            liquidity_score = min(2.0, float(opportunity.total_liquidity_usd) / 50000)  # Cap at 2x
            gas_efficiency = max(0.1, 1.0 - (float(opportunity.gas_cost_usd) / float(opportunity.profit_usd)))
            
            # Time sensitivity (MEV opportunities get higher scores)
            time_sensitivity = 1.0
            if hasattr(opportunity, 'type') and opportunity.type in ['mempool_backrun', 'mev']:
                time_sensitivity = 2.0
            
            # Flash loan enhancement potential
            flash_loan_potential = 1.0
            if opportunity.profit_usd >= Decimal('100'):
                flash_loan_potential = 1.3
            
            sophisticated_score = (
                base_score * 
                chain_multiplier * 
                strategy_multiplier * 
                liquidity_score * 
                gas_efficiency * 
                time_sensitivity * 
                flash_loan_potential
            )
            
            return sophisticated_score
            
        except Exception as e:
            logger.error(f"Error calculating sophisticated score: {e}")
            return float(opportunity.profit_usd)
    
    async def _get_chain_performance_multiplier(self, chain: str) -> float:
        """Get performance multiplier based on historical chain performance"""
        try:
            chain_history = [op for op in self.opportunity_history if op.chain == chain]
            if not chain_history:
                return 1.0
            
            success_rate = len([op for op in chain_history if getattr(op, 'success', True)]) / len(chain_history)
            avg_profit = sum(float(op.profit_usd) for op in chain_history) / len(chain_history)
            
            # Higher multiplier for chains with better performance
            performance_multiplier = (success_rate * 0.7) + (min(avg_profit / 100, 1.0) * 0.3)
            return max(0.5, min(1.5, performance_multiplier))
            
        except Exception as e:
            logger.error(f"Error calculating chain performance multiplier: {e}")
            return 1.0
    
    async def _get_strategy_performance_multiplier(self, strategy: str) -> float:
        """Get performance multiplier based on historical strategy performance"""
        try:
            strategy_history = [op for op in self.opportunity_history if getattr(op, 'type', 'cross') == strategy]
            if not strategy_history:
                return 1.0
            
            success_rate = len([op for op in strategy_history if getattr(op, 'success', True)]) / len(strategy_history)
            avg_profit = sum(float(op.profit_usd) for op in strategy_history) / len(strategy_history)
            
            # Strategy-specific adjustments
            strategy_bonus = 1.0
            if strategy in ['mempool_backrun', 'mev']:
                strategy_bonus = 1.2  # MEV strategies get bonus
            elif strategy == 'triangular':
                strategy_bonus = 1.1  # Triangular arbitrage slight bonus
            
            performance_multiplier = (success_rate * 0.8) + (min(avg_profit / 100, 1.0) * 0.2)
            return max(0.5, min(1.5, performance_multiplier * strategy_bonus))
            
        except Exception as e:
            logger.error(f"Error calculating strategy performance multiplier: {e}")
            return 1.0
    
    async def _apply_diversification_strategy(self, opportunities: List[ArbitrageOpportunity]) -> List[ArbitrageOpportunity]:
        """Apply diversification strategy to reduce risk concentration"""
        try:
            diversified = []
            chain_counts = {}
            strategy_counts = {}
            
            # Limits for diversification
            max_per_chain = 5
            max_per_strategy = 7
            
            for op in opportunities:
                chain = op.chain
                strategy = getattr(op, 'type', 'cross')
                
                chain_count = chain_counts.get(chain, 0)
                strategy_count = strategy_counts.get(strategy, 0)
                
                # Apply diversification limits
                if chain_count < max_per_chain and strategy_count < max_per_strategy:
                    diversified.append(op)
                    chain_counts[chain] = chain_count + 1
                    strategy_counts[strategy] = strategy_count + 1
                
                # Stop when we have enough diversified opportunities
                if len(diversified) >= 20:
                    break
            
            return diversified
            
        except Exception as e:
            logger.error(f"Error applying diversification strategy: {e}")
            return opportunities[:15]
    
    async def _apply_risk_management(self, opportunities: List[ArbitrageOpportunity]) -> List[ArbitrageOpportunity]:
        """Apply final risk management filters"""
        try:
            risk_managed = []
            total_exposure = Decimal('0')
            max_total_exposure = Decimal('10000')  # $10k max total exposure
            
            for op in opportunities:
                # Calculate position size based on profit and risk
                position_size = op.profit_usd * Decimal('10')  # Assume 10x position size
                
                # Risk checks
                if (total_exposure + position_size <= max_total_exposure and
                    op.profit_usd >= Decimal('5') and  # Minimum profit
                    getattr(op, 'risk_score', 50) <= 80):  # Maximum risk score
                    
                    risk_managed.append(op)
                    total_exposure += position_size
            
            return risk_managed
            
        except Exception as e:
            logger.error(f"Error applying risk management: {e}")
            return opportunities[:10]
    
    async def get_sophisticated_metrics(self) -> Dict[str, Any]:
        """Get sophisticated metrics and analytics"""
        try:
            patterns = await self.analyze_opportunity_patterns()
            
            sophisticated_metrics = {
                'basic_metrics': {
                    'total_opportunities': self.metrics.total_opportunities,
                    'profitable_opportunities': self.metrics.profitable_opportunities,
                    'average_profit_usd': float(self.metrics.average_profit_usd),
                    'max_profit_usd': float(self.metrics.max_profit_usd),
                    'success_rate': self.metrics.success_rate
                },
                'advanced_analytics': patterns,
                'mev_opportunities': {
                    'count': len(self.mev_opportunities),
                    'total_profit': sum(float(op.profit_usd) for op in self.mev_opportunities),
                    'average_profit': sum(float(op.profit_usd) for op in self.mev_opportunities) / len(self.mev_opportunities) if self.mev_opportunities else 0
                },
                'flash_loan_opportunities': {
                    'count': len(self.flash_loan_enhanced_opportunities),
                    'total_profit': sum(float(op.profit_usd) for op in self.flash_loan_enhanced_opportunities),
                    'average_profit': sum(float(op.profit_usd) for op in self.flash_loan_enhanced_opportunities) / len(self.flash_loan_enhanced_opportunities) if self.flash_loan_enhanced_opportunities else 0
                },
                'cross_chain_opportunities': {
                    'count': len(self.cross_chain_opportunities),
                    'active_pairs': len(set(op.token_pair for op in self.cross_chain_opportunities))
                },
                'configuration': self.config
            }
            
            return sophisticated_metrics
            
        except Exception as e:
            logger.error(f"Error getting sophisticated metrics: {e}")
            return {'error': str(e)}