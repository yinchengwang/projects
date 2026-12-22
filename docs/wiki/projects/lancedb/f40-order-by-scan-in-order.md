---
project: lancedb
feature: order-by-scan-in-order
title: order_by 与 scan_in_order：存储顺序和结果排序是两套契约
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/query.rs
    symbols: [QueryBase, order_by, scan_in_order, QueryRequest, ColumnOrdering, ExecutableQuery, ordered_results]
  - path: rust/lancedb/src/table/query.rs
    symbols: [AnyQuery, canonicalized, validate_scan_in_order, requires_local_namespace_execution, create_plan, configure_scanner, create_scanner_plan, execute_generic_query]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [prepare_query_bodies, apply_query_params]
  - path: rust/lancedb/src/table/query/lsm.rs
    symbols: [reject_unsupported]
---

# order_by 与 scan_in_order：存储顺序和结果排序是两套契约

## 先讲个场景

导出一个数据集，调用方希望不要改变文件中的行次序；另一个页面希望把价格从低到高排列。这两句话都可能被译成“有序”，但不是同一件事。`scan_in_order(true)` 要求底座按数据集存储顺序给出普通行；`order_by` 则接受列和升降序，要求按这些键重排，原来的存储位置不承担排序责任。前者不能靠给每行编号、再按编号排序来冒充，后者也不保证文件原本的邻接关系。签名、分页、比较器以及出错地点，都取决于调用方究竟承诺了哪一种次序。

<figure class="wiki-viz" data-viz="lancedb-ordering-contract-split" data-kind="flow-chart" data-title="存储顺序与显式排序：入口约束与错误分叉"></figure>

还有一条现实数据准备中的场景：把表格按客户分群分组后，为每个群抽固定数量的样本。下游若把这个运行当成可复现的批处理，会发现名单换版本、筛选条件变化乃至并行调度都可能改变入选者。只要求“稳定”还不够，一是要给行一个业务身份，不把存储行号用来辨认用户；二是两者分开，别把调用 order_by(price) 当作恢复文件原来的次序。对上游写出的一份新的快照，可以检查输出批内的条件是否有序；跨运行或跨版本反复使用位置，则需要另外保存文件、版本与业务键的证据。数据库仅返回符合请求的结果，不能用一次碰巧排对的输出替代数据血缘。

## 一句话职责

`order_by` 把排序键交给扫描器做全局排序；`scan_in_order(true)` 要求按 manifest 所确定的存储顺序扫描，不新增排序。两者都是请求字段，却在不同层由入口校验、后端能力检查或扫描器参数兑现，失败不应退化成不同语义的结果。

## 机制是什么

### 同名的“顺序”在传递不同的约束

用户先设 `order_by`，再由 `configure_scanner` 把 `Some(order_by)` 和 `scan_in_order` 原样送到 Lance `Scanner`。在本仓能看到的代码中，本方法是给扫描器设参数，而不是自己拼接一个 DataFusion 排序节点。存储顺序也走扫描器，但 `scan_in_order(true)` 额外关闭标量索引过滤规划。列能比较是排序能力的执行前提；本仓的冲突校验检查的是排序项是否非空，并非当场把每列都拿去做类型测试。列检查交给后续 planner，错误再沿建计划边界返回。

### 有序扫描不承诺少读数据

`true` 不是加速开关。文档明确说关闭旧标量索引计划后，过滤仍在 manifest 顺序扫描的 fragments 上求值，过滤结果不变，却可能读取更多数据。它排除的是一条会改变输出序列的规划路径。还有两条边界：顺序只在当前被扫描的数据集版本上成立；能力不足时必须失败而不是悄悄读别处。这个约定在代码里由 `validate_scan_in_order`、`reject_unsupported`、`apply_query_params` 和命名空间回退各自守护。

## 数据结构长什么样

### 请求里有两个独立字段

