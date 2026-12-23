---
project: lancedb
feature: python-index-config-types
title: Python 索引配置类型与原生校验
page_type: feature
schema_version: 2
refs:
  - path: python/python/lancedb/index.py
    symbols: [BTree, Bitmap, LabelList, Fm, NGram, ZoneMap, RTree, ScalarPlugin, FTS, HnswPq, HnswSq, HnswFlat, IvfFlat, IvfSq, IvfPq, IvfRq, IvfHnswPq, IvfHnswSq, IvfHnswFlat, IndexConfig, _params_json]
  - path: python/src/index.rs
    symbols: [class_name, CodeAnalyzerOptions, resolve_base_tokenizer, extract_index_params, ScalarPluginParams, FtsParams, RTreeParams, IvfHnswPqParams, IndexConfig, fmt_thousands, parse_index_details, from_lancedb, fts_build_controls_are_forwarded]
  - path: python/src/table.rs
    symbols: [create_index, create_index_async]
  - path: python/src/util.rs
    symbols: [parse_distance_type]
  - path: python/python/lancedb/table.py
    symbols: [KNOWN_METRICS, create_index, create_index_async, _is_legacy_create_index_call, _build_vector_config_from_legacy_params, list_indices]
  - path: python/python/tests/test_index.py
    symbols: [test_create_hnswpq_index, test_create_hnswpq_alias_index, test_scalar_plugin_rejects_invalid_config, test_scalar_plugin_errors_reach_the_caller, test_scalar_plugin_sync_table_and_job]
  - path: rust/lancedb/src/index.rs
    symbols: [IndexType, from_description]
---

# Python 索引配置类型与原生校验

## 先讲个场景

团队要在新表上给向量列建 IVF-PQ 索引。旧代码写的是 `table.create_index("cosine", vector_column_name="emb", num_partitions=16)`；同事推荐新写法 `table.create_index("emb", config=IvfPq(distance_type="cosine", num_partitions=16))`。两种写法在服务端看来应当是一回事——但 Python 这一侧究竟发生了什么？索引类型由谁决定、默认值在哪里补齐、哪些参数会在提交前被拒绝？

查看 `python/python/lancedb/index.py` 可以解开疑惑：它只是十几份 `@dataclass` 声明，没有 `__post_init__` 去调原生层；真正把类名映射到 Rust 枚举的是 `python/src/index.rs` 的 `extract_index_params`。因此调试索引创建失败，第一步就是看错误是 Python `TypeError`/`ValueError`，还是原生层映射后的 `PyValueError`。

理解这条通道的用处不只在修错。索引是长格式大表里唯一把"扫一遍再排"换成"先缩小范围再算"的东西：开发者写下的每一个参数，最后都变成 Lance 内核 builder 上的一次方法调用。参数名改错、类型不匹配、度量写错，都会在请求离开 Python 进程前走到一个明确的失败点；反过来，若写着 `config=IvfPq()` 却连类都没对上，那就是原生层在 `match` 末尾报出合法类型清单。

<figure class="wiki-viz" data-viz="lancedb-index-class-matrix" data-kind="matrix-grid" data-title="Python 索引类、配置名与底层索引类型的对应矩阵"></figure>

## 一句话职责

`lancedb.index` 用一组 dataclass 描述"用哪类索引、参数取何值"；`extract_index_params` 依据 Python 实例的类名和字段名，把它翻译成 `lancedb::index::Index` 的某个变体及其 builder；反方向上，`IndexConfig` 这个由 Rust 暴露的只读对象描述"列上当前已配置的索引"。前者是可写的意图，后者是只读的事实，两者名字相近但方向相反，不能混为一谈。

## 机制是什么

### 索引类只是参数描述，没有行为

`BTree`、`Bitmap`、`LabelList`、`Fm`、`NGram`、`ZoneMap` 这六个类装饰 `@dataclass` 后类体只有 `pass`，文档也写明 btree 暂无参数。它们存在只为让调用方写出"要哪种索引"而且凭类名匹配。`RTree` 多一个可选字段 `page_size: Optional[int] = None`。真正的构建逻辑全在 Rust 侧。

