---
project: lancedb
feature: table-write-sanitization
title: "表写入口径与数据清洗"
page_type: feature
schema_version: 2
refs:
  - path: python/python/lancedb/table.py
    symbols: [_into_pyarrow_reader, _iterator_to_reader, _sanitize_data, _cast_to_target_schema, _align_field_types, _align_field, _infer_subschema, sanitize_create_table, _infer_target_schema, _append_vector_columns, _handle_bad_vectors, _blob_input_to_arrow, _serialize_json_values, _drop_nullable_primary_key, _do_merge]
  - path: python/python/lancedb/db.py
    symbols: [sanitize_create_table, data_to_reader]
  - path: python/python/lancedb/scannable.py
    symbols: [Scannable, to_scannable, _from_iterable, _from_list]
  - path: python/src/table.rs
    symbols: [add]
  - path: rust/lancedb/src/table/add_data.rs
    symbols: [execute, into_plan, validate_schema, validate_fields]
  - path: rust/lancedb/src/table.rs
    symbols: [add, estimate_write_partitions]
  - path: rust/lancedb/src/data/scannable.rs
    symbols: [estimate_write_partitions]
  - path: rust/lancedb/src/table/datafusion/cast.rs
    symbols: [cast_to_table_schema, build_field_exprs]
  - path: python/python/tests/test_table.py
    symbols: [test_add_subschema, test_add_nullability, test_create_table_recordbatch_iterable, test_create_table_empty_list_with_schema, test_create_table_empty_list_no_schema_error, test_overwrite_json_column_uses_arrow_input_schema]
  - path: python/python/tests/test_db.py
    symbols: [test_create_table_from_iterator_with_mismatched_batches, test_create_table_from_iterator_with_mismatched_list_width]
---

# 表写入口径与数据清洗

## 先讲个场景

一批用户资料可能是脚本里的字典列表，也可能是上游导出的 pandas 表或 Arrow 批次。业务方希望都调用同一个 `table.add(...)`，不在每个调用点手写转换规则。困难在于：这些对象带的信息并不相同。字典只告诉你某列出现了哪些键；DataFrame 带着自身索引，Arrow 自带字段与扩展类型，生成器则在你第一次取值之前连首行都不知道。把它们叫作“都转成表”很容易，但真要保证写进去之后仍查得到固定宽度向量、业务意图中的数值类型和元数据，需要多处配合。

它更像入口的收发规则：哪些数据会被整理，哪些差异注定被拒绝，何时上传的是行而非已认定完成的数据版本。理解它以后，看到某次写入失败就在调用方改类型，而不是凭“客户端能清洗各种数据”就把坏批次塞给存储层。不过，用 `iter(...)` 包起来并不会让所有数据自动变成可重试输入。

<figure class="wiki-viz" data-viz="lancedb-write-normalize-steps" data-kind="step-machine" data-title="任意输入到可扫描批次的规范化推进"></figure>

## 一句话职责

Python 客户端把多种内存、列式与流式输入转换成 Arrow 批次，再按路线补齐向量列、清洗坏向量并核对目标字段，最终交给 Rust 写作器决定缺失列、写入模式与并行分区。它负责入口的形态统一，不是一个独立的清洗服务，也不会无条件修正所有业务错误。

## 机制是什么

### 按入口和目标分区，而不是一套标准化对所有写入通用

建表走 `create_table`，已有表追加走 `add`，覆盖也会重新推理形状。同步表和异步表并非同一个实现外壳的两份拷贝：同步 `add` 调用绑定表，异步 `add` 显式经过 JSON 预处理、读取已有 schema、按模式选择清洗、再调用 `to_scannable`。类型引起的问题有的在 Python 就被拒绝，有的要等绑定或数据层失败后才由异步包装转成 `ValueError`。因此“报错前是否上传了任何数据”不可一概而论。

错误里的“不兼容”指具体路线和字段，不应理解为一条全局规则。例如 `read_consistency_interval`、模式参数和存在即跳过等建表选项属于表管理，不改变单个批次里的取值。当前页只把观察范围放在准备写入的输入上。

### 自动清洗不等于自动推断所有业务类型

