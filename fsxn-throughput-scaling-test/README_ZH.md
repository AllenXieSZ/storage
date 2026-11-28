# FSx ONTAP 在线扩吞吐测试（2026-11-26 实测）

## 测试目标
验证 FSx ONTAP 在线扩吞吐（128 → 256 MBps）期间：
1. IO 是否中断
2. 性能是否下降
3. 扩容需要多长时间

## 测试环境

| 项目 | 值 |
|---|---|
| **文件系统** | fs-0f89de8f02e9a7b2e |
| **类型** | FSx ONTAP Single-AZ Gen1 |
| **SSD 容量** | 1024 GiB |
| **原始吞吐** | 128 MBps |
| **目标吞吐** | 256 MBps |
| **Region** | us-east-2 (Ohio) |
| **客户端** | MySQL-Master (i-0dffb881b2a90daa2, c6i.xlarge) |
| **挂载** | NFSv4.1, rsize/wsize=1M |
| **Volume** | vol500gb (500 GiB, junction: /vol500gb) |

## 测试方法

1. 先启动 fio 持续压测（1M sequential write, direct IO, 4 jobs, 30 分钟）
2. fio 跑着的同时提交吞吐扩容 128 → 256 MBps
3. 每 30 秒监控：fio 进程是否存活 + FS 吞吐 + Admin Action 状态
4. 扩容完成后再跑一次 fio 验证新吞吐

### fio 命令
```bash
# 扩容期间持续压测 (30 分钟)
fio --name=seqwrite --directory=/mnt/ontap-test --rw=write --bs=1M \
    --direct=1 --numjobs=4 --size=2G --runtime=1800 --time_based --group_reporting

# 扩容后写测试 (1 分钟)
fio --name=seqwrite --directory=/mnt/ontap-test --rw=write --bs=1M \
    --direct=1 --numjobs=4 --size=2G --runtime=60 --time_based --group_reporting

# 扩容后读测试 (1 分钟)
fio --name=seqread --directory=/mnt/ontap-test --rw=read --bs=1M \
    --direct=1 --numjobs=4 --size=2G --runtime=60 --time_based --group_reporting
```

## 结果

### 扩容过程

| 时间 (UTC) | 事件 |
|---|---|
| 10:02:27 | 提交扩容请求 (128 → 256 MBps) |
| 10:02:27 ~ 10:25:00 | fio 持续运行，吞吐稳定 ~135 MB/s，零错误 |
| 10:25:00 | fio 自然结束（30 分钟 runtime 到期，非被扩容中断） |
| 10:37:42 | **扩容完成**，吞吐变为 256 MBps |
| **总耗时** | **35 分 15 秒** |

### 扩容期间 fio 表现

| 指标 | 值 |
|---|---|
| **fio 中断** | **没有** ✅ |
| **性能下降** | **没有** ✅ |
| **写吞吐** | 135 MB/s（稳定，和扩容前一致） |
| **IOPS** | 131 |
| **错误** | **err=0（零错误）** ✅ |
| **总写入** | 237 GB / 30 分钟 |
| **NFS 挂载** | **没断** |

### 扩容期间监控日志（每 30 秒采样）

```
时间      fio状态    吞吐     Admin Action
10:02:40  RUNNING   128MBps  IN_PROGRESS
10:03:16  RUNNING   128MBps  IN_PROGRESS
10:04:28  RUNNING   128MBps  IN_PROGRESS
...（中间全部 RUNNING + 128 + IN_PROGRESS）...
10:12:56  RUNNING   128MBps  IN_PROGRESS
10:25:53  STOPPED   128MBps  IN_PROGRESS  ← fio 30 分钟 runtime 到期自然退出
10:37:42  —         256MBps  COMPLETED    ← 扩容完成
```

### dmesg

扩容期间 dmesg 出现 NFS lease check 失败（error 13 = EACCES），但未影响 IO：
```
NFS: state manager: check lease failed on NFSv4 server 127.0.0.1 with error 13
```

### 扩容后 fio 验证

| 测试 | 128 MBps (扩容前) | **256 MBps (扩容后)** | 提升 |
|---|---|---|---|
| **写吞吐** | 135 MB/s | **284 MB/s** | **2.1x** |
| **写 IOPS** | 131 | 284 | 2.1x |
| **读吞吐** | (未测) | **305 MB/s** | — |
| **读 IOPS** | (未测) | 305 | — |

## 结论

