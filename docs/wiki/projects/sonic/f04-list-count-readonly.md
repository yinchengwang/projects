---
project: sonic
feature: list-count-readonly
title: 词表遍历与计数：LIST 走 FST stream，COUNT 走 KV 元数据
page_type: feature
schema_version: 2
refs:
  - path: server/src/channel/command.rs
    symbols: [dispatch_list, dispatch_count, dispatch_countb, dispatch_countc, dispatch_counto, handle_list_meta]
  - path: core/src/executor/list.rs
    symbols: [list]
  - path: core/src/executor/count.rs
    symbols: [counto, countb, countc, legacy_countb]
  - path: core/src/store/fst/mod.rs
    symbols: [list_words, as_stream, count_words]
  - path: core/src/store/kv/keys.rs
    symbols: [KvStoreKey, StoreMetaKey, META_TO_VALUE, meta_to_value]
  - path: core/src/store/kv/mod.rs
    symbols: [get_meta_to_value, get_object_count, get_iid_incr]
---

# 词表遍历与计数：LIST 走 FST stream，COUNT 走 KV 元数据

## 先讲个场景

你在调试一个线上索引：搜索某个词一直没结果，你想知道「这个词到底进没进词表」。Sonic 没有 `EXPLAIN` 之类的命令，但给你两条只读入口。`LIST <collection> <bucket> LIMIT(20) OFFSET(100)` 把桶里的词按字典序一页页吐出来；`COUNT <collection> <bucket>` 告诉你这个桶有多少对象。看起来都是「看看里面有什么」，你会以为它们走同一条路径——其实它们连存储都不碰同一份。

`LIST` 只碰 FST：它打开 `<collection>/<bucket>.fst`，拿 `fst::Set` 的 stream，按字典序从头走，`skip(offset).take(limit)` 后把词转成字符串返回。它完全不看 RocksDB，所以即使 KV 里的 posting 一条都没有，LIST 照样能把词吐出来。`COUNT` 恰恰相反：不带对象 id 的桶级 COUNT 新版本走 KV 的元数据键 `META_TO_VALUE(ObjectCount)`，读取一个 4 字节的 i32 计数；带 id 的对象级 COUNT 走 `OID_TO_IID` 再 `IID_TO_TERMS`，数某个对象的词条；collection 级 COUNT 则干脆数 FST 目录个数。三条 COUNT 子路径分别落在三处完全不同的数据源上。

这里有三个容易踩的坑。第一，`LIST` 的 `LIMIT` 有上下界（`1..=list_limit_maximum`），超界直接被 `PolicyReject` 挡在命令解析层，不会到 executor。第二，`COUNT` 的旧语义与新语义并存：`COUNT <collection> <bucket>` 走的是 `legacy_countb`（数 FST 词数），`COUNTB <collection> <bucket>` 才是新的 `countb`（读 KV 对象数）——名字不同、数字含义也不同。第三，`get_object_count` 不是一次简单的 `get`：它带 v1.10.0 的兼容性修复，遇到负数或明显超过 `IIDIncr` 的脏计数会顺手改正并回落到 `IIDIncr`。这一页就把这三条只读路径从命令分派一路拆到各自的存储读。

## 一句话职责

`dispatch_list` 在搜索模式解析 `LIMIT`/`OFFSET` 后调 `Executor::list`，后者持 FST 读锁、acquire 图并执行 `list_words(limit, offset)` 做字典序分页；`dispatch_count` 在 ingest 模式按参数个数分流到 `counto`（对象词条数）、`countb` / `legacy_countb`（桶对象数或词数）、`countc`（collection 桶数），三者分别读 KV 倒排、KV 元数据与 FST 文件系统。

## 机制是什么

### 两条只读命令，两种模式，两套 executor

`LIST` 注册在 `ChannelMessageModeSearch`，`COUNT` 注册在 `ChannelMessageModeIngest`。这不是随便分的：`LIST` 是词表浏览，属于「查」的语义；`COUNT` 属于统计与运维核对，被归进 ingest 模式。两者的 handler 都走 `commit_pending_operation` 或 `commit_result_operation` 包装——前者先发 `PENDING` 再同步执行，后者直接返回Result。

