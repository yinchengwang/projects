---
project: lancedb
feature: approx-mode-bypass-index
title: approx_mode 与 bypass_vector_index：近似路径偏好和暴力判定的接线
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/lib.rs
    symbols: [ApproxMode]
  - path: rust/lancedb/src/query.rs
    symbols: [VectorQueryRequest, VectorQuery, approx_mode, bypass_vector_index, search_effort]
  - path: rust/lancedb/src/table/query.rs
    symbols: [execute_query, allows_namespace_query, requires_local_namespace_execution, create_plan, configure_scanner, convert_to_namespace_query, test_create_plan_applies_approx_mode_to_ann_query]
  - path: rust/lancedb/src/table/query/lsm.rs
    symbols: [create_lsm_plan, reject_unsupported]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [apply_vector_query_params]
---

# approx_mode 与 bypass_vector_index：近似路径偏好和暴力判定的接线

## 先讲个场景

一个团队在压测里发现索引查询快，但它把应该留下的候选排丢了。两位同事给出两种建议：一人说「把精度档调到准确，少探点或者多探点总能调整」，另一人说「索引可能有问题，直接挨个查全部向量算正确答案」。两人说着相似的精调话，其实在两种完全不同的层面作决定。前者是一种偏好，询问引擎在可接受的速度与召回取舍之间向哪边倾斜；具体哪些索引听得懂它、它展示了什么算法行为，不能靠等级名称来推。后者是绕开向量索引的读路，用参考值检查排序错在哪里。把前者当万能参数会导致无效配置；把后者带到所有写入路径、误以为能随时读取实时最新数据，反思两种建议是否在说同一件事，也要看看用户算出的「正确答案」究竟来自表里哪一份数据。

<figure class="wiki-viz" data-viz="lancedb-approx-mode-bypass-index-modes" data-kind="state-diff" data-title="三档近似偏好与路由状态的对照"></figure>

## 一句话职责

`approx_mode` 把三档速度与召回偏好作为请求字段交给支持的索引，不是确定性的探分区值；`bypass_vector_index` 不仅写一个显示标签，而是把 `use_index` 改为否，要求相应基表扫描不选向量索引。本页只证明宿主请求、判断与转发，只把已有文档描述的行为列入，不强加内核算子算法或耗时形状。

## 机制是什么

### 它解决什么

第一，速度与召回是两种优化方向，`ApproxMode` 用 `Fast`、`Normal`、`Accurate` 三档给调用者一个易懂的意图，不要求用户自行组合每个底层算法的旋钮。第二，当期望核对 ANN 漏了谁、排序误差多少，平扫是文档明示的一个用途；必要时还承接调用者想求精确或测试的诊断需求。第三，宿主区分哪些请求不能直接下推到类能力较少的服务端：显式近似偏好改变本地路由，旁路也须保留执行意图。不过这些用途有边界，不能把意图当保证。

### 它不解决什么

`approx_mode` 不通用地修改分区探查数，不是所有索引的支持矩阵，不代替第 nprobes、`search_effort` 或重排因子；不是发送到后端就一定精确，更不是自动测到较低延迟。`bypass_vector_index` 不绕开所有的临时写层与表路由，不让表立刻可见，不保证在已装 RTE 写规格时自动改用基表，不对 LM 生效，也不清除距离窗口、投影、后过滤、查询失败条件。内核的并行计算与 IO 不在本页可证明范围。

### 上下游是谁

`lib.rs` 的 `ApproxMode` 定义三种变体；`VectorQueryRequest` 字段和 `VectorQuery` setter 是上游。`create_plan` 在基表分支选到向量数组后把 `approx_mode` 交接到扫描器，`configure_scanner` 把 `use_index` 作为布尔独立转给扫描器。`execute_query` 的命名空间下推资格会通过 `requires_local_namespace_execution` 检查 `approx_mode`。`create_lsm_plan` 是另一个分支，它有自己的拒绝表。远端 JSON 与命名空间翻译各有自己的协议表达。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="lancedb-approx-mode-bypass-index-flow" data-kind="flow-chart" data-title="基表索引读取与旁路暴力执行的分叉"></figure>

