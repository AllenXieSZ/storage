# EBS gp3 vs gp3a 月成本对比计算器

单文件静态网页（`index.html`），用滑动条调整 **容量 / IOPS / 吞吐 / 实际使用率**，实时对比 gp3 与 gp3a（General Purpose Adaptive）的月成本、年成本和差价百分比，并画出"节省 vs 使用量"曲线，标出分界点。

- 在线版：https://d2ukyaukunu0lv.cloudfront.net/ebs-gp3a-calc/index.html
- 本地使用：直接用浏览器打开 `index.html`，无需任何依赖

## 单价（US East N. Virginia / Ohio 按需价，AWS Price List API，2026-12-29）

| 计费项 | gp3 | gp3a |
|---|---|---|
| 存储 | $0.08/GB-月（按**预置**容量） | $0.08/GB-月（单卷前 500 GB）、$0.06/GB-月（单卷超过 500 GB 的部分），按**实际使用量** |
| IOPS | 含 3,000 免费，超出 $0.005/IOPS-月 | 无免费额度，最低 1,000，$0.005/IOPS-月 |
| 吞吐 | 含 125 MiB/s 免费，超出 $0.04/MiB/s-月 | 无免费额度，最低 125，$0.04/MiB/s-月 |

## 重要结论

1. **gp3a 固定多付约 $20/月**：等于 gp3 免费基线的价值（3,000×$0.005 + 125×$0.04）。gp3a 只开 1,000 IOPS 时，多付的部分为 $10。两者超出基线部分的单价相同，所以 IOPS / 吞吐开多大，基本不影响谁更划算。
2. **分界点一：卷写满时约 1,500 GB 打平**，由 (U−500)×$0.02 = $20 得出。超过后 gp3a 越大越省，节省比例的上限逼近 25%。例如 16 TB 写满时省 22.7%。
3. **分界点二：空闲空间超过约 250 GB，gp3a 更便宜**（$20 ÷ $0.08 = 250）。
4. **小于 250 GiB 的卷始终用 gp3**：卷全空也最多省 $20，抵不过固定多付的部分。

   第 2～4 条由价格推导，与 [User Guide 的 "How to choose between gp3a and gp3 volumes"](https://docs.aws.amazon.com/ebs/latest/userguide/general-purpose.html#choose-gp3a-gp3) 三条官方建议一致：<250 GiB 用 gp3，>1.5 TiB 用 gp3a，空闲空间 >250 GiB 用 gp3a。
5. **省钱依赖 TRIM**：gp3 改 gp3a 时，TrimOnAttach 默认开启，但需要 detach / attach 一次才生效；操作系统还要发出 TRIM（fstrim / discard），已删除的块才不计费。
6. **gp3a 不支持 Multi-AZ**。其余规格与 gp3 相同（64 TiB / 80,000 IOPS / 2,000 MiB/s），可以通过 Elastic Volumes 在线切换。

## 口径与限制

- 价格表用 GB 计价，User Guide 用 GiB，本页面按 1:1 处理。AWS 实际按哪个单位计费未逐项核实。
- 按整月 730 小时计算，不含快照和数据传输费用。其他 Region 单价可能不同。
- gp3a 的 IOPS 与容量比例限制文档未写明，页面只校验了 gp3 的 500 IOPS/GiB 和 0.25 MiB/s per IOPS。

## 部署方式（安全合规）

- S3 私有桶 + CloudFront OAC：Block Public Access 全开，直接访问 S3 返回 403。
- 只允许 HTTPS（HTTP 自动 301 跳转），只允许 GET/HEAD。
- 挂 AWS 托管的 `SecurityHeadersPolicy`，响应带 HSTS、X-Content-Type-Options、X-Frame-Options、Referrer-Policy。
- 页面不加载任何外部 JS / CSS / 字体，不收集任何数据；DOM 更新用 `textContent`，不用 `innerHTML`。

## 来源

- [Amazon EBS User Guide – General Purpose SSD volumes](https://docs.aws.amazon.com/ebs/latest/userguide/general-purpose.html)
- [Amazon EBS Pricing](https://aws.amazon.com/ebs/pricing/)
- AWS Price List API：`aws pricing get-products --service-code AmazonEC2 --filters Type=TERM_MATCH,Field=volumeApiName,Value=gp3a`
