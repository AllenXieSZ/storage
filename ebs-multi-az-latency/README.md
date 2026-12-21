# EBS Multi-AZ 卷写延迟实测：单 AZ vs Multi-AZ，以及跨 AZ 网络往返延迟

> 测试日期：2026-12-20 ~ 2026-12-21，区域 us-east-2（Ohio）
> 参考文档：[Amazon EBS Multi-AZ volumes](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-multi-az-volumes.html)

## 一句话结论

- **Multi-AZ gp3 写延迟约 1.87ms，单 AZ gp3 约 0.88ms，多出来约 0.99ms。**
- 这 0.99ms 基本就是两个 AZ 之间的网络往返。AWS Network Manager 查到 use2-az3 ↔ use2-az1 的 P50 往返延迟是 **1.0ms**，两边吻合。
- **最高写 IOPS 是 3000**，等于卷配置的上限。按文档公式“写 IOPS ≈ 队列深度 ÷ 写延迟”，队列深度 8 时就打满了。
- 单队列时写 IOPS 从约 1130 降到约 530，差不多减半。像 MySQL redo 这种串行 fsync 写，每次提交大约多 1ms。

---

## 1. 背景：Multi-AZ 卷的写延迟由什么组成

Multi-AZ 卷在同一 Region 的两个 AZ 之间**同步复制**。每次写入要等 active 副本和 standby 副本都写成功，EBS 才向应用返回完成，所以 RPO = 0。读请求只走 active 副本。

官方文档对延迟的描述：

> Multi-AZ 卷的写延迟 ≈ 同规格单 AZ 卷的写延迟 + active 与 standby AZ 之间的网络往返 + 少量复制开销。读延迟与单 AZ 卷相当。

所以：

```
Multi-AZ 写延迟 − 单 AZ 写延迟 ≈ 跨 AZ 网络往返（RTT） + 复制开销
```

文档里的例子：io2 单 AZ 平均写延迟 < 500µs，AZ 间 P50 往返 400µs，估算 Multi-AZ 写延迟 ≥ 900µs。

**写 IOPS 上限**：最高可达写 IOPS ≈ 队列深度 ÷ 写延迟，同时受卷配置 IOPS 和实例 EBS 能力中较小者限制。文档的例子是：900µs 写延迟下要跑 10000 写 IOPS，队列深度至少要 9。

---

## 2. 怎么查跨 AZ 网络延迟

用 **AWS Network Manager → Infrastructure Performance** 可以查到 AWS 官方测量的 AZ 间 P50 往返延迟。注意同一 Region 里不同 AZ 对之间的延迟并不相同。

**控制台**：Network Manager → Infrastructure Performance → 选 Region 和 AZ 对。

**CLI**（下面就是本次实际用的命令）：

```bash
aws ec2 get-aws-network-performance-data --region us-east-2 \
  --start-time 2026-12-20T21:00:00Z --end-time 2026-12-21T00:00:00Z \
  --data-queries \
    Id=q1,Source=use2-az3,Destination=use2-az1,Metric=aggregate-latency,Statistic=p50,Period=five-minutes \
    Id=q2,Source=use2-az1,Destination=use2-az3,Metric=aggregate-latency,Statistic=p50,Period=five-minutes
```

- `Source` / `Destination` 要填 **AZ ID**（如 `use2-az3`），不是 AZ 名（如 `us-east-2c`）。不同账号的 AZ 名可能映射到不同的物理 AZ，AZ ID 才是一致的。
- 查 AZ 名和 AZ ID 的对应关系：`aws ec2 describe-availability-zones --region us-east-2 --query 'AvailabilityZones[].[ZoneName,ZoneId]' --output table`

**本次查询结果**：

| AZ 对 | 时间窗口 | 采样点（5 分钟） | P50 往返延迟 |
|---|---|---|---|
| use2-az3 → use2-az1（us-east-2c → 2a） | 最近 3 小时 | 35 | 0.9985 ~ 1.0 ms |
| use2-az1 → use2-az3 | 最近 3 小时 | 35 | 0.9985 ~ 1.0 ms |
| use2-az3 → use2-az1（第二轮测试时） | 最近 1 小时 | 11 | 0.999 ~ 1.001 ms |

> 建议：建 Multi-AZ 卷之前，先用这个 API 比较 Region 内各对 AZ 的往返延迟，挑最低的一对作 active/standby。

