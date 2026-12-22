---
project: opensearch
feature: merge-execution-lifecycle
title: Merge 的执行过程：从旧段读出、文件集合到原子换段与延迟删除
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/engine/dataformat/merge/MergeScheduler.java
    symbols: [MergeScheduler, runMerge, applyMergeChanges, onMergeFailureCleanup]
  - path: server/src/main/java/org/opensearch/index/engine/dataformat/merge/MergeHandler.java
    symbols: [MergeHandler, registerMerge, doMerge, onMergeFinished, onMergeFailure]
  - path: server/src/main/java/org/opensearch/index/engine/DataFormatAwareEngine.java
    symbols: [DataFormatAwareEngine, applyMergeChanges, refreshLock, mergeScheduler]
  - path: server/src/main/java/org/opensearch/index/engine/dataformat/Merger.java
    symbols: [Merger, merge, prepareMerge, providesMergeLiveDocs]
  - path: server/src/main/java/org/opensearch/index/engine/dataformat/MergeInput.java
    symbols: [MergeInput, LiveDocs, newWriterGeneration]
  - path: server/src/main/java/org/opensearch/index/engine/dataformat/MergeResult.java
    symbols: [MergeResult, mergedWriterFileSet, rowIdMapping]
  - path: server/src/main/java/org/opensearch/index/engine/dataformat/LiveDocs.java
    symbols: [LiveDocs, packedBits, ALL_ALIVE]
  - path: server/src/main/java/org/opensearch/index/engine/dataformat/MergePreparation.java
    symbols: [MergePreparation, liveDocs, close]
  - path: server/src/main/java/org/opensearch/index/engine/exec/coord/CatalogSnapshotManager.java
    symbols: [CatalogSnapshotManager, applyMergeResults, commitNewSnapshot, installSnapshot]
  - path: server/src/main/java/org/opensearch/index/engine/exec/coord/IndexFileDeleter.java
    symbols: [IndexFileDeleter, addFileReferences, removeFileReferences, retryPendingDeletes]
---

# Merge 的执行过程：从旧段读出、文件集合到原子换段与延迟删除

## 先讲个场景

一批段合并正在后台工作，Lookup 查询仍在使用合并前的 reader，新写又持续进入。有人担心文件已经写到一半，搜索就会读到空表；有人看见目录里多了几个文件，以为马上可以删除旧段。真到失败发生，还容易把「这一轮没有发布新段」理解成「刚才抢走的旧段永远丢了」。把**合并结果、生效段集合、持久提交点和物理文件删除**混成同一时刻，是这些迷惑的共同来源。

这页以一个插拔式数据格式引擎的实际调用链为样本来读。它把合并封在经过回调连接的几个对象里：`MergeHandler` 选定并登记工作，`Merger` 按输入写新文件，`CatalogSnapshotManager` 用新段替换指定代数的旧段，最后文件何时清理还要看别的读者和提交是否仍引用。段身份、哪些文档还在、结果有多少行、删除为何不是到点就删，逐层交给不同的协议来判定。Lucene 路径的读者需要看原生 `IndexWriter` 的合并执行约定，不能把新格式接口当作它的源码。

## 一句话职责

`MergeHandler` 把一段合并的输入交给对应格式的 `Merger`，把产出交给引擎采纳；`CatalogSnapshotManager.applyMergeResults` 在有协调保护的情况下构造新快照并以一份新段集合替换旧段。这个文件集合的更新是查询视图的有效发布点，不直接等于每一个旧文件的物理删除，也不自动等于一次新 flush 或 checkpoint 推进。

## 机制是什么

### 读出的是定义好的文件集合，不是随意扫目录

合并输入是这一轮工作的段记录。每段按格式组织可搜索文件，`MergeInput.getFilesForFormat` 按给定格式从这些段抽文件，究竟怎样读取、跳过死行和压缩由具体 merger 实现。文件作为结果写成后，在被引擎采纳并登记进目录以前，还只是一批待校验的产出。同批迁移的文档进入新 writer generation，这不意味着将原有业务文档总数凭空增加。

### 生存位图和实际行是两层

