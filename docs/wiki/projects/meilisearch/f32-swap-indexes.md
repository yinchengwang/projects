---
project: meilisearch
feature: swap-indexes
title: "索引交换与改名：名称→UUID、任务的内部归属、原子写事务与 rename 分支"
page_type: feature
schema_version: 2
refs:
  - path: crates/meilisearch/src/routes/swap_indexes.rs
    symbols: [SwapIndexesPayload, SwapIndexesApi, swap_indexes]
  - path: crates/meilisearch-types/src/tasks/mod.rs
    symbols: [IndexSwap, KindWithContent, Task, Details, Kind]
  - path: crates/index-scheduler/src/lib.rs
    symbols: [get_tasks_from_authorized_indexes, register_with_custom_metadata_and_network]
  - path: crates/index-scheduler/src/scheduler/process_batch.rs
    symbols: [apply_index_swap]
  - path: crates/index-scheduler/src/scheduler/autobatcher.rs
    symbols: [BatchKind, BatchStopReason]
  - path: crates/index-scheduler/src/utils.rs
    symbols: [swap_index_uid_in_task, check_index_swap_validity]
  - path: crates/index-scheduler/src/queue/tasks.rs
    symbols: [get_task_ids_from_authorized_indexes, TaskQueue, index_tasks, update_index]
  - path: crates/index-scheduler/src/index_mapper/mod.rs
    symbols: [IndexMapper, swap, rename, index_stats, index_exists, index_uuid]
  - path: crates/index-scheduler/src/queue/mod.rs
    symbols: [register]
---

# 索引交换与改名

## 先讲个场景

团队刚为 `catalog_v2` 导入新一批文档、更新设置和嵌入配置，准备让原来的 `catalog` 入口提供这次版本。如果只靠客户端维护名称对应，容易把多个服务里保存的旧映射留在不同版本。Meilisearch 的交换任务让 `catalog` 与 `catalog_v2` 这两个索引名调用同一份切换操作：从此用旧名字查到先前新库的数据。另一条路径是给索引改名，它只将一份索引迁到新名，不是把两边互换。

两个名称可以承载不同文档、字段、主键和设置。该机制擅长命名的切换，不是资源并行分片：请求仍通过名称找到某一份环境，权限也按动作与索引名核对。平台需要保留旧版本以回滚，并解释切换前后旧任务分别属于哪套数据。本页拆开名称映射、任务集、一个写事务和 `rename=true` 的分支；页面读取成功并不意味着外部分析或其他索引副本也已经更新。

## 一句话职责

`/swap-indexes` 将成对索引名与各自可选的 `rename` 投成 `KindWithContent::IndexSwap` 任务；专职批在调度器环境中检查并改变名称映射，同时改历史任务的索引引用和归属位图。默认交换两边对应环境，改名分支只移动源环境到空闲目标名。起作用的持久关联是索引 UUID，不是复制两个目录后逐个移动文档文件。

## 机制是什么

### 名称映射、任务归属和索引目录各有不同角色

<figure class="wiki-viz" data-viz="meilisearch-g07-swap-layers" data-kind="graph-relate" data-title="交换前后名称映射重写，环境 UUID 和索引字节并非逐个搬移"></figure>

`IndexMapper` 保存用户索引名到 UUID 的持久映射，并把打开环境放在内存索引表中。`IndexMapper::swap` 按两个名称查各自 UUID 后，用两个指向互换值的映射写入实现名字交换。打开后通过名称查到 `Index`，因此同一名称在提交之后的另一读事务会看到另一份文档。目录按 UUID 组织，持久数据不以可改的显示名称为目录名；交换不把两个文档库重新编码。

任务层也有索引名。队列为每个名称维护一个任务号集合；文档新增、设置更新、索引创建/删除等类型可以关联一个用户索引。`IndexSwap` 能带多个 pair，仅凭某一个索引无法完整确定其任务归属，因此普通单索引过滤不能把它当成一个普通已授权索引来展示。任务公开视图依照当前授权过滤，而内部需要能通过一对索引找其历史工作。索引资源与任务引用由本库管理；其它数据库、外部服务器、备份或向量消费者可能保存自己的名称副本，不能靠一次名称交换主动改完。