---

## 3. 测试环境

| 项目 | 配置 |
|---|---|
| 实例 | c6i.xlarge（4 vCPU），Amazon Linux 2，us-east-2c（use2-az3） |
| Multi-AZ 卷 | gp3，100 GiB，3000 IOPS / 125 MiB/s，`multi-az-1`；**active = us-east-2c，standby = us-east-2a（use2-az1）** |
| 单 AZ 对照卷 | gp3，100 GiB，3000 IOPS / 125 MiB/s，us-east-2c（每轮临时新建，测完删除） |
| fio | 2.14，libaio，`direct=1`，`randwrite`，裸设备，每组 60 秒 + 5 秒 ramp |
| 卷状态 | 测试前 `ReplicationDataState=in-sync`，`FailoverReadiness=ready` |

**测前检查**：
- active AZ 已经在实例所在的 us-east-2c，**不需要 failover**。如果 active 不在本实例 AZ，需要先调用 `FailoverVolumes`。
- 实例 load 约 60，原因是 node_exporter 的 ebsnvme 采集器卡在 D 状态，CPU 98% 空闲、磁盘 IO 为 0。为排除干扰，**重启实例后又测了一轮**，结果一致。
- 重启后 NVMe 设备名会变（这次从 nvme9n1 变成 nvme6n1），脚本一律**按卷 ID（serial）定位设备**。

```bash
# 查卷的 multi-AZ 状态
aws ec2 describe-volume-status --region us-east-2 --volume-ids <VOL_ID> \
  --query 'VolumeStatuses[0].[AvailabilityZone,MultiAvailabilityZoneStatusDetails]'
# 设备 serial 和卷 ID 的对应（serial = 去掉连字符的卷 ID）
for s in /sys/block/nvme*n1; do echo $(basename $s) $(tr -d ' ' < $s/device/serial); done
```

---

## 4. 测试结果

### 4.1 Multi-AZ 卷：队列深度扫描（写延迟与最高写 IOPS）

`bs=4k`（另加 16k QD1），`randwrite`，单位 µs。

| 用例 | 重启前 IOPS | 重启前 avg / p50 / p99 / p99.9 | 重启后 IOPS | 重启后 avg / p50 / p99 / p99.9 |
|---|---|---|---|---|
| 4k QD1 | 532 | 1871 / 1864 / 1960 / 8032 | 531 | 1873 / 1864 / 1960 / 7968 |
| 16k QD1 | 500 | 1989 / 1976 / 2096 / 8896 | 502 | 1978 / 1976 / 2096 / 6624 |
| 4k QD2 | 1055 | 1888 / 1864 / 2096 / 8160 | 1064 | 1873 / 1864 / 2008 / 7520 |
| 4k QD4 | 2107 | 1893 / 1880 / 2128 / 9280 | 2123 | 1879 / 1880 / 2008 / 7392 |
| **4k QD8** | **2998** | 2659 / 2672 / 3280 / 9280 | **2998** | 2660 / 2672 / 2864 / 9408 |
| 4k QD16 | 2998 | 5328 / 5344 / 7328 / 12096 | 2998 | 5329 / 5344 / 7328 / 10560 |
| 4k QD32 | 2998 | 10665 / 10688 / 16064 / 19840 | 2998 | 10667 / 10688 / 15936 / 19072 |
| 4k QD64 | 2997 | 21331 / 21376 / 30592 / 36096 | 2997 | 21257 / 21120 / 30336 / 37120 |

解读：
- **写延迟约 1.87ms**（4k QD1），重启前后几乎一样。
- QD2 时 2 ÷ 1.873ms ≈ 1068，实测 1064；QD4 时 4 ÷ 1.879ms ≈ 2129，实测 2123。**完全符合文档公式。**
- 打满 3000 需要的队列深度约为 3000 × 1.87ms ≈ 5.6，所以 **QD8 就到上限**。再加队列深度 IOPS 不变，延迟 ≈ 队列深度 ÷ 3000，全是排队时间。

### 4.2 单 AZ vs Multi-AZ 对照（两轮，同一实例、同参数、交替运行）

单位 µs。