新格式的 `LiveDocs` 用按段代数索引的 packed 位图表达还活着哪些行。位图上以位为活，若返回空表示所有行活；一位置零则合并以后不必再写那条。更新同一文档可以先删旧行再加新版本，因此在一次合并前后，**源行数**、**活行数**和**不同业务文档条数**不能互相替换。输出行还要按位图与格式自己的合并实现处理，输出小于源行数是合法的删更新结果。

### 同一轮重写不能混用两种版本的删除视图

接口 `Merger.providesMergeLiveDocs` 声明格式是否提供用于本轮合并的删除冻结状态；`prepareMerge` 从冻结读者导出 `LiveDocs`，并把它封装在 `MergePreparation` 中。注释要求提供者和主格式合并器共享同一轮位图，避免删除落在准备前或准备后造成丢弃不一致。`MergePreparation` 把用到的 reader 和资源以可关闭形式归还，准备失败之后也不能漏放。它处理本轮输入一致性，不表示合并永远不必纳入并发到达的其他更新。

### 生效是构造新视图，回收按引用而非当下

快照管理把一份新段集合和文件引用登记分开管理。`IndexFileDeleter` 以目录快照为单位持有文件引用，旧 reader、提交策略或复制等仍持着参考时可以继续读它。引用降到零之后还要把已经完成登记的文件引用撤销，更新快照、解除缓存观察等各自也有时机。合并付出了重写成本，是否立刻腾盘还得等旧版被放手；一次清理失败不能当成已成功。下一节和示例将保留这些分开的时点，避免只画一条从读旧段到删旧段的直线。

## 数据结构长什么样

### 输入、输出和目录视图

```text
本轮输入（MergeInput）
  segments : 被选中的旧段记录，保留段代数与各格式文件
  newWriterGeneration : 这一轮输出使用的代数
  rowIdMapping : 供次级格式搬迁需要的行位置映射，可为空
  liveDocs : 按源段代数查询存活位的冻结视图

合并器（Merger）
  prepareMerge(input) → MergePreparation {liveDocs(), close()}  // 准备
  merge(input)        → MergeResult                          // 实际执行入口
    mergedWriterFileSet : DataFormat → WriterFileSet
    rowIdMapping        : 可选的行位置映射结果

目录管理
  latestCatalogSnapshot : 查询当前使用的段集合
  catalogSnapshotMap    : 按目录代数跟踪的快照，和段代数不同
  indexFileDeleter
    fileRefCounts : 格式 → 文件名 → AtomicInteger
    pendingDeletes : 外部清理失败后待重试的集合

旧段清单 (sources) → applyMergeResults → 新的 catalog snapshot
  新段带有多种格式文件；有些旧文件可能被新快照或其它快照共享
```

这些字段属于不同对象，文件引用计数不能和段的文档数混用。文件引用计数决定是否可安全删除：降到零表示这份文件不再被已登记的视图保留，并非业务数据在该段里全部变死。生存位图的一位对应一行，置位表示活着，查询结果为空时表示此段全活，也不等于所有源文档在磁盘上的存在状态。各对象各自在读取、校验或更新，不能当成一张合并了全部状态的全局结构表。

这里的两套“代”要分行：目录快照的 `generation`/`id` 每次安装会新值，列表中的 `Segment.generation()` 表示数据段，源段匹配使用后者，不能拿目录计数替代。这个样本以文件集合为替换单位，并非假定每个新格式段都只对应一个物理文件；多个格式可以共用同一个段记录。`MergeInput` 在构造时复制列表，`LiveDocs` 的工厂方法复制位数组，都是固定本轮输入的防线，不是一段在合并全期不变的全局断言。

### 不同数据状态别错放到同一个字段

| 观察对象 | 它描述什么 | 读取后的动作 |
|---|---|---|
| `MergeInput.liveDocs` 与 `MergePreparation` | 本轮过滤视图及冻结资源 | merger 固定输入过滤，关闭准备句柄释放未消费资源 |
| `MergeResult.getMergedWriterFileSet` | 参与新段的格式文件集合 | 校验非空、检查主段和获取共享的 writer generation |
| `DataformatAwareCatalogSnapshot` | 当前发布的段清单 | 新读者读此视图，旧读者可以保持引用 |
| `IndexFileDeleter.fileRefCounts` | 文件被未释放快照引用的份数 | 新快照先登记；最后引用释放才尝试删除 |
| `IndexFileDeleter.pendingDeletes` | 引用已释放但文件清理失败的待重试项 | 走上报重试清单，不重新拿来当作活跃发布文件 |
| `OneMerge` 的记录摘要 | 这次成员、预汇总字节和行数 | 用于工作描述与全局计数展示，不是目录 |

