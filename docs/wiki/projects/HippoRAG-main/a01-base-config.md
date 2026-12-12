---
project: hipporag_main
feature: base-config
title: BaseConfig 单一配置与启动期校验
page_type: feature
schema_version: 2
refs:
  - path: src/hipporag/utils/config_utils.py
    symbols: [BaseConfig, validate, __post_init__]
  - path: src/hipporag/HippoRAG.py
    symbols: [HippoRAG]
  - path: src/hipporag/StandardRAG.py
    symbols: [StandardRAG]
  - path: src/hipporag/utils/state_utils.py
    symbols: [embedding_index_identity, validate_or_create_index_manifest]
  - path: src/hipporag/utils/logging_utils.py
    symbols: [redact_config]
  - path: src/hipporag/mcp_server.py
    symbols: [build_config, _parse_config_override]
---

# BaseConfig 单一配置与启动期校验

## 先讲个场景

你按 README 起了一个最小可跑的例子，只填了三个字段：

```python
from hipporag import HippoRAG
from hipporag.utils.config_utils import BaseConfig

config = BaseConfig(llm_name="gpt-4o-mini", embedding_model_name="nvidia/NV-Embed-v2")
rag = HippoRAG(global_config=config)
```

第一件事是它没报错——虽然你既没设 `save_dir`，也没设 `llm_base_url`，更没设 embedding provider。跑完之后你去看目录，会发现在当前目录下多了一个 `outputs/gpt-4o-mini_nvidia_NV-Embed-v2/`，里面整整齐齐四五个子目录，像是有人替你把所有默认值都拍好了。

第二件事是你手贱改了两个字：把 `llm_name` 写成 `"gpt-4o-mini "`（末尾多一个空格），把 `openie_mode` 写成 `"Online"`（首字母大写）。前者一路跑到底，一路报 404；后者在构造 `BaseConfig` 的那一行就直接 `ValueError: Unsupported openie_mode: Online`，栈里连 `HippoRAG` 都没出现。

第三件事更奇怪：你想接 Azure，于是只填了 `azure_chat_deployment="my-gpt"`，没填 `azure_endpoint`。它立刻拒绝，报 `azure_endpoint is required when Azure chat settings are configured.`。可你把 `azure_endpoint` 填成一个字符串 `"随便什么"`，它又放行了——直到真正要发第一个 HTTP 请求才炸。

这三件事指向同一个东西：`BaseConfig` 不是一个"装参数的字典"，它是一个**带启动期门禁的配置对象**。它替你补默认值（`save_dir`）、它对少量字段做穷举式枚举检查（`openie_mode`、`embedding_provider`）、它做区间检查（`damping` 必须严格在 0 与 1 之间）、它做字段间的存在性依赖（填了 Azure 部署名就必须有 Azure endpoint），但它**不做类型检查、不做 URL 合法性检查、不做跨段语义检查**。这些边界在哪里，就是这一页要讲清楚的事。

最容易被忽略的一点是：这个校验在 `HippoRAG.__init__` 里被**第二次**调用。第一次是 `BaseConfig()` 构造时由 `__post_init__` 触发；第二次是构造函数拿一堆同名关键字参数去覆盖配置字段之后，显式补调 `self.global_config.validate()`。两次调用之间隔了十四个 `if ... is not None` 赋值块——也就是说，中间那段代码可以造出任何非法状态，全靠第二次 `validate()` 兜住。理解了这个双次校验，你才明白为什么 `HippoRAG(azure_api_version="2025-01-01-preview")` 会在建目录之前就失败。

## 一句话职责

`BaseConfig` 是 `hipporag` 包里**唯一**的配置载体（源码注释原话是 "One and only configuration."），定义在 `src/hipporag/utils/config_utils.py` 而不是 `HippoRAG.py`；它是一个 68 个字段的 `@dataclass`，`__post_init__` 无条件调用 `validate()`，由后者执行 20 条 `raise ValueError` 的内部一致性检查，并在 `save_dir is None` 时把它派生成 `outputs` 或 `outputs/<dataset>`，从而让下游的 LLM、embedding、图、检索、QA 五个子系统共用同一份已校验的参数快照。

## 机制是什么

### 它解决什么

四个具体问题，每个都对应 `validate()` 里一段代码：

1. **让"非法枚举"在零成本的地方失败。** `openie_mode` 决定 `HippoRAG.__init__` 走哪个分支去造 OpenIE 组件（online / offline / Transformers-offline 三条路，组件类型完全不同）。如果这个值拼错了，最坏的失败方式是"跑到 index 阶段才发现没有 openie 对象"。`validate()` 用一句 `if self.openie_mode not in {...}` 把它钉在构造期。同样的手法用在 `embedding_provider` 上——它决定 `_get_embedding_model_class` 返回哪个类，拼错就会静默回落到 OpenAI 兼容路径，把本地模型名发到一个不存在的 HTTP 端点。

2. **让"填了一半的云配置"变成显式错误。** Azure 的两个 endpoint 是分 chat 与 embedding 两套的。你可能只配了 chat 的 `azure_chat_deployment` 而忘了 `azure_endpoint`，也可能只配了 embedding 的 `azure_embedding_api_version`。这两种半配状态在运行时的表现是"HTTP 400，参数不认识"，排查成本极高。`validate()` 用两条对称的规则把它们变成启动期错误：只要 chat 侧出现了 `azure_api_version` 或 `azure_chat_deployment`，就必须有 `azure_endpoint`；embedding 侧同理。

3. **让"数值区间"不靠注释约束。** `damping` 是 PPR 的阻尼系数，`0` 会让随机游走立刻停在种子上、`1` 会让它永不回跳（等价于不再使用种子分布）。数学上它必须在开区间 `(0, 1)` 内。`validate()` 写的是 `not 0 < self.damping < 1`——注意是开区间，`0` 和 `1` 都拒绝，这是本页唯一一个"边界值也不许"的规则。同类还有 `temperature`（闭区间 `[0, 2]`）、`synonymy_edge_sim_threshold`（闭区间 `[-1, 1]`，因为余弦相似度可以取到端点）。

4. **让下游不必各自判断"目录在哪"。** `save_dir` 是唯一一个"校验函数顺手改写"的字段：`None` 时按 `dataset` 是否存在派生成 `outputs` 或 `outputs/<dataset>`。这条派生的价值在于**下游只用读、不用问**：整个包里有 11 处直接把 `global_config.save_dir` 拼进路径（`HippoRAG` 两处、`StandardRAG` 一处、七个 LLM 后端各自的 `llm_cache`、`vector_stores/naming.py` 一处），没有一处判断 `None`。

