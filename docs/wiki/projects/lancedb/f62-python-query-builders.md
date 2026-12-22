---
project: lancedb
feature: python-query-builders
title: Python 查询构建器家族与查询对象
page_type: feature
schema_version: 2
refs:
  - path: python/python/lancedb/query.py
    symbols: [LanceQueryBuilder, LanceVectorQueryBuilder, LanceFtsQueryBuilder, LanceEmptyQueryBuilder, LanceHybridQueryBuilder, LanceTakeQueryBuilder, Query, AsyncQueryBase, AsyncStandardQuery, AsyncQuery, AsyncFTSQuery, AsyncVectorQuery, AsyncHybridQuery, AsyncTakeQuery, to_query_object, to_batches, to_polars, to_pydantic, where, limit, select, nearest_to, nearest_to_text]
  - path: python/python/lancedb/table.py
    symbols: [AsyncTable, LanceTable, query, vector_search, take_offsets, take_row_ids, _sync_query_to_async, _execute_query, _execute_arrow]
  - path: python/src/query.rs
    symbols: [PyQueryRequest, PySelect, PyQueryFilter, Query, nearest_to, nearest_to_text, select, select_expr, select_columns, where, where_expr, to_query_request, execute, execute_sync, execute_to_reader]
  - path: python/python/tests/test_query.py
    symbols: [test_query_serialization_async, test_query_serialization_async_search_options, test_query_serialization_async_fast_search_execution]
---

# Python 查询构建器家族与查询对象

## 先讲个场景

开发者先写一段查询，查看它的 `limit`、过滤条件与返回字段；接着把它存下来，或在下一次任务里取同一批行。常见写法是 `q = table.query().where("region = 'east'").select(["id", "title"]).limit(8)`，最后一次调用后得到查询构建器。若只想描述这次操作，可以接 `.to_query_object()`；若要实际读取，可以接 `.to_arrow()`、`.to_pandas()`、`.to_polars()` 或 `.to_pydantic(...)`。

这些方法看起来都是链的一部分，实则分属两类。前面的方法构造条件、选择检索路线，后面的方法消耗输入并交回结果。描述对象可单独观察，但把它交给另一张表或另一个进程时，带上该表的字段名、向量空间或索引前提；序列化不等于跨表即可执行。

还要记住，链的每次调用并非都添一个新条件：部分设置会替换旧值，过滤条件则会与已有条件合取。开发时先看一次查询描述，再决定结果用什么格式，比只看最后返回值更能发现参数是否真的生效。下面的构建器图用条目表示设置来源；它并不是承诺每次调用都创建新副本。

<figure class="wiki-viz" data-viz="lancedb-query-build-layers" data-kind="arch-layers" data-title="从链式配置到查询描述与执行的三层分工"></figure>

## 一句话职责

Python 查询层把“扫哪些行、返回哪些列、如何排名”的形状收进构建器。`AsyncQueryBase` 及其具体类型承接通用执行、选列和结果格式；普通查询的 `nearest_to`、`nearest_to_text` 再分派到向量、全文或混合类型。`Query` 是 Pydantic 查询描述，`to_query_object` 把当前设置读成可打印、序列化的字段。真正的排序、过滤、索引选择和 ANN 计算由绑定交给 Rust；Python 适配器负责把请求交付给原生层，再做结果转换或排序后处理。

## 机制是什么

### 一条链先维护设置，输出格式是另一层选择

基础 `AsyncStandardQuery.limit` 直接对原生构建器调用 `limit` 并返回 `self`；`where` 在 SQL 字符串和 `Expr` 间分支，再把结果交回同一对象。`with_row_address`、`with_fragments`、`fragment_ids` 却可以只先记在 Python 属性，供之后生成请求或检查支持范围。因此构建器并非一个与原生无关的数据桶，也不是每按一个就会独立执行一次任务。

`to_pandas` 的调用顺序能说明“适配”不只是列名映射。远端、blob 投影或 `flatten` 可能走到不同导出路径；普通 `to_polars` 和异步的 `to_pandas` 多数通过 Arrow 结果再转换。`to_pydantic` 也不是另一个检索算法：先拿行数据再交给 `_rows_to_models(model, ...)`。直接循环 `to_list()` 得到字典，模型验证需要额外工作；输出选择不改变数据库实际采用的 ANN probe 数。

### 查询类型既定义家族，也定义能做的转换