<figure class="wiki-viz" data-viz="sonic-list-count-dispatch" data-kind="flow-chart" data-title="dispatch_list 与 dispatch_count 的分流：两种模式、三个 COUNT 子路径"></figure>

`dispatch_list` 的解析循环值得细看：它用 `ChannelCommandBase::parse_next_meta_parts` 逐个读 `KEY(VALUE)` 形式的元参数，交给 `handle_list_meta`，把解析出的 `LIMIT` 与 `OFFSET` 分别塞进 `list_limit` 与 `list_offset`。最后一道检查是 `list_limit < 1 || list_limit > list_limit_maximum` → `PolicyReject("LIMIT out of minimum/maximum bounds")`。默认值来自 `ctx.search_config.list_limit_default`，上限来自 `list_limit_maximum`——两者都是配置项，不是硬编码。

`dispatch_count` 则完全按「参数个数」分流：三个参数（collection、bucket、object）走 `counto`；两个参数走已弃用的 `legacy_countb`；一个参数走 `countc`。它还有三个同义的旧命令 `COUNTB`、`COUNTC`、`COUNTO`，分别固定调用 `countb`、`countc`、`counto`——`COUNTB` 与 `COUNT <coll> <bucket>` 的差别就是新旧语义的分野。

### LIST 的字典序分页：stream + skip + take

`Executor::list` 的实现很短：先 `let _fst_read_guard = self.fst_pool.lock_read_access()` 持读锁，再 `self.fst_pool.acquire(collection, bucket)`，成功后调 `fst_store.list_words(limit as usize, offset as usize)`。`limit` 与 `offset` 在命令层分别是 `QuerySearchLimit`（16 位）与 `QuerySearchOffset`（32 位），转成 usize 后传下去。

`list_words` 本身就是整条机制的落点：

```rust
pub fn list_words(&self, limit: usize, offset: usize) -> Result<Vec<String>, ()> {
    let stream = self.as_stream();
    match stream
        .into_strs()
        .map(|words| words.into_iter().skip(offset).take(limit).collect())
    {
        Err(err) => { tracing::debug!("conversion of stream failed: {err:?}"); Err(()) }
        Ok(words) => Ok(words),
    }
}
```

`as_stream()` 返回 `fst::set::Stream`，`into_strs()` 把 stream 适配成 `Iterator<Item = Result<String, ...>>`。`skip(offset).take(limit)` 是标准的惰性分页——它不预先收集全部词，而是从 stream 头部推进 offset 次，再取 limit 个。因为 FST 的词按字典序排列且 stream 按序推进，所以翻页天然有序。

代价是**深翻页慢**：`OFFSET(100000)` 意味着从 stream 头部跳十万次，FST 的 stream 推进虽是 O(长度) 而非 O(1)，但十万次累加起来不是常数。而且 `skip` 之前如果 stream 中有非法 UTF-8 词，`into_strs()` 会返回 Err，整个 LIST 失败——它不像 `FstStreamIterator` 那样用 `from_utf8` 把坏词过滤掉。

<figure class="wiki-viz" data-viz="sonic-list-count-paging" data-kind="step-machine" data-title="list_words 按 limit/offset 推进 FST stream：游标如何按字典序分页吐词"></figure>

### COUNT 的三条数据路径

`counto` 数「某个对象有几个词」：持 KV 读锁 → acquire KV store → `executor_kv_lock_read!` → `get_oid_to_iid(oid)` 把外部 id 解析成内部 32 位 IID → `get_iid_to_terms(iid)` 取该 IID 的词条列表 → 返回 `terms.len() as u32`。如果 OID 不存在或 IID 没有词条，返回 0（`.ok_or(()).or(Ok(0))` 这个写法值得注意：先把 `Option` 转成 `Result`，再无条件 `or(Ok(0))`，所以任何 None 都变成 0，只有 `get_*` 内部返回 `Err` 时才会传播错误）。

`countb` 数「某个桶有几个对象」：无锁、直接 acquire KV store（传 `create_if_missing = false`），读 `get_object_count()`。store 不存在时返回 0。它是新 `COUNTB` 命令的路径。