### 名称映射靠 `class_name` 的字符串 match

`extract_index_params(&Option<Bound<PyAny>>)` 是唯一入口：取 `source.__class__.__name__`（去掉模块前缀），用 `match` 比对字面量。"HnswPq" 映射到 `LanceDbIndex::IvfHnswPq`，而不是同名变体；Rust 枚举变体偏 `Ivf*` 前缀，Python 类去掉了这个前缀。传入 `None` 时直接返回 `LanceDbIndex::Auto`，即交给下层自动选型。

### 校验发生在三个不同位置

**Python 构造阶段**：`ScalarPlugin.__post_init__` 检查 `index_type` 是非空字符串（剥空白后不能为空），`params` 只能是 dict、JSON 字符串或 None；字符串会被 `json.loads` 解析，必须是 object，否则 `ValueError`，连 JSON 不合法也是 `ValueError`。**原生抽取阶段**：`extract::<...Params>()` 要求字段名和类型对得上——`distance_type` 需能转成 `String`、`m` 要能转 `u32`，字段缺失或类型不符就是 `TypeError`。**builder 阶段**：如 `parse_distance_type` 对 `"L2"`、`"cosine"` 等做小写匹配，不认识就 `PyValueError`；`builder.page_size(page_size)`、`builder.block_size(...)` 这类返回 `Result` 的调用由 `map_err` 转成 `PyValueError`。

### FTS 的校验最集中

`FTS` dataclass 有二十来个字段，但 Python 侧没有校验；`CodeAnalyzerOptions::resolve_base_tokenizer` 负责规则：`analyzer` 只有 `None`、`"text"`、`"code"` 合法；`"text"` 配合 `base_tokenizer="code"` 报错；`"code"` 只接受 `"simple"` 或 `"code"`（`"simple"` 会被提升为 `"code"`）；`split_identifiers`、`split_on_numerics`、`preserve_original`、`index_operators` 任一个为真却未启用代码分析器就报错。语言字段则交给 `FtsIndexBuilder::language(&params.language)`，失败统一改写为 "LanceDB does not support the requested language"。`derive(Default)` 的 `analyzer=None` 表示不覆写 Rust 侧默认的布尔项。

### `ScalarPlugin` 的二次校验

`ScalarPluginParams` 用 `#[pyo3(attribute("_params_json"))]` 读取一个属性而非字段：dict 会被 `json.dumps` 序列化成 JSON 字符串，字符串或 None 原样返回。Rust 侧一再用 `params_json` 时，对象是否合法会被再验一次——因为 Python dataclass 是可变的，测试 `test_scalar_plugin_errors_reach_the_caller` 就先把 `config.params` 改成 `"[1]"` 再调用创建，原生侧报 "must be a JSON object, got an array"。插件名由 `PluginIndexBuilder::new(params.index_type)` 解析，不认识的名字变成 `PyValueError`。

## 数据结构长什么样

### 一、意图侧：dataclass 字段

`IvfPq` 的字段为：`distance_type: Literal["l2", "cosine", "dot"] = "l2"`、`num_partitions: Optional[int] = None`、`num_sub_vectors: Optional[int] = None`、`num_bits: int = 8`、`max_iterations: int = 50`、`sample_rate: int = 256`、`target_partition_size: Optional[int] = None`、`accelerator: Optional[str] = None`。`HnswPq` 在此基础上加 `m: int = 20` 与 `ef_construction: int = 300`；`HnswSq`、`HnswFlat` 没有 `num_sub_vectors` 与 `num_bits`；`IvfRq` 的 `num_bits: Optional[int] = None`。`IvfFlat` 的 `distance_type` 注解已经包含 `"hamming"`；原生 `IvfFlatParams.distance_type` 经共享的 `parse_distance_type` 转成 `DistanceType`，该函数接受 `l2`、`cosine`、`dot`、`hamming` 四种。`IvfPq` 等类的注解只列前三种，但同样经过这个函数。`accelerator` 字段只被 `Table.create_index` 读取，决定是否分流 pylance，`extract_index_params` 不碰它。

