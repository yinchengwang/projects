---
project: quivr_main
feature: version-publication
title: Version 不可变发布与 Publication 原子事务
page_type: feature
schema_version: 2
refs:
  - path: internal/content/content.go
    symbols: [Publication, Materialize, objects, PartBlob]
  - path: internal/adapters/postgres/content.go
    symbols: [Publish, publishAttempt, preparePublication, Work]
  - path: internal/adapters/postgres/journal_preparation.go
    symbols: [prepareJournal, insertPublicationVersion, insertPublicationBlobs]
  - path: internal/adapters/postgres/derivatives.go
    symbols: [insertVersionMedia]
  - path: internal/adapters/postgres/serving_projection.go
    symbols: [queueServingProjection]
  - path: internal/adapters/postgres/versions.go
    symbols: [VersionStatus, versionStatusRow, enrichmentBlocked]
---

# Version 不可变发布与 Publication 原子事务

## 先讲个场景

你往 quivr 里提交了一篇更正稿，`Accept` 立刻返回了 `202` 和一个 `pending` 的 Receipt。你以为这就等于「文章已经进系统了」。可这时你去查这条 Record：拿不到正文，搜不到这篇稿子，`current_version_id` 还指着上一版。你开始怀疑是不是接口坏了。

其实没有坏。`Accept` 做的只是**预约**：它在 `accepted_revisions` 里记下一条「这条身份、第几个序号、这次内容的摘要是什么」，在 `ingestion_receipts` 里留下一张还没结论的票，然后就把请求放行了。真正把字节变成「一个永远不变的 Version」的，是后台 worker 稍后跑的一趟 `Materialize`，走到终点是 `MaterializationStore.Publish` 那一趟事务。发布之前，Version 这行在数据库里根本不存在；发布之后，它的行、它的 Part、它的 Blob_part 与 Derivative 记录、Receipt 的终态结论、对外事件，一起出现，或者一起不出现。

更吓人的情形在并发里。一篇稿子提交后被撤了稿，worker 却不知道，还在捧着归一化好的正文往下走。quivr 的处理是：发布事务在真正落行之前，要把「预约时记下的摘要」和「这次要发布的内容摘要」对一遍，再问一句「这条 Record 还在不在围栏里」。对不上或者被撤了稿，这次发布就不是「写一个残缺版本」，而是把 Receipt resolves 成 `conflict`，`version_id` 置空，一行 Version 都不产出——你重查 Receipt，看到的是 `outcome=conflict`、`processing=blocked`，而那条 Record 的历史版本纹丝不动。

这个中途的场景还有一种：同一个 Version 被两个 worker 同时发布。第一个提交成功，第二个进来时发现 Version 行已经存在。第二个**不是错误**，它被 resolves 成 `duplicate`，不重复写行、不重复发 `record.materialized` 事件。三种结局，`created`、`duplicate`、`conflict`，都是同一次 guard 读取算出来的，没有谁是靠「事后查日志补记」的。

这一页讲的就是这一趟事务：`Materialize` 在事务外做完什么重活，`Publish` 入口如何分道，`preparePublication` 如何先在 savepoint 里试写、再拿新鲜的栅栏读复核、最后决定三种结局，以及发布完成后 `baseline_ready`、`current_version_id`、`searchable` 为什么**都还没有动**。三层身份本身和 Receipt 的幂等判定在相邻页；这里只讲「预约怎样变成不可变 Version」。

## 一句话职责

`content.Service.Materialize` 在事务外把已接受的 `Work` 变成一袋不可变对象（规范化文本 Blob、Manifest Blob、每个文本 Part 在规范文本里的字节区间、Blob Part 与 Derivative），再交给 `MaterializationStore.Publish`；后者在**一个 PostgreSQL 事务**里先于 journal 栅栏在 savepoint 中试插 `record_versions` 与 `version_parts`，栅栏之后重读一遍 guard（预约摘要、`withdrawn`、Version 是否已存在），据此把 Receipt 写成 `resolved` 的 `created`/`duplicate`/`conflict`、追加 `record.materialized`（仅 created）、`receipt.resolved` 与队列观测，并在同一事务里按需排队 serving projection——任一步失败整批回滚，搜索投影重放时永远看不到半篇文档。

## 机制是什么

### 它解决什么

三个问题，对应事务的三个层次。

**第一，「半篇文档」必须不存在。** 一次发布要写的东西是横跨五六张表的：一行 `record_versions`、每个文本 Part 一行 `version_parts`、每个 Blob Part 一行 `version_blob_parts` 及其衍生物、一行 Receipt 状态改写、两到三条 `change_events`、外加可选的一条 `serving_projections` 排队行。如果它们分属多个事务，中途崩溃就会留下「Version 有了但 Part 缺一半」或「Receipt 说 created 但没有事件」的残局，下游的重放、订阅与检索都会在半截事实上打转。quivr 的回答是把它们塞进**同一个事务**：`publishAttempt` 只做三件事——开事务、`preparePublication`、提交。准备阶段生成 `finish` 闭包返回前，所有写要么在可丢弃的 savepoint 里，要么还没有发生。

**第二，「同一条预约被重复发布或被过期发布」必须收敛成明确结局，而不是抛错或写两遍。** worker 是至少一次执行的：租约过期、进程崩溃、组提交回退，都会让同一份 `Work` 被 Publish 第二次。`preparePublication` 开头的 guard 读直接回答三个问题——这张 Receipt 解决了吗、预约时的 digest 和这次的 digest 还对得上吗、这条 Record 被撤了稿吗、这个 Version 行已经在吗。已 resolved 的 Receipt 直接返回 `nil` 结束，不再校验 Blob、不再写任何东西（重放的 Publication 里装什么都不重要）；摘要对不上或被撤稿走 `conflict`；行已存在走 `duplicate`；全新走 `created`。幂等在这里不是「重试的安全性」，而是**结局的确定性**：同一个 `Work` 发布一百次，数据库里只多一行 Version、只多一条 `record.materialized`。

**第三，「发布那一刻的真相」必须在锁内重新读，而不是用锁外读到的旧快照。** 在 Publish 之前，Withdraw 可能插进来，另一个 worker 也可能先一步提交。`preparePublication` 的做法是读两次：第一次在 `lockProjectionRouting` 与 `lockJournalRecord` 之后、无栅栏地预读，用来决定值不值得试插；第二次在 `readJournal` 的 journal 栅栏（`FOR UPDATE OF rc`）之后重读，才真正决定 outcome。两读之间状态变得最坏情况只是白做一次 savepoint 试写——试写在 savepoint 里，丢掉它等于撤销它，栅栏重读随即重新取数。这个「先投机、后复核」的序列，是这一页最核心的并发写法。

