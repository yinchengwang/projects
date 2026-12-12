---
project: vectordbbench
feature: task-config-case-config
title: TaskConfig 与 CaseConfig 的交叉校验
page_type: feature
schema_version: 2
refs:
  - path: vectordb_bench/models.py
    symbols: [CaseConfig, TaskConfig, validate_k, validate_case_k, validate_payload_profile, validate_supported_workload, validate_streaming_insert_rate]
  - path: vectordb_bench/backend/dataset.py
    symbols: [max_search_k, resolve_search_files, ground_truth_width, LAION_INT_FILTER_SEARCH_WIDTHS]
  - path: vectordb_bench/backend/task_runner.py
    symbols: [_pre_run, _validate_nq, _validate_vector_payload_profile, _validate_cloud_cold_latency_config, _collection_properties, MILVUS_DEFAULT_TOPK_LIMIT]
  - path: vectordb_bench/backend/cases.py
    symbols: [CaseType, type2case, PerformanceCase, CloudMultiTenantSearchCase, measure_recall]
  - path: vectordb_bench/backend/clients/__init__.py
    symbols: [supports_case_label]
  - path: vectordb_bench/frontend/components/run_test/runSettings.py
    symbols: [validate_streaming_insert_rates, runSettings]
---

# TaskConfig 与 CaseConfig 的交叉校验

## 先讲个场景

你在 Streamlit 页面上勾了一条流式用例，把 Streaming Insert Rate 拖到 250，Insert Batch Size 保持默认的 100。还没点 Run，页面底下已经出现一行红字：`StreamingCustomDataset: Streaming Insert Rate (250) must be divisible by Insert Batch Size (100).` 你把速率改成 200，红字消失，点下去，任务正常提交。

同一天下午，你换了一条路：直接给 REST 服务 `POST /run` 一段 JSON，`case_config` 写成 `{"case_id": 501, "custom_case": {"dataset_name": "Large LAION (768dim, 100M)"}, "k": 1000001}`——你想在 LAION 100M 上把 TopK 顶到一百万零一。请求在构造 `CaseConfig` 的那一刻就被 pydantic 挡回来，返回 `invalid tasks: 1 validation error ...`，任务根本没进队列。你回头去看 LAION 的真值文件到底有多宽，发现最大只有 `neighbors_top1m_nq200.parquet` 那一份，宽度正好一百万。

这两次拒绝都发生在**一个连接都还没建、一行数据都还没下**的时刻。但它们不是同一个人判的，也不是同一个机制：前一次根本还没走到 pydantic——页面在 `generate_tasks` 之前就把 `isAllValid` 定成了假，`TaskConfig` 连构造都没发生；后一次是 `CaseConfig` 的 `validate_case_k` 在构造那一刻把 k 顶到了真值宽度上。而同一个 k 换一种写法就完全不一样。写成 `case_id: 3`（老分档用例 `Performance768D100M`，数据集固定是 LAION 100M）时 `validate_case_k` 直接跳过，但 `_pre_run` 里的 `resolve_search_files` 还会兜住，仍然死在 `init_db` 之前。写成 `case_id: 501` + `custom_case: {"dataset_name": "Medium Cohere (768dim, 1M)"}` 才是真正难查的那种：`validate_case_k` 跳过了（Cohere 报不出上界）、`resolve_search_files` 也不判 k，任务照常提交、`init_db` 照常建集合，直到 `prepare()` 逐行读真值发现宽度只有 100 才抛——而那时异常已经被 `CaseRunner.run` 循环里的兜底 `except` 吞成一条 `label=FAILED` 的结果。三个入口、三个落点、三种用户看到的现象，这就是这一页想讲清的那条线。

于是有五个很自然的问题。第一，`k` 这个字段有上界吗，上界是谁定的？第二，代码里到底有没有一个叫 `topk` 的字段，`k` 和它是两回事还是一回事？第三，为什么"流式速率必须能被批大小整除"这种明显属于用例参数的规则，写在 `TaskConfig` 而不是 `CaseConfig` 里？第四，`payload_profile` 在顶层写一遍、在 `custom_case` 里再写一遍，两边打架时谁赢？第五，哪些校验是构造对象时就拦下来的，哪些要等到跑起来才拦——这个区别对一个半夜跑长任务的人意味着什么？

答案集中落在 `vectordb_bench/models.py` 这两个类的五个 pydantic 校验器里，外加 `backend/task_runner.py` 里几个"必须先拿到数据库客户端类才能判"的检查。这一页要讲清的就是这条边界：**哪一半的交叉校验能在纯内存里判完，哪一半必须等运行期；以及为什么代码把这条线画在了那里，而不是统一挪到一边。**

## 一句话职责

`CaseConfig` 描述"这一条用例测什么"（`case_id`、`custom_case`、`k`、`nq`、并发扫描参数、`payload_profile`），`TaskConfig` 描述"拿哪个库、用哪套连接与索引参数、分几个阶段去跑这条用例"（`db`、`db_config`、`db_case_config`、`case_config`、`stages`、`load_concurrency`、`insert_batch_size`）；**交叉校验就是这两层之间那几处"必须同时读两边才能判"的规则**——`k` 对不对、`payload_profile` 与非性能用例冲不冲突、流式速率与批大小整不整除、这个库支不支持这类用例——其中能在纯内存里判完的五个校验器留在 pydantic 里当场抛 `ValidationError`，需要先导入某个后端客户端类或先解析真值文件才能判的，推迟到 `_pre_run` 与 `DatasetManager.prepare`。

## 机制是什么

### 它解决什么

四个具体问题，每个都对应一段真实存在的代码：

1. **让一批配置在提交那一刻就自洽**。基准测试的失败成本极高：一个 100M 数据集的装载可能要跑几十小时，如果"流式速率不能被批大小整除"这种事拖到插入阶段的第二轮才发现，前面几小时全是白烧的。所以最便宜的那批规则必须前置到对象构造——`TaskConfig` 一被 new 出来就判，判不过连 `Assembler` 都进不去。
2. **让"k 超了"有两种代价不同的表达**。k 超上界在 pydantic 里是 `ValidationError`，在 `_pre_run` 里是 `ValueError`。前者 REST 会翻译成 `invalid tasks: ...` 且不启动任何东西；后者会走到 `CaseRunner` 里，虽然也是在 `init_db` 之前抛，但错误形态已经变成"任务在装配之后失败了"。两种表达对应两种真实的排查路径，混成一种反而更难读。
3. **让同一份规则在两处生效但不重复实现**。`validate_streaming_insert_rate` 与页面上的 `validate_streaming_insert_rates` 是**两条独立的代码**，不是同一个函数的两次调用——一条在 pydantic 里抛异常，一条在 Streamlit 里渲染红字并让 Run 按钮失效。它们判的规则一模一样，但严格的实现（排除 `bool`、要求正整数）只在 pydantic 那一份里。
4. **让"哪个库能跑哪类用例"这件事只有一个来源**。`DB.supports_case_label` 同时被 `TaskConfig.validate_supported_workload`（提交时拒）和 `UICaseItem.supports_dbs`（渲染时把不该出现的选项藏掉）调用。UI 藏选项不是为了好看，是为了让用户在选之前就看不到跑不了的组合；但它不是安全的唯一保障——绕过 UI 直接 POST 时，兜底的是那个 pydantic 校验器。

