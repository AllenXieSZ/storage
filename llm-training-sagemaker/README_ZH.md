# GPT-2 Large 全流程训练：预训练 → SFT → DPO（SageMaker 实战）

## 概述

在 SageMaker 上完成了 GPT-2 Large (774M) 的完整 LLM 训练流水线：

```
预训练（500GB FineWeb-Edu）→ SFT（80K 指令数据，LoRA）→ DPO（20K 偏好数据，LoRA）
```

| 阶段 | Job | 耗时 | 机型 | Final Loss | 费用 |
|---|---|---|---|---|---|
| 预训练 | gpt2-large-g5-4xl-v2 | ~31.7h | ml.g5.4xlarge | — | ~$51 |
| SFT | gpt2-large-sft-stable | 9.1h | ml.g5.4xlarge | 2.6576 | ~$15 |
| DPO | gpt2-large-dpo | 1.6h | ml.g5.4xlarge | 0.6264 | ~$3 |
| **合计** | | **~42.4h** | | | **~$69** |

## 存储 IO 模型

### SageMaker 训练的存储架构

```
S3 (数据/模型/checkpoint)
   ↓ FastFile 模式下载
SageMaker 训练实例 (EBS 200GB)
   ├── /opt/ml/input/data/model/    ← 模型输入（只读！）
   ├── /opt/ml/input/data/training/ ← 训练数据（只读！）
   ├── /opt/ml/model/               ← 模型输出（训练结束打包上传 S3）
   ├── /opt/ml/checkpoints/         ← Checkpoint（实时同步 S3）
   └── /tmp/                        ← 可写临时空间
```

### IO 模式分析

| 阶段 | IO 类型 | 大小 | IO 特征 |
|---|---|---|---|
| 模型加载 | 顺序读 | 2.7GB (tar.gz) → 1.5GB (safetensors) | 一次性大文件读，解压写 /tmp |
| 数据加载 | 顺序读 | ~2GB parquet + 1.9GB JSON | 多文件并行读，HF datasets 处理 |
| 训练迭代 | 随机读 | tokenized 数据 ~200MB in memory | DataLoader 预取，主要在内存 |
| Checkpoint | 顺序写 | ~1.5GB × 每 500 steps | 写本地 → 异步同步 S3 |
| 模型保存 | 顺序写 | 1.5GB (safetensors) | 一次性写 → 打包上传 S3 |

### 性能瓶颈

**瓶颈不在存储，在 GPU 计算**：
- SFT：4.4s/step，其中 GPU forward+backward 占 95%+，数据加载 <5%
- 单卡 A10G (24GB) 是计算瓶颈，EBS 200GB gp3 IO 完全够用
- Checkpoint 写入 1.5GB 约 2-3 秒，对比 step 时间 4.4s 可忽略

## 性能模型

### SFT 性能

| 指标 | 值 |
|---|---|
| 模型 | GPT-2 Large 774M |
| LoRA 可训练参数 | 8.1M (1.05%) |
| GPU | NVIDIA A10G 24GB |
| Batch size | 4 × 8 grad_accum = 32 effective |
| Sequence length | 512 tokens |
| Tokens/step | 32 × 512 = 16,384 |
| Step time | ~4.4s |
| **Throughput** | **3,724 tokens/sec** |
| 总 tokens | 16,384 × 7,500 = 122.9M |
| GPU 利用率 | ~95%（gradient_checkpointing 启用） |
| GPU 显存 | ~20GB / 24GB |

### DPO 性能

| 指标 | 值 |
|---|---|
| Batch size | 2 × 8 grad_accum = 16 effective（DPO 需同时处理 chosen+rejected，显存×2） |
| Step time | ~4.7s |
| 总 steps | 1,250 |
| **总耗时** | **1.6h** |

### 扩展预估

| 场景 | 机型 | 预估加速 | 月费 |
|---|---|---|---|
| 当前（单卡 A10G） | ml.g5.4xlarge | 1× (基线) | $1.62/h |
| 4 卡 A10G (DataParallel) | ml.g5.12xlarge | ~3.5× | $7.09/h |
| 单卡 A100 80GB | ml.p4d.24xlarge | ~4× | $37.69/h |

