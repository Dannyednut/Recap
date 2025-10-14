"""
Real-Time Opportunity Streaming System
Provides WebSocket-like streaming of arbitrage opportunities with filtering and prioritization.
"""

import asyncio
import json
import logging
from typing import Dict, List, Set, Callable, Optional, Any
from datetime import datetime, timezone
from dataclasses import asdict
from enum import Enum

from .models.arbitrage_models import ArbitrageOpportunity
from .execution_decision import ExecutionPriority

logger = logging.getLogger(__name__)


class StreamFilter(Enum):
    """Stream filtering options"""
    ALL = "all"
    MEMPOOL_ONLY = "mempool_only"
    HIGH_PROFIT = "high_profit"
    CROSS_CHAIN = "cross_chain"
    EXECUTABLE_ONLY = "executable_only"


class OpportunityStream:
    """
    Real-time opportunity streaming with filtering and prioritization.
    Provides WebSocket-like interface for streaming arbitrage opportunities.
    """
    
    def __init__(self, stream_id: str, filters: Set[StreamFilter] = None, 
                 min_profit_usd: float = 0.0, chains: Set[str] = None):
        self.stream_id = stream_id
        self.filters = filters or {StreamFilter.ALL}
        self.min_profit_usd = min_profit_usd
        self.chains = chains or set()
        
        # Stream state
        self.is_active = False
        self.created_at = datetime.now(timezone.utc)
        self.last_activity = datetime.now(timezone.utc)
        
        # Streaming queue
        self.opportunity_queue = asyncio.Queue(maxsize=1000)
        
        # Statistics
        self.stats = {
            "opportunities_streamed": 0,
            "opportunities_filtered": 0,
            "total_profit_streamed": 0.0,
            "mempool_opportunities": 0,
            "cross_chain_opportunities": 0
        }
        
        logger.info(f"Created opportunity stream {stream_id} with filters: {[f.value for f in self.filters]}")
    
    async def add_opportunity(self, opportunity: ArbitrageOpportunity, priority: ExecutionPriority = None):
        """Add opportunity to stream if it passes filters."""
        try:
            # Apply filters
            if not self._passes_filters(opportunity, priority):
                self.stats["opportunities_filtered"] += 1
                return
            
            # Create stream message
            message = self._create_stream_message(opportunity, priority)
            
            # Add to queue (non-blocking)
            try:
                self.opportunity_queue.put_nowait(message)
                self.stats["opportunities_streamed"] += 1
                self.stats["total_profit_streamed"] += float(opportunity.net_profit_usd)
                
                # Update specific counters
                if opportunity.strategy_type == "mempool_backrun":
                    self.stats["mempool_opportunities"] += 1
                
                self.last_activity = datetime.now(timezone.utc)
                
            except asyncio.QueueFull:
                logger.warning(f"Stream {self.stream_id} queue full, dropping opportunity")
                
        except Exception as e:
            logger.error(f"Error adding opportunity to stream {self.stream_id}: {e}")
    
    def _passes_filters(self, opportunity: ArbitrageOpportunity, priority: ExecutionPriority = None) -> bool:
        """Check if opportunity passes stream filters."""
        
        # Profit filter
        if float(opportunity.net_profit_usd) < self.min_profit_usd:
            return False
        
        # Chain filter
        if self.chains and opportunity.chain not in self.chains:
            return False
        
        # Apply specific filters
        for filter_type in self.filters:
            if filter_type == StreamFilter.ALL:
                continue
            elif filter_type == StreamFilter.MEMPOOL_ONLY:
                if opportunity.strategy_type != "mempool_backrun":
                    return False
            elif filter_type == StreamFilter.HIGH_PROFIT:
                if float(opportunity.net_profit_usd) < 50.0:
                    return False
            elif filter_type == StreamFilter.CROSS_CHAIN:
                if not hasattr(opportunity, 'is_cross_chain') or not opportunity.is_cross_chain:
                    return False
            elif filter_type == StreamFilter.EXECUTABLE_ONLY:
                if priority and priority == ExecutionPriority.SKIP:
                    return False
        
        return True
    
    def _create_stream_message(self, opportunity: ArbitrageOpportunity, priority: ExecutionPriority = None) -> Dict[str, Any]:
        """Create formatted stream message."""
        return {
            "type": "opportunity",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "stream_id": self.stream_id,
            "opportunity": {
                "id": opportunity.opportunity_id,
                "strategy_type": opportunity.strategy_type,
                "chain": opportunity.chain,
                "profit_usd": float(opportunity.net_profit_usd),
                "profit_percentage": float(opportunity.profit_percentage),
                "detected_at": opportunity.detected_at.isoformat() if opportunity.detected_at else None,
                "buy_pair": {
                    "dex": opportunity.buy_pair.dex_name if opportunity.buy_pair else None,
                    "token0": opportunity.buy_pair.token0.symbol if opportunity.buy_pair and opportunity.buy_pair.token0 else None,
                    "token1": opportunity.buy_pair.token1.symbol if opportunity.buy_pair and opportunity.buy_pair.token1 else None
                } if opportunity.buy_pair else None,
                "tokens_path": [token.symbol for token in opportunity.tokens_path] if opportunity.tokens_path else [],
                "gas_cost_usd": float(opportunity.gas_cost_usd) if opportunity.gas_cost_usd else 0.0
            },
            "execution": {
                "priority": priority.name if priority else "UNKNOWN",
                "should_execute": priority != ExecutionPriority.SKIP if priority else None
            }
        }
    
    async def get_next_message(self, timeout: float = 30.0) -> Optional[Dict[str, Any]]:
        """Get next message from stream with timeout."""
        try:
            message = await asyncio.wait_for(self.opportunity_queue.get(), timeout=timeout)
            return message
        except asyncio.TimeoutError:
            return None
    
    def get_stats(self) -> Dict[str, Any]:
        """Get stream statistics."""
        uptime = (datetime.now(timezone.utc) - self.created_at).total_seconds()
        return {
            **self.stats,
            "stream_id": self.stream_id,
            "is_active": self.is_active,
            "uptime_seconds": uptime,
            "queue_size": self.opportunity_queue.qsize(),
            "filters": [f.value for f in self.filters],
            "min_profit_usd": self.min_profit_usd,
            "chains": list(self.chains),
            "last_activity": self.last_activity.isoformat()
        }


