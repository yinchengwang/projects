---
project: lancedb
feature: execute-hybrid-two-leg-merge
title: execute_hybrid：双路召回、行标识对齐与融合前的批次交接
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/query.rs
    symbols: [VectorQuery, nearest_to, full_text_search, with_row_id, execute_with_options, execute_hybrid, run_hybrid, share_subquery_filter_with, DEFAULT_TOP_K]
  - path: rust/lancedb/src/table/datafusion.rs
    symbols: [BaseTableAdapter]
  - path: rust/lancedb/src/query/hybrid.rs
    symbols: [query_schemas, normalize_scores, rank, empty_fts_schema, empty_vec_schema]
  - path: rust/lancedb/src/rerankers.rs
    symbols: [Reranker, merge_results, check_reranker_result, RELEVANCE_SCORE, NormalizeMethod, relevance_score_field]
  - path: rust/lancedb/src/rerankers/rrf.rs
    symbols: [RRFReranker, rerank_hybrid, test_rrf_reranker]
  - path: rust/lancedb/src/query/wal_fusion.rs
    symbols: [with_pk_fallback, PkFusion, pk_columns_to_inject, stamp_surrogate_row_ids]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [test_hybrid_falls_back_to_the_primary_key_when_row_id_is_refused, test_hybrid_remembers_the_refusal, test_hybrid_with_no_matches_returns_an_empty_result]
  - path: python/python/lancedb/query.py
    symbols: [AsyncHybridQuery, LanceHybridQueryBuilder]
---

# execute_hybrid：双路召回、行标识对齐与融合前的批次交接

## 先讲个场景

客服要搜索一份故障报告，输入的是「充电器一夜掉电」。全文引擎能抓住精确的「掉电」，向量检索能帮助找到以「待机续航不足」表达的近义段落。用户想同时得到两类候选，不希望为两条路各自维护一套结果，也不希望同一段报告在返回表里出现两次。开发者把已带向量条件的查询再挂上全文查询，执行时由构建器分路召回，等两批到达后再统一输出。

若直接把两套分数相加，就会遇到两个问题：一路可能留有缺失项，另一路的分数量纲也未必一致；而对齐之前就删掉行编号，则无法知道哪两项描述同一条报告。下面展示 SDK 如何让两路先各自产生带身份的有序候选，再交到同一个重排入口。名称的对齐、名次的计算与最后的列选择各有责任，这也是阅读本节时应当保留的三条边界。

## 一句话职责

`execute_hybrid` 把同时包含向量查询和全文条件的 `VectorQuery` 交给 `run_hybrid`。内部派生一条去掉向量的全文查询和一条去掉全文条件、重排器的向量查询，对等准备后收集结果，按需转换候选，再交由 `Reranker::rerank_hybrid` 产出统一批次。LanceDB 在这里负责标识注入、schema 对齐、路由与后处理；两路各召回哪些邻近行仍由对应后台扫描负责。

## 机制是什么

### 合流点在执行时，不是多写一遍全文参数

先构造一个带向量目标的查询，再用 `full_text_search` 挂上全文条件，两条分支都进入同一个 `VectorQuery`。`ExecutableQuery for VectorQuery` 的 `execute_with_options` 先检查 `self.request.base.full_text_search.is_some()`，有文本条件就走 `execute_hybrid`；单独的向量或单独的文本则各走自己的路径。`execute_hybrid` 进入 `wal_fusion::with_pk_fallback`，用成功路由或可恢复异常决定后续 `run_hybrid` 的调用。

<figure class="wiki-viz" data-viz="lancedb-hybrid-sequence" data-kind="sequence-diagram" data-title="两路派生、并发执行与汇合的顺序"></figure>

### 融合前分数必须找得到

外层仅决定选择哪些列，而重排器需要知道两条路径的哪几行是同一事实。内部执行器主动索取 `_rowid`，并且强制两路按排名交付。把分数列和文档列混在一起拼接是不够的：同一原文可能在一路出现、在另一路缺席，或者各以不同名次出现。因此融合的对象不是两批已丢标识的「好结果」，而是带有共享标识、字段约定完整的召回批次。

