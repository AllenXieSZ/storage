# S3 Intelligent-Tiering 作为默认存储类

## 特性说明

新增 `PutBucketDefaultStorageClass` API，可以将通用 bucket 的默认存储类设为 `INTELLIGENT_TIERING`。设置后，上传对象时不指定 `x-amz-storage-class` 头部，对象会自动落入 S3 Intelligent-Tiering（以前默认是 STANDARD）。显式指定存储类的请求不受影响。

- **GA 日期**：2026-11-29
- **适用范围**：所有 AWS Region（含中国区和 GovCloud）
- **费用**：设置本身不收费，对象按 S3 Intelligent-Tiering 标准定价

## 测试环境

- Region: us-east-2
- AWS CLI: 2.43.1
- 测试时间: 2026-12-09

## 测试步骤

```bash
# 1. 创建测试 bucket
BUCKET="reinvent-2026-it-test-$(date +%s)"
aws s3api create-bucket --bucket $BUCKET --region us-east-2 \
  --create-bucket-configuration LocationConstraint=us-east-2

# 2. 设置默认存储类为 INTELLIGENT_TIERING
aws s3api put-bucket-default-storage-class \
  --bucket $BUCKET \
  --default-storage-class-configuration DefaultStorageClass=INTELLIGENT_TIERING \
  --region us-east-2

# 3. 验证设置
aws s3api get-bucket-default-storage-class --bucket $BUCKET --region us-east-2

# 4. 上传对象（不指定存储类）
echo "test-data" | aws s3 cp - s3://$BUCKET/test-no-class.txt --region us-east-2

# 5. 上传对象（显式指定 STANDARD）
echo "test-data" | aws s3 cp - s3://$BUCKET/test-standard.txt --storage-class STANDARD --region us-east-2

# 6. 检查两个对象的存储类
aws s3api head-object --bucket $BUCKET --key test-no-class.txt --region us-east-2 --query StorageClass
aws s3api head-object --bucket $BUCKET --key test-standard.txt --region us-east-2 --query StorageClass

# 7. 清理
aws s3 rm s3://$BUCKET --recursive --region us-east-2
aws s3api delete-bucket --bucket $BUCKET --region us-east-2
```

## 测试结果

| 对象 | 上传方式 | 实际存储类 |
|---|---|---|
| test-no-class.txt | 不指定 storage class | **INTELLIGENT_TIERING** ✅ |
| test-standard.txt | 显式指定 STANDARD | **STANDARD**（null = STANDARD） ✅ |

```json
// get-bucket-default-storage-class 返回
{
    "DefaultStorageClassConfiguration": {
        "DefaultStorageClass": "INTELLIGENT_TIERING"
    }
}
```

## 与文档对比

| 文档描述 | 实测结果 | 一致？ |
|---|---|---|
| 一个 bucket 设置即可 | `put-bucket-default-storage-class` 一条命令 | ✅ |
| 不改上传代码 | 不带 storage class 头的上传自动落 IT | ✅ |
| 无需 lifecycle rule | 无需配置任何 lifecycle | ✅ |
| 显式指定的请求不受影响 | 显式 STANDARD 仍为 STANDARD | ✅ |

## 结论

特性如文档描述，一条 API 即可启用。对于想全面使用 S3-IT 自动分层降本的场景，这比配 lifecycle rule 简单得多——新对象默认就是 IT，无需改上传代码。