### 它不解决什么

四条边界，都是读代码时最容易高估它的地方：

- **不做类型检查。** `@dataclass` 的注解只是注解，Python 运行时不校验。`azure_endpoint` 声明为 `str`，你传 `123` 也能过——只要同时给了 `azure_api_version`，`(self.azure_api_version or self.azure_chat_deployment) and not self.azure_endpoint` 这条件为假，校验放行。`chroma_port=70000` 也过，`milvus_consistency_level="Bogus"` 也过，因为 `Literal` 在运行时就是个普通注解。真正拦类型的是后面的构造函数与 SDK。
- **不做 URL / endpoint 合法性检查。** `llm_base_url`、`embedding_base_url`、`azure_endpoint` 三个字段在 `validate()` 里只出现在"是否为空"的判断里，从来没有被解析过。URL 的形态检查在**第二段**：`CacheOpenAI.__init__` 调 `validate_openai_base_url`，Azure 分支调 `resolve_azure_openai_settings`，那里才会检查 query 参数白名单、`?api-version=` 与显式 `api_version` 是否冲突、legacy 的 `/openai/deployments/<name>/` 后缀是否与 `azure_chat_deployment` 一致。
- **不做跨段语义检查。** 五段字段共居一个 dataclass，但 `validate()` 里没有任何一条规则横跨两段。举例：`openie_mode="offline"` 时 `HippoRAG` 会让 `self.embedding_model = None`、embedding store 靠离线 pipeline 的产物填充，可 `embedding_model_name` 仍然是必填的默认值，`validate()` 不会提醒你"这个模式下它不生效"。`llm_name` 与 `embedding_provider` 的一致性也没人管：你可以让 `llm_name` 指向一个 `bedrock/` 前缀的模型，同时让 `embedding_provider="cohere"`，两者各自的校验都通过。
- **不管字段有没有消费者。** 68 个字段里有 9 个在 `src/hipporag` 下除了定义处之外零引用：`text_preprocessor_class_name`、`preprocess_encoder_name`、`preprocess_chunk_overlap_token_size`、`preprocess_chunk_max_token_size`、`preprocess_chunk_func`、`information_extraction_model_name`、`skip_graph`、`graph_type`、`corpus_len`。`preprocessing.py` 里的 `TextPreprocessor` 固定一文档一块，分块相关字段确实没接线；`graph_type` 的六种图类型是从论文实验代码继承下来的，当前索引路径只认一种。它们能被赋值、能被日志打印、能被 `asdict` 序列化，但**没有人为它们负责**。这是"单一配置对象"这种设计的必然代价：字段只增不减。

### 上下游是谁

- **上游**：`BaseConfig()` 的构造者。四条真实入口：用户脚本直接构造；`main.py` 用 argparse 结果构造（并显式传 `retrieval_top_k=200`、`linking_top_k=5`、`qa_top_k=5`）；`mcp_server.build_config` 从 CLI 的 `--config KEY=VALUE` 与一组一键参数构造；`StandardRAG` / `HippoRAG` 在 `global_config=None` 时自己造一个全默认实例。
- **下游**：显式调 `validate()` 的只有三处——`HippoRAG.__init__`、`StandardRAG.__init__`、以及 `mcp_server.build_config`（它把 CLI 合并出来的 `BaseConfig(**overrides)` 再校验一遍，因为那些 overrides 可能是 `--config` 传进来的字符串）。之后配置被当作只读快照使用：LLM 路由（`_get_llm_class`）、embedding 路由（`_get_embedding_model_class`）、三个嵌入库的路径与批量、图构建的 KNN 参数、PPR 的 `damping`、QA 的 `qa_top_k`。
- **邻居**：`state_utils.embedding_index_identity` 把配置的**一个子集**抄成索引身份，写进 `index_manifest.json`；`logging_utils.redact_config` 把配置抄一份用于打日志，顺手把密钥类字段抹成 `***REDACTED***`。两个函数都是"只读配置"的下游，但一个决定索引兼容性，一个决定日志泄露面。

<figure class="wiki-viz" data-viz="hipporag-baseconfig-segments" data-kind="struct-layout" data-title="BaseConfig 的 68 个字段按用途分十段共居一个 dataclass，validate 在末尾汇总检查并派生 save_dir"></figure>

## 数据结构长什么样

### 十段字段与它们的真实定义顺序

字段顺序不是随手排的，它被一条回归测试钉住了：`test_regressions.py` 里那条 `test_base_config_preserves_original_positional_field_order` 断言 `fields(BaseConfig)[:5]` 恰好等于 `[llm_name, llm_base_url, embedding_base_url, azure_endpoint, azure_embedding_endpoint]`。理由是 dataclass 支持位置参数，`BaseConfig("llm", "https://llm.invalid/v1", ...)` 这种写法在早期文档里出现过，一旦重排就会静默改变语义。

按源码注释的分段，68 个字段实际切成十段，位置序号是连续的（1 到 68，无空洞）：

| 段 | 位置 | 字段数 | 代表字段与默认值 | 谁来消费 |
|---|---|---|---|---|
| LLM | 1–14 | 14 | `llm_name="gpt-4o-mini"`、`max_new_tokens=2048`、`temperature=0`、`max_retry_attempts=5` | `_get_llm_class` 按前缀路由，`CacheOpenAI._init_llm_config` 拼 `generate_params` |
| 存储与重排 | 15–19 | 5 | `force_*_from_scratch=False`、`passage_node_weight=0.05`、`save_openie=True` | 索引重建判定、`DSPyFilter`、PPR 种子加权 |
| 预处理 | 20–24 | 5 | `text_preprocessor_class_name="TextPreprocessor"`、`preprocess_chunk_max_token_size=None` | **无人消费**（`TextPreprocessor` 硬编码一文档一块） |
| OpenIE | 25–27 | 3 | `information_extraction_model_name="openie_openai_gpt"`、`openie_mode="online"`、`skip_graph=False` | 只有 `openie_mode` 真正分流；另两个悬空 |
| 嵌入 | 28–32 | 5 | `embedding_model_name="nvidia/NV-Embed-v2"`、`embedding_batch_size=16`、`embedding_return_as_normalized=True`、`embedding_max_seq_len=2048`、`embedding_model_dtype="auto"` | `_get_embedding_model_class` 按模型名路由；三个库的批量；写入向量空间指纹 |
| 图与检索 | 33–42 | 10 | `synonymy_edge_topk=2047`、`linking_top_k=5`、`retrieval_top_k=200`、`damping=0.5`、`qa_top_k=5` | KNN 造边、PPR、两层 top-k |
| 输出目录 | 43 | 1 | `save_dir=None`（派生后是 `outputs`） | 全包 11 处 `os.path.join(save_dir, ...)` |
| 向量后端 | 44–52 | 9 | `vector_store_type="parquet"`、`qdrant_url`、`chroma_port=8000`、`milvus_*` | `get_embedding_store` 选后端 |
| 数据集运行 | 53–55 | 3 | `dataset=None`、`graph_type="facts_and_sim_passage_node_unidirectional"`、`corpus_len=None` | 只有 `dataset` 有用（目录名 + prompt 模板名）；另两个悬空 |
| 追加段 | 56–68 | 13 | `azure_chat_deployment`、`openie_max_workers=8`、`embedding_provider`、`*_api_key_env` | Azure 三件套、OpenIE 并发、provider 与密钥变量名 |