### 它不解决什么

四条边界，都是读这段代码时最容易高估它的地方：

- **不保证所有 case 类型的 k 都被 pydantic 拦住**。`validate_case_k` 的第一句是 `if self.case_id == CaseType.Performance and self.k is not None`。也就是说 `Performance768D100M`（编号 3）这类**老的分档 case 根本不进这条分支**。仓库自己的测试就是证据：`CaseConfig(case_id=CaseType.Performance768D100M, k=1_000_001)` 在测试模块的 `parametrize` 列表里被正常构造出来，直到 `runner._pre_run(...)` 才抛 `ValueError` 并且断言"此时 `init_db` 还没被调用"。把这条规则想成"所有 k 都在构造期校验"会直接读错失败点。
- **不去校验 `k` 与 `nq` 的组合**。`k` 是返回条数，`nq` 是单次请求里的查询向量条数，两者在 `CaseConfig` 里相邻，但没有任何校验器把它们放在一起看。`nq > 1` 的合法性要等 `_validate_nq`：它要看 `case.label`、看 `is_multitenant`、还要看 `db.init_cls.supports_batch_search`——最后一项必须先把那个后端的客户端类 import 进来。
- **不校验"这个数据集有没有真值"**。`CaseConfig` 里没有 `with_recall` 字段，`TaskConfig` 里也没有。是否需要真值由**数据集**的 `with_gt` 与**用例**的 `measure_recall` 各自声明，`TaskConfig` 一个都不看。所以"我关掉了召回，是不是就不用下真值文件了"这个问题，答案不在这两个类里，而在 `_pre_run` 里那句 `getattr(self.ca, "measure_recall", True)` 上。
- **不做跨字段的类型收敛**。`custom_case` 的类型就是 `dict | None`，里面装什么 pydantic 完全不知道。所以 `insert_rate` 是从一个裸字典里 `get` 出来的，必须靠手写的 `isinstance(insert_rate, int) and not isinstance(insert_rate, bool)` 才能挡住 `"500"` 与 `True`。这也解释了为什么这条规则只能写在 `TaskConfig` 上：只有那里同时握着批大小和那个裸字典。

### 上下游是谁

- **上游有三个构造点**：Streamlit 的 `generateTasks` 在双层循环里拼 `TaskConfig(db=..., db_config=..., case_config=case, db_case_config=..., insert_batch_size=batch_size)`；REST 的 `/run` 先把请求体里的 `case_config` 重新塞进 `CaseConfig(**...)` 再拼 `TaskConfig`；CLI 在 `run` 命令里把 click 参数摊成 `CaseConfig(...)` 与 `TaskConfig(...)`。三条路径都**先建 `CaseConfig` 再建 `TaskConfig`**，因为后者持有前者——顺序反了就不可能有交叉校验。
- **下游是两个消费者**：`Assembler.assemble` 读 `task.case_config.case` 拿到用例实例、读 `task.db.init_cls` 判 FTS 支持、并把数据集的 `metric_type` **写回** `task.db_case_config`；`CaseRunner._pre_run` 读 `stages`、`case_config.k`、`case_config.nq`、`case_config.custom_case`，补齐 pydantic 判不了的那部分。
- **校验失败的落点不同，而且 Streamlit 那条路比想象中更"早"**。页面主流程是 `run_test.py` 里的四步：`dbConfigSettings` 给出 `isAllValid`、`caseSelector` 给出 `activedCaseList`、`runSettings` 给出 `(batch_size, areRunSettingsValid)`，然后 `isAllValid = isAllValid and areRunSettingsValid`。**关键在下一行**：`tasks = generate_tasks(...) if isAllValid else []`——前端自己的校验一旦说不行，`generate_tasks` 根本不会被调用，于是那些 `TaskConfig` 连构造都不会发生，pydantic 的 `ValidationError` 也就不会出现；`submitTask` 拿到空列表与 `isAllValid=False`，渲染 `st.error("Make sure all config is valid.")` 并把 Run 按钮 `disabled=True`。反过来说，凡是能走到 `generate_tasks` 的提交，前端那几道检查已经放行了，剩下的 `ValidationError` 只会来自前端不检查的维度（比如 Warm 与流式的组合——那条在 UI 里是靠 `supports_dbs` 把选项藏掉，而不是靠 `runSettings` 报错）。REST 路径上则被 `except Exception` 兜住并返回 `failed_res(message=f"invalid tasks: {e}")`，`benchmark_runner.run` 根本没有被调用，所以 `latest_error` 不会被写、`has_running()` 一直为假；CLI 路径上 click 的 `IntRange(min=1)` 会先把 `--k 0` 拦掉，测试断言输出里有 `range` 字样——也就是说同一个非法值在三条入口上由三层不同的代码拦。

<figure class="wiki-viz" data-viz="vdb-taskcase-struct-layout" data-kind="struct-layout" data-title="TaskConfig 的七个字段与 CaseConfig 的六个字段，以及五个校验器各自读哪几个字段"></figure>

## 数据结构长什么样

### CaseConfig 的六个字段

`CaseConfig` 是这一层里最"薄"的对象，六个字段几乎都在描述"这一次搜索要什么样"：

| 字段 | 类型 | 默认 | 谁读它 | 校验器 |
|---|---|---|---|---|
| `case_id` | `CaseType` | 必填 | `validate_case_k` 判分支、`case` 属性查 `type2case` | 枚举本身（30 个成员） |
| `custom_case` | `dict \| None` | `None` | `case` 属性、`validate_payload_profile`、`validate_streaming_insert_rate` | **无类型校验**，裸字典 |
| `payload_profile` | `PayloadProfile \| None` | `None` | `validate_payload_profile`、`case` 属性、`Case.estimated_payload_bytes_per_query` | 见下 |
| `k` | `int \| None` | `config.K_DEFAULT`（100） | `validate_case_k`、`_pre_run`、三个搜索 runner | `validate_k` |
| `nq` | `PositiveInt` | `1` | `_validate_nq`、`MultiProcessingSearchRunner` | pydantic 内建（>0） |
| `concurrency_search_config` | `ConcurrencySearchConfig` | 四个默认值 | 并发扫描 runner | 子模型自校验 |

`k` 的默认值不是 `None` 而是 `100`，这是刻意的：`None` 只留给出"我就是要用默认值"的调用方。两者最终等价（`_pre_run` 里 `self.config.case_config.k or config.K_DEFAULT`），但 `validate_case_k` 对 `None` 是直接放行的——**显式传 `k=None` 会跳过整条上界校验**，而传 `k=100` 不会。

`nq` 与 `k` 的类型差异也值得看一眼：`k` 是 `int | None` 外加一个手写的符号校验器，`nq` 直接用 `PositiveInt`。选择不同的原因不是风格，而是 `k` 需要允许 `None`——`PositiveInt | None` 也能表达，但那样就必须放弃"默认 100"这个让人少写一个字段的便利。

