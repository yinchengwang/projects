---
project: meilisearch
feature: autobatch-primary-key-guard
title: "自动批的主键守卫：有无任务指定、索引是否已存在，决定何时止步"
page_type: feature
schema_version: 2
refs:
  - path: crates/index-scheduler/src/scheduler/autobatcher.rs
    symbols: [BatchKind, BatchStopReason, PrimaryKeyMismatch, primary_key, accumulate, autobatch]
  - path: crates/index-scheduler/src/scheduler/autobatcher_test.rs
    symbols: [autobatch_primary_key]
  - path: crates/index-scheduler/src/scheduler/create_batch.rs
    symbols: [IndexScheduler, create_next_batch, create_next_batch_unprioritized, create_next_batch_index]
---

# 自动批的主键守卫：有无任务指定、索引是否已存在，决定何时止步

## 先讲个场景

同一索引先排一份指定主键的导入，再排另一份指定其他主键的导入。为什么调度器不能把两份文件一起加入正在累积的文档批，之后再要求索引“选择一种”主键？批内已经有文件要按第一把键写入，后一个不同的约束若被忘记，整批文档解释就会变味。实际代码把触发不兼容的新任务留给下一批，同时使当前批带上停止原因。

另一种情况没那么直观：批里的第一份没有指定主键，索引里也没有主键。此时加来一份指定 `catto` 的任务，和第一份自己指定 `catto` 再追加第二份没有指定的任务，允许程度并不会完全相同。任务待定是“请求未指定、可以考虑推测”，而索引没有主键是外部状态。区分这两种情形，才能看清额外停止条件。

## 一句话职责

`autobatch` 按队列顺序把一个新任务与当前 `BatchKind` 对照。`accumulate` 先比较批首、新任务和索引里的主键状态，再进入类型相容判断。若不能满足主键约束，就返回 `ControlFlow::Break`，即使类型本来可以相合也不接纳该任务。它不是拿新任务的名称直接覆盖已经形成的批。

## 机制是什么

### 先决定用哪份主键约束，再尝试积累成批

任务通过 `AutobatchKind` 提供嵌套的主键状态；`BatchKind::primary_key()` 只从 `DocumentOperation` 返回该项，供后续判断。未知名的导入允许由处理流程考虑推测，索引已有一个名称则给它明确值。这两种缺名并不等价，不能只把内部字符串置空后当成同一个条件。另有部分任务类型不涉及选主键，在比较前需要先配对取值层次。

<figure class="wiki-viz" data-viz="meilisearch-f42-pk-origin" data-kind="state-diff" data-title="批首、索引和后续任务的主键状态，决定哪一层能约束合批"></figure>

### 合批与执行是两个边界

合批器看的是被调选出的有序候选和已读取的批次环境，决定能否继续工作，却不把数据写入索引。如果遇到 `Break`，新建批尚未结束；那个触发它的任务仍在原队列，不应说成已执行失败。实际处理在后续的创建和执行阶段另有索引事务、变更计算和任务结果。本页停在创建阶段的停止条件；不能从这一处推出一个已经成功的文档结果。

## 数据结构长什么样

### 尚未进入批的任务与已经确立的批首

`accumulate` 前，每个候选是已有任务号、行为种类和内容。索引已有名称、不存在或没有名称，是批次环境的独立值，并不存为第二条导入任务。`KindWithContent::DocumentAdditionOrUpdate` 的 `primary_key` 与批内的 `primary_key` 都是 `Option<String>`；真正的“有没有选择能力”还要在适配后多一层。例如后续是删除任务，在这层提取主键为 `None`；它没有可选择的主键，当然不能把这一缺席解释为把批的主键设置成空名。若后续任务仅涉及删除即可参与已建立的文档批，不能因此让它改写批首的主键约束。

### 同一枚举中有具体名称，也有执行时才决定的情形

`BatchKind::DocumentOperation` 的 `primary_key: Option<String>` 保存批首主键的选择，`allow_index_creation` 和 `operation_ids` 分别记录创建权限及有序任务号。它对外返回 `Some(primary_key.as_deref())` 的原因不是名称多了一层，而是在告诉累积器文档批可以参与比对。此处的 `None` 表明批首并未选定具体名称；没有主键选择的其他批种使用外层 `None`，两者不能混同。

`KindWithContent::DocumentAdditionOrUpdate` 中的 `primary_key: Option<String>` 进入 `AutobatchKind::DocumentImport` 后，外面再包一层 `Option`：明确的未指定主键是一份仍可考虑推断的需求，不属于没有选择。任务已经解析好主键名称，批累积不会解析正文去找字段。即使以后设法创建索引，文档里的字段名也要另由对应处理流程判断；不是调度器在看到文件名或内容时就擅自补出一个字符串。