这些默认值只是 dataclass 声明里的初值：Python 层不检查 `num_bits`、`block_size` 的合法取值，也不约束 `distance_type` 字符串本身，校验只在 PyO3 字段抽取与 Rust builder 调用时报错。

别名只是变量赋值：`IvfHnswPq = HnswPq`、`IvfHnswSq = HnswSq`、`IvfHnswFlat = HnswFlat`，因此类名仍是 `HnswPq` 等，`match` 照样命中。想区分"用了别名"的写法是不可能的：别名与原名是同一个对象，`isinstance`、`__name__` 都相同。

### 四、标量类与插件类

`BTree` 等六个空类没有可布局的字段，它们的类型信息全部由类名承载。`ScalarPlugin` 有两个字段：`index_type: str` 必填，`params: Optional[Union[Dict[str, Any], str]] = None`；构造后 `index_type` 保留调用方给的原始大小写与首尾空白（只会被检查剥空后非空），到 Rust 的 `PluginIndexBuilder::new` 才按插件注册表解析。`FTS` 的字段分成三组：基础开关（`lower_case`、`ascii_folding`、`with_position`、`prefix_only`）、分词细节（`base_tokenizer`、`language`、`ngram_min_length`、`ngram_max_length`、`max_token_length`、`custom_stop_words`）、以及代码分析器专属四项（`split_identifiers`、`split_on_numerics`、`preserve_original`、`index_operators`，默认均为 None 表示沿用代码分析器默认值）。构建控制字段 `memory_limit: Optional[int]`、`num_workers: Optional[int]` 在注释与文档里明说只作用于本地构建阶段，不随索引持久化；`block_size` 默认 128，文档只承诺 128 与 256 两档，越界时由原生 builder 拒绝。

### 五、维度值的推导规则写在文档里而非代码里

dataclass 本身把 `num_partitions`、`num_sub_vectors`、`target_partition_size` 的默认值都写成 None，实际默认值写在类文档字符串里：`HnswPq` 说 `num_partitions` 默认约为行数的平方根、`num_sub_vectors` 默认为向量维度除以 16、`num_bits` 默认 8、`max_iterations` 50、`sample_rate` 256、`m` 20、`ef_construction` 300、`target_partition_size` 默认 1048576；`IvfFlat` 的 `target_partition_size` 文档又写 8192。这些数字不在 Python 里计算，而是留白交给 Rust 层与 Lance 内核按数据规模决定。因此同一段 `IvfPq()` 代码在十万行与一千万行数据上，真正生效的分区数、子向量数可能不同；要把构建参数固定下来做对比，必须显式填写，不能依赖默认值。

### 六、错误信息里的类型清单

`extract_index_params` 末尾的 `not_supported` 分支返回的字符串列的是 Rust 枚举变体名：BTree、Bitmap、LabelList、Fm、NGram、ZoneMap、RTree、ScalarPlugin、FTS、IvfPq、IvfSq、IvfHnswPq、IvfHnswSq、IvfHnswFlat。这份清单与 Python 类名并不一致：Python 用户写的是 `IvfFlat`、`HnswPq`、`IvfRq`，清单里写的是 `IvfHnswPq` 或干脆缺了 `IvfFlat` 与 `IvfRq`。所以传错类型时错误信息提示的合法名不能照抄回 Python，仍要用 Python 侧的类名。这也是"名称映射分散在两个语言的文件里"所付出的代价。

### 二、Rust 参数抽取结构体

