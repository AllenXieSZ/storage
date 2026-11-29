# SageMaker Training Job 踩坑记录（2026-11-25~26，血泪）

## 背景
GPT-2 Large 774M 预训练，500GB FineWeb-Edu 数据，目标 4 卡 GPU 分布式训练。

---

## 坑 1: 训练脚本路径找不到（exit code 2）
**Job**: gpt2-large-500g-g5-4xl-20261125-034007
**错误**: `python3: can't open file '//train_gpt2.py': No such file or directory`
**根因**: 子 agent 提交 Training Job 时 `sagemaker_program` 和 `sagemaker_submit_directory` 配置不对，S3 上的 sourcedir.tar.gz 里没有训练脚本。
**修复**: 自己写训练脚本 → tar.gz 打包 → 上传 S3 → hyperparameters 里指定正确的 `sagemaker_program` 和 `sagemaker_submit_directory`。

## 坑 2: CheckpointConfig 没配，中断丢进度
**Job**: gpt2-large-500g-20261125-030014 / 044406
**问题**: 训练跑了 9 小时（step 897/3051, $64），手动停掉后 checkpoint 全丢。
**根因**: SageMaker Training Job 的实例是临时的，Job 结束实例即销毁。没有 `CheckpointConfig` 的话，checkpoint 只在实例本地 `/opt/ml/checkpoints/`，不会同步到 S3。
**修复**: 加 `--checkpoint-config '{"S3Uri":"s3://bucket/checkpoints/","LocalPath":"/opt/ml/checkpoints"}'`
**铁律**: **长训练必须加 CheckpointConfig。SageMaker 实例 ≠ EC2，停止即销毁。**

## 坑 3: HuggingFace 推理容器镜像 tag 错误
**Job**: gpt2-large-500g-20261125-044109
**错误**: 镜像 tag 是 AWS CLI 的报错信息（被 shell 变量替换吞了）
**根因**: `aws ecr list-images` 的 JMESPath 查询语法错误，把错误信息当 tag 传给了 `create-training-job`。
**修复**: 硬编码正确的镜像 tag，不用动态查询。
**正确 tag**: `763104351884.dkr.ecr.us-east-1.amazonaws.com/huggingface-pytorch-training:2.6.0-transformers4.51.3-gpu-py312-cu126-ubuntu22.04-v2.0`

## 坑 4: SageMaker GPU 配额限制（每种机型只有 1 个）
**错误**: `ResourceLimitExceeded: ml.g5.4xlarge for training job usage is 1 Instances, with current utilization of 1`
**根因**: 默认 SageMaker 训练配额每种 GPU 机型只有 1 个实例。之前的 job（Stopping 状态）还占着配额。
**修复**: 等旧 job 完全 Stopped 释放配额后再提交新 job。或提前申请配额提升。
**关键配额**:
  - ml.g5.12xlarge: 1（on-demand + spot 各 1）
  - ml.g5.48xlarge: **0**（根本不能用！）
  - ml.g4dn.12xlarge: 1
  - p3/p4: 0

## 坑 5: g5.12xlarge SageMaker Pending 等不到机器
**Job**: gpt2-large-fsdp-v2-20261125-210243
**问题**: Pending 状态等了 6+ 小时，始终拿不到 ml.g5.12xlarge。
**根因**: GPU 容量紧张，SageMaker Training 的容量池虽然比 EC2 on-demand 大，但 g5.12xlarge 仍然供不应求。
**修复**: 换 ml.g4dn.12xlarge（4×T4），这个机型容量充足，秒分配。

## 坑 6: g4dn.12xlarge 磁盘满（No space left on device）
**Job**: gpt2-large-g4dn12-20261125-233728 / g4dn-v2
**错误**: `OSError: [Errno 28] No space left on device` 在 `load_dataset("parquet")` 阶段
**根因**: 
  - g4dn.12xlarge 有 900GB 本地 NVMe，SageMaker 限制额外 EBS 最大 100GB
  - `load_dataset("parquet")` 把 parquet 解析成 Apache Arrow 格式**缓存到本地磁盘** `~/.cache/huggingface/datasets/`
  - Arrow 格式是未压缩的，比 parquet 膨胀 2-3x
  - 80 个 parquet × 1.4GB × 3x 膨胀 ≈ 336GB Arrow cache + 500GB 原始数据 > 900GB
  - 之前 g5.12xlarge 配了 1TB EBS 所以没爆
**修复**: 
  1. `datasets.disable_caching()` 禁用 Arrow 缓存
  2. `max_files` 从 200 → 30（减少数据量）
  3. `keep_in_memory=False`
**教训**: **不同机型存储架构不同（EBS vs 本地 NVMe），换机型要重新评估磁盘需求。**

