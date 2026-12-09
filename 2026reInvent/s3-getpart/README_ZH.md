# S3 GetPart API — 在 Multipart Upload 完成前读取已上传的 Part

## 特性说明

新增 `GetPart` API，允许在 multipart upload **完成（CompleteMultipartUpload）之前**读取已上传的 part。支持读取完整 part 或 part 内的字节范围（byte range）。每个 part 上传完成后会触发事件，可以构建事件驱动的流水线——数据一落地就开始处理。

- **GA 日期**：2026-11-29
- **适用范围**：通用 bucket，所有 AWS Region

## 测试环境

- Region: us-east-2
- AWS CLI: 2.43.1
- 测试时间: 2026-12-09

## 测试步骤

```bash
# 1. 发起 multipart upload
BUCKET="<your-bucket>"
UPLOAD_ID=$(aws s3api create-multipart-upload --bucket $BUCKET --key test-getpart.bin \
  --region us-east-2 --query UploadId --output text)

# 2. 生成已知内容的 part 并上传（5MB，以 "PART2_MARKER_" 开头）
python3 -c "import sys; sys.stdout.buffer.write(b'PART2_MARKER_' + b'B'*5242867)" > /tmp/part2.bin
aws s3api upload-part --bucket $BUCKET --key test-getpart.bin \
  --upload-id "$UPLOAD_ID" --part-number 2 --body /tmp/part2.bin --region us-east-2

# 3. 【不 complete】直接用 GetPart 读取 part 2
aws s3api get-part --bucket $BUCKET --key test-getpart.bin \
  --upload-id "$UPLOAD_ID" --part-number 2 --region us-east-2 /tmp/getpart2.bin

# 4. 验证内容一致
md5sum /tmp/part2.bin /tmp/getpart2.bin

# 5. 读取 byte range（前 13 字节 = "PART2_MARKER_"）
aws s3api get-part --bucket $BUCKET --key test-getpart.bin \
  --upload-id "$UPLOAD_ID" --part-number 2 --range "bytes=0-12" \
  --region us-east-2 /tmp/getpart2_range.bin
cat /tmp/getpart2_range.bin  # 输出: PART2_MARKER_

# 6. 清理
aws s3api abort-multipart-upload --bucket $BUCKET --key test-getpart.bin \
  --upload-id "$UPLOAD_ID" --region us-east-2
```

## 测试结果

### GetPart 响应（upload 未完成时）

```json
{
    "AcceptRanges": "bytes",
    "ContentLength": 5242880,
    "ETag": "\"58423639e246a1a9535780a6e98348e7\"",
    "MultipartUploadStatus": "IN_PROGRESS",
    "ChecksumCRC64NVME": "S3OfEfpFlGM=",
    "ServerSideEncryption": "AES256",
    "StorageClass": "INTELLIGENT_TIERING"
}
```

### 内容验证

```
Original: 58423639e246a1a9535780a6e98348e7  /tmp/part2.bin
GetPart:  58423639e246a1a9535780a6e98348e7  /tmp/getpart2.bin
```

**MD5 完全一致** ✅

### Byte Range 读取

```
请求: bytes=0-12
返回: ContentLength=13, ContentRange="bytes 0-12/5242880"
内容: PART2_MARKER_
```

**精确返回指定字节范围** ✅

### 关键字段

- `MultipartUploadStatus: "IN_PROGRESS"` — 明确标识 upload 尚未完成
- 支持 `Range` 头，可以只读 part 的一部分

## 与文档对比

| 文档描述 | 实测结果 | 一致？ |
|---|---|---|
| 在 upload 完成前读取 part | ✅ upload IN_PROGRESS 状态下成功读取 | ✅ |
| 读完整 part | ✅ 5MB part 完整读取，MD5 一致 | ✅ |
| 读 part 内 byte range | ✅ bytes=0-12 精确返回 13 字节 | ✅ |
| 事件驱动 | 未测试（需配 EventBridge） | ⏭️ |

## 结论

GetPart API 实测完全符合文档描述。最大价值在于**流式处理场景**：大文件上传过程中，每个 part 一落地就可以开始处理（转码、扫描、索引），不用等整个文件传完。配合 EventBridge 的 part 上传事件，可以构建真正的流水线并行处理架构。

以前要实现类似功能需要先拆文件成多个独立对象上传→处理→再合并，现在直接用原生 multipart upload + GetPart 就行了。
