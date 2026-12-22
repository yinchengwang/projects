---
project: lancedb
feature: wal-pk-fusion-rte-primary-key-fallback
title: WAL-PK-FUSION：RTE 表混合检索的主键兜底
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/query/wal_fusion.rs
    symbols: [with_pk_fallback, PkFusion, pk_columns, pk_columns_to_inject, inject_pk_columns, stamp_surrogate_row_ids, PkFusionMemory, is_wal_row_id_refusal]
  - path: rust/lancedb/src/query.rs
    symbols: [VectorQuery, execute_hybrid, run_hybrid]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [test_hybrid_falls_back_to_the_primary_key_when_row_id_is_refused, test_hybrid_remembers_the_refusal, test_hybrid_with_no_matches_returns_an_empty_result, test_hybrid_on_a_base_table_sends_no_extra_requests, test_hybrid_does_not_fall_back_when_the_caller_asked_for_row_id]
  - path: rust/lancedb/src/table.rs
    symbols: [BaseTable, hybrid_pk_fusion_learned, note_hybrid_pk_fusion]
  - path: python/python/lancedb/_wal_hybrid.py
    symbols: [_pk_columns, _stamp_surrogate_row_ids, PkFusion, pk_fusion_learned, _check_refusal, with_pk_fallback]
---

# WAL-PK-FUSION：RTE 表混合检索的主键兜底

## 先讲个场景

用户给一个持续写入的实时表加上向量列和全文索引，然后发起一次混合查询：一条腿找「充电器一夜掉电」的精确词，另一条腿找「待机续航不足」的相似段落。两条腿分别召回，再要按同一条业务记录合并分数。在普通表里，合并的钥匙是扫描器给出的 `_rowid`。但实时层刚写入的记录没有稳定行号，服务端在规划之前就拒绝了带 `with_row_id` 的请求。

此时不该让整个功能不可用。业务记录本身有一组被声明为主键的字段，字符串、整数或复合键都可以。两路只要按同一套规则把主键翻译成临时的整数编号，就能在下游去重与重排时充当行标识。本页从客户端接到拒绝说起，一直讲到临时列如何在返回前被摘掉；服务端为何生成这个拒绝、LSM 层怎样扫描，是仓外 Lance 内核的边界。

## 一句话职责

`wal_fusion` 在 RTE 表无法返回原生行标识时，为两路混合查询的主键列补投影、按位置读取复合主键、用 `RowConverter` 编码成可比较的键字节，再在一次融合内映射为递增 `UInt64` 并写入 `_rowid` 列，让既有重排器不必改动；成功后把这些合成列从返回中剥离。它只在已开始的带 `_rowid` 请求得到特定拒绝后启用，不改变底层存储或给写路径生成真正的行号。

## 机制是什么

### 先走原路，被拒才知道

`execute_hybrid` 调用 `wal_fusion::with_pk_fallback(self, |pk_fusion| self.run_hybrid(pk_fusion, options.clone()))`。首次没有 `pk_fusion`，`run_hybrid` 仍是原路径：给两条腿各加 `with_row_id`。如果远端返回的错误文本包含 `"does not support with_row_id"`，且调用方未显式要求输出 `_rowid`，客户端记住拒绝并重新以 `Some(PkFusion)` 走同一入口。不是每次先查询表类型，也没有为探测另发一轮请求。

<figure class="wiki-viz" data-viz="lancedb-walpk-refusal-fork" data-kind="flow-chart" data-title="服务端拒绝返回行标识后的回退分叉"></figure>

### 让主键成为临时行号

`PkFusion` 记两组名字：声明为复合主键、按键位置排列的 `columns`，以及调用方未请求而需要补取的 `injected`。`prepare_leg` 用投影补键，而不是修改业务表。两路数据凑齐后，`stamp` 在向量路在前、全文路在后的顺序下调用 `stamp_surrogate_row_ids`。它用一张本次查询专属的字节键表给首次见到的键分配编号，再把该编号写到 `_rowid` 列，供 RRF、重排器及合并共用。

