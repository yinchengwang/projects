---
project: sonic
feature: push-ingest-merge-operator
title: 推文与 merge operator 增量写入
page_type: feature
schema_version: 1
refs:
  - path: core/src/executor/push.rs
    symbols: [push, assign_new_iid, last_assumed_new_oid, WriteBatch]
  - path: core/src/store/kv/util.rs
    symbols: [default_merge_operator, prepend_u32_list, u32_max, i32_counter, encode_u32_list_mapped, decode_u32_list_mapped]
  - path: core/src/store/kv/mod.rs
    symbols: [KvStore, KvStoreActionReadWrite, get_new_iid, iid_incr_per_bucket, add_term_to_iids, add_iid_to_terms, add_object_count, do_write]
---
## 一句话职责

`Executor::push` 把一篇文本的去重词集合与一个对象 id 一次性写成一批 RocksDB 写操作，而「怎么把新值与旧值合并」被下推成三种 merge operator，让并发写入不需要读-改-写。

## 机制是什么

一次 `PUSH collection bucket oid "text"` 在写入侧要做四件事，全在同一个 `WriteBatch` 里：

1. **定 IID**：`assume_new`（协议上的 `NEW` 元参数）为真时，先看 `last_assumed_new_oid` 里缓存的上一个 OID 是否就是当前 OID，是则复用它的 IID；否则走 `assign_new_iid`。非 `NEW` 路径先 `get_oid_to_iid` 查旧映射，查到就复用（`is_new = false`），查不到才新建。这条逻辑是 issue #405 的补丁：大文档超过单行 `BUFFER_SIZE` 会被客户端拆成多次 `PUSH ... NEW`，若每次都分配新 IID，同一文档就被切成多个对象，于是用「上次假设为新的 OID」把同一文档的续写钉在同一个 IID 上。
2. **推词进 FST**：对每个去重后的词调 `fst_store.push_word`——注意这里只写内存 pending 集合，不落盘。
3. **写正排**：`add_term_to_iids(term_hash, once(iid))`，即「这个词多了一个对象」。
4. **写反排**：新建对象用 `set_iid_to_terms` 整体覆盖，增量续写用 `add_iid_to_terms` 追加。

`assign_new_iid` 里 `get_new_iid` 一次做两件事：把 `ObjectCount` 计数 +1，并拿到递增后的 `IIDIncr` 作为新 IID；随后 `set_oid_to_iid` 与 `set_iid_to_oid` 写双向映射。三者同批提交。

真正精巧的是**值不是覆盖写而是合并写**。`KvStorePool::open` 在构造 `rocksdb::Options` 时用 `set_merge_operator_associative("default_merge", default_merge_operator)` 注册了一个全局合并器，它按键首字节分派：

- `META_TO_VALUE` 且 route 是 `IIDIncr` → `u32_max`：取旧值与所有操作数的**最大值**（`store/kv/util.rs` 注释解释：增量写入的到达顺序无法保证，取最大值才安全）。
- `META_TO_VALUE` 且 route 是 `ObjectCount` → `i32_counter`：带符号累加（注释详细论证了为什么不能用 u32 累加——中间态会被编码成 u32 后又当操作数参与下轮合并，`(None, [-1,-1])` 与 `(None, [1,1,1])` 会算出 3 而不是 1）。
- `TERM_TO_IIDS` / `IID_TO_TERMS` → `prepend_u32_list`：把新 u32 去重后**前插**到旧列表前面，旧值里已出现过的跳过。

## 怎么实现的

`prepend_u32_list` 的写法值得逐点读。它先算 `operands_total_len`，用 `Vec::with_capacity(current.len() + operands_total_len)` 一次分配，然后：

- 先把整段预留成 `0`，用 `cursor = operands_total_len` 从尾部往前填，避免最后做 reverse；
- 用一个 `HashSet<&[u8]>` 记录已经写入的操作数分片，重复的直接丢（注释点明实测 `operands` 长度到过 13761，所以去重必须压住复杂度）；
- 填完用 `res.split_off(cursor)` 切掉前面因去重留下的空洞；
- 最后遍历旧值，**已经在 `seen` 里的分片直接跳过**（对应 issue #389 的重复条目问题），否则追加。

前插而不是追加，是为了让 `TERM_TO_IIDS` 的语义变成「最近写入的对象排在前面」——`search.rs` 的注释也印证：「用 `IndexMap` 而不是 `HashMap` 是为了保持插入顺序，它对应反向的数据摄入顺序」。