### HTTP 只做早期形状与权限检查，合法时序留给后台

<figure class="wiki-viz" data-viz="meilisearch-g07-swap-sequence" data-kind="sequence-diagram" data-title="交换请求登记，批用调度器事务修改两项映射和历史任务"></figure>

`SwapIndexesApi` 的 POST 读取的是 payload 数组，每个元素有 `indexes: Vec<IndexUid>` 和默认 false 的 `rename`。`swap_indexes` 经过 `ActionPolicy<{ actions::INDEXES_SWAP }>`；它在循环中要求每个 `indexes` 恰好长度为 2，并用当前 `AuthFilter` 检查两个名称均允许。不能让一个 Key 只获准读某一个索引，再凭该入口把未获准的另一个名称换进来。网络版本/领导节点等另有参数处理。随后把每对存为 `IndexSwap`，调用 `register_with_custom_metadata`，提交到调度侧队列后返回 202 和摘要。若运行中有远端任务元数据，该路由还调用代理分支；下文只初测本地调度语义，不承诺远端执行成功。

登记调用负责排队和读取任务信息，立即返回的摘要不代表映射已改好。名称重复与请求是否被接受，还需看入队校验和最终结果。例如 `check_index_swap_validity` 把所有对内的左右名称放进一个集合，任何名字重复（在一对中出现两次，或与其他对重用）都拒绝；同一对交换 A、B 两次也不行。错误可能是 `SwapDuplicateIndexFound`、`SwapDuplicateIndexesFound` 等，返回方式与检查所在位置有关。不要靠解析摘要推断已经完成了哪些交换。

### 交换是独立批，任务数量不等于索引变更数量

<figure class="wiki-viz" data-viz="meilisearch-g07-swap-task-semantics" data-kind="matrix-grid" data-title="交换任务的历史归属、普通视图与调度批的边界"></figure>

`create_next_batch` 在遇到 `BatchKind::IndexSwap { id }` 时从当前处理记录取任务并更新 processing 标记；调度器的 autobatcher 遇 IndexSwap 时拆出独立批，不会作为普通文档导入一起消耗。一条任务的 `swaps` 列表可有很多不同名字对，也可以为空数组。空列表并非语法上非法：它照样在调度器里批量提交名映射不变，并有机会成功；对一个空 list 的响应没有表示换了某个索引。

新登记的交换任务排在尚未结束的前序任务之后。`SwapIndexesPayload` 的 rename 属于每对独立值，一个 pair 的 rename 和另一个 pair 的普通交换可以并存。多个普通 swap 在同一个任务里依次改映射，可见性统一由外层事务提交；只涉及不同名字的排列可以按请求顺序理解，若相互重叠则由校验拒绝。另一个任务才是另一笔写事务，一个日志或处理错误不会自动回滚上一笔。后台重试前也不能假定名称和索引存在情况不会改变。

### 普通交换与只移走源索引是两条分支

`apply_index_swap` 对每对再次查 `index_exists`：`rename=false` 时两名称必须已经存在，`rename=true` 时左名字或源必须存在，右名字或目标必须不存在。同批先在同一个写事务视野里扫各对，收集不存在的对象或存在而本应空的目标，再统一检查，不会先让下标靠前的成功留下而因后面缺名报错。报告的错误区别单个或多个缺失及改名目标已占用；名字还须是合法用户索引，保留名称不能拿来交换。

普通 `IndexMapper::swap` 查两 UUID 再重映射；`rename` 查原 UUID，目标若已有映射则报 `IndexAlreadyExists`，然后删除旧键并写新键。当前代码第一步在批中已做存在性检查；底层再检查一次，避免自制业务绕过前提。该分支只改变谁拥有源环境，不是两个已有环境互换后再故意留一个旧名。改名成功之后，占用的目标名从空变为可读的源环境，原有源名变为不存在，它并不是交换加清理的混合事务。之后又暂不想用原环境，需要另行删除、备份或迁移数据，不由保存历史任务自动处理。