### 它不解决什么

四条边界，都是读代码时最容易高估它的地方。

- **发布不写 `baseline_ready`，不搬 `current_version_id`，不写向量。** 插入 `record_versions` 的那条 SQL 里 `baseline_ready` 取列默认值（未就绪），`processing` 写 `queued`（或隔离时的 `blocked`）。`current_version_id` 的推进一共有三条已核写路径，全部在发布事务之外、且都带条件：批量流水线在 `guard.desired == seg.VersionID` 时、规范投影的 `promoteCanonical` 在 `desired == seg.VersionID` 时、serving 投影路径在 `(desired_version_id=$3 OR current_version_id=$3)` 时。发布只把 Version 变成「存在」，它变成「当前且可搜」是后面 baseline 与 promotion 两站的事。把这三件事混为一谈，就会误以为 Receipt 一旦 `created` 就已经可搜索。
- **发布不重跑 Manifest 的结构校验。** `CheckManifest` 在接受与归一化路径上共有四处复用（提交侧、路由 Blob 的归一化输出侧等），但 `Materialize` 拿到的 Manifest 已经是引擎自己认过的形态，`objects` 只做序列化与落对象。发布事务 guard 只比 digest 与 withdrawn，不做结构复检——结构合法性不是这一站的问题。
- **发布不管对象存储里的字节是否「后来被删」。** 对象在事务**外**先由 `Blobs.Put` 写入，事务里只登记它们的键、哈希与大小（`insertPublicationBlobs`）。字节本身不在事务里，回滚不会删对象。内容寻址让这一点安全：同样的字节映射到同样的键，重放只是覆盖同键，孤儿对象是无语义的不可变字节，不会被误读。物理回收是 purge 路径的事，不在这一页。
- **发布不检查 Corpus 是否 archived。** 这和接受路径是同一个口径：`accept` 不查 archived，归档挡的是读、目录与投影授权，不是写。发布事务的 guard 里也没有 archived 这一项；一篇在归档期间被接受的稿子，发布照样完成，只是不会进入默认检索的可见集合——可见性由读取谓词在读时判定。

### 上下游是谁

- **上游**：`Service.Materialize` 按 receipt id 取 `Work`，而 `Work` 的读法是 `ingestion_receipts` 按 `(organization, record_id, slot)` JOIN `accepted_revisions`——一条 Receipt 若没有对应预约行（例如撤稿 Receipt），`Work` 直接返回错误。对路由 Blob，`Materialize` 先走 `routedManifest` 拿归一化结果（或回退、或隔离诊断、或 `errWithdrawn` 短路），对普通文本则直接用 `ManifestFor(command)`。任一失败都先 `Progress` 把 Receipt 标成 `retrying` 再返回错误，语义是「这次发布还没发生，你可以再来」。
- **下游（两个方向）**：其一是**基线与检索投影**——Version 落行后，baseline 流水线在后续事务里把它标成 `baseline_ready`、`retrieval_ready`，再由 promotion 把它推成 current；其二是 **serving projection 排队**——发布事务内若判断这条路径的 pinned owner 还没在服务本 Version，就在同事务里 `queueServingProjection` 入队，后续由 serving 通道补覆盖。两个方向都只读到已提交的 Version 行，发布事务不等待它们。
- **邻居（批量组提交）**：单条走 `publishAttempt`；`CommitIngestion` 的组路径把同组织、不同 Record 的多个成员放进一个事务，先对每个成员 `preparePublication`、再统一收口。组失败先整批回滚，再按成员逐个回退——发布成员单独走组、基线与向量成员各自走自己的 attempt。这一条是「大队一起走、走不动就拆开走」，细节在后面专节。

<figure class="wiki-viz" data-viz="quivr-publication-sequence" data-kind="sequence-diagram" data-title="Work 取件到发布提交的往返：Materialize 在事务外写对象，Publish 在事务内试插、栅栏重读、三结局、提交"></figure>

## 数据结构长什么样

### Publication：一袋不可变对象，六个槽位

`Publication` 是这一页的主角，它**不是一行数据库记录**，而是「事务外已经写好的对象」的一张装箱单。事务里引用它们，但不搬运它们的字节。

| 字段 | 类型 | 内容 | 谁写 |
|---|---|---|---|
| `Normalized` | `Blob` | 规范化文本对象（全体文本 Part 拼接，Part 间以换行分隔） | `objects` |
| `Manifest` | `Blob` | Manifest JSON 的对象 | `objects` |
| `Parts` | `[]PartBlob` | 每个文本 Part 在规范文本对象里的字节区间 | `objects` |
| `BlobParts` | `[]BlobPart` | Blob 型 Part 的事实清单（媒体类型、尺寸、朝向等） | `blobParts` 与 `withMedia` |
| `Derivatives` | `[]Derivative` | 每个 Blob Part 旁的派生对象（缩略图等） | `withMedia` |
| `Quarantine` | `*Diagnostic` | 非空时这篇 Version 以隔离态发布 | `Materialize` |

两个细节决定了读懂本页。第一，`Parts` 里的每个 `PartBlob` 同时背着区间与对象：`Pack.Offset` / `Pack.Length` 是它在归一化文本对象内的字节位置，`Blob` 字段则一律指向同一个 `Normalized` 对象——所有文本 Part 共享一个大对象，靠区间互相区分。这和「每个 Part 一个文件」完全不同：它让「读某一段」变成一次带偏移的区间读，而不是一次未知长度的整对象读取。

第二，`BlobParts` 与 `Derivatives` 的注释写的是「recorded in version_blob_parts and version_derivatives in the same transaction as the Version」。它们是**同事务登记**的事实，不是事务后补记的。登记的 SQL 还做了一道防伪：Blob Part 的媒体类型、字节数、哈希从 `verified_blobs` 读，不从 Manifest 读（后面的专节细说）。

### Work 与 Version 行：预约的账本与发布的成品

`Work` 是 `Materialize` 从账本里取出的工单，它的字段是发布 guard 的全部输入：组织、Receipt id、Record id、Version id、Digest、Slot、Order、Position、PredecessorID，再加整条 `Command`（落行时要写 Provenance 与 Extensions）。注意它**没有** BaselineReady、没有 Current 之类的状态字段——工单只回答「要发布什么」，不回答「发布后算不算数」。

Version 落行后在 `record_versions` 里的关键列如下。发布事务写其中前半部分，后半部分留给基线与富化：

| 列 | 发布时写入 | 后续谁改 |
|---|---|---|
| `materialized_at` | `clock_timestamp()` | 不变 |
| `baseline_ready` | 列默认值（未就绪） | 基线事务置真 |
| `processing` / `error_code` | `queued` / 空（隔离时 `blocked` + 原因码） | 基线与富化推进 |
| `quarantined` / `quarantine` / `quarantine_stage` | 隔离发布时置真、`normalization` | 隔离解除路径 |
| `enrichment_state` | 列默认值 | 富化阶段 |