## 坑 7: FSDP 配置冲突（min_num_params vs transformer_layer_cls_to_wrap）
**Job**: gpt2-large-fsdp-20261125-141713
**错误**: `ValueError: min_num_params and transformer_layer_cls_to_wrap are mutually exclusive`
**根因**: HuggingFace TrainingArguments 的 `fsdp_config` 里不能同时设 `min_num_params` 和 `transformer_layer_cls_to_wrap`。
**修复**: 只用 `transformer_layer_cls_to_wrap: ["GPT2Block"]`。

## 坑 8: FSDP 需要 torchrun 多进程启动
**Job**: gpt2-large-g4dn-v3-20261126-024022
**错误**: `ValueError: Using fsdp only works in distributed training.`
**根因**: 
  - 设了 `sagemaker_nproc_per_node=4`，但 SageMaker HF 容器仍用 `python train.py` 单进程启动
  - FSDP 需要 `torchrun --nproc_per_node=4` 启动多个进程
  - `sagemaker_nproc_per_node` hyperparameter 在某些 HF 容器版本里不生效
**修复**: 去掉 FSDP，让 Trainer 自动用 DataParallel（单进程多卡，不需要 torchrun）。
**更好的修复**（如果要 FSDP）: 在训练脚本里自己调用 `torch.distributed.launch` 或 `accelerate launch`。

## 坑 9: sed 删代码留残余语法错误
**Job**: gpt2-large-g4dn-v4-20261126-034947
**错误**: `SyntaxError: closing parenthesis '}' does not match opening parenthesis '('`
**根因**: 用 `sed` 删除 FSDP 配置块时，残留了一个 `},`。
**修复**: 手动检查 + `python3 -c "import ast; ast.parse(open(f).read())"` 验证语法。
**铁律**: **改完脚本必须跑语法检查再提交。**

---

## 总结教训

1. **SageMaker ≠ EC2**：实例临时、停止即销毁、必须 CheckpointConfig
2. **不同机型存储不同**：g5 用 EBS（可指定大小）、g4dn 用本地 NVMe（固定 900GB）
3. **HF datasets cache 是隐形杀手**：parquet→Arrow 膨胀 2-3x，大数据集必须 disable_caching
4. **SageMaker GPU 配额默认极低**：每种机型只有 1 个，g5.48xlarge 甚至是 0
5. **FSDP 在 SageMaker 上不好用**：容器启动方式不一定支持 torchrun，DataParallel 更稳妥
6. **sed 改代码不可靠**：改完必须验证语法
7. **每次修改都要验证**：不能假设改了就对了，提交前本地 ast.parse 检查

## 坑 10: T4 14.5GB OOM — GPT-2 Large 774M 单卡装不下
**Job**: gpt2-large-g4dn-v5-20261126-035043
**错误**: `torch.OutOfMemoryError: CUDA out of memory. GPU 0 has 14.56 GiB, 14.54 GiB in use`
**根因**:
  - T4 标称 16GB，实际可用 14.56GB（系统/驱动占了 1.44GB）
  - GPT-2 Large 774M fp16 权重 ~1.5GB + 优化器 ~6GB + 激活值 + 梯度 ≈ 超 14.5GB
  - DataParallel 模式下 GPU 0 存完整模型参数 + 汇聚梯度，压力最大
  - 即使 gradient_checkpointing=True 也��够
  - batch=2 时 OOM，需要 batch=1
**修复**: PER_DEVICE_BATCH 从 2 → 1，GRAD_ACCUM 从 16 → 32（保持有效 batch 不变）
**更好的修复**: 用 DeepSpeed ZeRO Stage 2 分片优化器状态到 4 卡，每卡只存 1/4

---

## 提交前强制检查清单（每次提交必须过，2026-11-26 铁律）

```bash
# 1. 语法
python3 -c "import ast; ast.parse(open('train_script.py').read()); print('OK')"

# 2. 显存估算
# 模型(bf16)=params×2 + 优化器(fp32)=params×8 + 梯度(bf16)=params×2 + 激活值
# 总计 < GPU显存 × 0.9

# 3. 磁盘估算  
# 数据(FastFile cache) + HF cache(disable!) + checkpoint×N + 系统 < EBS总量

# 4. FSDP/分布式: 确认启动方式(python vs torchrun) 匹配
# DataParallel = python 单进程（Trainer自动多卡）
# FSDP/DDP = 需要 torchrun（sagemaker_nproc_per_node）

# 5. CheckpointConfig: 长训练必须有

# 6. 机型存储: g5=EBS(可指定) / g4dn=本地NVMe(900GB固定)
```

**不合格不提交。宁可多花 5 分钟检查，不要浪费 1 小时排错。**