### TaskConfig 的七个字段

| 字段 | 类型 | 默认 | 与 `CaseConfig` 的交叉点 |
|---|---|---|---|
| `db` | `DB` | 必填 | `validate_supported_workload` 要按它分支 |
| `db_config` | `DBConfig` | 必填 | 只贡献 `db_label` / `version` 给 `db_name` |
| `db_case_config` | `DBCaseConfig` | 必填 | 被 `Assembler` 写入数据集 `metric_type`；`_validate_vector_payload_profile` 读它 |
| `case_config` | `CaseConfig` | 必填 | 五个交叉校验里有四个读它 |
| `stages` | `list[TaskStage]` | 四个全开 | `_validate_cloud_cold_latency_config` 看 `LOAD` 在不在 |
| `load_concurrency` | `int` | `0`（等于 cpu_count） | 不交叉，只进装载 runner 的 `max_workers` |
| `insert_batch_size` | `PositiveInt` | `100` | `validate_streaming_insert_rate` 拿它当除数 |

两处细节。第一，`stages` 的默认值是一个**模块级列表** `ALL_TASK_STAGES`，不是元组；pydantic 在实例化时会为每个实例复制一份列表默认值，所以两个 `TaskConfig` 拿到的是两个不同的 list 对象，改其中一个不会污染另一个（这一点与"Python 函数默认参数"的经典坑相反，值得记住）。第二，`insert_batch_size` 用的是 `PositiveInt`，它在宽松模式下会把 `True` 当成 `1` 接受——**布尔值能混过这个字段**；而 `custom_case` 里的 `insert_rate` 因为不在 pydantic 管辖范围内，反而被手写代码显式排除了 `bool`。同一个"必须是正整数"的意图，在两个位置由两种强度不同的机制实现。

### 五个校验器各自读哪几个字段

| 校验器 | 类型 | 触发条件 | 读的字段 | 抛什么 |
|---|---|---|---|---|
| `validate_k` | `field_validator("k")` | 每次构造 | `k` | `ValueError("K must be positive, ...")` |
| `validate_case_k` | `model_validator(after)` | **仅** `case_id == CaseType.Performance` 且 `k is not None` | `case_id`、`custom_case`、`k`，以及一套现构造的 `Case`（连带数据集与过滤器） | `ValueError("{数据集} supports K from 1 to {max_k}, got {k}")` |
| `validate_payload_profile` | `model_validator(after)` | `payload_profile` 非 `None` | `payload_profile`、`case_id`、`custom_case["payload_profile"]` | 两条 `ValueError`，见下 |
| `validate_supported_workload` | `model_validator(after)` | `db is DB.Warm` | `db`、`case_config.case_id`、`case_config.case.label` | `ValueError("{db} supports only performance cases; ...")` |
| `validate_streaming_insert_rate` | `model_validator(after)` | `case_id` 属于两个流式项 | `case_config.case_id`、`case_config.custom_case["insert_rate"]`、`insert_batch_size` | 三条 `ValueError` |

后三个都是 `mode="after"`，意味着它们跑在字段级校验全部通过之后——所以"`k` 是负数"和"`k` 超出真值宽度"永远不会同时出现在同一次报错里，前者先炸。

`validate_case_k` 是这张表里唯一**为了取一个数值而构造 `Case`** 的一行：它为了拿上界，会真的 `self.case_id.case_cls(self.custom_case)` 构造一个完整的 `Case` 实例，而 `CaseType.Performance` 这条路径上的 `Case` 构造会调 `get_dataset_manager`，那里对注册表里那份单例做 `model_copy(deep=True)`——**每次构造都深拷贝一份 `DatasetManager`**。这正是它只对 `CaseType.Performance` 开口的直接原因，见「关键取舍」。

<figure class="wiki-viz" data-viz="vdb-taskcase-validate-flow" data-kind="flow-chart" data-title="三次拒绝的出口：validate_k 判符号、validate_case_k 判真值宽度、validate_streaming_insert_rate 判整除，以及 pydantic 够不到的那些"></figure>

## 怎么实现的

### 第一步：validate_k 只判符号

```
@field_validator("k")
@classmethod
def validate_k(cls, value: int | None) -> int | None:
    if value is not None and value <= 0:
        msg = f"K must be positive, got {value}"
        raise ValueError(msg)
    return value
```

它只做一件事：`None` 放行，非 `None` 就必须 `> 0`。上界**完全不在**这里。`k=0` 会被拒，`k=-1` 会被拒，`k=10**9` 在这里畅通无阻。这个设计的后果是"显然错误"和"相对错误"被分给了两层：零和负数不需要任何上下文就能判，所以留在最便宜的位置；上界需要知道数据集真值有多宽，所以往下走。

顺带一个边界：`k=0` 在 CLI 上更早被拦——`--k` 的 click 类型是 `IntRange(min=1)`，所以在 pydantic 见到这个值之前 click 就报了 `range` 类错误。同一个非法值，CLI 上你看到的是 click 的措辞，REST 上看到的是 pydantic 的措辞。

### 第二步：validate_case_k 把 k 顶到真值宽度上

这是整页最需要逐字读的一段：

```
@model_validator(mode="after")
def validate_case_k(self) -> Self:
    if self.case_id == CaseType.Performance and self.k is not None:
        case = self.case_id.case_cls(self.custom_case)
        max_k = case.dataset.max_search_k(case.filters)
        if max_k is not None and self.k > max_k:
            msg = f"{case.dataset.data.name} supports K from 1 to {max_k}, got {self.k}"
            raise ValueError(msg)
    return self
```

三层数据流：`case_id` → `Case` 实例 → `dataset.max_search_k(filters)`。上界不是常量，是**数据集自己算出来的**：

- `ParquetDatasetManager.max_search_k` 对 `ParquetDataset`（多模态那 3 条）直接返回 `data.ground_truth_width`，对 LAION 走 `LAION_INT_FILTER_SEARCH_WIDTHS`（按过滤率查表，取该档最大宽度），无过滤时返回 `LAION_SEARCH_DATASET_FILES[-1][0]`（一百万）；**对其余一切数据集返回 `None`**——判定只有 `isinstance(self.data, ParquetDataset)` 与 `isinstance(self.data, LAION)` 两个分支，而 `Cohere` / `OpenAI` / `Bioasq` / `GIST` / `SIFT` / `Glove` 都是 `BaseDataset` 的直接子类，既不是前者也不是后者，于是 `max_search_k` 直接返回 `None`。
- `Hdf5DatasetManager.max_search_k` 返回 `data.ground_truth_width`，而 `Hdf5Dataset` 的这个字段默认 100。于是 VIBE 那 24 条数据集在构造期就有硬上界 100。
- 基类 `DatasetManager.max_search_k` 返回 `None`——于是"没注册上界的"数据集自动跳过校验，而不是被当成上界 0 全拒。

