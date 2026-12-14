---
project: lancedb
feature: branch-cherry-pick
title: 分支与 cherry-pick：在同一份数据上开实验支线再挑回主线
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/cherry_pick.rs
    symbols: [BranchDiff, RowCountSummary, ColumnSummary, ColumnChange, IndexSummary, CherryPickErrorCode, CherryPickError, CherryPickPreview, CherryPickStatus, CherryPickResult]
  - path: rust/lancedb/src/table.rs
    symbols: [create_branch, checkout_branch, checkout_branch_version, list_branches, delete_branch, diff_branch, cherry_pick, validate_branch_name, BranchContents]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [create_branch, checkout_branch, list_branches, delete_branch, diff_branch, cherry_pick, normalize_branch, with_branch, snapshot_read_state]
  - path: python/python/lancedb/table.py
    symbols: [Branches, create, checkout, delete, diff, cherry_pick]
---

# 分支与 cherry-pick：在同一份数据上开实验支线再挑回主线

## 先讲个场景

一个团队的推荐表每天写入上亿行。算法工程师想试一个新的向量索引配置，但不敢直接在生产表上动手——一旦参数不对，整张表的线上检索都会退化。传统做法是复制一份完整数据做实验，代价是存储翻倍、同步困难，而且实验结论很难回灌到生产表。LanceDB 给出的路径是：从当前版本派生一条分支，在分支上建索引、加列、改数据，实验成功后只把「有收益的那次改动」挑回主线，失败的实验连同它的分支一起丢掉。

这里有两个必须分开的动作。第一是**开分支**：`create_branch` 从某个版本、标签或分支派生一条独立支线，后续写入只落在支线，主线指针不动；`checkout_branch` 拿到一个绑定某条分支的句柄，另开实验的人互不干扰。第二是**挑提交**：`diff_branch` 先算出支线相对主线改了什么，`cherry_pick(from_branch, dry_run)` 再把差异挑回主线——`dry_run=true` 只预演，返回一份结构化报告让人判断，确认无误后再 `dry_run=false` 真正落地。

这一页要把三件事讲透：分支为什么**不复制整份数据**（它是从同一份版本化数据集派生的独立指针，共享历史片段）；挑提交为什么**产生新版本号**而不是把版本号倒退；以及为什么 `diff_branch` 与 `cherry_pick` 属于 Enterprise 远端能力，在嵌入式表里调用会被明确拒绝。Lance 内核是 git 依赖不在本仓，分支在底层数据集里怎样分叉、cherry-pick 在服务端怎样落盘都不在本页范围，这里只写到表层 API、请求组装、返回类型与句柄交接处。

<figure class="wiki-viz" data-viz="lancedb-branch-cherry-graph" data-kind="graph-relate" data-title="主线与分支各自版本链的指向关系"></figure>

## 一句话职责

`create_branch` 与 `checkout_branch` 在同一份版本化数据上派生并绑定独立支线，写入互不影响；`diff_branch` 计算支线相对主线的结构化差异，`cherry_pick` 以 `dry_run` 预演或落地把差异挑回主线并推进主线读水位；后两者只在 Enterprise 远端表可用。

## 机制是什么

### 分支是独立指针，不是数据副本

`Table::create_branch(name, from)` 接受一个 `Ref`——可以是版本号、标签或分支名——从该坐标派生新分支并返回一个绑定到新分支的 `Table` 句柄。底层数据集在派生时共享同一份历史版本片段，因此开分支是一次元数据级别的动作，不复制数据文件。分支创建后各自追加版本，两条链从分叉点开始分道扬镳，但分叉点之前的历史是同一份。这正是「不必复制整份数据」的含义：`create_branch` 的成本与表大小无关，只是一次指针登记。

`checkout_branch(name, version)` 拿到的是绑定某条分支的句柄。`version=None` 时句柄跟踪该分支最新、可写；给定 `version` 时返回一个钉住该版本的只读视图，与 `checkout` 的时间旅行语义一致。这意味着「开分支」与「切到分支」是两件事：前者创造新支线，后者只是让本句柄指向已有支线。`list_branches()` 返回分支名到 `BranchContents` 的映射，`delete_branch(name)` 删除支线——这组 API 在远端与嵌入式表上都有实现。

