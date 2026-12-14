---
project: lancedb
feature: checkout-restore-time-travel
title: checkout 与 restore：时间旅行与版本恢复的两种写
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table.rs
    symbols: [version_as_of, checkout, checkout_as_of, checkout_tag, checkout_latest, restore, list_versions, tags, Tags, get_version, checkout_branch, checkout_branch_version, current_branch]
  - path: rust/lancedb/src/table/dataset.rs
    symbols: [as_time_travel, as_of, as_latest, restore_target, pin, validate_branch_identity, reload]
  - path: rust/lancedb/src/table/delta.rs
    symbols: [TableDelta]
---

# checkout 与 restore：时间旅行与版本恢复的两种写

## 先讲个场景

数据分析师发现昨天下午三点那批订单数字不对，追查后发现是一次误提交写坏了数据。他需要两件事：第一，立刻看到误提交之前的版本，确认到底哪一行出了问题——这一步不能影响任何人，同事的查询还在照常跑；第二，确认问题后把表「退回」到那个正确版本，让所有人后续读到的都是修复后的数据。这两件事看起来都是「回到过去」，但性质完全不同：前者只是自己换一副眼镜看历史，后者是要改动全表共享的最新指针。

如果把两者混成一个接口，要么看历史时会误改共享状态，要么恢复时只改了自己的视图、同事依然读到坏数据。LanceDB 把它们拆成两个动作：`checkout` 把当前句柄变成只读的历史视图（detached head），其他人不受影响；`restore` 把这个视图**发布**成新的最新版本，一次新的写事务，因此对协作者可见。想回到正常状态还有第三条路 `checkout_latest`——它只是退出历史视图，不发布任何东西。

这一页要把「看历史」与「改历史」的分界讲透：签出走的是包装器状态里的 pin，只改自己的 `DatasetState`；恢复走的是底层 `Dataset::restore` 事务，会新增一个版本。还要讲清三个签出入口——按版本号、按时间戳、按标签——各自怎样解析出目标版本，以及为什么时间戳签出要用 `version_as_of` 在版本列表里找「不晚于该时刻的最大版本」，可能落在更早的版本上。Lance 内核是 git 依赖不在本仓，恢复事务如何落盘不在本页范围，这里只写到表层 API、包装器守卫与底层调用交接处。

<figure class="wiki-viz" data-viz="lancedb-time-travel-step-machine" data-kind="step-machine" data-title="checkout 到目标版本再 restore 回最新的推进步骤"></figure>

## 一句话职责

`checkout` 系列把当前句柄钉到历史版本形成只读视图，只改包装器的 pin 状态；`restore` 先经 `restore_target` 校验签出的快照属于当前分支且身份一致，再由底层发布恢复事务把该版本写成最新；`checkout_latest` 只解除 pin 回到跟随状态，不产生任何版本。

## 机制是什么

### 签出与恢复是两种不同性质的写

`Table::checkout` 的文档把签出定义成「read-only operation that turns the table into a sort of view or detached head」：任何读都访问该版本的数据，其他表实例不受影响，任何修改操作都会失败，直到 `checkout_latest`。`Table::restore` 的文档则明确：它把表的当前签出版本写成最新，自该版本以来的改动都不再可见，操作完成后表退出签出状态、读一致性间隔重新生效。一句话概括：签出是视图切换，恢复是版本发布。

`checkout_latest` 是第三条路：它把句柄恢复到最新版本，既能撤销一次签出，也能在 `read_consistency_interval` 为 `None` 时主动刷新。源码注释里它叫「manually update a table」，与「undo a checkout」并列。三者构成一组完整的状态机：跟随最新 → checkout → 只读视图 → restore（发布新版本）或 checkout_latest（回到跟随）。

### 三种签出入口解析目标的方式不同

`checkout(version)` 按整数版本签出；`checkout_as_of(timestamp)` 用 `version_as_of` 在版本列表里找「提交时间不晚于该时刻的最大版本号」；`checkout_tag(tag)` 先由标签解析出版本再签出。三者最终都落到 `DatasetConsistencyWrapper::as_time_travel` 或 `as_of`，统一变成包装器里的 pin。差别在「如何得到目标版本」：整数直接给，时间戳要搜，标签要先解析。

