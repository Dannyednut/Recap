# Rate Limiter Utilities

This module provides rate limiting utilities to prevent API rate limit errors (HTTP 429) when making RPC calls to blockchain nodes.

## Usage

### Basic Rate Limiting with Decorator

```python
from dex.shared.utils.rate_limiter import rate_limited

class MyAdapter:
    @rate_limited()  # Uses default rate limiter (5 concurrent, 100ms interval)
    async def get_pool_address(self, token_a: str, token_b: str) -> str:
        return await self.factory_contract.functions.getPair(token_a, token_b).call()
```

### Conservative Rate Limiting

```python
from dex.shared.utils.rate_limiter import conservative_rate_limited

class MyAdapter:
    @conservative_rate_limited  # 3 concurrent, 200ms interval
    async def get_sensitive_data(self):
        return await self.some_rpc_call()
```

### Custom Rate Limiter

```python
from dex.shared.utils.rate_limiter import RateLimiter, rate_limited

# Create custom rate limiter
custom_limiter = RateLimiter(max_concurrent=2, min_interval=0.5)

class MyAdapter:
    @rate_limited(custom_limiter)
    async def get_data(self):
        return await self.rpc_call()
```

### Batch Processing

#### Traditional Batch Processing (Wait for All)
```python
from dex.shared.utils.rate_limiter import DEFAULT_BATCH_PROCESSOR

async def process_many_requests(self, tasks):
    # Process tasks in batches of 10 with 200ms delay between batches
    results = await DEFAULT_BATCH_PROCESSOR.process_batches(tasks)
    return results
```

#### Streaming Batch Processing (Yield Per Batch)
```python
async def stream_batch_results(self, tasks):
    # Process and yield results as each batch completes
    async for batch_number, batch_results in DEFAULT_BATCH_PROCESSOR.stream_batches(tasks):
        print(f"Batch {batch_number} completed with {len(batch_results)} results")
        # Process results immediately
        await self.process_batch(batch_results)
```

#### Individual Result Streaming (Yield Per Task)
```python
async def stream_individual_results(self, tasks):
    # Yield individual results as batches complete
    async for batch_num, task_idx, result in DEFAULT_BATCH_PROCESSOR.stream_individual_results(tasks):
        if not isinstance(result, Exception):
            print(f"Task {task_idx} completed: {result}")
            await self.process_single_result(result)
```

#### Real-time Streaming (Yield As Tasks Complete)
```python
async def stream_realtime_results(self, tasks):
    # Yield results as individual tasks complete (fastest response)
    async for batch_num, global_idx, result in DEFAULT_BATCH_PROCESSOR.stream_as_completed(tasks):
        if not isinstance(result, Exception):
            print(f"✅ Task {global_idx} completed: {result}")
            await self.handle_realtime_result(result)
```

## Rate Limiter Types

- **DEFAULT_RATE_LIMITER**: 5 concurrent requests, 100ms interval
- **CONSERVATIVE_RATE_LIMITER**: 3 concurrent requests, 200ms interval  
- **AGGRESSIVE_RATE_LIMITER**: 10 concurrent requests, 50ms interval

## Batch Processor Types

- **DEFAULT_BATCH_PROCESSOR**: 10 tasks per batch, 200ms delay
- **CONSERVATIVE_BATCH_PROCESSOR**: 5 tasks per batch, 500ms delay
- **AGGRESSIVE_BATCH_PROCESSOR**: 20 tasks per batch, 100ms delay

## Features

- **Automatic Retry**: Retries once on 429 errors with exponential backoff
- **Concurrent Control**: Limits number of simultaneous requests
- **Time-based Throttling**: Ensures minimum time between requests
- **Batch Processing**: Processes large task lists in manageable chunks
- **Streaming Results**: Yield results as they complete for real-time processing
- **Multiple Streaming Modes**: Batch-level, task-level, and real-time streaming
- **Error Handling**: Graceful handling of rate limit errors
- **Logging**: Debug-level logging for rate limit events

## Streaming Modes Comparison

| Mode | Latency | Use Case | Yields |
|------|---------|----------|---------|
| `process_batches()` | Highest | Bulk processing | All results at end |
| `stream_batches()` | Medium | Progressive updates | Results per batch |
| `stream_individual_results()` | Low | Task tracking | Results per task |
| `stream_as_completed()` | Lowest | Real-time updates | Results as they finish |

## Performance Benefits of Streaming

- **Lower Memory Usage**: Process results incrementally instead of storing all
- **Faster Time-to-First-Result**: Start processing as soon as first batch completes
- **Better User Experience**: Progressive loading and real-time updates
- **Improved Responsiveness**: Don't wait for slowest task to complete
- **Early Error Detection**: Handle failures as they occur