没有显式输入的扫描可用 `AsyncQuery`；向量查询用 `AsyncVectorQuery`；FTS 用 `AsyncFTSQuery`；混合查询用 `AsyncHybridQuery`；按指定存储偏移或行标识取回用 `AsyncTakeQuery`。继承图有多个共享基类，不能靠实例化某个类来猜它已经拥有一切方法。例如异步普通查询的 `nearest_to` 返回向量查询，而 `rerank` 的返回值未必是原类型的同一指针。

同步家族是另一套入口。`Table.search` 用工厂选择 `LanceEmptyQueryBuilder`、`LanceVectorQueryBuilder`、`LanceFtsQueryBuilder` 或 `LanceHybridQueryBuilder`，参数为 `None` 或空搜索时并非都走 `LanceEmptyQueryBuilder`，先看具体工厂分支。`BaseQueryBuilder` 包着异步基类适配同步调用，`LanceTakeQueryBuilder` 是其中的取回类；`LanceQueryBuilder` 的字符串和多维向量支持也不完全相同。下文专讲“构建器能设什么”，不把两个版本的构造函数强行画成一一对应。

### 能从查询形状预知哪些限制

`AsyncStandardQuery.order_by` 的文档列出各类输入，空列表或 `None` 清除旧规则；多重并列条件不是按一个字符串列表拆开。`where` 重复调用以逻辑 AND 合成，而非后一个覆盖前一个。`postfilter` 让过滤在召回之后，更容易少于请求上限；它与普通扫描 `where` 的方向不同。`fast_search` 会主动忽略未索引数据，优化检索时间，但不是加速任意全表扫描的开关。

同步向量构建器的 `to_query_object` 有单独实现：它读取 `_query` 并转成浮点列表，还专门把某类内部 `_force_local_namespace` 标记带出。异步基类先由原生 `to_query_request()` 取得 `PyQueryRequest`，`Query.from_inner` 再赋值，同时补入 Python 层所记的字段约束。因此，同一协议名背后确实存在不同转换路径，查询对象的一致性需要测试和字段映射，而不是把它理解为构造器的镜像类。

## 数据结构长什么样

### 构建器既有 Python 与原生，又有逐例的差异

`BaseQueryBuilder._inner` 是 `AsyncQueryBase`，`AsyncQueryBase._inner` 是原生查询绑定，`AsyncQueryBase._table` 还可保存对应的异步表。原生 `query.rs` 的 Rust `Query` 持 `inner: LanceDbQuery`；普通、FTS、Hybrid 的绑定对象各有 `to_query_request`。一些方法立即改变原生查询；另一些属性只记在 Python，转换时补上。它们共同组成一次待执行配置，不持有已经取完的结果。

例如 `AsyncQueryBase.with_row_id` 除了置 `_with_row_id`，也调用原生 `_inner.with_row_id()`；`with_row_address` 和 fragment 选择只写 Python 侧，`AsyncQuery.with_row_address` 在可用原生表上才进一步给请求补标记。因此，只检查原生查询对象或只检查 Python 属性都不足以解释每次调用的全部效果。同步的 `LanceQueryBuilder.__init__` 则分列 `_limit`、`_offset`、`_columns`、`_where`、`_postfilter`、`_use_rte` 等普通字段，具体子类再加同类件或私有设置。底层对象意味着哪些是键，上层决定何时把它们写入键。

### `Query` 是带类型约束的字段说明

`Query` 继承 `pydantic.BaseModel`。其 Pydantic 字段包含 `limit`、`offset`、`filter`、`postfilter`、`columns`、`vector`、`vector_column`、`distance_type`、`nprobes`、`minimum_nprobes`、`maximum_nprobes`、`search_effort`、`lower_bound`、`upper_bound`、`ef`、`approx_mode`、`refine_factor`、`bypass_vector_index`、`full_text_query`、`fast_search`、`with_row_id`、`with_row_address`、`fragments`、`fragment_ids`、`take_offsets`、`take_row_ids`、`preserve_order`、`use_rte`、`order_by`、`ordered` 和 `scan_in_order` 等。普通扫描与向量查询共用描述未必表示每个字段都对所有路线有效：某些字段是 `None`，另一些是显式 `False`，语义差别很重要。

`vector` 通过 `ensure_vector_query` 约束处理输入；源注释指出同步路径倾向浮点 Python 值，异步原生转换可能保留 Arrow 数组，`from_inner` 再建立 `Query`。`filter` 接受字符串或 `Expr`，但通过 `PyQueryFilter` 看见三态：SQL 字符串、DataFusion 表达式或 Substrait。`PySelect` 的 `All`、`Columns`、`Dynamic`、`Expr` 也非一个扁平列表：绑定把表达式转成 SQL 对供 Python 查看。这些转换是解释“描述可序列化”时要留住的限定，不是所有前端输入都会原样保存。