`VectorQueryRequest` 中 `approx_mode` 的类型是 `Option<ApproxMode>`，缺省为 `None`。`ApproxMode` 枚举自身派生 `Default`，带默认标记的变体是 `Normal`；这是枚举上下文可用的缺省，不等于每个请求都当场被标成 `Some(Normal)`。序列化将变体名用小写，解析接受 `fast`、`normal`、`accurate` 的小写字节串，未知字符串返回 `InvalidInput`，错误消息提示三者之一。这里输入模式的合法性由共享类型约定，字段里管理的只是可选值，不是可动态重配的计算表。其内部如何计算属于 Lance，本页不对源码外算法作布局断言。

`use_index` 是一个请求字段的名称，由无参的 `bypass_vector_index` 将已有的 true 改为 false。宿主在 `configure_scanner` 中把布尔传给扫描器；在计划期持有该对象的时点，它没有在这一步创建或销毁任何持久索引，仅把 bool 交给工厂。所谓“默认走索引”是索引开关请求的缺省允许，不等于每种表、列或查询形态一定有可用向量索引，也不保证命中。`search_effort` 是 `Option<f64>`，有自己的范围，与三档偏好不是一类单位，也无数值转向的映射。两边出现的 `Option` 只表示本请求是否指定，不是内核缺省档位；`use_index` 的布尔则决定允许与否，不是对近似精度的反向开关。

一个真实协议的限制也决定数据结构：`NsQueryTableRequest` 缺少近似偏好字段，而布尔 bypass 字段单独存在。因此即便远端支持命名空间下推，宿主判断也有必要保留「本地执行」选项；不要靠把三档强行塞成另一个服务器不理解的字段来补齐能力。

协议转换比 Rust 字段类型更外显。`convert_to_namespace_query` 对向量查询把 `bypass_vector_index: Some(!vq.use_index)` 送出，近似偏好和搜索努力度则没有在这套服务端 `NsQueryTableRequest` 请求中完整表达，资格检查会据它们选择本地。普通非向量查询分支也有 `bypass_vector_index: Some(true)`，但其注释说语义是普通查询不使用向量索引路径，不能理解为该普通扫描也变成向量暴力检索。远端 HTTP 只有在 `!query.use_index` 时写布尔 `bypass_vector_index = true`，而 `approx_mode` 若存在写小写字符串，交由后端解释。这里是 HTTP 请求体里的一个 JSON 字段，不会写回表 schema，也不决定底层计算的分区数。若消费方只看这个布尔或模式而忽略其它字段，就是误用协议。

## 怎么实现的

### 三档值先被表达成枚举偏好

`ApproxMode` 的文档是接口最清楚的边界：`Fast` 偏好较低延迟，可能降低召回；`Normal` 使用默认的延迟与召回折中；`Accurate` 偏好较高召回，可能增加时延。`From<ApproxMode> for LanceApproxMode` 逐变体一一对应，形成跨层传值。枚举并非模板里随便画的档位表，原文档明确给到 RQ 量化向量索引如 IVF_RQ，以及 HNSW 子索引上的过滤搜索，`Fast` 在那里开启 ACORN 遍历；其他索引类型则忽略这个参数。源码没有把一档等同于固定探区数，也不能由这段话推导出所有 HNSW 查询都使用同一种执行走法。

### 传入字段时的 `None` 和 `Some` 不同

`VectorQuery::approx_mode` 直接把值写进 request 的 Option。`create_plan` 在完成了查询类型转换、过滤器检查、RTE 路由判定、schema 映射与向量列解析之后才给 `scanner.nearest` 装查询向量；对非二进制 query vector 也按 ARRAY 转发。随后若 `query.approx_mode` 是 `Some`，才会调用 `scanner.approx_mode(approx_mode.into())`。这一支不根据 nprobes 计算值，也没有条件从档位推导出强制覆盖索引。未指定时这一调用分支跳过，要由 Lance 的计划和执行实现交待实际默认。

