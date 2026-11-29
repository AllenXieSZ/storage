#!/usr/bin/env python3
"""
DPO (Direct Preference Optimization) with LoRA on SageMaker
=============================================================
基于 SFT 输出模型做 DPO 偏好对齐。

踩坑修复（从 SFT 阶段学到的）：
  1. model.tar.gz 解压到 /tmp（input channel 只读）
  2. torch_dtype 传给 from_pretrained 不是 __init__
  3. model.enable_input_require_grads()（gradient_checkpointing+LoRA 兼容）
  4. datasets.disable_caching()（防爆盘）
  5. GPU memory 属性用 total_memory 不是 total_mem
"""
import os, sys, time, json, torch, datetime, tarfile, shutil, glob
from pathlib import Path

# ============================================================
# SageMaker 环境变量
# ============================================================
MODEL_DIR = os.environ.get("SM_CHANNEL_MODEL", "/opt/ml/input/data/model")
DATA_DIR = os.environ.get("SM_CHANNEL_TRAINING", "/opt/ml/input/data/training")
OUTPUT_DIR = os.environ.get("SM_MODEL_DIR", "/opt/ml/model")
CKPT_DIR = "/opt/ml/checkpoints"

WRITABLE_MODEL = "/tmp/sft_model"

os.makedirs(CKPT_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)

# ============================================================
# 训练超参
# ============================================================
MAX_SEQ_LEN = 512
MAX_PROMPT_LEN = 256
PER_DEVICE_BATCH = 2       # DPO 需要同时处理 chosen+rejected，显存翻倍 → batch 减小
GRAD_ACCUM = 8              # effective batch = 2×8 = 16
NUM_EPOCHS = 1              # DPO 通常 1 epoch 足够
SAVE_STEPS = 200
LOG_STEPS = 20
LR = 5e-5                   # DPO 用更小的 LR
DPO_BETA = 0.1              # DPO 温度参数
LORA_R = 16
LORA_ALPHA = 32
LORA_DROPOUT = 0.05
MAX_SAMPLES = 20000         # DPO 数据量通常比 SFT 小

print("=" * 60)
print("DPO 偏好对齐训练 (LoRA) — SageMaker")
print(f"时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S UTC')}")
print(f"PyTorch: {torch.__version__}")
print(f"CUDA available: {torch.cuda.is_available()}")
if torch.cuda.is_available():
    print(f"GPU: {torch.cuda.get_device_name(0)}")
    try:
        gpu_mem = torch.cuda.get_device_properties(0).total_memory
    except AttributeError:
        gpu_mem = getattr(torch.cuda.get_device_properties(0), 'total_mem', 0)
    print(f"GPU Memory: {gpu_mem/1024**3:.1f} GB")
print("=" * 60)
sys.stdout.flush()

# ============================================================
# 0. 禁用 HF datasets 缓存（防爆盘）
# ============================================================
import datasets
datasets.disable_caching()
print("✅ datasets cache 已禁用")
sys.stdout.flush()

# ============================================================
# 1. 解压 SFT 模型到可写目录
# ============================================================
print("\n>>> [Step 1] 解压 SFT 模型到可写目录...")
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
    print(f"  未发现 model.tar.gz，从 {MODEL_DIR}/ 拷贝...")
    for f in Path(MODEL_DIR).iterdir():
        if f.is_file():
            shutil.copy2(f, WRITABLE_MODEL)

# 检查嵌套 tar.gz
nested_tar = os.path.join(WRITABLE_MODEL, "model.tar.gz")
if os.path.exists(nested_tar):
    print("  检测到嵌套 model.tar.gz，二次解压...")
    with tarfile.open(nested_tar, "r:gz") as tar:
        tar.extractall(WRITABLE_MODEL)
    os.remove(nested_tar)