输入为字典列表、pandas 数据表、模型列表还是 Arrow 数组，交给的是不同分支。文本到 JSON 列，字节到二进制列，整数到浮点列，都会根据上下文有专门的步骤。`on_bad_vectors` 默认是 `"error"`，可选 `"drop"`、`"fill"`、`"null"`；`fill_value` 默认是 `0.0`，只在填充策略下有意义。它不是 `"dropna"` 总开关，更不会替你改变脏行里其他标志列的取值。

对于已有表的普通追加，输入可以少一列，甚至整份批次只带一部分业务列。但是多一列、非空目标列缺失或有不能转换的取值，不能由“客户端清洗”四个字概括成会被自动修正。要求是全有全无式时才适合把入口当成校验关口；如果只把少量字段视为不变量，其余字段由送达方允许变宽，就必须先有显式 schema 和写入约定。

## 数据结构长什么样

第一层是 Arrow 读出的形状。`_into_pyarrow_reader` 返回 `pa.RecordBatchReader`，有自己的 schema；不是带元数据的普通二维表。它可以因需要懒生成批次，也可以被当作一次性来源。`_iterator_to_reader` 会先 `next` 出第一项，第一项转换后成为这一路流的 schema。后面的项先读成完整表再逐批交出；字段不完全相同时先尝试按第一项 cast，如果类型或宽度不兼容，抛出的消息会同时包含期望与实际 schema。可见该结构是在维护跨批一致性，而非在求一个“最宽松”的公共类型。

第二层是 `_sanitize_data` 的四个可变操作阶段。它保留 `data`、`target_schema`、`metadata`、`on_bad_vectors`、`fill_value` 这些入口信息，还有两个关键字分支 `allow_subschema` 与 `overwrite_schema`。运行后并非把原始对象修好再返回，而是返回新的 reader。数据列、向量处理后的 shape 与最终目标 schema 互相牵制，所以处理坏向量的位置在强制转换成固定向量宽之前。把不同形状的数组都先 cast 成同一种 `FixedSizeList`，既有宽度限制也难保留用于判断异常分量和父级空值的信息。

第三层是原生写入的 `AddDataBuilder` 与 `PreprocessingOutput`。前者记录数据、模式、可选写入并行度、进度、NaN 策略和重试预算；`into_plan` 得到计划、`overwrite`、`rescannable`、写选项、`tracker` 和写入模式等字段。进度用的 `WriteProgressTracker` 统计的任务数是分区数，别把分区数当成总文件个数或行数。`Scannable` 的 `schema`、`num_rows`、`reader` 和 `rescannable` 则保留了分发时的能力。Reader 和 Scanner 被标记为不可重复扫描；Arrow 表或批次可重造 reader；迭代器分析后不自称可重扫。这个区别通知重试决策，并不替一次性的上游改变语义。

还要把三个不同时间点的内容分开持有。入口的 Python 字典仍是用户对象；`_iterator_to_reader` 替后续批次做的 cast 或向量清理生成的是流向下一层的数组；仓库中的已读行属于某个已经提交的版本。临时补全一列为 `None`、把向量某个分量填为零、把文档转成带扩展标记的字符串，都是不同的信息通道。列名和类型记录在 schema，单行值单独编码，表级统一附加信息则在元数据中。读清这三处，才能判断是整表形状变化、单行改值，还是只是适配器换了一种读取表示。

<figure class="wiki-viz" data-viz="lancedb-write-input-matrix" data-kind="matrix-grid" data-title="输入种类与是否需要显式 schema 的对应矩阵"></figure>

下面举例中的对象值只用于解释，不是报告实测吞吐。实际返回 `AddResult` 中主要是表的版本，而非请求行数的审计报告。一个批次若在客户端被“丢弃坏向量”，上游输入总行数不必等于新增可见行数；若被填充，行数可以保留，但向量内容和搜索行为改变。表版本与错误是否出现、清洗事项是否发生，是两个不同层面的观测。

## 怎么实现的

### 分派：入口用目标约束缩小检查范围