十段里有两段是"结构化石"：`数据集运行` 的 `graph_type` 保留着六种图类型的 `Literal`（`dpr_only` / `entity` / `passage_entity` / `relation_aware_passage_entity` / `passage_entity_relation` / `facts_and_sim_passage_node_unidirectional`），但当前索引路径只实现最后一种；`追加段` 的 13 个字段全部排在末尾，是"加字段不能挪位置"这条纪律的产物。

有一处结构上的小机关值得单说：`# Additive settings are kept after the original fields to preserve positional compatibility.` 这条注释之后追加的 13 个字段（`llm_supports_max_completion_tokens` 到 `embedding_api_key_env`）全部排在末尾。这是"往 dataclass 里加字段"的唯一安全姿势——加在中间会挪动所有后续字段的位置序号，位置参数调用就会错位。代价是文件里出现了两处 `# LLM specific attributes`、两处 `# Storage specific attributes` 注释，字段的语义分组和物理顺序从此不一致。

### 三个"看起来是校验、其实是改写"的字段

`validate()` 除了 `raise` 还做两件事，都被低估了：

**第一，`save_dir` 被就地赋值。** 结尾三行是

```python
if self.save_dir is None:
    if self.dataset is None: self.save_dir = 'outputs'
    else: self.save_dir = os.path.join('outputs', self.dataset)
```

这不是校验，是**派生**。它带来一个反直觉后果：`validate()` 不是幂等的纯函数，它看的是"字段当前是不是 `None`"，一旦填过就再也不动。所以你**不能**靠"先构造、再改 `dataset`、再 `validate()`"来换目录——实测 `BaseConfig()` 拿到 `outputs` 之后，把 `dataset` 改成 `musique` 再调 `validate()`，`save_dir` 仍是 `outputs`。要换目录必须在构造时给 `dataset`，或者直接改 `save_dir`。

**第二，`dataset` 同时是"运行模式开关"。** 它是 `Optional[Literal['hotpotqa', 'hotpotqa_train', 'musique', '2wikimultihopqa']]`，`None` 表示"自由跑"（单个用户的语料），非 `None` 表示"跑标准数据集"。这个区分不体现在任何类型上，只体现在 `save_dir` 的派生里，以及 `HippoRAG` 里 `f'ircot_{self.global_config.dataset}'` 这类模板名的拼装上。于是 `dataset="my_dataset"` 不会在 `validate()` 阶段被拒（`Literal` 运行时无效），但会在拼 prompt 模板名时拼出一个不存在的名字，然后靠 `is_template_name_valid` 回落到 MUSIQUE 模板。

**第三，`__post_init__` 是唯一的自动触发点。** 它只有一行 `self.validate()`。这意味着**任何绕过 `__init__` 的赋值都不会被校验**：`config.damping = 1.5` 是完全合法的 Python，没有任何 hook 阻止。所以 `HippoRAG.__init__` 里那十四个覆盖块才必须补一次 `validate()`——不是因为谨慎，是因为不补就真的没有第二道门。

### dataclass 的三个运行时事实

三个从 `_DataclassParams` 里能读出来、但很容易猜错的事实：

| 事实 | 值 | 后果 |
|---|---|---|
| `frozen` | `False` | 配置可变。`HippoRAG.__init__` 的覆盖块、`test_regressions.py` 里的 `rag.global_config.linking_top_k = 0` 与 `first_config.vector_store_namespace = "portable-index"` 都依赖它 |
| `eq` | `True` | 两个全默认实例相等。于是 `asdict` 出来的字典可以直接比较，`index_manifest` 的"配置变没变"才有判据 |
| `slots` | `False` | 有 `__dict__`，可以随便往上挂属性；拼错字段名（`config.dampening = 0.8`）不会报错，只会静默创建一个新属性，然后 PPR 继续用 0.5 |

第三条是最阴的。Python 里给对象赋一个不存在的属性默认成功，而 `BaseConfig` 没有 `__slots__`、没有 `__setattr__` 钩子、也不是 `frozen`。所以"我明明设了 `dampening`"这类 bug 既不报错也不生效。同理，`BaseConfig(**{"llm_nmae": "x"})` 会报 `TypeError`（`__init__` 的形参名是确定的），但 `config.llm_nmae = "x"` 不会。

<figure class="wiki-viz" data-viz="hipporag-validate-gates" data-kind="flow-chart" data-title="validate 的 20 道门：枚举、区间、存在性依赖各自在哪一步拦下，以及最后的 save_dir 派生"></figure>

## 怎么实现的

### 第一步：__post_init__ 把校验钉在构造上

```python
def __post_init__(self):
    self.validate()
```

`dataclass` 生成的 `__init__` 在赋完所有字段之后会调用 `__post_init__`，所以"构造即校验"是自动的，不需要调用方配合。这个选择的重要性在于**四条入口全部受益**：用户脚本、`main.py`、`mcp_server.build_config`、以及 `HippoRAG` 内部那个 `BaseConfig()` 兜底实例，没有一条能绕过校验。

代价是 `validate()` 必须容忍"字段还没准备好"。它确实容忍了：`save_dir` 的派生放在最后、`temperature` 判空、`max_new_tokens` 判空——所有可能为 `None` 的字段都写了 `is not None` 守卫。唯一漏掉的是 `damping`：`not 0 < self.damping < 1` 在 `damping=None` 时会抛 `TypeError: '<' not supported between instances of 'int' and 'NoneType'`，而不是 `ValueError`。这不是灾难（照样能拦），但错误类型不一致会让上层 `except ValueError` 的 MCP 命令行漏接——`mcp_server.main` 里捕的是 `(TypeError, ValueError)`，正好也覆盖了。

