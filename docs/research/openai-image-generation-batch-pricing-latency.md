# OpenAI API Key 生图模型、Batch 支持、计费与等待时间调研

> 研究对象：OpenAI 官方 API 生图/修图能力（结合 `/home/ubuntu/study/product-studio` 批量商品图生成场景）  
> 研究日期：2026-11-29  
> 资料原则：所有事实、价格、限额与模型状态均回溯至 OpenAI 官方一手文档（`developers.openai.com`、`help.openai.com`），不引用二手博客或未证实的社区估算。

---

## 核心结论速览

- **生图模型有 Batch API 吗？** **有。** OpenAI Batch API（`POST /v1/batches`）自 2026-02-10 起正式支持 GPT Image 模型，支持端点明确包含 `/v1/images/generations` 和 `/v1/images/edits`（[Batch API](https://developers.openai.com/api/docs/guides/batch)、[Create batch](https://developers.openai.com/api/reference/resources/batches/methods/create)）。当前活跃模型中，**`gpt-image-2.5-sunburst` 与 `gpt-image-2.5-flare` 明确支持 Batch**；最新发布的 `gpt-image-2.6-sunburst` / `gpt-image-2.6-flare` 在定价页已列出 Batch 折后价，但截至 2026-11-29 其模型详情页端点表仍标注 `Batch: Not supported`，上线前需实测或暂优先使用 `gpt-image-2.5-*`。
- **怎么收费？** API Key 使用 **OpenAI Platform 预付费额度（Prepaid credits）按量扣费**，与 ChatGPT Plus/Pro 订阅完全独立（[Prepaid billing](https://help.openai.com/en/articles/8264644-what-is-prepaid-billing)、[API vs ChatGPT](https://help.openai.com/en/articles/7039783-how-is-chatgpt-pricing-different-from-api-pricing)）。GPT Image 模型**按 token 计费**（文本输入 + 参考图输入 + 输出图像 token），**Batch API 统一享 50% 折扣**。以 `gpt-image-2.5-sunburst` / `flare` 生成 `1024×1024` 单图（仅计输出图像 token）为例：Standard 为 `$0.0059`（`low`）/ `$0.0132`（`medium`）/ `$0.0527`（`high`）/ `$0.0937`（`xhigh`）/ `$0.2107`（`max`），走 Batch 直接打五折（`$0.0029`–`$0.1054`）。
- **可能会比正常多等多久？** 同步生图官方标注复杂提示词**最长可达 2 分钟**（通常数秒至几十秒，受质量/尺寸/复杂度影响，且支持流式返回中间预览图）；Batch API 仅提供 **`24h` 完成窗口**（官方说明“24 小时内完成，通常会更快”，但**未公布**官方中位数或平均耗时），且需等待整批归档后统一拉取。因此走 Batch **可能比同步多等几分钟到接近 24 小时**，极端情况下超时 `expired`（未完成项不扣费，需重提）。
- **API Key 前置门槛：** 调用 GPT Image 模型前，组织账号可能需先完成 **API Organization Verification（组织身份验证）**；并发速率受账户累计充值对应的 Usage Tier（`Build` / `Launch` / `Grow`）及每分钟出图数（IPM）限制。

---

## 1. 一手资料来源总览

| 领域 | 一手来源 | 官方 URL |
|---|---|---|
| **生图与修图指南** | OpenAI Image generation guide（含官方 Token Calculator） | `https://developers.openai.com/api/docs/guides/image-generation` |
| **Responses 工具指南** | OpenAI Image generation tool guide & Create response reference | `https://developers.openai.com/api/docs/guides/tools-image-generation`、`https://developers.openai.com/api/reference/resources/responses/methods/create` |
| **Image API 接口规范** | Images Edit / Generate API reference | `https://developers.openai.com/api/reference/resources/images/methods/edit`、`https://developers.openai.com/api/reference/resources/images/methods/generate` |
| **Batch API 指南与规范** | Batch API guide & Create batch reference | `https://developers.openai.com/api/docs/guides/batch`、`https://developers.openai.com/api/reference/resources/batches/methods/create` |
| **官方定价** | OpenAI API Pricing（Standard / Batch / Tools） | `https://developers.openai.com/api/docs/pricing` |
| **视觉与图像输入计费** | Images and vision guide（GPT Image model inputs） | `https://developers.openai.com/api/docs/guides/images-vision` |
| **模型详情与状态** | 各模型详情页与 Deprecations / Changelog | `https://developers.openai.com/api/docs/models`、`https://developers.openai.com/api/docs/deprecations`、`https://developers.openai.com/api/docs/changelog` |
| **异步与加速模式** | Background mode、Flex processing、Fast mode | `https://developers.openai.com/api/docs/guides/background`、`https://developers.openai.com/api/docs/guides/flex-processing`、`https://developers.openai.com/api/docs/guides/fast-mode` |
| **鉴权、限流与计费帮助** | API keys、Rate limits、Organization Verification、Prepaid billing | `https://developers.openai.com/api/docs/guides/api-keys`、`https://developers.openai.com/api/docs/guides/rate-limits`、`https://help.openai.com/en/articles/10910291-api-organization-verification`、`https://help.openai.com/en/articles/8264644-what-is-prepaid-billing`、`https://help.openai.com/en/articles/7039783-how-is-chatgpt-pricing-different-from-api-pricing` |

---

## 2. OpenAI API Key 前置条件与当前生图模型全景

### 2.1 API Key、计费账户与权限要求

1. **与 ChatGPT 订阅独立计费（预付费制）**
   - ChatGPT（Plus / Pro 等）订阅**不包含** OpenAI API 额度，必须单独在 OpenAI Platform 开通 API 账单并预购额度（Prepaid billing），按实际调用量从余额扣费（[API vs ChatGPT pricing](https://help.openai.com/en/articles/7039783-how-is-chatgpt-pricing-different-from-api-pricing)、[Prepaid billing](https://help.openai.com/en/articles/8264644-what-is-prepaid-billing)）。
   - 预购的 API 额度不可退款且不可转让，自购买起满 1 年过期；可配置余额不足自动充值（Auto-recharge）与组织/项目级月度消费上限（[Spend limits](https://developers.openai.com/api/docs/guides/spend-limits)）。
2. **API Key 类型与作用域**
   - 官方将凭证划分为三类：本地开发使用**用户级 Project API Key**；生产应用/定时任务使用**项目 Service Account API Key**（不绑定个人账号生命周期，可配最小权限 Scope 与过期时间，便于轮换）；组织管理使用 **Admin API Key**（[API keys and service accounts](https://developers.openai.com/api/docs/guides/api-keys)）。
   - API Key 的权限同时受**密钥自身 Scope** 与**所属用户/服务账号角色权限**双重约束；限制型 Key 不会突破所属账号的有效权限。
3. **API Organization Verification（组织验证）**
   - 官方生图指南明确提示：为确保负责任使用，调用 GPT Image 模型前可能需要先在开发者控制台（`Settings > Organization > General`）完成组织验证（[Image generation](https://developers.openai.com/api/docs/guides/image-generation)、[API Organization Verification](https://help.openai.com/en/articles/10910291-api-organization-verification)）。
   - 验证流程需要提供受支持国家/地区的政府签发身份证件与人脸活体核验；一个身份证件每 90 天最多验证一个组织，验证通过后通常约 15 分钟内解锁模型访问权限。
4. **使用层级（Usage Tiers）与生图速率限制（IPM / TPM）**
   - 付费层级按组织累计购入额度自动升级，决定每分钟生图数（**IPM**）和每分钟 token 数（**TPM**）上限（[Rate limits](https://developers.openai.com/api/docs/guides/rate-limits)）：

| 层级 | 升级条件（累计预购额度） | 组织月度使用上限 | GPT-Image-2.5 等默认同步限额（IPM / TPM） |
|---|---|---|---|
| **Free** | 位于受支持国家/地区 | `$100 / 月` | 模型页未列 Free 付费生图档位（以控制台为准） |
| **Build** | 累计购入 `$5` | `$500 / 月` | `20 IPM` / `250,000 TPM` |
| **Launch** | 累计购入 `$100` | `$5,000 / 月` | `150 IPM` / `3,000,000 TPM` |
| **Grow** | 累计购入 `$500` | `$200,000 / 月` | `250 IPM` / `8,000,000 TPM` |

> 注：以上 `IPM / TPM` 取自 `gpt-image-2.5-sunburst`、`gpt-image-2.5-flare`、`gpt-image-2`、`gpt-image-1.5`、`gpt-image-1-mini` 模型页（[gpt-image-2.5-sunburst](https://developers.openai.com/api/docs/models/gpt-image-2.5-sunburst)）。`gpt-image-2.6-*` 模型页未列出固定档位表，提示直接以 [Organization Limits](https://platform.openai.com/settings/organization/limits) 页面为准。另外，官方强调“达到 Usage Tier 门槛不等于自动拥有某模型访问权限”。

---

### 2.2 当前官方生图模型状态（截至 2026-11-29）

截至 2026-11-29，DALL·E 系列与初代 `gpt-image-1` 均已关停，且多个旧款 GPT Image 模型即将于 **2026-12-01（2 天后）** 下线（[Deprecations](https://developers.openai.com/api/docs/deprecations)、[API changelog](https://developers.openai.com/api/docs/changelog)）：

| 模型 ID | 当前状态 | 下线日期 | 定位与特性 | 支持调用接口 | 模型页标注 Batch 支持 |
|---|---|---|---|---|---|
| `gpt-image-2.6-sunburst` | **Active** | 无 | 2026-11-04 发布；精细构图/编辑，支持 `complexity`、markup 标注编辑、SVG（仅生成）、GIF | `/v1/images/generations`、`/v1/images/edits`（Responses 工具参数亦已收录） | **Not supported**（见第 3.2 节说明） |
| `gpt-image-2.6-flare` | **Active** | 无 | 2026-11-04 发布；面向快速交互迭代，同样支持 `complexity` / markup / SVG / GIF | `/v1/images/generations`、`/v1/images/edits`（Responses 工具参数亦已收录） | **Not supported**（见第 3.2 节说明） |
| `gpt-image-2.5-sunburst`（快照 `2026-09-08`） | **Active** | 无 | 2026-09-08 发布；编辑精度优先，支持 `low/medium/high/xhigh/max/auto`、透明背景、inpainting、markup | `/v1/images/generations`、`/v1/images/edits`、`/v1/responses` 工具 | **Supported** |
| `gpt-image-2.5-flare`（快照 `2026-09-08`） | **Active** | 无 | 2026-09-08 发布；日常高速高质量生图，同样支持 `xhigh/max` 与透明背景 | `/v1/images/generations`、`/v1/images/edits`、`/v1/responses` 工具 | **Supported** |
| `gpt-image-2`（快照 `2026-04-21`） | **Deprecated** | **2027-02-10** | 支持灵活分辨率（最高 4K）、自动高保真输入、透明背景（preview） | `/v1/images/generations`、`/v1/images/edits`、`/v1/responses` 工具 | **Supported** |
| `gpt-image-1.5`（快照 `2025-12-16`） | **Deprecated** | **2026-12-01** | 上代主力生图模型，支持 `input_fidelity: high/low` | `/v1/images/generations`、`/v1/images/edits`、`/v1/responses` 工具 | **Supported** |
| `gpt-image-1-mini` | **Deprecated** | **2026-12-01** | 低成本轻量版，仅支持 `input_fidelity: low` | `/v1/images/generations`、`/v1/images/edits`、`/v1/responses` 工具 | **Supported** |
| `chatgpt-image-latest` | **Deprecated** | **2026-12-01** | 曾对应 ChatGPT 内置生图快照 | `/v1/images/generations`、`/v1/images/edits`、`/v1/responses` 工具 | **Supported** |
| `gpt-image-1` | **Shut down** | 2026-10-23 | 已关停，不再接受标准 API 请求 | 已移除 | 已关停 |
| `dall-e-3` / `dall-e-2` | **Shut down** | 2026-05-12 | 已彻底弃用并从 API 移除 | 已移除 | Not supported |

### 2.3 官方生图 API 端点对比

OpenAI 提供两条生图路径（[Image generation](https://developers.openai.com/api/docs/guides/image-generation)）：

1. **Image API（直调，适合单轮批量生成或修图）**
   - `POST /v1/images/generations`：纯文本生图（[Generate reference](https://developers.openai.com/api/reference/resources/images/methods/generate)）。
   - `POST /v1/images/edits`：基于 1–16 张参考图进行编辑/重绘，可选 `mask` 或 `markup`（[Edit reference](https://developers.openai.com/api/reference/resources/images/methods/edit)）。**关键更新**：2026-02-09 起 `/v1/images/edits` 原生支持 `application/json` 请求体，通过 `images: [{"file_id": "..."} | {"image_url": "..."}]` 传图，不再强制 `multipart/form-data`（[Changelog](https://developers.openai.com/api/docs/changelog)）。
2. **Responses API（内置 `image_generation` 工具，适合多轮对话修图）**
   - `POST /v1/responses`：顶层指定主线模型（`gpt-5` 及更新模型），在 `tools` 中配置 `{"type": "image_generation", "model": "gpt-image-2.5-sunburst", ...}`（[Tools: Image generation](https://developers.openai.com/api/docs/guides/tools-image-generation)）。主线模型会自动改写 `revised_prompt`，并支持基于 `previous_response_id` 或图像 ID 多轮迭代，但会额外产生主线模型的 token 费用。

---

## 3. Batch API 对生图模型的支持情况

### 3.1 官方支持的端点清单

根据 [Batch API 指南](https://developers.openai.com/api/docs/guides/batch) 与 [Create batch 接口参考](https://developers.openai.com/api/reference/resources/batches/methods/create)，`POST /v1/batches` 的 `endpoint` 参数明确列出以下 7 个端点（另 2026-03-12 Changelog 记录 `/v1/videos` 亦获 Batch 支持）：

- `/v1/images/generations`（**文生图，支持**）
- `/v1/images/edits`（**图生图 / 修图，支持**）
- `/v1/responses`（**支持**）
- `/v1/chat/completions`、`/v1/embeddings`、`/v1/completions`、`/v1/moderations`

历史演进时间线（[API changelog](https://developers.openai.com/api/docs/changelog)）：
- **2026-02-09**：`/v1/images/edits` 支持 JSON 请求体（`file_id` / `image_url`），扫清了 JSONL 批量提交修图任务的格式障碍。
- **2026-02-10**：Batch API 正式上线支持 GPT Image 模型（`gpt-image-1.5`、`gpt-image-1`、`gpt-image-1-mini`、`chatgpt-image-latest`）。
- **2026-04-21**：`gpt-image-2` 发布并同步支持 Batch API 50% 折扣。
- **2026-09-08**：`gpt-image-2.5-sunburst` / `gpt-image-2.5-flare` 发布，并在 Batch 指南中被明确列为当前推荐的 Batch 生图/修图模型。

### 3.2 各路径与各模型的 Batch 细则（重点避坑）

1. **`/v1/images/generations` 与 `/v1/images/edits` + `gpt-image-2.5-*`：官方明确支持**
   - [Batch API 指南 · Model availability](https://developers.openai.com/api/docs/guides/batch#model-availability) 原文明确说明：
     > *"GPT-Image-2.5 supports batch image generation and editing with `gpt-image-2.5-flare` and `gpt-image-2.5-sunburst`, including their `2026-09-08` snapshots. Use `/v1/images/generations` or `/v1/images/edits` and see image generation pricing for Batch rates."*
   - 两者模型详情页均明确标注 `Batch (v1/batch): Supported`（[gpt-image-2.5-sunburst](https://developers.openai.com/api/docs/models/gpt-image-2.5-sunburst)、[gpt-image-2.5-flare](https://developers.openai.com/api/docs/models/gpt-image-2.5-flare)）。
2. **`gpt-image-2.6-sunburst` / `gpt-image-2.6-flare`：官方文档存在冲突，暂勿盲信支持 Batch**
   - [Pricing 页](https://developers.openai.com/api/docs/pricing) 的 Images → Batch 价格表已列出 `gpt-image-2.6-sunburst` 和 `gpt-image-2.6-flare` 的 50% 折后单价。
   - 但截至 2026-11-29，[gpt-image-2.6-sunburst](https://developers.openai.com/api/docs/models/gpt-image-2.6-sunburst) 与 [gpt-image-2.6-flare](https://developers.openai.com/api/docs/models/gpt-image-2.6-flare) 两个模型详情页的 Endpoints 表格均明确写着 **`Batch (v1/batch): Not supported`**，且 `batch.md` 指南正文也尚未将 2.6 列入支持列表。
   - **结论**：如果需要稳定的生产 Batch 生图/修图，当前应优先选用 **`gpt-image-2.5-sunburst` / `gpt-image-2.5-flare`**；若计划切换至 2.6，需先用小批量请求实测验证或等待官方文档更新一致。
3. **`/v1/responses` Batch 内调用 `image_generation` 工具**
   - `/v1/responses` 本身是 Batch API 支持端点。截至 2026-11-29，官方 `batch.md` 与 `tools-image-generation.md` 均**未**列出针对 `image_generation` 工具的显式 Batch 禁止条款，但官方 Batch 指南针对批量生图/修图明确指引直接走 `/v1/images/generations` 或 `/v1/images/edits`（既避免主线文本模型的额外计费，也避免多一层工具调用的不确定性）。
4. **JSONL 输入格式与硬性工程限制**
   - 批量调用 `/v1/images/edits` 时，JSONL 每一行都是独立请求，示例结构如下（参数与 [Create image edit](https://developers.openai.com/api/reference/resources/images/methods/edit) JSON body 一致）：
     ```jsonl
     {"custom_id": "sku-001", "method": "POST", "url": "/v1/images/edits", "body": {"model": "gpt-image-2.5-sunburst", "prompt": "...", "images": [{"file_id": "file-abc123"}], "size": "1024x1024", "quality": "medium", "output_format": "png"}}
     ```
   - **关键限制**（[Batch API](https://developers.openai.com/api/docs/guides/batch)）：
     - **单批次上限**：最多 **50,000 条请求**，输入 `.jsonl` 文件最大 **200 MB**。对于 `/v1/images/edits`，务必优先先通过 Files API 上传原图获取 `file_id`，或传可访问的 HTTPS `image_url`，避免把 base64 data URL 塞进 JSONL 导致文件迅速撞上 200 MB 上限。
     - **单文件单模型**：同一个 Batch `.jsonl` 文件内只能请求**同一个模型**。
     - **批次创建频率**：每小时最多创建 **2,000 个 batch**。
     - **独立配额**：Batch 任务**不占用**同步 API 的 IPM / TPM 限额，而是计入独立的 **Batch/Background 排队输入 token 限额**（提交时计入输入 token，批次完成后释放；目前无输出 token 限额）。
     - **输出乱序与保留期**：输出 JSONL 的行顺序不一定与输入一致，必须用 `custom_id` 映射；输出/错误文件默认创建后 **30 天过期**（可通过 `output_expires_after` 设为 `3600` 秒至 `2592000` 秒，即 1 小时–30 天）。

### 3.3 其它异步/折扣模式是否适用于生图？

| 模式 | 价格特性 | 适用端点与模型（官方一手核实） | 是否适用于 Image API 生图？ |
|---|---|---|---|
| **Batch API** | **50% 折扣** | 支持 `/v1/images/generations`、`/v1/images/edits`（`gpt-image-2.5-*` 明确支持） | **适用** |
| **Background mode 折扣窗口（`2h` / `8h`）** | `2h` 省 30%、`8h` 省 40% | 仅限 Responses API，且目前公测仅支持 `GPT-6.2 Astra`、`GPT-6.2 Sol`、`GPT-6.1 Terra`、`GPT-6 Luna` 的模型 token 费率（[Background mode](https://developers.openai.com/api/docs/guides/background)） | **不适用于 `/v1/images/*`**；Responses 工具内图像输出 token 未声明享受该折扣 |
| **Flex processing（`service_tier: "flex"`）** | 同 Batch 价（50% 折扣），更慢且可能 429 无资源 | 仅限 Responses / Chat Completions 部分旧/中代文本模型，官方已宣布逐步退场（[Flex processing](https://developers.openai.com/api/docs/guides/flex-processing)） | **不适用** |
| **Fast mode（原 Priority，`service_tier: "fast"`）** | 约 2× Standard 价格，最高快 2.5× | 仅限 Responses / Chat Completions 支持的文本模型（[Fast mode](https://developers.openai.com/api/docs/guides/fast-mode)） | **不适用** |

---

## 4. 生图收费明细（Standard vs Batch 5 折）

### 4.1 计费组成公式

1. **直接调用 Image API（`/v1/images/generations` 或 `/v1/images/edits`）**：
   - `总费用 = 文本输入 tokens × 文本输入单价 + 图片输入 tokens（修图/参考图时） × 图片输入单价 + 图片输出 tokens × 图片输出单价`
   - 若开启流式预览（`partial_images` 为 `1`–`3`），**每张预览图额外计费 `100` 个图片输出 tokens**（[Image generation · Partial images cost](https://developers.openai.com/api/docs/guides/image-generation#partial-images-cost)）。
   - **缓存折扣限制**：对于 `gpt-image-2` 与 `gpt-image-2.5`，**Cached input 折后价仅适用于通过 Responses API `image_generation` 工具生成的图像，直调 Image API（包括 `/v1/images/edits`）不享受缓存折扣**（[Image generation · Cached input pricing](https://developers.openai.com/api/docs/guides/image-generation#cached-input-pricing)）。
   - **GPT-Image-2.6 附加项**：调节 `complexity`（`low/medium/high`）**无额外费用**；markup 标注引导编辑按常规 token 计费**无额外费用**；SVG 输出需同时支付图像模型生成参考图的费用和 SVG 编写模型的输出 token 费用（[Image generation · GPT-Image-2.6 costs](https://developers.openai.com/api/docs/guides/image-generation#gpt-image-26-costs)）。
2. **通过 Responses API `image_generation` 工具调用**：
   - 除上述图像模型 token 费用外，**额外叠加顶层主线模型（如 `gpt-6.2-sol`、`gpt-6-luna`）的输入/输出 token 费用**（[Image generation · GPT-Image-2.5 costs](https://developers.openai.com/api/docs/guides/image-generation#gpt-image-25-costs)）。

### 4.2 官方 Token 单价表（每 1M Tokens，USD）

数据全部核对自 [OpenAI API Pricing](https://developers.openai.com/api/docs/pricing)（Images → Standard & Batch）：

| 模型 | 模态 | Standard 输入 | Standard 输出 | Standard 缓存输入 | Batch 输入（5 折） | Batch 输出（5 折） | Batch 缓存输入（5 折） |
|---|---|---:|---:|---:|---:|---:|---:|
| `gpt-image-2.6-sunburst` / `flare`\* | Image | `$8.00` | `$30.00` | `$2.00` | `$4.00` | `$15.00` | `$1.00` |
| `gpt-image-2.6-sunburst` / `flare`\* | Text | `$5.00` | `-` | `$1.25` | `$2.50` | `-` | `$0.625` |
| `gpt-image-2.5-sunburst` / `flare` | Image | `$8.00` | `$30.00` | `$2.00` | `$4.00` | `$15.00` | `$1.00` |
| `gpt-image-2.5-sunburst` / `flare` | Text | `$5.00` | `-` | `$1.25` | `$2.50` | `-` | `$0.625` |
| `gpt-image-2`（Deprecated） | Image | `$8.00` | `$30.00` | `$2.00` | `$4.00` | `$15.00` | `$1.00` |
| `gpt-image-2`（Deprecated） | Text | `$5.00` | `-` | `$1.25` | `$2.50` | `-` | `$0.625` |
| `gpt-image-1.5`（12/1 下线） | Image | `$8.00` | `$32.00` | `$2.00` | `$4.00` | `$16.00` | `$1.00` |
| `gpt-image-1.5`（12/1 下线） | Text | `$5.00` | `$10.00` | `$1.25` | `$2.50` | `$5.00` | `$0.63` |
| `gpt-image-1-mini`（12/1 下线） | Image | `$2.50` | `$8.00` | `$0.25` | `$1.25` | `$4.00` | `$0.13` |
| `gpt-image-1-mini`（12/1 下线） | Text | `$2.00` | `-` | `$0.20` | `$1.00` | `-` | `$0.10` |
| `chatgpt-image-latest`（12/1 下线） | Image | `$8.00` | `$32.00` | `$2.00` | `$4.00` | `$16.00` | `$1.00` |
| `chatgpt-image-latest`（12/1 下线） | Text | `$5.00` | `$10.00` | `$1.25` | `$2.50` | `$5.00` | `$0.63` |

> \* 注：`gpt-image-2.6-*` 的 Batch 单价已出现在官方 Pricing 页，但其模型详情页 Endpoints 表目前仍标示 `Batch: Not supported`（见第 3.2 节）。

### 4.3 单张输出图片成本对比（Standard vs Batch 5 折）

> **重要提醒**：以下金额**仅包含输出图像 token 成本**，未计入文本提示词输入 token 与修图参考图输入 token。虽然 `gpt-image-2.6`、`gpt-image-2.5`、`gpt-image-2` 共享同一输出单价（Standard `$30/1M`、Batch `$15/1M`），但官方文档明确说明**不同模型在同一 `quality` 档位下消耗的图像输出 token 数量不同**，且较大非正方形分辨率有时反而比方形分辨率消耗更少输出 token（[Image generation · Calculating costs](https://developers.openai.com/api/docs/guides/image-generation#calculating-costs)）。

下表数值依据 `developers.openai.com/api/docs/guides/image-generation` 页面内置的官方 `GptImageTokenCalculator` 计算逻辑核对得出（其中 `gpt-image-2` 列与文档历史输出价表 `$0.006 / $0.053 / $0.211` 等完全吻合）：

#### A. 活跃模型：`gpt-image-2.5-sunburst` / `gpt-image-2.5-flare`

| 质量 `quality` | `1024×1024`（输出 token / Standard / **Batch 5 折**） | `1024×1536` 或 `1536×1024`（输出 token / Standard / **Batch 5 折**） | `2048×2048`（输出 token / Standard / **Batch 5 折**） |
|---|---|---|---|
| `low` | `196` tok / `$0.0059` / **`$0.0029`** | `158` tok / `$0.0047` / **`$0.0024`** | `397` tok / `$0.0119` / **`$0.0060`** |
| `medium` | `439` tok / `$0.0132` / **`$0.0066`** | `343` tok / `$0.0103` / **`$0.0051`** | `892` tok / `$0.0268` / **`$0.0134`** |
| `high` | `1,756` tok / `$0.0527` / **`$0.0263`** | `1,372` tok / `$0.0412` / **`$0.0206`** | `3,568` tok / `$0.1070` / **`$0.0535`** |
| `xhigh` | `3,122` tok / `$0.0937` / **`$0.0468`** | `2,459` tok / `$0.0738` / **`$0.0369`** | `6,343` tok / `$0.1903` / **`$0.0951`** |
| `max` | `7,024` tok / `$0.2107` / **`$0.1054`** | `5,488` tok / `$0.1646` / **`$0.0823`** | `14,272` tok / `$0.4282` / **`$0.2141`** |

#### B. 最新活跃模型：`gpt-image-2.6-sunburst` / `gpt-image-2.6-flare`

| 质量 `quality` | `1024×1024`（输出 token / Standard / Batch 定价页理论 5 折\*） | `1024×1536` 或 `1536×1024`（输出 token / Standard / Batch 5 折\*） | `2048×2048`（输出 token / Standard / Batch 5 折\*） |
|---|---|---|---|
| `low` | `823` tok / `$0.0247` / `$0.0123` | `664` tok / `$0.0199` / `$0.0100` | `1,667` tok / `$0.0500` / `$0.0250` |
| `medium` | `1,449` tok / `$0.0435` / `$0.0217` | `1,132` tok / `$0.0340` / `$0.0170` | `2,944` tok / `$0.0883` / `$0.0442` |
| `high` | `1,756` tok / `$0.0527` / `$0.0263` | `1,372` tok / `$0.0412` / `$0.0206` | `3,568` tok / `$0.1070` / `$0.0535` |
| `xhigh` | `3,122` tok / `$0.0937` / `$0.0468` | `2,459` tok / `$0.0738` / `$0.0369` | `6,343` tok / `$0.1903` / `$0.0951` |
| `max` | `7,024` tok / `$0.2107` / `$0.1054` | `5,488` tok / `$0.1646` / `$0.0823` | `14,272` tok / `$0.4282` / `$0.2141` |

> **成本差异亮点**：在 `low` 和 `medium` 档，`gpt-image-2.6` 消耗的输出 token 分别是 `gpt-image-2.5` 的 **4.2 倍** 和 **3.3 倍**（例如 `1024×1024 medium` 为 `$0.0435` vs `$0.0132`）；而在 `high` / `xhigh` / `max` 三档两者输出费用完全一致。

#### C. 即将下线/历史模型参考（Standard 输出图像单价）

数据直接取自 [Image generation · Historical output costs](https://developers.openai.com/api/docs/guides/image-generation#earlier-gpt-image-models)（Batch 均为下表价格的 50%）：

| 模型（状态） | `quality` | `1024×1024` | `1024×1536` | `1536×1024` |
|---|---|---:|---:|---:|
| `gpt-image-2`（2027-02-10 下线） | `low` / `medium` / `high` | `$0.006` / `$0.053` / `$0.211` | `$0.005` / `$0.041` / `$0.165` | `$0.005` / `$0.041` / `$0.165` |
| `gpt-image-1.5`（2026-12-01 下线） | `low` / `medium` / `high` | `$0.009` / `$0.034` / `$0.133` | `$0.013` / `$0.050` / `$0.200` | `$0.013` / `$0.050` / `$0.200` |
| `gpt-image-1-mini`（2026-12-01 下线） | `low` / `medium` / `high` | `$0.005` / `$0.011` / `$0.036` | `$0.006` / `$0.015` / `$0.052` | `$0.006` / `$0.015` / `$0.052` |
| `gpt-image-1`（已于 2026-10-23 下线） | `low` / `medium` / `high` | `$0.011` / `$0.042` / `$0.167` | `$0.016` / `$0.063` / `$0.250` | `$0.016` / `$0.063` / `$0.250` |
| `dall-e-3` / `dall-e-2`（已于 2026-05-12 下线） | — | 已下线不再提供 | 已下线不再提供 | 已下线不再提供 |

### 4.4 修图场景（`/v1/images/edits`）的输入图片计费与失败/过期扣费

- **参考图输入 token**：OpenAI 在 [Images and vision · GPT Image model inputs](https://developers.openai.com/api/docs/guides/images-vision#gpt-image-model-inputs) 明确声明，视觉模型的 patch/tile 计算器**不适用于** GPT Image 2 / 2.5 / 2.6 的生成与编辑输入；官方建议直接读取 API 返回的 `usage` 对象统计实际输入与输出 token 消耗（[Image generation · GPT-Image-2.5 costs](https://developers.openai.com/api/docs/guides/image-generation#gpt-image-25-costs)）。以 `gpt-image-2.5-*` 图片输入单价 `$8/1M`（Batch `$4/1M`）估算，若单张高保真参考图消耗约 `1,000`–`4,000` input image tokens，则每张参考图输入费用约 `$0.008`–`$0.032`（Batch 约 `$0.004`–`$0.016`），具体以响应 `usage` 为准。
- **Batch 过期与部分失败的扣费规则**：根据 [Batch API · Batch expiration](https://developers.openai.com/api/docs/guides/batch#batch-expiration)，若批次在 24 小时窗口内未能全部完成而转为 `expired`，未完成请求会被取消且写入 `error_file_id`（错误码 `batch_expired`），**只对已完成的请求按消耗的 token 收费，未完成的请求不收费**。

---

## 5. 等待时间对比：Batch 可能会比正常多等多久？

### 5.1 正常同步调用的官方耗时说明

OpenAI 官方文档**未发布**按模型/尺寸拆分的中位数或 P95 同步出图耗时表，但明确披露了以下上界与关键影响因素（[Image generation](https://developers.openai.com/api/docs/guides/image-generation)）：

- **官方延迟上界**：复杂提示词**最长可能需要 2 分钟（"Complex prompts may take up to 2 minutes to process."）**（[Limitations](https://developers.openai.com/api/docs/guides/image-generation#limitations)）。
- **核心影响因素**：
  1. **输出 token 数**：延迟与渲染所需的图像 token 数量成正比——分辨率越高、质量档位越高（`low` → `medium` → `high` → `xhigh` → `max`），耗时越长。
  2. **图像比例**：方形图通常生成最快。
  3. **规划复杂度（GPT-Image-2.6）**：提高 `complexity` 会增加生成延迟。
  4. **输出格式**：官方文档明确提示，若延迟敏感应优先使用 `jpeg`（比 `png` 更快）。
  5. **体感延迟优化**：同步接口支持 `stream` + `partial_images`（0–3 张），可在最终成图前提前展示中间画面（每张中间图多付 100 输出图像 token）。
- **大批量同步的吞吐瓶颈**：同步调用受账户 **IPM（每分钟出图数）** 限制。例如 `Build` 档仅 `20 IPM`，即使单张只需 20 秒，串行/并发跑 1,000 张图理论上至少也需要 `50 分钟` 以上，且需要自行做并发控制与 `429` 退避重试。

### 5.2 Batch API 的官方耗时承诺与机制

根据 [Batch API 指南](https://developers.openai.com/api/docs/guides/batch) 与 [Create batch 接口参考](https://developers.openai.com/api/reference/resources/batches/methods/create)：

- **唯一支持的完成窗口**：`completion_window: "24h"`。
- **官方承诺**：每个批次在 **24 小时内完成（"Each batch completes within 24 hours (and often more quickly)"）**。
- **官方是否公布中位数/平均耗时？** **没有。** OpenAI 官方文档不承诺、也不公开具体的平均排队时间或 P50/P90 完成时长，实际耗时取决于平台当时的后台空闲算力、队列拥塞程度以及批次规模。
- **无实时逐张产出**：Batch 必须经历 `validating` → `in_progress` → `finalizing` → `completed` 完整生命周期后，才生成可下载的 `output_file_id`；期间**不能流式返回**单张成图或预览图。即使中途取消（`POST /v1/batches/{id}/cancel`），等待在途请求收尾进入 `cancelled` 也**最多可能需要 10 分钟**。
- **超时风险**：若超过 24 小时未全部跑完，批次变为 `expired`，已完成结果仍可从 `output_file_id` 取回，未完成请求进入 `error_file_id`（`batch_expired`），需业务方读取后重新提交下一批。

### 5.3 直接对比：到底会多等多久？

| 维度 | 同步 Image API（Standard） | 异步 Batch API（5 折） | 相比同步“多等”的时间 |
|---|---|---|---|
| **单张/小批量（1–20 张）** | 官方上限 ~2 分钟（常规数秒至数十秒，且可流式看预览图） | 走队列调度，官方仅保证 ≤ 24 小时（常更快，但无下限保证） | **可能多等数分钟至接近 24 小时**；极端情况超时需重提 |
| **中大批量（如 1,000 张，Build 档 20 IPM）** | 受 20 IPM 限制，至少约 50 分钟+（还需应对 429 与超时重试） | 独立 Batch 排队配额，不占同步 IPM，一次性提交 ≤ 50,000 条 | 队列空闲时甚至可能与同步接近或更快；队列繁忙时**可能多等数小时至 ~23 小时** |
| **进度可见性** | 逐请求即时返回，支持 `partial_images` 流式进度 | 只能轮询 `request_counts.{completed,failed,total}`，**整批完成后才能取图** | 在整批完成前无法拿到已跑完的单张图片 |
| **适用场景** | 用户在线交互等图、单张微调、即时预览 | 夜间/离线批量商品图、大规模换背景/A-B 评测、对时效宽容但成本敏感的任务 | 用 **不确定延迟（分钟级~24h）** 换 **50% 成本下降 + 独立高配额** |

---

## 6. 结合本仓库（`product-studio`）的落地建议

经核对本仓库 `src/product_studio/app.py`、`src/product_studio/settings.py`、`src/product_studio/balance.py` 及 `src/product_studio/static/ui_logic.js`：

1. **紧急处理即将下线的模型（2026-12-01）**：仓库当前仍提供 `gpt-image-1.5` 与 `gpt-image-1-mini` 选项，这两个模型将于 **2026-12-01（2 天后）** 正式下线；`gpt-image-2` 也已标记 Deprecated（2027-02-10 下线）。建议及时下架或替换提示，并评估是否将 `gpt-image-2.6-sunburst` / `gpt-image-2.6-flare` 加入同步模式选项（注意 2.6 的 `low`/`medium` 输出费用显著高于 2.5，不要直接沿用 2.5 的单图估算价）。
2. **默认模型恰好兼容 Batch 5 折**：仓库默认推荐模型已是 `gpt-image-2.5-sunburst`，且调用的是 `/images/edits`——这正好是 OpenAI 官方目前明确支持 Batch API（50% 折扣）的活跃模型与端点组合。
3. **如果要为本应用增加“省 50% 异步批量任务”模式**：
   - 保留现有同步 `/v1/images/edits` 通道用于交互式少量修图（几秒–2 分钟内出图）。
   - 新增离线 Batch 通道：先将上传商品图逐一调用 Files API 获取 `file_id`（避免 base64 撑爆 200 MB JSONL 限制），再生成指向 `/v1/images/edits`（`model: "gpt-image-2.5-sunburst"` 或 `gpt-image-2.5-flare`）的 `.jsonl` 上传并创建 `/v1/batches`（`completion_window: "24h"`），后台轮询批次状态并在 `completed` / `expired` 后按 `custom_id` 回收成图与重试过期项。
   - **前端估算修正**：`src/product_studio/static/ui_logic.js` 中当前对 `gpt-image-2.5-*` 的估算为 `{ low: 0.015, medium: 0.04, high: 0.12 }`（接近“输出图 + 输入参考图”的同步粗估），如接入 Batch 可单独按 50% 折扣展示，并优先以响应 `usage` 字段做真实结算。
