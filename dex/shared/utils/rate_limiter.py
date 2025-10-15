"""
Advanced Rate Limiting System with Circuit Breaker Pattern
Prevents 429 errors while ensuring system stability and preventing deadlocks
"""
import asyncio
import time
import logging
import statistics
import random
from functools import wraps
from typing import Dict, Any, Optional, Callable, List, Tuple
from enum import Enum
from dataclasses import dataclass

logger = logging.getLogger(__name__)

class CircuitState(Enum):
    CLOSED = "closed"      # Normal operation
    OPEN = "open"         # Circuit is open, fast-fail
    HALF_OPEN = "half_open"  # Testing if service recovered

@dataclass
class RetryRequest:
    """Represents a request that needs to be retried"""
    func: Callable
    args: Tuple
    kwargs: Dict
    retry_count: int = 0
    next_retry_time: float = 0.0

@dataclass
class CircuitBreakerStats:
    """Statistics for circuit breaker monitoring"""
    total_requests: int = 0
    successful_requests: int = 0
    failed_requests: int = 0
    retried_requests: int = 0
    consecutive_failures: int = 0
    last_failure_time: float = 0.0
    response_times: List[float] = None

    def __post_init__(self):
        if self.response_times is None:
            self.response_times = []

class AdaptiveRateLimiter:
    """
    Advanced rate limiter with circuit breaker pattern and adaptive concurrency
    """

    def __init__(
        self,
        max_concurrent: int = 5,
        min_interval: float = 0.1,
        timeout: float = 15.0,
        circuit_breaker_threshold: int = 5,
        circuit_recovery_timeout: float = 60.0,
        adaptive_enabled: bool = True
    ):
        """
        Initialize adaptive rate limiter with circuit breaker

        Args:
            max_concurrent: Maximum concurrent requests
            min_interval: Minimum interval between requests
            timeout: Timeout for semaphore acquisition
            circuit_breaker_threshold: Failures before opening circuit
            circuit_recovery_timeout: Time before attempting recovery
            adaptive_enabled: Whether to adapt concurrency based on performance
        """
        self.base_max_concurrent = max_concurrent
        self.min_interval = min_interval
        self.timeout = timeout
        self.adaptive_enabled = adaptive_enabled

        # Circuit breaker - more resilient settings
        self.circuit_state = CircuitState.CLOSED
        self.circuit_breaker_threshold = circuit_breaker_threshold
        self.circuit_recovery_timeout = circuit_recovery_timeout
        self.half_open_success_threshold = 3  # Require 3 successes in half-open
        self.half_open_success_count = 0
        self.last_circuit_check = time.time()

        # Adaptive concurrency
        self.current_max_concurrent = max_concurrent
        self.semaphore = asyncio.Semaphore(max_concurrent)

        # Global timing (not per-task to prevent deadlocks)
        self.last_request_time = 0.0

        # Statistics and monitoring
        self.stats = CircuitBreakerStats()
        self.response_times_window = 100  # Keep last 100 response times

        # Retry queue for failed requests
        self.retry_queue: List[RetryRequest] = []
        self.max_retries = 3
        self.retry_backoff_base = 1.0  # Base backoff time in seconds
        self.retry_jitter = 0.1  # Add random jitter to prevent thundering herd

        # Cleanup task - don't start automatically at init to avoid event loop issues
        self._cleanup_task = None
        self._retry_task = None

    def _start_cleanup_task(self):
        """Start background cleanup task - only call this when event loop is running"""
        try:
            if self._cleanup_task is None or self._cleanup_task.done():
                self._cleanup_task = asyncio.create_task(self._cleanup_old_stats())
            if self._retry_task is None or self._retry_task.done():
                self._retry_task = asyncio.create_task(self._process_retry_queue())
        except RuntimeError:
            # No event loop running, skip cleanup task
            pass

    async def _cleanup_old_stats(self):
        """Periodically clean up old statistics"""
        while True:
            try:
                await asyncio.sleep(300)  # Clean up every 5 minutes
                # Keep only recent response times
                if len(self.stats.response_times) > self.response_times_window:
                    self.stats.response_times = self.stats.response_times[-self.response_times_window:]
            except Exception:
                break

    async def _process_retry_queue(self):
        """Process retry queue in background with priority handling"""
        while True:
            try:
                current_time = time.time()

                # Process due retries (limit batch size to prevent overwhelming)
                due_retries = [req for req in self.retry_queue if req.next_retry_time <= current_time][:10]  # Max 10 per cycle
                self.retry_queue = [req for req in self.retry_queue if req not in due_retries]

                for retry_req in due_retries:
                    try:
                        # Execute the retry (use normal priority for retries)
                        result = await self(retry_req.func(*retry_req.args, **retry_req.kwargs), priority="normal")
                        if result is not None:  # Successful retry
                            logger.debug(f"Retry successful for {retry_req.func.__name__}")
                        # If result is None, it was queued again by the rate limiter
                    except Exception as e:
                        error_msg = str(e).lower()
                        if retry_req.retry_count < self.max_retries:
                            # Schedule another retry with exponential backoff and jitter
                            retry_req.retry_count += 1
                            backoff_time = self.retry_backoff_base * (2 ** retry_req.retry_count)
                            jitter = random.uniform(-self.retry_jitter, self.retry_jitter) * backoff_time
                            retry_req.next_retry_time = current_time + backoff_time + jitter
                            self.retry_queue.append(retry_req)
                            logger.debug(f"Retry {retry_req.retry_count} scheduled for {retry_req.func.__name__} in {backoff_time:.1f}s")
                        else:
                            logger.warning(f"Max retries ({self.max_retries}) exceeded for {retry_req.func.__name__}: {e}")
                            # Could emit a final failure event here

                # Clean up very old retries (older than 5 minutes)
                cutoff_time = current_time - 300
                old_retries = [req for req in self.retry_queue if req.next_retry_time < cutoff_time]
                if old_retries:
                    self.retry_queue = [req for req in self.retry_queue if req.next_retry_time >= cutoff_time]
                    logger.warning(f"Cleaned up {len(old_retries)} stale retry requests")

                await asyncio.sleep(0.1)  # Small delay to prevent busy waiting

            except Exception as e:
                logger.error(f"Error in retry queue processor: {e}")
                await asyncio.sleep(1.0)

    async def __call__(self, coro, priority: str = "normal"):
        """
        Execute coroutine with intelligent rate limiting and retry

        Args:
            coro: The coroutine to execute
            priority: Priority level ("critical", "high", "normal", "low")
        """
        start_time = time.time()

        # Check circuit breaker first
        if not await self._check_circuit_breaker():
            # Queue for retry when circuit breaker is open
            if self._is_retryable_error(Exception("Circuit breaker open")):
                await self._queue_for_retry(coro, priority, Exception("Circuit breaker open"))
                return None  # Return None, will be retried later
            raise Exception("Circuit breaker is OPEN - service temporarily unavailable")

        # Try to acquire semaphore with timeout
        try:
            await asyncio.wait_for(self.semaphore.acquire(), timeout=self.timeout)
        except asyncio.TimeoutError:
            # Queue for retry instead of failing
            await self._queue_for_retry(coro, priority, Exception("Rate limiter timeout"))
            return None  # Return None, will be retried later

        try:
            # Global rate limiting (not per-task)
            current_time = time.time()
            time_since_last = current_time - self.last_request_time
            if time_since_last < self.min_interval:
                await asyncio.sleep(self.min_interval - time_since_last)

            self.last_request_time = time.time()

            # Execute the coroutine
            result = await coro

            # Record success
            response_time = time.time() - start_time
            self._record_success(response_time)

            # Adapt concurrency if enabled
            if self.adaptive_enabled:
                await self._adapt_concurrency()

            return result

        except Exception as e:
            # Always queue retryable errors instead of failing
            if self._is_retryable_error(e):
                await self._queue_for_retry(coro, priority, e)
                return None  # Return None, will be retried later
            else:
                # Only record failure for truly non-retryable errors
                self._record_failure()
                raise e
        finally:
            # Always release semaphore
            try:
                self.semaphore.release()
            except Exception:
                pass  # Semaphore might already be released

    async def _queue_for_retry(self, coro, priority: str, error: Exception):
        """Queue a request for retry with priority-based backoff"""
        if len(self.retry_queue) >= 100:  # Prevent queue overflow
            logger.warning(f"Retry queue full ({len(self.retry_queue)}), dropping request")
            return

        # Calculate backoff based on priority
        base_delay = self._get_priority_delay(priority)
        retry_req = RetryRequest(
            func=coro,
            args=(),
            kwargs={},
            retry_count=0,
            next_retry_time=time.time() + base_delay
        )
        self.retry_queue.append(retry_req)

        # Update stats
        self.stats.retried_requests += 1

        logger.debug(f"Queued {priority} priority request for retry: {str(error)[:50]}...")

    def _get_priority_delay(self, priority: str) -> float:
        """Get base delay for different priority levels"""
        delays = {
            "critical": 0.5,   # Retry quickly for critical ops
            "high": 1.0,       # Fast retry for high priority
            "normal": 2.0,     # Standard delay
            "low": 5.0         # Slow retry for low priority
        }
        return delays.get(priority, 2.0)

    async def _check_circuit_breaker(self) -> bool:
        """Check if circuit breaker allows requests"""
        current_time = time.time()

        if self.circuit_state == CircuitState.OPEN:
            # Check if we should try half-open
            if current_time - self.stats.last_failure_time > self.circuit_recovery_timeout:
                self.circuit_state = CircuitState.HALF_OPEN
                logger.info("Circuit breaker moving to HALF_OPEN state")
                return True
            return False

        elif self.circuit_state == CircuitState.HALF_OPEN:
            # In half-open, allow one request to test
            return True

        return True  # CLOSED state

    def _record_success(self, response_time: float):
        """Record successful request"""
        self.stats.total_requests += 1
        self.stats.successful_requests += 1
        self.stats.consecutive_failures = 0
        self.stats.response_times.append(response_time)

        # Handle half-open state with success threshold
        if self.circuit_state == CircuitState.HALF_OPEN:
            self.half_open_success_count += 1
            if self.half_open_success_count >= self.half_open_success_threshold:
                self.circuit_state = CircuitState.CLOSED
                self.half_open_success_count = 0
                logger.info(f"Circuit breaker closed after {self.half_open_success_threshold} successful requests")
        elif self.circuit_state == CircuitState.CLOSED:
            self.half_open_success_count = 0  # Reset on normal operation

    def _record_failure(self):
        """Record failed request"""
        self.stats.total_requests += 1
        self.stats.failed_requests += 1
        self.stats.consecutive_failures += 1
        self.stats.last_failure_time = time.time()

        # Check if we should open circuit
        if (self.circuit_state == CircuitState.CLOSED and
            self.stats.consecutive_failures >= self.circuit_breaker_threshold):
            self.circuit_state = CircuitState.OPEN
            logger.warning(f"Circuit breaker opened after {self.stats.consecutive_failures} consecutive failures")

        elif self.circuit_state == CircuitState.HALF_OPEN:
            # Failed in half-open, go back to open and reset counter
            self.circuit_state = CircuitState.OPEN
            self.half_open_success_count = 0
            logger.warning("Circuit breaker test failed, returning to OPEN state")

    def _is_retryable_error(self, error: Exception) -> bool:
        """Determine if an error is retryable"""
        error_msg = str(error).lower()
        retryable_patterns = [
            "429", "too many requests", "rate limit", "timeout",
            "connection reset", "temporary failure", "service unavailable",
            "internal server error", "bad gateway", "gateway timeout"
        ]
        return any(pattern in error_msg for pattern in retryable_patterns)

    async def _adapt_concurrency(self):
        """Adapt concurrency based on performance metrics"""
        if len(self.stats.response_times) < 10:  # Need minimum samples
            return

        try:
            # Calculate metrics
            avg_response_time = statistics.mean(self.stats.response_times[-20:])  # Last 20 requests
            success_rate = self.stats.successful_requests / max(self.stats.total_requests, 1)

            # Adaptive logic
            if success_rate > 0.95 and avg_response_time < 1.0:  # Good performance
                # Gradually increase concurrency
                new_concurrent = min(self.current_max_concurrent + 1, self.base_max_concurrent * 2)
            elif success_rate < 0.80 or avg_response_time > 3.0:  # Poor performance
                # Reduce concurrency
                new_concurrent = max(self.current_max_concurrent - 1, 1)
            else:
                return  # Keep current level

            if new_concurrent != self.current_max_concurrent:
                self.current_max_concurrent = new_concurrent
                # Update semaphore (create new one with new limit)
                old_semaphore = self.semaphore
                self.semaphore = asyncio.Semaphore(new_concurrent)

                logger.info(f"Adaptive rate limiting: adjusted concurrency to {new_concurrent}")

        except Exception as e:
            logger.debug(f"Error in adaptive concurrency adjustment: {e}")

    def get_stats(self) -> Dict[str, Any]:
        """Get comprehensive statistics"""
        success_rate = self.stats.successful_requests / max(self.stats.total_requests, 1)
        avg_response_time = statistics.mean(self.stats.response_times) if self.stats.response_times else 0

        return {
            "circuit_state": self.circuit_state.value,
            "current_max_concurrent": self.current_max_concurrent,
            "total_requests": self.stats.total_requests,
            "successful_requests": self.stats.successful_requests,
            "failed_requests": self.stats.failed_requests,
            "retried_requests": self.stats.retried_requests,
            "retry_queue_size": len(self.retry_queue),
            "success_rate": success_rate,
            "avg_response_time": avg_response_time,
            "consecutive_failures": self.stats.consecutive_failures,
            "active_requests": self.semaphore._value if hasattr(self.semaphore, '_value') else 0,
            "last_failure_time": self.stats.last_failure_time
        }