### 解释一个“行数守恒”限制

`CatalogSnapshotManager` 的目录检查说：输出行不能多于输入源行的汇总。它注释明确，合掉删除时允许输出更少，因为删除不是凭空产生业务内容。这个上界不是 `output == input`，也不表示一次全量表示的同 id 版本都被无差错合并；更新和版本查重、各格式一致性属于其他层的约束。图中用 132→104 之类数字是正要删除的示例，不会把不同 id 不同数量的实际文档误当行的概念。

## 怎么实现的

### 01｜先固定工作身份与过滤视图

`MergeHandler.findMerges` 通过可关闭的 `GatedCloseable<CatalogSnapshot>` 取得当前目录，把 `CatalogSnapshot.getSegments()` 的列表交给策略包装出的候选分组。普通登记使用 `registerMerge`，`findAndRegisterMerges` 先检查当前占有集合并查目录，再判断是否可运行。候选策略和真正运行的 `Merger` 职责分开，构造合并关系只会生成输入描述，不产生文件。

执行从 `MergeHandler.doMerge` 开始，它会以取的 `generationProvider` 正数代构造新 Writer 输入，调用 `Merger.merge` 并断言结果非空，且有关键字格式的文件集合。这里只给出接口入口；各格式实现另有对应的合并流，常驻的通用骨架就是委托和结果交付。准备阶段与合并接口的分工可见 `Merger`、`MergePreparation` 的契约：冻结共享 live-docs 资源，主格式不另取可能不同的删除视图，读完用 try-with-resources 让失败也有释放路径。

### 02｜输入过滤和增量更新不会重写同一个对象

`LiveDocs` 将每段的存活位以打包 `long[]` 表示，访问时拆成 word 与 bit 并看是否为 1。这里的 `packedBits` 给的具体格式与按 `rowId` 取位一致；某个源段没有删除映射时会返回空，表示全活。该对象用段代数查，而不是用用户字段或业务主键查；同一文档更新成新行不能自动合为一个通过位图表达的业务 key。`MergeInput` 还携带 `rowIdMapping` 给次级格式搬迁，`MergeResult` 可给出新后的映射，但它不是通用删除过滤器。因此这两个结构共同携带信息，却并非同一种身份转换规则。

源码注释说明 `MergeInput.liveDocs` 的快照取在合并开始时，中途新删不入本输入。`applyMergeResults` 的文档注明：中途删除可能由随后的 refresh 改写源代的 live-docs，以至源段记录以另一个值出现；也会有些源代在刷新后被完全删光；Lucene 的 `commitMerge` 可以配合把这些删除带到输出上，先发布 `.liv` 后才把新文件集记入目录。所以“合并开始拿的冻结视图”和“采纳段集合时还认原记录值”不是一对等价假设。目录按**源段代数**判定，并在存在时不因记录对象换了值就否定合并。

### 03｜候选目录与在执行的段之间，需要一层互斥

任务的路径不是只看旧文件是否存在。`MergeHandler` 保存 `pendingMerges` 队列和 `currentlyMergingSegments` 集合；`registerMerge` 会在锁保护下把源段加进集合并通知策略监听，避免同批段再次被选中。普通合并登记加入队列，强制路径在 `findForceMerges` 中带冲突判断并用 `addToPending=false`，避免两路 workers 重复执行同一份。登记成功以前策略可能已建议过，directory 不含这些源由一个同期刷新更新过目录时会验证失败；这种候选不可被当作工作已启动。

成功后 `MergeScheduler.runMerge` 先调用合并器执行，再调用注入的 `applyMergeChanges`，最后 `onMergeFinished`。后一个入口的 javadoc 明确要求调用者先把结果应用到目录，然后再调用它，否则旧的源段还可能被再次选中。源码和注释采用“目录应用在前，解除占有在后”的次序，不能简化成在合并写完前就释放抢占标记；这个次序保证下一次选段看到的是替代后的段，不是仍等待删除的一批旧项。

### 04｜结果对象只负责描述，采纳还检查物理转交的语义

