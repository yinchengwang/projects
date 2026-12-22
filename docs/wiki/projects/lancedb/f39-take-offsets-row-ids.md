---
project: lancedb
feature: take-offsets-row-ids
title: take_offsets 与 take_row_ids：从唯一行查表到出现次数恢复
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table.rs
    symbols: [take_offsets, take_row_ids, Table]
  - path: rust/lancedb/src/query.rs
    symbols: [TakeQuery, from_offsets, from_row_ids, request_with_row_offset, QueryRequest, QueryExecutionOptions, validate_take_scan_in_order, TakeLookup, prepare_take_lookup, wrap_take_plan, create_take_plan, TakeRestoreExec, restore_take_batch_with_occurrences]
  - path: rust/lancedb/src/table/query.rs
    symbols: [create_plan, create_multi_vector_plan]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [create_plan, query, explain_plan, analyze_plan]
  - path: rust/lancedb/src/table/query/lsm.rs
    symbols: [reject_unsupported]
  - path: python/python/lancedb/table.py
    symbols: [take_offsets, take_row_ids]
---

# take_offsets 与 take_row_ids：从唯一行查表到出现次数恢复

## 先讲个场景

推荐服务保存了一批用户最近喜欢的条目：有的两张结果指向同一行记录，有的已经删除，列表中可能还混着来自不同分片的记录。用普通过滤再按行扫描，可以找回命中行，却未必保存请求里每一次出现的位置。LanceDB 把这种任务拆成两个动作：先通过偏移或行标识定位唯一物理行，再按请求的次序与次数恢复逻辑结果。`take_offsets` 默认可以不保序，`take_row_ids` 没有显式排序时已经保序。开发者若不知道二者差别，就可能在 `zip(ids, rows)` 时遇到错位，或误以为重复的标识只能得到一条记录。这里追踪的不是索引搜索，也不是用户自己写出的排序字段，而是内部查询如何构造、哪些信息被隐藏、分页何时生效。把用户请求的每一槽当成一份证据，而把物理行看作唯一对象，两个阶段就不会混淆。

<figure class="wiki-viz" data-viz="lancedb-take-row-offset-alignment" data-kind="array-segments" data-title="偏移数组、物理查表与最终出现次序"></figure>

## 一句话职责

`Table::take_offsets` 从当前数据集按零起始的物理行偏移查行，`Table::take_row_ids` 按 `_rowid` 查行；两者返回 `TakeQuery`。查表阶段处理唯一物理行，恢复阶段重放重复、按策略排列并保留所需元数据，让分页切的是逻辑结果，而不是查表前的集合。

## 机制是什么

### 两个入口共用查表，却从未承诺同一默认顺序

偏移含义是相对当前数据集的物理行位置，适合已知范围 `[0, len(table))` 时抽样；它不是稳定的业务主键。行标识用于已经通过读取对象获得 `_rowid` 的场景，比偏移更稳定一些，但压缩和更新仍可能改变它。方法文档里提到的 stability effort 说明未来方向，但当前契约仍要求不把两类标识当永久身份证。二者的名字很像“按已知地址取数”，实现关键却是：查表与逻辑记录不是同一种集合。

### 查表是无序的一次过滤，恢复是独立的算子

`prepare_take_lookup` 把原数组留在 `indices`，把请求转成内层过滤并剥掉 take 字段与用户分页。`wrap_take_plan` 在物理查找计划外包裹 `TakeRestoreExec`；如果要求顺序，先加 `CoalescePartitionsExec`。最后仅在有分页时才添加 `GlobalLimitExec`。这些算子的分工说明恢复是客户端执行动作，而不是期待某个索引返回恰好重复的行。

## 数据结构长什么样

### 请求里的嵌套层次

`Table` 取得内部 `BaseTable` 的句柄和 `Vec<u64>`，调用 `TakeQuery::from_offsets` 或 `from_row_ids`。Builder 内仍是一个 `QueryRequest`：投影用 `Select::All` 或 `Select::Columns` 等表达，`filter`、`limit`、`offset` 与排序字段支持沿用的查询选项。原请求数组另放在 `take_offsets: Option<Vec<u64>>` 与 `take_row_ids: Option<Vec<u64>>`。`take_offsets` 的 `Some(vec![])` 仍是请求，不等于没有 take。有效取回必须恰好一个来源，检查时由 `(&request.take_offsets, &request.take_row_ids)` 的两种非空组合明确分支；都没有或都有时返回 `InvalidInput`，消息指出 requires exactly one。内部布尔 `preserve_order` 是执行提示，并不等于给整张表排序。行标识若有隐式输入顺序要求，不能只靠这个布尔是否为一去推理。

