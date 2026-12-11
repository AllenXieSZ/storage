# S3 Files AP Pool + AgentCore Runtime V4 (Final)

**Date**: 2026-12-11 17:06 UTC
**Region**: us-east-2 | **FS**: fs-05723af02ebaa46a2 | **N**: 100 | **Concurrency**: 10
**Key**: posixUser=991:991, S3 Files Endpoints (PUBLIC, no VPC)

## Validation (Phase A)
- Mount: **True** | IO: **True** | Write: **True** | Persist: **True**

## Summary (Phase B)
| Metric | Count |
|--------|-------|
| Attempted | 100 |
| READY | 100 |
| Invoke OK | 100 |
| **Mount verified** | **100** |
| **IO verified** | **100** |
| **Write verified** | **100** |
| **Persistence verified** | **100** |

## Create→READY Latency (N=100)
| Metric | Value |
|--------|-------|
| Mean | 224.4s |
| P50 | 227.4s |
| Min | 206.7s |
| Max | 228.2s |

## S3 Files IO Latency
| | Write(ms) | Read(ms) |
|--|----------|---------|
| Mean | 13.4 | 3.1 |
| P50 | 11.6 | 3.1 |
| Max | 47.3 | 9.6 |

## Root Cause (from V1-V3 failures)
1. `s3files-endpoint:*` needed for PUBLIC mode (V2 fix)
2. AP `posixUser` must match agent UID 991:991 (V4 fix)
3. Invoke response = `resp['response']` not `resp.get('payload')` (V4 fix)

Ref: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html