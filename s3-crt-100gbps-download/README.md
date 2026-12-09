# S3 大文件下载吞吐测试 —— 打满 100Gbps 网卡（Rust / Java / Go / Python 对比）

测试从 Amazon S3 下载单个 **100GB** 大对象的吞吐极限，横向对比 **Rust / Java / Go / Python** 四种语言（Python 含多线程/多进程/awscrt 三种方式），找出打满 100Gbps 网卡的关键因素。

- **区域**: us-east-2 (Ohio)
- **测试对象**: 一个 100GB 对象（随机数据，S3 不压缩）
- **测试日期**: 2026-08-07
- **场景**: 模拟 AI checkpoint 从 S3 加载（数据读进内存，body 丢弃，纯测 S3→内存传输，不落盘）
- **策略**: 所有实现统一用「手动 byte-range 分片 + 高并发」，公平对比

> 🔒 代码中的 bucket / key **不含真实名称**，统一从环境变量读取（`S3_BUCKET` / `S3_KEY` / `AWS_REGION`），默认占位符 `YOUR_BUCKET`。凭证走 EC2 IAM role，代码无任何 AK/SK。

## 机器配置

| 项 | 配置 |
|----|------|
| 实例类型 | **i7i.48xlarge** |
| vCPU / 内存 | 192 vCPU / 1488 GiB RAM |
| 网卡 | **Up to 100 Gigabit** |
| OS | Amazon Linux 2023 (kernel 6.1) |
| Rust | 1.97 / aws-sdk-s3 1.x（默认 hyper HTTP） |
| Java | Corretto 17 / AWS SDK v2 (s3 2.32.6 + apache-client) |
| Go | 1.25 / aws-sdk-go-v2 |
| Python | 3.9 / boto3 1.42 + awscrt 0.31 |

## 核心结果

![charts](s3_download_throughput_charts.png)

### 🏁 五方案排名（单机 100GB 下载峰值）

| 方案 | 最佳配置 | 峰值吞吐 | 打满 100G? |
|------|---------|---------|-----------|
| 🥇 **Rust** (aws-sdk-s3 + tokio) | 16MB × 256 | **96.3 Gbps (12.0 GB/s)** | ✅ |
| 🥈 **Java** (SDK v2 + 线程池) | 16MB × 256 | **95.1 Gbps (11.9 GB/s)** | ✅ |
| 🥉 **Go** (aws-sdk-go-v2 + goroutine) | 8MB × 512 | **84.2 Gbps (10.5 GB/s)** | ✅ 接近 |
| Python **awscrt** (单 client) | target 50G | 53.8 Gbps (6.7 GB/s) | ❌ |
| Python **多进程** | 16MB × 128 | 50.8 Gbps (6.4 GB/s) | ❌ |
| Python **多线程** | 8MB × 256 | 4.8 Gbps (0.6 GB/s) | ❌❌ GIL |

### 各语言并发扫描明细

**Rust**（part=8/16MB × concurrency 64~256）：256 并发达 94.8~96.3 Gbps
**Go**：128→73.5 / 256→76.0 / 512→84.2 Gbps
**Java**：128→49.0 / 256→85.2~95.1 / 512→88.2 Gbps
**Python 多线程**：128→4.7 / 256→4.8 / 512→4.6 Gbps（GIL 锁死，加并发无效）
**Python 多进程**：64→33.8 / 128→50.8 / 192→30.0 Gbps

## 核心结论

1. **并发度是打满带宽的决定因素**（不是 chunk 大小、不是某个特定语言）：无 GIL 语言把 in-flight 的 byte-range GET 拉到 256~512，就能逼近/打满 100Gbps。

2. **Rust ≈ Java（95-96 Gbps）并列第一，都能打满 100G 网卡**；Go 84 Gbps 也很接近（连接池/HTTP2 调优后应更高）。**语言本身不是瓶颈。**

3. **只有 Python 打不满**：
   - **多线程**：被 **GIL** 死死锁在 ~5 Gbps，256/512 并发完全无效（响应字节流迭代/拷贝在 GIL 下串行化）。
   - **多进程**：绕开 GIL 到 ~51 Gbps，但进程 fork/序列化/独立连接池开销让它到不了满速。
   - **awscrt**：底层是 C 库并行，但 `throughput_target_gbps` 驱动的调度不够激进 + Python 回调开销，封顶 ~54 Gbps。
   - **Python 单机的天花板约 50-54 Gbps（网卡的一半）。**

4. **共性最优参数：16MB part + 256 并发**；part 太小(8MB)略逊，但并发拉到 512 也能补回。

## 实践建议（AI checkpoint / 大文件从 S3 加载）

- **要吃满 100G 网卡，用 Rust / Java / Go 写加载器，手动开 256+ 路 byte-range 并发**。
- **Java 表现意外地好（和 Rust 打平）**，对已有 JVM 技术栈的团队最友好。
- **别用纯 Python 单进程**——多线程 GIL 死路，多进程/awscrt 顶到 ~50 Gbps。50Gbps 够用的话 Python 也能接受。
- 下载目标设内存/流可省一次磁盘往返；100GB 对象需 < 实例内存才能整份驻留。