这条不对称很值得记：**同样是 `CaseType.Performance`，配 VIBE 数据集时 k=101 在构造期就死，配 Cohere 时 k=1000001 也能构造成功**。而且它绕过的还不止一道门——`_pre_run` 里那句 `resolve_search_files(k=..., filters=...)` 对 Cohere 同样不判 k（它落到函数末尾那句"用数据集自带的 test/gt 文件"的兜底返回，`width` 填的是 `None`）。真正拦住它的是再往下的 `prepare()`：`ParquetGroundTruth.from_file(..., minimum_width=requested_k)` 在逐行读真值时发现 `width < minimum_width`，抛 `ValueError("Ground truth width ... is smaller than requested K=...")`。

这就带出第三个落点，而且它的位置比前两个都靠后：`_pre_run` 的顺序是 **`resolve_search_files` → `init_db(drop_old)` → … → `prepare(...)`**。所以 LAION 的非法 k 死在 `init_db` 之前（库里干净），而 Cohere 的非法 k 死在 `init_db` **之后**——集合已经被建出来（`drop_old` 为真时旧集合已经被删掉）才失败。这也是为什么值得把"这条上界在哪一层被拒"当成分类型的知识记住：同一个用户操作，在两种数据集上留下的现场完全不同。

所以"k 超了"的确切含义是：**k 超过了这份数据集发布的真值文件能提供的邻居宽度**。不是后端 TopK 限制，也不是内存限制。这也顺带回答了"k 与 topk 是不是两个字段"：**代码里没有 `topk` 这个配置字段**，`k` 是唯一的查询深度；`topk` 这两个字在仓里另有几处落点，但都不是配置字段：Milvus/Zilliz 的 `query_mode=large_topk` 集合属性字符串（由 `_collection_properties` 在 `k > MILVUS_DEFAULT_TOPK_LIMIT`（16384）时返回），LAION 真值文件名里的 `top1m` / `top100k` 后缀，以及各后端客户端自己把 `k` 转成 `topK` / `topk` 关键字实参的调用点。前两者分别是**后端集合创建参数**与**文件名片段**，后者是**客户端方法的形参名**——没有一处是 `TaskConfig` 或 `CaseConfig` 的字段。

`if max_k is not None` 那个判断还藏着一个反直觉点：`max_search_k` 内部对 Parquet 数据集会调 `_validate_registered_filters(filters)`，而那个函数在 `filters.type != NonFilter` 时直接抛 `ValueError("Parquet dataset does not contain scalar fields or filtered ground truth")`。也就是说这条"k 上界"校验在带过滤的 Parquet 用例上会先因为**过滤器**而炸，而不是因为 k。不过 `CaseType.Performance` 的用例构造函数本身拒绝 `filter_rate` 与 `label_percentage`（`Performance.__init__` 里那段 `supplied_filters` 检查），所以这个分支在 `CaseType.Performance` 上实际走不到——两条规则恰好互相封住了对方的边缘。

### 第三步：validate_payload_profile 的三个出口

```
@model_validator(mode="after")
def validate_payload_profile(self) -> Self:
    if self.payload_profile is None:
        return self
    case_cls = type2case[self.case_id]
    if not issubclass(case_cls, PerformanceCase):
        raise ValueError("Top-level payload_profile is only supported for PerformanceCase cases")
    legacy_profile = (self.custom_case or {}).get("payload_profile")
    if legacy_profile is not None and PayloadProfile(legacy_profile) != self.payload_profile:
        raise ValueError("Top-level payload_profile conflicts with custom_case payload_profile")
    return self
```

三个出口分别是"没给就放过"、"给了但这条用例不是 `PerformanceCase` 的子类就拒"、"两处都给了且不相等就拒"。三个细节值得单说：

**第一，`issubclass` 的对象是类而不是实例。** `type2case[self.case_id]` 拿到的是用例的**类**，所以这条校验不需要构造 `Case`，比 `validate_case_k` 便宜得多。`CapacityCase`、`CloudInsertCase`、`CloudColdLatencyCase` 都直接继承 `Case`，因此顶层 `payload_profile` 在这三类上必被拒；`Performance`、`CloudPayloadSearchCase`、`CloudMultiTenantSearchCase` 继承 `PerformanceCase`，放行。FTS 那两类继承的是 `FtsPerformanceCase(Case)`——**不是** `PerformanceCase`，所以 FTS 用例也不能写顶层 `payload_profile`；它们的 `payload_profile` 只能从 `custom_case` 里进（CLI 的 `get_case_payload_profile` 正是先 `issubclass(type2case[case_type], PerformanceCase)`，为假就返回 `None`，让这个值只走 `custom_case` 那条路）。

**第二，`legacy_profile` 只做相等比较，不做写入。** 两处都给了且相等时什么也不发生——`custom_case` 里的那份保持原样，顶层的这份也保持原样，直到有人读 `case` 属性。`CaseConfig.case` 才是真正的合并点：

```
@property
def case(self) -> Case:
    custom_case = dict(self.custom_case or {})
    if self.payload_profile is not None:
        custom_case["payload_profile"] = self.payload_profile
    return self.case_id.case_cls(custom_case or None)
```

它先 `dict(...)` 复制一份再写，所以**顶层 `payload_profile` 永远不会污染 `custom_case` 本身**。仓库的测试直接断言这个行为：构造 `CaseConfig(case_id=Performance768D100M, custom_case={}, payload_profile=VECTOR)` 之后，`case.payload_profile` 是 `VECTOR`，而传进去的那个字典仍然是 `{}`。这个"复制而不是原地改"的选择，让 `CaseConfig` 可以安全地被放进字典当键（`UICaseItem.get_cases` 就是这么用的）。

**第三，`PayloadProfile(legacy_profile)` 会在冲突判断之前再校验一次。** 如果 `custom_case` 里写的是 `"vectors"`（拼错），`PayloadProfile("vectors")` 抛的是枚举的 `ValueError`，而不是那句"conflicts with"——报错文案会指向"非法枚举值"而不是"配置冲突"，这条排查线索是对的，但它来自枚举而不是这个校验器。

### 第四步：validate_supported_workload 只对 DB.Warm 开口

```
unsupported = {CaseType.CapacityDim128, CaseType.CapacityDim960,
               CaseType.StreamingPerformanceCase, CaseType.StreamingCustomDataset}
if self.db is DB.Warm and (
    self.case_config.case_id in unsupported or not self.db.supports_case_label(self.case_config.case.label)
):
    raise ValueError(f"{self.db.value} supports only performance cases; ...")
```

这段看起来是"两个条件"，实际只有一个在起作用。`supports_case_label` 的实现是 `return self != DB.Warm or label == CaseLabel.Performance`——在 `db is DB.Warm` 已经成立的分支里，它退化成 `label == CaseLabel.Performance`，而 `unsupported` 里那四个 case 的 label 分别是 `Load`、`Load`、`Streaming`、`Streaming`，**全部已经被第二个条件覆盖**。那个集合因此是文档性的：它把"Warm 明确不支持哪四类"写在了代码里，哪怕逻辑上是冗余的。

这条校验也解释了为什么它必须写在 `TaskConfig` 上而不是 `CaseConfig` 上：判断依据里有一半是 `db`，而 `CaseConfig` 根本不知道自己要跑在哪个库上。`CaseConfig` 可以脱离 `TaskConfig` 单独存在（UI 的用例列表里就是一堆裸 `CaseConfig`），所以任何需要 `db` 的规则都只能上移。