`_into_pyarrow_reader` 先处理可选 Hugging Face 数据集，然后是 `LanceModel` 和 dict。单个 dict 会被明确要求放进列表；单个模型也同样不应被当作一行。空列表若有 schema，可由 `pa.Table.from_pylist([], schema=...)` 生成读器；空列表缺 schema 则拒绝。对普通列表先看首项，首项是模型时转换为模型字典并保留其模型 schema；首项是 `RecordBatch` 时作为一个批列表处理。不要再叠加把单批误解为空批的判断。

Arrow `Table`、`RecordBatch`、`RecordBatchReader`、数据集与扫描器各取对应入口。Lance 数据集和一般 Arrow 数据集取扫描器，Polars 的 DataFrame 与 LazyFrame 则明确区分要不要 `collect`。其余非字符串可迭代对象落入 `_iterator_to_reader`。逐字字符串不能按字符拆成一行行数据，这是类型识别的保护。字典列表虽然能由 pyarrow 推类型，却不是每一次建表都与既有表使用同一路径。空输入与只有列名而没有肉眼可见数据的情形也要分开。

首项本身若是容器或模型，要由共用转换函数变成带 schema 的值。当前异步 `add` 为迭代器问题做了额外工作：它通过 `asyncio.to_thread` 调扫描器化和若干清洗段，因为窥看迭代器可能调用同步查询而调度回原事件循环。阻塞到事件循环上会形成一个等待自己的环。改动入口时，清理协程与依赖线程转换的顺序不能随意调换。

### 在 Schema 上：缺列、增列与子 schema 不是同一个决定

`_cast_to_target_schema` 先看到输入也可变速提交。这里没有把 schema 不同自动解释为新增列。`_align_field_types` 以输入字段为序，按名字找目标字段；目标没有输入出现的名字便报错。它不额外重排成目标顺序，因为代码明确说明 Lance 按字段名字匹配，`pa.Table.cast` 反而会要求顺序。于是目标多一个可选列时，`_align_field_types` 并不先给输入补列；后续会依据 `allow_subschema` 保留哪些目标列和是否报列数不符。

`allow_subschema=True` 时，`_infer_subschema` 保留输入提供的字段，并按目标参考字段定义嵌套结构。它只允许输入字段少于或等于目标，不接受多出来的字段。普通追加约束是少数带数据列的输入，非空字段缺失也不能靠补空值过关。测试 `test_add_subschema` 先用明确 schema 建表，其中 `price` 非空；省略它追加失败，经 `alter_columns` 改为可空后再追加，结果中旧行新列取 `None`。测试 `test_add_nullability` 则区分输入声明可空但本次确实没有空值，与本次真的写入空值；去掉“可空标注”本身不代表想清掉已有值，但物理空值是否可接受由存储约束决定。

没有出现、也没有补齐的目标字段，不应该在叙述中画成客户端“先给每一行插 `None`”。Python 的投影与原生 `cast_to_table_schema` 以目标字段为参照，输入不提供的列直接跳过，由存储层承接缺失列。这样不会在入口无谓地膨胀读入行；但“非空”仍不能被布置为默认全填。可空和丢弃是两种不同操作：后者改变可见行数，前者只是在指定行的指定列放置空值。

<figure class="wiki-viz" data-viz="lancedb-write-schema-branches" data-kind="flow-chart" data-title="列缺失与类型不兼容时的补齐或拒绝分叉"></figure>

### 比较字段：小字段可以放宽，专属格式要有专属转换

`_align_field` 面对已有数值、字符串或别的目标类型时，先给输入字段套上目标类型，真正的值转换交给隐式 `pa.Table.cast` 或 Rust 侧的转换表达式。比如输入值适合作为更宽的数值或能转成字符串，会由 cast 判断能否接受；相反，动态字符串不能因为“清洗”二字就被当数字。测试 `test_add_with_integer_embeddings_preserves_casting` 覆盖整数向量表示与转换，表明向量入口也被纳入实际向量语义。`test_overwrite_json_column_uses_arrow_input_schema` 则指向覆盖路线，旧的 JSON 存储声明并不必然左右新输入形状。