读侧把这些列折成公开视图是 `versionStatusRow.status()`：`processing` 为 `running`/`retrying` 时 `Availability.State` 是 `building_baseline`；`baseline_ready` 为真时是 `retrieval_ready`；`quarantined` 为真时覆盖为 `quarantined`。`Current` 是 `r.current && !withdrawn && !quarantined`，`Searchable` 是 `baseline && Current`——两个二次否决（撤稿、隔离）都在读时现算，不存在存量列。发布完成的 Version 现算出来必然是 `materialized`、不可搜，因为 `baseline_ready` 还是假的。

### 表与约束：六张表一起出现，或者一起消失

一次成功发布在事务内实际触碰的表，用下表收口。`change_events.event_id` 是 `NOT NULL UNIQUE`，这是「事件只发一次」的存储层靠山，与事件身份的稳定派生配对，见后面的专节。

| 表 | 发布事务的动作 | 失败时 |
|---|---|---|
| `content_blobs` | 按哈希去重插入（`ON CONFLICT DO NOTHING`） | 随事务回滚，不留半截登记 |
| `record_versions` | 插入一行（`ON CONFLICT (organization,id) DO NOTHING`） | 已存在则整批走 `duplicate` |
| `version_parts` | 随 Version 行同 CTE 批量插入 | Version 未建成则一条都不插 |
| `version_blob_parts` / `version_derivatives` | JOIN `verified_blobs` 登记，与 Version 同事务 | 未验证的 Part 连带其衍生物被丢弃 |
| `ingestion_receipts` | `state='resolved'`，写 outcome/version/processing/error | 回滚则 Receipt 仍 `pending`，可重跑 |
| `change_events` | `record.materialized`（仅 created）、`record.quarantined`（仅隔离）、`receipt.resolved` | 与 Receipt 状态同生同死 |
| `serving_projections` | 条件满足时同事务入队一条 | 失败随事务回滚，不留悬空工单 |

这一集的主键约定值得单说：`record_versions` 的行由 `(organization, id)` 唯一确定，而 `id` 本身是工单里现成的 Version id。重复发布撞上主键时 CTE 返回零行，`created` 为假，后续所有 Part 插入因为 `FROM version` 选不出行而**一条都不写**——这不是靠应用层先查，而是靠关系代数天然短路。同理，`content_blobs` 按 `(org, sha256)` 派生的 id 去重，同一份字节被一百篇文档引用也只登记一次。

### 事件身份：为什么「只发一次」有两个靠山

`record.materialized` 的 `MutationID` 直接是 Version id，`receipt.resolved` 的身份是 Receipt id 加 kind。加上 `eventID` 的派生方式（`StableID("event", org, kind, resource, identity)`）与 `event_id` 列的 `NOT NULL UNIQUE` 约束，同一个 Version 的 materialized 事件在任何次重放里都算出同一个 `event_id`：第一次 Publish 正常插入，第二次 Publish 即便 guard 逻辑失效想再插，唯一约束也会拒绝。`preparePublication` 里还有一层应用内短路——`exists` 为真直接走 `duplicate` 分支、根本不排队这条事件。两层各管一段：应用层省一次无谓写入，存储层保证绝不重复。

## 怎么实现的

### 第一步：Materialize 先取工单，已 resolving 就直接走人

`Materialize` 的开头是纯读路径：`Work(ctx, org, receiptID)` 一次 JOIN 读出 `Work` 与一个 `done` 布尔（对应 Receipt 的 `state == "resolved"`）。已 resolved（含此前被别的 worker 发布完成、或被 withdraw 路径以外的任何方式解决的 Receipt）直接返回 `nil`——注意这是**不报错的成功**，调用方无需区分「我发布了它」和「它早已发布完」。

未 resolved 时先 `Progress` 把 Receipt 标成 `running`（只更新 `pending` 的行，`UPDATE ... WHERE state='pending'`，所以不会覆盖已终结的行）。这一步纯粹是给外部观测一个「正在处理」的视图，失败时后面每条错误路径都会再 `Progress` 成 `retrying` 并写上原因码——`blob_verification_unavailable`、`normalization_pending`、`publication_unavailable` 三码分别对应「对象读不到」「归一化还没产出」「事务没提交」。这组码的含义是「这次发布没有发生，请再来」，与终态 `source_revision_conflict` 的「这次发布已经在逻辑上被否决」严格分开。

工单之后分岔：`Content.Kind == "blob"` 的走 `routedManifest`（归一化往返，细节是相邻页的主题），其余用 `ManifestFor(command)` 直接折出 Manifest。其中一个分支必须单说：路由归一化返回 `errWithdrawn` 时，`Materialize` **不报错误绕道**，而是拿着一个空的 `Publication{}` 去调用 `Publish`。空装箱单意味着什么？进入 `preparePublication` 后 guard 读到 `withdrawn=true`，outcome 走 `conflict`，Version 不落行，Receipt 以 `source_revision_conflict` 终结，`processing='blocked'`。这是刻意的「让发布事务自己宣布死刑」：归一化侧只是探到围栏，真正写结论的还是发布事务——否则 Withdraw 与 Publish 之间会多出一个无事务保障的中间状态。

### 第二步：objects 在事务外并发写两个对象，再拼装箱单

`objects(ctx, org, manifest)` 是重活外置的那一半。它做四件事：

1. **算规范文本与区间。** `normalizedBytes` 按 `writeNormalized` 的规则把全体文本 Part 的正文拼成一条字节序列，Part 之间插入单个换行，并在 `addPart` 回调里记下每个 Part 的起始偏移与长度。拼装严格按 Manifest 的 Parts 顺序进行，非文本 Part 直接跳过。区间就是日后 `version_parts.pack_offset/pack_length` 两列的取值——一段在规范文本对象里的相对地址。
2. **并发写两个对象。** Manifest JSON 的编码与规范文本各自调一次 `Blobs.Put`，而且是显式并发：一个 goroutine 写 Manifest，主流程写规范文本，最后汇合。两者互不依赖（Manifest 里并不内嵌规范文本的字节），等它们都写完再继续。任何一个失败，`objects` 返回对应的 `canonical text/manifest publication unavailable`，外层只标 `retrying`，事务永远不会开始——对象存储慢或抖动被隔离在事务之外。
3. **回填 Part 的 Blob。** `Parts` 先只有 Key/Role/区间两件套，随后统一把 `Blob` 字段回填为刚写好的 `Normalized` 对象：全体文本 Part 共用这一个对象，差异仅在区间。
4. **产出 BlobPart 清单。** `blobParts(manifest)` 从 Manifest 里挑出 Blob 型 Part，生成 `BlobParts`；归一化路径额外经 `withMedia` 把归一化器产出的媒体事实（宽高、方向、是否已校正）按 PartKey 合并进对应条目，并把合法的 `Derivatives` 附上。注意合并规则：Derivative 只有当其 `PartKey` 在装箱单的 BlobParts 里存在时才收——悬空的派生事实在装箱阶段就被丢弃，不会拖到落行才发现。

