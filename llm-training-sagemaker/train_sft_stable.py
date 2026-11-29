#!/usr/bin/env python3
"""
SFT (Supervised Fine-Tuning) with LoRA on SageMaker — 稳定版
==============================================================
修复了之前两次失败的所有问题：
  1. /opt/ml/input/data/ 只读 → 拷贝到 /tmp 再加载
  2. GPT2LMHeadModel 不接受 dtype 关键字 → from_pretrained 用 torch_dtype
  3. model.tar.gz 双层解压 → 自动检测并处理
  4. datasets cache 爆盘 → disable_caching
  5. gradient_checkpointing + LoRA 冲突 → 正确顺序
  6. OpenHermes JSON 格式 → 兼容 parquet 和 JSON 两种

踩坑记录: SAGEMAKER_PITFALLS.md
"""
import os, sys, time, json, torch, datetime, tarfile, shutil, glob
from pathlib import Path

# ============================================================
# SageMaker 环境变量（固定路径）
# ============================================================
MODEL_DIR = os.environ.get("SM_CHANNEL_MODEL", "/opt/ml/input/data/model")
DATA_DIR = os.environ.get("SM_CHANNEL_TRAINING", "/opt/ml/input/data/training")
OUTPUT_DIR = os.environ.get("SM_MODEL_DIR", "/opt/ml/model")
CKPT_S3_DIR = "/opt/ml/checkpoints"  # CheckpointConfig 同步到 S3

# 可写的临时目录（SageMaker input channel 是只读的！）
WRITABLE_MODEL = "/tmp/pretrained_model"

os.makedirs(CKPT_S3_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)

# ============================================================
# 训练超参
# ============================================================
MAX_SEQ_LEN = 512
PER_DEVICE_BATCH = 4      # g5.4xlarge 1×A10G 24GB，batch 4 安全
GRAD_ACCUM = 8             # effective batch = 4×8 = 32
NUM_EPOCHS = 3
SAVE_STEPS = 500
LOG_STEPS = 50
LR = 2e-4
LORA_R = 16
LORA_ALPHA = 32
LORA_DROPOUT = 0.05
MAX_SAMPLES = 80000        # 限制总样本数，防磁盘/时间爆

print("=" * 60)
print("SFT 后训练 (LoRA) — SageMaker 稳定版")
print(f"时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S UTC')}")
print(f"PyTorch: {torch.__version__}")
print(f"CUDA available: {torch.cuda.is_available()}")
if torch.cuda.is_available():
    print(f"GPU: {torch.cuda.get_device_name(0)}")
    try:
        gpu_mem = torch.cuda.get_device_properties(0).total_memory  # PyTorch 2.6+
    except AttributeError:
        gpu_mem = getattr(torch.cuda.get_device_properties(0), 'total_mem', 0)
    print(f"GPU Memory: {gpu_mem/1024**3:.1f} GB")
print("=" * 60)
sys.stdout.flush()

# ============================================================
# 0. 禁用 HF datasets 缓存（防爆盘，血泪教训 — PITFALLS #6）
# ============================================================
import datasets
datasets.disable_caching()
print("✅ datasets cache 已禁用")
sys.stdout.flush()

# ============================================================
# 1. 解压预训练模型到可写目录
#    SageMaker /opt/ml/input/data/ 是只读的！（PITFALLS 教训）
#    model.tar.gz 由 SageMaker 从 S3 下载到 MODEL_DIR
# ============================================================
print("\n>>> [Step 1] 解压预训练模型到可写目录...")
t0 = time.time()

if os.path.exists(WRITABLE_MODEL):
    shutil.rmtree(WRITABLE_MODEL)
os.makedirs(WRITABLE_MODEL)

tar_path = os.path.join(MODEL_DIR, "model.tar.gz")
if os.path.exists(tar_path):
    print(f"  发现 model.tar.gz ({os.path.getsize(tar_path)/1024**3:.2f} GB)")
    print(f"  解压到 {WRITABLE_MODEL}/ ...")
    with tarfile.open(tar_path, "r:gz") as tar:
        tar.extractall(WRITABLE_MODEL)
else:
    # 没有 tar.gz，可能是 SageMaker 已经自动解压了（FastFile 模式）
    print(f"  未发现 model.tar.gz，尝试从 {MODEL_DIR}/ 拷贝文件...")
    for f in Path(MODEL_DIR).iterdir():
        if f.is_file():
            shutil.copy2(f, WRITABLE_MODEL)

