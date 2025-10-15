"""
Examples of how to use the upgraded streaming batch processor
"""
import asyncio
import logging
from typing import List, Any
from rate_limiter import BatchProcessor, DEFAULT_BATCH_PROCESSOR

logger = logging.getLogger(__name__)

# Example usage of the new streaming batch processor methods

async def example_stream_batches():
    """Example: Stream results per batch"""
    
    # Create some example tasks (simulating API calls)
    async def mock_api_call(token_pair: str, delay: float = 0.1):
        await asyncio.sleep(delay)  # Simulate API delay
        return f"Result for {token_pair}"
    
    # Create tasks
    token_pairs = [f"TOKEN{i}/USDC" for i in range(40)]
    tasks = [mock_api_call(pair) for pair in token_pairs]
    
    print("=== Streaming Batches Example ===")
    
    # Process and stream results per batch
    async for batch_number, batch_results in DEFAULT_BATCH_PROCESSOR.stream_batches(tasks):
        print(f"Batch {batch_number} completed with {len(batch_results)} results:")
        for i, result in enumerate(batch_results):
            if not isinstance(result, Exception):
                print(f"  - {result}")
        
        # Process results immediately (e.g., update UI, send to database, etc.)
        await process_batch_results(batch_results)

async def example_stream_individual_results():
    """Example: Stream individual results as batches complete"""
    
    async def mock_price_check(token: str, delay: float = 0.2):
        await asyncio.sleep(delay)
        return {"token": token, "price": f"${100 + hash(token) % 900:.2f}"}
    
    tokens = [f"TOKEN{i}" for i in range(40)]
    tasks = [mock_price_check(token) for token in tokens]
    
    print("\n=== Streaming Individual Results Example ===")
    
    # Stream individual results
    async for batch_num, task_idx, result in DEFAULT_BATCH_PROCESSOR.stream_individual_results(tasks):
        if not isinstance(result, Exception):
            print(f"Batch {batch_num}, Task {task_idx}: {result}")
            
            # Process each result immediately
            await process_individual_result(result)

async def example_stream_as_completed():
    """Example: Real-time streaming as tasks complete (fastest response)"""
    
    async def mock_liquidity_check(pair: str):
        # Simulate variable API response times
        delay = 0.1 + (hash(pair) % 10) * 0.05  # 0.1 to 0.6 seconds
        await asyncio.sleep(delay)
        return {
            "pair": pair, 
            "liquidity": f"${(hash(pair) % 1000000):.2f}",
            "response_time": delay
        }
    
    pairs = [f"TOKEN{i}/WETH" for i in range(40)]
    tasks = [mock_liquidity_check(pair) for pair in pairs]
    
    print("\n=== Real-time Streaming (as_completed) Example ===")
    
    # Stream results as they complete (fastest first)
    async for batch_num, global_idx, result in DEFAULT_BATCH_PROCESSOR.stream_as_completed(tasks):
        if not isinstance(result, Exception):
            print(f"✅ Task {global_idx} completed: {result['pair']} (took {result['response_time']:.2f}s)")
            
            # Process immediately - perfect for real-time updates
            await process_realtime_result(result)

# Example processing functions

async def process_batch_results(batch_results: List[Any]):
    """Process a complete batch of results"""
    valid_results = [r for r in batch_results if not isinstance(r, Exception)]
    print(f"    📊 Processing {len(valid_results)} valid results from batch")
    # Here you could: update database, send notifications, update UI, etc.

async def process_individual_result(result: Any):
    """Process an individual result"""
    print(f"    🔄 Processing: {result}")
    # Here you could: update cache, trigger alerts, stream to websocket, etc.

async def process_realtime_result(result: Any):
    """Process result in real-time"""
    print(f"    ⚡ Real-time update: {result['pair']} liquidity available")
    # Here you could: update live dashboard, trigger trading decisions, etc.

# Example of integrating with existing token discovery

async def example_token_discovery_streaming():
    """Example: How to integrate streaming with token discovery"""
    
    async def mock_token_discovery(token_address: str):
        await asyncio.sleep(0.3)  # Simulate blockchain call
        return {
            "address": token_address,
            "symbol": f"TKN{token_address[-4:]}",
            "decimals": 18,
            "total_supply": hash(token_address) % 1000000
        }
    
    # Simulate discovering 25 new tokens
    token_addresses = [f"0x{''.join(f'{i:02x}' for i in range(20))}" for _ in range(25)]
    discovery_tasks = [mock_token_discovery(addr) for addr in token_addresses]
    
    print("\n=== Token Discovery Streaming Example ===")
    
    discovered_tokens = []
    
    # Stream token discovery results
    async for batch_num, batch_results in DEFAULT_BATCH_PROCESSOR.stream_batches(discovery_tasks, return_exceptions=True):
        print(f"📦 Discovered batch {batch_num} with {len(batch_results)} tokens")
        
        for result in batch_results:
            if not isinstance(result, Exception):
                discovered_tokens.append(result)
                print(f"  🪙 Found: {result['symbol']} ({result['address'][:10]}...)")
                
                # Immediately start price discovery for this token
                asyncio.create_task(start_price_discovery(result))
    
    print(f"🎉 Total tokens discovered: {len(discovered_tokens)}")

async def start_price_discovery(token_info: dict):
    """Start price discovery for a newly discovered token"""
    print(f"    💰 Starting price discovery for {token_info['symbol']}")
    # This would trigger immediate price checking without waiting for full batch

# Advanced example: Combining multiple streaming processors

async def example_multi_stream_coordination():
    """Example: Coordinate multiple streaming processes"""
    
    print("\n=== Multi-Stream Coordination Example ===")
    
    # Create different types of tasks
    price_tasks = [mock_api_call(f"PRICE_{i}") for i in range(8)]
    liquidity_tasks = [mock_api_call(f"LIQ_{i}") for i in range(6)]
    volume_tasks = [mock_api_call(f"VOL_{i}") for i in range(10)]
    
    # Process multiple streams concurrently
    async def price_stream():
        async for batch_num, batch_results in DEFAULT_BATCH_PROCESSOR.stream_batches(price_tasks):
            print(f"💰 Price batch {batch_num}: {len(batch_results)} prices")
    
    async def liquidity_stream():
        async for batch_num, batch_results in DEFAULT_BATCH_PROCESSOR.stream_batches(liquidity_tasks):
            print(f"🌊 Liquidity batch {batch_num}: {len(batch_results)} pools")
    
    async def volume_stream():
        async for batch_num, batch_results in DEFAULT_BATCH_PROCESSOR.stream_batches(volume_tasks):
            print(f"📈 Volume batch {batch_num}: {len(batch_results)} volumes")
    
    # Run all streams concurrently
    await asyncio.gather(
        price_stream(),
        liquidity_stream(),
        volume_stream()
    )

async def mock_api_call(identifier: str):
    """Mock API call with random delay"""
    await asyncio.sleep(0.1 + (hash(identifier) % 5) * 0.1)
    return f"Data for {identifier}"

# Main example runner
async def run_all_examples():
    """Run all streaming examples"""
    # await example_stream_batches()
    # await example_stream_individual_results()
    # await example_stream_as_completed()
    await example_token_discovery_streaming()
    # await example_multi_stream_coordination()

if __name__ == "__main__":
    asyncio.run(run_all_examples())