<figure class="wiki-viz" data-viz="lancedb-walpk-surrogate-relate" data-kind="graph-relate" data-title="主键元组到代理行标识的编码映射"></figure>

### 用同一标识，不等于返回同一列

原生标识由扫描器持有，代理号只对一次编译调用内有意义。两条路对共享的业务主键映射到同一个数；同一个键在一路重复出现也取同一编号。`strip` 删除合成 `_rowid` 与为本次查询注入的键，所以普通返回里看不到这两列，也看不到它们作为排序依据的全过程。若调用方本来点名要 `_rowid`，拒绝会变成明确的 `NotSupported`，绝不把合成号冒充原生的直接交付。

<figure class="wiki-viz" data-viz="lancedb-walpk-result-diff" data-kind="state-diff" data-title="真实行标识与代理标识：去重键换了，业务集合不换"></figure>

## 数据结构长什么样

`PkFusion` 只有 `columns: Vec<String>` 与 `injected: Vec<String>`，生命周期属于本次查询调度。前者是密钥的字段顺序，后者是需要恢复的投影名单。`prepare_leg(&self, select: &mut Select)` 后续还要读，所以只有 `stamp` 和 `strip` 需要对批次作变换。`Select` 可能是 `All`、`Columns`、`Dynamic` 或 `Expr`，缺失键以列名追加，动态投影填同名表达式对，`Expr` 中填 `col(&pk)` 身份表达式，保留表达式查询的形状。`_rowid` 不在主键声明中，靠的是 Arrow schema 上的 `LANCE_UNENFORCED_PRIMARY_KEY` 与 `LANCE_UNENFORCED_PRIMARY_KEY_POSITION` 字段元数据认定；不是把名字像 `id` 的任意列猜作主键。

`stamp_surrogate_row_ids` 接收 `&mut [RecordBatch]` 与 `&[String]`。对首个非空批次才按各键列的数据类型构造一次 `RowConverter`；随后每个非空批把键列经 `convert_columns` 转为可比较的 `OwnedRow` 字节序列。`ids: HashMap<Vec<u8>, u64>` 是这整次调用共享的表，重复键拿到旧号，新键取 `ids.len()`。键列取成能同时表示列位置与类型长度信息的编码，再转为 `Vec<u8>` 入表，并非把键值用连接符拼成一个字符串。每批原有 `_rowid`（空洞的两路可能由 `query_schemas` 和过）先被剥下，再以 `Field::new(ROW_ID, DataType::UInt64, false)` 的可空 false 数值列装回去。空批不读取缺失的主键，直接产出空 `UInt64Array`。

一次融合提交给重排器的仍是按业务字段和指标列组织的有序批次，只多出合成的连接列。如果摘要列本来叫 `id`，`injected` 不放它，用户仍要看自己的列；若它本来就是用户所选字段，注入与否不会改变列语义，也不会在剥离时误删。如果请求是表达式投影，则额外身份表达式同样有输出名，推导出相同字节键，返回前可被准确归还。所谓归还名单是本次派生的账本，不是所有含相同名字的列都该删；用户全选时没有额外清单。字段类型决定键字节格式，同一列虽可能经过 Arrow 类型检查，却不会被转换成 JSON 摊平结构，亦不通过文本长度模拟整型；复合键由逐位置有类型边界的信息整体区分。

`PkFusionMemory(Mutex<Option<Instant>>)` 是远端表的记忆：`note` 记开始时间，`learned` 检查所记时间经过是否小于 `MEMORY_TTL` 的三十秒，`forget` 清空。`BaseTable` 默认 `hybrid_pk_fusion_learned` 返回 `false`、`note_hybrid_pk_fusion` 为空，远端表才把请求转发到自身记忆。强制默认值可以理解为默认表仍优先按原路径请求；自定义表不记成人人需要分享的全局状态，记忆也不存主键名、扫描结果或实际行号。

