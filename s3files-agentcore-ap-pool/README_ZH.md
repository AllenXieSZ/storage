# S3 Files Access Point 池化 + AgentCore Runtime 性能测试（V4 最终版）

## 背景
Bedrock AgentCore 的 `filesystemConfigurations` 是 **Runtime 级别**配置，每个 Runtime 绑定一个固定的 S3 Files Access Point。
本测试验证 **AP 池化方案**：预创建 AP 池 → 每个 Runtime 绑一个 AP → 验证挂载、读写、数据持久化。

## ⚠️ 关键配置要点（V1-V3 踩坑总结）

### 1. IAM 权限（PUBLIC 模式必须）
AgentCore V2 PUBLIC 模式走 **S3 Files Endpoints**（端口 443），需要独立的 IAM namespace：
```json
{"Action": ["s3files:*", "s3files-endpoint:*"], "Resource": "*"}
```
> `s3files:*` 和 `AmazonS3FilesFullAccess` **不包含** `s3files-endpoint:*`，必须额外添加。

### 2. Access Point 的 posixUser
Agent 进程以 **UID=991/GID=991**（`agentcore-runtime-user`）运行。
创建 AP 时必须指定匹配的 posixUser，否则 agent 没有写权限：
```bash
aws s3files create-access-point --file-system-id <FS_ID> \
  --posix-user '{"uid": 991, "gid": 991}' \
  --root-directory '{"path": "/agent-001", "creationPermissions": {"ownerUid": 991, "ownerGid": 991, "permissions": "755"}}'
```

### 3. Invoke 响应字段
SDK 返回的响应体是 `resp['response']`（StreamingBody），**不是** `resp.get('payload')`。

## 测试结果

### 验证（单 Runtime）
- 挂载: **True** | IO: **True** | 写入: **True** | 持久化: **True**

### 100 Runtime 并发测试
| 指标 | 值 |
|------|-----|
| READY | 100/100 |
| 挂载确认 | **100** |
| IO 确认 | **100** |
| 持久化确认 | **100** |
| Create→READY Mean | 224.4s |
| Create→READY P50 | 227.4s |

### AP 创建
| 指标 | 值 |
|------|-----|
| 数量 | 100 |
| TPS | **1.4** |

## 参考文档
- [AgentCore 文件系统配置](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html)
- [S3 Files Endpoints（无 VPC 挂载）](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-networking.html)
- [S3 Files AP 权限](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-networking-endpoint-permissions.html)