### 显式默认档仍要走偏好参数路径

虽然 `Default` 是 `Normal`，测试 `test_approx_mode_plan` 构造的普通请求 `approx_mode: None`。另外测试 `test_create_plan_applies_approx_mode_to_ann_query` 建了一个 IVF_RQ 索引并显式给 `ApproxMode::Accurate`，创建计划后查找 `ANNIvfSubIndexExec` 与 `ANNIvfPartitionExec`，提取其 query 的 approx_mode 并断言精确值。这证明主机转发到某些 ANN 节点，而不证明内核给任意索引同一精确树。代码还把显式 Normal 和 Fast 当枚举发送，因此从请求视角不能说「指定 Normal」完全无需走近似分支。档位只是偏好，函数们没有承诺它们会把候选数量刻成相同的数；实际返回行、经处理的 `_distance`、时延、成功率要靠同一版本下的结果与计划来观察。

### 命名空间资格把偏好传给不同执行器

`requires_local_namespace_execution` 的向量 arm 匹配 `AnyQuery::VectorQuery`，只要 `approx_mode.is_some()`、`search_effort.is_some()` 或 `query_parallelism.is_some()` 就返回真。注释说 namespace 的 QueryTable 请求不能表达这几项，需本地执行。父调用 `execute_query` 能不能推给服务端，要同时满足 `enforce` 等条件，再经 `can_execute_namespace_query`；后者还要检查没有 RTE 写规格。这些资格条件先于本地计划；不到达扫描器的对照不能当作成功执行选项的证据。即使普通的 `AnyQuery::Query` arm 包含搜索努力度，本页只把源码实际匹配列出的向量条件写成偏好结论，不扩大成普通扫描的别名功能。

### 旁路直接从公共 setter 落到布尔值

`VectorQuery::bypass_vector_index(self)` 无参，调用后把 request 的 `use_index` 改为 `false`，返回 Self。没有立即检查现有索引有没有并发变化，也不清除探测偏好、nprobes 或另写一场独立查询的标记。它的文档建议使用途径：跳过索引，与表内每个向量比较，获得参照得分帮助测召回。文档中这是设计意图，我们可知为何存在这个旋钮，却不把它直接写成当前每个后端已经用过某种精确比较实现。

### 先看 LSM 分支：旁路并不总可执行

`create_plan` 决定 `use_rte`：`Some(true)` 而写规格不存在会拒绝；`Some(false)` 强制基表；`None` 时表携带写规格便自动走 RTE 读路。已选 `use_rte` 且行地址或 SQL 子查询过滤不适用时还会拦下，然后用 `lsm::create_lsm_plan` 返回计划。LM 分支调用 `reject_unsupported`，它在向量非空时遇到 `!query.use_index` 就发 `NotSupported`，消息写 `use_index(false) / brute-force vector search (the LSM base arm is index-only)`。它是严格的硬拒绝，而非悄悄拿基表算完再说成功。提示 `use_rte(false)` 是切换到基表快照的选项，需承担可能不含尚未合并的最新行的后果。

### 非 LSM 分支在不同字段和节点上接线

基表路径先组装向量列和 `scanner.nearest`，然后是 `approx_mode`、探查、搜索努力度和 `configure_scanner`。`configure_scanner` 在统一配置区调用 `scanner.use_index(query.use_index)`，与 `scanner.prefilter(query.base.prefilter)` 及区间三元并列，后面仍有投影、批大小、fast_search 与 SQL/表达式过滤等。较多其他设置并不是在索引关闭后消失。它们的有效含义由扫描器与内核实现解释；例如过滤可能还能由标量索引加速，这里仅能从接线确认没有整体清空 filter。

