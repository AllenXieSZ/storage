# S3 Vectors 混合搜索（Hybrid Search）

## 特性说明

S3 Vectors 新增**混合搜索**：在同一个向量索引中同时支持向量语义搜索和 BM25 全文搜索。三种查询模式：
- **Vector-only**：纯向量相似度搜索
- **Text-only**：纯 BM25 全文搜索
- **Hybrid**：同时用向量 + 全文，用 **Reciprocal Rank Fusion (RRF)** 合并排名

写入时用 `PutVectors` 把文本内容放在 metadata 里，创建索引时配置 `textSearchConfigurations` 指定哪些 metadata key 可全文搜索。

- **GA 日期**：2026-11-16
- **适用范围**：所有商用 Region + 中国区
- **模式**：索引自动升级为 `ENHANCED` 模式

## 测试环境

- Region: us-east-2
- AWS CLI: 2.43.1
- 测试时间: 2026-12-09

## 测试步骤

```bash
# 1. 创建 vector bucket
aws s3vectors create-vector-bucket --vector-bucket-name my-hybrid-test --region us-east-2

# 2. 创建索引（启用 content 字段的全文搜索，英文分析器）
aws s3vectors create-index \
  --vector-bucket-name my-hybrid-test \
  --index-name hybrid-test \
  --data-type float32 --dimension 3 --distance-metric cosine \
  --metadata-configuration '{
    "nonFilterableMetadataKeys": [],
    "textSearchConfigurations": [
      {"metadataKey": "content", "language": "en"}
    ]
  }' --region us-east-2

# 3. 写入 5 条带文本内容的向量
aws s3vectors put-vectors --vector-bucket-name my-hybrid-test --index-name hybrid-test \
  --vectors '[
    {"key":"doc1","data":{"float32":[1.0,0.0,0.0]},"metadata":{"content":"The cat sat on the mat near the fireplace"}},
    {"key":"doc2","data":{"float32":[0.0,1.0,0.0]},"metadata":{"content":"A dog played in the park during sunny weather"}},
    {"key":"doc3","data":{"float32":[0.0,0.0,1.0]},"metadata":{"content":"The cat chased the mouse through the garden"}},
    {"key":"doc4","data":{"float32":[0.7,0.7,0.0]},"metadata":{"content":"Birds flew over the ocean at sunset"}},
    {"key":"doc5","data":{"float32":[0.5,0.5,0.5]},"metadata":{"content":"The fireplace warmed the entire living room"}}
  ]' --region us-east-2

# 4a. Vector-only query
aws s3vectors query-vectors --vector-bucket-name my-hybrid-test --index-name hybrid-test \
  --query-vector '{"float32":[1.0,0.0,0.0]}' --top-k 3 --return-metadata --return-distance --region us-east-2

# 4b. Text-only query
aws s3vectors query-vectors --vector-bucket-name my-hybrid-test --index-name hybrid-test \
  --top-k 3 --return-metadata --return-scores \
  --query-texts '[{"text":"cat","metadataKey":"content"}]' --region us-east-2

# 4c. Hybrid query (vector + text)
aws s3vectors query-vectors --vector-bucket-name my-hybrid-test --index-name hybrid-test \
  --query-vector '{"float32":[1.0,0.0,0.0]}' --top-k 5 --return-metadata --return-distance --return-scores \
  --query-texts '[{"text":"fireplace","metadataKey":"content"}]' --region us-east-2

# 5. 清理
aws s3vectors delete-index --vector-bucket-name my-hybrid-test --index-name hybrid-test --region us-east-2
aws s3vectors delete-vector-bucket --vector-bucket-name my-hybrid-test --region us-east-2
```

## 测试结果

### Vector-only: 查询向量 [1,0,0]

| 排名 | Key | Distance | 内容 |
|---|---|---|---|
| 1 | doc1 | 0.000 | The cat sat on the mat near the fireplace |
| 2 | doc4 | 0.293 | Birds flew over the ocean at sunset |
| 3 | doc5 | 0.423 | The fireplace warmed the entire living room |

✅ 按余弦距离排序，doc1 完美匹配

### Text-only: 搜索 "cat"

| 排名 | Key | BM25 Score | 内容 |
|---|---|---|---|
| 1 | doc1 | 0.889 | The cat sat on the mat near the **fireplace** |
| 2 | doc3 | 0.889 | The **cat** chased the mouse through the garden |

✅ 只返回包含 "cat" 的两篇文档，BM25 评分相同（词频均为 1）

### Hybrid: 向量 [1,0,0] + 文本 "fireplace"

| 排名 | Key | Fused Score | Vector Dist | BM25 | 内容 |
|---|---|---|---|---|---|
| 1 | **doc1** | **0.0333** | 0.000 | 0.889 | The cat sat on the mat near the **fireplace** |
| 2 | **doc5** | **0.0325** | 0.423 | 0.889 | The **fireplace** warmed the entire living room |
| 3 | doc4 | 0.0164 | 0.293 | - | Birds flew over the ocean at sunset |
| 4 | doc2 | 0.0159 | 1.000 | - | A dog played in the park |
| 5 | doc3 | 0.0156 | 1.000 | - | The cat chased the mouse |

✅ **Hybrid 搜索的精髓**：
- doc1 同时在**向量维度**（distance=0，最相似）和**文本维度**（包含 "fireplace"）排第一 → fused score 最高
- doc5 文本里有 "fireplace"（BM25=0.889）但向量较远（0.423）→ 排第 2
- doc4 向量近（0.293）但文本不含 "fireplace" → 排第 3
- **RRF 融合实现了"语义相近"和"精确关键词匹配"的双重排序**

### Text-only: 搜索 "fireplace"

| 排名 | Key | BM25 Score | 内容 |
|---|---|---|---|
| 1 | doc1 | 0.889 | ...near the **fireplace** |
| 2 | doc5 | 0.889 | The **fireplace** warmed... |

✅ 纯文本模式只返回包含关键词的文档

## 与文档对比

| 文档描述 | 实测结果 | 一致？ |
|---|---|---|
| 用 PutVectors 存储文本 + 向量 | ✅ metadata 里的 content 字段可全文搜索 | ✅ |
| 三种查询模式 | ✅ vector/text/hybrid 全部验证 | ✅ |
| BM25 全文排名 | ✅ 返回 bm25Scores | ✅ |
| RRF 混合排名 | ✅ 返回 fused score，合理融合两个维度 | ✅ |
| 语言分析器 | ✅ 创建时指定 language="en" | ✅ |
| ENHANCED 模式 | ✅ indexMode="ENHANCED" | ✅ |

## 结论

Hybrid Search 是 S3 Vectors 的重要升级。以前纯向量搜索的问题是：语义相近但关键词不匹配时排名可能不理想（比如用户搜 "fireplace" 但向量维度最近的结果里没有这个词）。现在 Hybrid 模式用 RRF 融合，同时兼顾"意思相近"和"精确包含关键词"，特别适合 RAG（检索增强生成）场景。

实测延迟在秒级以下，API 使用体验和纯向量搜索一致，只多了 `--query-texts` 参数。