装箱完成、挂上 `Quarantine` 诊断（如果有）、合并媒体事实之后，才调用 `Publish`。这条边界的含义是：**进入事务时，字节已经全部就位，事务只剩下登记与裁决**。事务里的任何回滚都不需要、也无法撤销对象写入，靠的是内容寻址的幂等覆盖。

### 第三步：Publish 入口分道，隔离发布不走组提交快捷径

`MaterializationStore.Publish` 的前四行就是分道。`Quarantine == nil` 时先试 `EnqueueIngestion` 以 `CommitMaterialization` 身份入组：若当前上下文挂了 journal group，它只把这一成员登记进组并返回 `handled=true`，真正的落事务推迟到组收口时统一发生，`Publish` 当场就返回入队结果；没有组上下文则落空，继续走直连路径。`Quarantine != nil` 时**跳过入组**，直接走 `retryJournalWrite` 包裹的 `publishAttempt`。

为什么隔离发布拒绝入组？组路径里成员的 `CommitMaterialization` 要求 Publication 不带 Quarantine（`commitIngestionGroup` 对带隔离的成员直接判 `ErrInvalid`）。深层原因在事件语义：组提交的 pipeline 把事件延迟到统一 append，而隔离发布要立刻配对发出 `record.materialized` 与 `record.quarantined` 两条事件并把 Version 以 `blocked` 态落行；把它塞进组会让「一组里部分成员隔离、部分正常」的结局表达变得含混。直连路径用单事务的朴素形态处理它，反而更直白。

直连之外还有一层重试：`retryJournalWrite(ctx, "Publish", ...)` 只对死锁类冲突做有界退避重试。与接受路径同理，连接错误与「提交结果未知」不重试——对象已经写好、事务可能已提交，此时发布到 `preparePublication` 的重放短路恰好会把重跑收敛成无操作，所以一次「假装成功的 Publish」对调用方的语义仍然是正确的，这正是后面 pre-read 短路存在的理由之一。

### 第四步：preparePublication 先在 savepoint 里试插，再进发布闭包复核

这是全页最密的一步，拆开看它的序列。`preparePublication(ctx, tx, w, publication)` 在事务里做四段：

**其一，拼 guard 读。** 一条 SQL 读四样东西：Receipt 的 `state`；按 `(organization, record_id, slot)` 从 `accepted_revisions` 取预约时的 `digest`（`reserved`）；Record 的 `withdrawn`；`id = w.VersionID` 的 Version 行是否存在（`exists`）。参数全是工单字段。源码把它命名为 `read(fence bool)` 闭包：`fence=false` 时是普通 `QueryRow`，`fence=true` 时走 `readJournal` 并带 `FOR UPDATE OF rc`——也就是对这张 Receipt 行拿排他锁后在同一语句的新鲜快照里读。

**其二，拿两把前置锁再预读。** 先 `lockProjectionRouting`（投影路由的 advisory 锁），再 `lockJournalRecord`。这里要纠正一个常见的口头简化：`lockJournalRecord` **不是乐观锁**，它没有版本号比较。它做的是 claim 与 `SELECT ... FOR UPDATE` 的组合——并行 journal 模式下在 `journal_request_claims` 上先 `INSERT ... ON CONFLICT DO NOTHING` 再 `SELECT ... FOR UPDATE` 串行化同 Record 的写者，legacy 模式下串行化点由 `organization_journals` 的journal 行锁承担。它与 `lockJournal`、`readJournal` 的仓库级辅助函数共享同一套「先路由锁、后 journal 锁」的顺序纪律。预读放在锁之后，是为了让 `reserved`/`withdrawn`/`exists` 三值至少与刚才的持锁时刻对齐。

**其三，预判与 savepoint 试插。** 预读若是 `resolved`，立刻返回 `(nil, nil)`——包装层 `publishAttempt` 见到 `finish == nil` 直接提交空事务返回。这是一条纯短路：不校验 Blob、不试插、不排队。预读若显示 `reserved == w.Digest && !withdrawn && !exists`，则进 `prepareJournal`：非组上下文时它在同事务里 `Begin` 一个 savepoint 子事务，调 `insertPublicationVersion` 把全部登记写进去，子事务**不提交**，只保持 opened 状态；组上下文且已持 journal 锁时不能套 savepoint，直接在原事务上写（组路径另有惩罚：写不进新行就报 `ErrGenerationChanged`）。试插的全部结果此刻都是「可撤销的草稿」。

**其四，返回 finish 闭包，裁决推迟。** 前面三段都不代表决定已下——它们只是准备材料。真正的裁决在闭包里，闭包由调用方在确认要收口时调用。这层「prepare 与 finish 分离」是给组提交留的接口：组收口时先让所有成员把草稿写完、拿到自己的 finish 闭包，再统一执行 finish、统一 append 事件、统一提交。单个成员的 finish 若发现 guard 变了，组就整批回滚。

### 第五步：insertPublicationVersion 的 CTE 为什么天然防重

`insertPublicationVersion` 只有百来行，但它的 CTE 形状是整页防重的支点。入口先调 `insertPublicationBlobs` 登记对象行（按 SHA-256 排序后逐条 `INSERT ... ON CONFLICT DO NOTHING`，id 由 `StableID("blob", org, sha256)` 派生——同字节同 id，不同组织同哈希互不干扰）。

主 CTE 一条 SQL 写完三件事。第一段 `INSERT INTO record_versions ... ON CONFLICT(organization,id) DO NOTHING RETURNING id`：冲突时产出零行。列清单里 `materialized_at` 取 `clock_timestamp()`，隔离时 `quarantined_at` 与 `quarantine_stage='normalization'` 一并写入，`processing` 隔离为 `blocked`、正常为 `queued`。注意它**不写** `baseline_ready`（留列默认值）、**不写**当前性任何列——发布写的是「存在」，不是「可搜」。