### 第二步：二十条规则分四类

20 个 `raise ValueError` 可以整整齐齐分成四类，分类本身说明作者在想什么：

| 类 | 条数 | 例子 | 判据形态 |
|---|---|---|---|
| 枚举白名单 | 2 | `openie_mode`、`embedding_provider` | `not in {...}`，`None` 在 `embedding_provider` 的白名单里 |
| 数值下界 / 开闭区间 | 14 | `openie_max_workers >= 1`、`damping` 开区间、`temperature` 闭区间 `[0,2]` | `x < 1`、`not 0 < x < 1`、`not 0 <= x <= 2` |
| 字段间存在性依赖 | 2 | 有 Azure 部署名就必须有 endpoint（chat / embedding 各一条） | `(a or b) and not c` |
| 字符串形态 | 1 | `vector_store_namespace` 非 `None` 时必须是非空白字符串 | `not isinstance(x, str) or not x.strip()` |
| 单值强制 | 1 | `num_gen_choices != 1` | 消息里明说理由："HippoRAG consumes one response per inference call." |

算一下：2 + 14 + 2 + 1 + 1 = 20，与源码里的 `raise ValueError` 条数正好对齐。其中数值类里有一半是"至少 1"（`openie_max_workers`、`openie_ner_max_tokens` / `openie_triple_max_tokens`、`embedding_batch_size`、`synonymy_edge_topk` / 两个 batch size、`retrieval_top_k` / `qa_top_k`、`max_qa_steps`），一半是区间与符号（`max_new_tokens`、`max_retry_attempts`、`temperature`、`embedding_request_timeout`、`synonymy_edge_sim_threshold`、`passage_node_weight`、`linking_top_k`、`damping`）。

还有两条容易被忽视的：`linking_top_k < 0` 被拒但 `linking_top_k == 0` 被**允许**，消息里写明 `use 0 to disable graph fact linking`——这是一个"关闭开关"而不是"非法值"；`vector_store_namespace` 只在非 `None` 时要求"非空白字符串"，因为 `None` 表示"用工作目录指纹自动生成"。

数值类的注释值得抄一遍，因为它解释了"为什么是 1 而不是 0"：`openie_max_workers`、`synonymy_edge_topk`、`retrieval_top_k`、`qa_top_k`、`max_qa_steps` 都是"至少 1"，因为 0 会让某个循环体一次都不执行；而 `max_retry_attempts >= 0` 允许 0，因为 0 的语义是"不要重试"，是有意义的配置。

### 第三步：HippoRAG 先覆盖字段、再手动补一次 validate

`HippoRAG.__init__` 的开头是一段非常朴素的代码：拿到 `global_config`（没有就 `BaseConfig()`），然后用十四个 `if xxx is not None: self.global_config.xxx = xxx` 覆盖。覆盖清单是固定的十四项：`save_dir`、`llm_name`、`embedding_model_name`、`llm_base_url`、`embedding_base_url`、`llm_api_key_env`、`embedding_api_key_env`、`azure_endpoint`、`azure_embedding_endpoint`、`azure_api_version`、`azure_chat_deployment`、`azure_embedding_api_version`、`azure_embedding_deployment`、`embedding_provider`。

紧接着一行 `self.global_config.validate()`。这一行的必要性来自 Python 的赋值语义：这些是**裸 `setattr`**，不经过 dataclass 的 `__init__`，因此 `__post_init__` 不会跑。如果不补这一行，`HippoRAG(azure_api_version="2025-01-01-preview")` 会一路建目录、造 LLM 客户端，最后在 Azure 客户端里报一个关于 endpoint 的错——而不是在门口报 `azure_endpoint is required`。回归测试 `test_constructor_overrides_are_revalidated_before_provider_setup` 就是专门守这一行的，它对 `HippoRAG` 与 `StandardRAG` 各断言一次。

`StandardRAG.__init__` 是同一套东西的缩写版：**十二个**覆盖块 + 一行 `self.global_config.validate()`，缺的两个是 `llm_api_key_env` 与 `embedding_api_key_env`——`StandardRAG` 不允许从构造函数换密钥变量名，只能通过 `global_config` 传。其余十二项与 `HippoRAG` 一字不差。两处代码重复得很彻底，重复的好处是"改一个不会忘记另一个"的反面——改一处必须记得改另一处。

### 第四步：为什么覆盖之后必须重校验（顺序不能换）

把三行代码的顺序摆开看，就知道哪一步不能动：

```python
self.global_config = global_config or BaseConfig()   # ① 已有实例 or 全新实例（已校验）
if azure_chat_deployment is not None:                # ② 裸赋值，可能造出非法组合
    self.global_config.azure_chat_deployment = azure_chat_deployment
self.global_config.validate()                        # ③ 重新校验
```

`①` 里的 `BaseConfig()` 已经跑过一次 `validate()`，所以它是合法的。但 `②` 里的每个赋值都是独立的，可以造出 `azure_chat_deployment` 有值而 `azure_endpoint` 为 `None` 的组合——正是 `③` 要拦的东西。如果 `③` 挪到 `②` 之前，它就只是对 `①` 的重复确认，一行价值都没有；如果删掉 `③`，非法组合会一路传下去。

这里还有一个更隐蔽的顺序依赖：`③` 必须在**任何组件构造之前**。因为 `③` 之后第一条实质动作是算 `working_dir = os.path.join(save_dir, f"{llm_label}_{embedding_label}")` 然后 `os.makedirs`。如果校验放在建目录之后，一次参数错误就会留下一个空目录，下次跑的时候 `force_index_from_scratch=False` 的逻辑还要面对这个半成品。校验前置到"第一个副作用之前"，是这个构造函数里唯一正确的排法。

### 第五步：Azure 的两段式校验

Azure 的校验被切成两段，切的位置很有讲究：

- **第一段在 `BaseConfig.validate()`**：只管"有没有"。`(azure_api_version or azure_chat_deployment) and not azure_endpoint` → 拒。它不知道 endpoint 长什么样，也不该知道——因为 `BaseConfig` 是纯数据，让它去 `urlsplit` 就把配置层和网络协议层粘在一起了。
- **第二段在 `resolve_azure_openai_settings()`**（`utils/openai_utils.py`），由 `CacheOpenAI.__init__` 在真正造客户端时调用：检查 endpoint 只能是 `http(s)`、query 里只允许 `api-version`、`api-version` 不能为空、URL 里的 `api-version` 与显式 `azure_api_version` 不能冲突、legacy 形态的 `/openai/deployments/<name>/chat/completions` 里的 `<name>` 必须与 `azure_chat_deployment` 一致、deployment 名里不能有斜杠。全是协议细节。
- 还有一个"第三段"：legacy 形态（把完整 operation URL 塞进 endpoint，或者把 `?api-version=` 塞进 endpoint）不会报错，只 `warnings.warn(..., FutureWarning)`。理由是向后兼容——老配置文件还能跑，但每次启动都会提醒你该拆开了。