抽取结构体是 `#[derive(FromPyObject)]` 的普通结构体，没有 `#[pyclass]`，只在 `extract_index_params` 内部存活；它按字段名从 Python 对象拉属性并尝试转换。`IvfHnswPqParams` 的字段：`distance_type: String`、`num_partitions: Option<u32>`、`num_sub_vectors: Option<u32>`、`num_bits: u32`、`max_iterations: u32`、`sample_rate: u32`、`m: u32`、`ef_construction: u32`、`target_partition_size: Option<u32>`。`FtsParams` 的 `max_token_length`、`memory_limit`、`num_workers` 都是 `Option`，`ngram_min_length` 等为 `u32`，`document_granularity` 在这里是 `String`，再交给 `DocumentGranularity::try_from` 转换。`ScalarPluginParams { index_type: String, params_json: Option<String> }`，后者从 `_params_json` 属性读。`RTreeParams { page_size: Option<u32> }`。

### 三、事实侧：`IndexConfig`

Rust 暴露的 `#[pyclass(module = "lancedb._lancedb", get_all)] pub struct IndexConfig` 字段全部只读：`index_type: String`、`columns: Vec<String>`、`name: String`、`index_uuid: Option<String>`、`type_url: Option<String>`、`created_at: Option<DateTime<Utc>>`、`num_indexed_rows`、`num_unindexed_rows`、`size_bytes`、`num_segments`、`index_version`、`index_details: Option<Py<PyAny>>`。`from_lancedb` 转换 `lancedb::index::IndexConfig` 时，`IndexType::Custom(name)` 直接用插件显示名，其余变体 `format!("{index_type:?}")`，所以 Python 看到的 `index_type` 是 `"IvfPq"`、`"FTS"`、`"RTree"` 这样的大小写混合名，既不是提交时的类名，也不是 Rust 枚举的 `IVF_PQ` 显示串。`index_details` 原为 JSON 字符串，经 `parse_index_details` 尝试 `json.loads`，失败保留原字符串。为兼容旧同步 SDK，`__getitem__` 支持按键名或 `"index_name"` 取值，未识别键报 `KeyError`。

## 怎么实现的

### 1. 空参数类的默认构造

`match class_name(source)?` 命中 `"BTree"` 等六个类时返回 `LanceDbIndex::Xxx(XxxIndexBuilder::default())`，不读取任何属性。所以类名相同的任意 Python 对象都能通过，映射依据只有类名。

### 2. `Option` 判断代替"永远设置"

`IvfPq` 分支先设必填项：`distance_type` 经解析、`max_iterations`、`sample_rate`、`num_bits`；再对 `num_partitions`、`target_partition_size`、`num_sub_vectors` 各写一个 `if let Some(...)`。当 Python 值为 None，对应 builder 方法不调用，默认由 Rust 层在处理表数据时确定。

### 3. HNSW 各字段的翻译差异

HNSW 系列把 Python 的 `m` 传给 `num_edges`，`ef_construction` 传给同名方法。`HnswFlat` 分支还额外读 `num_partitions` 与 `target_partition_size`。`RTree` 先读 `RTreeParams`，再 `builder.page_size(page_size)` 并用 `map_err(|err| PyValueError::new_err(err.to_string()))` 上抛。

### 4. FTS 的逐项上送顺序

`FtsParams` 抽出后，先由 `CodeAnalyzerOptions` 组成结构体并调用 `resolve_base_tokenizer` 拿到 `base_tokenizer`，然后链式设置 `language`、`with_position`、`lower_case`、`max_token_length`、`ascii_folding`、下一代分词长度参数、`custom_stop_words`，再用 `DocumentGranularity::try_from` 设置文档粒度；`stem`、`remove_stop_words`、`memory_limit`（转成 `memory_limit_mb`）、`num_workers` 分别 `if let Some`；代码分析器四项由 `apply` 叠加；最后 `block_size` 返回 `Result` 并映射成 `PyValueError`。单元测试 `fts_build_controls_are_forwarded` 断言 `to_training_json()` 中确实带出 `memory_limit=2048` 与 `num_workers=7`。

### 5. 表绑定的两个入口