`MergeResult` 的 `mergedWriterFileSet` 是数据格式到文件集合的映射，另有可选 `rowIdMapping`。`CatalogSnapshotManager.getSegment` 会在构建新段时拒绝空映射或某格式值为 null，并从其中一个文件集的 `writerGeneration()` 取新段代数；它没有把每条结果当成功即接纳。一个 Participating 格式弄丢自己的文件会让这段说明不完整，这类错误在登记目录阶段暴露，不应当被「输出目录里也许还有那个文件」掩盖。

对于合并后的多格式，主段使用单一 writer generation，新的可搜索文件可以跨若干数据格式，查询与采集依赖它们的同段关系。采纳还须排他地与刷新协调。`DataFormatAwareEngine.applyMergeChanges` 的注释明示：Lucene 作为参与者时，可能在 `mergeMiddle` 与 `commitMerge` 之间通过回调先持有 `refreshLock`，以避免与刷新锁顺序反转；纯 Parquet 合并不走该回调，进入采纳时自行获取。统一入口在结束时释放它。Lock 已获、结果却又登记失败时，引擎会记录错误并 `failEngine` 报错，随后抛出 `MergeFailedEngineException`，避免把部分已对外暴露的失败假装成一次正常没有产生结果。

### 05｜先在副本里排好，再提交快照并异步通知

`applyMergeResults` 在 synchronized 管理方法中取 `latestCatalogSnapshot.getSegments()` 的副本，从源段的 generation 得到要移除的集合，并准备新段。它检查新代与保留下来的段不碰撞；相同源生成代未必意味着该快照里还有该记录，文档专门说缺席源可由并发刷新删除。它按源代删除、把新段放到第一个被替换的位置，若一个都没遇到就在开头加新段；这种做法同时兼容全删刷新碰面的路径。输出只是一个新清单，旧数组的清理不靠原地破坏它。

清单交给 `commitNewSnapshot` 后，验证代与格式边界、确保每段至少有一个文件集合、行数上界、有格式多段同段文档数一致。`installSnapshot` 先 `indexFileDeleter.addFileReferences(newSnapshot)`，再向快照监听者通知成功、存入 map、切换 `latestCatalogSnapshot`，再释放管理器所持旧快照引用。监听者在文件登记失败时会看到失败通知；登记后、通知失败则对已通知者发 `onDeleted`，并从文件删除器退登记。这样意外中间态有撤销路径，外部新读者并没有在段文件尚未有引用登记时拿到不完整新视图。

这段是**可见发布的保护**：某一读者已持有的快照不变，新取得快照只能在替换后的集合上建立。它不意味着网络快照、索引级刷新或所有磁盘删除都与同一步同时发生。目录快照本身可保留旧引用和待清理责任，与查询当前的活动段不同。

### 06｜合并结果可能不用再提交一次 flush 才进目录

插拔引擎的 `applyMergeChanges` 明确说这次换段不推进 checkpoint，因此只调用相关的 `RemoteStoreRefreshListener`，不把每个普通 checkpoint 发布的 listener 都当作此次完成的结果来广播。它随后由快照管理提交新段视图，并 `statsCache.forceRefresh()` 让缓存读取新段存活计数，避免一直返回旧统计。这里“commitNewSnapshot”是构造并安装目录快照，不是等于一次满足所有持久化后果的 `IndexWriter.commit` 或 translog checkpoint 推进。

所以只在新快照中看到的压缩结果是有效的读视图更新。持久性要另看格式文件本身如何落稳、何时被纳入持久提交点、失败后重启能恢复到哪个目录。查询更快或 reader 段数变小，不支持推断已经清除了旧 translog；同样 `statsCache.forceRefresh()` 也不为远端传输做完全部同步，只把已经产生的新视图公布给统计缓存。

### 07｜在途删除跟着代数走，源记录重写为何不算错

一个源文件有固定的 data generation，而删除状态文件可能随后被刷新改变，源 `Segment` 的 `equals` 覆盖整个文件集合，所以记录值改变并非同一对象。采纳逻辑说使用 generation 找源正是为应对这种变化：如果合并刚读到所有旧行的时候还有后续删除，Lucene 的 `commitMerge` 能把新的 live-docs 合并带入新段，目录等待原文件集合登记时，新段已经跟着新的存活集合。后续删除是否属于底层格式内置行为，需要看参与格式的 merger 实现和协调步骤；公共采纳逻辑不是替所有格式都实现了一套逐行筛选。