<figure class="wiki-viz" data-viz="lancedb-take-lookup-state-machine" data-kind="step-machine" data-title="从行标识到恢复后的输出：一次取回的五段状态"></figure>

### Lookup 结果元组携带什么

`TakeLookup` 把重组所需的信息分开保留：物理查询 `request`、逻辑索引 `indices`、输出所用的 `ordering_column`、是否丢弃该列、原始的 `output_offset` 与 `output_limit`、`preserve_order`，以及原有行标识投影可能变化的 `output_projection`。它不是序列化后发给远端的记录结构；尤其 `indices` 和排序恢复策略由外层算子需要。重复次数表 `occurrences` 由请求索引统计得到，查找键到次数的映射属于恢复器的私有状态。`TakeRestoreExec` 把它与输入子计划分开保存，还持有输入属性、输出属性与投影 schema，只在这些契约一致时接受构造。`from_offsets` 与 `from_row_ids` 都只是构造请求的入口；`TakeQuery` 的 `mut_query` 可以改普通查询字段，但执行计划时取决于最终 take 信号与排序约束。

### 何时出现额外的排序列

查偏移时用真实 `_rowoffset`；按行标识取回用 `_rowid`。两者要参与对回传记录身份的匹配，状态不能隐藏到没有恢复算子的普通 scan 中。选择全列时，代码从顶层字段表取字段名并追加这个排序字段，记下内层完成后应该丢弃；选择固定列时已包含就不重复追加；Dynamic 与 Expr 则用临时别名带出它，并避开用户同名列。后面的 `OrderingColumn` 并非一个独立的数据类型，排序列用 `ordering_column: String` 保存对其名字的引用。若同名元数据被查询明确拒绝或不属于可供查询的字段，代码按字段类型选择别名处理，而不是把隐藏列默认展示。`drop_ordering_column` 只在内层增添列且外层不需要它时设真，用户已选择或动态投影活下来的存储列，还要通过输出投影维持。`output_projection` 有变化时，输入与最终显示表达式的角色可能不同，比单纯删除或新增一列更复杂。恢复层的 schema 属性正是根据输出投影算出的，执行它时不能把输入列原封不动地当最终布局。若用户确实选了 `_rowid`，也不能拿只够用于重组的内部副本替代原始标量。

## 怎么实现的

### 入口、规范化和前置拒绝

`Table::take_offsets` 与 `take_row_ids` 都在 `rust/lancedb/src/table.rs`，分别调用 `TakeQuery::from_offsets`、`from_row_ids` 构造查询，不立刻读文件。`TakeQuery::create_plan` 在 `request.has_take()` 为真时调用 `create_take_plan`。`prepare_take_lookup` 第一行执行 `validate_take_scan_in_order`。`scan_in_order == Some(true)` 在按行标识或偏移取回语义下被拒绝，含 take 的规划、执行与解释均无法绕过这样提前泛化的失败。`scan_in_order` 是 `Option<bool>`，允许读扫描顺序的值、强制要求和留空三种状态，验证函数关注的是值为真。Rust `create_plan` 入口还有自己早于 RTE 的 take 分支；它不是把两个标识包装成一个普通 `IN` list 再碰运气。

### 选择恢复政策：不是每个查询字段都能单独解释

显式偏移保序来自 `preserve_order || request.preserve_order`，但前面 `!by_row_id` 使这一显式诉求只针对偏移。行标识另有规则：无显式排序就按请求出现；存在非空 `order_by` 则由显式排序决定，不能被误读成“take_row_ids 永远覆盖排序”。而 `preserve_order` 与任意非空显式 `order_by` 同时出现，在校验后直接 InvalidInput。空排序向量由 `is_some_and(|order_by| !order_by.is_empty())` 看作未提供排序，避免用容器存在与否误报冲突。实际保序由 `preserve_order` 装成 `TakeRestoreExec` 参数；按行 id 叠加显式排序时，必须回读后续 `order_by` 与恢复策略合并以及 `query.rs` 测试，不将“返回输入顺序”套到排序覆盖的场景。

### 先建物理筛选：偏移或行标识怎样匹配