## 目录结构

```
rust/       Rust 实现 (aws-sdk-s3 + tokio)
java/       Java 实现 (AWS SDK v2 + 线程池, Maven)
go/         Go 实现 (aws-sdk-go-v2 + goroutine)
python/     Python 实现 (boto3 多线程/多进程) — 见 s3_download.py threads|procs
gen_charts.py                        图表生成脚本
s3_download_throughput_charts.png    结果图表
```

## 复现

```bash
export S3_BUCKET=your-bucket S3_KEY=ckpt-bench/ckpt_100g.bin AWS_REGION=us-east-2
# Rust
cd rust && cargo build --release && ./target/release/s3crt
# Java
cd java && mvn -q package && java -Xmx8g -jar target/s3java.jar
# Go
cd go && go mod init s3go && go get github.com/aws/aws-sdk-go-v2/config github.com/aws/aws-sdk-go-v2/service/s3 && go build -o s3go . && ./s3go
# Python
cd python && python3 s3_download.py threads   # 多线程(GIL)
              python3 s3_download.py procs     # 多进程(绕GIL)
```

> 实例（i7i.48xlarge）+ S3 测试对象测完已清理。凭证走 EC2 IAM role，代码无任何硬编码密钥/真实 bucket 名。

## 附录：AWS CRT（Common Runtime）依赖架构

Python 方案里的 **awscrt** 以及各语言 SDK 的高性能传输底座，都建立在 AWS CRT（Common Runtime）这套 C 库之上。其中 **aws-c-s3** 负责 S3 的并行分片/自动多连接传输，是打满带宽的关键组件；下层依赖 `aws-c-http` / `aws-c-io` / `s2n`（TLS）/ `aws-c-common` 等。各语言（Rust/Java/Go/Python）通过 CRT Bindings 复用同一套 C 实现。

![AWS CRT 依赖架构](aws-crt-dependency-architecture.jpg)

---

## 附录2：小文件读取吞吐对比 —— S3 SDK vs Mountpoint-S3（2026-12-09 实测）

前面测的是**单个 100GB 大文件**的下载吞吐极限。实际场景中还有一种常见模式：**大量小文件并发读取**（如推理时加载大量配置/特征文件、数据湖中读取大量 Parquet 分片等）。

这里补充一组测试：**2000 个 4MB 文件（共 7.8 GB）**，对比 S3 SDK 直读 vs Mountpoint-S3（FUSE 挂载后 POSIX read），看不同语言/方法的吞吐差异。

### 测试环境

| 项 | 配置 |
|----|------|
| 实例类型 | **c6i.2xlarge** |
| vCPU / 内存 | 8 vCPU / 16 GiB RAM |
| 网卡 | **Up to 12.5 Gbps**（~1526 MB/s） |
| OS | Amazon Linux 2023 |
| Java | Corretto 17 / AWS SDK v2 (s3 2.32.6 + apache-client) |
| Python | 3.9 / boto3 1.42.97 + awscrt 0.37.0 |
| Mountpoint | mount-s3 1.25.0（`--read-only`，默认配置） |
| 测试数据 | 2000 个 4MB 随机文件，同一 prefix 下（`testdata/`） |
| 读取方式 | 全量读入内存，不落盘（纯测 S3→内存传输） |

### 结果总览

#### Java SDK vs Mountpoint

| 线程数 | Java SDK | Mountpoint | SDK/Mount |
|--------|----------|------------|-----------|
| 16 | 855 MB/s (6.7 Gbps) | 287 MB/s (2.2 Gbps) | 3.0x |
| **32** | **1466 MB/s (11.5 Gbps)** | 298 MB/s (2.3 Gbps) | **4.9x** |
| 64 | 1421 MB/s (11.1 Gbps) | 293 MB/s (2.3 Gbps) | 4.8x |
| 128 | 1418 MB/s (11.1 Gbps) | 293 MB/s (2.3 Gbps) | 4.8x |
| 256 | 1430 MB/s (11.2 Gbps) | 300 MB/s (2.3 Gbps) | 4.8x |

**Java SDK 32 线程即打满 12.5 Gbps 网卡（11.5 Gbps = 92% 线速）。**

#### Python boto3 vanilla vs CRT Transfer vs Mountpoint

| 线程数 | boto3 vanilla | CRT Transfer | Mountpoint | CRT/vanilla |
|--------|--------------|--------------|------------|-------------|
| 16 | 535 MB/s (4.2 Gbps) | 319 MB/s (2.5 Gbps) | 293 MB/s (2.3 Gbps) | 0.60x |
| 32 | 535 MB/s (4.2 Gbps) | 301 MB/s (2.4 Gbps) | 298 MB/s (2.3 Gbps) | 0.56x |
| 64 | 517 MB/s (4.0 Gbps) | 269 MB/s (2.1 Gbps) | 295 MB/s (2.3 Gbps) | 0.52x |
| 128 | 480 MB/s (3.7 Gbps) | 263 MB/s (2.0 Gbps) | 290 MB/s (2.3 Gbps) | 0.55x |