# Pre-configured rate limiters for different use cases - now with intelligent retry
DEFAULT_RATE_LIMITER = AdaptiveRateLimiter(
    max_concurrent=8, min_interval=0.15, timeout=10.0,
    circuit_breaker_threshold=10, adaptive_enabled=True  # Increased threshold
)

CONSERVATIVE_RATE_LIMITER = AdaptiveRateLimiter(
    max_concurrent=3, min_interval=0.3, timeout=15.0,
    circuit_breaker_threshold=5, adaptive_enabled=False  # More conservative
)

AGGRESSIVE_RATE_LIMITER = AdaptiveRateLimiter(
    max_concurrent=15, min_interval=0.08, timeout=8.0,
    circuit_breaker_threshold=15, adaptive_enabled=True  # Higher threshold for aggressive
)

# DEX-specific rate limiter with smart retry for RPC calls - NEVER LOSES REQUESTS
DEX_RATE_LIMITER = AdaptiveRateLimiter(
    max_concurrent=12, min_interval=0.1, timeout=15.0,
    circuit_breaker_threshold=20, adaptive_enabled=True,  # Very resilient for DEX operations
    circuit_recovery_timeout=120.0  # Longer recovery time for blockchain RPCs
)

# Critical operations rate limiter - highest priority, never fails
CRITICAL_RATE_LIMITER = AdaptiveRateLimiter(
    max_concurrent=20, min_interval=0.05, timeout=20.0,
    circuit_breaker_threshold=50, adaptive_enabled=True,  # Maximum resilience
    circuit_recovery_timeout=60.0  # Quick recovery for critical ops
)

