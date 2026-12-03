---
project: terminusdb
feature: transaction-consistency
title: 事务重试与数据版本一致性
page_type: feature
schema_version: 1
refs:
  - path: src/core/transaction/database.pl
    symbols: [with_transaction, retry_transaction, compute_backoff, multi_transaction, partial_commits, assert_data_version_at_commit, data_version_guard, throw_data_version_cas_lost]
  - path: src/core/transaction/validate.pl
    symbols: [commit_validation_objects, validate_validation_objects, graph_validation_obj]
---
## 一句话职责

`with_transaction/4` 用重试 + 退避包裹写操作，`assert_data_version_at_commit/2` 在提交锁内校验客户端传入的数据版本，二者共同实现乐观并发控制与跨图一致性。

## 机制是什么

`src/core/transaction/database.pl` 的 `retry_transaction/2` 注释直言「Retry transaction sets up some number of choice points for retrying a transaction together with a back-off strategy」，并警告「This is a side-effecting operation」。重试由 `between(0, Max_Transaction_Retries, Transaction_Retry_Count)` 提供 choice point：每次失败回溯到下一个计数，计数大于 0 时先检查 `multi_transaction(Query_Context)` 与 `partial_commits(Query_Context)`——若跨库事务已经部分提交就抛 `multi_transaction_error`，因为无法回滚；否则 `reset_query_context(Query_Context)` 重新打开图对象、`compute_backoff` 算退避并 `sleep(BackOff)`。

退避参数写死在源码里：`slot_size(2)`、`slot_coefficient(0.5)`、`slot_time(0.1)`，`compute_backoff/2` 用 `Slots0 is floor(C * (Slot ** Count)) + 1`、`MaxSlots is 10` 封顶、`random(0,Slots,This_Slot)` 加抖动，注释说明「even 10 retries complete within roughly 10 seconds」。**指数退避 + 抖动 + 硬上限**三件套防止重试风暴。

`with_transaction_/4` 用 `catch(call(Body), fail_transaction, ...)` 捕获显式的重试信号，配合 `nb_setval(transaction_retry_signal, true)` 区分「主动要求重试」与「普通失败」：主动信号触发回溯重试，普通 `fail` 立即失败。提交阶段调用 `query_context_transaction_objects` → `run_transactions(...)` 并用 `!` 截断——注释写「No going back now!」。重试耗尽时若带 `data_version_guard(Descriptor-Requested)` 就重新读一次实际版本，把陈旧前提报成 400 而非 500。

**数据版本 CAS 是提交锁内的 authoritative 检查。** `assert_data_version_at_commit/3` 的注释解释顺序：先 `head(Graph, _Layer, Expected_Version)` 捕获期望版本作为 `nb_force_set_head/3` 的 CAS 前提，再 `open_descriptor` 读新鲜事务取 `Actual`，`compare_data_versions(Requested, Actual)` 通过后 `record_expected_label_version`。捕获在前保证期望版本不大于已验证状态——两者之间若来了外部提交，要么新鲜读失败（data_version_mismatch，不重试），要么 CAS 失败（回溯重试再断言）。

`run_transactions/4` 的顺序是：事务对象→验证对象、推断迁移、`validate_validation_objects/3` 收集 witnesses（非空抛 `schema_check_failure`）、`pre_commit_hook`、对排好序的库 key 加 meta commit 锁，在锁内 `commit_validation_objects/2` 提交，最后释放锁再跑 `post_commit_hook`——注释写明锁在 post hook 前释放是为了避免自动优化插件再次抢同一把锁死锁。

## 怎么实现的

**重试的 choice point。** `retry_transaction/2` 用 `between(0, Max_Transaction_Retries, Transaction_Retry_Count)` 让 Prolog 回溯天然生成重试轮次。第 0 轮直接跑 Body；第 N>0 轮先判断 `multi_transaction` 且 `partial_commits` 则抛 `multi_transaction_error`，否则 `reset_query_context/1` 清空读写对象与 builder 状态、`compute_backoff(N, BackOff)` 算等待、`sleep(BackOff)` 后重跑。

**重试信号。** `with_transaction_/4` 把 Body 包在 `catch(call(Body), fail_transaction, (nb_setval(transaction_retry_signal, true), fail))` 里。成功路径检查 `nb_current(transaction_retry_signal, true)` 决定是否再回溯；失败路径同样检查该标志——是则回溯重试，否则 `!, fail` 立即失败。`setup_call_cleanup(pre_transaction_tabling, ..., post_transaction_tabling)` 保证每轮结束都 abolish trampoline 与私有表，避免缓存跨重试污染。