## 怎么实现的

### 一、入口只包装原执行，不改吸收噪声的监督逻辑

`with_pk_fallback` 的闭包参数 `F: Fn(Option<PkFusion>) -> Fut` 让原路径和降级路径共享 `run_hybrid`，避免维护两套分路调度。`run(None)` 必须按原生 `_rowid` 拼两路，`run(Some(fusion))` 必须让两路改用这一份融合规则。初始路径不检查 `use_rte` 是真是假，直接发原生请求；响应若不属于语义允许的回退，错误不重试也不写记忆。这与在远端查询上静默重写所有 400 不同，只有字符串特征的匹配才利用那次已知拒绝。调用方显式 `with_row_id()` 在错误分支转换错误，句意如「新层没有稳定行标识，融合依赖的号来自主键」。

### 二、错误文本是接口，不等于错误码规范

拒绝常量 `WAL_ROW_ID_REFUSAL` 写的是通用 400 体能识别的稳定句子，源码注释说开放版扫描器与托管路径都会在原文提供同一句。客户端匹配失败风险如果发生，就是回退不再触发而直接把拒绝抛出来；不会悄悄把错误向量当命中。这里对内核的承诺仅是消息子串，不能推出任何 Lance 事务或扫描版本。`wal_row_id_unsupported` 把这种拒绝转成可读的 `Error::NotSupported`：解释临时号来自主键，并提示只读的 `set use_rte(false)` 排除了未压实 RTE 数据。

### 三、记忆决定第二次谁先走

`with_pk_fallback` 首先判断 `request.base.use_rte != Some(false)` 且父表已经学习。成立时跳过带 `_rowid` 的尝试，进入 `PkFusion::resolve`，然后再跑一次两路。`resolve` 自己再次检查用户是否要原生标识；若另一个线程、另一查询刚把记忆置上，早拒绝也在原路径前覆盖。记忆意在省掉后续请求目的一样的拒绝，而不是对服务端强制探查新能力。远端挂的是每个表实例一份 `PkFusionMemory`，一旦远端写选项卡通过本句柄操作而可能移除，现有实现还有 `forget` 调用入口；到期本身不查服务端，也不无限期假设谱系退化。

### 四、预想与事后的两条路，最终同一边界

用户要 `_rowid` 的初始化错误在收到服务端前就已经可确定，因此 `resolve` 开头也做检查，使已记忆分支不会在知道语境不符时继续建键表。正常的代理表假定仍能读取主表，源码注释指出新旧切换可能留下短时间仍用键直接读取的窗口，因此不是强一致的能力缓存；这种路径是有效表读取，仍适于返回既有主表记录。构造器若把 `use_rte(false)` 置清，无法由客户端决定服务端是否仍拒绝，回退入口本身可重新走原生探测。此开关对执行后方语义由其原有路由实现，不用读成本页的三十秒记忆来推断。并发请求可能先的已学标记和后到的初见时拒绝，各自最终走有效变体，不能把一次查询内的可变批次当共享写状态。

### 五、获得 key 不靠再打开表

`PkFusion::resolve` 读 `query.parent.schema().await?`，源码相信表由于自身需求所提供的 schema 缓存，免除一轮额外查询。`pk_columns(&schema)` 取每个顶层 `Field` 的字段 metadata：先解析作为 1 起始位置的 `LANCE_UNENFORCED_PRIMARY_KEY_POSITION`；解析为空或不是数值时再看旧式布尔 `LANCE_UNENFORCED_PRIMARY_KEY` 是否真值，真值为位置零。元组装成四元组后排序，显式位置由小的在先，没有位置时排在最后并保声明索引。它返回名字列表，而非运行 SQL 的 `SHOW`、也不测数据唯一性。`unenforced` 说明种子承诺不是 enforced 唯一约束；若真实表中出现相同键的多条互异行，这个回退会按相等键合一，这一限制不因其在客户端构造就当然可避免。