| 轮次 | 用例 | 单 AZ avg / p50 / p99 | Multi-AZ avg / p50 / p99 | **差值（avg）** |
|---|---|---|---|---|
| 第 1 轮 | 4k QD1 r1 | 879 / 876 / 1048 | 1871 / 1864 / 1960 | **992** |
| 第 1 轮 | 4k QD1 r2 | 882 / 884 / 980 | 1877 / 1864 / 1992 | **995** |
| 第 1 轮 | 16k QD1 r1 | 985 / 980 / 1096 | 1978 / 1976 / 2064 | **993** |
| 第 1 轮 | 16k QD1 r2 | 989 / 988 / 1080 | 1983 / 1976 / 2096 | **994** |
| 第 2 轮 | 4k QD1 r1 | 876 / 860 / 948 | 1871 / 1864 / 1960 | **995** |
| 第 2 轮 | 4k QD1 r2 | 880 / 860 / 956 | 1877 / 1864 / 2008 | **997** |
| 第 2 轮 | 16k QD1 r1 | 985 / 980 / 1064 | 1977 / 1976 / 2064 | **992** |
| 第 2 轮 | 16k QD1 r2 | 992 / 980 / 1096 | 1985 / 1976 / 2096 | **993** |
| 两轮 | 4k QD8 IOPS | 2998 | 2998 | 都受 3000 配额限制 |

| 指标 | 单 AZ | Multi-AZ |
|---|---|---|
| 4k QD1 写延迟 | ~0.88 ms | ~1.87 ms |
| 16k QD1 写延迟 | ~0.99 ms | ~1.98 ms |
| 4k QD1 IOPS | ~1125–1133 | ~530–532 |
| 4k QD8 IOPS | 2998（打满） | 2998（打满） |

### 4.3 跨 AZ 往返延迟估算

| 方法 | 结果 |
|---|---|
| fio 实测：Multi-AZ − 单 AZ（8 组 avg 差值） | **992 ~ 997 µs** |
| Network Manager P50（use2-az3 ↔ use2-az1） | **0.9985 ~ 1.001 ms** |

- 差值与 IO 大小无关（4k 和 16k 一样），说明是一个固定的网络往返开销。
- 实测差值与 Network Manager P50 几乎相等，**复制开销小到测不出来**（推测在 10µs 量级以内，未单独验证）。
- **结论：us-east-2c ↔ us-east-2a 的跨 AZ 往返约 1.0ms，它就是 Multi-AZ 写延迟增量的主体。**

### 4.4 对应用的影响

- **对延迟敏感的串行写**（MySQL redo fsync、WAL、单线程日志）：每次提交多约 1ms，单线程写 IOPS 约减半。
- **高并发写**：只要队列深度够（≥ 配置 IOPS × 写延迟），仍然能打满配置 IOPS，额外延迟被并发掩盖。
- 文档提醒：Network Manager 给的是 P50，实际写延迟会波动（本测试 QD1 的 p99.9 在 2.6 ~ 9ms）。上生产前要用代表性负载压测，并按高于压测结果的延迟设计。

---

## 5. 复现命令

每组 fio 命令：

```bash
fio --name=<NAME> --filename=/dev/nvmeXn1 --direct=1 --ioengine=libaio --rw=randwrite \
  --time_based --runtime=60 --ramp_time=5 --group_reporting \
  --percentile_list=50:90:99:99.9:99.99 --output-format=json --output=<NAME>.json \
  --bs=<4k|16k> --iodepth=<1|2|4|8|16|32|64> --numjobs=1
```

脚本：
- [`fio_maz_qd_sweep.sh`](./fio_maz_qd_sweep.sh)：Multi-AZ 卷队列深度扫描（QD1 ~ 64）
- [`fio_saz_vs_maz.sh`](./fio_saz_vs_maz.sh)：单 AZ / Multi-AZ 交替对照（按 serial 定位设备，拒绝在有文件系统的盘上运行）

> ⚠️ 脚本直接写裸设备，会覆盖盘上数据，只能用在空的测试卷上。

单 AZ 对照卷的创建和清理：

```bash
aws ec2 create-volume --region us-east-2 --availability-zone us-east-2c \
  --volume-type gp3 --size 100 --iops 3000 --throughput 125
aws ec2 attach-volume --region us-east-2 --volume-id <VOL> --instance-id <INSTANCE> --device /dev/sdn
# 测完
aws ec2 detach-volume --region us-east-2 --volume-id <VOL>
aws ec2 delete-volume --region us-east-2 --volume-id <VOL>
```