`checkout_tag` 还有一层分支语义。企业版要求标签属于当前句柄的分支，失败时句柄不变；嵌入式表则允许标签选中另一条分支的只读快照。文档还指出：跨分支的快照不能直接 `restore`，必须先 `checkout_branch` 打开该分支的句柄再恢复其标签。这条边界把「读得到」与「写得回」分开了。

### 恢复是唯一在签出状态下允许的操作

`ensure_mutable` 对所有写操作设了前置门：`pinned_version` 非空就报「table cannot be modified when a specific version is checked out」。唯独 `restore` 在签出状态下可用——它绕过这个门，但走 `restore_target` 的另一套校验。`NativeTable::restore` 的实现先 `restore_target()` 拿到目标数据集，再 `dataset.restore().await` 发布恢复事务，最后 `bump_freshness()` 并把包装器 `as_latest()`。这个顺序说明恢复不只是写存储，还要把发起恢复的句柄同步回跟随状态。

<figure class="wiki-viz" data-viz="lancedb-time-travel-state-diff" data-kind="state-diff" data-title="签出旧版本与恢复旧版本后分支指针与可见状态的差异"></figure>

## 数据结构长什么样

### 表层的版本 API 分两组

`Table` 上直接暴露的版本方法：`checkout(version)`、`checkout_as_of(timestamp)`、`checkout_tag(tag)`、`checkout_latest()`、`restore()`、`list_versions()`、`version()`、`checkout_current()` 等。它们是异步的，包在 `BaseTable` trait 之上，native 与 remote 两种表都实现同一组方法。表层方法基本是薄封装：`checkout` 转 `self.inner.checkout(version)`，`restore` 转 `self.inner.restore()`，真正的状态操作在 `NativeTable` 与包装器里。

### Tags 管理器：标签到版本的映射

`Table::tags()` 返回一个 `Box<dyn Tags>`，接口有 `list()`、`get_version(tag)`、`create(tag, version)`、`delete(tag)`、`update(tag, version)`。标签是一个可移动的名字——`update` 可以把同一标签指向新版本，所以按标签签出不是读一个常量：`checkout_tag` 要在调用时解析当前映射。嵌入式表的实现直接调底层 `dataset.tags()` 的对应方法；企业版走远端 API，且校验标签归属分支。

### 包装器里被改动的字段

签出最终改写 `DatasetState` 的 `dataset` 与 `pinned_version`（经 `pin`：`pinned_version=Some(version)`、替换数据集、`query_snapshot=false`），并保留 `tracking_branch` 与身份凭据。`restore_target` 读的是同一份 state：要求 pin 非空、非内部快照、分支等于跟踪分支、身份一致。`as_latest` 则清 pin 并换回跟踪分支的最新数据集。把恢复后的状态写成「跟随最新 + 新版本指针」，与签出时的「钉住 + 旧版本」形成对照。

### Version 结构与版本列表

`list_versions()` 返回 `Vec<Version>`，每个 `Version` 带 `version` 号与 `timestamp` 提交时间。`version_as_of` 只用到这两个字段：过滤 `v.timestamp <= cutoff`，取 `version` 的最大值。若没有任何版本满足，返回 `Error::InvalidInput`（「No table version is available at or before …」）。这个结构决定了时间戳签出是「在时间轴上向左找最近的版本」，而不是「精确命中某次提交」。`Table::version()` 返回当前可见数据集的版本号，文档写明每次修改表的操作都会增加版本；未删除的版本都能被 checkout 查看，也能被 restore 用来替换当前表。这两个方法一个给「现在在哪」，一个给「能去哪些点」，是时间旅行界面的基础读数。

### checkout_current 与 query_snapshot 的只读句柄

`checkout_current()` 返回一个钉在当前可见版本的独立句柄，源码注释说它供「异步准备必须与稍后查询使用同一版本」的场景使用。native 实现先用 `new_snapshot` 派生包装器，再复制出一份 `Table`。它与 `query_snapshot()` 是姐妹方法：后者来自 `BaseTable` trait，为绑定层准备客户端查询状态。两者的共同点是「返回独立句柄、原句柄继续演进」——与 checkout 的原地钉住形成对照。理解这组对照，才能解释为什么 f13 里 `new_query_snapshot` 要把 `query_snapshot` 单独标记。