## 数据结构长什么样

### 请求、任务、批各保有自己的输入与目的

`SwapIndexesPayload` 的 `indexes: Vec<IndexUid>`，由 HTTP 路由检查正好两项；`rename: bool` 默认 false。`IndexSwap` 则用二元组 `(String, String)`，加 `rename` 序列化。`KindWithContent::IndexSwap { swaps: Vec<IndexSwap> }` 保存待执行动作；一条任务上的 `Details::IndexSwap { swaps }` 在创建时也先保存同样的交换描述。可以把后者看成输入/观察摘要，不是文档数的成功统计；类型转换没有把它伪装成已完成的 `indexed_documents`。`Kind` 枚举用于索引分类、状态聚合和查询，外层索引任务不同于内容本身。

`Task` 除 `kind`、`details` 外有 `uid`、`batch_uid`、开始/结束时间、状态、错误和可能 `network`。`KindWithContent::IndexSwap` 在返回的 `Task::index_uid()` 上为 None，因为一条交换不绑定单一名，而 `indexes()` 则从 kind 取相关名字，支撑内部过滤。`DetailsView` 显示交换详细对时也读取相同结构，不拿第一个名字冒充唯一索引。请求摘要 `SummarizedTaskView` 的 `indexUid` 不应自己构造值去随某一个输出的索引名变化。

### 删除缓存与磁盘名称不能只改一个

`IndexMapper` 有名称到 UUID 的 LMDB 数据库、按 UUID 存索引统计的缓存，以及内存中已打开索引的状态。`IndexStatus` 有 Missing、BeingDeleted、Closing、Available；它管理打开、关闭和删除并发，不是另一份索引文档内容。`index_stats` 把 UUID 作键：名称 A 改指 U2 后，用 A 查统计应该回到 U2 的统计，不要按旧名 A 把 U1 的缓存搬过新数据而无一致性依据。当前结构以 UUID 保持这个关系；改名路径没有复制成第二份环境，所以原 UUID 的环境资料、索引设置、创建时间和大小均属于它本身。

`TaskQueue` 的持久位图可区分索引任务号集合与状态、类型的集合。`IndexSwap` 通常无法只通过某一个明细适合的索引集合表达所有影响；`indexes()` 能给内部多个 uid，而对外 `related_to_one_index` 把非单一索引的类型排除在有索引限定或范围有限的任务查询之外。在 `get_task_ids_from_authorized_indexes` 中先查符合过滤的任务，再按这两类规则移除不符合者，封闭到任务记录权限。`total_tasks` 原本是无数量限制匹配计数；网页摘要不能仅以一遍处理后的列表反推其所有行为。`is_index_processing` 则检查特定索引名位图与当前正在处理的任务集合是否相交，是内部状态问题，不是完整权限视图。

### 被替换的是引用域，不是文本

`swap_index_uid_in_task` 维护种类、details 中所有属于当前 pair 的名字，同时保留 pair 中未涉及的其它索引。实际需要扫描多个字段，例如文档任务的一个 `index_uid`、索引更新结构的 `new_index_uid`，以及嵌套 exchange details。

<figure class="wiki-viz" data-viz="meilisearch-g07-task-rewrite" data-kind="flow-chart" data-title="索引到 UUID 的映射：命名表和原存储地址分别怎样被写"></figure>

它不是在整个 JSON 中搜索所有 A 的字串，亦不改 `rename` 布尔值；只操作约定域。文件/模型查询中可能只有某个索引被读，交换任务本身不承担实际检索或重写设置。名称 A 指向 U2 后，旧 U2 统计缓存由 U2 键快照保存；只能从真实提交与映射读该数据什么时候开始可访问。

## 怎么实现的

### 登记与重启阶段都可以追溯