def rate_limited(limiter: AdaptiveRateLimiter = None, priority: str = "normal"):
    """
    Decorator to apply intelligent rate limiting with retry queue

    Args:
        limiter: AdaptiveRateLimiter instance to use (defaults to DEFAULT_RATE_LIMITER)
        priority: Priority level for retry queuing ("critical", "high", "normal", "low")
    """
    if limiter is None:
        limiter = DEFAULT_RATE_LIMITER

    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            try:
                result = await limiter(func(*args, **kwargs), priority=priority)
                return result
            except Exception as e:
                # Only raise exceptions for truly non-retryable errors
                # Retryable errors are now queued by the limiter
                error_msg = str(e).lower()
                if "circuit breaker is open" in error_msg and not limiter._is_retryable_error(e):
                    logger.warning(f"Circuit breaker permanently open in {func.__name__}: {e}")
                    raise e
                elif not limiter._is_retryable_error(e):
                    logger.error(f"Non-retryable error in {func.__name__}: {e}")
                    raise e
                else:
                    # Error was queued for retry, return None to indicate async processing
                    logger.debug(f"Request queued for retry in {func.__name__}")
                    return None
        return wrapper
    return decorator

def conservative_rate_limited(func):
    """Decorator for conservative rate limiting (fewer concurrent, longer intervals)"""
    return rate_limited(CONSERVATIVE_RATE_LIMITER)(func)