`QueryBase` 是共享构造接口；`order_by` 写入 `QueryRequest.order_by: Option<Vec<ColumnOrdering>>`，`scan_in_order` 写入 `QueryRequest.scan_in_order: Option<bool>`。`ColumnOrdering` 是重新导出的 Lance 类型，不是本仓另写的排序描述符。测试与远程序列化显示了三个键：`column_name`、`ascending`、`nulls_first`。因此“升序”之外还带着空值放在哪端的要求。多个键排进一个 Vec，代表一次多列排序配置；带 null 的信息使其并非普通的、只有列名和降序标记的元组列表。

扫描顺序则有两种取值加一个缺失态，缺省 `None` 并不意味着关掉一切排序。`false` 允许后端不保持存储顺序，但又写了非空 `order_by` 时仍按排序要求执行。`true` 明确要求存储顺序，遇到非空排序就报错。空 Vec 是另一个边界：监督冲突的函数用 `is_some_and(|order_by| !order_by.is_empty())` 判定非空，不能将 `Some(vec![])` 当作一定会触发的冲突。远程配置仍将这类显式字段按自己的规则转成数组；不要把本地冲突判据扩张成所有分支都等价。

文件与数据集不再是同一个层次。建一个文件、写一个版本，只确定了某些行的物理位置；`ColumnOrdering` 则描述“当需要按哪些字段排序时如何比较”。它们没有一一对应关系，同一份列存完全可以先按发布日期排序，再按读者评分排序，而磁盘上的邻接关系从不变化。文件中的数据通常连续存储，并不意味着逻辑排序可以跳过比较。对应用而言，业务键有含义，存储地址只说明位于某处；如果按价格排序得到的最低值所在行反复更新，它仍可能属于同一原始片段，只是这次比较把它排到了前面。

排序键向量既保存字段名，也保存方向和空值规则。升序与降序决定两个不同键值时谁在前；`nulls_first` 还区分是否存在缺失值。只有说“按价格排”，却没有指定这些部分，跨语言绑定或后端默认就可能造成争议。本仓把 `ColumnOrdering` 重导出作为排序项类型，用户不需要自己写一种比较器；它也未把整张结果的元数据拼成另一个容器。结果最终仍是 Arrow 批次，排序项活跃在请求与规划之间，而不是随每行一起持久化。

这样的分界解释了空排序数组：没有要比较的列，它的含义不能冒充“按文件顺序扫描”。也存在只关心集合的消费方，得分相同的两行互换仍是一样有用的推荐结果；这时允许后端少做一些排序，让调用者尽快开始计算特征。相反，若某个模型已经训练到把第一批输入视为高优先级，就不能把这种自由误当作稳定的交付协议。

<figure class="wiki-viz" data-viz="lancedb-ordering-result-batches" data-kind="state-diff" data-title="不为下游提供隐式顺序：存储批次与排序配置的差别"></figure>

### 另一个同名字段是结果投递顺序

`QueryRequest.ordered_results` 与 `scan_in_order` 并存。前者由 `ordered_results` 构造方法设值，控制向量与全文本等结果是否需要按排名交付；后者规定普通扫描的存储顺序。`AnyQuery::canonicalized` 会视独立搜索、重排器、非零 offset 和非空排序键而定出结果投递约束。它不会把该布尔值写进 `scan_in_order`。这就是设计上不把“有序”压缩成一个标量的原因：得分的顺序、列的排序和文件的存储安排是三种不同对象。

## 怎么实现的

### 先在入口分开，再带到同一个计划器

`order_by` 只存字段；`scan_in_order` 也只写 `Some(ordered)`。它们在 `create_plan` 被消费：先 canonicalize，再 `validate_scan_in_order`，然后检查普通查询的 take、确认 RTE 路径，最后为本地扫描器设参数。`execute_query` 还会先做一次规范化并决定是否走命名空间下推。两条路径最后都汇合到 `execute_generic_query` 或相应的执行入口；`execute_with_metadata` 的早段也调用 `validate_scan_in_order`，不是只有常规流式读取才检查。`analyze_query_plan` 同样先走 `create_plan`，所以错误可以出现在真正取结果之前。