### 第五步：validate_streaming_insert_rate 是唯一从 custom_case 里取算术量做判定的校验

```
if self.case_config.case_id not in streaming_case_types:
    return self
custom_case = self.case_config.custom_case or {}
insert_rate = custom_case.get("insert_rate", config.DEFAULT_STREAMING_INSERT_RATE)
if not isinstance(insert_rate, int) or isinstance(insert_rate, bool) or insert_rate <= 0:
    raise ValueError("streaming insert_rate must be a positive integer")
rate_is_too_low = insert_rate < self.insert_batch_size
rate_is_divisible = insert_rate % self.insert_batch_size == 0
if rate_is_too_low: raise ValueError(...)
if not rate_is_divisible: raise ValueError(...)
```

为什么这条在 `TaskConfig` 上：`insert_batch_size` 是 `TaskConfig` 的字段，`insert_rate` 藏在 `CaseConfig.custom_case` 那个裸字典里。**跨两个对象、且其中一边是无类型字典**——这正是"必须上移到 `TaskConfig`"的第三种理由（前两种是"需要 `db`"与"需要数据集"）。

三个手写检查的顺序也有讲究。类型检查在第一行：`isinstance(insert_rate, int)` 挡字符串，`isinstance(insert_rate, bool)` 挡布尔（`bool` 是 `int` 的子类，不排掉的话 `True` 会变成速率 1），`<= 0` 挡零和负数。**这三个条件必须写在比较之前**，否则 `"500" < 100` 会抛 `TypeError` 而不是给出一句人话。然后才是"太小"与"不整除"两条业务规则——注意"太小"的判断其实被"不整除"部分覆盖（`insert_rate < batch_size` 时 `insert_rate % batch_size == insert_rate != 0`），但两条都写出来是为了给出不同的错误文案：前者是"速率低于一个批次"，后者是"速率不是批次的整数倍"，用户看到的消息不同，改法也不同。

还有一个默认值的来源：`custom_case` 里没写 `insert_rate` 时取 `config.DEFAULT_STREAMING_INSERT_RATE`（500）。也就是说"忘记填速率"不是错误，是静默用了 500；而 `StreamingPerformanceCase.__init__` 的默认参数也是 500。两处默认值必须手工保持一致，代码里没有任何机制保证这一点。

### 第六步：pydantic 判不了的被推到 _pre_run

`CaseRunner._pre_run` 里有四个检查，共同特点是"需要先 import 某个后端的客户端类"或"需要先解析真值文件"：

1. `_validate_nq`：`nq == 1` 直接返回；否则要求 `label == Performance`、非多租户、且 `db.init_cls.supports_batch_search`。最后一项是**具体后端客户端的类属性**，`init_cls` 这个 property 会当场 `from .milvus.milvus import Milvus` 之类的延迟导入把那个模块拉进来。这就是它不能放在 pydantic 里的原因：`TaskConfig` 的构造只要读 `db` 这个枚举值，不需要任何后端的实现类；而 `nq` 的合法性必须读那个类。
2. `_validate_vector_payload_profile`：非 FTS 的 `Performance` 用例要求 `db.init_cls.supports_payload_profile(profile)` 为真。基类实现只认 `IDS_ONLY`，所以"选了 `vector` 但后端不支持"要到这一步才报 `NotImplementedError`。
3. `_validate_cloud_cold_latency_config`：云冷延迟用例必须"不清旧数据、不装载"，即 `drop_old` 为假且 `LOAD` 不在 `stages` 里。它读的是 `stages` 这个 `TaskConfig` 字段，但判断依据里还有 `drop_old` 这个运行时参数（`CaseRunner.run(drop_old)` 传进来的），所以构造期判不了。
4. 真值宽度的**第二次**校验：`requested_k = case_config.k or K_DEFAULT`，然后 `ground_truth_k` 在"是 Performance 且 `measure_recall` 为真"时取 `requested_k`，否则退回 `K_DEFAULT`；接着 `resolve_search_files(k=ground_truth_k, filters=...)` 再做一次 `k > ground_truth_width` 的拒绝。

第 4 条是整页最有信息量的一处：**同一个上界被检查了两次，两次的触发条件不同**。pydantic 那次只覆盖 `CaseType.Performance`；这次覆盖所有 case，但只在 `measure_recall` 为真时用真实 k，否则用的是 100。所以一条 `Performance768D100M`、`k=1000001` 的用例，pydantic 放行，`_pre_run` 拒——而且拒在 `init_db` 之前（测试断言了 `init_called is False`），所以库里不会留下半个集合。

### 第七步：Assembler 与 _collection_properties 的二次改写

还有两处在"校验"这个词的边上，容易被忽略：

`Assembler.assemble` 里有一段写操作：非 `EmptyDBCaseConfig`、非 FTS、且数据集有 `metric_type` 时，把 `c.dataset.data.metric_type` **赋值给** `task.db_case_config.metric_type`。这是把 `CaseConfig → Case → 数据集` 的信息往下推到 `db_case_config`，方向与校验相反（是指令不是检查），但它承担了同一类职责：保证两层的距离度量一致。副作用是它改的是传进来的那个 `TaskConfig` 对象本身——同一个 `TaskConfig` 被复用两次不会出问题（幂等），但如果有人先 `assemble` 再读 `db_case_config.metric_type` 期望看到用户原始输入，就会看到被覆盖后的值。

`_collection_properties` 是另一处"读 `k` 决定行为"：`requested_k = case_config.k or K_DEFAULT`，仅当 `db` 属于 `{Milvus, ZillizCloud}`、`label == Performance`、且 `requested_k > 16384` 时返回 `{"query_mode": "large_topk"}`。这个字典会进 `load_reuse_key`（第 7 个分量），所以"k 是否超过 16384"会直接改变集合的复用身份——两条只差 k 的用例不会被判成可以复用同一份已装数据。这是交叉校验的另一种形态：**不是拒绝，而是改变后续行为**。

## 一次操作里数据怎么变

拿两条真实的错误路径走完，看每一步是谁在读谁：

| 步 | 动作 | `CaseConfig` 状态 | `TaskConfig` 状态 | 谁判 | 结果 |
|---|---|---|---|---|---|
| 0 | 起点：`CaseConfig(case_id=Performance768D100M)` | `k=100`、`custom_case=None` | 不存在 | — | — |
| 1 | 用户把 k 改成 1000001 | `k=1000001` | 不存在 | `validate_k` | 放行（>0） |
| 2 | 同上 | 同上 | 不存在 | `validate_case_k` | **跳过**（`case_id` 不是 `CaseType.Performance`） |
| 3 | 同上 | 同上 | 不存在 | `validate_payload_profile` | 跳过（`payload_profile` 是 `None`） |
| 4 | 拼 `TaskConfig(db=Milvus, ..., case_config=...)` | 不变 | 七个字段齐 | `validate_supported_workload` | 跳过（`db` 不是 Warm） |
| 5 | 同上 | 不变 | 不变 | `validate_streaming_insert_rate` | 跳过（不是流式项） |
| 6 | `Assembler.assemble` → `CaseRunner` | 不变 | `db_case_config.metric_type` 被写成本数据集的 `L2` | `Assembler` | 通过 |
| 7 | `_pre_run`：`requested_k = 1000001`；是 Performance 且 `measure_recall` 为真 → `ground_truth_k = 1000001` | 不变 | 不变 | `_pre_run` | — |
| 8 | `resolve_search_files(k=1000001, filters=non_filter)` → LAION 分支 | 不变 | 不变 | `DatasetManager` | `ValueError("LAION supports K up to 1,000,000, got 1,000,001")` |
| 9 | 异常冒到 `CaseRunner.run` 之前 | 不变 | 不变 | — | **`init_db` 未被调用，库里没有半成品集合** |