**Python CRT Transfer 在小文件场景反而比 vanilla 慢 40-48%，甚至不如 Mountpoint。**

### 五种方法排名（c6i.2xlarge, 2000 x 4MB）

| 排名 | 方法 | 最佳吞吐 | 打满 12.5G? | 瓶颈 |
|------|------|---------|------------|------|
| 🥇 | **Java SDK 32 线程** | **1466 MB/s (11.5 Gbps)** | ✅ 92% | 网卡 |
| 🥈 | Python boto3 vanilla 16 线程 | 535 MB/s (4.2 Gbps) | ❌ 34% | GIL |
| 🥉 | Python CRT Transfer 16 线程 | 319 MB/s (2.5 Gbps) | ❌ 20% | CRT 小文件调度开销 |
| 4 | Mountpoint (任何语言/线程) | ~300 MB/s (2.3 Gbps) | ❌ 19% | FUSE |
| 5 | Python 加线程(32-128) | 480-535 MB/s | ❌ | GIL 饱和，加线程无效 |

### 关键结论

1. **Java 无 GIL，线程翻倍吞吐真的翻倍**：16→32 线程从 855→1466 MB/s（+71%），直到打满网卡。Python 16 线程就到顶（GIL），翻倍到 128 线程反而更慢。

2. **Mountpoint ~300 MB/s 天花板与客户端语言无关**：Java 读 Mountpoint 也是 ~300 MB/s，Python 读也是 ~300 MB/s。瓶颈在 FUSE 内核模块的用户态↔内核态上下文切换，不在调用方。

3. **CRT Transfer Manager 对小文件反而更慢**（比 vanilla 慢 40-48%）：CRT 是为大文件分片并行下载设计的；对 4MB 小文件，每个文件都要经过 C→Python 回调 + 连接池调度器 + multipart 判断逻辑，这些开销占比反而高于直接 `get_object().read()` 的简单路径。

4. **Python `get_object().read()` 对小文件是最优 Python 方案**：一个 HTTP GET 拿完整个 4MB，连接池简单复用，没有分片/回调开销。但被 GIL 封顶在 ~535 MB/s。

5. **大文件 vs 小文件，最优方案不同**：
   - **大文件（100MB+）**：CRT / 手动分片并行 >> vanilla（CRT 有优势）
   - **小文件（<10MB）**：vanilla `get_object()` > CRT Transfer（CRT 反而是累赘）
   - **两种场景**：Java/Rust/Go 都能打满网卡，Python 都打不满

### Mountpoint-S3 的 ~300 MB/s 瓶颈分析

Mountpoint 走 Linux FUSE，每次 `read()` 的完整路径：

```
应用层 read() → 内核 VFS → FUSE 内核模块 → /dev/fuse → 
mount-s3 用户态进程（Rust）→ S3 HTTP GET → 数据回传 → 
/dev/fuse → 内核 → 拷贝到应用层 buffer
```

关键开销：
- **两次用户态↔内核态切换**（应用→内核→FUSE daemon→内核→应用）
- **数据拷贝**：S3 响应体 → FUSE daemon buffer → 内核 → 应用 buffer（至少 2-3 次拷贝）
- **FUSE 请求序列化**：FUSE 对同一文件的读请求有排队/调度开销

这些开销对大文件可以被 readahead/prefetch 摊薄，但对 2000 个独立小文件（每个 4MB），每个文件都要完整走一遍这条路径，prefetch 刚预取就读完了。

### 实践建议（小文件场景）

- **要吞吐 → Java/Rust/Go SDK 直读**，能打满网卡
- **必须用 Python → `get_object().read()` 多线程**，别用 CRT Transfer，接受 ~500 MB/s 的 GIL 天花板
- **必须用 Mountpoint（POSIX 兼容需求）→ 接受 ~300 MB/s**，加线程/换语言都没用，瓶颈在 FUSE
- **混合场景**：大文件用 CRT，小文件用 vanilla `get_object()`，别一刀切

### 小文件测试代码

```
small-files-bench/
  S3VsMountBench.java       Java 测试（SDK v2 + Mountpoint Files.readAllBytes）
  s3_small_files_bench.py   Python 测试（vanilla / CRT Transfer / Mountpoint）
```

**复现：**
```bash
# 准备数据（2000 x 4MB）
dd if=/dev/urandom of=/tmp/4mb.bin bs=4M count=1
seq 0 1999 | xargs -P 30 -I{} bash -c \
  'aws s3 cp /tmp/4mb.bin s3://$S3_BUCKET/testdata/file_$(printf "%04d" {}).bin --quiet'

# 挂载 Mountpoint
mount-s3 $S3_BUCKET /mnt/s3mp --region us-east-2 --read-only

# Java
cd small-files-bench
# 把 S3VsMountBench.java 放入 Maven 项目编译，或直接用 javac + 手动加 SDK jar
export S3_BUCKET=your-bucket
java -Xmx4g -cp s3bench.jar S3VsMountBench

# Python
pip install boto3 awscrt
export BUCKET=your-bucket
python3 s3_small_files_bench.py
```

> 测试实例（c6i.2xlarge）+ S3 测试数据测完已清理。