### 校验的顺序决定谁先解释拒绝

`validate_scan_in_order` 对 `Some(true)` 以外的情形直接返回。对向量或带全文搜索、重排器、归一化设置的查询，先抛出“only supported for ordinary scans”；接着才是非空 `order_by` 的冲突；再检查 `has_take()`。对一个已经要求排名又要求排列的复合查询，用户先看到的是 ranked 分支，而不是通用的互斥提示。这项检查不会以偷偷清除某个字段来解决。去掉排序能保留存储顺序，去掉强制有序才允许排序；调用方需要明确选择而不是让默认规则替其决定。

### 给扫描器的是配置，不是一条本地排序捷径

普通排序、排名搜索、全表扫描共用 `Scanner` 接线。`configure_scanner` 将 `ordered_results`、limit/offset、投影、过滤、全文条件、refine、距离、评分列等到具体 setter；最后才移交 `order_by` 与 `scan_in_order`。移交后 `create_scanner_plan` 调用 `scanner.create_plan()`，再由本仓做 ANN 分支归一化。Lance 内核决定如何生成扫描器；这份源码只证明配置到达何处、报错发生在何处。不能由本仓的“没有手写 SortExec”断言底层始终不存在排序算子，也不能据此承诺 spill、稳定排序、null 比较细则或内存上界。

<figure class="wiki-viz" data-viz="lancedb-ordering-planner-trace" data-kind="trace-path" data-title="一次带排序查询穿过请求、规划、扫描器与返回流的落点"></figure>

### `scan_in_order(true)` 会改变过滤策略

`configure_scanner` 收到 `scan_in_order` 后调用 `scanner.scan_in_order(scan_in_order)`。若为真，本仓接着调用 `scanner.use_scalar_index(false)`。这是代码明写的拦截点：旧标量索引的过滤计划可能把物化的索引行与未索引 fragments 合并成不同次序；关掉它，过滤退回按所需存储顺序求值。它没有把每张表的所有索引删掉，也不代表向量检索可以改为有序扫描。预过滤和标量索引选取虽然功能相邻，仍是不同的扫描配置。

### 默认扫描、显式关闭与普通排序

不设 `scan_in_order` 时，扫描器保留后端默认路径；本仓代码特别提示的一条规则是：带标量索引过滤的默认扫描可能改变 manifest 顺序。`scan_in_order(false)` 允许后端保持不保序的扫描，不会将已有的 `order_by` 强行抹掉。`ordered_results(false)` 则专用于排名投递，不是这里的存储顺序开关；非空 `order_by`、分页或排名依赖操作仍可取优先级。把这三种开关都叫 `ordered`，就很容易在给分页降延迟时错改了用户排序。

### RTE 读层不接受两种写法

RTE 表可能默认把读请求交给 LSM 扫描器，底层暴露的是 `_rowaddr`，不是可复用的基准表 `_rowid`。`reject_unsupported` 在此层对 `query.base.order_by.is_some()` 返回 `NotSupported`，对 `scan_in_order == Some(true)` 也明确说 LSM 不保留 base manifest order。注意前者检查的是字段存在而非非空，和普通扫描的冲突检查口径不同。用 `use_rte(false)` 只读基准表是源码给出的出路；那条路会省略未压缩的 RTE 数据。直接让上层静默回退，会看起来成功而数据不全。

### 命名空间下推需要知道排序是定值的一部分

`requires_local_namespace_execution` 看见非空 `order_by` 或 `scan_in_order == Some(true)`，就要求本地执行；注释解释下推请求不能表达这些字段，丢掉排序会改变 top-K 的行，丢掉顺序则失去保证。普通扫描 `scan_in_order(false)` 不等于一定下推：查询分支还可能有其他要求客户端执行的条件。普通排序到本地后仍需要嵌入式存储可读。这里回退的是整个查询的执行责任，不是由客户端自行拼一个排序补丁，更不是把未排序结果默认当作最终答案。