**提交期版本断言。** `assert_data_version_at_commit/3` 对 `Requested \= no_data_version` 的情况：先 `root_label_name` 解析出 label，`safe_open_named_graph` 取图，`head(Graph, _Layer, Expected_Version)` 捕获 CAS 前提；再 `open_descriptor(Descriptor, Fresh_Transaction)` 与 `transaction_data_version(Fresh_Transaction, Actual)`，`compare_data_versions(Requested, Actual)` 通过后 `record_expected_label_version`。`retract_unconsumed_label_versions/1` 在 `call_cleanup` 的清理分支里撤掉没被消费的一次性前提，防止「校验通过但提交抛错」的残留前提污染后续外部提交。

**CAS 失败分类。** `throw_data_version_cas_lost/2` 在锁内 CAS 失败时重新读新鲜事务：若 `Actual \= Requested` 说明前提确实陈旧，抛 `data_version_mismatch` → 400；否则抛 `data_version_cas_lost` → 500。这把「客户端版本过期」与「服务端提交故障」分开。`validate.pl` 的 `graph_validation_obj` 结构含 `descriptor`、`read`、`changed`、`layer_changes: AddedIRIs-RemovedIRIs`，让后续校验能只针对变化部分。

## 关键取舍

**源码事实：** `compute_backoff/2` 中 `slot_size(2)`、`slot_coefficient(0.5)`、`slot_time(0.1)`、`MaxSlots is 10`、`random(0,Slots,This_Slot)`；`retry_transaction/2` 对 `multi_transaction` 且 `partial_commits` 直接抛 `multi_transaction_error`；`assert_data_version_at_commit/3` 先 `head(Graph, _Layer, Expected_Version)` 再 `open_descriptor` + `compare_data_versions` + `record_expected_label_version`；`run_transactions/4` 注释说锁在 `post_commit_hook` 前释放以避免死锁。

**架构推论：** 「主动重试信号 vs 普通失败分离」让只有冲突才重试，业务失败不会白跑多轮。

**架构推论：** 「捕获在前、验证在后」把 CAS 期望钉在一个不劣于已验证状态的点上，避免竞态窗口。

**架构推论：** 「多库部分提交即抛错」承认跨库原子性不可得，选择显式失败而非静默不一致。

**架构推论：** 「锁内提交、锁外钩子」把插件副作用移出临界区，用顺序换死锁免疫。

而有一处主核明显更强：**主核 `engine/db/` 的 MVCC 用 xmin/xmax 做多版本快照**，`synchronous_commit`、`pg_locks`、`pg_stat_activity.wait_event_type` 可从 SQL 直接观察与调优；TerminusDB 的冲突处理靠 Prolog choice point 与 `sleep(BackOff)`，等待原因与重试次数只进 `Meta_Data.transaction_retry_count`，没有系统视图可实时查看「谁在等哪把分支锁」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/core/transaction/database.pl` | `with_transaction` / `retry_transaction` | 事务包裹与冲突重试 |
| `src/core/transaction/database.pl` | `compute_backoff` / `partial_commits` | 抖动退避与部分提交判定 |
| `src/core/transaction/database.pl` | `assert_data_version_at_commit` / `data_version_guard` | 提交期版本 CAS 校验 |
| `src/core/transaction/database.pl` | `throw_data_version_cas_lost` | CAS 失败的 400/500 区分 |
| `src/core/transaction/validate.pl` | `commit_validation_objects` / `validate_validation_objects` | 校验与提交总入口 |
| `src/core/transaction/validate.pl` | `graph_validation_obj` | 图级验证对象结构 |

## 参考

- [TerminusDB 源码仓库](https://github.com/terminusdb/terminusdb)
- [PostgreSQL MVCC 文档](https://www.postgresql.org/docs/current/mvcc.html)
- [乐观并发控制（Wikipedia）](https://en.wikipedia.org/wiki/Optimistic_concurrency_control)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 MVCC 与锁监控，事务一致性给 agent 工程的启示有五条。

其一，**只有可重试错误才重试**。主动信号与普通失败分离，agent 的工具重试策略也应对错误分类，不能一律重放。

其二，**退避要加抖动和上限**。指数退避 + random + MaxSlots，agent 的并发任务重试同样要避免同步重试风暴。

其三，**CAS 期望要在锁前捕获**。捕获在前保证期望不劣于验证状态，agent 的乐观更新也应固定一个版本前提再校验。

其四，**不可回滚的部分提交要显式报错**。多库写入无法原子时立即抛错，agent 的跨系统写入也应声明一致性边界。

其五，**钩子移出临界区**。锁内只做提交，agent 的通知与指标上报也不应占用共享资源锁。