`countc` 数「某个 collection 有几个桶」：调 `fst_pool.count_collection_buckets(collection)`，直接读 FST 目录结构数文件，完全不打开任何 store，也不读 KV。它是最轻的一条。

`legacy_countb` 是 `COUNT <coll> <bucket>` 的实际目标：持 FST 读锁、acquire FST store、返回 `fst_store.count_words()`——即数词数而不是对象数。这正是新旧语义的关键差别：`COUNTB` 返回对象数，`COUNT` 两参数返回词数。

### `get_object_count` 的兼容性修复

这是 COUNT 路径里最容易被低估的一段。`get_object_count` 从 `KvStoreKey::meta_to_value(&bucket, &StoreMetaKey::ObjectCount)` 构造 9 字节键，读出一个 4 字节值，按小端解成 i32。它不像普通计数那样直接返回：

1. 先算一个 `get_iid_incr_fallback()`：读 `IIDIncr` 元数据，返回 `u32::from(n).saturating_add(1)`。因为 IID 从 0 开始自增，`IIDIncr + 1` 就是对象数。
2. 若读到的 4 字节值 `count < 0` 或 `count as u32 > iid_incr_fallback`，判定为 v1.10.0 的脏数据（当年把有符号计数按无符号存，大批量写时 partial merge 被误读，累加结果严重偏离）。此时**顺手把正确值写回数据库**，并返回 fallback。
3. 若值长度不是 4 字节，返回 io 错误；若键不存在，直接返回 fallback（兼容从旧版本迁移上来的库）。

所以「COUNT 是常数时间读元数据键」这句只在健康数据下成立：它是一次 KV get，确实是 O(1) 量级，但旁边挂着一次 fallback 计算与可能的写回。注释明确写着上限是 `i32::MAX`（即 `u32::MAX / 2`），因为底层用 i32 存。

<figure class="wiki-viz" data-viz="sonic-list-count-meta-layout" data-kind="struct-layout" data-title="get_object_count 从 META_TO_VALUE 读计数：9 字节键与 4 字节 i32 值"></figure>

## 数据结构长什么样

### 九字节键里的元数据槽

`KvStoreKey` 是 `#[repr(transparent)]` 的 `[u8; 9]`，格式固定为 `[idx<1B> | bucket<4B> | route<4B>]`。`META_TO_VALUE` 常量值是 0，`StoreMetaKey::ObjectCount` 的 `as_u32()` 是 1，`IIDIncr` 是 0。所以对象计数的键就是：`idx = 0`、`bucket = bucket.into_compact()`、`route = 1`。整条 COUNT 元数据读就是对这个确定键的 `database.get`。

`StoreMetaKey` 是只有两个变体的枚举，注释两处写着「WARN: Don't update values here, it would break the index! Only add new cases.」——这两个数字是持久化格式的一部分，改动会让既有索引的元数据全部错位。`meta_to_value` 构造键后，`get_meta_to_value<T: FromStr>` 把值当 UTF-8 字符串再 `parse::<T>()`；而 `get_object_count` 绕开这个泛型路径，直接按 4 字节小端解 i32，因为兼容修复需要看原始字节。

### 三种 COUNT 的数据源对照

| 命令 | executor 方法 | 数据源 | 持锁 | 复杂度 |
|---|---|---|---|---|
| `COUNT <coll> <bucket> <object>` / `COUNTO` | `counto` | KV `OID_TO_IID` + `IID_TO_TERMS` | KV 读 + store 读 | O(对象词数) |
| `COUNTB <coll> <bucket>` | `countb` | KV `META_TO_VALUE(ObjectCount)` | 无显式读锁 | O(1) |
| `COUNT <coll> <bucket>` | `legacy_countb` | FST `count_words()` | FST 读 | O(1)，读图 cardinality |
| `COUNT <coll>` / `COUNTC` | `countc` | FST 文件系统目录数 | 无锁 | O(桶数) |

这张表纠正了一个常见误解：COUNT 不是「一条命令、一种计数」，而是四种语义挤在同一个动词下，其中两种同名不同实现。运维做数据核对时必须知道自己调的是哪一条，否则会把「词数」当成「对象数」。