### 企业版远端：只接受它能表达的契约

`prepare_query_bodies` 先规范化请求，再调用 `apply_query_params`。远端在构造 body 时事先检查 `scan_in_order == Some(true)`，返回 `NotSupported`，提示企业版不支持存储顺序扫描。远程表不会偷偷发给服务端一个不受支持的 `scan_in_order`。普通 `order_by` 则在存在时编成 JSON 数组，逐项送出名称、方向与空值顺序。服务端接收这些键并不等同于客户端已经验证服务端索引计划；本地的 `Scanner` 调用链不能替代远端对排序语义和内存代价的说明。

### 收集流只负责交付，不补造约束

`execute_generic_query` 拿到计划后执行，再经 `MaxBatchLengthStream` 拆批，有 timeout 则再包超时流。本仓这一层没有参照某种键重新排序，也没有把所有流合并成一张单批表。`ordered_results` 的文档说同一批选定行和分数在 false 时可以用任意顺序交付。A → B → C 分三批排好和分三批按 A → B → C 产出，并不是同一项字节流契约；后者还包含读取、完成和中止时各类事件的兼容问题。内部计划能表示完整结果顺序，不等于外层 IPC 帧顺序自动成为跨语言的排序保证。本页只据此约束本仓暴露的承诺，不宣称拆批、网络或对象存储带来的最坏情况已被排序器消除。

## 一次操作里数据怎么变

普通扫描先有当前数据集的物理行，扫描器按 manifest 所指存储次序选取输出行。这里说的是扫描器给出的正常行顺序，不是某个网络缓存会把你看到的片放在前面。筛选即使已经发生，也不自动重排剩余行；`scan_in_order(true)` 把标量索引过滤计划关上后，未通过过滤的行仍被条件排除，输出行的邻接关系可以因此缺少被淘汰的行。不同分片可各自产出一批数据，跨批次到达先后由执行引擎与流消费决定。因此应用不能从“第 i 个 `RecordBatch` 到达”推断第 i 个存储片段；需要连续行项目时也要在明确已经保序的流范围内处理。

从具体操作看，假设一行通过过滤后没有触及任何排序请求。它在计划里能被列出，并不意味着在请求中改变过一行代码或入库了一批数据。后端按存储安排读取，层次更深处是否先并行筛选、是否物理挨着读取，属于内核调度；本仓可见的结果是流中的记录和各自的字段。当某个查询设 `order_by` 时，同一个集合被重新排序的键解释：安全带可能先取最低价那行，再是后一价格，不等价于先遇到文件地址 0 再地址 1。排序不改变某行的种子或价格值；方向反转只改变要求中的解释次序，而不会把更新逆运算写回版本。

显式排序从无次序的结果集合开始，以选中的键构造比较结果。两行键不同，先后由键和方向决定；键相同则需要额外规则，本页源码没有替用户承诺秒级 uuid 或原 manifest 位置会成为稳定 tie-breaker。过滤可能先去掉行，offset 切掉排序结果前缀，limit 留下窗口，返回时再按批次交付。这一步没有在排序位置写回文件、改变 manifest，或为下一版本创造新的存储顺序。把某一返回批次当成业务游标也不稳：存储顺序只在当前版本身份上有意义，而排序窗口的前缀会随新写入、删除或过滤范围变化。

<figure class="wiki-viz" data-viz="lancedb-ordering-remote-request" data-kind="sequence-diagram" data-title="远端普通排序的交接：规范化、序列化、服务端与返回流"></figure>

## 关键取舍

要求精确保序意味着过滤规划空间较小。关闭标量索引的旧计划换来清晰顺序，却可能多读数据；如果任务只需要完整集合，不妨利用允许乱序的路径。全局按列排序允许跨片段考虑键，却不保证扫描文件本来就有序；它可能耗费比较、缓存或外部存储，具体成本在 Lance 内生成计划后才可判断。将排序语义下推给服务端可避免客户端拿被截断的结果再排，但也受服务端能力及版本边界限制。