`swap_indexes` 在收到 HTTP payload 后先从 GuardedData 取得授权过滤，对每个 pair 单独校验两侧范围。该动作采用路由级索引检查，必须同时拥有交换动作和两侧的索引范围。保存的是交换描述与 rename，而不是拆成两条独立的普通操作记录；登记时还会检查调度写事务空间等前提。从这里拿到的是任务号，最后是否完成需要查询任务，不能把较高编号解释成已经改完名字。

调度器中此类任务不并入文档导入等批，补数据到 task 的 kind/details、映射、相关位图、处理状态更新都作为后续工作来安排。读取 `Batch::IndexSwap` 时先创建调度器 LMDB 的写事务 `wtxn`，并不把普通每个用户索引环境各自打开并复制。校验中读映射也是在 `wtxn` 的视角，若当中途有别的写事务排进锁等待，不能先假定另一个任务已改变该状态。它把错误交给该批处理结果，由上下文回写。任务本身状态在 `wtxn.commit()` 之后才设成 `Succeeded`，所以看到映射提交与任务查询成功有相对次序，不是两互不相关写。

### 一起修改的索引历史而不是只替换最终名字

`apply_index_swap` 在检查后，先取 `queue.tasks.index_tasks(wtxn, lhs)` 与 rhs 两支的任务号，再 `remove_range(task_id..)` 排除本条交换及以后的编号。它只维护先前记录，当前任务和等待中的任务由后续批按各自名称处理。较早任务逐条用 `swap_index_uid_in_task` 替换 kind/details 中受影响的索引名，再写回 `all_tasks`，随后把两个索引的任务号集合改为各自的对方集合。修改的是任务存储，不是还在其他批执行的正文。整个循环使用同一个调度元数据事务，随后名称映射读写也在该事务里。

读取旧和写新不是它自己的一个磁盘 `rename`。私有 `IndexMapper::swap` 只读取名称表、写回两个键，不遍历索引文档或自动改任务。可见的变更由各家读取入口对名称的解析产生：类似 `user_index` 经当前 `IndexMapper`，读取任务时找当前授权。若还要新建下一个版本，可以在另一批用该名称走普通创建，新库的 kind 和目标名随当时映射确定。执行方通过任务终态判断成功或查看错误；写入普通文档、查设置和创建新名的批有各自路径，不在此处自动执行。

### 授权与安装边界比“我看到任务成功”大

该路由查旧与当前 pair 的索引范围，两个名字都需要 HTTP Key 允许。公开队列的过滤还要考虑任务的数据范围：不能仅因为一条交换的 payload 牵扯到当前已授权 A 就把所有其他索引内容透露。`related_to_one_index` 检查与 `is_index_authorized` 的遍历在同一任务请求路径处理，以消除多索引任务与敏感 B 泄露。某角色在新状态保留的搜索规则依然由其搜索 Key 与令牌的 `AuthFilter` 约束，不因环境内部 UUID 调换而继承上一租户的可见文档。对于任务或设置读取，应用仍要按对应的 `INDEXES_GET`、`SETTINGS_GET` 等动作授权，不把交换的动作资格误当允许任意管理。

本页实现把多对 pair 放在同一批处理中，按实际调度顺序改变状态。调度维护名称、任务存储与部分缓存，不会替所有客户端同时改写变量。带有陈旧名称的配置、外部导入批次、日志关联或向量消费者的本地引用需要各自重新取新值。一次任务成功只说明对应批处理回到成功路径，应再查询名称与数据，不能证明第三方服务器已经停止使用旧名字。专用 HTTP 路径能否在远端开启还受代理与版本支持影响；这里描述的是本地分支。

### 有意保留的方式与代价

把可变入口与存储按 UUID 分离，发布替换不必复制整个库，也便于交换和恢复版本时重映射引用。代价是查询、统计、索引处理、删除与持久映射协同，否则可能读到不一致的键。切换提交只描述调度元数据的事务原子性，不等同于对磁盘设备和网络的持久化要求；可靠性仍应遵守恢复机制，不把 `Succeeded` 当成对任意崩溃点的保证。