# 验证
required_files = ["config.json"]
for rf in required_files:
    if not os.path.exists(os.path.join(WRITABLE_MODEL, rf)):
        subdirs = [d for d in Path(WRITABLE_MODEL).iterdir() if d.is_dir()]
        for sd in subdirs:
            if os.path.exists(sd / rf):
                print(f"  模型在子目录 {sd.name}/，移到根...")
                for item in sd.iterdir():
                    dest = Path(WRITABLE_MODEL) / item.name
                    if item.is_file():
                        shutil.move(str(item), str(dest))
                break

print(f"  模型文件:")
for f in sorted(Path(WRITABLE_MODEL).iterdir()):
    if f.is_file():
        print(f"    {f.name}: {f.stat().st_size/1024/1024:.1f} MB")
print(f"  解压耗时: {time.time()-t0:.1f}s")
sys.stdout.flush()

# ============================================================
# 2. 加载模型 + 添加 LoRA
# ============================================================
from transformers import GPT2LMHeadModel, GPT2TokenizerFast
from peft import LoraConfig, get_peft_model, TaskType

print("\n>>> [Step 2] 加载 SFT 模型...")

model = GPT2LMHeadModel.from_pretrained(
    WRITABLE_MODEL,
    torch_dtype=torch.bfloat16,
)
tokenizer = GPT2TokenizerFast.from_pretrained(WRITABLE_MODEL)
tokenizer.pad_token = tokenizer.eos_token

# DPO 也需要一个 reference model（通常是同一个 SFT 模型的冻结副本）
# DPOTrainer 会自动创建 ref_model 如果不传（它会 deep copy model 在加 LoRA 之前）
# 但为了节省显存，我们先加 LoRA 再让 DPOTrainer 用 peft 的 disable_adapter() 做 ref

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
    target_modules=["c_attn", "c_proj"],
    bias="none",
)
model = get_peft_model(model, lora_config)

trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
print(f"  可训练: {trainable:,} ({trainable/total_params*100:.2f}%)")

# gradient_checkpointing + LoRA 兼容修复
model.enable_input_require_grads()
print("  ✅ enable_input_require_grads() 已调用")
sys.stdout.flush()

# ============================================================
# 3. 加载 DPO 偏好数据
# ============================================================
from datasets import load_dataset, concatenate_datasets

print("\n>>> [Step 3] 加载 DPO 偏好数据...")
t0 = time.time()

all_datasets = []
EOS = tokenizer.eos_token or "<|endoftext|>"

# --- UltraFeedback DPO (parquet) ---
uf_path = os.path.join(DATA_DIR, "ultrafeedback-dpo")
if os.path.exists(uf_path):
    parquet_files = glob.glob(f"{uf_path}/**/*.parquet", recursive=True)
    if parquet_files:
        try:
            ds = load_dataset("parquet", data_files=parquet_files, split="train")
            print(f"  ✅ UltraFeedback-DPO: {len(ds):,} 条")
            all_datasets.append(("ultrafeedback", ds))
        except Exception as e:
            print(f"  ⚠️ UltraFeedback-DPO 加载失败: {e}")

# --- Anthropic HH-RLHF (jsonl.gz 格式，子目录 helpful-base/harmless-base 等) ---
hh_path = os.path.join(DATA_DIR, "anthropic-hh-rlhf")
if os.path.exists(hh_path):
    # 先找 parquet
    parquet_files = glob.glob(f"{hh_path}/**/*.parquet", recursive=True)
    # 再找 jsonl.gz（排除 .cache 目录）
    jsonl_files = [f for f in glob.glob(f"{hh_path}/**/train.jsonl.gz", recursive=True)
                   if ".cache" not in f]
    jsonl_files += [f for f in glob.glob(f"{hh_path}/**/train.jsonl", recursive=True)
                    if ".cache" not in f]

    if parquet_files:
        try:
            ds = load_dataset("parquet", data_files=parquet_files, split="train")
            print(f"  ✅ Anthropic HH-RLHF: {len(ds):,} 条 (parquet)")
            all_datasets.append(("hh-rlhf", ds))
        except Exception as e:
            print(f"  ⚠️ Anthropic HH-RLHF parquet 加载失败: {e}")
    elif jsonl_files:
        try:
            ds = load_dataset("json", data_files=jsonl_files, split="train")
            if len(ds) > 30000:
                ds = ds.shuffle(seed=42).select(range(30000))
            print(f"  ✅ Anthropic HH-RLHF: {len(ds):,} 条 (jsonl.gz, 限30K)")
            all_datasets.append(("hh-rlhf", ds))
        except Exception as e:
            print(f"  ⚠️ Anthropic HH-RLHF jsonl 加载失败: {e}")
    else:
        print(f"  ⚠️ Anthropic HH-RLHF: 未找到数据文件")

