# 2026 re:Invent AWS Storage 新特性实测

本目录包含 2026 re:Invent 期间发布的 AWS Storage 新特性实测报告。

每个子目录对应一个新特性，包含：
- `README_ZH.md` — 中文测试报告（特性说明 → 测试步骤 → 结果 → 与官方文档对比 → 结论）
- 相关脚本和配置文件

## 特性清单

| # | 特性 | 目录 | 状态 |
|---|---|---|---|
| 1 | S3 GET/HEAD TPS 11000 | `s3-get-head-11k-tps/` | 🔄 |
| 2 | S3 Intelligent-Tiering 默认存储类 | `s3-it-default-storage-class/` | 🔄 |
| 3 | S3 GetPart API | `s3-getpart/` | 🔄 |
| 4 | S3 Access Grants Federated Users | `s3-access-grants-federated/` | 🔄 |
| 5 | S3 Tables PutRows | `s3-tables-putrows/` | 🔄 |
| 6 | S3 Tables Promote Replica | `s3-tables-promote-replica/` | 🔄 |
| 7 | S3 Vectors Hybrid Search | `s3-vectors-hybrid-search/` | 🔄 |
| 8 | FSx Lustre IT 新配置 | `fsx-lustre-it-new-config/` | 🔄 |
| 9 | FSx ONTAP Gen3 | `fsx-ontap-gen3/` | 🔄 |
| 10 | FSx ONTAP Console Snapshots/SnapMirror | `fsx-ontap-console-snapmirror/` | 🔄 |
| 11 | EBS Multi-AZ Volumes | `ebs-multi-az/` | 🔄 |
| 12 | EBS Adaptive Volumes TRIM | `ebs-adaptive-trim/` | 🔄 |
| 13 | DynamoDB Incremental Backups | `dynamodb-incremental-backup/` | 🔄 |
| 14 | S3 Backup Access Points | `s3-backup-access-points/` | 🔄 |
| 15 | RDS LAG Vault | `rds-lag-vault/` | 🔄 |

🔄 = 测试中 / ✅ = 完成 / ⏭️ = 跳过