### 六、远端通过 describe 也能读到键声明

原生 Lance 数据集能直接访问 Lance schema 与字段 ID，但 `describe` 回来的可能只是 Arrow schema。两条路径都靠同一标记的顺序约定。复合键的排序保证与 Lance 一致：有位置标记者按其数值，遗漏位置而只带旧式布尔标记者按声明顺序。Python 镜像 `_pk_columns` 也使用这些字段的字节字符串键并按同规则排序，只为直接生成正确的汇总。此解析只针对顶层受限的类型标记；主键支持哪些数据类型不是这段函数枚举出来的，错误精度由 LanceDB 或 Arrow schema 处理。读元数据效能来自失败路径只取表已有 schema，因此不要把它解释成避免任何请求：两路查询自己执行前仍可发生描述缓存预热等逻辑，发生在本模块之外。

### 七、投影修补与输出归还

`pk_columns_to_inject` 比较本次 `select` 是否已经产出 `columns`。全列模式是已经包含全部非系统列，返回空；不同选择种类只从输出名列表过滤缺失项。这是名字级别的判断，不检查询表达式是否把它重命名、不确认值在运行中真能产出。`inject_pk_columns` 对 `Select::Columns` 直接追加缺失名；对 `Select::Dynamic(pairs)` 追加 `(pk.clone(), pk)`；对 `Select::Expr(pairs)` 追加 `crate::expr::col(&pk)` 与目的名；`Select::All` 不额外写。注入时字符串不借用原始合法态，原本已在的键也会在原位置出现。若某个键表达式覆盖了源字段或筛选，应由前述链路自身拒绝，不能从 `injected` 名称推定重写不出错。没有用户要显示这些键时，也绝不需要把键作为最终结果表象公开。

### 8. 建映射：类型、空批和缺键各自处理

`stamp_surrogate_row_ids` 先检查 `pk_columns.is_empty()`；表没有声明键时返回 `InvalidInput`，提示需要 `unenforced primary key` 才能去重。空批次能放过无键结构，是因为 `query_schemas` 给两路皆空时会合成仅分数和行标识，没有行可开展编码；这不是把非空行的缺键合法化。非空时把各字段 `column_by_name` 取齐，拿不到就报告缺的是哪列、这批原有几行。`converter` 延迟初始化并使用首个非空列实际数据类型，不能提前用 schema 处理空 batch 里丢失的业务字段；一旦构造，后续共用。`SortField::new` 的字段类型来自当次批次，没有替业务数据类型做 JSON 字符串转换或浮点量化。两路或单路若同一主键占多行，`or_insert` 等第一个赋号，后面的行复用同一个号，仍需按记录组合实际分数阶段处理。

### 9. 不是每个错误都变成空结果，融合批次仍按原序

错误分支只包住初次 `run(None)`，如扫描、Schema、超时之类的失败直接返给上层。真正 RTE 表但错误已被学会后，客户端不再先发原生请求；若该表又变成不拒绝的表，三十秒内可能一直沿主键，旧助手函数注释说明这种读取在基表仍合法。重点在策略而非保证时序：不需要用首次失败换来的知识去追全链路强一致。`stamp` 的参数顺序是向量在前、全文在后，`merge_results` 拼接也先向量后全文；编号首次见到的规则与第一出现归并一致，序列稳定，不宜把并行调度的时间先后当名次规则。`try_join!` 下的早错可能让只发过一个探针后发起全套重试，mock 对反复探测只声称看到一到两个拒绝。

### 10. 回写旧列、委托重排、剥离返回列