### 请求结构是多实例家族共用的约定

`PyQueryRequest` 列出 `select`、`filter`、向量与 FTS 参数、`order_by`、`ordered_results`、`scan_in_order` 和取回信息等字段。`From<AnyQuery> for PyQueryRequest` 对普通查询与向量查询分别建立分支：例如向量查询把 `use_index` 转为 `bypass_vector_index: Some(!use_index)`，把 `prefilter` 转为相反方向的 `postfilter`；普通查询的 `prefilter` 也映射过去。这里的否定变换能检查两个名字为何看似相反，却不能当每条后端路径的同义证明。

`Query`、`AsyncQueryBase`、原生 `Query` 都有同名或类似属性，但各自属于不同对象。同名 `limit` 受不同层维护，PyO3 包装不是描述记录的复制品。上下文还包含原生数据结构与表的绑定，但并非所有可观察字段都能由其序列化。对“可复用”的正确含义是一次 `to_query_object` 的快照、一个描述在不同位置重建构建器，以及原构建器可能继续被修改，三件事不要混淆。

## 怎么实现的

### 一、表入口先统一入口，再按输入收窄类型

同步 `Table.search` 与异步 `AsyncTable.search` 调 `LanceQueryBuilder.create`。工厂先校验 `operator` 只可用于字符串 FTS；依据 `query_type` 与输入类型决定路线。`"hybrid"` 在有显式种类时先处理，空查询实际先落向空类而不是文字检索。`"auto"` 对已知数值向量类型直接向量化，否则看表上目标列的嵌入配置：有嵌入函数时算向量，无配置才走 FTS。因而即使同样字符串，列有没有 embedding 配置就足以改变路线。

表入口的二等写法并不冒充全新能力。`AsyncTable.vector_search` 就是 `self.query().nearest_to(query_vector)`；同步使用同名便利方法再从 `query()` 衍生。`AsyncTable.query()` 取得原生普通查询并包装，`AsyncTable.take_offsets` / `take_row_ids` 则从表入口直接做 matching take。查询族图说明主要路线，不能单靠入口名称断言执行方式。

### 二、不同路线共享选择与编译，不共享每个方法

普通异步查询极简洁：`AsyncStandardQuery.select` 检查字符串列表、SQL 字典、`Expr` 字典或混合类型，再下发给不同原生选择器。原生 `select` 用列表对构造 `Select::dynamic`，`select_columns` 用规范列表，`select_expr` 保存表达式对。`where` 能根据输入选择 `where` 或 `where_expr`。因此“只选几列”不是只在结果显示阶段删掉多余键；选择详情进入执行描述，后端可以据此读写所需列。

向量族有更多检索参数，如 `nprobes`、检查探针上下限、`distance_range`、`approx_mode` 和 `bypass_vector_index`。异步 `AsyncVectorQuery` 建立在原生向量查询的手柄上，`nearest_to` 在已有普通请求上收窄路径；这使 `where` 或 `select` 等通用设置在转类时能够保留。`AsyncVectorQueryBase` 给向量、混合类提供共有行为，`_AsyncRankedResultOrder` 管排序设置；中途有多个父类，实际权限与最终实例类型要看实现。

同步向量类还区分结果导出。采用非 lazy 的 blob 模式，`LanceVectorQueryBuilder.to_arrow` 先按 lazy 取出完整结果再对重排后结果做 blob 转换，避免把重排执行两遍；`to_batches` 若确有重排器，也先读完整候选表做一次 Python 重排，再转回 Arrow 批次读取器。这不是 Python 在做 ANN 搜索，而是委托原生取候选后的前端后处理。同样叫 `to_batches`，输出可能是逐段取回，也可能需要先完成重排，没有恒定逐批延迟。

### 三、FTS 的 DSL 与字符串路径在构造时分开

字符串全文查询在绑定侧解释成结构化查询。`query.rs` 的 `nearest_to_text` 接收字典后看引号是否是文本的成对首尾：普通样式成为 `MatchQuery`，带短语标记的则成为 `PhraseQuery`。多列和短语同时出现返回 `ValueError`；显式运算符先解析，默认 OR。它再构造 `FullTextSearchQuery`、添加列与校验后的 WAND 因子。结构化 `FullTextQuery` 则作为绑定值传入，不再被简单当作字符串重新分词。这与 FTS 页面里的 DSL 对象不同：本页只追踪 Python 参数如何成为请求。

