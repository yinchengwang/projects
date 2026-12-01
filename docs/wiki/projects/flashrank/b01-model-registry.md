---
project: flashrank
feature: model-registry
title: 模型文件注册表
page_type: feature
schema_version: 1
refs:
  - path: flashrank/Config.py
    symbols: [model_file_map, default_model]
---
## 一句话职责

用一张 7 项的字典把模型名映射到权重文件名，并单独声明默认模型 `ms-marco-TinyBERT-L-2-v2`。

## 机制是什么

**`Config.py` 只有 21 行，其中 `model_file_map` 占了 9 行（第 12–20 行）**——**这是 flashrank 最像「配置中心」的地方**。它的完整内容是一张字面量字典：

```python
model_file_map = {
    "ms-marco-TinyBERT-L-2-v2": "flashrank-TinyBERT-L-2-v2.onnx",
    "ms-marco-MiniLM-L-12-v2": "flashrank-MiniLM-L-12-v2_Q.onnx",
    "ms-marco-MultiBERT-L-12": "flashrank-MultiBERT-L12_Q.onnx",
    "rank-T5-flan": "flashrank-rankt5_Q.onnx",
    "ce-esci-MiniLM-L12-v2": "flashrank-ce-esci-MiniLM-L12-v2_Q.onnx",
    "rank_zephyr_7b_v1_full": "rank_zephyr_7b_v1_full.Q4_K_M.gguf",
    "miniReranker_arabic_v1": "miniReranker_arabic_v1.onnx"
}
```

**7 个模型分成两类：6 个 ONNX 文件与 1 个 GGUF 文件。** 文件名后缀里还藏着信息：`_Q` 表示量化版（MiniLM-L-12-v2_Q、MultiBERT-L12_Q、rankt5_Q、ce-esci_MiniLM-L12-v2_Q），`Q4_K_M` 表示 rank_zephyr 的 4-bit 量化。README 的模型表给了大小对照：TinyBERT ~4MB、MiniLM ~34MB、rank-T5 ~110MB、MultiBERT ~150MB、rank_zephyr ~4GB——**这张表是「超轻量」定位的量化证据：默认模型只有 4MB**。

**默认模型在上一行单独定义：`default_model = "ms-marco-TinyBERT-L-2-v2"`。** 它既是 `Ranker.__init__` 的 `model_name` 默认值，也是 `README` 里 `Ranker(max_length=128)` 示例实际使用的模型。**「把默认值抽成常量」让 `Ranker` 的签名不必重复字符串，也让调用方能 `from flashrank.Config import default_model` 查到当前默认**。

**`default_cache_dir = "/tmp"` 也在同一区域（第 10 行）。** 它和 `default_model` 一样是模块级常量，被 `Ranker.__init__` 的签名引用。**README 的 Deployment patterns 一节专门提醒：AWS Lambda 等 serverless 环境整个 VM 只读，要用 `cache_dir="/opt"` 覆盖默认值**——这说明 `/tmp` 默认值的适用面有限。

## 怎么实现的

**这是一张「纯数据、零逻辑」的表。** `Config.py` 里没有函数、没有类、没有校验——只有 3 个 `os.environ` / `urljoin` 调用、1 个集合、4 个常量。**所有消费都在 `Ranker.py` 里完成**：

- `Ranker.__init__` 用 `model_file_map[model_name]` 取文件名，拼 `self.model_path = self.model_dir / model_file`；
- `_prepare_model_dir` 检查 `self.model_path.exists()`，不存在就下载；
- `model_name in listwise_rankers` 判断是不是 GGUF 那条路（这张表里只有 `rank_zephyr_7b_v1_full` 命中）。

**文件名与模型名不是简单的一一对应，而是「重命名 + 量化后缀」。** 例如上游模型名是 `rank-T5-flan`（来自 bergum/rank-T5-flan），映射到 `flashrank-rankt5_Q.onnx`——**加了 `flashrank-` 前缀、缩写、加 `_Q` 量化标记**。这说明注册表实际上描述的是「flashrank 自己托管在 HF 上的产物名」，而不是上游原始权重名。

**`model_file_map[model_name]` 是硬索引，没有 `.get()` 兜底。** 传一个表里没有的模型名会当场 `KeyError`。**这跟「注册表是封闭集合」的设计一致：flashrank 不支持用户自带 ONNX 文件，模型集只能靠改 `Config.py` 扩展**。README 的 roadmap 里只有 InRanker 一个待加模型，印证了「表由维护者维护」的模式。