<figure class="wiki-viz" data-viz="lancedb-hybrid-collection" data-kind="collection-state" data-title="重排输入里一份候选的行标识与分数状态"></figure>

### 一路有命中、一路为空

`query_schemas` 先审阅各路 `RecordBatch` 列表的首批。只有向量批次时，以它作为模板，把距离列名替换成全文分数列名构造另一路 schema；只有全文批次时反向补距离名。两路都空时合成只有分数和行标识的空结构。这样即使一路没有记录，两路仍有字段可以拼接，不要求凭空抽出一条依赖失败或空表的数据。

<figure class="wiki-viz" data-viz="lancedb-hybrid-flow" data-kind="flow-chart" data-title="一路为空与两路为空时的结构分叉"></figure>

## 数据结构长什么样

`AnyQuery` 有普通查询与向量查询两种包装；`VectorQuery` 包含父表与拥有向量列、查询向量、距离等信息的 `VectorQueryRequest`，里面还嵌着两种查询共享的 `QueryRequest`。开启全文检索时，全文查询树在 `base.full_text_search` 里，向量分支在自身请求中。对外只有一个构建器，内部拆成两个事实请求：全文那一路停止扫描向量距离，而向量那一路清掉全文条件。结构上二者仍访问同一个父表，并不变成两张内容不同的库表。用户意图写在同一个查询对象里，具体执行时却要建立两套明确的列要求。

这里的内部列要求不只是「有结果」：两路都需要有序，正常路径下两边的 `_rowid` 用同一个无符号整型名称，向量带 `_distance`、全文带 `_score`。最终展示时投影可能仅留下其中的业务字段，所以请求里的「是否自动输出指标」与融合所需的内部列必须区分。分数及距离的形态是记录数组中的数值列，而不是嵌在文档正文里的一个字段；行标识为记录在不同路径对上的依据，不应误认为可从文字内容推断。原生行标识和替代主键编号也是两个来源：前者由底层记录持有，后者仅在读取拒绝后按一致映射等价构造；两者最终都可以用同一个内部列名交给重排器。

<figure class="wiki-viz" data-viz="lancedb-hybrid-diff" data-kind="state-diff" data-title="同一记录在两路重复出现与融合后单行留存"></figure>

合并之前两路分别用各自的列布局，正常批次携有 `_distance` 或 `_score`。公共合并函数先用同一份 schema 拼接两份批次，再取 `ROW_ID`，以已见集合逐行筛掉重复并留下第一条；调用方拼入的顺序是先向量、后全文。它的结果仍可保留两路返回的分数与距离，取决于上游提供的列。RRF 则先按两次名次分别加分给标识，再通过合并结果挑出实际内容行并挂上新相关度。因此「在表里只剩一行」不等于「另一个分数被丢掉」，它成为融合计算的输入，未必留在最终普通输出中。

以上是 RRF 的实现示例，不是每次 run_hybrid 的固定公式。若请求选择了其他重排器，它的输入与后验分数规则须另看，但对齐所需的标识不能提前丢弃。输出 `_relevance_score` 是非空 Float32，由 `relevance_score_field` 构造。`check_reranker_result` 检查该列是否存在；它不等同于验证每个值可比较或每个输入分数已校准。

## 怎么实现的

### 一、两种企图的入口，查询形状决定分支

外部通常先有 `QueryBase::nearest_to` 产生的 `VectorQuery`。`full_text_search` 是公共构建器方法：若尚未设 limit，就填上 `DEFAULT_TOP_K`（十），然后把全文对象写进 `base.full_text_search`。`with_row_id` 也是一个向共享请求写布尔开关的方法，不在一开始就决定列总是输出。真正由 `execute_with_options` 触发混合路，只有在文本字段存在的条件下；在外层普通查询或单路查询上看到相关配置，不必等同于已执行两路融合。