### 远端 HTTP 与 namespace 是不同协议表达

`RemoteTable::apply_vector_query_params` 先运行 `validate_vector_query_options`，再把公共查询参数字段附上，独立写入 distance_type、approx_mode、距离范围、索引以及 refine_factor 等，最后按单数和多向量形态组织请求。旁路是 `if !query.use_index` 时设为布尔真，没写就是服务端默认，不是发送一个 `use_index` 字段再让服务端猜反义。`convert_to_namespace_query` 有独立字段 `bypass_vector_index: Some(!vq.use_index)`，只有在它被实际调用且之前没被资格强制本地时才有意义。可读名字别混成另一套字段名。

### 混用 `nprobes`、`approx_mode` 和 `use_index`

`nprobes` 与上下限只控制 IVF 分区探查数的接口；`approx_mode` 描述偏好；`search_effort` 是按目标召回校准的探查策略。`approx_mode` 的枚举注释并不把它写成通用探区规则。即便设 `Accurate`，在旁路的程序上 scanner 还由 `use_index(false)` 关上索引，不会仅凭标签强行改用索引；反向设 `Fast` 也拒不等于关闭所有索引。混用时应由计划检查真正生效的指标，用实际运行评估。

### LM 的“不报错”不等于偏好已生效

`reject_unsupported` 代码注释专门说明 LM 对 `ef` 与 `approx_mode` 是 will leave to no-op，但它们只是脚注中 recall/speed 的声明，不像范围或旁路会改变正确性（在这里直接错误拒绝）。`vector_plan` 在来源覆盖与时态处理上自己建立扫描器，报错与支持集合由这个单独分支控制。因此旁路的拒绝、正常路径的转发、LM 的忽略是三个动作；即便某次两者都拿到相同结果，也不能说 LM 成功模拟了旁路真值或支持了 RQ 档位。

### 向量类型和命名空间资格中的交叉限制

`create_plan` 先看列元素的种类：二进制列查询向量会 cast 为 UInt8 后走 `nearest`，其后仍有同样的近似偏好分支；非二进制不必变成二进制。LM 又另行明确拒绝二进制向量、未由 RTE 写规格维护的基表索引等，仍是在旁路判定前一个层面的校验。命名的 `requires_local_namespace_execution` 与 `allows_namespace_query` 分别决定服务端能力和能否下推，别把它当作任何偏好值都能直接发到某种远端服务的保证。源码以实际字段和分支约束为依据。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="lancedb-approx-mode-bypass-index-curve" data-kind="curve-plot" data-title="规模扩大时暴力与索引路径工作量的教学模型"></figure>

假设初始向量请求的 limit 是五，没有设偏好、默认允许使用索引，表未有 RTE 写规格。缺省不会主动把另一个偏好写进请求。表没有 RTE 写规格时，虚设这一偏好不会让宿主凭空创建索引或产生新的分区。若要调成 `.approx_mode(ApproxMode::Accurate)`，新请求把缺省 None 改成 Some；本地计划会追加转发，带可推查询能力的 namespace 因这个 Some 改要求本地执行。若没有命中受支持的 RQ 或预过滤 HNSW 条件，宿主那一步仍可调用，却不是每个索引都改变行为；本页不从档名补出具体分值。

另一次请求调用 `.bypass_vector_index()`，请求 `use_index` 变成 false。若仍在基表路径，传入扫描器后便要求不走向量索引，过滤、映射、limit 等设置还随原 request 执行。文档的目标是从查询向量到表内向量比对，从而用平面距离核对候选或组织精确近邻；不是重写表文件，也不产生新版本。快多少需实测，或用 `analyze_query_plan` 查看计划，不能从复杂度模型替代测量。如果知道近似索引此前漏了正确的近邻，可先记录这个 ID，再用同一查询向量、同版数据与对照过滤，对平面 Top-K 和实际返回逐一比较；不能连同语料、过滤或版本一起变后再归因。