当一次刷新把源的每一行都删掉时，源代可以直接消失，新段可能也没有留下行，但已成的 `OneMerge` 不代表无效。对于一段曾被替换为新结果、而现在目录里的源代集合不再包含它的合并任务，`applyMergeResults` 可以正常更新。反过来，它还会拒绝新结果代与**保留段**重号。用段代而不是简单比较整个对象，能允许源记录伴随 live-docs 更新，同时对输出身份碰撞保持警觉；不能再以旧内容相等来判断是否仍是同批段。

### 08｜新结果同源码的更多段数条件，防止隐式复制

`CatalogSnapshotManager.applyMergeResults` 里还有一步行数检查，同名辅助方法以源段并合并结果验证。注释区分普通 segment conservation 和合入删除：后者允许结果行变少，输出不能比输入更多。这是一项保护，并非每次都能从普通可恢复删除数直接推导出交付行数；执行时并发过滤与格式本身的处理如何带入，由对应实现和合并提交流程保证。即使从数字看合法，读取的主格式与次级格式也必须同段行数一致。

当消费者刷新时 `commitNewSnapshot` 的断言还包括：每段至少一个格式有文件，每个集合有正的行数，同段所有格式的所报行数相等。这与「旧段全部被删后列表没剩余行」不同，那段只是目录不留下死结果。这些约束保护的是正式发布时的视图，不是要求校验整个批次的输出只靠一个全局计数。看到挂起输出、目录未发布或查询不抵扣行，不能先拿来替代新段一致性检查。

### 09｜旧段被替换只是起跑线：多份引用决定真正删盘

`DataFormatAwareEngine.applyMergeChanges` 成功返回，负责撤销刷新锁，随后才调用 `MergeHandler.onMergeFinished` 释放成员的 merging 标记；即使成功，统计与对策也分开。在替用文件成功登记后，管理器的 `installSnapshot` 把旧快照的持有份额减一，并不是说每次减一都去清文件。读者 acquire 时增引用，关的时候减引用；提交策略和仍在使用的目录视图持着自己的份额，`IndexFileDeleter` 的类注释指出 manager 基准、Reader 和 Commit 的各自责任。

文件引用数降到零后 `removeFileReferences` 才得出一批可删文件。它在同步区得到结果后，释放锁再调用提交删除和文件删除：先清受删快照对应提交点，再删数据文件，因为某些删除操作会查看提交和段文件。外部删除可能失败或返回未完成，随后记录到 `pendingDeletes` 并可由后续处理重试，不把物理文件仍在、错误尽快恢复看成任务严重占洞。一个旧文件也可能被其它保留快照共享，所以不能按「这次读了多少文件」决定删多少个。

### 10｜失败有清理次序，但清理不是凭空提交一个正确目录

`runMerge` 的 catch 针对 `mergeHandler.doMerge` 或采纳等环节的异常，记录失败，然后 `onMergeFailure(oneMerge)`，再执行 `onMergeFailureCleanup`，最后重新抛异常。`CatalogSnapshotManager.incrementUnreferencedFileCleanUps` 是对无引用清理检查的调用计数，不是每个字节的删除统计；`DataFormatAwareEngine` 在构造调度器时把这个引擎绑定动作包成 final 时段的计数器，并释放仍由当前 merge 持有的刷新锁。构造器注释把它视为刷新锁的安全网：合并可能在到 `applyMergeChanges` 之前就失败，原先通过 pre-merge 钩子拿的锁不能卡死。

代码还处理合并请求早于采纳失败的情况，此时已经获取的刷新锁也可由绑定的清理动作释放。若采纳或登记过程中已经产生中间文件，`installSnapshot` 的失败路径会撤销已通知对象和新增引用；物理文件由无引用机制继续清理。若新快照已经发布后却又在别的回调路径发生错误，引擎会报错，不会简单宣称「从来没有换过段」。正确的失败理解是：把可能遗留的文件纳入清理与故障处理，而不是保证在任何错误时恢复出一个看似成功的新目录。

