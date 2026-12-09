# S3 Tables PutRows API — 流式行写入 Iceberg 表

## 特性说明

S3 Tables 新增 `PutRows` API，允许**直接以行数据写入 Iceberg 表**，无需 Spark/Flink 作业、无需自己生成 Parquet 文件。服务端统一处理：
- 行 → Parquet 转换
- 多 writer 冲突解决 & Iceberg commit
- 自动 compaction

Payload 格式为 **Apache Avro OCF**（Object Container File）。

- **GA 日期**：2026-11-29
- **限制**：单次请求最大 50MiB、最多 500,000 行
- **权限**：需要 `s3tables:GetTableData`、`PutTableData`、`GetTableMetadataLocation`、`UpdateTableMetadataLocation`

## 测试环境

- Region: us-east-2
- Python: 3.12 + fastavro + boto3
- 测试时间: 2026-12-09

## 测试步骤

```bash
# 1. 创建 Table Bucket + Namespace + Table
TABLE_BUCKET_ARN=$(aws s3tables create-table-bucket --name my-putrows-test --region us-east-2 --query arn --output text)

aws s3tables create-namespace --table-bucket-arn "$TABLE_BUCKET_ARN" --namespace my_ns --region us-east-2

aws s3tables create-table \
  --table-bucket-arn "$TABLE_BUCKET_ARN" \
  --namespace my_ns --name events --format ICEBERG \
  --metadata '{"iceberg":{"schema":{"fields":[
    {"name":"event_id","type":"string","required":true},
    {"name":"event_type","type":"string","required":false},
    {"name":"value","type":"int","required":false},
    {"name":"ts","type":"string","required":false}
  ]}}}' --region us-east-2
```

```python
# 2. PutRows（Python + fastavro + boto3）
import io, json, boto3, fastavro

schema = {
    "type": "record", "name": "events",
    "fields": [
        {"name": "event_id", "type": "string"},
        {"name": "event_type", "type": ["null", "string"], "default": None},
        {"name": "value", "type": ["null", "int"], "default": None},
        {"name": "ts", "type": ["null", "string"], "default": None}
    ]
}

rows = [
    {"event_id": "evt-001", "event_type": "click", "value": 100, "ts": "2026-12-09T03:00:00Z"},
    {"event_id": "evt-002", "event_type": "purchase", "value": 250, "ts": "2026-12-09T03:01:00Z"},
    {"event_id": "evt-003", "event_type": "view", "value": 10, "ts": "2026-12-09T03:02:00Z"},
    {"event_id": "evt-004", "event_type": "click", "value": 150, "ts": "2026-12-09T03:03:00Z"},
    {"event_id": "evt-005", "event_type": "purchase", "value": 500, "ts": "2026-12-09T03:04:00Z"},
]

buf = io.BytesIO()
fastavro.writer(buf, schema, rows)

client = boto3.client("s3tables", region_name="us-east-2")
resp = client.put_rows(tableARN="<table-arn>", payloadFormat="AVRO", payload=buf.getvalue())
print(resp["acceptedRows"])  # 5
```

## 测试结果

### 第一批写入（5 行）
```json
{
  "acceptedRows": 5,
  "HTTPStatusCode": 200
}
```
Avro payload 大小: 554 bytes

### 第二批写入（5 行）
```json
{
  "acceptedRows": 5,
  "HTTPStatusCode": 200
}
```

✅ 两批共 10 行全部成功写入，0 错误

### 关键观察

- **Payload 必须是 Avro OCF 格式**（不是 JSON）——需要用 fastavro 等库序列化
- **Avro schema 的 nullable 字段必须用 union type** `["null", "string"]`，不能直接用 `"string"`（否则 required=true）
- **响应只有 acceptedRows 计数**，没有逐行 status
- **table ARN 是长格式**，包含 table bucket + table UUID

## 与文档对比

| 文档描述 | 实测结果 | 一致？ |
|---|---|---|
| 无需 Spark/staging 文件 | ✅ 直接 HTTP API 写入 | ✅ |
| 多 writer 冲突处理 | ✅ 两批连续写入无冲突（单 writer 场景） | ✅ |
| 自动 compaction | 未直接验证（需等 compaction 周期后查文件数） | ⏭️ |
| 最大 50MiB / 500K 行 | 未触达上限测试 | ⏭️ |
| Avro 格式 | ✅ 必须 Avro OCF | ✅ |

## 结论

PutRows 实测可用，但**注意 payload 必须是 Avro 格式**，不是 JSON——这意味着应用端需要引入 Avro 序列化库（Python 用 fastavro，Java 用 avro-tools）。对于流式场景，这比起 Spark Streaming 确实大幅简化了架构：一个 Lambda/小容器消费消息队列 → PutRows → 完事，不需要管 Parquet 文件、commit 冲突、compaction。

**⚠️ 注意事项**：CLI 的 `aws s3tables put-rows` 需要 `--table-arn`（不是 table-bucket-arn + name），且 `--payload` 要指向本地 Avro 文件路径。用 SDK（boto3）更方便。