| 状态层 | 含义 | 仍须核对的条件 |
|---|---|---|
| `None` | 这种任务不提供主键选择 | 一定会合批，或索引不存在 |
| `Some(None)` | 这是一个未指定名称的导入，允许由处理流程考虑推测 | 现有索引一定没有主键，或者可以覆盖它 |
| `Some(Some(name))` | 显式请求的主键名 | 正文中一定有该字段，或索引已经用该键 |
| 索引或批的 `Option<String>` | `Some` 的名已取到了；缺值另有含义 | 它和一般“任务不参与”是同一种空 |

任务送入 `accumulate` 前还带 `index_already_exists`、索引主键值及非独立成批的类型；这是 `create_next_batch` 期间的环境条件。`operation_ids` 有序记录待执行任务，主键检查产生停止时不先追加这个不兼容的 ID，也不尝试把它换成新主键放入旧批。

## 怎么实现的

### 新建批与后续积累不是同一套相等判断

`BatchKind::new` 初始化 `DocumentOperation` 时，若索引未知、任务不指定主键或任务的名称恰好同索引名，就采用这个任务的主键并继续。索引有主键而任务指定了不同的名称，直接形成 `PrimaryKeyIndexMismatch` 的停止，当前单任务批仍保留该任务携带的指定名字。不能把一个不匹配的种子任务先交给通用累积分支，否则可能把第二层 `Option` 看错。

已经开始积累后，`accumulate` 对 `batch.primary_key()`、新任务分类的主键及索引值分路处理。这里批首已经给定某主键时，新到的导入若明确指定它，或完全未指定，都可沿用。如果仅任务自己指定了一个不同的名称，但索引还没有主键，而批首已有固定值，就触发当前批主键不同这一支。若索引已有主键，同时批首和新任务都带名称，则新任务会对索引主键比较，冲突时停止。

<figure class="wiki-viz" data-viz="meilisearch-f42-pk-routing" data-kind="flow-chart" data-title="先看是否涉及主键，再区分索引与批首已经确定了什么"></figure>

### 待定猜测和允许创建索引不是可互换信息

当批首 `Some(None)` 表明尚未指定，索引也没有主键时，后续导入却显式给了名称，代码会以 `CannotInterfereWithPrimaryKeyGuessing` 停止；不能因为目前没选，就让新请求抢着为已有批定一个键。若批首已经记为具体名称，而索引尚未创建或尚未有键，后到导入指定了不同名称，则归入 `TaskPrimaryKeyDifferFromCurrentBatchPrimaryKey`。两个原因共同点是阻止含糊主键的混用，区别在于哪一个阶段先确定了该名称。

若索引已经有一个具体名称，而任务没有指定它，主键的前置归一化仍可沿用。这与一般核验不是一回事：它不证明没写的文件一定有这一字段，也不等于索引永远固定这个来源。实际创建索引或最终 `into_changes` 的检查才能说明内容和字段是否相容。索引后来已经更新、主键已发生改变，任务的名称也不会自动跟着更新；要比较新批次时，需要重新取得索引的现行状态。这里按一次取批看到的名值判断，不能把旧候选与后来读到的另一组名当成同一个批环境。

## 一次操作里数据怎么变

把这三份按顺序导入并对比各批任务号，可以检查规则是否只把前一份作为这项作业的实际工作。

先看存在且主键为 `id` 的索引，候选两份导入分别指定 `id` 和 `other`。首个导入进入当前批，虽携带具体名称，但没有同索引旧键与之冲突；第二个的 `task_pk == index_pk` 为假，返回到累积循环，得到 `PrimaryKeyMismatch` 下的 `TaskPrimaryKeyDifferFromIndexPrimaryKey`，批中的任务号仍只有首个。后续即使再出现一份未指定主键的导入，也不会使前面不同的名称相等；如果它能沿用已选名称，仍需在下一个批的实际判断中通过。

再看索引没有主键。候选第一份明确指定 `id`，先成功积累出带具体名称的批；第二份指定 `other`，走到“索引没有值、批已经有值”的分支，返回不同的批内主键停止。当前批保留已接受者，未接受的第二份仍在队列，没有被错放到同一批按 `other` 写入。只把第二份改成未指定，当前批可接它，未指定并不要求推翻批首的 `id`。

若第一份未指定而索引为空，后来的一份给了 `id`，后者的 `Option` 在外层明确存在；这使解析到 `CannotInterfereWithPrimaryKeyGuessing` 而非直接允许。源码测试的快照以任务号、主键及停止原因对比。它仍把一个名义上待推断的批留作自己的种子，不让后来的明确命名替它作出选择。