`PyTable.create_index` 与 `create_index_async` 流程相同：先 `extract_index_params(&index)?`，再解析 `wait_timeout` 成 `Duration`，随后 `create_index_with_timeout(&[column], index, timeout)`，依次挂 `exist_ok`、`replace`、`name`、`train`。区别只在执行：同步 `op.execute().await` 返回 None；异步 `op.execute_async().await` 把得到的 `lancedb::Job` 包成可提取结果。

### 6. `Table.create_index` 的旧式分支

`_is_legacy_create_index_call` 的顺序：`config is not None` 必为新式；任一旧关键字 `num_partitions`、`num_sub_vectors`、`accelerator`、`index_cache_size` 非 None 即旧式；`vector_column_name != "vector"` 即旧式；首参 `lower()` 属于 `KNOWN_METRICS = {"l2", "cosine", "dot", "hamming"}` 即旧式；否则新式。旧式发 `DeprecationWarning`，`column = vector_column_name`，由 `_build_vector_config_from_legacy_params` 按 `index_type` 造对象（`IVF_FLAT`、`IVF_SQ`、`IVF_PQ`、`IVF_RQ`、`IVF_HNSW_PQ`、`IVF_HNSW_SQ`、`IVF_HNSW_FLAT`，其余 `ValueError`）。新式下 `column = metric`——形参名还叫 `metric`，含义已是列名。

### 7. 加速器双入口分流

旧式下 `accelerator is not None` 时直接调用 `_create_accelerated_index` 并 `checkout_latest()` 返回。新式下若 `config` 有 `accelerator` 属性且非 None，同样走 pylance：按类名查 `index_type_map` 得到大写索引名（查不到落回 `"IVF_PQ"`），把 `num_bits`、`distance_type`、`num_partitions`、`num_sub_vectors`、`m`、`ef_construction`、`target_partition_size` 等用 `getattr` 读出后调用。不在这条分支上的，统一 `LOOP.run(self._table.create_index(...))`。`create_index_async` 同步包装则返回 `Job(LOOP.run(self._table.create_index_async(...)))`。

### 8. `IndexType` 的反向解析

`rust/lancedb/src/index.rs` 的 `IndexType` 用 `serde(alias = ...)` 接受各类拼写，`Display` 输出 `IVF_PQ` 之类的大写串。读回描述时 `from_description` 先用 `parse` 解析 `description.index_type()`，失败再查 `get_plugin()` 是否给出注册插件名，得到 `Custom(name)`；仍然未知则 `Unknown`。Python 的 `IndexConfig` 是这条链路的展示端。测试 `test_create_hnswpq_alias_index` 断言回读的 `index_type` 落在 `{"HnswPq", "IvfHnswPq"}`，说明两种写法兼容。

### 9. 回读对象的兼容层

`fmt_thousands` 在 `__repr__` 里把大数字显示成 `24_500_213`，因为下划线组成的整数字面量可以原样粘贴回 Python。`parse_index_details` 里 `py.import("json")` 调用失败则原串保留，确保旧服务器不返回结构化详情时对象仍可构造。

## 一次操作里数据怎么变

`downstream`。以 `IvfPq` 为例：第一步在 Python 里构造实例，对象只带字段与默认值——`distance_type="cosine"`、`num_partitions=16`，其余字段保持声明的初值；这一步不触碰原生层。第二步 `Table.create_index` 调用 `_is_legacy_create_index_call`，因 `config` 非空立即判新式，跳过旧式改写。第三步因实例不含有效 `accelerator`，走 `LOOP.run(self._table.create_index(column, replace=..., exist_ok=..., config=config, wait_timeout=..., name=..., train=...))`。第四步进入 `PyTable.create_index`：`extract_index_params(&index)` 取 `class_name` 得到 `"IvfPq"`，`extract::<IvfPqParams>()` 把字段复制成 Rust 值；builder 依次接收解析后的度量、可选的 `num_partitions` 等，最终装进 `LanceDbIndex::IvfPq(builder)`。第五步 `create_index_with_timeout(&["emb"], index, timeout)` 挂上 `exist_ok`、`replace`、`name`、`train`，`execute().await` 把这一构建操作再交给下层；任何失败经 `infer_error()` 转成 Python 异常。Python 对象始终没有被改写，变化的只是复制出来的 Rust 值。