### bump_freshness 与 namespace 表

`bump_freshness()` 在 checkout_latest 与 restore 里都被调用，但它只对 namespace 表有实际作用——实现是「若有 freshness 字段就 `bump()`，否则空操作」。含义是：namespace 表的「最新」由服务端 freshness 基线决定，刚做完 checkout_latest 或 restore 要把基线往前推，避免后续读被旧基线误导。普通 embedded 表没有这个字段，调用是空的。这提醒读者，同一份表层 API 在两种底层实现上有不同的隐藏状态。

<figure class="wiki-viz" data-viz="lancedb-time-travel-version-trace" data-kind="trace-path" data-title="按时间戳签出时逐版本比对找不晚于该时刻的最大版本"></figure>

## 怎么实现的

### 第一步：checkout 的表层入口

`Table::checkout(version)` 只做一次转发：`self.inner.checkout(version).await`。文档强调三个后果——读访问该版本、禁用之前的读一致性间隔、把表变成只读视图；想让改动永久生效要用 `restore`；想恢复正常用 `checkout_latest`。这些语义写在表层文档里，实际行为由下层保证。

### 第二步：NativeTable 把整数转成时间旅行引用

`BaseTable for NativeTable` 的 `checkout` 实现是 `self.dataset.as_time_travel(version).await`。整数被 `Into<refs::Ref>` 转成 `Ref::VersionNumber`，包装器的 `as_time_travel` 据此判断是否已经钉在同一版本：若 `pinned_version` 等于目标版本就跳过，避免重复签出。签出时先用 `get_or_try_init` 固化分支身份，再 `dataset.checkout_version(target_ref)` 解析数据集，最后 `pin(new_dataset)`。

### 第三步：checkout_as_of 的时间戳解析

`Table::checkout_as_of(timestamp)` 转发到 `NativeTable::checkout_as_of`，后者调 `self.dataset.as_of(timestamp).await`。`as_of` 是一个循环：每次从当前 state 取数据集，调用 `dataset.versions().await` 拿版本列表，用 `version_as_of` 找目标版本，再 `checkout_version(version)` 得到快照。上锁后检查 state 里的数据集分支是否仍等于取版本列表时的分支；相等才 `pin(snapshot)` 返回，否则重来。这个循环防的是查找期间标签把句柄切到另一分支，导致版本列表与最终快照来自不同分支。

### 第四步：version_as_of 的「不晚于」语义

`version_as_of(versions, timestamp)` 用三个链式调用完成：`into_iter().filter(|v| v.timestamp <= timestamp).map(|v| v.version).max()`，没有匹配就报 `InvalidInput`。「不晚于」意味着如果目标时刻落在两次提交之间，签出的是之前那次提交的版本；如果目标时刻早于所有版本，直接报错。文档还提醒企业版服务器可能只报告整毫秒的提交时间，因此在同一毫秒内更晚的提交也可能满足条件——想精确重放快照，应记录 checkout 后的 `current_branch()` 与 `version()`，再用 `checkout_branch` 加版本号重开。

### 第五步：checkout_tag 的标签解析与分支归属

`Table::checkout_tag(tag)` 转 `self.inner.checkout_tag(tag)`；native 实现是 `self.dataset.as_time_travel(tag).await`，把字符串转成 `Ref::Tag`。包装器的幂等判定对 `Ref::Tag(_)` 总是返回「需要签出」——因为标签可以移动，同名标签当前指向的版本可能已经变了。企业版要求标签属于当前句柄分支，失败时句柄不变；嵌入式表允许跨分支只读快照，但 `checkout_latest` 会回到句柄原本的分支。

### 第六步：签出后的只读约束

签出完成，`pinned_version` 非空，`get()` 短路返回该版本，`read_consistency_interval` 失效。所有写操作先过 `ensure_mutable`，看到 pin 就报 `InvalidInput`。这条约束由包装器统一执行，native 表的 `merge_insert`、`add` 等写路径都依赖它。例外只有 `restore`——它走专门的恢复路径，不受 `ensure_mutable` 拦。