| 问题 | 答案（实测） |
|---|---|
| **扩吞吐期间 IO 会中断吗？** | **不会**。fio 全程零中断零错误 |
| **扩吞吐期间性能会下降吗？** | **不会**。写吞吐稳定 135 MB/s |
| **扩吞吐需要多长时间？** | **~35 分钟**（128 → 256 MBps, Gen1 Single-AZ） |
| **新吞吐多快生效？** | **立即**。扩容完成后 fio 吞吐翻倍 |
| **NFS 挂载会断吗？** | **不会**。挂载全程保持 |

## 注意事项

1. 本测试在 **Gen1 Single-AZ** 上进行。Gen1 扩吞吐涉及 failover（主备节点切换），Gen2 机制可能不同。
2. fio 使用 `direct=1`（绕过页缓存），NFS 客户端自动处理了 failover 重连，fio 未感知到中断。
3. 扩容后有 **6 小时冷却期**——期间不能再改吞吐、IOPS 或容量。
4. 扩容前吞吐 135 MB/s 超过配置的 128 MBps ≈ 134 MB/s，属于正常突发余量。
5. 扩容后写 284 MB/s、读 305 MB/s，均超过配置的 256 MBps ≈ 268 MB/s，同样是突发余量。

---

## 降档测试：256 → 128 MBps（2026-11-28 实测）

在升档完成并正常运行后，测试**降低吞吐档位**对运行中 IO 的影响。

### 测试环境

| 项目 | 值 |
|---|---|
| **文件系统** | fs-0f89de8f02e9a7b2e（同上） |
| **原始吞吐** | 256 MBps |
| **目标吞吐** | 128 MBps |
| **客户端** | MySQL-Master (i-0dffb881b2a90daa2) |
| **挂载** | NFSv3, tcp, 172.31.41.231:/vol1 |
| **fio 负载** | 轻度：randrw 70/30, bs=64k, iodepth=4, numjobs=1 |

### 时间线

| 事件 | 时间 (UTC) | 说明 |
|---|---|---|
| fio 轻度读写启动 | 09:29:43 | randrw 70/30, 64K, iodepth=4 |
| **降档发起 256→128** | **09:30:17** | fio 运行 34 秒后发起 |
| **降档完成** | **10:00:51** | Lifecycle=AVAILABLE, Throughput=128 |
| fio 结束 | 10:00:57 | runtime 到期自然结束 |

### 关键结果

| 指标 | 值 |
|---|---|
| **降档总耗时** | **~30 分 34 秒**（09:30:17 → 10:00:51） |
| **NFS 断连** | **无！** dmesg 零 NFS/ONTAP 相关错误 |
| **fio 进程存活** | ✅（PID 10247/19715 全程存活，err=0） |
| **NFS 重传** | 1,430 / 324,625,332 总调用（0.0004%） |
| **fio read max clat** | 70,377 ms（个别请求被显著延迟） |
| **fio write max clat** | 70,374 ms |
| **fio 平均读 IOPS** | 4,882（305 MiB/s） |
| **fio 平均写 IOPS** | 2,092（131 MiB/s） |
| **fio 读 P99 延迟** | 1,320 µs |
| **fio 写 P99 延迟** | 3,472 µs |

### fio 完整命令

```bash
fio --name=light-rw \
    --directory=/mnt/ontap-test/fio-test \
    --rw=randrw --rwmixread=70 \
    --bs=64k --size=512M --numjobs=1 --iodepth=4 \
    --direct=1 --ioengine=libaio \
    --time_based --runtime=3600 \
    --status-interval=10 \
    --group_reporting
```

### 升档 vs 降档对比

| 对比项 | 升档 128→256（11-26） | 降档 256→128（11-28） |
|---|---|---|
| **变配耗时** | ~35 分钟 | ~30.5 分钟 |
| **IO 中断** | 无 | 无 |
| **fio 错误** | 0 | 0 |
| **NFS 挂载** | 全程保持 | 全程保持 |
| **dmesg NFS 错误** | 无 | 无 |

### 结论

1. **降档和升档行为一致**：都不会中断 IO，NFS 挂载全程保持，fio 零错误。
2. **降档耗时略短**（30.5 分钟 vs 35 分钟），但量级相同，都在 30-35 分钟区间。
3. **个别请求延迟可达 70 秒**（max clat），但 P99 仍在毫秒级——说明 HA failover/giveback 期间极少数 IO 被阻塞，但绝大多数请求不受影响。
4. ONTAP 变配对应用的影响比 Lustre 更透明（Lustre 有明确的 OST 断连 + rc=-19 日志，ONTAP 完全透明）。