# 检查是否有嵌套 tar.gz（双层打包的情况）
nested_tar = os.path.join(WRITABLE_MODEL, "model.tar.gz")
if os.path.exists(nested_tar):
    print("  检测到嵌套 model.tar.gz，二次解压...")
    with tarfile.open(nested_tar, "r:gz") as tar:
        tar.extractall(WRITABLE_MODEL)
    os.remove(nested_tar)

# 验证模型文件完整性
required_files = ["config.json"]  # 最低要求
for rf in required_files:
    if not os.path.exists(os.path.join(WRITABLE_MODEL, rf)):
        # 也许解压到了子目录
        subdirs = [d for d in Path(WRITABLE_MODEL).iterdir() if d.is_dir()]
        for sd in subdirs:
            if os.path.exists(sd / rf):
                print(f"  模型文件在子目录 {sd.name}/，移到根...")
                for item in sd.iterdir():
                    dest = WRITABLE_MODEL / item.name if isinstance(WRITABLE_MODEL, Path) else Path(WRITABLE_MODEL) / item.name
                    if item.is_file():
                        shutil.move(str(item), str(dest))
                break

print(f"  模型文件:")
for f in sorted(Path(WRITABLE_MODEL).iterdir()):
    if f.is_file():
        sz = f.stat().st_size
        print(f"    {f.name}: {sz/1024/1024:.1f} MB")
print(f"  解压耗时: {time.time()-t0:.1f}s")
sys.stdout.flush()

# ============================================================
# 2. 加载模型 + 添加 LoRA
#    注意: torch_dtype 要传给 from_pretrained，不是 __init__
# ============================================================
from transformers import (
    GPT2LMHeadModel, GPT2TokenizerFast, TrainingArguments, Trainer,
    DataCollatorForLanguageModeling,
)
from peft import LoraConfig, get_peft_model, TaskType

print("\n>>> [Step 2] 加载预训练模型...")

# ⚠️ 关键修复: 不传 dtype 给 __init__，用 from_pretrained 的 torch_dtype 参数
# GPT2LMHeadModel.__init__() 不接受 dtype/torch_dtype
# from_pretrained() 接受 torch_dtype（会在加载后 .to(dtype)）
model = GPT2LMHeadModel.from_pretrained(
    WRITABLE_MODEL,
    torch_dtype=torch.bfloat16,  # 在 from_pretrained 层面转 bf16
)
tokenizer = GPT2TokenizerFast.from_pretrained(WRITABLE_MODEL)
tokenizer.pad_token = tokenizer.eos_token

total_params = sum(p.numel() for p in model.parameters())
print(f"  模型: {total_params:,} 参数 ({total_params/1e6:.1f}M)")
print(f"  dtype: {next(model.parameters()).dtype}")
sys.stdout.flush()

print("\n>>> 添加 LoRA 适配器...")
lora_config = LoraConfig(
    task_type=TaskType.CAUSAL_LM,
    r=LORA_R,
    lora_alpha=LORA_ALPHA,
    lora_dropout=LORA_DROPOUT,
    target_modules=["c_attn", "c_proj"],  # GPT-2 注意力层
    bias="none",
)
model = get_peft_model(model, lora_config)

trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
frozen = sum(p.numel() for p in model.parameters() if not p.requires_grad)
print(f"  可训练: {trainable:,} ({trainable/total_params*100:.2f}%)")
print(f"  冻结:   {frozen:,} ({frozen/total_params*100:.2f}%)")

# ⚠️ 关键修复: gradient_checkpointing + LoRA 兼容性
# gradient_checkpointing 会 detach 输入导致 "does not require grad" 错误
# 需要在 peft model 上显式启用，并设置 enable_input_require_grads
model.enable_input_require_grads()  # PEFT 提供的方法，确保输入 embedding 有 grad
print("  ✅ enable_input_require_grads() 已调用（gradient_checkpointing 兼容修复）")
sys.stdout.flush()

# ============================================================
# 3. 加载 SFT 数据
#    支持三个数据集: Alpaca-GPT4 (parquet), OpenHermes (json), UltraChat (parquet)
# ============================================================
from datasets import load_dataset, concatenate_datasets

print("\n>>> [Step 3] 加载 SFT 数据...")
t0 = time.time()

all_datasets = []