### LIST 的分页参数边界

`QuerySearchLimit` 是 `u16`（对应协议里的 `0 <= count < 2^16`），`QuerySearchOffset` 是 `u32`。命令层用 `list_limit_default` 与 `list_limit_maximum` 两个配置值夹住 LIMIT；OFFSET 没有上限检查，直接解析成 u32。这意味着 `OFFSET(4294967295)` 是合法输入，会让 stream 推进四十多亿次——这是一条潜在的资源消耗路径，源码没有对它做限制。

### `list_words` 与 `suggest_words` 的流处理差异

同样是从 FST 词图里取词，`list_words` 与 `suggest_words`（`c02-fst-prefix-typo-lookup` 页讲过）走的是两条不同的流适配路径。`list_words` 用 `stream.into_strs()`，把 stream 里每个词转成 `Result<String, _>`，遇到非法 UTF-8 就整体返回 `Err`。`suggest_words` 则用 `FstStreamIterator` 这个 `#[repr(transparent)]` 包装，在 `next()` 里对每个词做 `str::from_utf8(bytes)`，成功返回 `Some(String)`，失败返回 `None`——也就是**丢弃坏词、继续遍历**。

这个差异不是随意的：suggest 是搜索路径的一部分，一条坏词不该让整个建议请求失败；LIST 是调试工具，宁可报错也不想列出不完整的词表。两条路径共享同一张 FST 图，却对「坏数据」采取相反策略——这是理解 Sonic 错误处理哲学的一个好切口：搜索侧宽容、运维侧严格。

### 计数路径的数据一致性前提

三条 COUNT 路径能给出有意义的结果，依赖一个未在代码里强制的前提：FST 与 KV 的大致同步。`countc` 数的是 FST 目录里的桶文件，刚 PUSH 的桶若还没 consolidate 就没有 `.fst` 文件；`legacy_countb` 读 FST 图的 cardinality，pending 里的新词不在其中；`countb` 读 KV 元数据，`get_object_count` 的 fallback 又依赖 `IIDIncr` 与 `ObjectCount` 两个数字吻合。换句话说，COUNT 读的是「已落盘且一致的那部分状态」，而不是「内存中正在变化的最新状态」。运维拿 COUNT 做核对时，若刚好有写入在途，两个数据源的数字短暂不一致是预期的——这也是为什么 `counto` 与 `legacy_countb` 会拿读锁而 `countb`、`countc` 不拿：前者遍历的数据更容易受写影响。

## 怎么实现的

### 第一步：命令模式决定可用动词

`LIST` 挂在搜索模式的命令表里，`COUNT` 挂在 ingest 模式。客户端必须先 `START search` 或 `START ingest` 绑定模式，才能发对应命令。这让「 browse 词表」与「统计核对」分属两条连接语义，也解释了为什么 `dispatch_list` 的 ctx 是 `ChannelMessageModeSearch` 而 `dispatch_count` 的是 `ChannelMessageModeIngest`。

### 第二步：LIST 的元参数解析与策略拒绝

`handle_list_meta` 把 `LIMIT` / `OFFSET` 之外的键判成 `make_error_invalid_meta_key`，把解析失败的值判成 `make_error_invalid_meta_value`。解析循环结束后，`last_meta_err` 若非空就返回该错误；否则检查 LIMIT 边界，越界返回 `PolicyReject`。注意「解析失败」与「策略拒绝」是两类不同错误——前者是格式问题，后者是配置策略问题，响应头不同。

### 第三步：LIST 的读锁与 acquire

`Executor::list` 拿 FST 读锁再 acquire。读锁的目的是防止 LIST 期间 FST 图被 consolidate 或 erase 整图替换——stream 持有的是 `&fst::Set` 的借用，若图被换掉，stream 会读到失效引用。acquire miss 时返回 `Err(())`，命令层转成错误响应；只有图存在才执行 `list_words`。

### 第四步：stream 推进与 UTF-8 转换