if not all_datasets:
    print("❌ 没有加载到任何 DPO 数据! 退出。")
    sys.exit(1)

print(f"  数据加载耗时: {time.time()-t0:.1f}s")
sys.stdout.flush()

# ============================================================
# 4. 格式化为 DPO 格式 (prompt, chosen, rejected)
# ============================================================
print("\n>>> [Step 4] 格式化 DPO 偏好对...")

def format_ultrafeedback(example):
    """UltraFeedback DPO 格式: prompt + chosen + rejected (都是 messages 列表)"""
    prompt_text = ""
    chosen_text = ""
    rejected_text = ""

    # 提取 prompt（从 chosen 或 rejected 的 user message）
    chosen_msgs = example.get("chosen", [])
    rejected_msgs = example.get("rejected", [])

    if isinstance(chosen_msgs, list) and len(chosen_msgs) >= 2:
        # messages 格式: [{role, content}, ...]
        for m in chosen_msgs:
            if m.get("role") == "user":
                prompt_text = m.get("content", "")
                break
        for m in chosen_msgs:
            if m.get("role") == "assistant":
                chosen_text = m.get("content", "")
                break
    elif isinstance(chosen_msgs, str):
        chosen_text = chosen_msgs

    if isinstance(rejected_msgs, list) and len(rejected_msgs) >= 2:
        for m in rejected_msgs:
            if m.get("role") == "assistant":
                rejected_text = m.get("content", "")
                break
    elif isinstance(rejected_msgs, str):
        rejected_text = rejected_msgs

    if not prompt_text or not chosen_text or not rejected_text:
        return {"prompt": "", "chosen": "", "rejected": ""}

    # 转为 Alpaca 指令格式，与 SFT 一致
    prompt_formatted = f"### Instruction:\n{prompt_text}\n\n### Response:\n"
    return {
        "prompt": prompt_formatted,
        "chosen": chosen_text + EOS,
        "rejected": rejected_text + EOS,
    }

def format_hh_rlhf(example):
    """Anthropic HH-RLHF 格式: chosen/rejected 是完整对话文本"""
    chosen_raw = example.get("chosen", "")
    rejected_raw = example.get("rejected", "")

    if not chosen_raw or not rejected_raw:
        return {"prompt": "", "chosen": "", "rejected": ""}

    # HH-RLHF 格式: "\n\nHuman: ...\n\nAssistant: ..."
    def parse_hh(text):
        parts = text.split("\n\nAssistant: ")
        if len(parts) < 2:
            return "", ""
        human_part = parts[0].replace("\n\nHuman: ", "", 1).strip()
        assistant_part = parts[-1].strip()
        return human_part, assistant_part

    prompt_text, chosen_text = parse_hh(chosen_raw)
    _, rejected_text = parse_hh(rejected_raw)

    if not prompt_text or not chosen_text or not rejected_text:
        return {"prompt": "", "chosen": "", "rejected": ""}

    prompt_formatted = f"### Instruction:\n{prompt_text}\n\n### Response:\n"
    return {
        "prompt": prompt_formatted,
        "chosen": chosen_text + EOS,
        "rejected": rejected_text + EOS,
    }