# --- Alpaca-GPT4 (parquet 格式) ---
alpaca_path = os.path.join(DATA_DIR, "alpaca-gpt4")
if os.path.exists(alpaca_path):
    parquet_files = glob.glob(f"{alpaca_path}/**/*.parquet", recursive=True)
    if parquet_files:
        try:
            ds = load_dataset("parquet", data_files=parquet_files, split="train")
            print(f"  ✅ Alpaca-GPT4: {len(ds):,} 条")
            all_datasets.append(("alpaca", ds))
        except Exception as e:
            print(f"  ⚠️ Alpaca-GPT4 加载失败: {e}")
    else:
        print(f"  ⚠️ Alpaca-GPT4: 未找到 parquet 文件")
else:
    print(f"  ⚠️ Alpaca-GPT4 目录不存在: {alpaca_path}")

# --- OpenHermes 2.5 (JSON 格式，不是 parquet！) ---
hermes_path = os.path.join(DATA_DIR, "openhermes-2.5")
if os.path.exists(hermes_path):
    json_files = glob.glob(f"{hermes_path}/**/*.json", recursive=True)
    # 排除 .cache 目录下的 json
    json_files = [f for f in json_files if ".cache" not in f]
    parquet_files = glob.glob(f"{hermes_path}/**/*.parquet", recursive=True)

    if json_files:
        try:
            ds = load_dataset("json", data_files=json_files, split="train")
            if len(ds) > 50000:
                ds = ds.shuffle(seed=42).select(range(50000))
            print(f"  ✅ OpenHermes-2.5: {len(ds):,} 条 (限50K, JSON格式)")
            all_datasets.append(("hermes", ds))
        except Exception as e:
            print(f"  ⚠️ OpenHermes-2.5 JSON 加载失败: {e}")
    elif parquet_files:
        try:
            ds = load_dataset("parquet", data_files=parquet_files, split="train")
            if len(ds) > 50000:
                ds = ds.shuffle(seed=42).select(range(50000))
            print(f"  ✅ OpenHermes-2.5: {len(ds):,} 条 (限50K, parquet格式)")
            all_datasets.append(("hermes", ds))
        except Exception as e:
            print(f"  ⚠️ OpenHermes-2.5 parquet 加载失败: {e}")
    else:
        print(f"  ⚠️ OpenHermes-2.5: 未找到 json/parquet 文件")

# --- UltraChat 200K (parquet 格式，只取 SFT 子集) ---
ultrachat_path = os.path.join(DATA_DIR, "ultrachat-200k")
if os.path.exists(ultrachat_path):
    # 优先 train_sft split
    sft_files = glob.glob(f"{ultrachat_path}/**/train_sft*.parquet", recursive=True)
    if not sft_files:
        sft_files = glob.glob(f"{ultrachat_path}/**/*.parquet", recursive=True)
    if sft_files:
        try:
            ds = load_dataset("parquet", data_files=sft_files, split="train")
            if len(ds) > 30000:
                ds = ds.shuffle(seed=42).select(range(30000))
            print(f"  ✅ UltraChat-200K: {len(ds):,} 条 (限30K)")
            all_datasets.append(("ultrachat", ds))
        except Exception as e:
            print(f"  ⚠️ UltraChat-200K 加载失败: {e}")
    else:
        print(f"  ⚠️ UltraChat-200K: 未找到 parquet 文件")

if not all_datasets:
    print("❌ 没有加载到任何数据集! 退出。")
    sys.exit(1)

print(f"  数据加载耗时: {time.time()-t0:.1f}s")
sys.stdout.flush()

# ============================================================
# 4. 格式化指令模板（统一为 Alpaca 格式）
# ============================================================
print("\n>>> [Step 4] 格式化指令数据...")

EOS = tokenizer.eos_token or "<|endoftext|>"

def format_alpaca(example):
    """Alpaca 格式: instruction + input + output"""
    instruction = example.get("instruction", "") or ""
    inp = example.get("input", "") or ""
    output = example.get("output", "") or ""
    if not instruction.strip() or not output.strip():
        return {"text": ""}
    if inp.strip():
        text = f"### Instruction:\n{instruction}\n\n### Input:\n{inp}\n\n### Response:\n{output}{EOS}"
    else:
        text = f"### Instruction:\n{instruction}\n\n### Response:\n{output}{EOS}"
    return {"text": text}