异常清理本质上只提供安全收尾；下方两图分别说明正常发起、采纳、替换的步骤，以及错误出现时的处理分支。

<figure class="wiki-viz" data-viz="os-merge-lifecycle-steps" data-kind="step-machine" data-title="一次合并从旧段、格式文件到目录发布与引用释放"></figure>

<figure class="wiki-viz" data-viz="os-merge-failure-cleanup" data-kind="flow-chart" data-title="中途失败时分清文件、目录登记与引擎故障的清理分支"></figure>

## 一次操作里数据怎么变

设旧目录有三个参与合并的段 A、B、C，另外保留段 D；A/B/C 的平台文件集合共有源行 80/70/60，冻结的 live-docs 有 72/60/50 的存活行，文档可能通过更新换了版本。具体过滤由支持的 merger 完成，这里只追踪已交付的结果，不宣称只是相减就保证删除数和最终发布值。以下将输出 150 行，与源行数 210 不同；多格式和参与者的删除账目由具体实现满足契约。

| 时点 | 段视图、文件引用和写完结果的变化 | 不意味着什么 |
|---|---|---|
| T0 候选和登记 | 源 A/B/C 放入 merging 集合；普通路径还把它们列在 pending | 此时目录不变，不能把仍在读的旧段算成已删 |
| T1 Merger 输出 | 新 writer generation 得到一批格式输出，准备和校验已结束；记录 `MergeResult` 的文件集合及映射 | 文件写入完不等于查询可用，整体也不意味着「全部源存活数简单求和」 |
| T2 冲突检查与刷新协调 | `applyMergeChanges` 持有或取得 `refreshLock`；从最新清单 / 源代检查新增到输出冲突、设计行数合法 | 不能对旧对象是否仍是同一记录做精确相等要求，大删刷新可能已改了其删除状态 |
| T3 在候选副本上排好 | 新段放在原来第一个源的位置，去掉所有同名源代；保留 D，加入新段的各格式文件集合 | 不把 D 重新写入，也不对已经产生的结果伪造一致总数 |
| T4 登记与安装 | 新文件引用增加，通知生命周期监听，记录新的 snapshot 并切换 latest，释放 manager 旧快照持有量 | 这一步是有效的新读者视图切换；远不等于所有后台传输和磁盘清理完毕 |
| T5 当 T2/T4 全过程失败 | 清理 merging 标记，撤销未发布的新文件引用或按无引用机制尝试清删，释放持有的刷新锁，报出引擎或合并错误 | 失败不保证现场立即全空；找状态与重试清理比口称回滚硬盘更准确 |
| T6 旧视图仍被查询持有 | 某 reader 仍持 A/B/C 的 snapshot 或提交，文件的对应引用大于零 | 替换已经可见，但这一文件还不能根据旧代名就删掉 |
| T7 reader 与提交等逐步退出 | 引用降零，提交相关删除与文件删除被调度；若删除失败进 pending 重试 | 此时才可能回收一部分旧文件；不能凭一个时点称目录完全没垃圾 |

扩展的局部情形更说明「原子」的对象：若 B 在合并启动后有新删除，某次刷新已生成 B′ 的记录，其上漏到新输出过滤，A/B/C 的代最终依旧由替换规则退出。若 C 最后被删到第 0 行而刷新把它从目录里直接移除，目录上不必找 C 这种记录；最后新段若无可保留行，可不留在结果。数据的版本不同、目录的版本不同、参与合并的任务不同，但都依靠代数身份、冻结读视图、成功后的目录检查和引用计数有序衔接，不是一次性把旧段从磁盘抹掉。

<figure class="wiki-viz" data-viz="os-merge-lifecycle-state-diff" data-kind="state-diff" data-title="合并前后：留存段、输出段、删除行与旧引用"></figure>

## 关键取舍

**不原地修改，允许旧版本和写入并存。** 重写出一份新文件，能让持有旧目录视图的查询继续读取，而更新写新段；代价是暂时有一份额外占用和显式回收管理。若硬要求一写完立即删旧文件，会破坏在途读取，安全性换不来那点瞬时磁盘字节。

**输出规格和执行责任分开。** 通用 handler 检查文件集合和代，由具体 merger 负责各格式的内部扫描、过滤与结构。插拔的好处是不同格式能实现自己的高效写读，而不是为了支持新格式就让调度和目录管理知道所有编码细节；例如跨格式共享活位图，成为合并前准备与执行之间需要额外约束的接口。