## 踩坑记录（SageMaker 训练 5 大坑）

### 坑 1：Input channel 只读
- **现象**：`OSError: [Errno 30] Read-only file system: '/opt/ml/input/data/model/generation_config.json'`
- **根因**：SageMaker `/opt/ml/input/data/` 是只读的，`from_pretrained()` 加载模型时 transformers 会尝试写文件
- **修复**：先解压/拷贝到 `/tmp/pretrained_model/`，从那里加载

### 坑 2：GPT2 不接受 dtype 参数
- **现象**：`TypeError: GPT2LMHeadModel.__init__() got an unexpected keyword argument 'dtype'`
- **根因**：`torch_dtype` 只能传给 `from_pretrained()`，不能传给 `__init__()`
- **修复**：`GPT2LMHeadModel.from_pretrained(path, torch_dtype=torch.bfloat16)`

### 坑 3：PyTorch 2.6 属性名变更
- **现象**：`'torch._C._CudaDeviceProperties' object has no attribute 'total_mem'`
- **根因**：PyTorch 2.6 把 `total_mem` 改成了 `total_memory`
- **修复**：`try: gpu_mem = props.total_memory except: gpu_mem = props.total_mem`

### 坑 4：gradient_checkpointing + LoRA 冲突
- **现象**：`RuntimeError: element 0 of tensors does not require grad and does not have a grad_fn`
- **根因**：gradient_checkpointing 会 detach 输入 tensor，LoRA 冻结层的梯度链断裂
- **修复**：在 `get_peft_model()` 之后调用 `model.enable_input_require_grads()`

### 坑 5：HF datasets 缓存爆盘
- **现象**：`OSError: [Errno 28] No space left on device`
- **根因**：`load_dataset("parquet")` 把 parquet 解析成 Arrow 格式缓存到本地，膨胀 2-3 倍
- **修复**：`datasets.disable_caching()` 禁用缓存

## 模型效果评估

### SFT 模型

| 问题 | 回答质量 | 评价 |
|---|---|---|
| What is the capital of France? | 没直接答 Paris，泛泛聊法国历史 | ❌ 事实不准 |
| What is the capital of China? | 答了 Peking（旧称）但后续混乱 | ⚠️ 有方向但不准 |
| 法国的首都是哪里？ | 乱码 | ❌ GPT-2 不支持中文 |
| 中国的首都是哪里？ | 跑题答非洲 | ❌ 中文 prompt 失效 |

### DPO 模型（vs SFT 对比）

| 问题 | SFT | DPO | 变化 |
|---|---|---|---|
| Capital of France | 编历史 | 聊文化（更连贯） | ⚠️ 略好 |
| Capital of China | Peking（旧称） | Shenzhen/Shanghai（错误） | ❌ 退步 |
| AI surveillance ethics | — | 合理讨论正反面 | ✅ 观点题较好 |

### 结论

1. **语言流畅度**：DPO 比 SFT 有改善，句子更通顺连贯
2. **事实准确性**：774M 参数不够存储足够知识，简单事实问题（首都）都答不对
3. **中文支持**：GPT-2 tokenizer 不含中文 token，无法通过训练解决
4. **观点/开放性问题**：DPO 效果明显，能给出有逻辑的讨论
5. **技术验证成功**：整条 预训练→SFT→DPO 流水线在 SageMaker 上跑通，踩坑经验可复用到更大模型

## 资源信息

### S3 数据（保留）

| 路径 | 内容 | 大小 |
|---|---|---|
| `s3://llm-training-demo-use1-386094880462/data/fineweb-edu-500g/` | 预训练语料 | ~551GB |
| `s3://llm-training-demo-use1-386094880462/sft-dpo-data/` | SFT+DPO 数据 | ~2.5GB |
| `s3://llm-training-demo-use1-386094880462/training-output/` | 模型输出 | ~8GB |

### 训练脚本

| 脚本 | 说明 |
|---|---|
| `train_sft_stable.py` | SFT LoRA 训练（已修复 5 个坑） |
| `train_dpo.py` | DPO LoRA 训练 |
| `train_gpt2_large.py` | 预训练脚本 |
| `SAGEMAKER_PITFALLS.md` | 完整踩坑记录（10 个坑） |