两段式的收益是错误消息的精度：第一段说"你缺 endpoint"，第二段说"你的 endpoint 里 `api-version` 和 `azure_api_version` 打架了"。如果合成一段，所有错误都会变成同一个含糊的"Azure 配置有问题"。

### 第六步：save_dir 的一次性派生

`save_dir` 的派生只有三行，但它决定了整个存储布局：

```python
if self.save_dir is None:
    if self.dataset is None: self.save_dir = 'outputs'
    else: self.save_dir = os.path.join('outputs', self.dataset)
```

派生出来的路径是**相对路径**，相对于进程的当前工作目录——不是相对于包安装位置，也不是相对于源码根。`main.py` 对此心知肚明，所以它自己算了一个绝对路径 `PROJECT_ROOT / "outputs" / args.dataset` 传进来，绕开了这段派生的相对性。

`HippoRAG` 在 `save_dir` 之下再加一层：`working_dir = save_dir / f"{llm_label}_{embedding_label}"`，其中两个 label 是把模型名里的 `/` 换成 `_`（因为 `nvidia/NV-Embed-v2` 里的斜杠会被当成目录分隔符）。于是"换一个模型"自动等于"换一个索引目录"——这是配置与磁盘布局之间唯一的硬绑定，也是后面 `index_manifest` 能按目录找到旧索引的前提。

### 第七步：validate 之后，配置被拆成三份指纹

校验完之后，配置并没有原样传给下游，而是被拆成三份不同粒度的指纹：

| 指纹 | 生产者 | 覆盖哪些字段 | 用来干什么 |
|---|---|---|---|
| embedding 身份 | `embedding_index_identity` | `embedding_provider`、`embedding_model_name`、`embedding_base_url`、两个 Azure embedding 字段、`normalized`、`max_sequence_length`、`dtype`、`vector_store_type`、`vector_store_namespace`（含其 SHA256）、远端 endpoint 指纹 | 判断"这些向量是不是同一空间里的"，不同就 `StateConsistencyError` |
| OpenIE 出处 | `_openie_state_identity` | `llm_name`、Azure 三件套、`temperature`、`seed`、`response_format`、两个 token 上限、prompt schema 名、preprocessor 类名 | 判断"这批三元组是不是同一个抽取器抽的" |
| 日志快照 | `redact_config(asdict(config))` | 全部 68 个字段，密钥类抹掉 | 排查时看"当时到底配了什么" |

第一份的第二段值得单说：`vector_store_namespace_fingerprint` 只在 `vector_store_type != "parquet"` 时计算，因为 parquet 后端把文件放在 `working_dir` 里、路径本身就是命名空间；而 Qdrant / Chroma / Milvus 是外部服务，必须靠一个稳定的 namespace 字符串区分不同索引。这份指纹一旦变化，旧 collection 就对不上了——这就是 `test_regressions.py` 里那条"两个不同目录、同一个显式 namespace，collection 名必须相同"的测试在守的东西。

### 第八步：密钥不进配置，只进环境变量名

`BaseConfig` 里只有三个字段名带 key/token 字样：`qdrant_api_key`、`milvus_token`、以及两个 `*_api_key_env`。前两个是**真的密钥值**，后两个是**环境变量名**。这个区分决定了 `redact_config` 的行为：它按字段名后缀判敏感（`api_key`、`token`、`password`、`secret`、`authorization`），所以 `qdrant_api_key` 与 `milvus_token` 会被抹成 `***REDACTED***`，而 `llm_api_key_env="MY_KEY"` 原样保留——它只是个变量名，泄露无害。

这个设计的直接后果是：**默认路径下配置里根本没有密钥**。OpenAI 兼容端点从 `OPENAI_API_KEY` 读（或 `llm_api_key_env` 指定的变量），Azure 从同一个变量读，Bedrock 从 `AWS_BEARER_TOKEN_BEDROCK` 读。所以"把配置打进日志、写进 issue、贴进 MCP resource"都是安全的，只要你不手动往 `qdrant_api_key` 里填东西。

`redact_config` 还有一条递归规则：值是 `Mapping` 时递归洗一遍。这条是为 `response_format` 这类"配置里嵌字典"的字段准备的——虽然它当前不含密钥，但规则先摆在那里。

<figure class="wiki-viz" data-viz="hipporag-ppr-tradeoff" data-kind="curve-plot" data-title="passage_node_weight 与 damping 两个已校验参数的取舍：种子权重的段落份额与 PPR 的扩散深度互相让步"></figure>

## 一次操作里数据怎么变

拿一个真实场景走完：用户只填 `llm_name` 与 `embedding_model_name`，然后走 `HippoRAG(global_config=config, save_dir="my_idx")`。

| 步 | 动作 | `save_dir` | 其他关键字段 | 校验状态 |
|---|---|---|---|---|
| 0 | 起点：什么都没配 | — | — | — |
| 1 | `BaseConfig(llm_name=..., embedding_model_name=...)` 进入生成的 `__init__` | `None` | 66 个字段拿默认值 | — |
| 2 | 赋完字段，调 `__post_init__` → `validate()` | `None` | — | 第 1 次校验开始 |
| 3 | 20 条规则逐条走：`openie_mode="online"` 在白名单、`damping=0.5` 在开区间内、两个 Azure 条件都假 | `None` | — | 全通过 |
| 4 | 末尾派生：`dataset is None` → `save_dir = 'outputs'` | **`outputs`** | — | 第 1 次校验结束 |
| 5 | 配置交给 `HippoRAG.__init__`，`save_dir` 参数非空 → 覆盖 | **`my_idx`** | — | 此时未校验 |
| 6 | 其余十三个覆盖块：参数都是 `None`，全跳过 | `my_idx` | 不变 | 仍未校验 |
| 7 | 显式 `self.global_config.validate()` | `my_idx` | — | 第 2 次校验 |
| 8 | 第 4 步的派生分支：`save_dir` 已非 `None` → **不重算** | `my_idx` | — | 保住用户值 |
| 9 | 算 `working_dir`：`my_idx/gpt-4o-mini_nvidia_NV-Embed-v2` | `my_idx` | — | — |
| 10 | `os.makedirs(working_dir, exist_ok=True)` | `my_idx` | — | 第一个副作用 |
| 11 | 路由 LLM：`_get_llm_class` 看前缀，都没命中 → `CacheOpenAI.from_experiment_config` | `my_idx` | 在 `save_dir/llm_cache` 建 sqlite | — |
| 12 | 路由 embedding：`_get_embedding_model_class` 看模型名 → NV-Embed-v2 分支 | `my_idx` | 本地加载 | — |
| 13 | 造三个嵌入库（chunk / entity / fact），路径都在 `working_dir` 下 | `my_idx` | — | — |
| 14 | `embedding_index_identity(config)` → 写 `index_manifest.json`（schema 4） | `my_idx` | 13 个键的指纹落盘 | 配置变索引身份 |
| 15 | 日志打印 `redact_config(asdict(config))`，68 个字段全出现 | `my_idx` | 密钥字段被抹 | — |