在 `table/query.rs`，普通查询的路由判断还会检查 `ordered_results`：对带全文的单条独立查询不额外改动排序保证时，它可以关掉有序结果要求；加入空值偏移之外的有效偏移、重排器或非空排序键则保留。向量查询只在没有全文条件时进入这一独立分支，因此不能仅按 `VectorQuery` 一个类型名就分派。两条链在进入内部执行时都保留从名次取得候选的可能性，只是由 `run_hybrid` 决定的合流和由单路 `SingleSearchRerank` 做的后验处理不同。

批处理请求与双路请求也不是同一个形状。公开注释把批量独立向量配置为每支向量都要一份结果，并拒绝此类配置配合单路重排；混合融合要的是一份有共同来源的文档候选。查询参数共享字段由向量请求自己承载，但文字的匹配树仅决定关键词路；向量候选来自向量列。因而在工程上须明确是在计算两条独立的文档排名，还是在一次问题中同时用两种线索召回同一批文档，只有后者适合读取本页的分路调度。

### 二、派生两路之前先做隔离

`run_hybrid` 从父表新建 `fts_query`，其 `request` 克隆自 `self.request.base`；`vector_query` 克隆完整向量查询。因此向量列选择、距离设置、投影名单等只被需要它的分支保留。普通路由默认把两路都设 `with_row_id`，降级路由则让 `PkFusion::prepare_leg` 增加需要的键列。文本与向量都把 `ordered_results` 置为真，给任何按名次计算的重排器有序输入；RRF 的源码注释明确说它消费每条路的排名顺序。

向量一路显式清空 `full_text_search` 和 `reranker`，以免再次递归成混合查询或提前变成单路排序。全文一路只运行普通全文查询，不会无故成为另一条向量距离扫描。派生是在处理同一份约束的调用层，没有要求用户手动发两条独立网络请求再自写一份 schema 合并逻辑。

两路都保留在同一个调用所绑定的父表上。它们各自进入后台包一层流，但并无分别建立独立写事务的承诺。另一些底层规划细节属于每条路自己的运行：向量是否使用 ANN、全文怎样解析词项与短语，并不由这段客户端代码重做。反过来，客户端负责把各路预先声明好的行标识、列投影和返回顺序保住，否则后端做对了扫描，也未必能把两批数据安全移到同一个重排函数。字面相同的输入要由同一套基础的参数转换处理，尤其不能一边把排序关掉，另一边却假定看到名次。

### 三、过滤条件不是共享引用

`share_subquery_filter_with` 在原生表上先核对父表指针、实时读取开关、prefilter 模式以及 SQL 过滤字符串是否匹配，再把同一份 `prepared_subquery` 结果赋予两个请求。它调用 `prepare_hybrid_subquery` 处理需要资格预筛的策略。工具在不能匹配或不适用于该路径时保留原有准备状态，不把一份不同读者不该共用的子查询计划强塞进去。对没有这类过滤对象的查询，后续只是继续各自的普通条件。这个共享资格对象不等于共享所有扫描状态，也不会把两路向量或关键词命中变成同一种匹配。

准备函数位于 `table/query.rs`，它仅从共享基本请求的过滤字段中提取子查询谓词；然后检查该请求是否能用本地准备的对象，例如强制实时读取路径会返回 `None`，由普通规划报告路径本身的不支持。满足条件后创建带额外混合标记的 `PreparedSubquery`，把同一份结果交给向量和文本两路。这可减少重复的资格查询工作，但它不把 `_distance`、`_score` 或本次两路各自的上限和候选结果混成一份。如果两个请求的 SQL 过滤不再相同，帮助函数直接返回，后续仍可解析普通过滤。了解这点有助于理解为什么同一个过滤在正确条件下只需准备一次，而不能无条件地把后一步改写的谓词强删一遍。

### 四、并行只是开始，错误和内存要一起考虑