嵌套类型不能只按外层名字处理。结构体递归对齐已有子字段，并且允许只提供部分孩子的形状，稍后的 `build_field_exprs` 在 Rust 侧构造字段访问和 `named_struct` 输出。列表和 map 容器依照目标孩子位置对齐，孩子改名采用目标名；但注意，对应接口并没有因为对齐就承诺任意列表可以成为固定向量。固定宽度只在目标输出和向量清洗组成的状态允许时保留。对于父节点为空的复杂祖先和必需孩子，Rust 的 `restore_struct_validity` 还把上级有效性移回结构体，防止孩子有遮蔽时丢失“整条是空”的含义。

JSON 的目标扩展名有两条保护：存储端是 `lance.json`，写入端可能需要 `arrow.json` 的明确标注。Python 如果看到目标扩展名 `lance.json`，就不会把原始 JSON 文本字节简单换成 JSONB 存储字节冒充已经被解析编码。普通 JSON 文本会按文本存储类型得到合适的写标签，而 dict 到 JSON 的 `_serialize_json_values` 在更早阶段解释为合法文本。类似地，blob v2 的判别不是把任何 struct 都接受，struct 中要有 `data` 或 `uri`，外部描述符不自动等于正文。有些二进制结构要在 Rust 按目标布局处理，Python 的 `_align_field` 因而保留源布局，不抢先在 Arrow 层丢掉目标需要的字段信息。

### 向量规则在原生 extra 之前生效

`_handle_bad_vectors` 先找本路线应处理的向量列，实际操作每个可处理向量而不是强行覆盖全部列表列。名字带向量提示、注册的 embedding 函数列、足够宽的定长浮点数组等条件均参与识别；目标 schema 或显式维度会约束期望宽度。整条向量为空的父行与向量的某个分量为空有区别。`"fill"` 按 `fill_value` 填可处理的坏分量，`"drop"` 面对可用维度信息移除坏向量对象，`"null"` 把受处理对象改空；默认仍把会破坏有效性的坏向量报错退出。

推断维度看的不是“第一个数组长度”，而是保留首条有行的批次里最常见的列表宽度。全为空列表的列没有可用典型宽度，就不猜定宽。`pending_dims` 是先维度未知时后续锁定的安排；前面的批次若被策略丢弃，仍有行才能抬头看后续批。Python 先做此清洁再用结构 schema，原生 `reject_nan_vectors` 在追加计划中还有独立的 NaN 检查。NaN 策略的包装映射传的是错误或保留，不能把 Python 的 `on_bad_vectors` 四种模式误说成 Rust 写入器也有四种相同枚举。

### 计算出的列：缺向量可以被生成，但不等于能改写已有向量列

`_append_vector_columns` 从合并后的 schema 元数据或调用方给定的 embedding 元数据获取配置。在输出形状上缺向量列时添加；每批遇到缺列或整列为空时才对源文本调用对应函数。函数返回的列先按向量期望宽度校验，生成失败、长度不同等会被标记成该策略可识别的坏向量值；对二进制这类没有按浮点坏向量规则修复的列，也不把异常标记伪装成有效向量。生成列和后面坏向量处理因此是连续两环，而不是先假定模型输出完美。

只有某列按配置缺向量时才推理，不意味着全表任意列都自动生成。源文本列缺失、输出类型不可接受或函数调用永久失败，仍有错误路径。`compute_source_embeddings_with_retry` 是函数封装重试，写入重试和模型重试各有时机；即使可以重新计算，也不能把不完整消费或半路提交的批次当作写成功。注册、信任与嵌入的复用规则另见前序页；这里只使用已经允许的清洗配置。

### 上传边界不是一条同步队列

同步 `Table.add` 经 `LOOP.run` 调绑定 `Table.add`。绑定先创建 `AddDataBuilder`，把模式映射成 `Append` 或 `Overwrite`，带入外部 blob 开关、重试、并行度，再把进度回调转换成字典或兼容进度条对象。执行绑定异步任务时，写作器先检查写模式对应约束、是否可变、字段能否写。覆盖可能跳过追加前预先检查，让计算列声明另受检查；追加不可直接改动计算声明。计划层再套入源、cast 与可选 NaN 拒绝，业务字段中错误的类型和政策最终有各自位置。