`list_words` 的 `skip(offset).take(limit)` 是惰性推进：每次 `next()` 从 FST 的有序结构里取下一个词。FST 的底层是有限状态转换器，stream 推进不是数组下标跳转，而是沿转移边走——所以跳 N 个词的成本与词本身长度和 FST 结构相关，不是严格 O(N) 的常数跳转。`into_strs()` 在遇到非法 UTF-8 词时返回 `Err`，整个 LIST 失败；这与搜索路径里 `FstStreamIterator` 用 `from_utf8` 丢弃坏词的策略不同——LIST 选择「要么全对要么失败」。

### 第五步：COUNT 按参数个数分流

`dispatch_count` 的 `match (parts.next(), parts.next(), parts.next(), parts.next())` 用四个 `Option` 模式匹配参数个数：三个 Some + 一个 None 是对象级；两个 Some 是桶级（旧语义）；一个 Some 是 collection 级。每个分支用 `StoreItemBuilder::from_depth_N` 构造借用的标识，再 `commit_result_operation` 包住 executor 调用。`COUNTO` / `COUNTB` / `COUNTC` 三个短命令绕过这个分流，直接锁死一个子路径。

### 第六步：counto 的两跳解析

`counto` 先 `get_oid_to_iid(oid)` 把外部对象 id 换成内部 IID，再 `get_iid_to_terms(iid)` 取词表。这两跳对应 KV 里的两类键（`OID_TO_IID` 与 `IID_TO_TERMS`），后者是用 merge operator 前插维护的去重列表。拿到的 `terms` 是 `Vec<StoreTermHash>`，`len()` 就是这个对象在当前索引里拥有的词条数。OID 不存在时两跳任一返回 None，最终变成 0。

### 第七步：countb 的常数读与兼容修复

`countb` 只调 `get_object_count()`，一次 KV get 加一次 i32 解码。但这次 get 背后挂着完整的兼容逻辑：先算 fallback（读 `IIDIncr` 再加一），再判断读到的 count 是否脏，脏则写回修正值并返回 fallback。健康路径是 O(1) 读取；脏数据路径多一次 put。`IIDIncr` 本身用 `i32_counter` merge operator 累加，所以并发写同一桶不会产生读-改-写丢失。

### 第八步：countc 的文件系统计数

`countc` 不打开 store，调 `FstStorePool::count_collection_buckets(collection)` 读目录。源码注释把它称作「count buckets in collection (from FST filesystem)」。它的语义是「这个 collection 下有多少个桶有 FST 图文件」，而不是「有多少个对象」。一个桶刚 PUSH 但还没 consolidate 时还没有 `.fst` 文件，`countc` 不会把它算进去。

## 一次操作里数据怎么变

假想一个桶里有词 `apple`、`banana`、`cherry`（字典序正好如此），对象数元数据是 3。

1. **`LIST c b LIMIT(2) OFFSET(1)`**：命令层解析出 limit=2、offset=1，检查 limit 在 `1..=list_limit_maximum` 内。`Executor::list` 拿 FST 读锁、acquire 图、`list_words(2, 1)`。`as_stream()` 给出有序流，`skip(1)` 丢掉 `apple`，`take(2)` 取 `banana`、`cherry`，转成 `Vec<String>` 后 `join(" ")` 成 `"banana cherry"` 返回。KV 完全没被碰。
2. **`COUNTB c b`**：ingest 模式，两个参数中的短命令形式直接调 `countb`。acquire KV store（不建库），`access_read_only(bucket).get_object_count()`。构造键 `idx=0, bucket=hash("b"), route=1`，`database.get` 拿到 4 字节 `[3,0,0,0]`，解成 i32=3。fallback 计算读 `IIDIncr=2`，`2+1=3`，count 没有超出，直接返回 3。
3. **`COUNT c b`（旧语义）**：两个参数的 COUNT 走 `legacy_countb`，持 FST 读锁、acquire 图、`count_words()` 读 `cardinality()`，返回 3——在这个例子里恰好和对象数相同，纯属巧合。若桶里同一个词出现在两个对象里，词数是 1 而对象数是 2，两个命令就会给出不同的数字。
4. **`COUNT c b <object>`**：`counto` 拿 KV 读锁 + store 读锁，两跳解析出 IID，取 `IID_TO_TERMS` 列表，返回该对象的词数。若该对象 id 不存在，返回 0。
5. **`COUNT c`**：`countc` 数 FST 目录下 `c/` 里的桶文件数，返回 1（只有 b 一个桶有图）。