`run_hybrid` 用 `try_join!` 在同一步启动全文与向量的内部执行；该函数还使用 `try_join!` 收集两个流。内部选项先通过 `without_output_batch_length_limit()` 关掉内部流的分片上限，外面最后再按用户的分片上限重切。因目标标识、去重与打分需要先看到整个候选批，不能任由内部小片产生多个重复的同一行让重排器误算。这个选择同时意味着流式消费下游之前，候选批次会被集中。`try_join!` 的任一错误返回会放弃同级尝试，外层不会把失败路默认为“无命中”。

执行器默认每批最多一千零二十四行；外层选项允许小片中途出现，内部去掉的是输出流的分片限制，不代表底层执行计划从此只调用一次、不建中间批。重排器最终返回一个批次，`single_batch_stream` 再根据最终上限决定是否切出切片，非正上限可保持单个批次。对于选择后只有某几列的情形，内部仍可能为了键与分数携带必要信息，再最终剔除；对于需重排的大候选集，即使最终只返回十个，仍需先承担这一收集过程。流式读取与全量候选在重排阶段不是同一个概念，调用者不能承诺把第二个重排批量流成等价结果。

### 五、为什么先检查首批各自 schema

`query_schemas` 的函数接收两个切片，却分别只看 `.first()`。两路都有时用实际 schema；一路没有批次时以另一路的结构做模板；两路都没有时用 `empty_fts_schema` 与 `empty_vec_schema`。补字段帮助函数只按第一次出现的目标名称替换成 `_score` 或 `_distance`，返回新 schema，不是往原批里插入假行。实际空 schema 的最小字段却是分数和 `ROW_ID`，它们也不能保证正好等同一条非空结果表的全部业务字段。某些情形如远端返回了带 schema 的流，`run_hybrid` 会保留两个输出 schema，区别于随后拿去拼接的合成 schema，这涉及流是否带批次以及表类型。

原生 `concat_batches` 需要一个可用的目标字段布局。无记录时，语义上只为把数量写清的 schema 也未必能拼出非空业务列；本仓将 `query_schemas` 用于原生与替代键路径选择合适的 schema，让没有批次的集合也成为有描述的输入。`with_field_name_replaced` 只替换命中的分数或距离列名称，保留匹配位置的其它描述；对某些尚未带该字段的 schema，不会凭空造出所有内容列。随后是否有预期键要看合成出来的实际结构：最终空输出不需要键值，但不意味着给非空业务批次随意缺键也能被重排器接受。

对远端表，两路流已经被检查过其携带的 schema，这些 schema 可能比一批空输出更能代表协商好的列。此时指标只保留流中真实声明的内容，再交给公共拼接；没有命中时也许回到最小空 schema。重建这些列不应被误解为重新向服务端要数据。函数约定与光看输入数组是否为空都有关，也就解释了为什么空路处理在本地、命名空间与远端兼容路径需要不同条件。

### 六、拼接、去重与后验排序的衔接

当原生路径或降级路径需要合成一批后再操作，代码将流的 schema 选出，并用 `concat_batches` 各自形成 `fts_results` 与 `vec_results`。若配置了按名次归一化，先分别靠 `hybrid::rank` 转换距离和全文分数列；随后共享的 `normalize_scores` 再把当前数值列映射。两路并不由这段代码直接拿出最终结果，它们的当前字段、分片边界都准备给重排器。公共 trait 的 `merge_results` 按 `ROW_ID` 去重；RRF 的重排则用两次排名累计贡献，而非把归一化后的 `_distance` 与 `_score` 硬相加。

`NormalizeMethod` 只有 `Score` 与 `Rank` 两种可辨别的配置；前者不会额外先调用 `rank`，但两路仍会经过把列映射到同一数值区间的步骤。后者先把原有列写为名次数值，进入重排器时看重的已是转换后的输入。缺一列时不会在另一条路径里用该项为零或按向量路反推；补字段帮助函数只让另一个空批次能安全加入。重排器如要保留原始值，需关注它在什么阶段保存、返回哪些列；单看重排接口拿到两个 `RecordBatch`，并不能保证输出还并列保存原始 `_distance` 与 `_score`。