`stamp_surrogate_row_ids` 对每个批先删已有 `_rowid`，再挂编号列；即使各路阶段之前已加入某一有类型 `_rowid` 的占位，它是本次客户端输出，不是服务端标志。之后 `run_hybrid` 入口的 rank 归一化与常用重排器接收的仍是 `ROW_ID`，第三次扩展可按同名查表。`strip(results)` 无条件先删 `_rowid`，什么时候返回都给回退路径剥离，所以不存在无标识用户要的原回退。然后仅对真正还存在的 `injected` 名删列，考虑到重排器可重塑输出，不会为一个被替换掉的字段报错。源名字若既是注入的键又是用户本来选择的键，则由 `pk_columns_to_inject` 的记录来约束：已经产出的名字不纳入本次归还名单，不误删用户的键。请求者本就要求 `_rowid` 已被拒；内部只能临时字段，不承诺代理扩展到原始身份输出。

### 十一、本仓能验证的固定点

wal_fusion 单测对位置标、位置优先、旧布尔与无键给出明确期望；复合键里 `x/1` 与 `y/1` 分得两个编号，不同租户的同 id 不会误并；字符串键比强转入 `u64` 更符合实际。两份只有分数和主键的空系数测试先确认缺键单测与两路空批行为。远端测试分别在带 `_rowid` 的原始请求、带推断主键的第二次尝试和最终 batch 三层观察：第一次拒绝后有两路重试，普通表没有额外探针，第二次起不再次被同一拒绝挡住；所有命中断言都看不到内部列，带 `with_row_id` 收到 `NotSupported` 且无重试。空命中同时拒绝初次带标识却不能凭空生成，合成空批不报编键错。这些测试检验调度可观测段，没实现 Lance 的写日志或承诺不会对后台索引做因果修改。

## 一次操作里数据怎么变

取一个简单过程，首次出现一个 RTE 标志位的远端表：调用方只选 `text`，请求不含 `_rowid` 的布尔要求。最初两路执行请求 `with_row_id`；被服务端拒后，第一次回退先造 `PkFusion`：`columns=["id"]`，因选区未包含它，`injected=["id"]`。`run_hybrid` 改了两条腿的投影放 `id`，并让两路继续有序。此次不再加 `with_row_id`，所以不会触发那个已知拒绝。整批收齐后，拼接、编码、去重都只在内存上的 Arrow 批发生。

若两条腿分别得到 `[id:"a", id:"b"]` 与 `[id:"b", id:"d"]`，从前一向量列表读起，本次 `_rowid` 依次变成 `[0,1]` 与 `[1,3]`。同一 `b` 的分数来自两路但行内分录恒为一类；合并认为 `_rowid=1` 是同一事实，把两份指标按重排器约定变换，而不是按文本名判重。如果主键写成了复合的 `tenant, id`，则按二元组做表键，单取其中某个列相等还不足以合并。返回时 `PkFusion::strip` 先删 `_rowid`，若 `id` 是后加的临时名再删它，只剩用户选择的业务字段；表文件和它原有 feature 配置没有改动。再一次查询若在记忆窗口内，可省掉再次先发的原生请求；映射由新的 `stamp` 调用重新编号，不能把上一版的 `_rowid` 缓存到下一次。中间若调用方通过该表句柄走 `disable_rte`，响应确认后 `PkFusionMemory::forget` 会清掉记忆，以后又走可拒绝的原生路径。另一个句柄的写规格变化没有通知来时，只靠有效时限慢慢退回试探。最后改变场景为两路都没有命中：编号表不出新项，插回的空整型列仍与合成 schema 对齐；若一路全空、另一路匹配，该路仍按实际键造号，并在正常返回中删除。此流程中存在多种模式分支，唯一始终保持的是业务数据不被改写成另一张本地表，融合仍是可观测的中间步骤。若调用了 `disable_rte` 且响应确认后，通过该句柄清掉记忆，以后又走可拒绝的原生路径；另一个句柄的变化只靠时限退回试探。

## 关键取舍

