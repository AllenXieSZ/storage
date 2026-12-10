# S3 Files AP Pool + AgentCore Runtime Benchmark V2 (Concurrent)

**Date**: 2026-12-10 09:04 UTC
**Region**: us-east-2
**S3 Files FS**: fs-05723af02ebaa46a2
**Target**: 100 Agent Runtimes, **Concurrency**: 10

## AP Pool Creation
- Count: 100
- Time: 28.1s
- TPS: 3.6

## Runtime Creation Summary
- Attempted: 100
- READY: 64
- Failed: 36
- Invoke OK: 0
- Invoke Failed: 64

## Create-to-Ready Latency (seconds)
| Metric | Value |
|--------|-------|
| Mean | 222.9 |
| P50 | 227.3 |
| P90 | 227.6 |
| P99 | 228.1 |
| Min | 206.6 |
| Max | 228.1 |
| Stdev | 8.6 |

**Bimodal distribution**:
- ~206s cluster: 14 runtimes (22%), mean=206.9s
- ~227s cluster: 50 runtimes (78%), mean=227.4s

## Invoke Failures
- Total: 64
- `s3f_pool_036`: An error occurred (RetryableConflictException) when calling the InvokeAgentRuntime operation (reached max retries: 2): Session operation in progress, please retry
- `s3f_pool_037`: An error occurred (RetryableConflictException) when calling the InvokeAgentRuntime operation (reached max retries: 2): Session operation in progress, please retry
- `s3f_pool_038`: An error occurred (RetryableConflictException) when calling the InvokeAgentRuntime operation (reached max retries: 2): Session operation in progress, please retry
- `s3f_pool_039`: An error occurred (RetryableConflictException) when calling the InvokeAgentRuntime operation (reached max retries: 2): Session operation in progress, please retry
- `s3f_pool_040`: An error occurred (RetryableConflictException) when calling the InvokeAgentRuntime operation (reached max retries: 2): Session operation in progress, please retry

## Throughput Comparison: Serial vs Concurrent
| Metric | Serial (v4 baseline, N=30) | Concurrent (v2, workers=10) |
|--------|---------------------------|---------------------------------------|
| Create→READY Mean | 218.7s | 222.9s |
| Create→READY P50 | 226.9s | 227.3s |
| Throughput | 16.4/hr (serial) | see below |

## Creation Failures
- s3f_pool_000: create: An error occurred (ConflictException) when calling the CreateAgentRuntime operation: An agent with the specified name already exists. Use a different name and try again.
- s3f_pool_001: create: An error occurred (ConflictException) when calling the CreateAgentRuntime operation: An agent with the specified name already exists. Use a different name and try again.
- s3f_pool_002: create: An error occurred (ConflictException) when calling the CreateAgentRuntime operation: An agent with the specified name already exists. Use a different name and try again.
- s3f_pool_003: create: An error occurred (ConflictException) when calling the CreateAgentRuntime operation: An agent with the specified name already exists. Use a different name and try again.
- s3f_pool_004: create: An error occurred (ConflictException) when calling the CreateAgentRuntime operation: An agent with the specified name already exists. Use a different name and try again.
- s3f_pool_005: create: An error occurred (ConflictException) when calling the CreateAgentRuntime operation: An agent with the specified name already exists. Use a different name and try again.
- s3f_pool_006: create: An error occurred (ConflictException) when calling the CreateAgentRuntime operation: An agent with the specified name already exists. Use a different name and try again.
- s3f_pool_007: create: An error occurred (ConflictException) when calling the CreateAgentRuntime operation: An agent with the specified name already exists. Use a different name and try again.
- s3f_pool_008: create: An error occurred (ConflictException) when calling the CreateAgentRuntime operation: An agent with the specified name already exists. Use a different name and try again.
- s3f_pool_009: create: An error occurred (ConflictException) when calling the CreateAgentRuntime operation: An agent with the specified name already exists. Use a different name and try again.