四点值得留意。

**第一，第 5 步的覆盖是"没有校验的窗口期"。** 从第 5 步到第 7 步之间，`self.global_config` 处于一个可能非法的状态。这段窗口里唯一的代码是十三个 `if ... is not None`，它们不会读任何被覆盖字段的派生值，所以窗口是安全的——但这是一个**靠人工维持的安全**，不是结构保证。任何人在第 5 与第 7 步之间插一句读 `config.azure_endpoint` 的逻辑，就会踩到未校验状态。

**第二，第 8 步证明了 `validate()` 的不可重入。** 如果派生写成"每次都按 `dataset` 重算"，那么第 7 步就会把用户传的 `my_idx` 冲成 `outputs`。`if self.save_dir is None` 这个守卫不是防御性编程，是**唯一让两次校验能共存**的写法。

**第三，第 9 步的拼接顺序继承了配置的字段名。** `f"{llm_label}_{embedding_label}"` 里 `llm_label` 在前——这个顺序刚好等于 dataclass 里 `llm_name` 与 `embedding_model_name` 的声明顺序（第 1 与第 28 位）。改字段顺序不会改目录名，但如果有人把目录名逻辑改成 `embedding_llm`，所有旧索引都会"消失"（其实是找不到了）。目录名是隐式契约。

**第四，第 14 步把配置钉死在磁盘上。** `index_manifest.json` 里存的是 `embedding_index_identity` 的 13 个键（provider、模型名、base_url、两个 Azure embedding 字段解析后的结果、normalized、max_sequence_length、dtype、vector_store_type、namespace 及其指纹、远端 endpoint 指纹），不是全部 68 个字段。这意味着改 `retrieval_top_k`、`damping`、`qa_top_k`、`linking_top_k` 不会触发 `StateConsistencyError`（它们不影响向量空间），而改 `embedding_model_name`、`embedding_base_url`、`normalized` 一定会。这条边界是"哪些字段算索引身份"的唯一答案，而它不在 `validate()` 里——在 `state_utils` 里。

### 为什么校验必须在构造期，而不是第一次推理时

把校验推迟到"第一次真正用某个字段"看起来更省事（只校验用到的），但会带来两个具体麻烦。

**其一，失败点会漂移。** `HippoRAG` 的构造会创建目录、加载本地 embedding 模型（`NV-Embed-v2` 是几个 GB 的权重）、建 sqlite 缓存文件。如果 `damping` 的区间检查推迟到第一次检索，那么一个 `damping=1` 的笔误要等到模型加载完、语料索引完、第一次 `rag_qa` 才暴露——而那时你已经付了几十分钟。

**其二，错误会以别人的形状出现。** `openie_mode="Online"` 如果不在构造期拦，会在 `HippoRAG.__init__` 末尾那个 `elif self.global_config.openie_mode != 'offline': raise ValueError(...)` 里被拦下——好消息是它也被拦了；坏消息是如果不是这个兜底分支（比如 `linking_top_k=-1`），它会一路流到 `retrieve_knn` 里变成一个 numpy 的负索引，报出完全无关的错误。

所以"启动期校验"的价值不在"更早"，而在**错误消息归属于配置**。用户在报错里看到的是字段名和期望的取值，而不是某个第三方库的内部断言。

### 为什么 68 个字段只碰了 30 个

一个自然的疑问：20 条规则、68 个字段，`validate()` 正文里到底提到了几个？答案是 **30 个**，剩下 38 个一次都没出现。这 38 个分三类，边界很清楚：

- **布尔与封闭枚举，默认值就是全部合法取值（10 个）**：`force_openie_from_scratch`、`force_index_from_scratch`、`save_openie`、`skip_graph`、`embedding_return_as_normalized`、`is_directed_graph` 六个布尔，加 `bedrock_mantle_auth`、`preprocess_chunk_func`、`vector_store_type`、`llm_supports_max_completion_tokens`。它们没有"错误形态"可写——你没法给一个布尔配一条区间规则；而 `Literal` 在运行时只是注解，写一条 `not in {...}` 也只是把注解抄一遍。
- **判定依赖外部世界，只能交给下游（21 个）**：`llm_name` / `embedding_model_name`（模型存不存在）、`llm_base_url` / `embedding_base_url`（URL 合不合法）、`seed` / `response_format` / `bedrock_aws_profile` / `bedrock_region` / `rerank_dspy_file_path` / `embedding_max_seq_len` / `embedding_model_dtype`（取决于远端接口与本地权重），以及向量后端的九个连接参数（`qdrant_url`、`chroma_host`、`chroma_port`、`milvus_uri`、`milvus_token`…）与两个 `*_api_key_env`。它们的错误要在 SDK、模型加载或 store 连接时才会以真实形态出现。
- **确实没人管（7 个）**：`text_preprocessor_class_name`、`preprocess_encoder_name`、`preprocess_chunk_overlap_token_size`、`preprocess_chunk_max_token_size`、`information_extraction_model_name`、`graph_type`、`corpus_len`。它们既没有默认值约束，也没有下游消费者。加上第一类里同样零引用的 `preprocess_chunk_func` 与 `skip_graph`，全项目"零消费者"的字段正好是 9 个。

10 + 21 + 7 = 38，与"30 个被提到"加起来正好 68。这个分布说明 `validate()` 的设计原则是"**只校验那些错误形态可枚举、并且判定不依赖外部世界的字段**"，不是"全覆盖"。指望它拦住所有配置错误会失望。

## 关键取舍

### 取舍一：一个 68 字段的 dataclass，而不是五个分组的配置对象

代价是单文件 392 行、字段语义分组与物理顺序不一致（后加的 13 个字段全在末尾）、9 个字段长期无人消费却仍然出现在 `asdict` 与日志里。任何新增能力都要往同一个类里塞字段，类只会变长。

