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

```python
from dex.shared.utils.rate_limiter import DEFAULT_BATCH_PROCESSOR

async def process_many_requests(self, tasks):
    # Process tasks in batches of 10 with 200ms delay between batches
    results = await DEFAULT_BATCH_PROCESSOR.process_batches(tasks)
    return results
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
- **Error Handling**: Graceful handling of rate limit errors
- **Logging**: Debug-level logging for rate limit events