第二条路径走流式：

| 步 | 动作 | `insert_batch_size` | `custom_case` | 谁判 | 结果 |
|---|---|---|---|---|---|
| 0 | `CaseConfig(case_id=StreamingCustomDataset, custom_case={"insert_rate": 250})` | 不存在 | `{"insert_rate": 250}` | 三个 `CaseConfig` 校验器 | 全部放行 |
| 1 | 拼 `TaskConfig(..., insert_batch_size=100)` | 100 | 不变 | `validate_supported_workload` | 跳过（db 不是 Warm） |
| 2 | 同上 | 100 | 不变 | `validate_streaming_insert_rate` | `250 >= 100` 成立，`250 % 100 = 50 != 0` → **`ValueError("... must be divisible by insert_batch_size (100)")`** |
| 3 | 用户改成 200 重试 | 100 | `{"insert_rate": 200}` | 同上 | `200 >= 100` 且 `200 % 100 == 0` → 放行 |
| 4 | 换 `db=DB.Warm` 重试（同一条流式用例） | 100 | 同上 | `validate_supported_workload` | `StreamingCustomDataset` 在 `unsupported` 里 → **`ValueError("Warm supports only performance cases; ...")`** |

四点值得留意。

**第一，两条路径的失败时机差了整整一个阶段。** 第 8 步失败时 `TaskConfig` 已经构造成功、`CaseRunner` 已经建好、`Assembler` 已经跑完；第 2 步失败时连 `TaskRunner` 都还没出现。对用户来说前者是"提交成功但任务异常"，后者是"这段 JSON 根本不合法"。

**第二，两条路径的拒绝者不同，但它们读的是同一份数据。** `validate_case_k` 与 `_pre_run` 都最终落到 `max_search_k` / `ground_truth_width`，只是前者多绕了 `case.dataset`。所以修一处上界（比如给 LAION 发布更宽的真值）会同时改变两处的判定——这是好的耦合，说明上界只有一个来源。

**第三，`ground_truth_k` 的三元表达式让"不测召回的用例"不必为大 k 付出代价。** 一条 `measure_recall=False` 的用例（多租户云用例就是这样，类属性默认 `False`）即使声明了 k=1000，`ground_truth_k` 也退回 100，于是它只需要那份 100 宽的真值。这不是放宽校验，而是"它本来就不算召回，不需要那么宽的真值"——校验的对象跟着实际需求走。

**第四，`payload_profile` 的合并发生在读取时而不是构造时。** 上表两条路径都没碰它；一旦碰了，`CaseConfig.custom_case` 依然是原来的字典，`case` 属性每次调用都会重新复制并注入。这意味着同一个 `CaseConfig` 多次读 `case` 得到的是多个不同的 `Case` 实例（也意味着 `case` 不是廉价的缓存属性，别在循环里反复读）。

**第五，第二张表如果在 Streamlit 页面上走，第 2 步永远到不了。** 页面那边 `runSettings` 会先算出 `areRunSettingsValid=False`，于是 `tasks` 是空列表、`generate_tasks` 不被调用，`TaskConfig` 根本不构造，pydantic 那句 `must be divisible by insert_batch_size` 也就不会出现——用户在控件下面看到的是 `runSettings` 自己渲染的那句（措辞不同：`Streaming Insert Rate (250) must be divisible by Insert Batch Size (100).`，带句点、带大小写差异）。两张表里的第二张实际上只对应 REST 或 CLI 那条路。这也是"同一套规则写两遍"这个取舍最容易被误读的地方：**pydantic 那份不是给页面用的，是给绕过页面的入口用的。**

<figure class="wiki-viz" data-viz="vdb-taskcase-payload-diff" data-kind="state-diff" data-title="payload_profile 的三种写法：只写 custom_case、只写顶层、两处都写，分别落到什么状态"></figure>

## 关键取舍

### 取舍一：k 的上界校验留在最便宜的位置，只覆盖 CaseType.Performance

`validate_case_k` 为了拿上界必须构造一个完整 `Case`。而 `CaseType.Performance` 的构造函数走 `get_dataset_manager(name)`，那里对注册表里的单例做 `model_copy(deep=True)`——所以这条校验每跑一次，就深拷贝一份 `DatasetManager`。UI 侧的量级是可数的：`UI_CASE_CLUSTERS` 是模块级列表，"VIBE Search Performance" 与 "VDBBench Multimodal Search Performance" 两个簇里的每个条目都是 `CaseConfig(case_id=CaseType.Performance, custom_case={"dataset_name": ...})`，而 `_HDF5_DATASETS` 有 24 条（`_hdf5_manager` 把 `family` 一律写成 `"VIBE"`）、`_PARQUET_DATASETS` 有 3 条（`family="VDBBench"`）。也就是说**光 import 这个配置模块就要付 27 次 `CaseConfig` 构造**，而每次构造之前 `get_registered_datasets` 已经深拷贝过一份、构造时 `get_dataset_manager` 又深拷贝一份——合计 54 份。所以代码给这条校验加了一个精确的开关：只对 `CaseType.Performance`（编号 501，那个"用注册数据集名跑标准性能用例"的统一入口）生效。放弃的是覆盖面——`Performance768D100M` 这类老分档 case 的非法 k 只能等 `_pre_run`。换来的是"UI 构造用例列表"这条最热的路径上没有一次多余的对象构造。代价在排查体验上：同一个错误在两种 case 上出现在两个位置，日志里一句 `ValueError` 在装配前还是装配后，需要读者记得这个分支。

### 取舍二：custom_case 用裸 dict，不用一层 pydantic 模型

`custom_case: dict | None` 意味着里面可以装任意键、任意类型，pydantic 一个字都不管。放弃的是"流式速率必须是正整数"这类规则能被类型系统免费保证——它们只能靠手写的 `isinstance` 与 `not isinstance(..., bool)` 兜住。换来的是**用例的可扩展性**：`CaseType` 有 30 个成员，每个的 `custom_case` 键集合都不一样（流式要 `insert_rate` / `search_stages` / `concurrencies`，云插入要 `duration` / `readiness_timeout`，多租户要 `tenant_count` / `tenant_prefix` / `tenant_id_width`），要是给每种 case 配一个 pydantic 模型，`CaseConfig` 就得变成一个大联合类型，而 `case_cls(**custom_case)` 那种"把字典直接摊成构造参数"的写法就没法用了。放弃静态类型、保留"字典直通构造函数"，是这个框架容纳 30 种用例的直接代价。