### diff 与 cherry-pick 是 Enterprise 专属能力

`BaseTable` trait 对 `diff_branch` 与 `cherry_pick` 只提供默认实现：直接返回 `Error::NotSupported`，消息分别指向 BranchDiff 与 BranchCherryPick 的文档链接，明确写着「Branch diffs are only supported on Enterprise tables」。也就是说，本地 LanceDB Embedded 表没有「把一条分支的差异挑回主线」的表层机制；只有 `RemoteTable` 覆盖这两个方法，把它翻译成服务端 HTTP 请求。这与分支基础操作（建、切、列、删）形成对比——后者在嵌入式与远端两侧都可用。

这个分工很重要：不要以为 `create_branch` 能建分支，`cherry_pick` 就一定能在本地用。前者是底层数据集的能力，后者是服务端围绕分支做的一次性合并策略，本仓只在远端客户端侧实现了它的请求与结果解析，真正的合并发生在服务端。

### dry-run 把预演与落地分成两个动作

`cherry_pick(from_branch, dry_run)` 的布尔参数不是可选项而是安全闸：`dry_run=true` 时服务端只计算并返回 `CherryPickStatus::Ready` 与差异报告，不产生新版本；`dry_run=false` 才尝试落地，成功返回 `CherryPickStatus::CherryPicked` 并带 `main_version_after`。失败时返回 `CherryPickStatus::Failed` 与错误码列表——注意失败**不是** Rust 异常，而是 `Ok(CherryPickResult)` 里的一个状态值。这个设计让调用方必须先读报告再决定是否真正挑提交，把「看差异」和「改主线」显式分开。

### 返回是结构化报告，不是一行成功提示

`CherryPickResult` 同时携带 `status`、`diff`、`preview` 与可选的 `main_version_after`。`diff: BranchDiff` 是一整张差异清单，包含列变化、索引变化、行数摘要与错误列表；`preview: CherryPickPreview` 只带一个 `promoted_columns` 列表。错误用 `CherryPickErrorCode` 枚举表达，覆盖基底已移动、行数不符、行被改动、列被删或改类型、无可应用内容、输入列依赖、父分支不是 main 等情形。调用方据此可以精确判断「为什么挑不了」，而不是拿到一句笼统的失败。

## 数据结构长什么样

### cherry_pick.rs 是纯 DTO 层

`rust/lancedb/src/table/cherry_pick.rs` 全文只定义 serde 结构体与枚举，没有任何业务逻辑。文件顶部注释写明它是「Types for remote branch diff / cherry-pick onto main」，`table.rs` 再通过 `pub use cherry_pick::{...}` 把这些类型再导出到表模块。这意味着这一页讨论的「数据结构」是**客户端与服务端之间的有线格式**，而不是 lancedb 自己维护的运行时状态；真正的合并算法在服务端，本仓看不到。

### BranchDiff：一次差异的完整清单

`BranchDiff` 的字段可以分成四组。定位组：`from_branch` 源分支名、`parent_version` 分叉点版本、`main_version` 与 `branch_version` 两端当前版本、`base_moved` 标记基底是否已前移。行数组：`row_count_main`、`row_count_branch` 以及 `row_summary: RowCountSummary`。结构组：`added_columns`、`removed_columns`、`changed_columns: Vec<ColumnChange>`、`added_indexes`、`removed_indexes`。结论组：`errors: Vec<CherryPickError>`。四组一起回答「从哪分叉、现在两边各在哪、差在哪里、能不能挑」。

其中 `RowCountSummary` 用六个计数细化差异：`unchanged`、`new_on_base`、`new_on_branch`、`stale_recompute`、`inputs_changed`、`delta_available`。前三个给出两版之间的行归属，`stale_recompute` 与 `inputs_changed` 指向计算列是否需要重算，`delta_available` 说明底层能否提供行级差异流——这与 f16 的 `TableDelta` 是同一套底层能力在「分支比较」场景下的消费方。

### 列与索引差异的粒度