`get_new_iid` 在 `KvStore` 上有一层 `iid_incr_per_bucket: RwLock<HashMap<u32, StoreObjectIid, NoopU32HasherBuilder>>` 缓存，注释写明「大 memtable 读性能差，缓存后基准测试吞吐提升约 23%」。未命中时 `fetch_iid_incr` 读库，取到后顺手做一次 **COMPAT 回填**：若 `ObjectCount` 键不存在（老版本只有 `IIDIncr`），用当前 `IIDIncr` 值补写一个 i32 `ObjectCount`，并标 `TODO(major): Remove compat backfill`。

读侧的 `get_object_count` 藏着一段更值得读的修补。它把 `ObjectCount` 读成 i32 之后，会先向下取一个兜底值 `iid_incr_fallback = IIDIncr + 1`（`saturating_add`，且同样先查缓存再查库），然后判 `count < 0 || count as u32 > iid_incr_fallback`——任一成立就说明这个计数不可信，**立刻把修正值写回数据库**并返回兜底值。注释交代了根因：「Sonic v1.10.0 的有符号计数器曾按无符号存，本身不是问题，但因为 RocksDB 合并操作的方式，大批量会让部分计数被误解，最终和差得很远」。这条修补只在第一次触发，之后库里的值就被改正了。

这是一条典型的「合并语义留下历史脏数据」的记录：`i32_counter` 现在的实现是对的，但**旧版本写进去的错误中间态已经落在盘上**，只能在读路径上做一次性的自愈，而不是靠迁移脚本。

写入本身在 `do_write`：按 `kv_store_config.database.write_ahead_log` 决定 `write_options.disable_wal(...)`，然后 `write_opt`。也就是说 **WAL 是否开启是配置项**，`config.cfg` 默认为 true，关掉能省 SSD 写但断电会丢未 flush 的批。

## 关键取舍

**源码事实：** `default_merge_operator` 按 `key[0]` 分派三类合并，`META_TO_VALUE` 再按 `&key[5..9]` 区分 `IIDIncr` 与 `ObjectCount`；`u32_max` 与 `i32_counter` 的注释各自写明了「为什么不能简单地加减」；`prepend_u32_list` 用 `seen` 集合同时做「操作数去重」与「旧值跳过」；`get_new_iid` 的缓存注释给出 `~23%` 的实测吞吐提升；`last_assumed_new_oid` 的存在理由（issue #405 的分片写入）写在字段注释里。

**架构推论：** 把合并语义下推给存储引擎，等于**用「可交换的写」换掉读-改-写**：`TERM_TO_IIDS` 的追加、`ObjectCount` 的加减、`IIDIncr` 的取最大，三者都不需要先读当前值，于是并发写同一桶不会互相覆盖。代价是**合并函数必须对所有中间态正确**——`i32_counter` 那段长注释就是在为这条不变量辩护。

**架构推论：** 前插让 posting 列表天然按「后写在前」排，于是新对象在结果里天然更靠前；但这条顺序没有被任何排序逻辑显式保证（无稳定的「写入时间戳」），只靠 `overall_score` 同分时 `sort_by` 的稳定性，属于**隐式契约**。

**架构推论：** `last_assumed_new_oid` 是一个 `RwLock<Option<(String, StoreObjectIid)>>` 单槽缓存，只记住**最后一次** OID。若两个客户端交替续写两个大文档，缓存会反复失效并重新分配 IID——这是用最小状态解决 issue #405 的代价，正确性依赖「同一文档的续写请求是连续到达的」。

**架构推论：** `push` 里对 FST 与 KV 的写入分属两条完全不同的通道：`fst_store.push_word` 只碰内存里的 `pending.push` 集合（同步、无 IO），而 KV 侧全部塞进同一个 `WriteBatch` 一次性提交。于是「一次 PUSH 是否可见」有两套时间线：KV 侧在 `do_write` 返回时可见（且是否持久取决于 WAL），FST 侧要等下一次 consolidate 才可见。客户端做「推完立刻搜」时，精确匹配能命中（走 KV），而前缀补全与纠错可能暂时命中不了（走 FST）——**同一份数据在两个索引面上的可见性不同步**，且没有任何 API 能让调用方等待 FST 收敛。

**架构推论：** `get_new_iid` 在拿缓存写锁期间会调 `get_iid_incr`（可能触发一次数据库读），也就是**在整个读库过程中持有写锁**。这在单桶写入上是安全的（写路径本来就串行），但如果缓存未命中频繁发生，写锁的持有时间会被磁盘读拉长，成为并发的隐性瓶颈。注释给出的 `~23%` 提升正是缓存命中后的收益，反过来说也暗示了未命中时的代价有多大。