第二段 `INSERT INTO version_parts SELECT ... FROM version v CROSS JOIN unnest(...)`：它从第一段的产出行出发。第一段零行时这一段选不出任何东西，Part 一行都不写；第一段一行时全部 Part 一次批量写入，区间两列取自装箱单的 `Pack`。第三段 `SELECT EXISTS(SELECT 1 FROM version)` 把「这次到底是我建的吗」作为布尔值返回，赋给 `created`。后续代码的一切判断都建立在这面旗上：`duplicate` 的判定、组路径的 `!created` 惩罚、媒体登记的触发条件，全是它。

创建成功时（且仅此时）才追加 `insertVersionMedia` 登记 BlobPart 与 Derivative。失败（重复）时它不调——重复行已在库里，媒体事实以第一次为准，重放不改写不可变事实。这条「写路径幂等、读路径现算」的分工，与表结构一节讲的 `ON CONFLICT DO NOTHING` 约定是一致的。

### 第六步：insertVersionMedia 从 verified_blobs 取事实，悬空派生自动丢弃

Blob 侧的登记有一道独立于 Manifest 的验证。`insertVersionMedia` 的 CTE 是两段式：先 `INSERT INTO version_blob_parts ... SELECT ... JOIN verified_blobs b ON b.organization=$1 AND b.blob_id=p.blob_id`，媒体类型、字节数、哈希全部从 `verified_blobs` 这张已验证表取，宽高、方向、是否校正、父键从装箱事实取；然后 `INSERT INTO version_derivatives ... JOIN blob_parts` ——衍生物只能挂在**本条 CTE 实际写成的** blob_parts 行上。

这套写法的必然结果有两条。第一，Manifest 里声称某种媒体类型、而验证表里记的是别的数字时，落行的是验证表的数字——内容事实不听声明方。第二，某个 Blob Part 因为 Blob 未验证（JOIN 落空）没写成行时，它的 Derivative 即使装在箱里也一并落空，不存在「派生图挂在了一个不存在的 Part 上」的悬空行。外键之外还有这层 JOIN 兜底，注释里写得很直白：「so a part dropped for an unverified Blob drops its derivatives too」。

`replaceVersionMedia` 是隔离重发布的对应物：先删旧的两张表行再调 `insertVersionMedia`。但常规发布路径上它不会出现——正常 Version 的媒体事实只在 created 时登记一次。这一节的边界要明确：发布登记的是**事实**（哪份验证过的字节、什么尺寸、派生指向谁），不是**可用性**。BlobPart 存在不代表 Part 可读，Part 可读还要过 quarantine、withdrawn 与 ACL 的读时谓词。

### 第七步：finish 闭包在新鲜栅栏下重读，算出三结局

`finish` 闭包的第一行就是 `read(true)`：`FOR UPDATE OF rc` 地重读 guard，锁住这张 Receipt 后四值全是最新已提交状态。之后按表裁决：

| guard 状态 | 结局 | Receipt 写什么 | 事件 |
|---|---|---|---|
| `state == 'resolved'` | 重放（`errJournalReplay`） | 不写 | 不发 |
| `reserved != w.Digest` 或 `withdrawn` | `conflict` | `outcome=conflict, version_id='', processing='blocked', error_code='source_revision_conflict'` | 仅 `receipt.resolved` |
| `exists` | `duplicate` | `outcome=duplicate`，`version_id` 填工单的 | 仅 `receipt.resolved` |
| 其余且 `created` | `created` | `outcome=created, version_id` 填工单的，`processing='idle'` | `record.materialized` + `receipt.resolved`（隔离时加 `record.quarantined`） |

中间有一段专门处理「试插后 guard 变了」：若 stage 存在而此刻 `reserved` 对不上、或 `withdrawn` 翻真、或 `exists` 变真，非组路径先把 savepoint 子事务整体 `Rollback`（随后必须重新 `readJournal` 拿栅栏——回滚释放了锁，原来那次栅栏读作废），`created` 复位为假，再重读一次；若重读为 resolved 就安静返回。其语义是「草稿作废，一切重来」，而不是「带着旧草稿硬提交」。组路径在此处不回滚而直接报 `ErrGenerationChanged`，因为组事务的 savepoint 语义与整体回滚的成本模型不同，整批重试比局部修正便宜。

还有两个出口错误值得单记。`reserved == nil`（预约行不存在——工单的 slot 在账本里找不到）返回 `pgx.ErrNoRows`，这是数据完整性错误而非业务结局，上层会当成可重试故障处理；`created` 之外的其余路径若 `stage == nil`（预读时条件不成立却又没走到拒绝分支）报 `ErrGenerationChanged`，属于代际已变的信号。这些都不是 `conflict`——它们表示「这次 Publish 的前提不成立，请重新取工单再来」，与「前提成立但逻辑上否决」的 `conflict` 是两种不同的失败模型。

### 第八步：事件与 Receipt 在同一个 batch 里下行，serving 排队尾随

裁决之后是下行写，都在_finish_ 的同一个 `pgx.Batch` 里排队、一次发出：Receipt 的 `UPDATE`、`receipt.resolved` 事件、`observeRecordInBatch` 的队列观测。`record.materialized`（及隔离时的 `record.quarantined`）排在 Receipt 更新之前同批发出——顺序在同一事务内不改变原子性，它改变的是事件在 journal 中的位置序号。

`record.materialized` 的身份构成是 `(org, "record.materialized", "record", recordID)` 经 `eventID` 派生，`MutationID` 取 Version id；`record.quarantined` 的 `MutationID` 是 `StableID("quarantine", versionID, code)`，同一 Version 同一原因码只会算出一个事件 id。`receipt.resolved` 以 Receipt id 为身份。加上 `change_events.event_id` 的 `NOT NULL UNIQUE`，三条事件在重放下都只会出现一次。测试里数事件条数的断言守的正是这一点。

batch 发送成功后还有尾随写：仅当 `versionID != ""`（即 created/duplicate 结局）时，调 `pinnedOwnerServes` 问一句「这条 Version 的 pinned owner 是否已经在服务它」。若是，不做任何事；若否，`queueServingProjection` 在**同一事务**里入队一条 serving 工单。这条尾随写与 Version 行同生同死：事务回滚则工单不留，提交成功则工单与 Version 一起对后续调度可见。注意判断函数查的是代际级路由（来源 MIME 对应的路由模板是否指向这次发布所用的计划），它把「要不要排队」变成一次可答的布尔查询，而不是发布侧自己拼工单。

### 第九步：queueServingProjection 的七个条件，缺一不排

`queueServingProjection` 的入队条件是全页最长的一串合取。工单要在 all 通过时才被建出来，任何一项不满足，函数安静地什么都不写（`ErrNoRows` 转成 `nil` 返回）：

1. Version 是这条 Record 的 `desired_version_id` 或 `current_version_id`——只为「当前想要的」排队，被替代的旧版本不排。
2. 未就绪、或富化错误是 `CodeRebuildRequired`、或存在 routing coverage gap——已经完整服务中的不重复排。
3. Version 未隔离、Record 未撤稿、不存在墓碑。

