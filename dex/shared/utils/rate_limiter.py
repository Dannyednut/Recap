"""
Rate limiting utilities for RPC calls to prevent 429 errors
"""
import asyncio
import time
import logging
from functools import wraps
from typing import Dict, Any

logger = logging.getLogger(__name__)

class RateLimiter:
    """Rate limiter for async functions to prevent API rate limit errors"""
    
    def __init__(self, max_concurrent: int = 5, min_interval: float = 0.1):
        """
        Initialize rate limiter
        
        Args:
            max_concurrent: Maximum number of concurrent requests
            min_interval: Minimum time interval between requests (seconds)
        """
        self.semaphore = asyncio.Semaphore(max_concurrent)
        self.min_interval = min_interval
        self.last_request_time = 0
        self._lock = asyncio.Lock()
    
    async def __call__(self, coro):
        """Execute a coroutine with rate limiting"""
        async with self.semaphore:
            async with self._lock:
                # Ensure minimum time between requests
                current_time = time.time()
                time_since_last = current_time - self.last_request_time
                if time_since_last < self.min_interval:
                    await asyncio.sleep(self.min_interval - time_since_last)
                
                self.last_request_time = time.time()
            
            return await coro

# Pre-configured rate limiters for different use cases
DEFAULT_RATE_LIMITER = RateLimiter(max_concurrent=5, min_interval=0.01)  # Even more conservative
CONSERVATIVE_RATE_LIMITER = RateLimiter(max_concurrent=1, min_interval=1.0)
AGGRESSIVE_RATE_LIMITER = RateLimiter(max_concurrent=3, min_interval=0.2)  # Reduced further

def rate_limited(limiter: RateLimiter = None):
    """
    Decorator to apply rate limiting to async functions
    
        limiter: RateLimiter instance to use (defaults to DEFAULT_RATE_LIMITER)
    """
    if limiter is None:
        limiter = DEFAULT_RATE_LIMITER
    
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            try:
                return await limiter(func(*args, **kwargs))
            except Exception as e:
                # Handle rate limit errors gracefully
                if "429" in str(e) or "Too Many Requests" in str(e):
                    logger.warning(f"Rate limited in {func.__name__}: {e}")
                    # Optional: implement exponential backoff
                    await asyncio.sleep(0.5)
                    try:
                        return await limiter(func(*args, **kwargs))
                    except Exception as retry_error:
                        logger.warning(f"Rate limit retry failed in {func.__name__}: {retry_error}")
                        raise retry_error
                else:
                    raise e
        return wrapper
    return decorator

def conservative_rate_limited(func):
    """Decorator for conservative rate limiting (fewer concurrent, longer intervals)"""
    return rate_limited(CONSERVATIVE_RATE_LIMITER)(func)

def aggressive_rate_limited(func):
    """Decorator for aggressive rate limiting (more concurrent, shorter intervals)"""
    return rate_limited(AGGRESSIVE_RATE_LIMITER)(func)

class BatchProcessor:
    """Utility for processing tasks in batches with rate limiting"""
    
    def __init__(self, batch_size: int = 10, batch_delay: float = 0.2):
        """
        Initialize batch processor
        
        Args:
            batch_size: Number of tasks to process in each batch
            batch_delay: Delay between batches (seconds)
        """
        self.batch_size = batch_size
        self.batch_delay = batch_delay
    
    async def process_batches(self, tasks, return_exceptions: bool = True):
        """
        Process a list of tasks in batches
        
        Args:
            tasks: List of coroutines to execute
            return_exceptions: Whether to return exceptions instead of raising them
            
        Returns:
            List of results from all tasks
        """
        if not tasks:
            return []
            
        results = []
        
        for i in range(0, len(tasks), self.batch_size):
            batch = tasks[i:i + self.batch_size]
            if not batch:  # Skip empty batches
                continue
                
            logger.info(f"Processing batch {i//self.batch_size + 1}/{(len(tasks)-1)//self.batch_size + 1} with {len(batch)} tasks")
            
            batch_results = await asyncio.gather(*batch, return_exceptions=return_exceptions)
            results.extend(batch_results)
            
            if i + self.batch_size < len(tasks):
                await asyncio.sleep(self.batch_delay)
        
        return results

# Pre-configured batch processors
DEFAULT_BATCH_PROCESSOR = BatchProcessor(batch_size=5, batch_delay=0.01)  # Even more conservative
CONSERVATIVE_BATCH_PROCESSOR = BatchProcessor(batch_size=2, batch_delay=2.0)
AGGRESSIVE_BATCH_PROCESSOR = BatchProcessor(batch_size=5, batch_delay=0.5)  # Reduced further
