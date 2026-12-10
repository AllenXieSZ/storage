# S3 Files Access Point 池化 + AgentCore Runtime 创建性能测试

## 背景

Bedrock AgentCore 的 `filesystemConfigurations` 是 **Runtime 级别**配置（不是 session 级别），每个 Runtime 绑定一个固定的 S3 Files Access Point。
对于「每用户独立 Agent Runtime + 独立文件存储」的场景，需要为每个用户预创建一个 S3 Files Access Point（AP），然后绑定到其 Runtime。

本测试验证 **AP 池化方案**的可行性：
1. 预创建 AP 池（100 个 Access Point）
2. 创建 Runtime 时从池中选取一个 AP 绑定
3. 对比串行 vs 并发创建的性能差异

## 测试环境

- **Region**: us-east-2
- **Account**: <ACCOUNT_ID>
- **S3 Files FS**: fs-05723af02ebaa46a2
- **IAM Role**: arn:aws:iam::<ACCOUNT_ID>:role/AmazonBedrockAgentCoreSDKRuntime-us-east-2-<ROLE_SUFFIX>
- **Agent 代码**: 简单 HTTP server（Python 3.12），检查 `/mnt/s3data` 挂载 + 读写测试
- **网络模式**: PUBLIC

## 核心结论

### S3 Files Access Point 创建

| 指标 | 值 |
|------|-----|
| 创建数量 | 100 |
| 总耗时 | 28.1s |
| TPS | **3.6** |

> 注：此 TPS 低于之前单独测 AP 创建的 ~20 TPS（见 s3files-access-point-create-tps/），可能因为在同一 FS 上连续创建有初始化开销。

### AgentCore Runtime 创建（Create → READY）

#### 串行基线（N=30，来自 v1 测试）

| 指标 | 值 |
|------|-----|
| Mean | 218.7s（约 3 分 39 秒） |
| P50 | 226.9s |
| P99 | 227.7s |
| Min | 206.3s |
| Max | 227.7s |
| 吞吐 | 16.4 个/小时（串行） |

**双峰分布**：
- ~206s 档：40%（12/30）
- ~227s 档：60%（18/30）

#### 并发测试（N=64，workers=10）

| 指标 | 值 |
|------|-----|
| Mean | 222.9s |
| P50 | 227.3s |
| P90 | 227.6s |
| P99 | 228.1s |
| Min | 206.6s |
| Max | 228.1s |
| Stdev | 8.6s |

**双峰分布**：
- ~206s 档：22%（14/64）
- ~227s 档：78%（50/64）

### 对比总结

| 指标 | 串行 (N=30) | 并发 10 (N=64) |
|------|-------------|--------------------------|
| Create→READY Mean | 218.7s | 222.9s |
| Create→READY P50 | 226.9s | 227.3s |
| 串行吞吐 | 16.4/小时 | — |
| 并发吞吐（wall clock） | — | 见下 |

## 关键发现

1. **AP 池化方案可行**：100 个 AP 预创建约 30s 完成，TPS ~3.5
2. **Runtime 冷启动是真正瓶颈**：每个 Runtime 从创建到 READY 需要 3.4~3.8 分钟，这段时间 AgentCore 在拉代码、起容器、挂载 S3 Files
3. **READY 时间呈双峰分布**：~206s 和 ~227s 两档，差 ~20s，推测对应不同的底层调度路径
4. **Create API 本身很快**（<1s），瓶颈全在等 READY
5. **IAM 权限注意**：Execution Role 必须有 `s3files:GetAccessPoint`，否则 CreateAgentRuntime 直接 ValidationException

## 适用场景建议

- ✅ **预创建 Runtime 池**：提前为每个用户/租户建好 Runtime+AP 组合，用户来了直接分配
- ❌ **实时按需创建**：3+ 分钟的冷启动不适合「即来即用」场景
- ⚠️ **串行创建 1000 个 Runtime 需 60+ 小时**，必须用并发 + 预 provision

## 文件说明

- `README_ZH.md` — 本文档
- `RESULTS_V2.md` — 并发测试详细结果
- `bench_v2.py` — 并发测试脚本
- `timings_v2.json` — 并发测试原始数据
- `timings_v1_serial.json` — 串行基线原始数据

## 可复现命令

```bash
# 环境要求：AWS 凭证（需要 bedrock-agentcore 和 s3files 权限）
# Python 3.10+ with boto3

cd /path/to/workdir
python3 bench_v2.py 2>&1 | tee bench_v2.log
```
