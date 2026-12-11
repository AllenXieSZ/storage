# AgentCore V2 Runtime 启动性能测试（纯启动，无存储挂载）

## 背景

测试 Bedrock AgentCore V2 Runtime 从创建到 READY 的启动性能。
**不绑定任何文件系统**（无 S3 Files / EFS），纯测 Runtime 冷启动速度。

## 测试环境

| 项目 | 值 |
|------|-----|
| Region | us-east-2 |
| Platform Version | V2 |
| 网络模式 | PUBLIC |
| Agent 代码 | 最小 HTTP server（Python 3.12） |
| 并发数 | 10 |
| 目标数 | 100 |
| 文件系统 | 无 |

## 核心结果

### Create -> READY 延迟

| 指标 | 值 |
|------|-----|
| Mean | 222.3s |
| P50 | 227.2s |
| P90 | 227.4s |
| P99 | 228.6s |
| Min | 206.6s |
| Max | 228.6s |

### 吞吐

| 指标 | 值 |
|------|-----|
| READY 成功 | 100/100 |
| 总 Wall Clock | 2272s (37.9 分钟) |
| 并发吞吐 | **158.5 个/小时** |
| Invoke 成功 | 100/100 |

## 对比：带 S3 Files AP vs 纯启动

| 指标 | 带 S3 Files AP (N=64) | 纯启动 V2 (N=?) |
|------|----------------------|-----------------|
| Create->READY Mean | 222.9s | 222.3s |
| Create->READY P50 | 227.3s | 227.2s |
| 文件系统 | S3 Files AP (100 个) | 无 |
| Invoke 成功率 | 0% | 100/100 |

## 文件说明

- `README_ZH.md` -- 本文档
- `RESULTS.md` -- 详细结果
- `bench.py` -- 测试脚本
- `timings.json` -- 原始数据
