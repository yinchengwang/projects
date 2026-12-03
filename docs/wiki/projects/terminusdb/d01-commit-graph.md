---
project: terminusdb
feature: commit-graph
title: 提交图、分支头与公共祖先
page_type: feature
schema_version: 1
refs:
  - path: src/core/transaction/ref_entity.pl
    symbols: [branch_head_commit, insert_child_commit_object, insert_commit_object_on_branch, most_recent_common_ancestor, commit_uri_to_history_commit_ids, layer_uri_for_commit]
  - path: src/core/document/history.pl
    symbols: [document_history, commits_changed_id, commit_info_dict, squashed_delta_transaction]
---
## 一句话职责

`ref_entity.pl` 把每次写入变成带 `parent` 的 commit 节点并移动分支 `head`，`most_recent_common_ancestor/7` 则为 push/pull/rebase 计算两分支的最近公共祖先。

## 机制是什么

TerminusDB 的版本模型与 git 同构：commit 是不可变节点，branch 是指向 commit 的可变引用，commit 通过 `parent` 串成 DAG。`src/core/transaction/ref_entity.pl`（1661 行）的导出面列出了这套模型的全部操作：`branch_head_commit/3`、`insert_base_commit_object/5..7`、`insert_child_commit_object/6..8`、`insert_commit_object_on_branch/6..8`、`reset_branch_head/3`、`apply_commit_on_branch/7..8`、`most_recent_common_ancestor/7`、`commit_uri_to_history_commit_ids/3` 等。

**分支头移动是「删旧引用 + 插子提交 + 链新引用」三步。** `insert_commit_object_on_branch/8` 先 `branch_name_uri` 得到分支 URI，若 `branch_head_commit` 拿得到旧 head，就 `delete(Branch_Uri, head, Old_Commit_Uri)` 再 `insert_child_commit_object(..., Old_Commit_Uri, ..., Commit_Id, Commit_Uri)`；若分支还没有 head，则 `insert_base_commit_object` 建一个无 parent 的初始提交；最后无论哪条路径都 `link_commit_object_to_branch(Context, Branch_Uri, Commit_Uri)`。`reset_branch_head/3` 则 `ignore(unlink_commit_object_from_branch(...))` 后重新 link——**reset 允许分支回退，提交本身不变**。

**每个提交带 schema 层和 instance 层。** `layer_uri_for_commit/4` 从 commit URI 取出指定类型的层 URI；`insert_child_commit_object/8` 调 `insert_base_commit_object` 后插入 `t(Commit_Uri, parent, Parent_Commit_Uri)`。`copy_commit/3` 把 commit 文档与其 schema/instance 层文档一起从源库复制到目标库，`copy_commits/3` 再沿 parent 递归——**push/fetch 的传输单元是「提交 + 两层」而非单个 diff**。

`src/core/document/history.pl` 提供文档级历史：`document_history/5,6` 返回分页变更列表，`commit_info_dict/3` 把 commit id、author、message、timestamp、user 组装成字典，`commits_changed_id/5` 找出改动某 id 的提交。`squashed_delta_transaction/4` 的注释写明它把 head commit 的 instance 层压到共享 base 层——「one delta whose parent is exactly the base, so it cannot overshoot the segment」——用于 squash/rebase 场景。

## 怎么实现的

**提交对象写入。** `insert_base_commit_object/7` 生成 commit id 与 URI 并插入 commit 文档（含 author、message、timestamp、commit_type），`insert_child_commit_object/8` 在其上补一条 `insert(Commit_Uri, parent, Parent_Commit_Uri)`。初始提交用 `InitialCommit` 类型标识，`commit_uri_is_initial/2` / `commit_is_initial/2` 据此判定。`commit_uri_to_timestamp/3` 读取提交的 timestamp 供祖先计算排序。

**分支引用更新。** `branch_name_uri/3` 解析分支名到 URI，`link_commit_object_to_branch/3` 用 `once(ask(Context, insert(Branch_Uri, head, Commit_Uri)))` 挂 head；`unlink_commit_object_from_branch/2` 先查 `t(Branch_Uri, head, Commit_Uri)` 再 `delete`。`reset_branch_head/3` 用 `ignore(unlink...)` 容忍分支尚无 head，再 link 到目标——这是软重置的语义。