`ColumnSummary` 描述一列的三要素：`name`、`data_type`、`nullable`。`ColumnChange` 不是简单的「改了」，而是同时持有 `main` 与 `branch` 两份 `ColumnSummary`，让调用方直接比对两边类型与可空性的差别。`IndexSummary` 描述一个索引：`index_name`、`columns`、`index_type`（可选，缺省用 `skip_serializing_if` 省略）与 `status`。这些结构把「列变了」「索引变了」拆到字段级，是后续错误码（如 `ColumnRemoved`、`ColumnChanged`）能精确定位的基础。

### 状态、预览与结果

`CherryPickStatus` 五个取值：`Ready`（预演就绪）、`Failed`（失败，带错误码）、`NotImplemented`（服务端未实现）、`CherryPicked`（已落地）、`Unknown`（配合 `#[serde(other)]` 兜底未知取值）。`CherryPickPreview` 只有一个 `promoted_columns: Vec<String>`，表示预演中识别出的可提升列。`CherryPickResult` 把三者装在一起：`status`、`diff: BranchDiff`、`preview: CherryPickPreview`，加上可选的 `main_version_after: Option<u64>`——只有真正落地成功时才有值，正是客户端推进新鲜度水位的依据。把「报告」与「结论」放在同一个结构里，好处是调用方一次反序列化就能同时拿到判断依据（diff 里的逐项差异与错误）和最终判定（status 与版本号），不必再发第二次请求；代价是即使 status 为 Failed，响应体也带着完整的差异清单，体积比纯错误对象大。

### 字段的 serde 约定与前向兼容

这组 DTO 全部标注 `#[serde(rename_all = "camelCase")]`，所以 Rust 侧的 `from_branch`、`main_version_after` 在 HTTP 线上变成驼峰命名，Python 门面拿到的字典也随之使用驼峰键。两个枚举额外挂了 `#[serde(other)]`：未知错误码落到 `CherryPickErrorCode::Unknown`，未知状态落到 `CherryPickStatus::Unknown`。这一层兼容是有意为之——服务端先于客户端升级时，新加的错误类型不会让老客户端解析崩溃，而是被归到 Unknown 后仍可读出 message 字段。`IndexSummary.index_type` 用 `skip_serializing_if = "Option::is_none"`，缺省时该键不出现在 JSON 里，读方必须按可选字段处理。

### Python 侧的分支门面

`python/python/lancedb/table.py` 的 `Branches` 类把远端分支 API 包成同步门面：`list()`、`create(name, from_ref, from_version, from_tag)`、`checkout(name, version)`、`delete(name)`、`diff(from_branch)`、`cherry_pick(from_branch, dry_run)`。创建分支时 `_validate_branch_source` 保证 `from_ref`、`from_version`、`from_tag` 三者互斥——这正好对应 Rust 侧 `Ref` 枚举的三种形态。门面把 `LOOP.run(...)` 藏在内部，调用方看到的是普通方法；失败时 `cherry_pick` 不抛异常，而是返回带 `status="failed"` 的字典，与 Rust 侧「失败也是 Ok」的语义保持一致。

<figure class="wiki-viz" data-viz="lancedb-branch-cherry-machine" data-kind="step-machine" data-title="从算差异到预演再到真正挑提交的推进步骤"></figure>

<figure class="wiki-viz" data-viz="lancedb-branch-cherry-diff" data-kind="state-diff" data-title="挑提交前后主线版本链与行集的差异"></figure>

## 怎么实现的

### 第一步：表层方法只做转发

`Table::diff_branch(from_branch)` 的实现是 `self.inner.diff_branch(from_branch).await`，`Table::cherry_pick(from_branch, dry_run)` 同样转 `self.inner.cherry_pick(...)`。表层不携带任何分支逻辑，只守住「表句柄 → BaseTable」这一层。文档特意标注 cherry-pick 的一个反直觉点：HTTP 409 仍然返回 `Ok`，只是结果里的 `status` 为 `CherryPickStatus::Failed`。

### 第二步：默认实现拒绝非 Enterprise 表

`BaseTable` 的 `diff_branch` 与 `cherry_pick` 默认实现都返回 `Error::NotSupported`，消息里挂 `DocLink::BranchDiff` / `DocLink::BranchCherryPick` 的文档链接。任何不覆盖这两个方法的表类型——包括嵌入式表——调用时直接失败在客户端，不会发出网络请求。这是「能力按表类型分层」的纪律：不支持就早失败，而不是让服务端返回含糊错误。