`from_offsets` 与 `from_row_ids` 构造时先用同一种 `HashSet` 保留输入中首次见到的标识，把唯一值映成 `lit` 中的列表表达式，分别作用在 `_rowoffset` 或 `_rowid` 上。`col("_rowoffset").in_list(in_list, false)` 和行标识版的表达式填入 `QueryFilter::Datafusion`，原始数组另存为带出现次序的 take 字段。`prepare_take_lookup` 克隆请求，先把已有的 `take_offsets`、`take_row_ids` 去掉，只留下需要查的物理行供内层读取。它保留业务过滤与已经设定的条件，不因构造时已经带一个查询过滤而抛掉另一项；多个谓词由请求的合成逻辑组合。重复在物理条件中无意义，真正要求次数的是后一层；已删或不被当前快照选择的键无法查找，故被忽略而不是捏造空记录。

### 准备排序元数据：四种投影分支

`request_with_row_offset` 把取回的索引列显式或别名地加入查询投影。对 `Select::All` 或不含 `_rowoffset` 的 `Columns`，可追加真实列并在结果去掉；已经请求的保留。Dynamic 和 Expr 使用 `__lancedb_take_row_offset` 起头，若重名就在末尾补下划线直到不撞，然后生成真实偏移或表达式 `col(ROW_OFFSET)`。对 `Columns` 不存在的列名就直接追加而不做复杂别名，因为扫描侧一旦返回未知列会报错，外层无名可匹配反而不能给出清楚的投影原因。真正的 `output_projection` 不是仅把元数据塞进去，它还要保留用户表达式与 `with_row_id` 的兼容，测试 `test_take_row_ids_projection` 含空列投影、明确标量、动态与表达式取名的正向用例，覆盖外在外元数据和逻辑返回值同时可控。

### `TakeRestoreExec`：重复从哪里来，怎样避免重复恢复

恢复算子拥有查找子计划、输入请求数组、所读排序列名、是否删除该列及保序参数。它执行期间把多个物理查找批次当作可重复行的来源，使用从原数组构建的次数表 `take_occurrences`，或在保序路径检查每条结果时序标记。逻辑输出扩增是把已取行有效属性带往对应位置，不是重新向表追加记录，也不改变表版本。内部 `ordering_column` 可能丢失或类型坏、整数为负，恢复层会报 `Schema`；这与“没找到有效键”不是同一故障：有效但无匹配的键是可省略的情况，结构不符合契约是错误。保序恢复器持有请求索引数组与状态，分片、删除、批次大小变化都不应让重复消失。

### 为什么批次流需要一个收敛位置

保序请求先放 `CoalescePartitionsExec`，再交给恢复器，让输入分区合到一个输出；分区数量在图内按需选择，不能从各分区先各自乱序放几个再声称整体稳定。`TakeRestoreExec::properties` 在保序时使用 Final 发射和单输出分区，非保序按输入继续增量发射。这是跨批次重排所付的执行代价：若要按整个请求顺序回传，得等到足以确定下一条逻辑行的位置。`execution_mode` 根据父分区选择 seq 或 occurrence 计数，内部构建 lookup 的模式受 `preserve_order` 影响。这里单靠多解释一遍或增加一个大的 `max_batch_length` 不会改变排序语义。

### 分页必须在恢复后，而且不能误删行标识

在 `prepare_take_lookup` 的末尾，从 `request.offset.take()` 和 `request.limit.take()` 取得输出分页，内层不再保留。因此一次输入 `[5,0,5,2,4,0]`、offset=2、limit=4 的保序查询，先按样本得到其中的重复位置顺序，再切中间的若干逻辑槽位，而不是把查表五条或若干物理不重复行切了再尝试恢复。如果查表已在前面截断，后面的逻辑重复和偏移就会错。`wrap_take_plan` 只在 `output_offset > 0 || output_limit.is_some()` 时使用 `GlobalLimitExec`，故 offset=0 与无 limit 是不必多包的一对默认值。SQL 的计划只读显示、分析都有对应恢复解释，实际执行还通过 `execute_plan`、批大小与 timeout 流适配器，将执行选项与逻辑结果交付分开。

### 行标识无法直接外显时建立输出投影

若用户没有要求 `_rowid`，查表为恢复保持内部行号，再在外层删除；若要求了 `with_row_id`，输出投影得保留它。`Select::Dynamic`、`Expr` 中可能用户使用了 `_rowid` 别名并期望计算出的值，而物理恢复需要真实行号，内部就用自己的名字，最终重命名或回填。对列选择可以移除重复同名并追加 `_rowid`；去掉临时排序列时不能同时丢掉用户要的真实值。这类判断保护了输出保留真实值，不能只比名字不看来源。

### 解释、分析：不同后端能说什么