如果是带写规格、未指定读路开关的表，前置路由已经转到 LM。对于第二个请求，它会是 `Error::NotSupported`，这次操作没有成功的向量检索结果流，不是静默缩小范围后返回一个看似可用的榜单。为拿基表信号而设 `use_rte(false)` 会产生新请求读 base，基表可能不包含尚未合并到那里的实时行；做召回基准必须同时记录两者可见版本。测试结束时还应比对计划及返回结果是否保留了所请求的字段，并确认不同后端响应。这几种观测与近似偏好所指的语义并不是同一个量。

## 关键取舍

速度与召回是概率性近似正常的取舍；偏好档位能直接表达方向，不用每次靠一组技术参数猜测意图。代价是若查看累加的数值接口，很容易被误导成没有效果或分区间映射，所以本页按源码证明有限支持集与确定性转发，不将后端自由留给猜测。

旁路在需要真值和比较时拿可计算的代价换可控性。源码明确大表昂贵，而教学模型提示增长方式不是平台普遍。旁路的规则必须在该表当前读路中才能兑现，因此切到它不是总会成功的安全退路，应结合数据层路由判断何时能比。

## 边界与常见误解

- **三档精度不是三档探区数目。** 原文档没有 `Fast=1/4` 或 `Accurate=2x` 的约定，而专门讨论 RQ 和 HNSW 过滤；偏好可能无效，不能保证召回上升、延迟数字或准确档必返真值。
- **旁路没有跳过表的 LSM 写层要求。** 有写规格时自动读路会转 LM；LM 对向量 `use_index(false)` 明确不支持。只有相应基表扫描才可把该标志转成跳过索引的执行要求，不能把读不到最新写入当成算法误差。
- **显式 Normal 与 `None` 是不同请求。** 前者 Option 有值，命名空间资格可因此改为本地执行；后端是否输出同样结果、哪种行为走同一算法必须另问，不可从 `Default` 反推所有接线一致。
- **用正常基表查询校验，先确认真值没有被隐藏的写入路径歪曲。** 如果换读路时通读了旧版本，容易把可见数据不同算到索引头上。应明确记录读层的路由和数据可见范围。

**别承诺准确档必然找回暴力前 K 或更快档必然降耗时。** 枚举是偏好而非可兑现 SLA。即便接收准确偏好，数据分布、量化、过滤与后端当前实现决定实际召回和时延；查不到预期必须用真值、距离和计划验证而不是只信档名。

## 源码落点

- [lib.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/lib.rs>)：`ApproxMode` 默认与字符串转换、到 Lance 枚举的转发。
- [query.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/query.rs>)：两种 setter 与向量请求字段，旁路文档。
- [table/query.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/query.rs>)：`execute_query`、资格判断、`create_plan` 路由、`configure_scanner` 尾部转发的规划测试和命名空间转换。
- [table/query/lsm.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/query/lsm.rs>)：`create_lsm_plan` 与 `reject_unsupported` 的忽略和拒绝区别。
- [remote/table.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table.rs>)：`apply_vector_query_params`。

## 参考

- [LanceDB Query 源码](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query.rs)，核对 `approx_mode` 与 `bypass_vector_index` 方法；
- [LanceDB 向量查询规划源码](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/query.rs)，核对命名空间资格与扫描器接线。
- 本地测试与图例是源码分析材料；不是内置优化器或任何性能对照测试的输出。

## 与主核 / AI 的关系

生成式应用把向量检索作为知识入口，把 ANN 结果交给程序或模型。把选择环路固定成真值基准再用索引打分，可以帮助操作者找到真正检索缺口，而不是让模型照着落选文档补出解释。近似精度偏好只占流程中复现性与速度的取舍；旁路只是检查手段，未被验证的解释不该冒充引擎保证。主机不把这些交给提示词自行决定，边界由请求字段、工作者和扫描器纪律划定。