不是每个 FTS 操作走同一个适配路径。同步 `LanceFtsQueryBuilder.to_batches` 明确抛 `NotImplementedError`，同类的 `to_arrow` 则执行并可触发 `rerank_fts`。异步基类提供批次输出；`AsyncTakeQuery` 另按其类方法继承输出，并 `use_rte(False)` 作基础表取回的退路。文档字符串偶尔沿用旧 builder 叫法，实例类型和可运行分支才是证据。

### 四、混合类型由明确转换而非只换个参数生成

异步 `nearest_to_text` 从普通查询创建 `AsyncFTSQuery`；它有 `rerank`、`count_rows` 和 `nearest_to`。最后一个方法把 FTS 输入与新向量交成 `AsyncHybridQuery`；从向量一侧的 `nearest_to_text` 也交同一混合类。因此“基于向量加文字”不必对同一个普通对象设置一个 flag。混合族借通用 select/where/limit 等，同时有自己的 `rerank` 与 `normalize` 属性，`wand_factor` 只接受文档所给的受支持输入，非既有支持值会被校验拒绝。

同一个 `to_arrow` 在 `AsyncHybridQuery` 中不是单独调用原生混合运算符。`_create_child_queries` 从原生查询生成两个子查询；`_run_hybrid` 对子查询执行，再在 Python 调 `_combine_hybrid_results`。当存在分页与 RRF 时，代码确定每路候选窗口，两个子查询改取同一有效窗并取消各路的 offset，之后才在合并结果上切页。若总结果为空还会统一空表 schema、加入空分数列，避免重排假设有行时报错。它是原生双路与 Python 合并协作的边界，后面不展开重排数学。

### 五、原生执行与 Python 终端的策略不同

原生 `Query.execute` 异步返回记录批次读取器，`execute_sync` 是每个 `__next__` 在调用线程驱动具体批的开端；`execute_to_reader` 则预先大量收齐，给 PyArrow 构建整表。源码注释分别指出前者的批量拉取、后者的 eager 收集，不能统称“Arrow 读取器都一样”。`AsyncQueryBase._execute_eager` 调用 `execute_to_reader` 并汇总为表，`to_arrow` 大多据此，而 `to_batches` 更关注可逐批消费的流。

同步基类 `BaseQueryBuilder.to_batches` 把异步 reader 的 `__anext__` 套进逐批 `LOOP.run`，并返回 Arrow 同步读取器；但是同步普通本地查询有专门的 `_execute_batches_sync` / `_execute_pull_query` 路线，只是不把所有零碎阶段送进后台循环。异步标准查询的 `_execute_batches` 则调用原生 `execute`，再包装成 `AsyncRecordBatchReader`。仓库测试还验证了显式 blob/lazy 状态与 reader 的不同入口。这提示本页只能对列出的具体方法描述等待与缓冲，不能给整个构建器家族贴“预先完全物化”或“绝不等 native”的标签。

### 六、查询对象转换有多条通道，序列化是描述而非执行令牌

同步构建器给自己的 `to_query_object` 处理 `_query`、过滤、null、列等；原生普通绑定从内部对象克隆调整并提取 `PyQueryRequest`。两端不是相同函数：同步向量转换把数值查询转为本序列化友好的类型，异步 `from_inner` 从请求回填 Pydantic 字段和值类型转换器，重填 `FullTextSearchQuery`。另外，测试验证的 `fast_search=True` 在对象里保持 True、未设置时可为 None；`postfilter` 对向量默认是 False，是对原生 prefilter 的反映。文档和测试探查的是具体字段，不保证用默认值填满一份“通用常量表”。

`AsyncTable._sync_query_to_async` 接受 `Query`，先处理取回模式，区分 offsets 与 row_ids，限制 `preserve_order` 不可和某些列序设置同时使用。普通路径再逐项应用 limit、offset、filter、输出列、排序等；需要向量时先重建最近邻再附距离范围、探针、努力度等；有全文查询则转成 FTS，混合本来就是二者提供。最后按条件补 row address 和有序或无序选择。这个过程与从线上请求解析不一定相同，说明“可转换”受字段约束与后端前提约束。若数据是用户提供的 JSON，应走相应校验和沙箱，不把任意库里反序列化结果当可信指令。