### 第七步：restore_target 的三道校验

`restore_target()` 先克隆 state；若 `pinned_version` 为空或 `query_snapshot` 为真，报「you must run checkout before running restore」——内部查询快照不能被用户恢复。再比对可见数据集的 `manifest().branch` 与 `tracking_branch`，不等就报「cannot restore a snapshot on branch … with a handle scoped to branch …」。最后取身份凭据，`validate_branch_identity` 确认数据集的 `branch_identifier()` 仍等于固化身份。三道校验都在发布事务之前完成。

### 第八步：底层恢复事务与句柄复位

`NativeTable::restore` 拿到 `restore_target()` 的数据集后克隆它，调 `dataset.restore().await`——这一步在底层发布恢复事务，把签出版本写成最新（内核不在本仓）。随后 `bump_freshness()` 递增新鲜度计数，再 `self.dataset.as_latest().await`。注意 `restore` 没有像 `checkout_latest` 那样调 `reload()`：因为恢复刚写出新版本，`as_latest` 内部的 `checkout_version(Ref::Version(tracking_branch, None))` 已经解析到最新。

### 第九步：checkout_latest 的退出路径

`NativeTable::checkout_latest` 先 `bump_freshness()`，再 `self.dataset.as_latest().await?`，最后 `self.dataset.reload().await`。`as_latest` 清 pin、换回跟踪分支的最新数据集、invalidate 缓存；`reload` 在跟随模式下再 `refresh_latest` 一次，确保句柄指向真正的最新。它与 `restore` 的关键差别是：`checkout_latest` 不调用底层 `restore()`，不产生任何版本——它只是把自己的视图切回最新。

### 第十步：list_versions 与 delta 的辅助作用

`Table::list_versions()` 转到底层 `dataset.versions().await`，返回版本列表。它既是时间戳签出的输入（`as_of` 内部也调它），也是用户排查「有哪些版本可签出」的入口。`delta(from, to)` 则构造 `TableDelta`，表达两个版本之间的差异——它建立在可见快照之上，签出状态下调用会看到该版本与其他版本的差异。两者配合让「先看差异再决定恢复」成为可能的流程。

### 第十一步：create_branch 与版本引用

`create_branch(name, from)` 接受 `Ref`（版本、标签或分支），在 `Ref::Version(Some(from_branch), _)` 时校验来源分支名，再由底层 `dataset.create_branch` 建分支，新句柄用 `new_latest` 包装。这条路径与 checkout 的关系是：`checkout` 在当前分支上钉版本，`create_branch` 从某个版本派生一条独立分支。若想在不影响主线的情况下试验历史数据，建分支比签出更合适。

### 第十二步：身份校验拒绝同名重建

`validate_branch_identity` 比较 `dataset.branch_identifier().await?` 与期望身份，不等就报 `RefNotFound`（「branch … was deleted and recreated」）。`as_latest`、`restore_target`、`set_tracking_branch_identifier` 都用它。对时间旅行与恢复而言，这意味着「分支名相同」不足以保证恢复安全：分支被删后重建，同名但身份不同，恢复会被拒绝——这正是身份凭据存在的理由。

### 第十三步：as_latest 的并发护栏

`as_latest` 先采样 `dataset`、`tracking_branch`、`tracking_branch_identifier`，解析出目标版本并校验身份后再次上锁，只有 `pinned_version` 仍非空且身份 `Arc::ptr_eq` 未变才写回。若期间发生并发 checkout，写回作废。`restore` 调用 `as_latest` 时也受这条护栏保护——它保证恢复后的句柄不会覆盖别人刚做的签出。

### 第十四步：三种时间旅行的状态对照

把三个入口放到同一张状态表上：`checkout(5)` 用 `Ref::VersionNumber`，签出后 `pinned_version=Some(5)`；`checkout_tag("v5")` 用 `Ref::Tag`，语义相同但每次都重新解析标签；`checkout_as_of(t)` 先算版本再签出，可能落在更早版本。三者共同的终点是包装器 pin，共同的退出是 `checkout_latest`，共同的写入例外是 `restore`。理解这一点，就不会把「按标签签出」误当成一种独立的存储机制。

