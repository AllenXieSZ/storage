# S3 Files Access Point 池化 + AgentCore Runtime 性能测试

## 概述

测试 **Bedrock AgentCore Runtime + S3 Files Access Point 池化方案**：为每个用户/Agent 预创建独立的 S3 Files AP，绑定到 AgentCore Runtime，实现独立文件存储 + 数据持久化。

- **Region**: us-east-2
- **平台**: AgentCore V2 microVM, PUBLIC 网络模式（无 VPC）
- **存储**: S3 Files（通过 S3 Files Endpoints 连接，端口 443）
- **规模**: 100 个 Runtime 并发创建（workers=10）

## 核心结论

### 1. AP 池化方案完全可行

| 指标 | 结果 |
|------|------|
| Runtime READY | **100/100** |
| S3 Files 挂载成功 | **100/100** |
| 文件写入成功 | **100/100** |
| 数据持久化验证 | **100/100** |

每个 Runtime 绑定独立 AP（独立 `rootDirectory`），通过两次 Invoke 验证：第一次写入文件，第二次读回确认数据持久化。

### 2. 冷启动时间 ~3.7 分钟，与 S3 Files 无关

| 指标 | 带 S3 Files | 不带存储 | 差异 |
|------|------------|---------|------|
| Create→READY Mean | 224.4s | 222.3s | +2s（误差范围） |
| Create→READY P50 | 227.4s | 227.2s | ≈0 |
| Min | 206.7s | 206.6s | ≈0 |

**冷启动瓶颈在 AgentCore V2 microVM 本身**（拉代码、起 Firecracker、启动容器、健康检查），与是否挂载 S3 Files 无关。

READY 时间呈双峰分布：~207s 档（24%）和 ~227s 档（76%），推测对应不同的底层调度路径。

### 3. S3 Files IO 性能

| 指标 | 写入 | 读取 |
|------|------|------|
| Mean | 13.4ms | 3.1ms |
| P50 | 11.6ms | 3.1ms |
| Max | 47.3ms | 9.6ms |

### 4. Invoke 延迟

| 场景 | 延迟 |
|------|------|
| 首次 Invoke（含 session 初始化） | 6-11s |
| 后续 Invoke（同 session） | ~0.8s |

### 5. AP 创建速率

| 指标 | 值 |
|------|-----|
| 带 posixUser + rootDirectory | **1.4 TPS** |
| 不带 posixUser（之前测试） | ~3.5 TPS |
| 纯 AP 创建（无 Runtime） | ~20 TPS |

## 配置要点

### IAM 权限

PUBLIC 模式走 **S3 Files Endpoints**（端口 443），需要额外的 IAM namespace：

```json
{
  "Effect": "Allow",
  "Action": ["s3files:*", "s3files-endpoint:*"],
  "Resource": "*"
}
```

> ⚠️ `s3files:*` 和 `AmazonS3FilesFullAccess` 托管策略**不包含** `s3files-endpoint:*`，必须额外添加。也可附加 `AmazonS3FilesEndpointClientFullAccess` 托管策略。

### Access Point 配置

Agent 进程以 **UID=991 / GID=991**（`agentcore-runtime-user`）运行，创建 AP 时必须指定匹配的 `posixUser`：

```bash
aws s3files create-access-point \
  --file-system-id <FS_ID> \
  --posix-user '{"uid": 991, "gid": 991}' \
  --root-directory '{"path": "/agent-001", "creationPermissions": {"ownerUid": 991, "ownerGid": 991, "permissions": "755"}}'
```

每个用户使用不同的 `rootDirectory.path`（如 `/agent-001`、`/agent-002`）实现存储隔离。

### 创建 Runtime

```bash
aws bedrock-agentcore-control create-agent-runtime \
  --agent-runtime-name "my-agent" \
  --role-arn "<ROLE_ARN>" \
  --network-configuration '{"networkMode": "PUBLIC"}' \
  --platform-version V2 \
  --filesystem-configurations '[{
    "s3FilesAccessPoint": {
      "accessPointArn": "<AP_ARN>",
      "mountPath": "/mnt/s3data"
    }
  }]' \
  --agent-runtime-artifact '{...}'
```

### Invoke（Python SDK）

```python
resp = client.invoke_agent_runtime(
    agentRuntimeArn=arn,
    runtimeSessionId=session_id,  # 最少 33 字符
    payload=json.dumps({"message": "hello"}).encode(),
    contentType='application/json',
    accept='application/json'
)
# 响应体是 resp['response']（StreamingBody），不是 resp.get('payload')
body = resp['response'].read().decode()
```

## 适用场景

- ✅ **预创建 Runtime 池**：提前为每个用户建好 Runtime + AP 组合，用户来了直接分配
- ✅ **多用户独立存储**：每个 AP 独立 rootDirectory，存储完全隔离
- ✅ **数据持久化**：同 session 多次 Invoke，文件保持不丢
- ❌ **实时按需创建**：~3.7 分钟冷启动不适合即来即用

## 文件说明

| 文件 | 说明 |
|------|------|
| `README_ZH.md` | 本文档 |
| `RESULTS_V4.md` | 测试详细结果 |
| `bench_v4_final.py` | 测试脚本 |
| `timings_v4.json` | 原始计时数据 |
| `RESULTS_V2.md` / `bench_v2.py` | 早期对照数据 |

## 参考文档

- [AgentCore 文件系统配置](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html)
- [S3 Files Endpoints（无 VPC 挂载）](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-networking.html)
- [S3 Files Endpoints 权限](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-networking-endpoint-permissions.html)
- [AgentCore Invoke API](https://docs.aws.amazon.com/bedrock-agentcore/latest/APIReference/API_InvokeAgentRuntime.html)

---

## 附录：踩坑记录

测试经历了 V1→V4 四轮迭代，以下是踩过的坑：

| 轮次 | 问题 | 现象 | 修复 |
|---|---|---|---|
| V1 | IAM 缺 `s3files:GetAccessPoint` | CreateAgentRuntime 返回 `ValidationException` | 给 Role 加权限 |
| V2 | IAM 缺 `s3files-endpoint:*` | Invoke 返回 `RetryableConflictException`（S3 Files 挂载在 microVM 内卡住） | 加 `s3files-endpoint:*` |
| V3 | AP 没设 `posixUser` | 挂载成功但写入 `Permission denied`（挂载点 root:root，agent 991:991） | AP 创建时指定 `posixUser uid=991,gid=991` |
| V3 | 读 Invoke 响应字段名错误 | `resp.get('payload')` 返回 None | 改用 `resp['response']`（StreamingBody） |
| V4 | `runtimeSessionId` 长度 32 < 最低 33 | `Parameter validation failed: Invalid length` | UUID 部分多取几个字符 |