**键的顺序有隐含的信息层级。** 前 3 个是 ms-marco 系列（默认/最佳 cross-encoder/多语言），第 4 个是 rank-T5（最佳非 cross-encoder），第 5 个是电商 ESCI 微调版，第 6 个是 listwise GGUF，第 7 个是阿拉伯语专用。**README 的模型表按同样顺序给出描述、大小与 Model card 链接**——注册表与文档是同一份信息的两种表达。

## 关键取舍

**源码事实：** `flashrank/Config.py`（21 行）第 10–20 行定义 `default_cache_dir = "/tmp"`、`default_model = "ms-marco-TinyBERT-L-2-v2"` 与 7 项 `model_file_map`；其中 6 项 `.onnx`、1 项 `.gguf`（`rank_zephyr_7b_v1_full.Q4_K_M.gguf`），多项带 `_Q` 量化后缀。`Ranker.py` 用 `model_file_map[model_name]` 硬取键，无 `.get()` 兜底。

**架构推论：** 「7 项封闭注册表」让模型选择变成有限枚举，行为可预测，但不支持用户自带权重。

**架构推论：** 「文件名重命名 + _Q 量化后缀」说明表描述的是 flashrank 自有产物，而非上游原始权重——**注册表同时承担了「命名规范」的职责**。

**架构推论：** 「默认值单独成常量」让签名简洁，也让默认行为可被查询和替换。

**架构推论：** 「/tmp 默认缓存目录」在无 serverless 场景够用，但 Lambda 只读文件系统下必须覆盖——**默认值偏向本地开发而非生产部署**。

**架构推论：** 「硬索引 KeyError」让拼错模型名立刻失败，比静默回落到默认模型更安全。

**而有一处主核明显更强：** 主核的配置参数有 `pg_settings.source` 标注来源（default / config file / command line），还能用 `ALTER SYSTEM` 在运行期修改；flashrank 的注册表是模块级常量，**运行时无法新增模型，改表必须改源码并重新安装**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `flashrank/Config.py` | `model_file_map` | 模型名→文件名映射（7 项） |
| `flashrank/Config.py` | `default_model` | 默认模型 TinyBERT-L-2-v2 |

## 参考

- [flashrank 源码仓库](https://github.com/PrithivirajDamodaran/FlashRank)
- [flashrank 源码：flashrank/Config.py](https://github.com/PrithivirajDamodaran/FlashRank/blob/main/flashrank/Config.py)
- [Hugging Face 模型仓库：prithivida/flashrank](https://huggingface.co/prithivida/flashrank)

## 与主核 / AI 的关系

**`model_file_map` 相当于主核的系统目录（`catalog/`）+ `pg_settings` 的默认值表。** PG 用 `pg_class` / `pg_attribute` 记录对象元数据，flashrank 用一张 7 项的 dict 记录「模型名 → 文件名」。差别在规模与严格度：PG 的 catalog 有事务保护与一致性约束，flashrank 的 dict 是模块级常量，进程启动后不可变、不可扩展。

**键名即契约，对应主核的 `pg_settings.name` 唯一约束。** `model_file_map` 的 7 个键被 `Ranker.__init__` 用 `model_file_map[model_name]` 硬取；写错键直接 KeyError。PG 里 `ALTER SYSTEM SET` 一个不存在的参数会报 `unrecognized configuration parameter`——**两者都把「名字不存在」当硬错误，不提供模糊回落**。

**值是裸文件名（不含路径），对应主核里 `relpath` 与 `data_directory` 的分离。** `model_file_map` 只给 `flashrank-TinyBERT-L-2-v2.onnx` 这样的文件名，路径由 `self.cache_dir / model_name / model_file` 三段拼出。**「名字与位置分离」让同一张表在不同 cache_dir 下复用**——和 PG 把表逻辑名与物理文件节点（relfilenode）分开是同一思路。

**7 个模型覆盖三类后端，但没有能力元数据。** 表里混着 6 个 `.onnx` 和 1 个 `.gguf`，谁走哪条路要靠另一张表 `listwise_rankers` 判断；**文件名后缀并不能驱动分派**。主核里类似信息会进 `pg_am` 的能力标志（`amcanorder`、`amcanreturn` 等），planner 直接读；flashrank 把「能力」散在两张表和一个集合里。

对 agent 工程最直接的价值有五条。其一，**用一张表集中声明可用资源**：模型名到文件名的映射只有一处。其二，**名字与位置分离**：表里只放逻辑名，路径在消费端拼。其三，**默认值要显式命名**：`default_model` 单独提出来，调用方不必知道表内容。其四，**元数据缺失要警觉**：后缀、大小、后端类型散在不同位置，容易不一致。其五，**注册表是隐式契约**：错误键名应当给出比 KeyError 更友好的提示。