如果把同一组的第一份改为显式 `id`、第二份改为不指定，而没有同名旧索引，结果不同：第二份不产生冲突，停在批里的任务号会是两个。可见并非根据数据多还是任务多决定，而是首项的约束究竟有没有确定；同一组里给出名称的时机也影响哪一层检查生效。下一次读后续状态时再看实际形成的新批，不应超过本次记录推断尚未见到的任务状态。

<figure class="wiki-viz" data-viz="meilisearch-f42-pk-stop-visibility" data-kind="matrix-grid" data-title="主键冲突时只排除触发任务：既往批项、停止原因和实际执行的边界"></figure>

## 关键取舍

- **看似都是“未指定”，仍要区分任务有无选择能力。** 只看内部 `String` 是否为空会抹去显式未指定和任务类型无此字段的区别。保留两层表示让批首或任务自己猜测的许可不被随意扩张，也避免从删除任务提取出并不存在的键。这个保守规则会留下更多待处理项，但不会在批内把键随意改成后来的名称。
- **停下以后把触发任务留在队列，而不是随停止标记执行。** 可以继续生成相容的现有批，再由后续批次处理其余内容；不会出现同批某个本来应拒的任务只因在其他任务之后而跳过。主键拒绝还早于类型相容判断，所以取消允许创建权限的一部分情况不能让主键冲突变成合法。
- **这里的约束针对调度批次，不是数据库全表事务的序列化保证。** 文档任务、索引变更和数据提交各有不同处理边界。本页只说明名称的选择；外部怎样安排重试、取消以及哪些先前修改最终生效，要查看其任务状态和实际处理。完全没有规定数据的业务质量。

## 边界与常见误解

- **没有明确指定不表示不用选择主键。** 批首已固定 `id` 时，没指定名称的导入可沿用；但索引没主键时，批首未定再加入显式 `id` 反而会停。不同阶段保留主键约束，不能将一种情况扩成全部默认允许。
- **停止意味着本批尚未接纳这个触发任务，并不宣告它永远失败。** 候选的停止结构产生在把任务整理成实际批时，不是一次索引提交后的回滚回报。判断任务是否允许创建索引，以及任务的名称是否与实际索引相配，也有独立条件，不能被这次名称相等代替。停止只表示不接纳，已经留下来的前项仍要在真正执行时检查文件、权限与索引状态；不能把它读成一份已经成功的写入回执。
- **名称相同不验证正文，也没有跨角色同一主键。** 主键比较只针对 `String`，不查另一套不同索引的键、嵌入器输出或搜索排名。一次合批不保证没有重复文档或最终每条均计算成功，索引可否建立及文档如何变化应分别核对。

## 源码落点

- [批种枚举及主键提取](/D:/opensource-repos/search/meilisearch/crates/index-scheduler/src/scheduler/autobatcher.rs#L89-L151)：`DocumentOperation` 与其他不能直接套用同种规则的形态。
- [首次初始化与已有批累积](/D:/opensource-repos/search/meilisearch/crates/index-scheduler/src/scheduler/autobatcher.rs#L154-L307)：实际的索引主键、不同名称和待定猜测停止分支。
- [在文档候选上实跑的各组切片](/D:/opensource-repos/search/meilisearch/crates/index-scheduler/src/scheduler/autobatcher_test.rs#L368-L406)：`autobatch_primary_key` 的这些快照用于核对给定顺序和索引状态。
- [队列选择、索引主键读取与停止原因](/D:/opensource-repos/search/meilisearch/crates/index-scheduler/src/scheduler/create_batch.rs#L758-L837)：环境取空或实际值、传给自动合批器和进入实际批创建的位置。

## 参考

- [Meilisearch 自动批规则](https://github.com/meilisearch/meilisearch/blob/main/crates/index-scheduler/src/scheduler/autobatcher.rs)：本页据其源码和快照理解分路，不引用实际 Meilisearch 服务吞吐或结果。
- [Meilisearch 索引创建批次](https://github.com/meilisearch/meilisearch/blob/main/crates/index-scheduler/src/scheduler/create_batch.rs)：队列顺序、索引存在和主键取得在该处转入实际批。

## 与主核 / AI 的关系

文档进入 AI 检索库时，导入任务里的主键约束会影响它们能否在一次调度中一起处理。它不是模型参数，也不决定哪些词语可以合并、哪些查询应召回什么。当数据流出现重复文章或补写失败时，应看请求里的键和实际索引是否相同、批次如何生成以及最终任务状态；把本页主键分支当成搜索语义或全系统一致性检验，会高估一次合批能证明的事情。