### 七、结果形态由终端协商，而描述不偷偷替表选版本

`to_polars` 走的是 Arrow 转换路径，异步调用同期收齐后给 Polars DataFrame；它不是 `LanceTable.to_polars` 那种 LazyFrame。`to_pydantic` 以 Arrow 行字典重建指定模型，严格与否取决于模型及其转换逻辑，不能因为用 Pydantic 查询对象就把两个步骤混了。`to_pandas(flatten=..., **kwargs)` 的嵌套展开、Pandas 转换器和 blob 策略也属于终端，不能独自承诺与原数据逐列完全同形，特别是某些查询会附带距离、分数或自动行标识。

同样的 `AsyncQuery` 保留同一个内部 builder 和表的关联。每次 `await q.to_arrow(...)` 是执行当前设置；查询描述未固定表版本，因此 `add` 后另一次正常执行可能见到新增行。如果同时持有固定版本的 `AsyncTable`，看见多少是那个表句柄的原生规则。重复执行只是一个副本的快照，不等于重复写入；若终端的 blob 适配需要隐藏 row id，部分代码会创建临时单独查询而不是把隐式标记留给接下一位调用者。若要严格同一原子快照，用表钉版或相应的显式结果/过滤机制，不能只依赖查询对象复用。

### 八、复用只保证设置可再看，不保证每个入口性质相同

`to_query_object()` 在原生查询已调整的情况下多半只是读描述；`output_schema()` 的文档也注明不执行查询，返回输出 schema。它们的性质与输出转换不同。`AsyncQueryBase.select` 的校验失败会阻止这次写入，若参数已传给原生，改变也会作用在现有对象上。若需要在共享对象上试验条件，先构造独立链，或显式复制 Pydantic 快照后按快照重建，不能假定所有 `to_query_object` 都是深复制，也不能靠一次失败回滚先前调用令链逐渐累积的修改。`where` 的 AND 合成与部分 `select` 的覆盖、排序 `None` 清除，都是要按方法读的规则。

<figure class="wiki-viz" data-viz="lancedb-query-builder-matrix" data-kind="matrix-grid" data-title="查询家族、主要设定与执行终端对照"></figure>

## 一次操作里数据怎么变

取一张有普通列 `id` 与向量列 `v` 的表。先打开已经存在的表，`q = table.query().where("id > 0").select(["id", "v"]).limit(3)`，普通 `AsyncQuery` 的手柄带着原生描述，数据存储不变。调用一次 `.nearest_to([1.0, 0.0])` 后，包装类型收窄为向量查询，已有条件仍可下发。调用 `q.to_query_object()` 得到字段描述，数据未因此多读一次。再构造 `desc = q.to_query_object()` 并调用 `await q.nprobes(16)`：前面的变量 `desc` 不会自动更新其记录的探针数。若保留变量绑定到 wrapper，原对象是否变化则看方法是否返回并更新同一对象，不能由同一个观察描述推断。

执行 `await q.to_arrow()`，绑定把当前字段变成原生查询，表的执行路由决定扫描或召回，返回 Arrow 表。普通扫描读取满足条件的行与列；向量查询增加检索后可用结果与相应分数、距离内容。此时没有修改存储，调用 `.to_pandas()` 并不等价于执行两次。`to_polars` 也可以走 `pl.from_arrow`，`to_pydantic` 则再逐行构造模型对象。原始 Arrow 表本身和之后转换的数据结构共享数据与否是转换层的事，不能由同一构建器推断。

随后写操作向同一普通表添加一条满足条件的新行。再次对旧 `q` 调用 `await q.to_arrow()`，构造器没有因上次取完结果而失效，就可再执行；没有钉版的表按它的一致性和更新规则可能读到新行。第二次得到的表如果多一条满足条件的记录，这说明两次执行所见指针可能不同，不表示第一次取得的 Arrow 表被原地修改。直接 `to_list()` 也由当前执行结果导出字典，适用于对应路线的列与 blob 模式；混合或检索路线会带有相应分数、距离等额外输出列。若要分析固定输入，另行固定表版本；写后的读取不应沿用前一次尚未确认的结果集。

同一个例子还可以换一个导出目标：把第二次的 Arrow 结果交给兼容数据类型的模型记录，旧的字典列表仍保留其值，新模型记录不篡改旧列表。若改为在同一 `q` 上追加更严格的过滤条件，再运行得到的行集可能少一些；这是配置改变或两轮写读共同产生的新结果，不表示更早的表版本被删改。先比较 description 再比较结果，调用者便能区分框架把更新带到查询中，还是业务自己改变了选择条件。