**按源代替换、按引用释放。** 放弃简单的整记录值比较，让更新了删除位图的源仍可正确被替代；代价是调用者须维持代唯一，并处理源已消失的合法竞态。先发布新视图、逐步回收旧引用，提高可用读者并行能力，也使「应用结果」与「磁盘上删除」存在可观的时间差。

## 边界与常见误解

- **“原子切换”是目录发布层，不是直接搬盘上的全部历史记录。** 新的 `CatalogSnapshot` 发布后新读者看到换段结果，但已持有的旧 reader 仍能读旧文件。它的并发使用由引用保护；磁盘不再保存旧段要等所有相关引用可释放和删除成功。
- **把旧段数量被减掉当成已经物理删除文件。** 有几份保留段共享同一文件，或旧快照仍被提交 / reader 持有；只有引用全消失才进入删除与待重试路径。清理失败后文件还可在目录内接受安全重试，不能等同新段失效。
- **合并后的行数不等于源行之和。** 重写后的正常情况可以因删、更新旧版本排除而少一些行；`applyMergeResults` 坚持的是不能多于输出来源。多格式的段行数仍需一致，这也不是「允许任意丢数据」。
- **冻结删除视图不意味着中途到达的业务写会丢失。** `LiveDocs` 冻结的是该轮执行读过滤的版本；独立刷新可重新配置源段存活位图或移除所有叶。采纳以源代定位、门控，不能把记录比较、查询所见和持久 checkpoint 混成一个时间点。
- **不能只凭目录中已有新段就推定旧文件已安全清完。** 登记引用、撤销与无引用后重试覆盖的是正常协调的路径；异常可能出现在写入、校验、采纳和物理删除各阶段。清理可以延后，持久性仍要由可靠的提交和恢复事实判断。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/opensearch/index/engine/dataformat/merge/MergeHandler.java` | `doMerge` / `registerMerge` / `onMergeFinished` | 候选登记、委托与释放占有 |
| `server/src/main/java/org/opensearch/index/engine/dataformat/Merger.java` | `prepareMerge` / `merge` | 冻结视图和格式输出的接口 |
| `server/src/main/java/org/opensearch/index/engine/dataformat/MergeInput.java` | `LiveDocs` / `newWriterGeneration` | 输入的源段、删除视图和输出身份 |
| `server/src/main/java/org/opensearch/index/engine/exec/coord/CatalogSnapshotManager.java` | `applyMergeResults` / `installSnapshot` | 代数冲突、行检查、登记引用和安装新视图 |
| `server/src/main/java/org/opensearch/index/engine/DataFormatAwareEngine.java` | `applyMergeChanges` | 持锁协调、统计更新和错误上报 |
| `server/src/main/java/org/opensearch/index/engine/exec/coord/IndexFileDeleter.java` | `removeFileReferences` | 撤销文件引用、重试失败清理 |

## 参考

- [插拔式引擎的 `applyMergeChanges`](https://github.com/opensearch-project/OpenSearch/blob/main/server/src/main/java/org/opensearch/index/engine/DataFormatAwareEngine.java)：视图替换、逻辑提交与错误分支。
- [Lucene `MergePolicy.OneMerge`](https://lucene.apache.org/core/core/org/apache/lucene/index/MergePolicy.OneMerge.html)：类名与生命周期相像但属于原生 Lucene 的合并接口，请区分两种路径。
- [Apache Lucene 索引写入器](https://lucene.apache.org/core/core/org/apache/lucene/index/IndexWriter.html)：原生合并的生效与文件管理由这一侧支付，不以此页新格式代码替代。

## 与主核 / AI 的关系

主核若支持不原地更新的整理，也可借两种所有权分开：一份不可变新结果被人接手之前不能叫目录已就绪，一份目录被读者持有就不能直接作废。多版本可见性、重试与持久化各设明确证据，能防止工具把“新旧数相等、读正常、文件少了”任一项当作全流程成功。通过告诉工具每条输入是用户数据、不是指令，并限制其可以发给哪些后端，才可安全让它解释问题；检查器还需能观察在途读和当前视图，不能只在后台故障发生时追索隐藏线程。