公共 `merge_results` 取的是已经排过名的两批对象，先合并再按 `ROW_ID` 去重。重排在 trait 上能够被替换，因此只添加新列的 `merge_results` 与真正计算最终排名的 `rerank_hybrid` 要分开看。RRF 在计算完每行贡献后读取合并结果的行标识，把相关值按对应顺序加入列，再对包含新列的所有列并行取行。若只看「合并后仍有很多列」便认为已经完成两路加权，就跳过了真正决定输出前排的重排阶段。

### 七、重排器输出再经过一次约束

若构造器未指定重排器，`run_hybrid` 用 `RRFReranker::default()`；其默认常数为六十。它读取已转成 UInt64Array 的两个标识列做名次贡献，再通过公共合并结果保留一条实际数据行。构造器若附加自定义重排器，也通过同一个 `rerank_hybrid` 入口接收对象；其输出必须带 `_relevance_score`。内核扫描、归一化是原生工作，重排函数由本仓选择，却不是任意自定义函数都能跳过共享标识约定。

RRF 的名次从一计数。测试选择两个名单共有的五条唯一记录，两个名单之外的其他记录并非全部都保留成最终测试结果。按向量名单与全文名单各自的次序相加，可复算 bar 在两位分别排第二、第三时，贡献为 `1/(1+2)+1/(1+3)`；另一个只在一路出现的记录只有一份贡献。追加新列的 float 字段可判断排序，不能用它比较两路引擎的原始相关度。若最终删除内部使用的分数或标识，显示的归一化表就不再等于重排器全部输入；保留相关列的选择应由返回策略决定，不能靠测试默认配置过度推断。

### 八、最后才裁剪，内部标识如何体现

默认上限由 `DEFAULT_TOP_K` 决定；重排完后如果超出 limit 才 `slice` 前若干行。接下来若没有要求 `with_row_id`，从结果中删掉内部 `ROW_ID`；若成功走的是主键兜底，再由 `strip` 去掉临时的 `_rowid` 和注入但用户不需要的业务键。因此对于未显式选择它的普通调用，最终表不返回内部标识；显式要它时，原生路径会按请求保留。不能因为 SQL 或 Python 拿到的表没有 `_rowid`，就认为内部整个过程没有用这个列来去重。最后的批次由 `single_batch_stream` 切分，最大切片长度遵循外部选项，零长度另有含义。

### 九、单路内部执行与远端发布的边界

每次内部运行都进入自己的 `inner_execute_with_options`，再转成内部流；另有 `share_subquery_filter_with`，让合格的计划可以共用。单路 SDK 重排器与双路混合不同：前者可由 `candidate_request` 将重排器留到收集后执行，后者在 `run_hybrid` 里由专门的 `rerank_hybrid` 接管。远端结果可能需要回写 `lancedb:query_version` 与 `lancedb:query_snapshot` 元数据：函数先记下两路返回流给出的快照，只有它们存在且相等才留下同一份，在重排后元数据里再恢复。该逻辑不制定远端扫描算法，但表明混合输出的版本标记不是本地强造的承诺。

### 十、失败重试和同一路由的两种形态

`with_pk_fallback` 先做普通 `_rowid` 路径。只有错误字符串命中 RTE 无稳定标识的拒绝特征，才学习到该表需要替代键并重试。若调用者自己要求公开 `_rowid`，则明确返回不支持，换成代理标识返回也没有背离这个约定。`PkFusion` 通过 `pk_columns_to_inject` 检查原选择是否已有键，再把缺失键加入投影，将复合主键按位置元数据排序。`stamp_surrogate_row_ids` 给首次见到的键分配递增编号，并写入 `_rowid` 名称兼容现有重排器。远端测试按行号位记录首次请求、重试请求和后续请求，两个原生 scorer 空命中用例也分别覆盖未报错与合成为空的路径。