如果 active AZ 不在测试实例所在 AZ，先 failover：

```bash
aws ec2 failover-volumes --region us-east-2 --volume-ids <MULTI_AZ_VOL>   # 会真的执行 failover，DryRun 只检查权限
aws ec2 describe-volumes --region us-east-2 --volume-ids <MULTI_AZ_VOL> \
  --query 'Volumes[0].[AvailabilityZone,MultiAvailabilityZoneConfiguration]'   # 确认 active/standby 已互换
```

---

## 6. Multi-AZ 卷的限制与注意事项（摘自官方文档 Considerations and limitations 等章节）

**支持范围**
- 只支持 **gp3** 和 **io2**，系统盘和数据盘都可以。
- 支持大多数 Nitro 实例，**不支持 `p6e-gb300`**。单实例最多挂 64 个 Multi-AZ 卷（同时受实例挂卷上限约束）。
- **不可用的 Region**：US West (N. California)、Middle East (Bahrain)、Middle East (UAE)、所有 GovCloud (US)、中国区。

**创建与转换**
- 只能在**创建时**启用 Multi-AZ（`CreateVolume`，或 `RunInstances` 的 block device mapping），不能用 `ModifyVolume` 原地转换。单 AZ 卷要改成 Multi-AZ，只能先打快照再从快照创建。
- **不能**从 Multi-AZ 转回单 AZ。Elastic Volumes 只能在 gp3 和 io2 之间改类型。
- 快照和 AMI **不保留** Multi-AZ 配置，从它们恢复默认是单 AZ。
- 从快照创建并使用 Provisioned Rate 初始化时，初始化期间写延迟会更高（gp3 尤其明显）。

**不支持的功能**
- Multi-Attach、NVMe reservations
- Fast Snapshot Restore（FSR）、Copy volume
- EC2 Managed instances、Auto Scaling groups、Spot 实例
- AWS Fault Injection Service（FIS）
- `CreateReplaceRootVolumeTask`
- 挂着 Multi-AZ 卷时**不能改实例类型**（`ModifyInstanceAttribute`），要先 detach 再改再 attach。

**性能**
- 写延迟 = 单 AZ 写延迟 + AZ 间往返 + 少量开销，读延迟与单 AZ 相当。
- 一个 IOPS 设置（gp3 还有一个吞吐设置）**读写共用**，要按读写合计的峰值配置。
- 单卷不够时可以条带化多个 Multi-AZ 卷。此时所有卷要用**同一个 standby AZ**，并用实例级 failover 一起切换。

**Failover**
- **不会自动 failover**，要手动调用 `FailoverVolumes`。设计目标是 99% 的情况下 10 秒内完成。
- `FailoverVolumes` 的 `DryRun` **只检查权限，不检查是否就绪**，调用就会真的切换。
- standby 落后时（`out-of-sync` / `catching-up`）会被拒绝（`FailoverNotReady`）。
- standby 实例可以提前挂上卷，但在 failover 之前不能读写，也不能 mount。
- standby 侧出问题时卷仍可用，但切换到 `out-of-sync` 的过程中 I/O **可能暂停约 60 秒**。
- 重建或追平 standby 是 best-effort：首个 1 TiB 最多约 6 小时，之后每 TiB 约 1.2 小时，16 TiB 以上最多约 24 小时。

**更换 standby AZ**
- 用 `ModifyVolume` 修改，需要先 detach standby 实例（或设置 `ForceDetachStandby`）。复制期间不能 failover（`FailoverNotAllowed`），并且按复制的数据量**收费**。
- 新 AZ 要有 EBS 容量，failover 后的 EC2 容量也要提前规划（建议用 On-Demand Capacity Reservation）。

**快照与备份**
- 快照只从 active 副本创建。`CreateSnapshots` / `CreateImage` 要对**当前 active AZ 的实例**调用，否则报 `InstanceVolumeActiveAvailabilityZoneMismatch`。
- failover 进行中快照会报 `VolumeFailoverInProgress`，这个错误可以重试。
- DLM 有专门的 `MultiAvailabilityZone` 策略：每 15 分钟打一次快照，只保留最新一份。

**Windows 系统盘**
- 使用 EC2Launch v1 的实例，failover 后访问不到 IMDS，SSM Agent 和 CloudWatch Agent 起不来。需要提前配置 `-SchedulePerBoot`。EC2Launch v2 不受影响。