通过后还要解出目标：从有效代际的 ingestion routing 里按来源媒体类型选 registration，取其 Pin 与 recipe，解析该代际的 served 空间（还会按 promotion 后的主空间收窄到一个），算出工单 id（`StableID("serving-projection", org, versionID, generationID, planID, spaces, modelSelection)`）。插入用 `ON CONFLICT DO NOTHING`，`RowsAffected == 0` 就直接返回——同一代际目标重复排队是无操作；真正插入了才再往 `pipeline_plan_work` 写一条计划绑定并做一次队列观测。

这一节与「发布不搬 current_version_id」呼应：serving 入队条件里的 `(desired OR current)` 是读侧判断，不是写侧移动。排队只是把工单递给 serving 通道，后者才是把 Version 真正推到 current 的路径之一。把入队误读为「发布已推动投影」会在排障时走错方向。

### 第十步：组提交整批回滚再逐成员回退，成员上下文不串扰

批量路径 `CommitIngestion` 的形状是「先组、后拆」。它先验同组织、Record 两两不同、成员数有上限，再对每个成员生成 preparation：发布与物化成员调 `preparePublication`，基线成员在 finish 时调 `promoteCanonical`，向量成员调 `prepareEnrichment`。`commitJournalGroup` 在一个事务里先锁路由与全部 Record（`lockJournalRecords` 按 keys 批量），再逐个跑 preparation 收集 finish，全部到齐后统一 pipeline/append 事件、复核每个成员上下文未取消、提交。

失败处理分两级。组提交抛错 → 整批回滚，一行都不留；上层随即逐成员回退：`CommitPublication` 成员再单独走一次单成员组（保持其自己的上下文），`CommitMaterialization` 成员回退 `publishAttempt`，基线与向量成员走各自的 attempt 并经 `retryJournalWrite`。每个回退成员用它**自己原生的 context**，且通过 `ingestionMemberContext` 把组上下文的值（journal group）透传进去——这样成员的 trace、组织校验、取消信号互不串扰。「一个成员取消不毒化兄弟」是源码注释里明说的不变量。

这一节的工程含义是：组的价值是「journal 位置连续 + 事件同批」的一致性，拆开的价值是「一个毒丸成员不拖垮整批」。两个目标都满足的代价是复杂度——prepare/finish 的分离、成员上下文的透传、回退时按 Kind 分发——这一页前面的 savepoint 草稿与 finish 复核，正是为组路径准备的接口。

## 一次操作里数据怎么变

### 一次正常发布，与一次重放、一次撤稿撞车

拿一篇普通文本稿的完整发布走一遍。起点：Receipt `pending`，`accepted_revisions` 有预约行（slot 与 digest 已记），`record_versions` 里没有这条 id，Record 的 `current_version_id` 指着上一版。

<figure class="wiki-viz" data-viz="quivr-publication-collection" data-kind="collection-state" data-title="一次 Publication 携带的集合：content_blobs 去重行、version_parts 区间行、blob_parts 与 derivatives，及各自的登记时刻"></figure>

| 步 | 动作 | 数据库变化 | 对象的变化 |
|---|---|---|---|
| 0 | 起点 | Receipt `pending`；预约行一条 | 无 |
| 1 | `Work` 取件；`Progress(running)` | Receipt `processing=running` | 无 |
| 2 | `objects` 并发写规范文本与 Manifest 对象 | 不写库 | 两对象落对象存储 |
| 3 | `Publish` 直连：开事务；预读 guard | 无（预读不写） | 无 |
| 4 | savepoint 试插 Version + Parts + Blob 登记 | 子事务内草稿，未可见 | 无 |
| 5 | `finish`：栅栏重读 guard，仍全对 | 无 | 无 |
| 6 | 同 batch 写 Receipt resolved(created)、两条事件、队列观测 | 一行终态 + 两行事件 | 无 |
| 7 | `pinnedOwnerServes` 为假 → 同事务排 serving 工单 | 一行 serving 行 + 一行计划绑定 | 无 |
| 8 | 提交 | 上述全部一次性可见 | 无，字节早已就位 |

然后同一 `Work` 再发布一次（比如 worker 重启重跑）：第 3 步预读即见 `resolved`，`finish == nil`，整个事务空转提交。`record_versions` 不多一行，事件不多一条。这就是「幂等」在这层的具体形态——不是靠 catch 唯一键异常，而是靠 guard 第一问。

再换一种：发布前 Record 被 Withdraw。第 3 步预读见 `withdrawn=true`，条件不进入试插（`!withdrawn` 为假），`finish` 里走 `conflict` 结局：Receipt 终结、`version_id` 置空、`processing=blocked`，只有 `receipt.resolved` 事件发出。`record_versions` 里从头到尾没有这一行——注意这是**在写入之前**否决的，所以不存在「先写半截再删」的中间态。

<figure class="wiki-viz" data-viz="quivr-publication-avail-diff" data-kind="state-diff" data-title="发布前后 record_versions 的 availability 与 processing：materialized ≠ searchable，baseline 与 current 都未推进"></figure>

### 为什么试插在前、复核在后，而不是两次读完再写

顺序反过来会怎样？假设「栅栏读 → 判断 → 写」：栅栏读发生在 `readJournal` 里拿完 journal 锁的第一时间，之后写 Version 时没有任何第二道检查。如果在栅栏读之后、写之前，另一个事务已经修改了 `reserved`（极端情况下预约被更正）或把 `withdrawn` 翻真，本事务基于旧快照写出的 Version 就会和账本对不上，而栅栏读的快照不会自动刷新——READ COMMITTED 下每条语句有新快照，但「判断」是应用层逻辑，不在语句里。

quivr 的序列化点是 **Receipt 行的 `FOR UPDATE`**：试插的草稿在 savepoint 里不影响任何人，并发者看不到草稿；等到 `finish` 的 `read(true)` 用 `FOR UPDATE OF rc` 把这张 Receipt 锁住的那一刻，`reserved`/`withdrawn`/`exists` 都是锁后新快照，裁决和随后同一 batch 的 Receipt 更新、Version 的正式提交处于同一个临界区。草稿提前写的收益是：绝大多数无冲突发布只需要「试插 + 复核 + 提交」一次走完，冲突时才为草稿付一次 savepoint 回滚。把复核放在最后不是冗余，是把检查点放在离提交最近的位置——检查点离提交越近，检查与生效之间的竞态窗口越小。

这也解释了 `prepareJournal` 的注释：savepoint 回滚会释放 journal 锁，所以回滚之后必须重新 `readJournal`。草稿与栅栏是一对互斥的工具：草稿用来快速否决，栅栏用来正式裁决。两者都不单独成立。