这五条路径里，只有第 1、3、5 条碰 FST，第 2、4 条碰 KV。把它们当成「一类命令」是数据核对出错的根源——一个桶的对象数与词数可以差很多，而这两个数字恰好来自不同的命令形态。

再看一次带脏元数据的 COUNTB，看兼容修复怎么改变返回值。假设 `ObjectCount` 键里存着 `[-5, 0, 0, 0]`（v1.10.0 遗留的有符号/无符号混淆），而 `IIDIncr` 读出来是 2：

1. `countb` acquire KV store，`get_object_count()` 构造键 `META_TO_VALUE(ObjectCount)`，拿到 4 字节值。
2. 小端解出 `count = -5`，同时算 fallback：读 `IIDIncr = 2`，`saturating_add(1)` 得 3。
3. 判定 `count < 0` 成立，进入修复分支：`database.put(&store_key, i32::try_from(3).to_le_bytes())`，即把 `[3,0,0,0]` 写回。
4. 返回 3。下一次再读就是健康的 count=3，不再走修复。

注意这一步发生在一次「只读」COUNT 命令里。运维若对同一桶反复 COUNTB，第一次会触发一次 put，之后不会。这个自愈行为不写在 PROTOCOL 里，只读源码才能发现——这也是把 `get_object_count` 单独讲一节的原因。

最后看分页的流推进细节。`list_words(2, 1)` 里 `skip(1).take(2)` 的 `skip` 不是「把指针移到偏移 1」那种 O(1) 操作：`fst::set::Stream` 的 `next()` 每次沿 FST 转移边走一步，`skip(1)` 实际调用一次 `next()` 丢掉 `apple`，`take(2)` 再调两次拿到 `banana`、`cherry`。如果 offset 是十万，就调用十万次 `next()`——每次至少是一次状态转移。惰性迭代器让内存占用保持常数，但深翻页的时间成本是真实存在的。这也是为什么命令层给 LIMIT 设上限却不给 OFFSET 设：设计者显然认为「一次取多少」比「跳多远」更容易被滥用。

## 关键取舍

**惰性分页 vs 预收集。** `skip(offset).take(limit)` 不预收集整个词表，内存友好；代价是深 OFFSET 的线性推进成本。若改成「按词前缀定位」的游标分页，翻页会快但会改变 API 语义（OFFSET 是数字偏移而非词锚点）。

**严格 UTF-8 vs 过滤坏词。** LIST 用 `into_strs()` 遇到坏词整体失败，搜索路径用 `from_utf8` 丢弃坏词。前者保证「列出的都是合法词」，后者保证「一个坏词不拖垮整个查询」。两种策略各有适用场景，源码没有统一。

**新旧 COUNT 并存 vs 单一语义。** `COUNT` 两参数保留旧词数语义，新增 `COUNTB` 承载对象数语义。好处是不破坏既有客户端，代价是同名命令在不同形态下含义不同——这是兼容性债的典型形态。

**兼容修复内联在读取路径 vs 迁移脚本。** `get_object_count` 把脏数据修复写在读逻辑里，遇到就顺手改正。好处是无需停机迁移、自愈；代价是读路径带写副作用，且修复判断依赖 `IIDIncr` 与 `ObjectCount` 的一致性假设。

## 边界与常见误解

**误解一：以为 LIST 也会读 KV posting。** 不会。`Executor::list` 只 acquire FST 图，`list_words` 遍历的是 `fst::Set` 的词，与 RocksDB 里词到 IID 的映射无关。一个词在 FST 里但 KV 里没有 posting（FST 超前于 KV）时，LIST 照样列出它。

**误解二：以为 `COUNT <coll> <bucket>` 与 `COUNTB <coll> <bucket>` 返回同一个数。** 不是。前者走 `legacy_countb` 数 FST 词数，后者走 `countb` 读 KV 对象数。一个词出现在多个对象里时，两数不同。