**祖先归并。** `most_recent_common_ancestor/7` 有四个分派子句：两边都是初始提交返回 `none` 且两条路径空；一边是初始提交则另一边取全历史路径；两边都非初始时取各自 timestamp 与 id 字符串，`empty_assoc(Seen1)` / `empty_assoc(Seen2)` 初始化 visited 集，`zip_commit_chains(...)` 按时间拉链找 `Common_Commit_Id`，再 `commit_path_to_ancestor/5` 算出两边从 head 到祖先的路径。`zip_descend/5` 用 `once(ask(Context, (t(Commit_Uri, parent, Parent_Uri), t(Parent_Uri, identifier, ...), t(Parent_Uri, timestamp, ...))))` 单步下降。

**应用与复制。** `apply_commit_on_branch/8` 把远端 commit 的层复制到本地并生成新的本地 commit，`copy_commit/3` 把 commit 与其 schema/instance 层文档一起 `insert_document` 到目标库，`copy_commits/3` 沿 parent 递归复制整条链。`history.pl` 的 `commits_changed_id/5` 反查哪些提交改过某文档 id，`document_history/5,6` 用 `lazy_lists` 做分页，`commit_info_dict/3` 汇总提交元数据。

## 关键取舍

**源码事实：** `insert_commit_object_on_branch/8` 中分支有旧 head 时 `delete(Branch_Uri, head, Old_Commit_Uri)` 再 `insert_child_commit_object(...)`，无 head 时 `insert_base_commit_object(...)`；`most_recent_common_ancestor/7` 对两个初始提交返回 `none` 且两条路径为空表，否则取两提交的 timestamp 并 `zip_commit_chains(...)`；`commit_uri_to_timestamp/3` 在祖先计算中被调用；`squashed_delta_transaction/4` 注释含「so it cannot overshoot the segment」。

**架构推论：** 「提交不可变、分支可变」让并发写入只需 CAS 分支 head，不必锁整库。

**架构推论：** 「提交携带两层」让任意历史点都能完整重建文档视图，代价是存储放大。

**架构推论：** 「祖先计算按时间戳拉链」把 DAG 搜索降成两条有序链归并，前提是时间单调。

**架构推论：** 「squash 压到精确 base」让段边界成为硬约束，避免区间重叠。

而有一处主核明显更强：**主核 `engine/db/` 的 WAL 是字节级顺序日志**，`pg_waldump` 可直接逐记录检查、LSN 是全局单调的硬件友好序号；TerminusDB 的提交图是 RDF 文档图，祖先要沿 `parent` 三元组走、时间戳是 `xsd:decimal` 的 rational——表达力更强但没有 `pg_current_wal_lsn()` 那样可直接比较的全局进度标量，诊断分支分叉只能靠遍历 history。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/core/transaction/ref_entity.pl` | `branch_head_commit` / `insert_commit_object_on_branch` | 分支头读取与提交写入 |
| `src/core/transaction/ref_entity.pl` | `insert_child_commit_object` / `layer_uri_for_commit` | 子提交与层引用 |
| `src/core/transaction/ref_entity.pl` | `most_recent_common_ancestor` / `commit_uri_to_history_commit_ids` | 公共祖先与历史路径 |
| `src/core/document/history.pl` | `document_history` / `commit_info_dict` | 文档历史与提交元数据 |
| `src/core/document/history.pl` | `commits_changed_id` / `squashed_delta_transaction` | 变更定位与 squash 增量 |

## 参考

- [TerminusDB 源码仓库](https://github.com/terminusdb/terminusdb)
- [Git 内部原理：Git 对象](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects)
- [PostgreSQL WAL 内部文档](https://www.postgresql.org/docs/current/wal-internals.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 WAL 与 LSN，提交图给 agent 工程的启示有五条。

其一，**历史不可变、引用可变**。commit 带 parent，branch 只是指针；agent 的任务历史也应追加不可变事件，只移动当前指针。

其二，**快照携带完整视图**。提交带 schema 与 instance 两层，agent 的检查点应能独立重建当时状态，而非只存增量。

其三，**分支操作用引用 CAS**。`reset_branch_head` 只改引用，agent 的回滚也应避免删除历史记录。

其四，**公共祖先决定合并策略**。push/pull 先算最近公共祖先，agent 合并多分支结果也应先找共同基点。

其五，**区间操作要钉死边界**。squash 的 delta parent 必须恰好是 base，agent 的批量压缩也要显式声明不可越界。