### 取舍三：同一套流式速率规则写两遍

`TaskConfig.validate_streaming_insert_rate`（pydantic，抛 `ValueError`）与 `runSettings.validate_streaming_insert_rates`（Streamlit，返回 `(bool, errors)` 并渲染红字）判的是同一条规则，但实现是两份。严格的那份在 pydantic 里（多排了 `bool`、多要求正整数），宽松的那份只比大小和取模。放弃的是"规则只有一处实现"——改规则要改两个文件，漏改一处就会出现"页面没红但提交被拒"或"页面红了但其实能跑"。换来的是错误能在**用户改参数的同一秒**出现在控件下面，而不是等到点 Run 之后。对交互式工具来说这个体感差异很大；对一个跑几十小时的长任务来说，早一秒看到比措辞统一重要。

### 取舍四：需要 db 的规则一律上移到 TaskConfig，哪怕语义上属于用例

"Warm 只能跑性能用例"、"nq>1 需要后端支持批量搜索"、"payload_profile 需要后端支持"这三条，语义上都像是在描述**用例**，但都写在 `TaskConfig` 或 `CaseRunner` 里。原因只有一个：判断依据里含 `db` 或 `db.init_cls`。放弃的是"用例自身完整描述自己是否可跑"——一个裸 `CaseConfig` 永远不能说"我不能在这个库上跑"。换来的是 `CaseConfig` 可以脱离库单独存在，于是 UI 能先把用例列表画出来、再去和用户选的库做笛卡尔积式的过滤（`UICaseItem.supports_dbs` 就是干这个的）。如果这些规则下沉到 `CaseConfig`，UI 那一步就得先知道所有库。

## 边界与常见误解

**误解一：以为所有 case 的 k 上界都在构造期被 pydantic 拦住。** 两层漏斗都在漏。第一层是 case 类型：`validate_case_k` 的第一句 `if self.case_id == CaseType.Performance and self.k is not None` 把绝大多数 case 排除在外，`CaseConfig(case_id=Performance768D100M, k=1_000_001)` 构造成功——仓库测试就是这个断言的形状：非法 k 在 `parametrize` 里先被构造出来，`pytest.raises` 圈住的是 `runner._pre_run(...)`。第二层是数据集：即便 `case_id` 真是 `CaseType.Performance`，`max_search_k` 对那些只有 `BaseDataset` 的老数据集（Cohere / OpenAI / Bioasq / GIST / SIFT / Glove）返回 `None`，校验照样跳过，最后是 `prepare()` 读真值文件时才炸，而那时 `init_db` 已经跑过了。

**误解二：以为有个叫 `topk` 的配置字段，和 `k` 是两个东西。** `TaskConfig` 与 `CaseConfig` 两个类里都没有 `topk` 字段，`k` 是唯一的查询深度。`topk` 只在三处出现，且都不是配置字段：Milvus/Zilliz 的集合属性 `{"query_mode": "large_topk"}`（`k > 16384` 且库属于这两个时才加）、LAION 真值文件名后缀 `top100k` / `top1m`、以及各后端客户端把 `k` 转成 `topK` / `topk` 关键字实参的调用点。

**误解三：以为"关掉召回"就能少下一份真值。** 代码里没有 `with_recall` 字段。是否要真值由数据集的 `with_gt` 与用例的 `measure_recall` 决定，而 `TaskConfig` 一个都不校验。真正生效的是 `_pre_run` 里那句 `getattr(self.ca, "measure_recall", True)`：为假时 `ground_truth_k` 退回 `K_DEFAULT`（100），于是只需要那份 100 宽的真值。所以"不测召回"确实降低了真值宽度要求，但不是通过一个开关字段，而是通过一个 `getattr` 的三元表达式。

**误解四：以为顶层 `payload_profile` 会写进 `custom_case`。** 它只在 `CaseConfig.case` 这个属性里被注入一份**副本**。`CaseConfig(custom_case={}, payload_profile=VECTOR)` 之后，传进去的那个字典仍然是 `{}`（测试直接断言了这一点）。所以"我先设顶层再读 `custom_case["payload_profile"]`"会 `KeyError`；要读就读 `case.payload_profile`。

**误解五：以为两处都写 `payload_profile` 时顶层赢。** 相等时两边都不动；不相等时直接抛 `ValueError("Top-level payload_profile conflicts with custom_case payload_profile")`——**没有赢家，只有报错**。这个设计是有意的：静默取一个会让结果文件里的口径与用户以为的不一致，而排行榜数据的可信度取决于口径唯一。

**误解六：以为 `validate_supported_workload` 里那个 `unsupported` 集合是主判据。** 在 `db is DB.Warm` 已经成立的分支里，`supports_case_label` 退化成 `label == CaseLabel.Performance`，那四个 case 的 label 是 `Load`/`Load`/`Streaming`/`Streaming`，全部已被覆盖。集合是冗余的、文档性的。读代码时若以为"把某个 case 从集合里删掉就能让 Warm 跑它"，会得到一个改了没反应的困惑。

**误解七：以为 `PositiveInt` 一定拒绝布尔值。** `insert_batch_size=True` 在 pydantic 宽松模式下会被当成 `1` 接受（`bool` 是 `int` 的子类）。而 `custom_case` 里的 `insert_rate` 反而被手写的 `isinstance(insert_rate, bool)` 排掉了。同一个"必须是正整数"的意图，在字段上靠类型、在裸字典里靠手写，强度不一样。

**误解八：以为 `k=None` 和 `k=100` 完全等价。** 最终取用时等价（都落到 `K_DEFAULT`），但**校验路径不等价**：`validate_case_k` 对 `None` 直接放行（第一句就 `and self.k is not None`），所以显式传 `k=None` 会跳过整条上界校验，而 `k=100` 会走一遍（虽然 100 几乎总能过）。要绕开上界校验，"写 `None`"是一条比"写个刚好合法的数"更彻底的路。

**误解九：以为 `stages` 是个共享的全局列表。** `ALL_TASK_STAGES` 确实是模块级列表，但 pydantic 在实例化时会为每个 `TaskConfig` 复制一份列表默认值，所以两个实例的 `stages` 是两个不同的对象。这与"Python 函数默认参数用可变对象"的经典坑相反，容易反过来想错（以为改 A 会污染 B）。

**误解十：以为 `Assembler.assemble` 只读不写。** 它会把数据集的 `metric_type` 赋给 `task.db_case_config.metric_type`（前提是非 `EmptyDBCaseConfig`、非 FTS）。这是这条链上唯一一处"校验之外的写"，会把用户原始输入覆盖掉。要读用户到底填了什么 `metric_type`，得在 `assemble` 之前读。