## 一次操作里数据怎么变

设表当前最新是 v5，历史提交 v1（10:00）、v2（10:05）、v3（10:20），分析师误提交 v4（10:30），现在时间是 10:32。

| 步 | 操作 | 分支最新指针 | 句柄状态 | 可见版本 |
|---|---|---|---|---|
| 0 | 初始 | v4 | 跟随 main | v4 |
| 1 | `checkout(3)` | v4 | pinned=Some(3)，只读 | v3 |
| 2 | `checkout_as_of(10:10)` | v4 | pinned=Some(2)，只读 | v2（不晚于 10:10 的最大版本） |
| 3 | `checkout_latest()` | v4 | 跟随 main | v4 |
| 4 | `checkout(3)` 再 `restore()` | v3（新增恢复版本） | 跟随 main | 恢复后的最新 |

第 1、2 步都没动分支指针——同事的查询仍看到 v4；第 3 步退出视图；第 4 步才把分支最新改成 v3 的内容，产生一个新版本。注意「恢复」并非把版本号倒退到 3，而是以 v3 的数据为基础新增一次提交——版本号继续增长，历史仍完整保留。

### 按时间戳为何落在更早版本

`checkout_as_of(10:10)` 时，v1（10:00）与 v2（10:05）都满足「不晚于 10:10」，v3（10:20）不满足；`max()` 取 v2。若调用方以为「10:10 附近应该是 v3」，就会误判数据。文档对此的建议是：记录 checkout 后的分支与版本，用 `checkout_branch(name, Some(version))` 精确重开，而不是反复用时间戳近似。

### 恢复对协作者可见，签出不可见

第 1 步之后，另一个句柄读到的仍是 v4——pin 是本句柄的局部状态。第 4 步 `restore()` 之后，新打开的句柄读到的是恢复内容——因为它改变了分支的最新指针。这个差异是本页最核心的结论：签出改变「我看到的」，恢复改变「大家看到的」。

### 签出状态被写入拒绝

若在 pinned=Some(3) 时尝试 `add`，`ensure_mutable` 抛「table cannot be modified when a specific version is checked out」。只有 `restore` 能通过——它调用 `restore_target` 而不是 `ensure_mutable`。这条约束把「看历史」和「改历史」在类型层面分开，避免误写。

### 三次失败路径的落点

时间旅行有几个会中途失败的地方，值得单独列出。第一，`checkout_as_of` 若目标时刻早于所有保留版本，`version_as_of` 返回 `InvalidInput`，句柄不变。第二，`restore_target` 三道校验任一不过——未签出、内部快照、跨分支、身份不匹配——都在发布事务前拒绝，存储不被触碰。第三，`as_latest` 的 `Arc::ptr_eq` 护栏若发现期间有并发 checkout，写回作废，恢复后的句柄仍停在被别人改动的状态。三条失败路径的共同点是：错误发生在提交前或提交被护栏挡下，不会出现「一半生效」的中间状态。

### checkout_latest 与 restore 的复位差异

两者最后都让句柄回到跟随状态，但路径不同。`checkout_latest` 走 `as_latest` + `reload`，确保看到分支真正的最新；`restore` 走 `as_latest`，因为刚发布的恢复事务本身就是最新。前者不动存储，后者产生新版本。若在 v4 上签出 v3 后调 `checkout_latest`，句柄回到 v4；调 `restore`，句柄回到「以 v3 数据为基础的新版本」。两个动作名字相近，结果一个是撤销视图、一个是改写历史，这正是本页反复强调的分界。

## 关键取舍

### 取舍一：签出与恢复分离，而不是一个带标志的接口

好处是「看历史」绝不误改共享状态，「改历史」必须显式调用恢复；代价是用户要理解两个动作的区别。源码把差异编码进不同的方法和文档，而不是靠一个布尔参数，这正是「互斥行为用可区分选项」的纪律。

### 取舍二：恢复产生新版本，而不是倒退指针

好处是历史完整、审计可追，协作者看到的是一次新的提交；代价是版本号不会回到过去，用户不能靠版本号判断「恢复发生在哪」。版本化的不可变存储天然适配这种恢复语义。