**而有一处主核明显更强：** 主核 `engine/db/` 的写入走 WAL 的 redo/undo，事务边界显式、失败可回滚、崩溃后可重放；Sonic 的一次 `PUSH` 虽然同批原子，但**没有任何跨命令的事务概念**，`ENDED` 前的写入是否已 flush 取决于后台 tick，断电时未 flush 的批只能靠 WAL 兜底（而 WAL 可被配置关掉）。主核能回答「这条写入是否已持久」，Sonic 只能回答「这个批已经交给 RocksDB」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/executor/push.rs` | `push` | 一次 PUSH 的完整写入流程 |
| `core/src/executor/push.rs` | `assign_new_iid` | 新 IID 分配 + 双向映射写入 |
| `core/src/executor/push.rs` | `last_assumed_new_oid` | 单槽缓存，修复大文档分片写入重复分配 IID |
| `core/src/store/kv/util.rs` | `default_merge_operator` | 按 idx 分派的全局合并器 |
| `core/src/store/kv/util.rs` | `u32_max` | IIDIncr 取最大值，容忍乱序到达 |
| `core/src/store/kv/util.rs` | `i32_counter` | ObjectCount 带符号累加及其实验论证 |
| `core/src/store/kv/util.rs` | `prepend_u32_list` | 去重前插，旧值已含分片则跳过 |
| `core/src/store/kv/mod.rs` | `get_new_iid` | 缓存命中即递增，未命中读库并 COMPAT 回填 |
| `core/src/store/kv/mod.rs` | `iid_incr_per_bucket` | 每桶 IIDIncr 缓存（基准 ~23% 吞吐提升） |
| `core/src/store/kv/mod.rs` | `do_write` | 按配置决定是否禁用 WAL 后提交批 |
| `core/src/store/kv/mod.rs` | `add_term_to_iids` / `add_iid_to_terms` / `add_object_count` | 三种 merge 写入 |

## 参考

- [Sonic issue 405：NEW 标志与大文档分片](https://github.com/valeriansaliou/sonic/issues/405)
- [RocksDB Merge Operator 文档](https://github.com/facebook/rocksdb/wiki/Merge-Operator)
- [Sonic 内部实现说明 INNER_WORKINGS.md](https://github.com/valeriansaliou/sonic/blob/master/INNER_WORKINGS.md)
- [xxHash32 规格](https://github.com/Cyan4973/xxHash/blob/dev/doc/xxhash_spec.md)

## 与主核 / AI 的关系

主核（`engine/db/`）用 WAL + 事务状态机保证「写入要么整体生效、要么整体消失」；Sonic 用 merge operator 保证「多路写入互不打架」，但两者的保证强度不同。

**「merge operator 替代读改写」对应主核的 WAL redo 记录。** 主核把一次修改写成 redo 记录再重放，中间态由 WAL 保护；Sonic 把「怎么合并」写成纯函数交给 RocksDB，任何时刻的半成品都能被后续合并修正。前者靠**日志顺序**保证可重放，后者靠**合并函数对所有中间态正确**保证幂等。

**「IIDIncr 取最大值」对应主核的 xid 单调分配。** 主核在事务启动时分配 xid，顺序由提交点裁定；Sonic 让多个写入者各自算出候选 IID，再由 `u32_max` 收敛到最大——这意味着**中间可能出现过被放弃的 IID**（`saturating_add` 与缓存未命中都会跳过号段），对象数因此不等于最大 IID。

**「ObjectCount 用 i32 而非 u32」对应主核的行数统计。** 主核在段头记录 `doc_count` 并随段合并调整；Sonic 必须在合并函数里用带符号数，否则负增量在中间态编码成 u32 后会污染下一轮合并。这条经验是**「累加器必须有符号」**的教科书案例。

**「WAL 可关」对应主核的持久化保证。** 主核不允许关掉 WAL，因为崩溃恢复是它的核心承诺；Sonic 把 `write_ahead_log` 暴露成配置，默认开、可关，注释只说「关掉能省 SSD 写」。这是**性能与耐久性的显式对赌**。

对 agent 工程最直接的五条启示：其一，**能下推给存储引擎的合并逻辑就不要自己读改写**，前提是合并函数对全部中间态正确；其二，**累加器一律用带符号类型**，无符号在合并语义里会静默算错；其三，**前插列表要配去重**，否则重复 `PUSH` 会让 posting 无限膨胀；其四，**用单槽缓存修复分片问题时要写清正确性前提**（Sonic 依赖续写连续到达）；其五，**持久化开关要明确标注代价**，`write_ahead_log = false` 这种选项必须紧邻一句「断电会丢」。