不向每个已授权单索引读者展示多索引交换任务，保护未授权索引数据。代价是任务有索引过滤返回空或漏掉一些交换记录，某一条可能不带 `indexUid`，面向特定索引的告警需要理解这类任务的归属。与之相对，仅任意取一个 UUID 或保留旧搜索缓存也许看似更简单，但会让授权与真实环境失配。把这些语义开放给诊断记录是必要的，既不要承诺它提供全租户的日志访问，也不要把它说成任务不存在。

## 一次操作里数据怎么变

设定两个已有索引：`live` 持有 U1，资料是春款；`next` 持有 U2，资料是秋款。一次交换请求以 `IndexSwap` 登记，期间两个名称仍指向 U1/U2。对上之前的若干任务在队列中存在自己的归属，本轮请求本身有独立号，并携带 `live↔next`。请求返回 202 那一刻可能仍在等待，其他写入任务先到也不应把这次交换说成已执行。

到了独立的交换批，调度器创建一个写事务。它查两名称都存在，读取早先受影响任务的 kind/details 和索引位图，然后将以前记在 `live` 的任务换到 `next` 名下，反之亦然；当前交换任务不在这份互换里。它覆写两名称的映射条目，败在此时或中途校验不足则整体丢弃，成功才 commit。随后外层的批记录更新任务为成功，如此前发行的其他待办任务不动。现在 `live` 正常读取应见秋款，`next` 应见春款；源与目标目录 UUID 仍是原来的，非需要将每篇记录复制一遍。

读者若持只允许下一个名字的 Key，仍须按其索引动作与当前过滤读取：授权划给名字，而解析后的环境是新的。若要对账历史一条指向 `live` 的文档更新，应该认识交换后的记录在 `next` 名下，不要用旧皮套去认文档属于谁实际写入。若某分面、日志或检索服务已经复制旧参数列表，要让它重新采样。输出中的搜索设置、字段或其他名称对的说明也可能改变，需通过读取新名字检查整份状态，而不能只读第一条匹配文档。

另一个请求选择改名模式把 `draft_v3` 迁至空闲的 `published`：检查到旧源存在、新名空缺后写映射并更正历史任务；`draft_v3` 不再占用名称，`published` 指向该源环境。这项并非将 `published` 原本的内容覆盖或交换。若它原本已存在，检查会挡住这一任务，使原有目标保持不变，不会先将其清空。后续恢复所搬走的索引，需要按实际 UUID 资料和授权另作操作，不能把这次改名当作备份机制。

## 关键取舍

- **交换名称而不重写整库。** 发布新版本可只作映射变化，命中现有数据与压缩向量库，免于复制全部文件。代价是名称在多个历史、任务和统计层都要改变归属；外部数据库或已有模型调用若没有使用新映射，不能以为真的把它们的查询切换了。要真正回到旧环境也不是调用一次 swap 之类的自动修复保证，需读下当前映射与授权再决定。
- **把多对放在一项异步任务，用一个批校验与提交。** 多本索引迁移的场景中异常和状态比逐名手写更容易一致地解释。代价是校验复杂且一次触及很多名字，不能套用普通文档批的合并、完成计数或逐名进行的失败路径。公开查询为敏感范围过滤这类任务可能返回较少，管理端因此需要保留不带单索引条件的任务编号。
- **切换的真实生效点是本次提交，不是 HTTP 接收和任务序列。** 开发人员可以据此解释排队、失败和重试。代价是可能有并发请求使用上一映射，而名称集合已经改变；应检查请求事务、重试目标和需要同步更新的外部消费者。持久存储和备份一致性不在这种映射提交中自动完成。

## 边界与常见误解