## 关键取舍

### 取舍一：对象先落、登记后走，而不是单表一事务装一切

代价是**对象存储里存在与数据库无关的字节**。事务回滚不会删对象，发布失败一百次，对象存储里就是一百个（同内容则同键，实际是一批）无主对象。系统对此的态度是明确的：内容寻址让无主字节无害——同样的字节永远映射到同样的键，不会被别的文档误读；物理回收交给 purge 路径按引用与宽限期处理。

反过来「先写库行、后写对象」会怎样：行提交后对象写入失败，数据库里就是一行指向不存在字节的 Version，读者拿到它直接五百错误，而且没有任何 guard 能在未来某次重放中补上字节（Receipt 已终结，重放走短路）。**用「无主字节」换掉「悬空指针」**，前者是存储浪费、后者是正确性事故。这条取舍和a02「判定要最严格、存储要最省」同源：字节层宽容，账本层严格。

### 取舍二：guard 读两次（预读 + 栅栏复核），而不是锁后只读一次直接写

代价是**多一次查询往返，外加一次 savepoint 试写的潜在浪费**。冲突率低时，试插写的东西几乎总是被提交，预读的价值只是提前否决掉注定冲突的草稿；冲突率高时，一半的试插会在复核时被丢弃回滚。

只读一次（锁后读、判断、直接写）省掉这次往返，但失去「草稿先行」：判断和写之间没有第二道复核，前面专节已分析其竞态。**用「多一次往返」换掉「判断与提交之间的窗口」**，在每篇文档的发布成本里这笔往返占比很小（对象写入已经在事务外完成，事务本身短），代价几乎可忽略。反过来如果它的成本真的大到要优化，优化方向也不是砍复核，而是像批量路径那样把读与裁决都收进组事务的 pipeline。

### 取舍三：发布只登记存在，不推进 current 与 searchable

代价是**「Receipt=created」之后还有一段不可见期**。客户端看到 `outcome=created` 就以为能搜到，实际上 Version 还停在 `materialized`，`baseline_ready` 的土地要等基线事务翻出，`current_version_id` 的三条写路径各按其条件推进。运维在时序上必须接受「created → retrieval_ready → searchable」三段。

合并成一步（发布同事务里直接把 baseline 置真、把 current 搬过来）会怎样：基线的切分与投影是外部插件往返，一旦把它们拉进发布事务，事务边界就被插件延迟绑架，一次插件抖动会变成整批发布回滚；而且「current 推进条件」本来在三条下游路径上各不相同（desired 判断、生成代际判断、coverage 判断），发布事务里塞不下这三套判据的合取。**用「多一段不可见期」换掉「事务边界被外部插件拉长 + 三套判据挤进一个事务」**，这条边界是整条流水线的骨架：每站只做自己的决定。

### 取舍四：重放短路先于一切校验，Publication 装什么都不重要

代价是**重放时「这份 Publication 是否合法」不可知**。假设一个 worker 在 resolved 之后拿着一份被篡改或写错了规范文本的 Publication 再次 Publish，系统看都不会看一眼就返回成功——因为 Receipt 已终结、Version 的行已经以第一次的字节为准了。合法性在第一次发布时已被一次性决定，此后不可复检。

把合法性检查放在每次 Publish 入口会怎样：重放的正确性需要重新验全部 Blob 的哈希与尺寸，而这些字节第一次就验过；每篇文档被重复发布 N 次就要付 N 次全验。**用「重放只认终态」换掉「每次都全验」**，代价只在「第一次发布本身就带了坏字节」时才显形——那是第一次发布的 guard/登记路径要负责拦的，不是重放负责的。这一条是幂等三段论的最后一块：接受幂等（Receipt）、对象幂等（内容寻址）、发布幂等（终态短路）。

## 边界与常见误解

**误解一：以为 Receipt 变 `created` 就等于已经可以搜索了。** 发布事务不置 `baseline_ready`、不搬 `current_version_id`、不写任何向量。`versionStatusRow.status()` 对新行算出的必然是 `State=materialized`、`Searchable=false`。可搜要等基线事务把它推到 `baseline_ready`，并由三条 current 写路径之一在其条件满足时把它推成当前版本。把 `created` 当「可搜」读会在客户端造出莫名其妙的空结果。

**误解二：以为发布失败会留下半篇 Version。** 不会。Version、Parts、BlobPart、事件与 Receipt 状态全部同事务；savepoint 草稿在冲突时被整体回滚。失败的 Publish 在数据库视角下等于没发生过——Receipt 保持 `pending`（或 `retrying`，由 Materialize 外层标记），下一次重跑从干净状态重新开始。唯一的例外是事务外的对象字节：它们留下了，但无主无害，靠内容寻址与 purge 的宽限回收，不是谁的半篇稿子。

**误解三：以为 `duplicate` 和 `created` 的区别只是「要不要再写一次 Version」。** 差别更大：`duplicate` 不写新行、不发 `record.materialized`、不重走媒体登记，但仍然把 Receipt 终结（写 `outcome=duplicate` 与版本 id）、发 `receipt.resolved`、走 serving 判断。重复发布**不是无操作**，它是一个合法结局，客户端据此知道「这条命令对应的内容早已发布过」。把它当错误处理会被大量重放日志淹没。

**误解四：以为 `conflict` 是发布中途的技术故障。** `conflict` 只有两个业务触发：预约 digest 与发布内容 digest 不一致，或者 Record 已 withdrawn（`source_revision_conflict`）。它是**逻辑否决的终态**，不是「再试一次会好」。与它严格对照的是 `retrying` 三码（`blob_verification_unavailable`、`normalization_pending`、`publication_unavailable`）——后者表示「这次没发生，可以重试」。误把 conflict 当 retrying 无限重投，会让一篇已被撤稿的稿子在队列里空转到租约耗尽。

**误解五：以为 withdrawn 的发布是先写了 Version 再被清理。** 发布 guard 里 `withdrawn` 的判断发生在写入**之前**：预读的 `!withdrawn` 不成立时连 savepoint 试插都不进。被撤稿的路径从头到尾没有产出过 Version 行。这一条与「事件只发一次」并列为本页的两条硬保证：别为了一条不存在的 Version 去查库。

**误解六：以为 Blob Part 的媒体事实来自 Manifest 声明。** 落行事实来自 `verified_blobs`：类型、长度、哈希全在 JOIN 里取，Manifest 声明只提供 part_key/role/父键/尺寸线索。声明与验证不一致时以验证为准。推论是「只在 Manifest 里写对而没有走验证上传的 Blob Part」在本页会被静默丢弃——路径上专门查「为什么少了一张图」，先去验证表找这条 Blob 有没有记录，而不是先怀疑发布事务出错。

