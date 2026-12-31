# AWS Storage Engineering Playbook

![Python](https://img.shields.io/badge/python-3.8+-blue)
![License](https://img.shields.io/badge/license-MIT-green)
![AWS](https://img.shields.io/badge/cloud-AWS-orange?logo=amazonaws)
![Lustre](https://img.shields.io/badge/HPC-Lustre-6f42c1)
![Prometheus](https://img.shields.io/badge/observability-Prometheus%20%7C%20Grafana-e6522c)

一线云存储工程实战合集 —— 涵盖 **性能基准测试、自建高性能文件系统、S3 归档分层、以及可观测性**。
从 EBS/S3 微基准，到 6PB 级 Lustre 预训练存储的自建与 HSM 归档，再到自研 node_exporter collector + Grafana 监控。

多数工具为 **纯 Python (boto3)** 或 shell，跨平台，通过 SSM 在 EC2 上执行、自动清理资源。

---

## 目录

### 📊 性能基准（Benchmarks）
| 项目 | 测什么 | 关键指标 |
|------|--------|---------|
| **[s3-benchmark](./s3-benchmark/)** | S3 Standard vs Express One Zone；上传/下载工具集（预签名、Transfer Acceleration、CloudFront 签名 URL、分片） | 延迟 (4KB–8MB)、吞吐 (1GB multipart/range)、IOPS |
| **[ebs-benchmark](./ebs-benchmark/)** | EBS 卷类型 (gp3 / io2 等) | IOPS、吞吐、延迟 (fio) |
| **[ebs-multi-az-latency](./ebs-multi-az-latency/)** | EBS Multi-AZ 卷 vs 单 AZ gp3 写延迟对照 + 跨 AZ RTT 估算（Network Manager）+ Multi-AZ 限制清单 | 单AZ 0.88ms vs Multi-AZ 1.87ms，差 ~0.99ms ≈ AZ间 P50 RTT 1.0ms；写 IOPS QD8 打满 3000 |
| **[agentcore-efs-access-point-isolation](./agentcore-efs-access-point-isolation/)** | AgentCore Runtime 挂 EFS access point 按用户隔离 + 停会话后新 Runtime 按 tag 重挂数据持久化（步骤/命令/文档引用） | 需执行角色策略 + EFS 文件系统策略双层才能隔离；角色需额外 DescribeMountTargets；挂载使新 session 首调用 +~4.7s |
| **[ebs-gp3-vs-gp3a-cost-calculator](./ebs-gp3-vs-gp3a-cost-calculator/)** | EBS gp3 vs gp3a（Adaptive）月成本计算器（滑动条网页：容量/IOPS/吞吐/使用率） | gp3a 固定多付 ~$20 基线；写满 ~1,500 GB 打平、空闲 >250 GB 更省，最多省 ~25% |

### 🗄️ 高性能文件系统（HPC / Lustre）
| 项目 | 内容 |
|------|------|
| **[self-built-lustre-raid1](./self-built-lustre-raid1/)** | 自建 Lustre + mdadm RAID1 全套：部署 / 性能 / OST 故障 / RAID1 改造 / 换盘 / 扩展测试 / 无 RAID EBS 丢失测试 |
| **[fsx-lustre-p1-project-quota](./fsx-lustre-p1-project-quota/)** | FSx Lustre project quota 实测：**新建时指定 2.15 → 支持且 limit 生效；从 2.10/2.12 升级到 2.15 → 不支持**（`lfs project` / `setquota -p` / `quota -p` 报 `Operation not supported` rc=95，backup/restore 也不行）。根因：ldiskfs 未开 PROJECT feature（Lustre 手册 + 源码 + strace 佐证）；含报错原文、排查表、升级坑（需 `lustre_rmmod`） |
| **[fsx-lustre-du-vs-xfs](./fsx-lustre-du-vs-xfs/)** | FSx Lustre（2.15.6 客户端）vs 本地 xfs 的 `du -sm` 差异实测：写入客户端 st_blocks 缓存偏小及刷新方法（remount / `ldlm lru_size=clear`）；稳定后 Lustre 一律偏大——大文件 +0.035%，≤128K 小文件每个 +8.5 KiB，>128K 按 256K 取整，目录 +25 KiB、symlink +5 KiB |
| **[fsx-lustre-warmup](./fsx-lustre-warmup/)** | FSx Lustre warmup（S3→Lustre）脚本，含 v2 快速识别版（`lfs find -L released`，~40x 加速） |
| **[lustre-hsm-s3-guide](./lustre-hsm-s3-guide/)** | 开源 Lustre 通过 HSM (Estuary copytool) 归档到 S3 的完整部署指南（含源码补丁、systemd 自启） |
| **[fsx-lustre-efa-diag](./fsx-lustre-efa-diag/)** | FSx Lustre + EFA 一键诊断脚本 + 分层排障 SOP：四层自动检查（EFA设备/libfabric/LNet-Lustre/AWS基础设施），自动比对客户端 vs FSx AZ，定位 OST DISCONN / CREATE_AH err-22 / 内核漂移 |
| **[fsx-lustre-ai-training-checkpoint](./fsx-lustre-ai-training-checkpoint/)** | 大模型预训练 × FSx Lustre 实测：512 rank DCP checkpoint 写入（同步/异步、条带）、EFA vs ENA 单客户端吞吐、1600 进程元数据风暴与元数据 IOPS 扩容、故障恢复读放大（换拓扑 / DP 副本重复读） |
| **[fsx-lustre-efa-client-disconnect](./fsx-lustre-efa-client-disconnect/)** | 大规格 EFA FS（15 OSS）+ 大机型 EFA 客户端高并发写入断连（OST 全部 CONNECTING、fio D 状态）：错误信息、单变量排查、根因（单客户端并发 RPC = max_rpcs_in_flight × OST 数过高）与规避（`max_rpcs_in_flight=8`，48xl 写 46–64 GB/s） |
| **[fsx-ontap-storage-efficiency-scan](./fsx-ontap-storage-efficiency-scan/)** | FSx ONTAP Storage Efficiency 存量数据实测：SE 后开时 inline 只处理新写入，存量数据需手动 `volume efficiency start -scan-old-data true` 才压缩/去重（含命令速查 + 实测节省数据） |
| **[ACL_migration](./ACL_migration/)** | POSIX ACL → NFSv4 ACL 迁移工具：Lustre（POSIX ACL）迁到 FSx for NetApp ONTAP（NFSv4 ACL），支持所有权迁移、增量/断点续传、只迁目录、目录排除、多线程、SQLite 记录迁移状态（迁自 tzhu0704/ACL_migration，保留提交历史） |

### 📈 可观测性（Observability）
| 项目 | 内容 |
|------|------|
| **[node-exporter-ebsnvme](./node-exporter-ebsnvme/)** | 自研 Prometheus node_exporter collector，采集 EBS NVMe 详细性能统计（IOPS/吞吐/延迟直方图 + IOPS/吞吐限流时间）。已提交上游 prometheus/node_exporter |
| **[grafana-dashboards](./grafana-dashboards/)** | Disk Characteristics dashboard，集成 `node_ebs_*` 指标，可视化磁盘性能/饱和度/EBS 限流 |

### 🖥️ GPU / 分布式训练（Training）
| 项目 | 内容 |
|------|------|
| **[training-sample](./training-sample/)** | 8×H100 (p5.48xlarge) 上从零训练 ViT-Huge 632M 图像分类的极简样例（PyTorch DDP + HF Trainer，checkpoint 存 FSx Lustre）。36 行脚本 + 完整 README，含续训/混合精度/NCCL NVLS 说明 |
| **[gds-gpudirect-storage](./gds-gpudirect-storage/)** | FSx Lustre + GPUDirect Storage (GDS) 端到端搭建与验证（P5/8×H100 + EFA + 同 AZ FSx）：Capacity Block 申请、Base DLAMI、手动编译 nvidia-fs.ko、gdscheck/gdsio 验证；含"GDS 小规模吞吐反低于 CPU 路径"的实测发现与原因分析 |

### ☁️ 基础设施 & 样例
| 项目 | 内容 |
|------|------|
| **[aws-backup-tf](./aws-backup-tf/)** | 跨账号 AWS Backup 的 Terraform（management / member account） |

---

## Benchmark 工具怎么跑

1. 在本地跑脚本
2. 脚本在 AWS 里开 EC2 + 存储资源
3. 通过 **SSM** 在 EC2 上执行基准（无需 SSH）
4. HTML + JSON 报告下载到本地
5. **资源自动清理**（即使崩溃/中断也会清）

```bash
pip install boto3
cd s3-benchmark && python run_benchmark.py      # S3 基准
cd ebs-benchmark && python ebs-bench.py --region us-east-2   # EBS 基准
```

## 亮点主题
- **反直觉发现**：小文件密集场景下，NFS 类存储比本地 EBS 慢约 50 倍（元数据 round-trip 瓶颈，非带宽）
- **6PB Lustre 预训练存储 de-risk**：warmup 速率由 MDT 并行度决定（非 metadata IOPS）；单客户端吞吐 = OSS 数 × single-flow 上限
- **自建 Lustre HSM → S3**：开源 copytool 适配 Lustre 2.15.8 + SigV4 + restore 数据修复
- **EBS NVMe 可观测性**：直接从 NVMe log page 读卷级 IOPS/吞吐限流信号，接入 Prometheus
- **训练存储实战**：8×H100 分布式训练用 FSx Lustre 存 checkpoint；踩坑教训——Lustre 静默掉载会让 checkpoint 回退写根盘并撑爆（用 `stat -f` 校验挂载）
- **EFA Lustre 排障方法论**：EFA 客户端必须与 FSx 同 AZ（跨 AZ → CREATE_AH err-22 → OST 全 DISCONN）；一次只改一个变量；OST 状态看 `ost_server_uuid` 非 `lnetctl peer state`

## 前提
- Python 3.8+ / `boto3`
- AWS 凭证（benchmark 工具需较高权限）

## License
MIT