- **“交换会移动文档、把两个索引合并，或同时把主键、字段定义改成一致。”** 映射互换使名字遇到另一套完整环境，主键、设置与原始文档属于同一环境。它不会把两种配置相加或把文档拼在一个库里；改名也不是把源库复制给目标后清空源。
- **“以为这个接口只校验 A 有意义、B 是附带引用；任何范围的 Key 都能查见相关任务。”** 虽然换索引时通常声称动作，路由检查两个名字范围，查询还要在内部用单索引规则清除多索引 kind。授权失败与查询视图过滤是两处不同机制，应该分别测。一个成功返回的任务号不意味着所有租户已获准看见它及其内容。
- **“响应 202 就是完成；缺某些名称仍会把前面的 swaps 换完；改名可以顺手顶替已有目标。”** 前述校验在这个 wtxn 上完成并整体提交，改名分支会拒绝源不存在或目标已占用。一个验证成功也不能提前承诺后续都已完成，应查该任务终态。普通交换和 rename 是不同方向，不能用一句话概括两个模式的行为。
- **“交换后只需改名，任务历史与位图可以保持旧值，下面的重试队列会自己适配；同步结束后外部缓存和所有副本同一时刻升级。”** `IndexSwap` 的 kind/details 与历史归属在当前批显式改写，而等待任务不被它替换。已提交的名称映射由本地进程观察；它还依赖旧名称的配置、不在本库的时间序列和外部模型缓存等各有更新机制，交换失败或滚动重试时尤其不能把它们当作一起原子切换。

## 源码落点

- `crates/meilisearch/src/routes/swap_indexes.rs`：`SwapIndexesPayload`、`swap_indexes`，包括成对校验、授权、登记与结果。
- `crates/index-scheduler/src/scheduler/process_batch.rs`：`apply_index_swap` 及 `Batch::IndexSwap` 分支；`crates/index-scheduler/src/scheduler/create_batch.rs` 的批创建与 `autobatcher.rs` 的独立类型。
- `crates/index-scheduler/src/index_mapper/mod.rs`：映射表、统计缓存和索引目录关系；`swap` 与 `rename` 的不同写入方法。
- `crates/index-scheduler/src/utils.rs` 的 `swap_index_uid_in_task`、`check_index_swap_validity`；`queue/tasks.rs` 的 `get_task_ids_from_authorized_indexes`、`crates/meilisearch-types/src/tasks/mod.rs` 的 `Task`、`IndexSwap`、`Details`。

## 参考

- [Meilisearch 交换索引路由](https://github.com/meilisearch/meilisearch/blob/main/crates/meilisearch/src/routes/swap_indexes.rs)：请求结构、动作检查、索引对与登记；它的 API 注释含对外的主要承诺。
- [调度器执行索引交换](https://github.com/meilisearch/meilisearch/blob/main/crates/index-scheduler/src/scheduler/process_batch.rs)：同一写事务中的存在性检查、历史替换和映射更新。
- [IndexMapper 映射及重命名](https://github.com/meilisearch/meilisearch/blob/main/crates/index-scheduler/src/index_mapper/mod.rs)：名称→UUID、按 UUID 的统计及不同写入分支。
- [任务历史改写函数](https://github.com/meilisearch/meilisearch/blob/main/crates/index-scheduler/src/utils.rs)：哪些 kind 与 details 域会被替换，如何检查同一请求内的重复。

## 与主核 / AI 的关系

AI 知识工作平台常把文档库当一个物理数据目录，代码常指向某个“当前产品线”。交换与改名的机制可借鉴于发布已验证的新集合：先准备新数据，再通过统一入口指向它；原集合仍在，适配问题的检查点可以更清楚。但向量查询结果是否含旧内容还取决于谁持有名称、外部检索是否重建、模型是否读到缓存或提示。若把“换名字”作为升级，应给正文库、向量索引、嵌入、日志和调用方权限都保留可追溯的发布记录，而不是认为所有参与者在提交时同时换掉了他们的副本。在发生权限不匹配时，优先回看各实体归属与哪些入口解析了旧名，而非直接修改多份持久数据来掩盖问题。
