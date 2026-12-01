---
project: flashrank
feature: tokenizer-config
title: 分词器截断与填充配置
page_type: feature
schema_version: 1
refs:
  - path: flashrank/Ranker.py
    symbols: [_get_tokenizer, enable_truncation, enable_padding, AddedToken]
---
## 一句话职责

从模型目录读取四份配置，构造 tokenizer 并设置截断上限、填充策略与特殊 token。

## 机制是什么

**`_get_tokenizer`（第 107–137 行）在一次调用里读完四份配置文件**：

```python
with open(str(self.model_dir / "config.json")) as config_file:
    config = json.load(config_file)
with open(str(self.model_dir / "tokenizer_config.json")) as tokenizer_config_file:
    tokenizer_config = json.load(tokenizer_config_file)
with open(str(self.model_dir / "special_tokens_map.json")) as tokens_map_file:
    tokens_map = json.load(tokens_map_file)
tokenizer = Tokenizer.from_file(str(self.model_dir / "tokenizer.json"))
```

**四份文件各有职责**：`config.json` 提供 `pad_token_id`（数值 id）；`tokenizer_config.json` 提供 `model_max_length`（模型可接受的最大长度）与 `pad_token`（字符串）；`special_tokens_map.json` 提供特殊 token 的名字到值映射；`tokenizer.json` 是 tokenizers 库的序列化模型本体。**这种拆分是 Hugging Face 生态的标准布局，flashrank 原样消费**。

**截断配置用 `min`：**

```python
tokenizer.enable_truncation(max_length=min(tokenizer_config["model_max_length"], max_length))
```

**`max_length` 参数（构造 Ranker 时传入，默认 512）与模型自身的 `model_max_length` 取小值**——用户不能把截断上限设得比模型支持的还长。README 特别提醒：对短 passage 用 512 会无谓拖慢响应；建议按「passage token + query token + 预留 token」估算后设置。**这是「正确性上限由模型定，性能上限由用户定」的双约束**。

**填充配置用 `pad_id` + `pad_token`：**

```python
tokenizer.enable_padding(pad_id=config["pad_token_id"], pad_token=tokenizer_config["pad_token"])
```

**为什么两个都要给？** `pad_id` 是数值 id（喂模型用），`pad_token` 是字符串（tokenizer 内部需要知道用哪个 token 文本）。**缺一个就会产生 id 与文本不一致的隐患**。填充是 batch 推理的必要条件——同一批 passage 必须补齐到相同长度才能组成 numpy 矩阵。

**特殊 token 注册分两种形态：**

```python
for token in tokens_map.values():
    if isinstance(token, str):
        tokenizer.add_special_tokens([token])
    elif isinstance(token, dict):
        tokenizer.add_special_tokens([AddedToken(**token)])
```

**字符串值直接注册；dict 值展开成 `AddedToken` 对象再注册。** `AddedToken` 来自 `tokenizers` 库（`from tokenizers import AddedToken, Tokenizer`），它支持 `content`、`lstrip`、`rstrip`、`single_word`、`normalized` 等属性——**当特殊 token 需要「左侧空格」「仅整词匹配」等精细行为时，dict 形态才能表达**。代码用 `isinstance` 分支处理，没有 else——**既非 str 也非 dict 的值被静默忽略**。

## 怎么实现的

**读取顺序有依赖：先三份 JSON，再 `Tokenizer.from_file`。** `config`、`tokenizer_config`、`tokens_map` 都是普通 `json.load`；`tokenizer.json` 则用 tokenizers 库自己的反序列化。**先拿配置再装载 tokenizer 本体**，因为后面的 `enable_truncation` / `enable_padding` 需要配置值。

**截断与填充都在 tokenizer 层面设置，而不是在 numpy 层。** `enable_truncation` / `enable_padding` 是 tokenizers 库的原生 API——**配置一次，`encode_batch` 产出的 `Encoding` 对象自动带上截断/填充后的 ids、type_ids、attention_mask**。这让 `rerank` 里的批量推理代码非常干净：只需 `e.ids`、`e.type_ids`、`e.attention_mask` 三个数组。

**`AddedToken(**token)` 是字典展开成关键字参数。** 若 `tokens_map` 里某项是 `{"content": "<pad>", "lstrip": false, ...}`，`AddedToken(**token)` 就等价于 `AddedToken(content="<pad>", lstrip=False, ...)`。**这是 Python 里把配置字典转成对象构造参数的惯用写法**，这里用于保留特殊 token 的精细属性。