错误要在不保序的地方明确返回。LSM 和远端企业版拒绝 `true`；命名空间路径宁愿让整个查询留在本地。这牺牲可用后端范围，换来不把底座没承诺的顺序当作输入输出。默认 unset 的兼容性也不应被扩大成严格保序。

## 边界与常见误解

- `scan_in_order(true)` **不是** 按 `_rowid` 或 `_rowoffset` 排序，当然也无需用户提供排序键；它不给重复键、缺失列或文件存序之外的比较规则。
- 同版本身份稳定不等于版本永久不变。压缩、更新或切换到新版本可能改变存储顺序；需要跨执行比较位置时，应用还应钉住同一版本。
- `scan_in_order(false)` 不等于禁用显式 `order_by`，也不等于承诺看到的分区顺序就是未来版本顺序。查询设置、后端排程和传输接收都各有自己的边际；本仓的普通 Arrow 拆批没有替调用方建立跨批次排序协议。
- 排序能力可能受列类型限制，但这一校验可能由底层 planner 报出；本仓不是对每个键逐一预检，也不是任意表达式都能直接填成列排序。
- 空排序向量曾触发什么 UI 行为与本页无关；即便本仓判定其不构成排序冲突，本页源码也没有允诺空向量代表以文件顺序进行排序，或在没有有效比较键时提供额外类型诊断。
- 裸 `_rowid`、索引存储次序和业务字段的排序是三个概念。一份向量索引若按相似度返回近邻，不能让 `order_by` 自动变成索引扫描次序；`nprobes`、`ef` 等控制的是搜索候选，不会让查询变为 `scan_in_order(true)`。反过来，普通列排序不能证明查询经过索引、命中最多近邻或豁免重新排序。
- 读一个带标量索引的表不意味着所有用户都会看到相同性能与相同输出序。受支持的 fast search 或仅索引数据可选，其粒度与行可用性另有约定；若要准确的存储顺序或某个排序逻辑，应检查实际执行分支，不把 STREAM 的交付标注当作全量查询。
- Python 的 `order_by` 先把字符串、元组或 `ColumnOrdering` 等规格规整后送入请求。`to_pandas` 可将结果转为 DataFrame，而 Arrow 流接口保留批次形态；两类出口采用什么代码排序，需要分别检查对应实现。这里的传输顺序契约不能用某一个数据框架的行为代替。

## 源码落点

- [查询接口与参数](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query.rs)：`QueryBase`、`QueryRequest`、`scan_in_order`、`order_by`，以及重导出的 `ColumnOrdering`。
- [本地计划、冲突验证与扫描器配置](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/query.rs)：`canonicalized`、`validate_scan_in_order`、`create_plan`、`configure_scanner`、`create_scanner_plan`、`execute_generic_query`。
- [远端检查与请求体的交接](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table.rs)：`prepare_query_bodies` 和 `apply_query_params`。
- [RTE 拒绝条件](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/query/lsm.rs)：`reject_unsupported`，以显式读基表的路口接收后续执行。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [Lance 的扫描器实现](https://github.com/lance-format/lance)：排序算子的成本与落实细节属于依赖，不把它缺席于本仓的代码当成不存在。

## 与主核 / AI 的关系

主核中，扫描访问路径与显式排序属于不同层：一个决定从哪里读、是否可利用索引，一个决定怎样比较结果。这里不要求两种排序在实现上彼此对应，重点在于把契约标明。AI 数据准备流程中，训练样本、去重或者分页游标若依赖固定位置，应先保存快照或稳定业务键，再决定是否请求存储顺序；如果只是展示榜单，则需求应是排序键、空值规则和并列规则，而不是“数据库应该总是有序”。分析重排失败时，先分清是哪一层不能兑现顺序，再把拒绝翻译成可操作的说明。