**误解三：以为 `get_object_count` 是一次纯读。** 它带兼容修复：count 为负或超过 `IIDIncr+1` 时会把正确值 put 回去。读路径有写副作用，且上限被 i32 钳在 `u32::MAX/2`。

**误解四：以为 OFFSET 有上限。** 命令层只检查 LIMIT 的上下界，OFFSET 解析成 u32 后没有额外限制。`OFFSET(4294967295)` 是合法输入，会让 stream 推进极多次。

**误解五：以为 countc 数的是对象数。** 它数的是 collection 目录下有多少个桶有 FST 图文件。刚 PUSH 还没 consolidate 的桶没有 `.fst` 文件，不会被计入。

**误解六：以为 LIST 的流分页是 O(1) 跳转。** `skip(offset)` 是逐次推进 stream，FST 的 stream 沿转移边走，深偏移的成本随 offset 增长。它不是数组下标访问。

**误解七：以为 `COUNT` 的三种形态挂在同一模式。** `dispatch_count` 在 ingest 模式，而 `dispatch_list` 在 search 模式。连错模式会收到「命令在该模式不可用」的响应，而不是参数错误。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/channel/command.rs` | `dispatch_list` | 搜索模式解析 LIMIT/OFFSET + 策略拒绝 |
| `server/src/channel/command.rs` | `handle_list_meta` | 元参数键值解析与错误分类 |
| `server/src/channel/command.rs` | `dispatch_count` / `dispatch_countb` / `dispatch_counto` / `dispatch_countc` | 三种计数形态的分派 |
| `core/src/executor/list.rs` | `list` | 持 FST 读锁、acquire、调 list_words |
| `core/src/executor/count.rs` | `counto` / `countb` / `countc` / `legacy_countb` | 三条计数路径 |
| `core/src/store/fst/mod.rs` | `list_words` / `as_stream` / `count_words` | stream 分页与词数读取 |
| `core/src/store/kv/keys.rs` | `KvStoreKey` / `StoreMetaKey` / `META_TO_VALUE` / `meta_to_value` | 9 字节元数据键构造 |
| `core/src/store/kv/mod.rs` | `get_meta_to_value` / `get_object_count` / `get_iid_incr` | 元数据读取与兼容修复 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/executor/list.rs`、`count.rs` 与 `server/src/channel/command.rs`，本页所有符号出处。
- [Sonic PROTOCOL.md](https://github.com/valeriansaliou/sonic/blob/master/PROTOCOL.md)：LIST、COUNT、COUNTB、COUNTO、COUNTC 的命令语法说明。
- [fst crate 文档：Stream](https://docs.rs/fst/latest/fst/set/struct.Stream.html)：有序流的推进语义与 `into_strs` 的 UTF-8 转换行为。
- [Sonic INNER_WORKINGS.md](https://github.com/valeriansaliou/sonic/blob/master/INNER_WORKINGS.md)：KV 元数据键与 FST 词表各自负责什么。

## 与主核 / AI 的关系

主核 `engine/db/` 把「统计」做成可查询的目录元数据与段头字段（`doc_count`、`total_len` 等写在段头，可校验）。对照这一页，五条启示：

1. **同名命令的不同形态若语义不同，就是兼容性债。** `COUNT` 两参数数与 `COUNTB` 对象数并存，客户端必须知道自己调的形态。给 agent 设计接口时，语义不同的操作应给不同名字，而不是靠参数个数区分。
2. **只读路径也可能有写副作用。** `get_object_count` 顺手修复脏计数，这类「读时修复」要显式记录，否则排障时会误以为 COUNT 不该改数据。
3. **惰性分页的边界要显式限制。** LIMIT 有上下界而 OFFSET 没有，深偏移是一条资源消耗路径。给 agent 写分页接口时，两个参数都应有策略上限。
4. **多数据源的命令要在文档里标清路径。** LIST 只碰 FST、COUNT 各形态碰不同存储，混用会把词数当对象数。让每条只读命令的数据源可追溯，核对工具才可信。
5. **兼容修复内联 vs 迁移脚本各有权衡。** 内联自愈无需停机，但让读路径承担写责任；迁移脚本干净但要运维配合。选择哪种取决于脏数据的出现频率与服务可用性要求。