换成 `LLMConfig` / `EmbeddingConfig` / `GraphConfig` / `RetrievalConfig` / `QAConfig` 五个对象会怎样：每个对象的校验规则能内聚、字段能真正按用途排布、`None` 语义能各自定义。代价是**每次跨段传参都要拆包**——`HippoRAG.__init__` 得接五个参数，`StandardRAG` 也得接五个，`mcp_server` 的 `--config KEY=VALUE` 要维护"key 属于哪个段"的映射表，`asdict` 一次性打日志的能力消失。**用"一个扁平对象 + 一次集中校验"换掉"五个对象 + 五次拆包"**，在一个 68 字段、只有两个消费者的项目里是明显划算的。

### 取舍二：校验写在 dataclass 内部，而不是外部 validator

代价是"数据"与"规则"耦合在同一个类里：`BaseConfig` 既是 `asdict` 序列化的目标，又是校验规则的宿主。想单独要一份"不校验的原始配置"（比如想在测试里构造一个非法状态验证下游行为）做不到——除非用 `object.__new__` 绕过。

换成 `pydantic.BaseModel` 或 `attrs` + 独立 validator 会怎样：pydantic 会顺带把类型检查、`Literal` 校验、URL 校验全做了，代码量能少一半。代价是引入一个运行时依赖，并且**改变了失败的时机与错误类型**——pydantic 抛 `ValidationError` 而不是 `ValueError`，`mcp_server.main` 里那个 `except (TypeError, ValueError)` 就得改；`test_regressions.py` 里一堆 `assertRaisesRegex(ValueError, ...)` 也得改。**用"零依赖 + 手写 20 条规则"换掉"一个强校验框架"**，在"项目已经有一堆 `ValueError` 断言"的现状下是保守选择。

### 取舍三：可变对象 + 裸赋值覆盖，而不是 frozen + 重建

代价就是前面说的两件事：`validate()` 必须被手动调第二次，且窗口期存在；同时 `config.llm_nmae = "x"` 这种拼写错误静默成功。没有 `__slots__`、没有 `__setattr__` 钩子，事后改任何一个字段都不会自动重新校验。

换成 `frozen=True` + `dataclasses.replace` 会怎样：`HippoRAG.__init__` 里那十四个覆盖块要改写成一次 `replace(config, save_dir=..., llm_name=...)`，每次都产出一个新对象并触发一次 `__post_init__` + `validate()`，非法状态根本无法存在，第二次手动 `validate()` 也不需要了。代价是**测试与用户脚本里所有"先拿到实例再改字段"的写法全部失效**——`test_regressions.py` 里至少有三处：`rag.global_config.linking_top_k = 0`、`first_config.vector_store_namespace = "portable-index"` 与紧随其后的 `second_config.vector_store_namespace = ...`。**用"可变 + 手动重校验"换掉"不可变 + 自动校验"**，代价是纪律，收益是兼容。

### 取舍四：密钥只存环境变量名，而不是存值

代价是启动前必须先设好环境变量，否则错误发生在第一次 HTTP 调用而不是构造期——`Config` 里看不到任何"密钥缺失"的校验。想做一个"启动就检查密钥在不在"的门禁是做得到的（`resolve_openai_api_key` 就有这个逻辑），但它不在 `validate()` 里。

换成把 `api_key` 直接放进 `BaseConfig` 会怎样：`redact_config` 能抹掉它，日志安全；但配置文件、notebook、`--config api_key=sk-...` 的命令行历史、MCP 的 `hipporag://config` resource 全都会带着明文密钥。**用"配置里没有密钥"换掉"少设一个环境变量"**，这条几乎没有争议。

## 边界与常见误解

**误解一：以为 `BaseConfig` 定义在 `HippoRAG.py` 里。** 它在 `src/hipporag/utils/config_utils.py`，`HippoRAG.py` 只是 `from .utils.config_utils import BaseConfig`。找配置字段时去 `HippoRAG.py` 里翻会一无所获——这个文件有 2200 多行，但配置定义一行都不在里面。

**误解二：以为 `validate()` 只跑一次。** 至少两次：`BaseConfig()` 构造时由 `__post_init__` 触发，`HippoRAG.__init__` / `StandardRAG.__init__` 覆盖字段之后再显式调一次；走 MCP 命令行时还有第三次——`mcp_server.build_config` 把 `--config KEY=VALUE` 合并进 `overrides`、构造完再 `config.validate()`。而且这几次的行为**不完全相同**——`save_dir` 的派生只在第一次（值为 `None` 时）生效。所以"同一个 validate 跑两遍结果一样"这个假设，在 `save_dir` 上是错的。

**误解三：以为 `validate()` 会检查类型。** 不会。`azure_endpoint=123`、`chroma_port=70000`、`milvus_consistency_level="Bogus"` 全部通过（实测）。`Literal` 与 `str` 在运行时不产生任何约束，唯一有真校验的是那 20 条手写规则里出现的字段。类型错误的暴露点在 provider 构造函数或 SDK 里。

**误解四：以为填了 `azure_endpoint` 就会走 Azure。** 走不走 Azure 由 `CacheOpenAI.__init__` 里的 `if self.global_config.azure_endpoint is not None` 决定，不是由 `azure_api_version` 决定。所以只填 `azure_api_version` 而不填 endpoint 会在 `validate()` 被拒；反过来只填 endpoint 而不填 `api_version`，`validate()` 放行（没有 deployment/version 要检查），然后在 `resolve_azure_openai_settings` 里报 `api_version is required`。两段校验的判据不同。

**误解五：以为 `openie_mode` 只有 online / offline 两种。** 白名单是三个：`online`、`offline`、`Transformers-offline`。第三种走 `TransformersOfflineOpenIE`，与 `offline`（走 `VLLMOfflineOpenIE`）是两个不同的类。写成 `offline-transformers`、`transformers-offline`（小写 t）都会被拒——白名单是精确匹配，`Transformers-offline` 的大写 T 是必需的。

**误解六：以为 `damping` 可以设成 0。** 不可以，规则是开区间 `(0, 1)`，`0` 与 `1` 都被拒（实测两条 `ValueError`）。对比 `linking_top_k`：下界是 `0` 且 `0` 有明确语义（关闭图事实链接），`-1` 才被拒。两者都是"top-k 类"参数，边界却不同，因为 `damping=0` 会让 PPR 完全没有传播、`damping=1` 会让随机游走不返回种子，两者都是数学上退化而不是"关闭"。