<figure class="wiki-viz" data-viz="lancedb-query-selector-steps" data-kind="step-machine" data-title="链式设置的项目推进与快照边界"></figure>

## 关键取舍

- **通用执行交给共享基类，各路线独有参数留在子类。** 代码不会为一个混合查询复制十遍 `to_list` 逻辑；但收窄类型之后，过滤、score 语义、混合返回与取回顺序依然不同，能在基类调用不代表做法适合所有路线。
- **Python 描述利于检查、传递和重建，但不能脱离数据模型。** 表达式要收回 SQL 或分发成结构化查询，不同后端支持的字段不完全相同，未绑定表的描述还可能缺列类型、索引和无序等前提。
- **流式、批量物化与重排是按场景选择的边界。** `to_batches` 往往留出逐段消费的余地；`to_arrow` 和某些 Pandas/Polars 路径会汇总；向量或 FTS 上要求 Python 重排时也可能先收齐。不能把“提供 to_polars”承诺为全流程惰性计算。

## 边界与常见误解

- **构建器、`Query`、核心执行结果不是三个独立引擎。** Python 的描述构建器有些立即写原生结构，有些只设本地字段；执行依赖表和原生查询，`Query` 更多用于描述和跨调用转换。多执行一次可读到新数据，并不意味着 `Query` 保存着可变结果列表；是否能见新数据又有表版本和一致性前提。
- **`to_batches` 不一定只算请求而不返回批次，也不一定预先收齐全部。** 它返回可迭代批次读取器，首次拉取和慢消费可能跨过超时；某些重新排名路径会先读取候选集合。Pandas、Polars 与 Pydantic 不是数据库算法本身的唯一输出，也非每种后端等价。
- **清单所说“构建器只攒参数”只是便于理解的上层分工。** 原生查询会被逐调用改；Python 侧也保留额外属性，并可能在调用时作查询、校验或嵌入。查询成套输出可能是构建配置的快照，不保证任意改动或远端反序列化都完整等价。
- **不是所有家族都有 `search` 的每种快捷终端。** 普通异步 `query().select(...)` 与向量 `nearest_to` 的转换是正常入口；同步 `LanceFtsQueryBuilder.to_batches` 有显式不支持；异步 `to_pandas` 对 blob 投影的映射可能不同。对上层名字加 `await` 不能替代真实类型检查和路线判断。
- **Polars LazyFrame 不在这里。** 本页的 `to_polars` 产出 Table 查询的 DataFrame；表自身和 Polars 适配器不是同一调用，也不能据此承诺计算下推。

## 源码落点

- [Python 构建器、查询模型与结果终端](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/query.py)：`LanceQueryBuilder`、`Query.from_inner`、`AsyncQueryBase`、`_sync_query_to_async` 与分族实现。
- [表入口和查询回送](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/table.py)：`search`、`query`、`take_offsets`、`_sync_query_to_async`、`_execute_query`。
- [原生绑定与请求映射](https://github.com/lancedb/lancedb/blob/main/python/src/query.rs)：`PyQueryRequest`、`PySelect`、`PyQueryFilter`、`nearest_to_text`、`execute_sync`。
- [序列化与执行测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_query.py)：`test_query_serialization_async`、`test_query_serialization_async_search_options`、`test_query_serialization_async_fast_search_execution`。

## 参考

- [Pydantic 模型与序列化](https://docs.pydantic.dev/latest/concepts/serialization/)：描述数据的模型、字段读用与序列化的背景。
- [Apache Arrow Python 读取器](https://arrow.apache.org/docs/python/ipc.html)：批次与表的接口背景。
- [联合检索与融合](f54-execute-hybrid-two-leg-merge.md)、[Python 查询结果](f63-query-result-metadata.md)、[连接入口双面](f60-connect-and-python-sync-async.md)。

## 与主核 / AI 的关系

对模型生成的检索计划，先经业务层校验可允许的列、输入类型、资源上限，再把明确配置交给该构建器。构建器族帮助区分纯扫描、语义召回与词法查找，不代替授权或查询安全性；不能仅因同一查询可复用就复用于没有相应向量空间的表。AI 服务中，从检索命中构造每条模型往往要多花时间，上下文预算应先选择 limit 与字段，而不是靠模型格式截断已经交回的数据。构建器层留好边界：确认设置进入合适类型的描述，确认每个结果终端承担的转换，再分析何时读取到新行。