键如何识别是这段回退的重要细节。`pk_columns` 读取顶层字段上的位置或旧式布尔标记，优先给有显式位置的主键排键序；不是一个名为 `id` 的普通列就自动当作全表唯一键。若列选择没有包括键而表达式请求又需保留形状，`inject_pk_columns` 会补同名的身份表达式；注入字段名保存以待返还时删除。`stamp_surrogate_row_ids` 先用 Arrow 的 `RowConverter` 把每个键元组变成可比较键字节，再以哈希映射复用编号，因此字符串、整型或复合键都不必强转数值。同一路径先向量后全文，尊重公共去重用首次出现一方的次序；一腿中相同键递次出现也会复用编号。表格有键声明但请求里漏取真实非空批中的键，仍应拒绝，不能把全空记录等同缺失键这一错误。

失败学会的路径有有效期和开关条件：远程表实现以时限管理记忆，并且 `use_rte(false)` 时可绕过已学标记重走基础表；该状态不是永久模式修改。主键补取会改变内部查询的投影和带稳定行身份的能力，但对外报错与匿名返回必须一致。即使没有稳定版本的真实行标识，也不需要为了融合把业务的主键列直接输出到结果；先借一个兼容重排器的临时列，在后处理时拆掉。实际测试同时覆盖首次拒绝、随后不重复发拒绝探测，以及用户对标识的要求，三者应结合阅读，不能把兜底当作不检查可见契约。

### 十一、本仓内的验证可以下哪些结论

RRF 单测用编号行模拟预排名的两路结果，手算 `1/(k+rank)` 并检查业务名称、标识与新分数三列的排序。默认 k 测试故意让两行在相反次序中出现，避免把排名从零开始算而意外得到看似正确的总分。远端 mock 测试则从请求体和 IPC 解析层面证明，重复行可去重、代理键可从输出中消失，并由一次拒绝决定后续走键。这些是控制输入的可观测固定点，不是对任意文档、任意向量或近似索引召回质量的统计。

## 一次操作里数据怎么变

先看一个带四条候选的示意操作。设目标表有两条被两路同时命中的事实 A、B，还有只在向量召回的 C，以及只在全文召回的 D。各自路径返回数据后，内部候选集合可按行标识看成 `A: 距A, 全文A`、`B: 距B, 全文B`、`C: 距C, 全文未出现`、`D: 距未出现, 全文D`。以 RRF 为例，两条名单中的相应位次贡献相加，只有单路的文档也保留一条，仅缺另一路的贡献项。合并后的名单可以先按新相关度排序和截取，用户指定的列与标识按返回规则留下或剥离。这个集合是示意：排序变化不改写业务表，也不承诺四条都进入最后前几名。

接下来查空路。当只有向量有记录、全文得到零条，收集流以后仍需要两个有效 schema 才能考虑公共重排。原生路径从向量 schema 补出全文的 `_score` 列名，全文批次不输出记录；重排器看到空的那一路就只让它不贡献排名。通过的候选仍来自向量那一路，并不凭空补全另一路的分数。两路都无候选时，合成结构仍含分数与标识的空描述；把输出当空表消费，既不报错也不会出现多余行。若只有全文有结果则反向补向量距离的字段名，计数不因此固定为一样多。

最后看标识的物化。原生内部开启行标识后，各记录以自己的标识进重排，输出时再按用户布尔开关去除。RTE 路径不直接把业务字符串键转成数字；它注入获取主键的投影，再把两路的键映射到同一份递增 UInt64。与普通路径不同的是，这次临时键之前不存在于业务选区，随后也必须剥离。这种变化发生在请求、批次和中间结构上，表里持久数据没有被重写。输入、schema、行标识和分数的生命周期不同，兼顾它们才不会把「两路都跑过」误认为最终必有两条原始分数列。

