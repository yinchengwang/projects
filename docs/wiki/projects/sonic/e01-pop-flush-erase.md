---
project: sonic
feature: pop-flush-erase
title: POP 差集删除与桶/集合级清空
page_type: feature
schema_version: 1
refs:
  - path: core/src/executor/pop.rs
    symbols: [pop, remaining_terms, iid_terms_hashes, count_popped, batch_flush_bucket]
  - path: core/src/executor/flushb.rs
    symbols: [flushb]
  - path: core/src/store/kv/mod.rs
    symbols: [batch_erase_bucket, batch_flush_bucket, delete_term_to_iids, set_term_to_iids]
  - path: core/src/executor/count.rs
    symbols: [counto, countb, countc, legacy_countb]
---
## 一句话职责

`Executor::pop` 拿「对象当前的词集合」减去「POP 给出的词集合」，按差集是否为空决定「整对象摘除」还是「逐词摘 IID」，`flushb` / `flushc` 则用键前缀区间删除整个桶或整个集合。

## 机制是什么

删除在 Sonic 里分三个粒度，共用一套键布局但走完全不同的路径：

- **POP（对象级、按词）**：`pop(collection, bucket, oid, input)` 先 `get_oid_to_iid` 拿 IID，再 `get_iid_to_terms` 拿该对象的全部词哈希，用 `LinkedHashSet` 做 `difference`：`iid_terms_hashes - input.tokens().map(Token::into_hash)`。差集大小与原始大小的差就是 `count_popped`（实际删掉的词数），这个数会作为 `RESULT <count>` 返回给客户端。
- **FLUSHB（桶级）**：`flushb` 直接 `batch_erase_bucket()` 加 `fst_pool.erase(collection, Some(bucket))`，把整个桶的 KV 键与对应的 FST 文件一起删。
- **FLUSHC（集合级）**：走 `Executor::flushc`，删整个集合目录（KV 的 RocksDB 实例目录 + FST 的集合目录）。

`batch_erase_bucket` 的写法是这套机制里最值得读的一段：它先构造五种键各自的 `into_prefix()`（五字节 `[idx, bucket<4B>]`），再为每种前缀拼出「最小键」`[prefix..., 0,0,0,0]` 与「最大键」`[prefix..., 255,255,255,255]`，然后：

```
batch.delete_range(&key_prefix_start, &key_prefix_end);
batch.delete(&key_prefix_end);   // RocksDB 的 end 是排他的，补一刀
```

这段补刀不是防御性编程，而是有真实语义的必要步骤：`delete_range` 的区间是 `[start, end)`，最大键本身落在开区间外，若不额外 `delete` 就会**永远留在库里**。而最大键恰好是 `route = 0xFFFFFFFF` 的那一条——在 `TERM_TO_IIDS` 里它对应的词哈希是 `4294967295`，在 `OID_TO_IID` 里对应哈希到这里的一个对象。也就是说漏掉这一刀不会立刻出错，而是在某个罕见哈希值上留下悬挂键，等下次重建同名桶时才以「数据比预期多」的形式浮出来。这类「区间删的边界依赖引擎的开闭区间约定」的错误，最容易在换存储引擎时被复制过去。

每种前缀的区间删**各自一个 `WriteBatch`** 并立即提交（注释留了个 `TODO: Move the batch outside the for loop?`），最后还要 `iid_incr_per_bucket.write().remove(&bucket.into_compact())` 把缓存里的 IID 计数清掉——否则重建同名桶时 IID 会接着旧值往上走。

## 怎么实现的

POP 的两条分支都由「差集是否为空」决定，而这两条分支的写法差别很大：

**整对象摘除（`remaining_terms.is_empty()`）**：日志写 `nuke whole bucket for pop executor`（措辞容易误导，实际摘的是对象不是桶），调 `kv_action.batch_flush_bucket(&mut batch, iid, oid, &iid_terms_hashes_vec)`。这个函数做四件事：删 `OID_TO_IID`、删 `IID_TO_OID`、删 `IID_TO_TERMS`，然后遍历原词表对每个词把 IID 从 `TERM_TO_IIDS` 里 `retain` 掉（列表空了就 `delete_term_to_iids`，否则 `set_term_to_iids` 重写），最后 `add_object_count(batch, -1)`。