def format_hermes(example):
    """OpenHermes: conversations 格式 [{from/role, value/content}, ...]"""
    convs = example.get("conversations", [])
    if not convs or len(convs) < 2:
        return {"text": ""}
    human_msg = ""
    assistant_msg = ""
    for c in convs:
        role = c.get("from", c.get("role", ""))
        value = c.get("value", c.get("content", ""))
        if role in ("human", "user") and not human_msg:
            human_msg = value or ""
        elif role in ("gpt", "assistant") and not assistant_msg:
            assistant_msg = value or ""
    if human_msg.strip() and assistant_msg.strip():
        return {"text": f"### Instruction:\n{human_msg}\n\n### Response:\n{assistant_msg}{EOS}"}
    return {"text": ""}

def format_ultrachat(example):
    """UltraChat: messages 格式 [{role, content}, ...]"""
    messages = example.get("messages", [])
    if not messages or len(messages) < 2:
        return {"text": ""}
    human_msg = ""
    assistant_msg = ""
    for m in messages:
        role = m.get("role", "")
        content = m.get("content", "") or ""
        if role == "user" and not human_msg:
            human_msg = content
        elif role == "assistant" and not assistant_msg:
            assistant_msg = content
    if human_msg.strip() and assistant_msg.strip():
        return {"text": f"### Instruction:\n{human_msg}\n\n### Response:\n{assistant_msg}{EOS}"}
    return {"text": ""}

FORMAT_FN = {"alpaca": format_alpaca, "hermes": format_hermes, "ultrachat": format_ultrachat}

formatted = []
for name, ds in all_datasets:
    fn = FORMAT_FN.get(name)
    if not fn:
        continue
    mapped = ds.map(fn, remove_columns=ds.column_names, num_proc=4,
                    desc=f"Formatting {name}")
    # 过滤空文本
    mapped = mapped.filter(lambda x: len(x.get("text", "")) > 30)
    formatted.append(mapped)
    print(f"  {name}: {len(mapped):,} 条 (格式化后)")

dataset = concatenate_datasets(formatted)
dataset = dataset.shuffle(seed=42)

# 限制总样本数
if len(dataset) > MAX_SAMPLES:
    dataset = dataset.select(range(MAX_SAMPLES))
    print(f"  限制到 {MAX_SAMPLES:,} 条")

print(f"  ✅ 总计: {len(dataset):,} 条训练数据")
if len(dataset) > 0:
    print(f"  样本预览: {dataset[0]['text'][:200]}...")
sys.stdout.flush()

# ============================================================
# 5. Tokenize
# ============================================================
print("\n>>> [Step 5] Tokenize...")
t0 = time.time()

def tokenize_sft(examples):
    return tokenizer(
        examples["text"],
        truncation=True,
        max_length=MAX_SEQ_LEN,
        padding=False,
    )

tokenized = dataset.map(tokenize_sft, batched=True, num_proc=4,
                        remove_columns=["text"], desc="Tokenizing")
print(f"  ✅ Tokenize 完成: {len(tokenized):,} 条, {time.time()-t0:.1f}s")
sys.stdout.flush()

# ============================================================
# 6. 训练
# ============================================================
n_gpus = max(1, torch.cuda.device_count())
eff_batch = PER_DEVICE_BATCH * GRAD_ACCUM * n_gpus
steps_per_epoch = len(tokenized) // eff_batch
total_steps = steps_per_epoch * NUM_EPOCHS

print(f"\n>>> [Step 6] 训练配置:")
print(f"  GPU 数量: {n_gpus}")
print(f"  Per-device batch: {PER_DEVICE_BATCH}")
print(f"  Gradient accumulation: {GRAD_ACCUM}")
print(f"  Effective batch: {eff_batch}")
print(f"  Epochs: {NUM_EPOCHS}")
print(f"  Steps/epoch: {steps_per_epoch}")
print(f"  Total steps: ~{total_steps}")
print(f"  LR: {LR}")
print(f"  Save steps: {SAVE_STEPS}")
print(f"  Checkpoint dir: {CKPT_S3_DIR}")
sys.stdout.flush()

data_collator = DataCollatorForLanguageModeling(tokenizer=tokenizer, mlm=False)