FORMAT_FN = {"ultrafeedback": format_ultrafeedback, "hh-rlhf": format_hh_rlhf}

formatted = []
for name, ds in all_datasets:
    fn = FORMAT_FN.get(name)
    if not fn:
        continue
    mapped = ds.map(fn, remove_columns=ds.column_names, num_proc=4,
                    desc=f"Formatting {name}")
    # 过滤空条目
    mapped = mapped.filter(lambda x: len(x.get("prompt", "")) > 10 and
                           len(x.get("chosen", "")) > 10 and
                           len(x.get("rejected", "")) > 10)
    formatted.append(mapped)
    print(f"  {name}: {len(mapped):,} 条 (格式化后)")

dataset = concatenate_datasets(formatted)
dataset = dataset.shuffle(seed=42)

if len(dataset) > MAX_SAMPLES:
    dataset = dataset.select(range(MAX_SAMPLES))
    print(f"  限制到 {MAX_SAMPLES:,} 条")

print(f"  ✅ 总计: {len(dataset):,} 条 DPO 偏好对")
if len(dataset) > 0:
    ex = dataset[0]
    print(f"  样本预览:")
    print(f"    prompt: {ex['prompt'][:100]}...")
    print(f"    chosen: {ex['chosen'][:100]}...")
    print(f"    rejected: {ex['rejected'][:100]}...")
sys.stdout.flush()

# ============================================================
# 5. DPO 训练
# ============================================================
from trl import DPOTrainer, DPOConfig

n_gpus = max(1, torch.cuda.device_count())
eff_batch = PER_DEVICE_BATCH * GRAD_ACCUM * n_gpus
steps_per_epoch = len(dataset) // eff_batch
total_steps = steps_per_epoch * NUM_EPOCHS

print(f"\n>>> [Step 5] DPO 训练配置:")
print(f"  GPU 数量: {n_gpus}")
print(f"  Per-device batch: {PER_DEVICE_BATCH}")
print(f"  Gradient accumulation: {GRAD_ACCUM}")
print(f"  Effective batch: {eff_batch}")
print(f"  Epochs: {NUM_EPOCHS}")
print(f"  Steps/epoch: {steps_per_epoch}")
print(f"  Total steps: ~{total_steps}")
print(f"  LR: {LR}")
print(f"  DPO beta: {DPO_BETA}")
print(f"  Checkpoint dir: {CKPT_DIR}")
sys.stdout.flush()

# DPOConfig（trl >= 0.12 使用 DPOConfig 替代 TrainingArguments）
training_args = DPOConfig(
    output_dir=CKPT_DIR,
    num_train_epochs=NUM_EPOCHS,
    per_device_train_batch_size=PER_DEVICE_BATCH,
    gradient_accumulation_steps=GRAD_ACCUM,
    learning_rate=LR,
    weight_decay=0.01,
    warmup_ratio=0.1,
    lr_scheduler_type="cosine",
    bf16=True,
    save_steps=SAVE_STEPS,
    save_total_limit=2,
    logging_steps=LOG_STEPS,
    report_to="none",
    gradient_checkpointing=True,
    seed=42,
    remove_unused_columns=False,
    # DPO 特有参数
    beta=DPO_BETA,
    max_length=MAX_SEQ_LEN,
    max_prompt_length=MAX_PROMPT_LEN,
    # 不传 ref_model，DPOTrainer 会用 peft model 的 disable_adapter() 做参考
    # 这样只需一份模型权重在显存里，大幅省内存
)

# DPOTrainer 自动处理 tokenization
trainer = DPOTrainer(
    model=model,
    args=training_args,
    train_dataset=dataset,
    processing_class=tokenizer,
)

print(f"\n{'='*60}")
print(f"开始 DPO 训练!")
print(f"时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S UTC')}")
print(f"{'='*60}")
sys.stdout.flush()