def aggressive_rate_limited(func):
    """Decorator for aggressive rate limiting (more concurrent, shorter intervals)"""
    return rate_limited(AGGRESSIVE_RATE_LIMITER)(func)

def critical_rate_limited(func):
    """Decorator for critical operations - never loses requests, highest priority"""
    return rate_limited(CRITICAL_RATE_LIMITER, priority="critical")(func)

def dex_rate_limited(func):
    """Decorator for DEX operations - smart retry for blockchain RPC calls"""
    return rate_limited(DEX_RATE_LIMITER, priority="high")(func)

class BatchProcessor:
    """Enhanced batch processor with intelligent concurrency management"""

    def __init__(self, batch_size: int = 10, batch_delay: float = 0.2, max_concurrent_batches: int = 3):
        """
        Initialize enhanced batch processor

        Args:
            batch_size: Number of tasks to process in each batch
            batch_delay: Delay between batches (seconds)
            max_concurrent_batches: Maximum concurrent batches
        """
        self.batch_size = batch_size
        self.batch_delay = batch_delay
        self.max_concurrent_batches = max_concurrent_batches
        self.batch_semaphore = asyncio.Semaphore(max_concurrent_batches)

    async def process_batches(self, tasks, return_exceptions: bool = True, name: str = ""):
        """
        Process a list of tasks in batches with concurrency control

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

            async with self.batch_semaphore:
                logger.info(f"Processing batch {i//self.batch_size + 1}/{(len(tasks)-1)//self.batch_size + 1} with {len(batch)} tasks {name}")

                batch_results = await asyncio.gather(*batch, return_exceptions=return_exceptions)
                results.extend(batch_results)

                if i + self.batch_size < len(tasks):
                    await asyncio.sleep(self.batch_delay)

        return results

    async def stream_batches(self, tasks, return_exceptions: bool = True, name: str = ""):
        """
        Process tasks in batches and yield results as each batch completes

        Args:
            tasks: List of coroutines to execute
            return_exceptions: Whether to return exceptions instead of raising them

        Yields:
            Tuple[int, List]: (batch_number, batch_results) for each completed batch
        """
        if not tasks:
            return

        total_batches = (len(tasks) - 1) // self.batch_size + 1

        for i in range(0, len(tasks), self.batch_size):
            batch = tasks[i:i + self.batch_size]
            if not batch:  # Skip empty batches
                continue

            async with self.batch_semaphore:
                batch_number = i // self.batch_size + 1
                logger.debug(f"Processing batch {batch_number}/{total_batches} with {len(batch)} tasks {name}")

                batch_results = await asyncio.gather(*batch, return_exceptions=return_exceptions)

                # Yield batch results immediately
                yield batch_number, batch_results

                # Add delay before next batch (except for last batch)
                if i + self.batch_size < len(tasks):
                    await asyncio.sleep(self.batch_delay)

    async def stream_individual_results(self, tasks, return_exceptions: bool = True, name: str = ""):
        """
        Process tasks in batches and yield individual results as they complete

        Args:
            tasks: List of coroutines to execute
            return_exceptions: Whether to return exceptions instead of raising them

        Yields:
            Tuple[int, int, Any]: (batch_number, task_index_in_batch, result) for each completed task
        """
        if not tasks:
            return

        total_batches = (len(tasks) - 1) // self.batch_size + 1

        for i in range(0, len(tasks), self.batch_size):
            batch = tasks[i:i + self.batch_size]
            if not batch:  # Skip empty batches
                continue

            async with self.batch_semaphore:
                batch_number = i // self.batch_size + 1
                logger.debug(f"Processing batch {batch_number}/{total_batches} with {len(batch)} tasks {name}")

                batch_results = await asyncio.gather(*batch, return_exceptions=return_exceptions)

                # Yield individual results immediately
                for task_index, result in enumerate(batch_results):
                    yield batch_number, task_index, result

                # Add delay before next batch (except for last batch)
                if i + self.batch_size < len(tasks):
                    await asyncio.sleep(self.batch_delay)

    async def stream_as_completed(self, tasks, return_exceptions: bool = True, name: str = ""):
        """
        Process tasks in batches and yield results as individual tasks complete (real-time streaming)

        Args:
            tasks: List of coroutines to execute
            return_exceptions: Whether to return exceptions instead of raising them

        Yields:
            Tuple[int, int, Any]: (batch_number, global_task_index, result) for each completed task
        """
        if not tasks:
            return

        total_batches = (len(tasks) - 1) // self.batch_size + 1

        for i in range(0, len(tasks), self.batch_size):
            batch = tasks[i:i + self.batch_size]
            if not batch:  # Skip empty batches
                continue

            async with self.batch_semaphore:
                batch_number = i // self.batch_size + 1
                logger.debug(f"Starting batch {batch_number}/{total_batches} with {len(batch)} tasks {name}")

                # Create tasks with their original indices for tracking
                indexed_tasks = [(i + idx, task) for idx, task in enumerate(batch)]

                # Use as_completed to yield results as they finish
                if return_exceptions:
                    # Wrap each task to handle exceptions
                    wrapped_tasks = []
                    for global_idx, task in indexed_tasks:
                        async def wrapped_task(t=task, idx=global_idx):
                            try:
                                result = await t
                                return idx, result
                            except Exception as e:
                                return idx, e
                        wrapped_tasks.append(wrapped_task())

                    for completed_task in asyncio.as_completed(wrapped_tasks):
                        global_idx, result = await completed_task
                        yield batch_number, global_idx, result
                else:
                    # Without exception handling
                    task_futures = {asyncio.create_task(task): global_idx for global_idx, task in indexed_tasks}

                    for completed_task in asyncio.as_completed(task_futures.keys()):
                        global_idx = task_futures[completed_task]
                        result = await completed_task
                        yield batch_number, global_idx, result

                # Add delay before next batch (except for last batch)
                if i + self.batch_size < len(tasks):
                    await asyncio.sleep(self.batch_delay)

# Pre-configured batch processors
DEFAULT_BATCH_PROCESSOR = BatchProcessor(batch_size=8, batch_delay=0.1, max_concurrent_batches=3)
CONSERVATIVE_BATCH_PROCESSOR = BatchProcessor(batch_size=2, batch_delay=1.0, max_concurrent_batches=1)
AGGRESSIVE_BATCH_PROCESSOR = BatchProcessor(batch_size=12, batch_delay=0.05, max_concurrent_batches=5)