原生 `Table.add` 在生成计划前决定写入分区数。未指定时它先窥看首批，`estimate_write_partitions` 按样本内存字节估算每行大小，目标约每分区一百万行或六十四兆字节，以两者较大需求为准，受可用计算核心数上限约束。样本为零或没取得首项时取一；总行数无提示时把样本行数当估计依据。该数是估算，不是全量精确大小。分区大于一时用 `RoundRobinBatch` 分流，多任务调用 `InsertExec.execute` 并消费流；之后读本次提交的 manifest 版本返回 `AddResult`。并行度为零在 builder 的 `execute` 已经被拒绝，远程路径对 multipart 与重试也有自己的约束，不能把本地分区的说明扩展成所有后端的网络保证。

异步 `AsyncTable.add` 在普通追加且没有启用嵌入元数据及非默认坏向量策略时，并不总会重复整套 Python schema 清洗；它把已有检查及状态交给后续原生流程。若选择覆盖，则更像重建：在异步工作线程中 `sanitize_create_table` 重新推类型，必要时只尽量保留已有 blob v2 声明，再对源列做目标转换。若启用嵌入或接受丢弃、填充、置空，则走 `_sanitize_data` 并允许子 schema。异步的 `_do_merge` 则先拿当前 schema，按 `allow_subschema=True` 清洗，再 `_drop_nullable_primary_key`；不能把普通追加入口的实现原封不动当作合并写入的路径。

## 一次操作里数据怎么变

设想表由 `batch_id`、可空备注、标量数值与固定两维向量组成。调用方给出三个字典，第一条正常；第二条备注缺省；第三条向量里有一个数字为 `NaN`，源字典还有后续尚未拉出的行。默认策略下，入口不会因为最终可以填一个默认值就修正第三条；标量或向量校验会在出错处让正常的结果发布失败。如果选择 `fill`，第三条的两个分量仍占行，坏分量换成指定数值，整批的正常同伴不受这个值替换。如果选择 `drop`，被处理的那条向量对象变空或按对应清洗规则从交付对象中退出；下游看到的行数可能少，不能只加一个字段记录“已清洗”就希望行数自动补回。

对合法追加批次，第一步是从具体类型取得有名字字段和值的批次读器，不是马上把整段来源写到磁盘。第二步依据已有或指定 schema 处理向量、缺失和转换；原有字段按名比较，天性适合数值转换的由 cast 表达。第三步对应的 scannable 保留来源读取能力与已知行数提示，传递到绑定。写作器以当前表 schema 和写模式检查它能检查的内容，之后才分配源流和分区。追加收到的正常批次与覆盖所用的新派出生计划，在是否拿旧表做纵向形状约束等方面不同。

最后一个重要的状态变化发生在提交：分区的输出汇集后，当前 table 保存新 manifest 的版本。此前的版本不因入口本地把 `[NaN, 1.0]` 变 `[0.0, 1.0]` 而改写，旧版本里保留的是当时承诺的历史。新的可见行和数据版本要一起解释，不能把尚未提交的输入当作当前快照可读出来。如果追加包含覆盖式的“重算整个形状”，元数据的替换也可能影响再下一轮读回的字段定义，检查应看当次返回版本，而不是同一个 Python 变量里一直占着的老读者。

一次清洗的观测也要跟着批次前进：首条样本确定流形状，不代表后面每个批次都已是同一变量。旧行补空后再次读取，那些空值可以在查询里看到，但刚写完的本地字典不会自动被就地修改。异步 add 若遇到后台类型失败，Python 包装在某些消息下会把异常类型转换成 `ValueError`；这只是失败接口的收口，不将已经由上游消费出的生成器恢复重放。业务需要保留原文或记录有损耗的条目，应在调用数据库前维持自己的读取清单。

<figure class="wiki-viz" data-viz="lancedb-write-audit-state" data-kind="state-diff" data-title="清洗前后：输入值、旧快照与新写入版本"></figure>

## 关键取舍