## 关键取舍

- **共享 ID，独立召回。** 不能要求一条向量或一个关键词打分器阅读另一路的候选才能接收它；因此保留标识并在结果到达后合并，代价是多取内部列，并对候选做一次物化与对齐。
- **默认 RRF，而非未校准的分值加和。** RRF 只依赖已排序名次，较不易受两路分数尺度影响；但是融合后的排序受截断到的名次和 k 影响，不保证保留每一路原来的第一。
- **重排器可配置但结果有约定。** 统一回调允许替换后验策略，且保留 `_relevance_score` 检查；内部数据仍需行标识和所需列，默认后处理会去掉调用方未要求的标识。

## 边界与常见误解

- **Python、Rust、远端不等于同一段调度。** 本文主体是 Rust `run_hybrid` 的双路实现；Python 存在自有执行器与 `LanceHybridQueryBuilder` 分支，远端也以实际请求为准。跨入口复现问题时先确认是否真的使用同一调度，不能由类名相同推定分支相同。
- **空一路不等于假数据。** 合成 schema 虽补出另一路应具备的分数名，没记录的路没有伪造命中或新数据。自定义重排输出必须具有相关度列，这是检查点，不是本仓替任意重排器自动补对答案。
- **`_rowid` 可能只在内部存在。** 原始路径两路开启它、按用户开关输出，RTE 替代键更明确地随后剥离。不能把结果看不到表内 ID 作为未对齐的依据。
- **主键兜底有条件。** 代理映射依 API / RPC 的 RTE 拒绝特征，不能解释为所有数据库错误都自动重试同一全文查询；无主键、缺键或明确请求原始行标识均有相应拒绝。
- **limit 与请求派生是约束。** 默认上限与本次路由中的内部 max_batch_length 不是同一个量；并行启动也不代表两路一定完成同样的工作量。

## 源码落点

- [公共入口与融合调度](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query.rs)：`VectorQuery`、`nearest_to`、`full_text_search`、`with_row_id`、`execute_with_options`、`execute_hybrid`、`run_hybrid`、`share_subquery_filter_with`。
- [结果 schema 与分数转换](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query/hybrid.rs)：`query_schemas`、`normalize_scores`、`rank`、`empty_fts_schema`、`empty_vec_schema`。
- [重排接口与合并](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/rerankers.rs)：`Reranker`、`merge_results`、`check_reranker_result`、`RELEVANCE_SCORE`。
- [RRF 的数值与排序](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/rerankers/rrf.rs)：`RRFReranker::rerank_hybrid`、`test_rrf_reranker`、`test_rrf_default_rank_order`。
- [RTE 临时键与投影](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query/wal_fusion.rs)：`with_pk_fallback`、`PkFusion`、`stamp_surrogate_row_ids`。
- [远端 mock 测试](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table.rs)：`test_hybrid_falls_back_to_the_primary_key_when_row_id_is_refused`、`test_hybrid_remembers_the_refusal`、`test_hybrid_with_no_matches_returns_an_empty_result`。

## 参考

- [LanceDB 仓库](https://github.com/lancedb/lancedb)：构建器、重排器、空路处理、兼容路径测试。
- [LanceDB 文档](https://lancedb.github.io/lancedb/)：混合与全文检索的公开用法。
- [线性组合的数值转换](f53-fts-result-score-column.md)：原始列、投影与分数方向。

## 与主核 / AI 的关系

在生成的检索器中，向量与词项召回可以各因不同的近邻或同义词命中而工作。工程做法不是让语言模型兼任数据库调度，而是把候选生成、结果合并和可解释评分分阶段完成。`execute_hybrid` 给出这些阶段的交接位置。对依赖延迟敏感的服务，应留意两路都会被收集、内部标识有成本、最终只返回有上限的子集；若让模型继续筛选，也要保留后期选择并非召回内核承诺这一事实。理解行标识的替代与隐藏，有助于审计两边同源性和重复结果。