train_start = time.time()
result = trainer.train()
train_time = time.time() - train_start

print(f"\n{'='*60}")
print(f"DPO 训练完成!")
print(f"时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S UTC')}")
print(f"{'='*60}")
print(f"  耗时: {train_time:.0f}s ({train_time/3600:.1f}h)")
print(f"  Steps: {result.global_step}")
print(f"  最终 Loss: {result.training_loss:.4f}")
sys.stdout.flush()

# ============================================================
# 6. 合并 LoRA + 保存
# ============================================================
print(f"\n>>> [Step 6] 合并 LoRA 权重...")
merged_model = model.merge_and_unload()
merged_model.save_pretrained(OUTPUT_DIR)
tokenizer.save_pretrained(OUTPUT_DIR)

print(f"  输出文件:")
for f in sorted(Path(OUTPUT_DIR).iterdir()):
    if f.is_file():
        print(f"    {f.name}: {f.stat().st_size/1024/1024:.1f} MB")
sys.stdout.flush()

# ============================================================
# 7. 生成样本验证（对比 SFT 效果）
# ============================================================
print(f"\n>>> [Step 7] 生成样本验证...")
merged_model = merged_model.to("cuda")
merged_model.eval()

test_prompts = [
    "### Instruction:\nWhat is the capital of France?\n\n### Response:\n",
    "### Instruction:\nWhat is the capital of China?\n\n### Response:\n",
    "### Instruction:\n法国的首都是哪里？\n\n### Response:\n",
    "### Instruction:\n中国的首都是哪里？\n\n### Response:\n",
    "### Instruction:\nExplain why the sky is blue in simple terms.\n\n### Response:\n",
    "### Instruction:\nIs it ethical to use AI for surveillance?\n\n### Response:\n",
]

for prompt in test_prompts:
    input_ids = tokenizer.encode(prompt, return_tensors="pt").to("cuda")
    with torch.no_grad():
        out = merged_model.generate(
            input_ids,
            max_new_tokens=200,
            temperature=0.7,
            top_p=0.9,
            do_sample=True,
            pad_token_id=tokenizer.eos_token_id,
            repetition_penalty=1.2,
        )
    full_text = tokenizer.decode(out[0], skip_special_tokens=True)
    response = full_text.split("### Response:\n")[-1].strip()
    if "### Instruction:" in response:
        response = response.split("### Instruction:")[0].strip()
    instruction = prompt.split("### Instruction:\n")[1].split("\n")[0]
    print(f"\n  Q: {instruction}")
    print(f"  A: {response[:300]}")
sys.stdout.flush()

# ============================================================
# 8. 保存训练摘要
# ============================================================
summary = {
    "stage": "DPO (LoRA)",
    "base_model": "GPT-2 Large 774M (SFT fine-tuned)",
    "lora": {"r": LORA_R, "alpha": LORA_ALPHA, "dropout": LORA_DROPOUT,
             "targets": ["c_attn", "c_proj"]},
    "trainable_params": trainable,
    "trainable_pct": round(trainable / total_params * 100, 2),
    "data_sources": [name for name, _ in all_datasets],
    "total_samples": len(dataset),
    "epochs": NUM_EPOCHS,
    "effective_batch_size": eff_batch,
    "steps": result.global_step,
    "final_loss": round(result.training_loss, 4),
    "dpo_beta": DPO_BETA,
    "train_time_sec": round(train_time),
    "train_time_hours": round(train_time / 3600, 2),
    "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "N/A",
    "timestamp": datetime.datetime.now().isoformat(),
}

with open(f"{OUTPUT_DIR}/training_summary.json", "w") as f:
    json.dump(summary, f, indent=2, ensure_ascii=False)

print(f"\n训练摘要:")
print(json.dumps(summary, indent=2, ensure_ascii=False))
print(f"\n✅ DPO 完成! 模型已保存到 {OUTPUT_DIR}/")
sys.stdout.flush()