- **先失败才降级。** 常规表的每次查询不付额外探测；代价是一次已知拒绝后需要新发两路，且记忆是短时性的。源码明确标为 stopgap，未要求用户常开兜底开关。
- **用现有重排接口的列名。** 代理号写 `_rowid` 让第三方重排器原本查名字的代码可继续运行；代价是必须在返回前可靠去重剥离，并保持调用方拿不到假的原生 ID 这一契约。
- **主键相等当作同一行的记号。** 不维护旁路映射表，不改变文件，只利用相等比较需求；因此依赖声明的主键能够区分本批的业务记录，而不是从任意列随便取 ID。

## 边界与常见误解

- **兜底只在构建器及 RTE 拒绝这条路径。** 本仓是请求侧代码；未包含 Lance 内核产 LSM、id 返回计划或扫描实现。错误文本重写会让回退停止而错误上抛，属于保守可见失败，不能指望所有表错误被重试。
- **主键不等于强制唯一。** 源码策略的名字是 `unenforced primary key`；`pk_columns` 读现有字段 metadata，不做索引验证。重复键的平行实体会合并视作一候选，业务方如需区分应靠唯一声明与写入约束。
- **代理编号不是稳定行号。** `ids` 每调用一建，只有本次聚合与去重相等可用。不同表、不同查询甚至以不同排序起因读符也可能变化；不存成字节地址，不暴露成可直接寻记录的 API。
- **Python 与 Rust 各保有独立镜像。** Python 有自己的 `_wal_hybrid.py` 调度与 Arrow 实现，Rust 侧为本页调用链。另一些 Python 查询由混合调度、原生执行器决定，辨识分支要用真实入口，不能从共用方法名推断越界。
- **临时键既不是查询版本的证据，也不是结果唯一性的保证。** 两条腿能对齐用等号即可，客户端的计数不同于后端快照编号。并发写入使某次输出可能对应什么版本，以流携带的元数据和底层扫描见证为准；本模块不替它建立新的读取事务或跨路径一致性语义。

## 源码落点

- [回退调度、记忆与主键编码](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query/wal_fusion.rs)：`with_pk_fallback`、`PkFusion::resolve`、`prepare_leg`、`stamp`、`strip`、`stamp_surrogate_row_ids`。
- [两路调用接入](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query.rs)：`VectorQuery::execute_hybrid`、`run_hybrid`。
- [远端拒绝与行为测试](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table.rs)：`test_hybrid_falls_back_to_the_primary_key_when_row_id_is_refused`、`test_hybrid_remembers_the_refusal`、`test_hybrid_on_a_base_table_sends_no_extra_requests`。
- [Python 侧镜像实现](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/_wal_hybrid.py)：`_pk_columns`、`_stamp_surrogate_row_ids`、`PkFusion`、`with_pk_fallback`。

## 参考

- [LanceDB 仓库](https://github.com/lancedb/lancedb)：源码注释说明这是可移除的临时桥接及两条路的重试边界。
- [Arrow RowConverter 交换格式](https://arrow.apache.org/rust/arrow/row/struct.RowConverter.html)：上游将多列值转为可按行比较的编码，本页只按源码使用其接口。
- [混合检索执行与重排器接缝](f54-execute-hybrid-two-leg-merge.md)：两路如何被 Create 及后续按标识合并。
- [全文检索与表函数](f52-fts-table-function-query-json.md)：全文入口与查询包装。
- [RRF 重排器](f56-rrf-reranker.md)：消费排名、按相关度写后验值的具体实现。

## 与主核 / AI 的关系

混合检索是联立关键词与向量检索，把两个检索器都看见的候选归到一条业务实体，Rain或重排只调节列举名次。稳定键改变时，这一层不能让语言模型猜哪两段是同一文档；算法把输入名字与类型转换为可等值比较的号。检索系统设计如开发一句拒用原生 ID 的分布式表，需要如实标注输出 id 的自制性质与有效期、返回投影的业务性，扩展时再考虑 RTE 能原生发送稳定行号时如何一次删掉桥。对普通用户，查询 API 同形是兼容性收益；对审计者，应沿合成、后验与剥离三阶段看结果，而不只检查最终有没有 `_rowid` 一列。