### 第三步：远端 diff 组装请求

`RemoteTable::diff_branch` 先做空名校验（`from_branch.trim().is_empty()` 报 `InvalidInput`），再 POST 到 `/v1/table/{identifier}/branches/diff/`，请求体是 `{"from_branch": ...}`。它用 `send_unfenced(request, true)` 发送——第二个参数为 `true` 表示这次读取可以带围栏重试；404 映射成 `TableNotFound`，其余状态由 `check_table_response` 处理。响应体是纯文本，再经 `serde_json::from_str` 反序列化成 `BranchDiff`。

### 第四步：远端 cherry-pick 的快照采样

`RemoteTable::cherry_pick` 同样先校验空分支名，然后调 `snapshot_read_state()` 取当前读快照。它只在「句柄没有绑定分支且没有钉住版本」时，才把快照里的 freshness 记为 `target_freshness`；一旦句柄已经绑了分支或钉过版本，就不推进水位——因为挑提交改变的是 main 的最新，只有面向 main 默认视图的句柄才该跟进。这一步在发请求之前完成，避免用过期快照决定水位。

### 第五步：请求体与不重试策略

请求发往 `/v1/table/{identifier}/branches/cherry_pick/`，体里带 `from_branch` 与 `dry_run` 两个字段。与 diff 不同，这里用 `send_unfenced(request, false)` 且源码明确注释「No retry. HTTP 409 is CherryPickStatus::Failed with a body, not a transport error」——409 是业务失败而非传输错误，重放一次已经执行过的挑提交可能造成重复合并。状态判定也特殊：只接受 200 与 409，其它状态读响应体后报 `Error::Http`。

### 第六步：结果解析与失败语义

200 和 409 的响应体都用 `serde_json::from_str::<CherryPickResult>` 解析。409 携带的同样是完整 `CherryPickResult`，只是 `status` 为 `Failed` 且 `diff.errors` 里列出具体错误码。未知错误码由 `#[serde(other)]` 归到 `CherryPickErrorCode::Unknown`，未知状态归到 `CherryPickStatus::Unknown`，因此服务端新增错误类型不会让客户端解析崩溃。解析成功后方法统一返回 `Ok(result)`——失败信息在数据里，不在 `Err` 分支里。

### 第七步：推进主线读水位

落地成功时有一段条件推进：仅当 `!dry_run`、HTTP 状态为 200、`result.status == CherryPickStatus::CherryPicked`，且 `target_freshness` 与 `result.main_version_after` 都非空，才调 `freshness.observe_version(&self.freshness, version)`。四个条件缺一不可：dry-run 不产生版本自然不推进；409 失败不推进；没采到目标 freshness（句柄绑了分支）不推进；服务端没回新版本号也不推进。这是「谁该跟进 main」的精确门控。

### 第八步：分支基础操作的客户端落点

建分支在 `NativeTable` 侧先 `validate_branch_name`，若来源是 `Ref::Version(Some(from_branch), _)` 再校验来源分支名，然后调底层 `Dataset::create_branch(name, from, None)`，用 `new_latest` 包成新句柄。远端侧 `create_branch` 把 `Ref` 序列化成请求交给服务端。`checkout_branch_version` 在给定版本时用一次 `checkout_version((name, version))` 同时解析分支与版本，避免两次清单读取；远端 `checkout_branch` 则把 `main` 与空名归一化，再通过 `list_branches()` 验证分支存在，最后 `with_branch(Some(name))` 派生句柄。

### 第九步：Python 门面的同步包装

`Branches` 的每个方法用 `LOOP.run(self._table.branches.xxx(...))` 把异步调用转成同步返回；`create` 与 `checkout` 返回的是经 `_wrap` 包装的新 `Table`，保持具体表类型（LanceTable / RemoteTable）与连接上下文，`version` 作为显式 pin 让远端句柄重开时还能还原分支加版本。这解释了为什么 Python 侧「开分支」拿到的表与「签出分支」拿到的表行为一致——它们走同一个包装路径。

## 一次操作里数据怎么变

设主线 main 当前最新是 v10，工程师从 v7 派生分支 exp，在 exp 上依次提交 v8'、v9'（改了索引与一列），主线 meanwhile 又前进到 v11。现在要把 exp 的有效改动挑回 main。