### 取舍三：按时间戳签出用「不晚于」而非精确匹配

好处是任意时刻都能落到一个确定快照，不必要求该时刻恰好有提交；代价是可能落在更早的版本，尤其企业版毫秒精度下。文档把「记录分支＋版本再重开」作为精确重放的补救路径。

### 取舍四：标签可移动，按标签签出每次重新解析

好处是标签可以作为「发布点」随意指向新版本；代价是同一标签在不同时间签出可能得到不同版本，幂等判定对 `Ref::Tag` 总是重算。这是把标签当可变引用而非固定别名的直接结果。

## 边界与常见误解

**误解一：以为 `checkout` 会改动共享的最新版本。** 不会。它只把本句柄钉到历史版本，其他实例不受影响，想让改动可见必须 `restore`。

**误解二：以为 `restore` 把版本号倒退过去。** 它以签出版本的数据发布一次新提交，版本号继续增长，历史不丢失。

**误解三：以为 `checkout_as_of(t)` 会命中 t 时刻恰好提交的版本。** 它取「不晚于 t 的最大版本」，可能落在更早的提交；企业版毫秒精度还会让同毫秒内更晚的提交也满足条件。

**误解四：以为按标签签出结果与按版本号签出一样稳定。** 标签可以 `update` 指向新版本，每次签出都重新解析；要固定快照应记下版本号。

**误解五：以为签出后还能照常写入。** `ensure_mutable` 拒绝所有写，只有 `restore` 例外——它走 `restore_target` 校验。

**误解六：以为跨分支快照可以直接恢复。** `restore_target` 要求可见分支等于跟踪分支，嵌入式表跨分支签出的快照必须先 `checkout_branch` 打开对应分支的句柄。

**误解七：以为内部查询快照也能 restore。** `restore_target` 要求 `query_snapshot=false`，内部快照会被拒绝，必须先 `checkout` 建立用户可见的时间旅行。

**误解八：以为分支名相同就能恢复。** `validate_branch_identity` 比对身份凭据，分支被删后重建同名分支会报 `RefNotFound`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/table.rs` | `checkout` / `checkout_as_of` / `checkout_tag` | 三种签出入口 |
| `rust/lancedb/src/table.rs` | `checkout_latest` / `restore` | 退出视图与发布恢复 |
| `rust/lancedb/src/table.rs` | `version_as_of` | 时间戳签出的「不晚于」判定 |
| `rust/lancedb/src/table.rs` | `tags` / `Tags` | 标签到版本的映射管理 |
| `rust/lancedb/src/table/dataset.rs` | `as_time_travel` / `as_of` | 包装器的签出落点 |
| `rust/lancedb/src/table/dataset.rs` | `restore_target` / `as_latest` | 恢复校验与跟随复位 |
| `rust/lancedb/src/table/delta.rs` | `TableDelta` | 两版本差异的辅助视图 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/table.rs` 与 `table/dataset.rs`，本页所有符号的出处。
- [LanceDB 文档：时间旅行](https://docs.lancedb.com/guides/tables/)：checkout、restore、list_versions 的用户侧说明。
- [Lance 数据集版本与事务](https://github.com/lancedb/lance)：底层恢复事务与版本列表的背景，内核不在本仓。

## 与主核 / AI 的关系

主核用事务与 MVCC 管理版本可见性，LanceDB 把「看历史」做成句柄局部状态、「改历史」做成显式事务。三条工程启示：

1. **视图切换与状态发布必须分开。** checkout 只改自己的视图，restore 才发布新版本；给 agent 设计回滚接口时，要把「预览」与「生效」做成两个动作，避免误把预阅当成回滚。
2. **恢复要校验身份，不是校验名字。** `restore_target` 比对分支身份与跟踪分支，防止同名重建导致错误恢复；给 agent 做外部资源回滚时，身份凭据比名字可靠。
3. **时间近似要留精确重放的逃生口。** `checkout_as_of` 可能落在更早版本，文档给出「记录分支＋版本再重开」的补救；给 agent 设计按时间查询的接口时，应同时提供精确到版本的重放方式。