**这个文件依赖 `_prepare_model_dir` 已经下载完整。** 四份文件都在 `model_dir` 里，如果只有权重文件而没有 tokenizer 配套文件，`open()` 会抛 `FileNotFoundError`。**`_prepare_model_dir` 只检查 `model_path.exists()`，不检查这些配置文件**——这是模型包完整性的隐式假设。

## 关键取舍

**源码事实：** `flashrank/Ranker.py` 的 `_get_tokenizer`（107–137 行）读 `config.json` / `tokenizer_config.json` / `special_tokens_map.json` / `tokenizer.json` 四份文件；用 `tokenizer.enable_truncation(max_length=min(tokenizer_config["model_max_length"], max_length))`、`tokenizer.enable_padding(pad_id=config["pad_token_id"], pad_token=tokenizer_config["pad_token"])` 设置截断与填充；特殊 token 按 `isinstance(token, str)` 与 `isinstance(token, dict)` 分两路，dict 走 `AddedToken(**token)`，无 else 分支。

**架构推论：** 「min 双上限」把模型硬约束与用户性能意图结合，防止越界配置。

**架构推论：** 「pad_id + pad_token 双参数」保证数值 id 与 token 文本一致，避免 batch 推理时错位。

**架构推论：** 「tokenizer 层做截断/填充」让下游 `encode_batch` 直接产出可用矩阵，推理代码极简。

**架构推论：** 「str/dict 两路注册」覆盖简单与精细两种特殊 token，但静默忽略其他类型。

**架构推论：** 「依赖四份配置文件齐全」靠模型 zip 的完整性保证，没有逐文件检查。

**而有一处主核明显更强：** 主核的 `pg_settings` 对每个参数都有 `minval` / `maxval` 与上下文（user/superuser/postmaster）约束，非法设置在 `ALTER SYSTEM` 时就被拒；flashrank 的 `max_length` 靠 `min()` 兜底，**特殊 token 的未知类型则被静默跳过，用户看不到任何警告**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `flashrank/Ranker.py` | `_get_tokenizer` | tokenizer 配置方法 |
| `flashrank/Ranker.py` | `enable_truncation` | 截断配置 |
| `flashrank/Ranker.py` | `enable_padding` | 填充配置 |
| `flashrank/Ranker.py` | `AddedToken` | 结构化特殊 token |

## 参考

- [flashrank 源码仓库](https://github.com/PrithivirajDamodaran/FlashRank)
- [flashrank 源码：flashrank/Ranker.py](https://github.com/PrithivirajDamodaran/FlashRank/blob/main/flashrank/Ranker.py)
- [Hugging Face tokenizers 文档](https://huggingface.co/docs/tokenizers/index)

## 与主核 / AI 的关系

**`min(model_max_length, max_length)` 对应主核的 `work_mem` / `statement_timeout` 双重上限。** PG 里参数既有系统级上限又有会话级设置，实际生效值取更严格者；flashrank 用 `min` 把「模型自身上限」与「用户传入上限」取小，防止用户设置超过模型能力的 max_length。**这是「用户意图不能突破硬约束」的同一纪律**。

**`enable_padding(pad_id, pad_token)` 对应主核的定长 tuple 与 NULL 位图。** PG 的 `HeapTuple` 用 `t_hoff` / `t_bits` 表达变长列与 NULL，批次处理时按固定宽度布局；flashrank 把同一批 passage 补齐到相同长度，才能组成 numpy 矩阵喂 ONNX。**差别是：PG 的 NULL 是有语义的「未知」，pad_token 只是无意义的占位**。

**`AddedToken(**token)` 对应主核的系统目录类型注册。** `special_tokens_map.json` 里的 dict 项（带 `content`、`lstrip`、`rstrip`、`single_word` 等属性）用 `AddedToken(**token)` 展开成对象；PG 里 `pg_type` / `pg_proc` 的元数据行也按列展开成结构。**都是「配置数据 → 运行时对象」的展开**。

**README 的 max_length 建议对应主核的 `EXPLAIN ANALYZE` 调优。** README 说「若最长 passage 100 token + query 16 token = 116，设 max_length=128 即可；给出 512 会拖慢响应」——**这是按实际数据分布调参，而非盲目用最大值**。主核里同理，用 `EXPLAIN ANALYZE` 看真实行数与耗时再决定 `work_mem` / `enable_*` 开关。

对 agent 工程最直接的价值有五条。其一，**上限要与模型能力取小**：用户参数不能突破硬约束。其二，**批次推理必须 padding + truncation**：矩阵输入要求定长。其三，**特殊 token 要结构化注册**：字符串与带属性的 token 分开处理。其四，**配置项要从文件读**：`config.json` / `tokenizer_config.json` 让模型自带配置。其五，**性能参数要按数据分布调**：README 的 max_length 建议值得照做。