| 步 | 操作 | main 最新 | exp 最新 | 本句柄 | 结果 |
|---|---|---|---|---|---|
| 0 | 初始 | v11 | — | 跟随 main | v11 |
| 1 | `create_branch("exp", 7)` | v11 | v7 | 原句柄不变 | 得到 exp 句柄 |
| 2 | 在 exp 写两次 | v11 | v9' | 原句柄仍 v11 | exp 分叉追加 |
| 3 | `diff_branch("exp")` | v11 | v9' | 不变 | 返回 BranchDiff 报告 |
| 4 | `cherry_pick("exp", true)` | v11 | v9' | 不变 | 返回 Ready，不产版本 |
| 5 | `cherry_pick("exp", false)` | v12 | v9' | 若面向 main 则水位推进 | 返回 CherryPicked + main_version_after=12 |

### 每一步的句柄归属

第 0 步的句柄跟随 main，第 1 步 `create_branch` 返回的是**另一个**绑定到 exp 的句柄，原句柄没有任何变化——这是理解「开分支不动主线」的关键：新分支句柄由 `with_dataset(dataset)` 派生，原句柄继续照常跟随 main。第 2 步的写发生在 exp 句柄上，因此追加的版本带单引号（v8'、v9'）以区别于 main 的版本序列；两条链上的版本号各自增长，但共享 v7 及更早的历史坐标。第 3、4 步用的是 main 句柄上的 `diff_branch` 与 `cherry_pick`，`from_branch` 只是参数字符串，不改变句柄的分支归属。
第 1 步没有复制数据，exp 与 main 共享 v7 及更早的历史；第 2 步的两次写只追加到 exp 的版本链，main 仍停在 v11；第 4 步的预演只是服务端算差异，主线版本不变；第 5 步才产生 main 的新版本 v12——版本号继续增长，不是把 main 倒退到 v9'。

### 为什么基底移动会阻止挑提交

`BranchDiff` 里有 `parent_version` 与 `base_moved`。如果 exp 的分叉点 v7 之后 main 已经前进到 v11，服务端会判断基底是否已移动；错误码 `BaseMoved` 正是这种情形。`cherry_pick` 不静默覆盖 main 上已有的改动，而是把冲突作为结构化错误返回，让调用方决定是否先同步主线再重试。这与 f14 中「恢复要校验分支身份」是同一类纪律：先看前置条件，再动共享状态。

### 预演与落地的版本差异

`dry_run=true` 的返回里 `main_version_after` 为空，`status` 为 `Ready`；`dry_run=false` 成功才有 `CherryPicked` 与具体版本号。这意味着调用方可以用同一次 diff 报告做决策：先看 `preview.promoted_columns` 与 `row_summary` 是否符合预期，再决定要不要真正挑。若报告里 `errors` 非空，落地时同参数调用会得到 `Failed` 而不是 `CherryPicked`，主线不被触碰。

### 失败不会留下半合并状态

409 与 200 都带完整 `CherryPickResult`，客户端对两者一视同仁地解析，只靠 `status` 区分成功与失败。加上 `send_unfenced(request, false)` 不重试，一次失败的挑提交既不会在服务端被重放，也不会让客户端误以为成功——因为 `main_version_after` 为空时水位推进分支直接跳过。三条设计合起来保证「挑失败 = 主线没动」。

## 关键取舍

### 取舍一：分支共享历史而非复制数据

好处是开分支 O(1)、存储不翻倍，实验与生产在同一份数据集上共存；代价是分支与主线共享不可变历史，删除分支时需要按引用计数回收，不能简单删文件。这个取舍把「实验支线」从重资产操作变成轻量动作。

### 取舍二：diff/cherry-pick 只放 Enterprise

好处是嵌入式表保持轻量，不必内置分支合并策略；代价是本地用户想做同样的事得自己对比版本（f16 的 `TableDelta` 提供行级差异流，可作为替代路径）。能力按部署形态分层，而不是把所有功能塞进同一个二进制。

### 取舍三：失败是数据不是异常