- **在入口允许类型转换、有损清洗，是一种接驳策略。** 业务写法能更宽松，但 `fill` 后的向量可能贴近平直或跳跃；下游需要另行记录来源、非有限值与是否触发替换。若对检索质量要求高，宁可默认拒绝或清洗后单独审查，不要因为成功返回版本便认为原值被完整保存。
- **先看首项、并行分区，都比对全部缓存更轻，却限制了重放。** `rescannable` 让原生层有条件重试；写循环消耗生成器时，后续批次仍然只有一次可读机会。生成器若夹杂查询或解码，窥看首项和写入口消费它都属于真实副作用，不能把“由数据库事务回滚”想成自动撤销那些外部步骤。输入首项可以带定宽向量、后面的批次也可只给标量字段，但每个出现在流中的向量宽度必须能对齐最早确定的形状。仅靠迭代器名字或一个任意列名，不能断定整个数据已经 Inference 为向量；最后仍需按该路线的列识别和值规则处理。
- **按名字对齐，保留不同输出声明。** 输入列顺序不同不是错误根源，多了未声明字段才是明确拒绝。存储缺列不急于生成整列空值，保留字段空值和确定缺失的语义边界；这种分层要求调试时分别看 Python 投影、绑定层和存储层，不能用一处遮住其他出错点。

## 边界与常见误解

- **不是 Arrow 的 `from_pylist` 包一层就算清洗。** 已有表追加涉及模式约束，自动向量列涉及元数据和重试，提前 JSON/blob 处理也保护写入需要的形状。列缺失在很多路线可由存储处理，非空列无法填值，新增未声明列不是子 schema。默认普通追加和异步特殊分支的清洗时机也不相同。
- **不是每个迭代器都先完全缓冲。** 转换首项后以读器流式交出，只是逐项转换会把项目转成表并读取。若产出一大块 pandas 数据，那一项自身读出多少受其现有转换方式约束；不要把文本里的“分批下载”说成实现里已自动切成最优块。另记 `to_scannable` 的 `_from_iterable` 和 `_iterator_to_reader` 是不同的适配入口。
- **不是可空就一定能塞 `None`，也更不是一次启动即授权无限清洗。** 策略与目标字段、默认错误处理一起决定何种输入进入交付。向量清洗不全面接管非向量列表列；混合的定宽列表名字不叫向量也是范围问题。生成模型值与把原始向量改成幂等补值不应对外界写作同一来源。
- **不是所有写入模式共用一条快路径。** 覆盖在异步入口重新推理并保留适用 blob 声明；普通追加在未触发特殊清洗条件时可直接先送入 Arrow 适配。合并还允许子 schema 并处理主键标记。见到一种模式拒绝，只能证明该路径如此。

## 源码落点

- [Python 表写清洗与适配](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/table.py)：`_into_pyarrow_reader`、`_iterator_to_reader`、`_sanitize_data`、`_cast_to_target_schema`、`sanitize_create_table`。
- [Python 向量、JSON、blob 预处理](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/table.py)：`_infer_target_schema`、`_find_vector_columns`、`_handle_bad_vectors`、`_append_vector_columns`。
- [可扫描源适配](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/scannable.py)、[绑定 add](https://github.com/lancedb/lancedb/blob/main/python/src/table.rs)、[原生写入计划](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/add_data.rs)。
- [写入分区估算](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/data/scannable.rs)、[Rust 投影与类型展开](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/datafusion/cast.rs)。
- [子 schema 与可空列测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_table.py)、[迭代器形状测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_db.py)。

## 参考

- [Apache Arrow：Table 与批次转换](https://arrow.apache.org/docs/python/data.html)：字段类型、schema 与 reader 的背景；具体转换能力还取决于安装版本。
- [Apache Arrow：Fixed-size list 类型](https://arrow.apache.org/docs/format/Columnar.html#fixed-size-list-layout)：为什么固定向量宽度是结构信息而非一次运行时推断的随意提示。
- [Apache Arrow：Parquet 的 JSON 扩展类型](https://arrow.apache.org/docs/format/Columnar.html#json-extension-type)：存储格式与逻辑文本类型之间的背景分别。

## 与主核 / AI 的关系

面向问答的入库目录通常同时携带原文、编号与向量。“自动清洗”可缓解某种格式脏输入，但不能建立检索证据的追溯性：替换后的数值已经不等于原始嵌入，丢掉一行的向量后也不能默认重新计算就能得到相同内容。入库适配层应把是否调用默认策略、是否启用填充、到底交付多少行以及来源身份留下独立记录，再由主核在查询时按版本组织证据。对原内容需要保留的应用不妨用严格模式，让接受不了的输入留在待处理侧。