class OpportunityStreamManager:
    """
    Manages multiple opportunity streams with different filters and priorities.
    Provides centralized streaming coordination for the ArbitrageManager.
    """
    
    def __init__(self):
        self.streams: Dict[str, OpportunityStream] = {}
        self.global_stats = {
            "total_streams": 0,
            "active_streams": 0,
            "total_opportunities_processed": 0,
            "created_at": datetime.now(timezone.utc)
        }
        
        logger.info("OpportunityStreamManager initialized")
    
    def create_stream(self, stream_id: str, filters: Set[StreamFilter] = None,
                     min_profit_usd: float = 0.0, chains: Set[str] = None) -> OpportunityStream:
        """Create a new opportunity stream."""
        if stream_id in self.streams:
            raise ValueError(f"Stream {stream_id} already exists")
        
        stream = OpportunityStream(stream_id, filters, min_profit_usd, chains)
        self.streams[stream_id] = stream
        stream.is_active = True
        
        self.global_stats["total_streams"] += 1
        self.global_stats["active_streams"] += 1
        
        logger.info(f"Created stream {stream_id}")
        return stream
    
    def get_stream(self, stream_id: str) -> Optional[OpportunityStream]:
        """Get existing stream by ID."""
        return self.streams.get(stream_id)
    
    def remove_stream(self, stream_id: str) -> bool:
        """Remove stream by ID."""
        if stream_id in self.streams:
            self.streams[stream_id].is_active = False
            del self.streams[stream_id]
            self.global_stats["active_streams"] -= 1
            logger.info(f"Removed stream {stream_id}")
            return True
        return False
    
    async def broadcast_opportunity(self, opportunity: ArbitrageOpportunity, priority: ExecutionPriority = None):
        """Broadcast opportunity to all active streams."""
        self.global_stats["total_opportunities_processed"] += 1
        
        # Broadcast to all active streams
        broadcast_tasks = []
        for stream in self.streams.values():
            if stream.is_active:
                task = asyncio.create_task(stream.add_opportunity(opportunity, priority))
                broadcast_tasks.append(task)
        
        # Wait for all broadcasts to complete
        if broadcast_tasks:
            await asyncio.gather(*broadcast_tasks, return_exceptions=True)
    
    def get_global_stats(self) -> Dict[str, Any]:
        """Get global streaming statistics."""
        active_streams = sum(1 for s in self.streams.values() if s.is_active)
        return {
            **self.global_stats,
            "active_streams": active_streams,
            "stream_details": {
                stream_id: stream.get_stats() 
                for stream_id, stream in self.streams.items() 
                if stream.is_active
            }
        }
    
    async def cleanup_inactive_streams(self, max_age_hours: float = 24.0):
        """Clean up inactive streams older than specified age."""
        current_time = datetime.now(timezone.utc)
        max_age_seconds = max_age_hours * 3600
        
        inactive_streams = []
        for stream_id, stream in self.streams.items():
            age_seconds = (current_time - stream.last_activity).total_seconds()
            if not stream.is_active or age_seconds > max_age_seconds:
                inactive_streams.append(stream_id)
        
        for stream_id in inactive_streams:
            self.remove_stream(stream_id)
        
        if inactive_streams:
            logger.info(f"Cleaned up {len(inactive_streams)} inactive streams")
    
    def create_default_streams(self) -> Dict[str, OpportunityStream]:
        """Create default streams for common use cases."""
        default_streams = {}
        
        # All opportunities stream
        default_streams["all"] = self.create_stream(
            "all", 
            {StreamFilter.ALL}
        )
        
        # High profit opportunities
        default_streams["high_profit"] = self.create_stream(
            "high_profit",
            {StreamFilter.HIGH_PROFIT},
            min_profit_usd=50.0
        )
        
        # Mempool opportunities only
        default_streams["mempool"] = self.create_stream(
            "mempool",
            {StreamFilter.MEMPOOL_ONLY}
        )
        
        # Executable opportunities only
        default_streams["executable"] = self.create_stream(
            "executable",
            {StreamFilter.EXECUTABLE_ONLY},
            min_profit_usd=10.0
        )
        
        logger.info(f"Created {len(default_streams)} default streams")
        return default_streams