换一种入口会更直观。旧式 `table.create_index("cosine", vector_column_name="emb", num_partitions=16)` 时，第一步是判定分支：`config` 为 None 继续，`num_partitions` 非 None 立即判旧式。第二步发 `DeprecationWarning`，`column` 取 `vector_column_name` 即 `"emb"`，首参 `"cosine"` 作为度量。第三步 `_build_vector_config_from_legacy_params` 按默认 `index_type="IVF_PQ"` 构造 `IvfPq(distance_type="cosine", num_partitions=16, ...)`，其余字段用默认参数补齐。从第四步起与上面的新式路径完全相同：同一个 dataclass、同一个 `extract_index_params`、同一个原生 `create_index`。若 `accelerator="cuda"`，则不进原生表而转 pylance 分支，返回前 `checkout_latest()` 刷新句柄。

再看向量之外的路径。标量索引只能走新式：`table.create_index("tags", config=BTree())` 判新式为真，`column="tags"`，原生 `match` 命中 `"BTree"` 返回 `LanceDbIndex::BTree(BTreeIndexBuilder::default())`。`FTS` 则要经过二十多个字段的逐一读取和 `resolve_base_tokenizer` 的规则检查；若 `analyzer="code"` 而 `base_tokenizer="jieba/default"`，组合检查直接抛 `PyValueError`，请求根本不会到达 builder。`ScalarPlugin("bloomfilter", {"probability": 0.01})` 的 `params` 在 Python 被 `json.dumps` 成字符串，Rust 抽取后由 `PluginIndexBuilder::new` 解析插件名、`params_json` 再验 JSON 形态。

最后看一次回读。索引建完后调用 `table.list_indices()`，下层返回的每个 `lancedb::index::IndexConfig` 经 `from_lancedb` 转成 Python 对象：`index_type` 从 Rust 枚举变体渲染成字符串，`columns` 目前总是单元素列表，`index_details` 若是 JSON 串就解析成字典。同一列上可能有多个索引，每个对象自带 `name`、`index_uuid`、`num_segments` 等字段。这份列表是调用时刻的快照，重新建索引或替换索引后要再次调用才能看到变化；它与传入 `create_index` 的 dataclass 在字段集合上也不重合：前者描述存下来是什么样，后者描述希望建成什么样。例如 `index_uuid`、`type_url`、`created_at` 只有回读对象才有，只能在建成之后由下层填写。

<figure class="wiki-viz" data-viz="lancedb-index-legacy-branch" data-kind="flow-chart" data-title="旧式关键字参数与新式索引对象两条调用路径的分叉"></figure>

## 关键取舍

**按类名而非 isinstance 映射**：Rust 侧看不到 Python 的类继承关系，只读 `__name__`；好处是任意同名对象都能被接受，代价是改名或子类化会静默失配成 "Invalid index type"。**校验下沉到原生层**：Python dataclass 只能靠类型注解提示，真正的类型与范围检查在 PyO3 抽取和 builder 阶段，所以错误信息来自 Rust。**旧 API 仅做改写**：旧式关键字最终一律被转换成新式 dataclass 再走同一条原生路径，没有第二套语义，只是多了拆字段的步骤。`IndexConfig` 只暴露字段、`__getitem__` 与 `__repr__`。另外 `IndexConfig` 这个名字在 Python 和 Rust 里各有一个：`index.py` 从 `_lancedb` 导入的只是回读对象，提交配置用的是独立的 dataclass。

## 边界与常见误解