**误解十一：以为页面上看到的那句红字就是 pydantic 抛的。** 页面的 `runSettings` 在 `generate_tasks` 之前就把 `isAllValid` 定下来了，不合法时 `tasks` 是空列表，`TaskConfig` 根本不构造。所以页面上那句 `Streaming Insert Rate (250) must be divisible by Insert Batch Size (100).` 是 `validate_streaming_insert_rates` 自己拼的字符串，不是 `validate_streaming_insert_rate` 那条 pydantic 错误的转发。两者措辞不同（大小写与末尾句点），正好可以用作分辨依据。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `vectordb_bench/models.py` | `CaseConfig` | 六个字段 + `case` 属性（`payload_profile` 的唯一合并点） |
| `vectordb_bench/models.py` | `TaskConfig` | 七个字段 + 四个 `TaskConfig` 侧校验器的宿主 |
| `vectordb_bench/models.py` | `validate_k` | 唯一的 k 符号检查，`None` 放行 |
| `vectordb_bench/models.py` | `validate_case_k` | k 上界校验，仅 `CaseType.Performance`；会构造完整 `Case` |
| `vectordb_bench/models.py` | `validate_payload_profile` | 三个出口；相等放行、不等抛错、非性能用例拒绝 |
| `vectordb_bench/models.py` | `validate_supported_workload` | `DB.Warm` 分支；`unsupported` 集合与 `supports_case_label` 冗余 |
| `vectordb_bench/models.py` | `validate_streaming_insert_rate` | 唯一从 `custom_case` 取算术量的校验；三条件类型检查 + 两条整除规则 |
| `vectordb_bench/backend/dataset.py` | `max_search_k` | 上界的唯一来源；基类与老 `BaseDataset` 走 `None` 分支表示不设界 |
| `vectordb_bench/backend/dataset.py` | `resolve_search_files` | 第二次 k 拒绝（只对 LAION 与 Parquet 多模态生效）；LAION 按过滤率选真值档 |
| `vectordb_bench/backend/dataset.py` | `ground_truth_width` | Parquet/HDF5 数据集的实际真值宽度；`ParquetGroundTruth.from_file` 拿它当 `minimum_width` |
| `vectordb_bench/backend/dataset.py` | `LAION_INT_FILTER_SEARCH_WIDTHS` | 过滤率 → 已发布宽度的对照表 |
| `vectordb_bench/frontend/components/run_test/runSettings.py` | `validate_streaming_insert_rates` | 页面侧闸门：为假时 `run_test.py` 不会调 `generate_tasks`，`TaskConfig` 不构造 |
| `vectordb_bench/backend/task_runner.py` | `_pre_run` | `ground_truth_k` 三元表达式 + 四个运行期校验的入口 |
| `vectordb_bench/backend/task_runner.py` | `_validate_nq` | nq>1 需要 `supports_batch_search`，必须 import 后端类 |
| `vectordb_bench/backend/task_runner.py` | `_validate_vector_payload_profile` | 后端是否支持该 payload profile |
| `vectordb_bench/backend/task_runner.py` | `_validate_cloud_cold_latency_config` | 云冷延迟必须不清旧数据、不装载 |
| `vectordb_bench/backend/task_runner.py` | `_collection_properties` | k > 16384 时给 Milvus/Zilliz 加 `large_topk` 集合属性 |
| `vectordb_bench/backend/task_runner.py` | `MILVUS_DEFAULT_TOPK_LIMIT` | 16384，上面那个分支的门槛 |
| `vectordb_bench/backend/cases.py` | `CaseType` | 30 个成员；`case_cls` 按 `custom_case` 与否分两种构造 |
| `vectordb_bench/backend/cases.py` | `type2case` | 29 条映射（`Custom` 不在表里） |
| `vectordb_bench/backend/cases.py` | `PerformanceCase` | `validate_payload_profile` 的 `issubclass` 目标 |
| `vectordb_bench/backend/cases.py` | `CloudMultiTenantSearchCase` | `measure_recall` 默认 `False` 的那类用例 |
| `vectordb_bench/backend/cases.py` | `measure_recall` | 决定 `ground_truth_k` 取真 k 还是 100 |
| `vectordb_bench/backend/clients/__init__.py` | `supports_case_label` | `DB.Warm` 判据的唯一实现，UI 与 pydantic 共用 |
| `vectordb_bench/frontend/components/run_test/runSettings.py` | `validate_streaming_insert_rates` | 与 pydantic 那份同规则、不同强度的第二实现 |
| `vectordb_bench/frontend/components/run_test/runSettings.py` | `runSettings` | 渲染红字并把 `is_valid` 交回调用方 |

## 参考

- [VectorDBBench 源码仓库](https://github.com/zilliztech/VectorDBBench)：本页所有符号的出处，`vectordb_bench/models.py` 的 `CaseConfig` / `TaskConfig` 与 `backend/task_runner.py` 的 `_pre_run` 覆盖了整条校验链。
- [Pydantic v2 文档：Validators](https://docs.pydantic.dev/latest/concepts/validators/)：`field_validator` 与 `model_validator(mode="after")` 的执行顺序，是本文"`k` 为负与 `k` 超界不会同时报错"那条断言的依据。
- [Pydantic v2 文档：Conversion Table](https://docs.pydantic.dev/latest/concepts/conversion_table/)：宽松模式下 `bool` 转 `int` 的行为，是"`insert_batch_size=True` 被当成 1"这条边界的依据。
- [Pydantic v2 文档：Model config](https://docs.pydantic.dev/latest/api/config/)：`extra` 的默认值（`ignore`）与可变默认值的复制语义，对应本文关于 `stages` 与未知字段的两条说明。

## 与主核 / AI 的关系

主核的存储层也有一层"配置对象"（页大小、WAL 策略、索引参数），但那些配置之间几乎没有交叉校验——它们的合法性由各自的类型与取值范围保证，很少有"必须同时读两个对象才能判"的规则。对照这一页，四条可以平移的结论：

1. **把校验按"需要多少上下文"分层，而不是按"属于谁"分层。** 只要能在一个对象内部判完，就放在那个对象的字段校验器里；需要另一个对象的字段，就上移到持有两者的那一层；需要 import 外部实现或读磁盘的，就推到运行期第一次用到之前。这三层的边界比"这条规则语义上归谁"清楚得多，因为它可以用一句话检验：**判这条规则时，手上必须已经有哪几个对象？**
2. **同一个上界只能有一个来源。** 这里两个位置（pydantic 与 `_pre_run`）都落到 `max_search_k`，所以修上界只改一处。反面做法是在两处各写一个常量，然后靠注释说"记得同步"。
3. **裸字典当扩展点时，类型检查要写在比较之前。** `insert_rate` 那三个 `isinstance` 必须排在 `<` 与 `%` 之前，否则用户看到的是一句 `TypeError`。凡是"从字典里取出来的值参与算术"的地方，都要先把它收敛成预期类型，再谈业务规则。
4. **校验失败的落点决定用户的排查路径。** 构造期抛 = "这段配置不合法"；装配后抛 = "这个任务跑不起来"；跑起来之后才失败 = "这次测量作废"。让 agent 生成这类校验代码时，要它明确说出"这条规则在哪个阶段触发、失败时用户看到什么"，否则很容易把所有检查都堆进构造期，得到一堆在 UI 上根本触发不到、只在测试里出现的校验。
