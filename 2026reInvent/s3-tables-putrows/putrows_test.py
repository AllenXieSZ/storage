import io, json, sys, boto3, fastavro

"""
S3 Tables PutRows 测试脚本
用法: python3 putrows_test.py <table-arn>
依赖: pip install fastavro boto3
"""

TABLE_ARN = sys.argv[1]

schema = {
    "type": "record",
    "name": "events",
    "fields": [
        {"name": "event_id", "type": "string"},
        {"name": "event_type", "type": ["null", "string"], "default": None},
        {"name": "value", "type": ["null", "int"], "default": None},
        {"name": "ts", "type": ["null", "string"], "default": None},
    ],
}

rows_batch1 = [
    {"event_id": f"evt-{i:03d}", "event_type": t, "value": v, "ts": f"2026-12-09T03:{i:02d}:00Z"}
    for i, (t, v) in enumerate([
        ("click", 100), ("purchase", 250), ("view", 10),
        ("click", 150), ("purchase", 500),
    ], start=1)
]

rows_batch2 = [
    {"event_id": f"evt-{i:03d}", "event_type": t, "value": v, "ts": f"2026-12-09T03:{i:02d}:00Z"}
    for i, (t, v) in enumerate([
        ("refund", -50), ("view", 5), ("purchase", 999),
        ("click", 75), ("view", 1),
    ], start=6)
]

client = boto3.client("s3tables", region_name="us-east-2")

for label, rows in [("batch1", rows_batch1), ("batch2", rows_batch2)]:
    buf = io.BytesIO()
    fastavro.writer(buf, schema, rows)
    payload = buf.getvalue()
    print(f"{label}: {len(payload)} bytes, {len(rows)} rows")

    resp = client.put_rows(tableARN=TABLE_ARN, payloadFormat="AVRO", payload=payload)
    print(f"  acceptedRows: {resp['acceptedRows']}")
    print(f"  HTTP {resp['ResponseMetadata']['HTTPStatusCode']}")