training_args = TrainingArguments(
    output_dir=CKPT_S3_DIR,           # checkpoint 保存到 S3 同步目录
    num_train_epochs=NUM_EPOCHS,
    per_device_train_batch_size=PER_DEVICE_BATCH,
    gradient_accumulation_steps=GRAD_ACCUM,
    learning_rate=LR,
    weight_decay=0.01,
    warmup_ratio=0.03,
    lr_scheduler_type="cosine",
    bf16=True,
    save_steps=SAVE_STEPS,
    save_total_limit=3,
    logging_steps=LOG_STEPS,
    report_to="none",
    dataloader_num_workers=4,
    gradient_checkpointing=True,       # 省显存
    seed=42,
    remove_unused_columns=False,
    # 不用 FSDP（单卡/DataParallel 更稳，PITFALLS #8）
)

trainer = Trainer(
    model=model,
    args=training_args,
    train_dataset=tokenized,
    data_collator=data_collator,
)

print(f"\n{'='*60}")
print(f"开始 SFT 训练!")
print(f"时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S UTC')}")
print(f"{'='*60}")
sys.stdout.flush()

train_start = time.time()
result = trainer.train()
train_time = time.time() - train_start

print(f"\n{'='*60}")
print(f"SFT 训练完成!")
print(f"时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S UTC')}")
print(f"{'='*60}")
print(f"  耗时: {train_time:.0f}s ({train_time/3600:.1f}h)")
print(f"  Steps: {result.global_step}")
print(f"  最终 Loss: {result.training_loss:.4f}")
sys.stdout.flush()

# ============================================================
# 7. 合并 LoRA 权重 + 保存到 OUTPUT_DIR
#    SageMaker 会把 OUTPUT_DIR 打包成 model.tar.gz 上传 S3
# ============================================================
print(f"\n>>> [Step 7] 合并 LoRA 权重...")
merged_model = model.merge_and_unload()
merged_model.save_pretrained(OUTPUT_DIR)
tokenizer.save_pretrained(OUTPUT_DIR)

print(f"  输出文件:")
for f in sorted(Path(OUTPUT_DIR).iterdir()):
    if f.is_file():
        print(f"    {f.name}: {f.stat().st_size/1024/1024:.1f} MB")
sys.stdout.flush()

# ============================================================
# 8. 生成样本验证
# ============================================================
print(f"\n>>> [Step 8] 生成样本验证...")
merged_model = merged_model.to("cuda")
merged_model.eval()

test_prompts = [
    "### Instruction:\nWhat is the capital of France?\n\n### Response:\n",
    "### Instruction:\nExplain machine learning in simple terms.\n\n### Response:\n",
    "### Instruction:\nWrite a short poem about the ocean.\n\n### Response:\n",
]

for prompt in test_prompts:
    input_ids = tokenizer.encode(prompt, return_tensors="pt").to("cuda")
    with torch.no_grad():
        out = merged_model.generate(
            input_ids,
            max_new_tokens=150,
            temperature=0.7,
            top_p=0.9,
            do_sample=True,
            pad_token_id=tokenizer.eos_token_id,
            repetition_penalty=1.2,
        )
    full_text = tokenizer.decode(out[0], skip_special_tokens=True)
    response = full_text.split("### Response:\n")[-1].strip()[:300]
    instruction = prompt.split("### Instruction:\n")[1].split("\n")[0]
    print(f"\n  Q: {instruction}")
    print(f"  A: {response}")
sys.stdout.flush()

# ============================================================
# 9. 保存训练摘要
# ============================================================
summary = {
    "stage": "SFT (LoRA) — stable version",
    "model": "GPT-2 Large 774M (custom pretrained)",
    "lora": {"r": LORA_R, "alpha": LORA_ALPHA, "dropout": LORA_DROPOUT,
             "targets": ["c_attn", "c_proj"]},
    "trainable_params": trainable,
    "trainable_pct": round(trainable / total_params * 100, 2),
    "data_sources": [name for name, _ in all_datasets],
    "total_samples": len(tokenized),
    "epochs": NUM_EPOCHS,
    "effective_batch_size": eff_batch,
    "steps": result.global_step,
    "final_loss": round(result.training_loss, 4),
    "train_time_sec": round(train_time),
    "train_time_hours": round(train_time / 3600, 2),
    "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "N/A",
    "timestamp": datetime.datetime.now().isoformat(),
}

with open(f"{OUTPUT_DIR}/training_summary.json", "w") as f:
    json.dump(summary, f, indent=2, ensure_ascii=False)

print(f"\n训练摘要:")
print(json.dumps(summary, indent=2, ensure_ascii=False))
print(f"\n✅ SFT 完成! 模型已保存到 {OUTPUT_DIR}/")
sys.stdout.flush()