**误解七：以为 `validate()` 是纯函数。** 它会改 `save_dir`（`None` → `outputs` 或 `outputs/<dataset>`），而且改完就不再重算。所以"先构造、再改 `dataset`、再 validate"换不到新目录；也所以同一个 `BaseConfig` 实例被两次 `validate()` 之后，`save_dir` 的值取决于第一次调用时 `dataset` 是什么。

**误解八：以为字段名拼错会报错。** 构造时拼错会（`BaseConfig(llm_nmae="x")` → `TypeError`，因为 `__init__` 形参名固定）；**赋值时拼错不会**（`config.llm_nmae = "x"` 静默创建新属性）。`frozen=False` 且没有 `__slots__`，Python 默认允许挂任意属性。于是"我明明把 `damping` 改成了 0.8"这类 bug 既不报错也不生效，排查时的第一件事应该是 `print(config.damping)` 而不是怀疑 PPR 实现。

**误解九：以为 68 个字段都有下游消费者。** 9 个字段在 `src/hipporag` 下除定义处外零引用：`text_preprocessor_class_name`、`preprocess_encoder_name`、`preprocess_chunk_overlap_token_size`、`preprocess_chunk_max_token_size`、`preprocess_chunk_func`、`information_extraction_model_name`、`skip_graph`、`graph_type`、`corpus_len`。改它们不会改变任何行为，只会在日志与 `asdict` 里留下痕迹。`TextPreprocessor` 固定"一文档一块"，所以四个 `preprocess_chunk_*` 字段当前是纯装饰。

**误解十：以为配置只影响运行时行为。** 配置的一个子集会写进 `index_manifest.json` 成为**索引身份**：改了 `embedding_model_name`、`embedding_base_url`、`embedding_provider`、`embedding_return_as_normalized`、`embedding_max_seq_len`、`embedding_model_dtype`、`vector_store_type`、`vector_store_namespace` 或两个 Azure embedding 字段中的任何一个，旧索引会直接 `StateConsistencyError: Index schema/config mismatch`。而改 `damping`、`retrieval_top_k`、`qa_top_k`、`linking_top_k` 不会——它们不在指纹里。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/hipporag/utils/config_utils.py` | `BaseConfig` | 68 字段的 `@dataclass`，全项目唯一配置载体 |
| `src/hipporag/utils/config_utils.py` | `__post_init__` | 构造末尾自动调 `validate()`，四条入口全部受益 |
| `src/hipporag/utils/config_utils.py` | `validate` | 20 条 `raise ValueError` + `save_dir` 一次性派生 |
| `src/hipporag/HippoRAG.py` | `HippoRAG` | 十四个覆盖块 + 显式二次 `validate()`，校验必须在建目录之前 |
| `src/hipporag/StandardRAG.py` | `StandardRAG` | 同样的覆盖 + 二次校验，但覆盖块只有十二个（缺两个 `*_api_key_env`） |
| `src/hipporag/utils/state_utils.py` | `embedding_index_identity` | 把配置子集抄成向量空间指纹（13 个键） |
| `src/hipporag/utils/state_utils.py` | `validate_or_create_index_manifest` | 指纹不一致就拒用旧索引，配置变索引身份的执行点 |
| `src/hipporag/utils/logging_utils.py` | `redact_config` | 日志安全的配置快照，按字段名后缀抹密钥 |
| `src/hipporag/mcp_server.py` | `build_config` | 第三条构造入口，CLI 参数与 `--config KEY=VALUE` 合并后再校验 |
| `src/hipporag/mcp_server.py` | `_parse_config_override` | 用 `fields(BaseConfig)` 校验 key 合法，未知字段名直接拒绝 |

## 参考

- [Python dataclasses 官方文档](https://docs.python.org/3/library/dataclasses.html)：`__post_init__` 的调用时机、`frozen` / `eq` / `slots` 三个参数的确切语义，解释了为什么裸赋值能绕过校验、为什么拼错属性名不报错。
- [HippoRAG 官方仓库](https://github.com/OSU-NLP-Group/HippoRAG)：`BaseConfig` 与 `HippoRAG` / `StandardRAG` 的完整实现，以及 `main.py` 里那份"哪些字段需要从命令行传"的清单。
- [Azure OpenAI 服务文档](https://learn.microsoft.com/en-us/azure/ai-services/openai/how-to/create-resource)：resource endpoint、deployment name、`api-version` 三者的关系，是 `resolve_azure_openai_settings` 那套检查的协议依据。
- [python-igraph 的 personalized_pagerank](https://python.igraph.org/en/stable/api/igraph.GraphBase.html)：`damping` 参数的定义与 `reset` 分布的作用，说明了为什么该参数必须落在开区间 `(0, 1)`。

## 与主核 / AI 的关系

主核的配置是"分层 + 运行时协商"的形态：每个子系统自己读一份配置，缺值时各自取默认，没有一处集中校验。对照这一页，五条工程启示：

1. **启动路径上的校验要"早于第一个副作用"。** `validate()` 必须在 `os.makedirs` 之前，否则一次参数错误会留下一个半成品目录，而这个目录会参与下一次启动的索引复用判断。给 agent 写初始化流程时，"哪些步骤有副作用"要显式排出来，校验放在第一个副作用之前。
2. **默认值派生要写清"是否可重算"。** `save_dir` 的 `if self.save_dir is None` 让两次校验能共存，代价是"改 `dataset` 不会换目录"。任何一个"从别的字段推出来的字段"都必须回答一个问题：它是快照还是视图？写错了就会在"重算一次"时静默覆盖用户显式传入的值。
3. **校验分两段，错误消息才够精确。** `BaseConfig.validate()` 管"有没有"，`resolve_azure_openai_settings` 管"协议对不对"。合成一段会让所有 Azure 错误变成同一句"配置有问题"。分段的标准不是代码归属，而是"这段判断需要的信息在哪一层"。
4. **配置里不放密钥，只放取密钥的地址。** `llm_api_key_env` 是变量名，`qdrant_api_key` 是值——前者可以进日志、进 issue、进 MCP resource，后者不能。凡是"配置会被打印/序列化/发给远端"的系统，都该把密钥类字段压到最少，并让脱敏函数按名字而不是按位置工作。
5. **"没人消费的字段"是配置对象的结构性债务。** 68 个字段里 9 个零引用，它们会被打印、被序列化、被写进文档，然后误导读者以为改它有用。给 agent 生成配置类时，如果做不到"每个字段都有校验或消费者"，至少要在字段的 `metadata` 里写明当前是否生效——沉默的字段比缺失的字段更贵。
