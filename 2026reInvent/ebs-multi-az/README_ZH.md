# EBS Multi-AZ Volumes — 跨 AZ 同步复制的块存储

## 特性说明

EBS 新增 **Multi-AZ Volumes**：创建卷时指定一个 standby AZ，EBS 自动在两个 AZ 间**同步复制**每一笔写入（RPO=0，零数据丢失）。故障转移 <10 秒（99% 场景），使用新的 failover API。

**关键规格（gp3 Multi-AZ）**：
- 最大 IOPS: 80,000（读）；写 IOPS 受跨 AZ 延迟影响
- 最大吞吐: 2,000 MB/s
- 延迟: 读延迟同单 AZ；写延迟 = 单 AZ + 跨 AZ 网络往返
- 持久性: 99.9999%（6 个 9）
- 大小: 1 GiB – 64 TiB

**不支持 Adaptive Volumes（gp3a/io2a）。**

- **GA 日期**: 2026 re:Invent
- **计费**: 同类型单 AZ 卷的基础上额外收费（同步复制）

## 测试环境

- Region: us-east-2
- AWS CLI: 2.43.1
- 测试时间: 2026-12-09

## 测试步骤

```bash
# 创建 Multi-AZ gp3 卷（主 AZ: us-east-2a，备 AZ: us-east-2b）
aws ec2 create-volume \
  --volume-type gp3 \
  --size 10 \
  --availability-zone us-east-2a \
  --multi-availability-zone-configuration '{
    "ConfigurationType": "multi-az-1",
    "StandbyAvailabilityZones": [{"AvailabilityZone": "us-east-2b"}]
  }' \
  --region us-east-2

# 查看卷详情
aws ec2 describe-volumes --volume-ids <vol-id> --region us-east-2

# 清理
aws ec2 delete-volume --volume-id <vol-id> --region us-east-2
```

## 测试结果

### 创建成功

```json
{
  "VolumeId": "vol-01809686e708f8245",
  "VolumeType": "gp3",
  "Size": 10,
  "State": "available",
  "AvailabilityZone": "us-east-2a",
  "MultiAvailabilityZoneConfiguration": {
    "ConfigurationType": "multi-az-1",
    "StandbyAvailabilityZones": [
      {
        "AvailabilityZone": "us-east-2b",
        "AvailabilityZoneId": "use2-az2"
      }
    ]
  },
  "Iops": 3000,
  "Throughput": 125
}
```

✅ 成功创建跨 2a/2b 的 Multi-AZ 卷

### CLI 参数注意

- **参数名是 `--multi-availability-zone-configuration`**（不是 `--multi-az-configuration`）
- StandbyAvailabilityZones 是**数组**（虽然当前只支持一个备 AZ）
- ConfigurationType 目前只有 `multi-az-1`

## 与文档对比

| 文档描述 | 实测结果 | 一致？ |
|---|---|---|
| 创建时启用 | ✅ create-volume 时指定 | ✅ |
| 同一 Volume ID | ✅ 单个 vol-id | ✅ |
| gp3/io2 支持 | ✅ gp3 创建成功 | ✅ |
| 不支持 gp3a/io2a | 文档明确说明 | ✅ |
| Standby AZ 信息 | ✅ describe 返回完整 standby 信息 | ✅ |

## 结论

Multi-AZ Volume 创建简单（一个参数搞定），对应用完全透明——同一个 Volume ID，同样的 EBS API。这是 EBS 层面的 **RPO=0 跨 AZ 同步复制**，以前要实现类似效果需要 DRBD 或应用层同步复制。适合对可用性要求极高的数据库/关键应用（替代自建同步复制）。

**⚠️ 写延迟会增加**（每次写需要跨 AZ 确认），写密集型工作负载需要压测评估。