把 `Failed` 编码进 `CherryPickStatus` 与 `errors` 列表，而不是抛 Rust 错误，好处是调用方能拿到逐条错误码做精细处理；代价是调用方必须主动检查 `status`，不能只依赖 `?` 运算符。Python 侧同样返回带 `status="failed"` 的字典，两种语言语义一致。

### 取舍四：dry-run 独立成参而非隐含在 diff 里

diff 只负责「算差异」，cherry-pick 用布尔参数控制「要不要落地」。好处是职责单一、预演成本可控；代价是需要两次调用才能完成一次挑提交。把「看」与「改」分开，是这一族 API 的主旋律。

## 边界与常见误解

**误解一：以为 `create_branch` 会复制整份表。** 不会。它从某个版本派生独立指针，历史片段与源分支共享，成本与表大小无关。

**误解二：以为 `cherry_pick` 在嵌入式表也能用。** 不能。`BaseTable` 默认实现直接返回 `NotSupported`，只有 `RemoteTable` 覆盖它；本地表想比较版本应走 f16 的 `TableDelta`。

**误解三：以为挑提交会把 main 的版本号倒退到分支版本。** 不会。它产生 main 上的一次新提交，`main_version_after` 是增长后的版本号，历史完整保留。

**误解四：以为 `dry_run=true` 也会改主线。** 不会。预演只返回 `Ready` 与差异报告，不产生版本；只有 `dry_run=false` 且状态为 `CherryPicked` 才落地。

**误解五：以为失败的 cherry-pick 会抛异常。** 不会。HTTP 409 也返回 `Ok(CherryPickResult)`，`status` 为 `Failed`，错误码在 `diff.errors` 里；必须显式检查状态。

**误解六：以为 `cherry_pick.rs` 里实现了合并算法。** 没有。该文件只有 serde DTO，真正的合并发生在服务端，本仓只实现请求组装与结果解析。

**误解七：以为 `checkout_branch(name, Some(v))` 得到的是可写分支。** 不是。给定版本时返回只读的钉住视图，与 `checkout` 一致；只有 `version=None` 才跟踪分支最新且可写。

**误解八：以为未知错误码会让客户端解析失败。** 不会。`#[serde(other)]` 把未知错误码与未知状态分别归到 `Unknown`，前向兼容服务端新增类型。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/table/cherry_pick.rs` | `BranchDiff` / `CherryPickResult` / `CherryPickStatus` | 差异与结果的有线格式 |
| `rust/lancedb/src/table/cherry_pick.rs` | `RowCountSummary` / `ColumnChange` / `IndexSummary` | 行、列、索引三级差异粒度 |
| `rust/lancedb/src/table.rs` | `create_branch` / `checkout_branch` / `list_branches` | 分支基础 API 表层 |
| `rust/lancedb/src/table.rs` | `diff_branch` / `cherry_pick` | 转发到 BaseTable 的表层入口 |
| `rust/lancedb/src/remote/table.rs` | `diff_branch` / `cherry_pick` | 远端请求组装、409 语义与水位推进 |
| `python/python/lancedb/table.py` | `Branches` / `cherry_pick` / `diff` | 同步门面与失败语义 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/table/cherry_pick.rs`、`table.rs` 与 `remote/table.rs`，本页所有符号的出处。
- [LanceDB 文档：分支与 cherry-pick](https://docs.lancedb.com/)：`DocLink::BranchDiff` 与 `DocLink::BranchCherryPick` 指向的用户侧说明。
- [Lance 数据集版本与分支](https://github.com/lancedb/lance)：底层分支派生与版本链的背景，内核不在本仓。

## 与主核 / AI 的关系

主核用事务与分支管理写隔离，LanceDB 把「开支线」做成轻量指针、「挑提交」做成结构化报告。三条工程启示：

1. **实验支线要轻量且隔离。** 让 agent 的每次试探从当前快照派生支线，失败即丢弃，成功再挑回主线，避免复制数据与污染共享状态。
2. **看差异与改状态必须分两步。** `diff` 与 `dry_run` 提供只读预演，真正落地需第二次显式调用；给 agent 设计写接口时应保留这道闸门。
3. **失败要可判读且不可重放。** `CherryPickStatus::Failed` 带逐条错误码，409 不重试，避免 agent 把一次失败合并重复执行；可观测的错误结构比布尔成功标志更适合自动化决策。