**逐词摘除**：遍历 input 里的 token（同样 `UniqueBy` 去重），只处理「确实在原来的 `iid_terms_hashes` 里」的词；对每个词读 `get_term_to_iids`、`retain(|cur_iid| cur_iid != &iid)`；若列表被删空，除了 `delete_term_to_iids` 还要 `fst_store.pop_word(pop_term)` 把它从 FST 图摘掉（注释写 `Pop from FST graph (does not exist anymore)`）；否则 `set_term_to_iids` 重写。最后 `set_iid_to_terms` 把 `remaining_terms` 覆盖回去。

**注意 POP 不会减 `ObjectCount`**：只有 `batch_flush_bucket` 里才 `add_object_count(batch, -1)`，逐词摘除的路径没有这一步。这是语义上正确的——对象还在，只是命中的词少了。

`count` 三级统计是删除机制的观测面：

- `counto` 走 KV：`get_oid_to_iid` → `get_iid_to_terms` → `terms.len()`，返回**该对象命中的词数**；
- `countb` 走 KV：读 `META_TO_VALUE / ObjectCount`，返回**该桶的对象数**（不是词数）；
- `countc` 走 FST 文件系统：`fst_pool.count_collection_buckets` 数目录里 `.fst` 文件个数，即**该集合的桶数**；
- `legacy_countb` 标注为已废弃，走 FST 读 `count_words()`，返回词数——与 `countb` 语义完全不同，只为兼容旧客户端保留。

`flushb` 里有一条关键注释解释为什么不能在执行器外面调通用的桶擦除助手：`erasing a bucket requires a database lock, which would incur a dead-lock`。也就是说执行器已经持有 `executor_kv_lock_write!` 拿到的锁，再调池级擦除会二次加锁。它选择在持有锁的情况下直接调 `batch_erase_bucket`，并先拿 FST 的写锁（`fst_pool.lock_write_access()`）以便安全删图。

## 关键取舍

**源码事实：** `batch_erase_bucket` 用 `delete_range(最小键, 最大键)` 加一次 `batch.delete(最大键)`，注释明确写了「RocksDB 的 end 是排他的」；每种前缀一个独立 `WriteBatch` 且留了「是否把 batch 移到循环外」的 TODO；POP 的逐词路径**不减 `ObjectCount`**，只有整对象摘除才减；`legacy_countb` 与 `countb` 语义不同（词数 vs 对象数）；`flushb` 里的注释点明「调池级助手会二次加锁死锁」。

**架构推论：** 用键前缀区间删整桶，把「删一桶」从 O(键数) 降到几次区间删除，代价是**必须保证键布局让同桶的键连续**——这正是 `[idx | bucket | route]` 这个顺序的意义。`keys.rs` 开头那条 `TODO(major): Change index structure so bucket comes first` 也因此显得微妙：改顺序会让所有现存数据的桶不再连续。

**架构推论：** POP 的「差集为空就整摘、否则逐词摘」是**用一次全量读换删除的精确性**：要先读出对象的全部词才能算差集，于是删除的成本与对象词数成正比。若客户端频繁对同一对象做部分删除，每次都全量读一遍。

**架构推论：** `ObjectCount` 只在整对象摘除时递减，让「对象数」与「词数」两个统计口径明确分离；代价是客户端若依赖 `counto` 判断对象是否存在，删光所有词但没走整摘路径的对象会返回 0 而不是「不存在」。

**架构推论：** 删除路径是唯一需要「先读后写」的地方，因此它是整套设计里锁竞争最重的一段。`pop` 先 `executor_kv_lock_write!(kv_store)` 拿整库写锁，再在锁内做「读 OID→IID、读 IID→Terms、逐词读改 Term→IIDs、写批」——一次 POP 内可能发生数十次读。这也是为什么 `flushb` 必须在已持锁的上下文里内联擦除而不能复用池级助手：池级助手要重新拿锁，而锁不可重入。**锁的持有范围与读的次数共同决定了删除的吞吐上限**，而两者都没有被做成可观测的指标。

**架构推论：** `legacy_countb` 与 `countb` 同名不同义这件事，暴露的是「命令语义没有版本位」这一更普遍的问题：协议里只有命令名，没有版本协商（虽然 `STARTED` 里带了 `protocol(1)`，但没有任何按版本分流命令语义的代码）。一旦某个命令的返回值含义要改，唯一的选择是**加新命令名并让旧名永久保留歧义**。