**误解七：以为 `Derivatives` 只要装进 Publication 就一定落行。** 衍生物的落行条件是同 CTE 内它对应的 BlobPart 行被实际写成（`JOIN blob_parts`）。Blob 未验证则 Part 与其衍生物一起丢弃。反过来，Part 写成了衍生物也写成了，说明两层都通过了。把「装箱里有」误作「已落行」会在查缩略图时摸到空气。

**误解八：以为隔离（Quarantine）的 Version 不算发布成功。** 隔离发布走的是同一个发布事务，只是 `processing=blocked`、`quarantined=true`，且多发一条 `record.quarantined` 事件；Receipt 结局仍是 `created`（或 duplicate）。隔离是 Version 的可用性问题，不是发布完整性问题——行、Part、BlobPart 全都完整落行，只是在读侧被 `quarantined` 谓词挡住。把它读成「发布失败」，排障的第一站就走错了（该去看隔离解除而不是重发）。

**误解九：以为 `Modality` 里 vector/text 之外的什么都会拒。** 发布层根本不看 modality。`Version` 的状态机只认四个库内事实：baseline、quarantined、withdrawn、current，外加 enriching 的三连判断。模态处置在归一化与检索规划层，不在发布事务里。这一条是审计发布层时最容易带偏见的地方：发布是纯粹的「存在性与一致性」裁决，不含任何模态规则。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/content/content.go` | `Publication` | 六槽装箱单的类型定义与同事务登记注释 |
| `internal/content/content.go` | `Materialize` | 事务外取件、路由、失败码、withdrawn 短路 |
| `internal/content/content.go` | `objects` | 并发写对象、区间计算、Part 回填 |
| `internal/content/content.go` | `PartBlob` | 文本 Part 的区间与共享对象指针 |
| `internal/adapters/postgres/content.go` | `Publish` | 入组分道与死锁重试入口 |
| `internal/adapters/postgres/content.go` | `publishAttempt` | 开事务、prepare、finish、提交 |
| `internal/adapters/postgres/content.go` | `preparePublication` | guard 两读、savepoint 试插、三结局裁决 |
| `internal/adapters/postgres/content.go` | `Work` | 工单的读取面（receipt 与 revision JOIN） |
| `internal/adapters/postgres/journal_preparation.go` | `prepareJournal` | savepoint 子事务的开启与组内直写 |
| `internal/adapters/postgres/journal_preparation.go` | `insertPublicationVersion` | 主 CTE：Version + Parts + created |
| `internal/adapters/postgres/journal_preparation.go` | `insertPublicationBlobs` | 对象登记的哈希排序与按哈希去重 |
| `internal/adapters/postgres/derivatives.go` | `insertVersionMedia` | BlobPart 与 Derivative 的验证 JOIN 登记 |
| `internal/adapters/postgres/serving_projection.go` | `queueServingProjection` | serving 工单的七条件与稳定 id 入队 |
| `internal/adapters/postgres/versions.go` | `VersionStatus` | 读侧状态折算入口 |
| `internal/adapters/postgres/versions.go` | `versionStatusRow` | 五库内事实到 Availability 的折算 |
| `internal/adapters/postgres/versions.go` | `enrichmentBlocked` | 富化阻塞的判定谓词 |

## 参考

- [PostgreSQL 文档：SAVEPOINT](https://www.postgresql.org/docs/current/sql-savepoint.html)：savepoint 子事务的建立与部分回滚语义，是 `prepareJournal` 试插草稿与冲突回滚的直接依据。
- [PostgreSQL 文档：SELECT … FOR UPDATE](https://www.postgresql.org/docs/current/sql-select.html#SQL-FOR-UPDATE-SHARE)：行级排他锁与 READ COMMITTED 下「每条语句新快照」的结合，`read(true)` 与 `lockJournalRecord` 串行化点都建立在这一语义上。
- [pgx v5 文档](https://pkg.go.dev/github.com/jackc/pgx/v5)：`SendBatch` 分语句发出与逐条 Exec 的模型，是「栅栏与被护读在同一批但不共享快照」这一写法的来源。
- [PostgreSQL 文档：INSERT … ON CONFLICT](https://www.postgresql.org/docs/current/sql-insert.html)：`DO NOTHING RETURNING` 的零行语义如何让 CTE 天然短路第二段插入，是 `insertPublicationVersion` 防重的支点。

## 与主核 / AI 的关系

主核的存储层有事务与约束，但没有「一份工单横跨对象存储与多表登记、且要在锁后重读并裁决结局」的完整形态。对照这一页，五条工程启示：

1. **「先写服务再投影」是给 agent 任务管线的基本纪律。** `Materialize` 把重活（对象写入、归一化往返）全部放在事务外，事务短到只剩登记与裁决。agent 的工具调用编排同理：外部 IO、模型调用、文件读写先在事务外完成，数据库事务只负责「把结论登记成不可改写的事实」。任何把慢 IO 拉进长事务的设计，都会在队列积压时先死于锁等待。

2. **预读—试写—复核是并发幂等的标准三拍。** 与其在应用层写一堆「先查后写」的检查再祈祷无竞态，不如把试写放进可丢弃的 savepoint、把裁决放在锁后的新鲜读上。quivr 的这三拍可以原样搬进 agent 的任务领取与状态推进：领取时先写草稿，推进时锁行重读，状态以老值判定。乐观锁不是唯一答案，行锁加复核往往更直白。

3. **结局要分「逻辑否决」与「暂时失败」两类码。** `conflict`（终态）与 `retrying` 三码（可重试）在同一个发布点上严格区分。agent 的任务状态机也该把「输入不合法/上游已作废」与「基础设施抖动」分成两个命名空间：前者是事实，后者是天气。混在一起的结果是重试风暴或假死成功。

4. **事实登记要从权威源取，不听声明方。** BlobPart 落行取数走 `verified_blobs` 而非 Manifest 声明——声明只是线索，验证表才是事实。agent 工具的审计日志同理：工具参数是声明，落库时要以二次校验的实际输入为准（模型、版本、真实字节哈希），而不是回显模型自称的参数。两条记录一旦不一致，事后审计只能信验证侧。

5. **「存在」与「可用」是两道独立的门。** 发布让 Version 存在，基线让它检索就绪，current 推进让它被看见——三站三判据。agent 系统的记忆写入也应分层：写入（存在）、索引（可检索）、生效（被当前上下文引用）是三件事，任何一站的延迟都不该伪装成另一站的失败。把三者压成一次「保存成功」的调用，与把 Publication 当「可搜」一样，会在排障时制造幽灵问题。