`TakeQuery::explain_plan` 中带 take 的路径用 `explain_take_plan`。先准备 lookup，再让后端解释内层的物理请求，随后用 `wrap_take_explanation` 拼出 `TakeRestoreExec`，有显式保序才画内层 `CoalescePartitionsExec`，有分页才加 `GlobalLimitExec`；最终有改名输出则提到 `ProjectionExec`。只把节点描述称作解释题名，不替代构造响应。`TakeQuery::analyze_plan_with_options` 区分 `analyze_plan_is_remote`：远端直接分析唯一行 lookup 报告、保留服务口径；本地则把外层恢复与截取一并实际执行并格式化。遇到显式排序导致的分支不能只靠该组合名推导结果。

### 远端、LSM 和普通索引过滤的边界

RemoteTable 的 `create_plan`、`query` 也先在 `has_take` 时走 `create_take_plan`，所以在客户端构造物理查表请求、恢复重复和输出。它不意味着本地恢复器能够改服务端的读取组织；`explain_plan` 或 `analyze_plan` 对 take 的走法另有专门处理，报告可用范围不同。LSM 读路径的 `reject_unsupported` 对 base request 中的标记检查 `_rowid`、`_rowoffset`，RTE 的 LSM 扫描器通过 `_rowaddr` 组织实时读取，不能提供这些基准行标识，带这些过滤的 take 被拒绝时提示关闭 RTE。这里发生的是原型内置的能力边界，并非重复记录处理失败。向量检索可另用距离过滤或精确取回逻辑，但搜索返回的近邻不是同一套语义。

## 一次操作里数据怎么变

### 一次偏移保序取回的前半段

调用方给 `[5, 1, 5, 17]` 与普通列投影。Builder 中首先保留四槽数组；`prepare_take_lookup` 修改的是克隆出的内层请求，追加隐藏或临时的 `_rowoffset` 并布置只取唯一标识的过滤。查表最多找到三行，但它们在同一次外层执行中不够表达重复的“第二次猫”。`TakeRestoreExec` 在单分区保序下拿到每条结果的物理键，按输入索引对齐并扩充次数；结果中隐藏排序列与内部 lookup 过程。如果 `limit=3, offset=1`，此时也仍先将四次重放对齐，再到 `GlobalLimitExec` 丢弃首条并截回三条。

### 当投影是动态表达式

`Select::dynamic(&[("_rowid", "20 - id"), ...])` 可以让名为 `_rowid` 的输出表示用户需要的标量。查表期间临时拿出来的真实行号保留在自己的别名中供恢复使用；最终投影以原来的表达式和名称产出字段，即使没有 `with_row_id` 也不能把用户的结果角色和引擎内部排序键混淆。恢复错误如缺失内部排序列会返回错误，而不会悄悄转化为用户指定的计算表达式。此类投影需要逐项追踪“查找键”“显示名”“值”三者，不能只比较最终名字。

### 取消与没有数据

空偏移数组或无有效请求重复的结果，不是把整个表变成空版本，而是这次读取没有应输出的行。取消或执行错误传播在记录流交付之前，应分别区分请求结构非法、恢复器读取内部临时列失败、资源失败，以及有效键没有命中时的正常省略。不会把正常无匹配变成异常；也不会用 SQL 空行的填充替代恢复次序。保序和非保序在查得零条时可能都返回零行，却走不同的计划包装，不能拿空结果断言某个计划没进入。若外层失败于求值，不应把它说成表版本发生回滚；只是当前这次查询没有交付完整数据流。

在保序且有分页时，请求的是这些槽位位置，而物理查询每次找到的是不同行。因为跳过的是逻辑结果中的出现次数，一个重复标识完全可能仍在后续页中出现；不能按唯一标识去重来估算页面偏移。

<figure class="wiki-viz" data-viz="lancedb-take-order-state-diff" data-kind="state-diff" data-title="保留与不保留顺序：重复不变，次序由谁控制不同"></figure>流消费者也要按批次顺序拼接再构造结果，而不要先把各分区、各批看成各自独立请求。只有契约要求的输入被保留的情况下，跨分片、删除与多个小批次才共享同一种排序依据，改变执行接头之后仍应复核结果次序。

## 关键取舍

### 查表去重与重放：把传输和语义分开

唯一行查表避免为了两个相同物理偏移重复叫内核计算。外层恢复保存请求的原始位置，含有发生变化的副本；再统一处理分页、投影和批次。代价是排序字段需额外搬运，保序要收敛规则，而且远程分析能看到的风险与本地并不一样。直接要求 Lance 返回多份行不能保留宿主查询的元数据管理，但用户要的是结果时，隐藏内部它的投影边界对性能仍重要。