- **"`distance_type` 四种度量对所有索引都生效"不准确**：Python 注解把 `IvfFlat` 写成四选一，把 `IvfPq`、`IvfSq`、`IvfRq` 与 `Hnsw*` 写成三选一，但原生层统一用 `parse_distance_type` 接受四者；哪类索引真能用 hamming 由下层 builder 决定，Python 与抽取层都不按类型区分拒绝。
- **"默认值都在 Python 补齐"不对**：Python 只补非 Option 字段的默认值，`num_partitions`、`num_sub_vectors`、`target_partition_size` 为 None 时不设置，由 Rust 侧按数据量推导；`FTS` 的 `stem`、`remove_stop_words` 为 None 也不覆写，保留 Rust 默认。
- **"`config` 类型提示就是校验"**：`IndexConfigType` 只是 `Union` 注解，运行时不会检查；传入不认识的类名最终在 `extract_index_params` 的 `not_supported` 分支报 `PyValueError`。
- **"改了 Python 配置对象就等于改了已建好的索引"**：配置对象只是一次创建请求的凭据，原生层抽取后会构造新的 Rust builder；建好之后 Python 再改原 dataclass 不影响列上索引。列表查询返回的 `IndexConfig` 也是独立复制。
- **"`ScalarPlugin` 构造通过就万事大吉"**：构造阶段只保证字段形态，插件是否注册、参数能否被插件接受、列类型是否受支持，都要等原生 builder 运行时才知道；而 dataclass 可被随意赋值，原生侧必须再验一次。
- **"`HnswPq` 与 `IvfHnswPq` 是两个索引类型"**：Python 侧二者是同一个类对象，Rust 侧都落在 `IvfHnswPq` 变体，列表回读也只认一个名字。
- **"返回的 `IndexConfig` 和传入的类名一致"**：回读时 `index_type` 取自 `format!("{index_type:?}")`，是 `IvfPq` 这类 Rust 变体名，与提交时的类名 `IvfPq` 恰好同形，但契约上它是枚举的 Debug 输出而非类的字符串；`test_scalar_plugin_sync_table_and_job` 也显示回读类型是 `ZoneMap`、`BloomFilter` 这样的 Debug 名，而插件名则原样取显示名。

<figure class="wiki-viz" data-viz="lancedb-index-config-layout" data-kind="struct-layout" data-title="Python 索引配置对象里参数字段的布局"></figure>

## 源码落点

- [index.py(https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/index.py)：`BTree` 至 `FTS` 各类 dataclass、`ScalarPlugin.__post_init__` 与 `_params_json`、`IvfFlat` 至 `IvfRq`、别名 `IvfHnswPq`。
- [table.py(https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/table.py)：`KNOWN_METRICS`、`_is_legacy_create_index_call`、`_build_vector_config_from_legacy_params`、`create_index`。
- [index.rs(https://github.com/lancedb/lancedb/blob/main/python/src/index.rs)：`extract_index_params` 全部分支、`CodeAnalyzerOptions`、各类 `*Params`、`IndexConfig`（返回对象）与 `from_lancedb`。
- [table.rs(https://github.com/lancedb/lancedb/blob/main/python/src/table.rs)：`create_index` 与 `create_index_async`。
- [util.rs(https://github.com/lancedb/lancedb/blob/main/python/src/util.rs)：`parse_distance_type`。
- [index.rs（Rust 核心）(https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index.rs)：`IndexType` 枚举与 `from_description`。

## 参考

- [LanceDB 标量索引文档](https://lancedb.com/docs/indexing/scalar-index/)：BTree、Bitmap、FTS、R-tree 等类型的适用场景；具体参数默认值以仓内 dataclass 为准。
- [LanceDB 向量索引文档](https://lancedb.com/docs/indexing/ivfpq/)：IVF-PQ 等向量索引的参数背景；原生校验行为以 `python/src/index.rs` 为准。

## 与主核 / AI 的关系

索引配置是检索质量与成本的第一层旋钮：`IvfPq` 的 `num_sub_vectors`、`num_bits` 决定召回与压缩比，`FTS` 的 `block_size`、分析器决定词法召回，向量 + 文本索引正是混合检索与 RAG 的底座。Python 客户端只负责把开发者意图准确翻译并尽早报错，索引如何写盘、如何在扫描时选用，属于 Rust 核心与 Lance 内核的职责，不在本页范围内。
