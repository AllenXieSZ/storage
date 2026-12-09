# 2026 re:Invent AWS Storage 新特性实测

本目录包含 2026 re:Invent 期间发布的 AWS Storage 新特性实测报告。

每个子目录对应一个新特性，包含：
- `README_ZH.md` — 中文测试报告（特性说明 → 测试步骤 → 结果 → 与官方文档对比 → 结论）
- 相关脚本和配置文件

## 特性清单

### Amazon S3

| # | 特性 | 目录 | 状态 |
|---|---|---|---|
| 1 | S3 GET/HEAD TPS 5500→11000 | `s3-get-head-11k-tps/` | 🔜 需要多实例并发压测 |
| 2 | S3 Intelligent-Tiering 默认存储类 | `s3-it-default-storage-class/` | ✅ |
| 3 | S3 GetPart API | `s3-getpart/` | ✅ |
| 4 | S3 Access Grants Federated Users | `s3-access-grants-federated/` | 🔜 需要 IdP 环境 |
| 5 | S3 Tables PutRows | `s3-tables-putrows/` | ✅ |
| 6 | S3 Tables Promote Replica | `s3-tables-promote-replica/` | 🔜 |
| 7 | S3 Vectors Hybrid Search | `s3-vectors-hybrid-search/` | ✅ |
| 8 | S3 Tables Managed Migration | - | ⏭️ 需要已有 Hive 表 |

### Amazon EBS

| # | 特性 | 目录 | 状态 |
|---|---|---|---|
| 9 | EBS Multi-AZ Volumes | `ebs-multi-az/` | ✅ |
| 10 | EBS Adaptive Volumes + TRIM | `ebs-adaptive-trim/` | ✅ |

### Amazon FSx

| # | 特性 | 目录 | 状态 |
|---|---|---|---|
| 11 | FSx Lustre IT 新配置(1000MBps/192K MDT IOPS) | `fsx-lustre-it-new-config/` | 🔜 |
| 12 | FSx ONTAP Gen3 (18GB/s, 720K IOPS) | `fsx-ontap-gen3/` | 🔜 |
| 13 | FSx ONTAP Active-Active | - | ⏭️ Private/EDA only |
| 14 | FSx ONTAP Console Snapshots/SnapMirror | `fsx-ontap-console-snapmirror/` | 🔜 |

### AWS Backup

| # | 特性 | 目录 | 状态 |
|---|---|---|---|
| 15 | DynamoDB Incremental Backups | `dynamodb-incremental-backup/` | 🔜 |
| 16 | S3 Backup Access Points | `s3-backup-access-points/` | 🔜 |
| 17 | RDS LAG Vault | `rds-lag-vault/` | 🔜 |
| 18 | Backup for On-Prem (Cohesity) | - | ⏭️ 需要 Cohesity 设备 |

### Amazon EFS & S3 Files

| # | 特性 | 目录 | 状态 |
|---|---|---|---|
| 19 | EFS/S3 Files VPC-less Mount | - | ⏭️ GA 日期 TBD |

✅ = 已完成 / 🔜 = 待测 / ⏭️ = 跳过

## 测试环境

- **Region**: us-east-2 (Ohio)
- **AWS CLI**: 2.43.1
- **日期**: 2026-12-09