### 默认无序换取增量性，排序则可就以按需付出

偏移默认不保序，因此可用于无序采样，不承诺随机种子或特定的读分片遍历。重复始终保留；保序打开后则换为集中恢复后的输出顺序，展开取回更多候选和增加内存压力时也是这次读取的组成。选择哪种策略应该看下游是否按逻辑槽位，而不是只看结果数量一致。行标识默认保序支持 zip、批处理引用，但它不会取消显式排序覆盖规则，更不会让 row id 跨版本永久有效。

### 顺序来源保持单一

显式 `order_by`、偏移 preserve 输入次序与 `scan_in_order` 存储扫描顺序三种契约不能任意叠加。代码对某些冲突前置报错或选择文档明确的优先关系，不默默以查询外的次序作为保底。题面的笼统概括“两者都可保持输入顺序”会掩盖默认差异；“拒绝一切排序”也不准确：裸行标识取回不拒绝 nonempty 的排序覆盖，只有显式保留与排序冲突等路径被拒。

## 边界与常见误解

- **take 不会把偏移变稳定。** 当前版本的零起始位置与 `_rowid` 不是同一种键。`_rowid` 文档也说明压缩和更新可改变它；版本切换后继续用旧偏移，可能查的是另一行或丢失。业务上长期 ID 要保存内容或另行设计稳定映射，不能凭一次测试就把这两者当永久键。
- **重复不是去重失败，missing 不等于必然异常。** 标识列表中重复项会产生重复结果；没有匹配的键可被省略。不能为了“整洁”先在应用侧 set 一遍，那会抹掉采样与计数。若显式要求保序，保序只恢复有效的出现，不承诺为缺失位置占一条空行。
- **显式排序在按行 id 取回中可以覆盖隐含顺序。** `preserve_order` 的拆断属性与 `take_row_ids` 无 sort 默认保序要分开读。相反，显式偏移保序与 `order_by` 的拒绝是真实源码校验，不应泛化为所有 take 排序都同一报错规则。
- **客户端恢复不意味着任何表都能先查行。** RTE 的临时写层不暴露稳定基准 `_rowid`/`_rowoffset`，host 的 unsupported 判断会挡住受影响的尝试。关闭 RTE 可能漏看未收敛数据，不能声称关掉路由仍得到完全相同的当前语义。
- **Python 的简单索引顺序与 Rust 分页不是同一层契约。** Python `__getitems__` 文档中的实现按偏移对唯一结果排序，再用逆置换对齐，用 Arrow 的 take 组合；Rust `preserve_order` 保留经过恢复器时正文描述的次数和位置。两条绑定的分页暴露也不同，不能把 Python 的说明照抄成 Rust 或任意语言都自动保序。

## 源码落点

- `rust/lancedb/src/table.rs`：`take_offsets` 与 `take_row_ids` 的入口和稳定性说明。
- `rust/lancedb/src/query.rs`：`QueryRequest` 的字段、`prepare_take_lookup`、`TakeLookup`、`wrap_take_plan`、恢复与 `TakeQuery` 的解释和分析实现。
- `rust/lancedb/src/table/query.rs`：通用计划的 take 早路由；`rust/lancedb/src/table/query/lsm.rs` 是写层限制；`rust/lancedb/src/remote/table.rs` 是远端计划接线。
- `python/python/lancedb/table.py`：Python take 构建入口、Rust 分页与绑定能力的不同说明。

## 参考

- [LanceDB 查询与恢复实现](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query.rs)：对照 `prepare_take_lookup`、`TakeRestoreExec` 和测试中的跨分片重复、偏移缺失及分页用例。
- [LanceDB 表接口与稳定性说明](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table.rs)：偏移与 row id 的时效限制、repeated rows 和按 id 输入次序。
- [LanceDB Python take 接口](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/table.py)：只作绑定能力的核对，不把绑定写成 Rust 的全部执行细节。

## 与主核 / AI 的关系

主核编排场景若要从远端检索结果回取原文，可以借用同样的“先返标识，再取行，最后恢复次序”思路；但主核是否有 `TakeRestoreExec` 并非本页的结论，接口以 `projects/engine/db` 为准。对面向 AI 的采样或分批评估，应把请求槽位索引作为恢复的契约，不稳定 ID 回查前确认版本，并对无效键与去重策略留审计记录。这样模型看到的样本计数和检索评测依据不会因为少了一条或调换顺序而被误读；plan 和实际结果都应是评审材料，不应让模型自行补造缺失行。