**而有一处主核明显更强：** 主核 `engine/db/` 的删除是打 tombstone、由段合并时才物理丢弃，因此在合并前**老段始终可读、删除可回退、且不会出现「部分词删了部分没删」的中间态**；Sonic 的 POP 是就地改 posting 列表，写入后立刻可见且不可回退，中途失败只留下部分删除的索引——`batch_flush_bucket` 虽然同批原子，但逐词路径里对 FST 的 `pop_word` 是**另一个存储的独立操作**，两边的原子性无法保证。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/executor/pop.rs` | `pop` | 差集删除总流程与两条分支 |
| `core/src/executor/pop.rs` | `iid_terms_hashes` / `remaining_terms` | 对象原词集与差集 |
| `core/src/executor/pop.rs` | `count_popped` | 实际删掉的词数，作为 RESULT 返回 |
| `core/src/executor/pop.rs` | `batch_flush_bucket` | 整对象摘除：删四类键 + 每词摘 IID + 计数 -1 |
| `core/src/executor/flushb.rs` | `flushb` | 桶级擦除，KV 区间删 + FST 文件删 |
| `core/src/store/kv/mod.rs` | `batch_erase_bucket` | 五前缀区间删 + 最大键补刀 + 清 IID 缓存 |
| `core/src/store/kv/mod.rs` | `delete_term_to_iids` / `set_term_to_iids` | posting 列表删除与重写 |
| `core/src/executor/count.rs` | `counto` | 对象命中的词数 |
| `core/src/executor/count.rs` | `countb` / `countc` | 桶对象数 / 集合桶数 |
| `core/src/executor/count.rs` | `legacy_countb` | 已废弃的 FST 词数统计 |

## 参考

- [RocksDB DeleteRange 文档](https://github.com/facebook/rocksdb/wiki/DeleteRange)
- [Sonic 协议规范 PROTOCOL.md](https://github.com/valeriansaliou/sonic/blob/master/PROTOCOL.md)
- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)
- [Sonic issue 389：posting 列表重复条目](https://github.com/valeriansaliou/sonic/issues/389)

## 与主核 / AI 的关系

主核（`engine/db/`）删除是「打标记等合并」，Sonic 删除是「就地改列表」——一个可回退，一个立即生效。

**「键前缀区间删」对应主核的段级 tombstone。** 主核删一行打 tombstone，段合并时才丢弃，因此**合并前老段始终可读、删除可回退**；Sonic 的 `batch_erase_bucket` 直接 `delete_range` 掉整桶的键，删完即不可恢复。前者的代价是空间放大，后者是零回退能力。

**「跨两套存储的删除」对应主核的单段边界。** 主核的词表与 posting 在同一段的两个连续区间，删段即两边一致；Sonic 的 POP 要在 RocksDB 里改 posting、在 FST 上 `pop_word`，两步独立，**没有跨存储的原子性**。这正是拆存储的固有代价。

**「ObjectCount 只在整摘时减」对应主核的行数统计。** 主核在段头记录 `doc_count` 并随合并调整，口径唯一；Sonic 同时存在「对象数」「词数」「桶数」三个统计口径（`counto` / `countb` / `countc`），且 `legacy_countb` 与 `countb` 同名字不同义。多口径本身不是错，**同名不同义**才是坑。

**「flushb 内联擦除以避死锁」对应主核的 latch 成对约束。** 主核要求每个入口成对 `latch_lock()` / `latch_unlock()`，锁序显式；Sonic 靠注释提醒「再调池级助手会二次加锁」，把锁序知识写在调用点上而不是接口里。前者可检查，后者只能靠人读。

对 agent 工程最直接的五条启示：其一，**删除要区分「删对象」与「删词」两种语义**，混在一起会让计数口径失真；其二，**跨存储的复合操作要有补偿或明确放弃原子性**，Sonic 选择后者但没写下这句话；其三，**区间删除依赖键布局的同桶连续性**，改键顺序前必须先想清楚现有数据的可删性；其四，**同名不同义的命令是 API 债**，`countb` 与 `legacy_countb` 应该改名而不是并存；其五，**锁序知识不要只写在注释里**，把它做进 API（例如需要锁的地方必须传锁令牌）比提醒可靠。
