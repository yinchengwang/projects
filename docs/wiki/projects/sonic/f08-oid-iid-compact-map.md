---
project: sonic
feature: oid-iid-compact-map
title: OID 到 IID 的 32 位压缩映射：长主键如何只占四个字节
page_type: feature
schema_version: 2
refs:
  - path: core/src/store/types.rs
    symbols: [StoreObjectIid, StoreObjectOid, StoreTermHash, StoreItemPart, STORE_ITEM_PART_LEN_MIN, STORE_ITEM_PART_LEN_MAX, into_compact, from_depth_3]
  - path: core/src/util/hash.rs
    symbols: [NoopU32HasherBuilder, NoopU32Hasher, write_u32, finish]
  - path: core/src/store/kv/keys.rs
    symbols: [KvStoreKey, OID_TO_IID, IID_TO_OID, TERM_TO_IIDS, oid_to_iid, iid_to_oid, term_to_iids]
  - path: core/src/store/kv/mod.rs
    symbols: [get_new_iid, get_oid_to_iid, get_iid_to_oid, set_oid_to_iid, set_iid_to_oid, iid_incr_per_bucket]
  - path: core/src/executor/push.rs
    symbols: [push, assign_new_iid, last_assumed_new_oid, UniqueBy]
  - path: core/src/util/mod.rs
    symbols: [impl_transparent_wrapper_utils]
  - path: core/src/store/kv/util.rs
    symbols: [into_bytes, u32_max, encode_u32]
---

# OID 到 IID 的 32 位压缩映射：长主键如何只占四个字节

## 先讲个场景

你的业务里，用户 id 是一串 40 字节的 UUID，文档 id 是 `conversation:6501e83a` 这种前缀加十六进制的长字符串。按常理，把这些 id 原样塞进搜索索引的倒排表，每条 posting 都要背着一串 ASCII 走，索引体积会随主键长度线性膨胀。Sonic 的卖点恰恰是「只存 id 的轻量索引」，而它兑现这个承诺的手段就是**把用户给的长主键压成一个 `u32`**。

但第一眼读源码会有一个错觉：`StoreObjectOid` 明明还是借了一个字符串（`StoreItemPart<'a>` 里包着 `&'a str`），并没有变成整数。有人说「Sonic 内部只存 32 位整数」，这句话只对了一半：**参与键比较与倒排 posting 的 id 确实是 32 位；原始 OID 字符串仍以值（value）的形式躺在反向映射里**，否则 `get_iid_to_oid` 没法把结果翻译回调用方认得的名字。真正被压缩的是键空间，不是全部字节。

于是有三个问题需要回答。第一，一个最长 128 字节的 ASCII 主键，凭什么能压进 4 字节而不撑爆磁盘？第二，既然是哈希压缩，两个不同 OID 撞到同一个 `u32` 时会发生什么——代码里有没有检测？第三，`StoreTermHash` 也是 `u32`，`StoreObjectIid` 也是 `u32`，两者都做哈希，为什么一个可以跳过二次哈希、一个必须老老实实走 `HashMap` 的随机哈希？这一页沿着 `types.rs` 的包装类型、`util/hash.rs` 的空哈希器、`kv/keys.rs` 的九字节键和 `executor/push.rs` 的写入路径，把这三层 Compression 讲透。

## 一句话职责

`StoreObjectIid` 与 `StoreTermHash` 都是 `#[repr(transparent)]` 包住的 `u32`，长 OID 经 `StoreItemPart::into_compact` 的 xxHash32 压成 `u32` 后只出现在 9 字节 KV 键的 route 段；Oid↔Iid 双向映射由 `set_oid_to_iid` / `set_iid_to_oid` 各写一条记录，IID 自增走 `iid_incr_per_bucket` 缓存加 `u32_max` 合并器，已哈希过的 `u32` 再用 `NoopU32HasherBuilder` 直接当哈希值以避免二次 hash。

## 机制是什么

### 三个包装类型，只有两个真正 `#[repr(transparent)]`

`core/src/store/types.rs` 开头定义了三个新类型：`StoreObjectIid(u32)`、`StoreObjectOid<'a>(StoreItemPart<'a>)`、`StoreTermHash(u32)`。前两者与第三方之间一律不裸奔 `u32`，而是靠 `impl_u32_wrapper_utils!` 宏生成 `From<u32>`、`From<$t> for u32` 与 `From<&$t> for u32` 的双向转换，再由 `impl_transparent_wrapper_utils!` 生成 `Deref`、`FromStr`、`Debug`。这个命名容易误导：`impl_transparent_wrapper_utils!` 只是个宏名，**它生成的是 `Deref` 与 trait 转发，不是 `#[repr(transparent)]` 布局属性**。真正标了 `#[repr(transparent)]` 的只有 `StoreObjectIid` 和 `StoreTermHash`；`StoreObjectOid` 没有这个属性，它内部是 `StoreItemPart<'a>`，而后者包的是 `&str` 胖指针。所以「三个透明包装类型」这个说法在类型安全层面成立（都能 `Deref` 到底层），在内存布局层面只对两个整数成立。写图与写作时要分清这两层。

<figure class="wiki-viz" data-viz="sonic-oid-iid-wrappers" data-kind="struct-layout" data-title="三个包装类型：两个 repr(transparent) 的 u32，与一个借字符串的 Oid"></figure>

### 为什么长 OID 只占键里的 4 字节

`StoreItemPart::from_str` 要求字符串长度落在 `STORE_ITEM_PART_LEN_MIN`（1）到 `STORE_ITEM_PART_LEN_MAX`（128）之间、且 `is_ascii()`。超长或非 ASCII 的 collection/bucket/object 在 `StoreItemBuilder::from_depth_3` 里分别得到 `InvalidCollection`、`InvalidBucket`、`InvalidObject`。过了校验的 OID 在写键时被调用 `into_compact()`：内部 `XxHash32::with_seed(0)`，`hasher.write(self.0.as_bytes())`，`finish() as u32`。也就是说，**无论原始 OID 是 1 字节还是 128 字节，进入 `KvStoreKey` 的都只有 4 字节**。九字节键 `[idx<1B> | bucket<4B> | route<4B>]` 里，`oid_to_iid` 这个路由把 route 填成 OID 的 compact 值，`iid_to_oid` 把 route 填成 IID 本身。

这里有个值得记住的不对称：`oid_to_iid` 的值才是 IID（4 字节），`iid_to_oid` 的值却是**原始 OID 字符串**（`batch.put(store_key, oid.as_bytes())`）。所以磁盘上并非「全是无符号整数」——反向映射保留了原文，让查询结果能翻译回外部 id。压缩的是**键与倒排 posting 的载荷**，不是整库所有字节。

### 词哈希也走同一条 xxHash32 路，但有测试常量钉死

`StoreTermHash::from(&str)` 用同一个 `XxHash32::with_seed(0)`，把词的字节写进去再 `finish() as u32`。源码里的单测给了四个硬编码向量：`hash:1` → 3637660813，`hash:2` → 3577985381，`hash:3` → 0724158430，`hash:4` → 0618576593。注意后两个在 Rust 源码里写成前导零的十进制字面量，值本身仍是 u32。这些数字把哈希算法与 seed 钉成了事实标准：**改 seed 或换算法，全部已有 KV 键都会失效**，和 `keys.rs` 里那句 `Don't update values here` 是同一类格式约束。

<figure class="wiki-viz" data-viz="sonic-oid-iid-hashpath" data-kind="flow-chart" data-title="StoreTermHash::from 与 StoreItemPart::into_compact：词与 OID 如何各自变成 u32"></figure>

### IID 不是哈希来的，是自增来的

这是最容易搞混的一点：OID 压成 `u32` 靠哈希，IID 本身却是**计数器**。`KvStore::get_new_iid` 先从 `iid_incr_per_bucket` 缓存里找当前值，命中就 `saturating_add(1)`；没命中就从磁盘读 `META_TO_VALUE` 里的 `IIDIncr`，再 `saturating_add(1)`，第一个 id 从 0 开始。新值先写进缓存，再通过 `batch.merge(meta_key, iid.into_bytes())` 落到写批。合并器 `u32_max` 只保留最大 u32，所以乱序写入的增量也不会把计数器拉回去。注释明确记着这条缓存带来约 `~23%` 的吞吐提升——在 memtable 很大的场景，随机读比计算哈希慢得多。

IID 用递增而非哈希，换来两个性质：id 单调递增便于按桶分配，且不会像哈希那样在插入新对象时碰撞到已有 IID。代价是并发写入同一桶需要同步：`get_new_iid` 拿的是 `iid_incr_per_bucket.write()` 写锁，算完立刻 `drop(write_guard)` 再写批，把临界区压到最短。

### 哈希碰撞被当成「可接受」

OID→IID 是哈希映射，两个不同的长 OID 可能压到同一个 `u32`。代码里**没有碰撞检测**：`set_oid_to_iid` 直接 `put`，后写者覆盖先写者的 IID；`last_assumed_new_oid` 只缓存最近一次 OID→IID，用于同一大文档分片重复推送时复用 IID，也只比较 OID 字符串是否与上次相同，不做哈希反查。哈希空间是 `2^32`，在桶内对象数量远小于这个值时碰撞概率很低——这是 Sonic 用正确性强换紧凑度的明确取舍，类似布隆过滤器的思路，但这里连「可能误判」的提示都没有。

### 空哈希器为什么安全

`core/src/util/hash.rs` 的 `NoopU32HasherBuilder` 实现 `BuildHasher`，产出的 `NoopU32Hasher` 在 `write_u32` 里断言 `res == 0` 后直接把整数存进 `res`，`finish()` 把它转 u64 返回；`write(&[u8])` 直接 `unreachable!()`。它只接受「调用方已经哈希成 u32 的值」。用它的前提正好由 `StoreTermHash` 满足：词已经过 xxHash32 均匀分布，再混一次是纯浪费。`push` 里那句 `UniqueBy::new_with_hasher(input.tokens(), Token::hash, NoopU32HasherBuilder)` 就是把去重集合建在这个前提上——已哈希的词元直接进 `HashSet`，省掉一次 hash 调用。

## 数据结构长什么样

### `StoreObjectIid`：u32 的严格新类型

```rust
#[derive(Clone, Copy, PartialEq, Eq, Hash)]
#[repr(transparent)]
pub struct StoreObjectIid(u32);
```

字段是私有的，构造只能走 `From<u32>`；`into_inner()` 标了 `pub(super)`，注释解释这么做是为了「更容易找到调用点、强制通过 `From` 构造」。额外只有一个 `saturating_add(self, rhs: u32)`，在计数器到达 `u32::MAX` 时保持在最大值而不是回绕。`impl_u32_wrapper_utils!` 还生成了 `Deref`，所以它可以当 u32 用，但类型系统仍阻止把随便一个 u32 当成 IID 传进来。

### `StoreTermHash`：带「别再哈希」注释的 u32

```rust
/// Remember to use [`crate::util::hash::NoopU32HasherBuilder`], as
/// `StoreTermHash` values are already hashed (by xxHash)!
#[derive(Clone, Copy, PartialEq, Eq, Hash)]
#[repr(transparent)]
pub struct StoreTermHash(u32);
```

结构体上方的 doc 注释直接把「已哈希、勿再哈希」写给调用方看。`From<&str>` 是唯一入口，内部临时创建一个 `XxHash32::with_seed(0)` 并写入 UTF-8 字节。`Hash` derive 在这里其实只用于「被 Noop 哈希器消化」这条路径——`write_u32` 走的就是派生 `Hash` 对 u32 的写入；如果有人把 `StoreTermHash` 塞进默认 `RandomState` 的 HashSet，它会被再哈希一次，功能正确但白做一遍功。

### `StoreObjectOid`：借来的字符串包装

```rust
#[derive(Clone, Copy, PartialEq, Eq)]
pub struct StoreObjectOid<'a>(pub(super) StoreItemPart<'a>);
```

没有 `#[repr(transparent)]`，靠三个 `impl_transparent_wrapper_utils!` 分别转发 `base`（`Deref` + `FromStr`）、`Debug`、`Display`。`From<T>` 是泛型的，只要 `StoreItemPart<'a>: From<T>` 就能构造，测试里靠 `impl From<&'static str> for StoreItemPart<'static>` 让单测方便写字面量。生命周期 `'a` 全程 Borrow：OID 不拥有字符串，只在写批时被拷进 RocksDB 的值（`oid.as_bytes()`）或在 `last_assumed_new_oid` 里被 `to_string()` 留一份。

### `StoreItemPart`：128 字节 ASCII 的上限

`STORE_ITEM_PART_LEN_MIN = 1`、`STORE_ITEM_PART_LEN_MAX = 128` 两个常量都在 `types.rs`；`from_str` 用 `(MIN..=MAX).contains(&len) && part.is_ascii()` 一句做完校验。`into_compact()` 复用同一个 `XxHash32::with_seed(0)`，把 bucket 名也压成 u32——这正是 `keys.rs` 里 bucket 段只有 4 字节的原因。collection、bucket、object 三层共用同一种包装，校验规则完全一样，区别只在失败时返回的错误枚举。

### `NoopU32Hasher`：只接受 u32 的假哈希器

| 方法 | 行为 | 含义 |
|---|---|---|
| `build_hasher` | 返回 `NoopU32Hasher { res: 0 }` | 每次新建一个空状态 |
| `write_u32(i)` | `assert_eq!(self.res, 0)` 后 `self.res = i` | 只接受恰好一次 u32 写入 |
| `write(bytes)` | `unreachable!()` | 原始字节进来就是用法错误 |
| `finish()` | `self.res as u64` | 直接把 u32 当哈希值 |

这个实现依赖标准库 `Hash` trait 对 u32 恰好调用 `write_u32` 的细节。它刻意不做任何混合，所以哈希值就是输入值本身——均匀的 xxHash 输入产生均匀的桶分布，这正是它能省掉二次哈希的理由。一旦有人把 `&str` 塞进这个哈希器，断言之前的 `write` 会让程序 panic，而不是静默降低性能。

### 9 字节键的三个段与两个哈希层级

`KvStoreKey::make(idx, bucket, route)` 把 `bucket.into_compact().to_le_bytes()` 与 `route.to_le_bytes()` 拼成 `[idx, b0..b3, r0..r3]`。对 `oid_to_iid`，route 是 OID 哈希；对 `term_to_iids`，route 是词哈希；对 `iid_to_oid` / `iid_to_terms`，route 是自增 IID。于是同一个桶里，一个 40 字节 UUID 与一个 3 字节短 id 生成的键完全等长，倒排 posting 里每条也只占 4 字节 IID。**磁盘占用与 OID 长度无关**，这句话的准确含义是「键与 posting 无关，反向映射的值仍与 OID 长度成正比」。把三层关系放在一起看就更清楚：collection 名经 `into_compact` 压成 4 字节 bucket，object 名经同一个函数压成 4 字节 route，词经 `StoreTermHash::from` 压成 4 字节 route；三种来源的输入长度从 1 到 128 字节不等，进入键之后一律等长。这套布局是定长 9 字节键能同时承载五种关系的根本原因——如果任何一段保留变长字符串，前缀扫描与整桶区间删除都会立刻失去「按字节比较」的简洁性，RocksDB 也就无法只靠 `into_prefix` 的前 5 字节完成一趟范围删除。

## 怎么实现的

### 第一步：从字符串到合法 OID

`push` 的签名接收 `oid: StoreObjectOid`，它本身不做长度校验；校验发生在更早的 `StoreItemBuilder::from_depth_3`，那里对 collection、bucket、object 各调一次 `StoreItemPart::from_str`，任何一段超长或非 ASCII 就返回对应的 `StoreItemError`。`push` 拿到的是已经借到字符串的包装类型，所以整个写入路径里不再重复检查——**校验点只有一处，后面只管信任**。这也是为什么 `push` 里可以对 OID 直接 `.to_string()`：生命周期 `'a` 保证了引用在调用期间有效。

### 第二步：解析已有映射，或分配新 IID

`push` 先判 `assume_new`。为 `true` 时走 fast path：拿读锁读 `last_assumed_new_oid`，若缓存的 OID 与当前相等就直接复用同一个 IID 并把 `is_new` 置 false；否则调闭包 `assign_new_iid()`，成功后把 `(oid.to_string(), iid)` 写回这个 `RwLock<Option<...>>`。为 `false` 时先 `get_oid_to_iid(oid)`：命中就复用并置 `is_new = false`，`Ok(None)` 与 `Err(_)` 都退化到 `assign_new_iid()`——**读取失败不阻断写入，而是当作新对象处理**，这是可用性优先的选择，但也为碰撞/覆盖留下了口子。

### 第三步：`assign_new_iid` 写双向映射

闭包体只有三行核心操作：`kv_action.get_new_iid(&mut batch)` 拿新 id，然后 `set_oid_to_iid(&mut batch, oid, iid)` 写正向、`set_iid_to_oid(&mut batch, iid, oid)` 写反向。`set_oid_to_iid` 用 `KvStoreKey::oid_to_iid` 生成键、`iid.into_bytes()` 生成 4 字节小端值、`batch.put`；`set_iid_to_oid` 用 `iid_to_oid` 生成键、`oid.as_bytes()` 作为值。两条都进同一个 `WriteBatch`，最后由 `executor_ensure_op!(kv_action.write(batch))` 一次性提交。注意 `WriteBatch` 只是攒着，**在提交前任何读取都看不到新映射**，这给并发同 OID 推送留了一个窗口。

### 第四步：计数器怎么安全自增

`KvStoreActionReadWrite::get_new_iid` 先 `add_object_count(batch, 1)`——这里用 `i32_counter` 合并器，因为对象数可增可减。随后进 `KvStore::get_new_iid`：`iid_incr_per_bucket` 是 `RwLock<HashMap<u32, StoreObjectIid, NoopU32HasherBuilder>>`，键是 `bucket.into_compact()` 的 u32，因为 bucket 已经哈希过，这里同样省掉二次哈希。命中时 `saturating_add(1)`；未命中时 `get_iid_incr` 先查缓存（在写锁里读同一个 map）， miss 才 `fetch_iid_incr` 走磁盘 `database.get`，再按 `Some` / `None` 决定从旧值加一还是从 0 开始。首次从磁盘读到 `IIDIncr` 时还顺手回填 `ObjectCount`——一段标着 `COMPAT` 与 `TODO(major)` 的迁移代码。

### 第五步：为什么用 `merge` 而不是 `put`

IIDIncr 的写入是 `batch.merge(store_key, iid.into_bytes())`，不是 `put`。原因写在 `u32_max` 的注释里：无法保证增量值按序落盘，合并函数必须取最大值而不是最后写的值。`u32_max` 对 `existing_val` 与每个 operand 都按 4 字节解码，取最大后再 `encode_u32` 写回。`ObjectCount` 走 `i32_counter` 而不是 u32——注释详细论证了用 u32 累加器配 i32 operand 会在多轮合并后算错。这两个合并器加 `prepend_u32_list`，构成 KV 层三个合法合并路径；`default_merge_operator` 对未知 idx 直接 `unreachable!()`，So 九字节键的首字节一旦写错，合并时会 panic 而非静默出错。

### 第六步：词元去重复用同一个空哈希器

`push` 里那句 `UniqueBy::new_with_hasher(input.tokens(), Token::hash, NoopU32HasherBuilder)` 把预处理后的词元流包成一个去重迭代器。`Token::hash` 是 `StoreTermHash`，`UniqueBy::next` 对每项调用 `seen.insert((self.map)(&next))`，插入成功才吐出该 token。`seen` 的构造用 `HashSet::with_capacity_and_hasher(inner.size_hint().0, hasher)`，所以这个哈希器直接作用于已经 xxHash 过的 u32。`size_hint` 把下界压成 `min / 2`，注释称之为「sweet spot」——预分配一半、保证最多一次扩容。对调用方而言，效果是同一段文本里重复的词的只索引一次。

### 第七步：把词写进 FST，把 posting 写进 KV

去重循环里，每个 token 先 `as_normalized()` 拿归一化词、`hash()` 拿 u32；`fst_store.push_word(&term, &self.app_conf.store.fst)` 把词放进 FST 词表（返回 false 表示超限，仅记日志）；随后 `kv_action.add_term_to_iids(&mut batch, term_hash, std::iter::once(iid))` 把这个 IID 前插进词的 posting 列表，合并器 `prepend_u32_list` 会去掉重复。循环结束后按 `assume_new && is_new` 决定 `set_iid_to_terms` 还是 `add_iid_to_terms`，把整批词哈希列表写到 IID 的反向词条键。至此，正向（OID→IID）、反向（IID→OID）、词→IID、IID→词四条关系在一个写批里全部落地。

### 第八步：查询侧怎么翻译回外部 id

查询路径 `get_iid_to_oid(iid)` 用 `KvStoreKey::iid_to_oid` 生成键，`database.get` 拿到值后 `str::from_utf8(&value).ok().map(str::to_string)`。这里没有任何长度或 ASCII 校验——写的时候 OID 已经过 `StoreItemPart` 校验，读的时候直接当 UTF-8 解。`get_oid_to_iid` 则反过来，`decode_u32_mapped(&value)` 把 4 字节解成 `StoreObjectIid`。两个方向都不检查「对方映射是否存在」：**正向被覆盖时反向还留着旧串，正向缺失时反向可能指向一个永远查不到的 IID**，这种半边状态没有被自动修复。

### 第九步：碰撞与溢出的真实边界

`u32` 的上限是 4294967295，桶内对象超过这个数时 `saturating_add` 会一直返回 `u32::MAX`，所有后续新对象共用同一个 IID——这是无声的正确性损失，代码里没有报错路径。OID 哈希碰撞则表现为后写覆盖先写：两个长 OID 压到同一个 route，后者的 IID 覆盖前者的正向映射，而反向映射里两个 IID 都指向各自的原文。Sonic 没有为这两个边界准备检测或告警，它把「桶内对象数远小于 2^32、哈希碰撞足够稀有」当成了隐含前提。

## 一次操作里数据怎么变

拿一次 `PUSH` 讲：collection `c:test`、bucket `b:test`、OID 为 `conversation:6501e83a`（22 字节 ASCII），文本归一化后得到词 `hello` 重复两次，`assume_new = true` 且 `last_assumed_new_oid` 为空。

| 步 | 动作 | OID 相关字节 | IID / 键 |
|---|---|---|---|
| 0 | `from_depth_3` 校验 | 22 字节 ASCII，合法 | — |
| 1 | `into_compact()` | 22 字节 → 4 字节 `u32` | route 段定为哈希值 |
| 2 | `get_new_iid` | — | 缓存 miss → 磁盘 miss → IID=0 |
| 3 | `set_oid_to_iid` | 值里不出现 OID | 键 `[2|bucket|u32(oid)]` → 值 4 字节 IID |
| 4 | `set_iid_to_oid` | 22 字节原文写入值 | 键 `[3|bucket|0]` → 值原文 |
| 5 | 去重词元 | `hello` ×2 → 一份 | `StoreTermHash("hello")` |
| 6 | `add_term_to_iids` | — | 键 `[1|bucket|term_hash]` → posting 追加 IID 0 |
| 7 | `set_iid_to_terms` | — | 键 `[4|bucket|0]` → 词哈希列表 |
| 8 | `kv_action.write` | 原文落盘一次 | 四条关系一次性可见 |

最值得盯的是第 1 步与第 4 步的反差：**OID 在键里只留 4 字节，却作为值原样落盘一次**。所以「长文本索引不会把磁盘撑大」这句话的适用对象是 posting 与键：一万条 posting 每条省下 18 字节（22−4），而反向映射里那 22 字节只付一次。第二个细节在第 2 步：IID=0 是合法首值，`u32_max` 合并器在 `existing_val` 为空、operands 为空时返回 `None`，但只要写批里带了 0 这个 operand，最终值就是 0。第 5 步的去重也值得单独看：`hello` 在原文里出现两次，但 `UniqueBy` 的 `seen` 集合只让第一份通过，第二份在 `next` 里被 `seen.insert` 拒绝，于是 posting 只会前插一次 IID，合并器不必再靠 `prepend_u32_list` 去掉同一 OID 的重复条目——去重在两条路径上各自做了一遍。

再往细看第 3、4 步的键字节：`oid_to_iid` 的首字节是常量 2，中间 4 字节是 bucket 的 compact 值，末 4 字节是 OID 的 compact 值，值是小端 IID；`iid_to_oid` 的首字节是 3，末 4 字节直接是 IID，值才是 OID 原文。两条键共享中间 4 字节 bucket，所以 `into_prefix()` 取前 5 字节就能精确圈定一个桶内的全部关系。到了第 8 步，`kv_action.write(batch)` 一次性提交：在此之前，无论写批里攒了多少 `put` 与 `merge`，对读线程都不可见；一旦提交，正向、反向、词到 IID、IID 到词四条关系同时对外成立。若写入中途出错，`executor_ensure_op!` 会把错误转成上层可见的结果，但 RocksDB 写批的原子性保证这四条要么全落、要么全不落——这是 u32 压缩映射之外，这套设计真正的安全网。换句话说，u32 压缩本身并不提供任何正确性兜底（碰撞、溢出都无声），真正让写入可信的是外层那次批量提交；把这两件事分开看，才不会误以为「压成整数」等于「更安全」。

<figure class="wiki-viz" data-viz="sonic-oid-iid-bytes" data-kind="state-diff" data-title="22 字节 OID 与 4 字节 IID：键里压缩、值里保留的字节对照"></figure>

## 关键取舍

**哈希压缩 vs 碰撞安全。** 用 xxHash32 把任意合法 OID 压成 u32，键长恒定、posting 极窄，代价是碰撞时后写覆盖先写且没有任何提示。换成递增 IID 做主键、另存 OID 哈希索引，可以避免碰撞，但会多一层映射与一次读。Sonic 选择前者，把正确性寄托在低碰撞概率上。

**IID 递增 vs 哈希。** OID 与词用哈希，IID 用桶内计数器。这让 posting 里存的是紧凑且单调的 u32，同时避免了「新对象 id 撞老对象」；代价是同桶写入要抢 `iid_incr_per_bucket` 的写锁，且计数器本身要跨进程崩溃后仍正确（靠 `u32_max` 合并器的最大值语义）。

**类型新类型化 vs 直接 u32。** `StoreObjectIid` 与 `StoreTermHash` 都用私有字段加 `From` 构造，防止把词哈希当 IID 用。注释明确说 `into_inner()` 做成 `pub(super)` 是为了「容易找调用点」。代价是每次读写都要显式转换，但换来了编译期的语义区分。

**空哈希器 vs 标准哈希。** `NoopU32HasherBuilder` 省掉一次哈希计算，前提是输入已经均匀；`write()` 用 `unreachable!()` 把误用变成 panic 而不是性能退化。这是「用运行时硬失败换零成本」的典型，适合内部约定清楚的代码库，不适合当公共 API 暴露。

## 边界与常见误解

- **以为 StoreObjectOid 是 repr(transparent)。** 它只有宏生成的 `Deref` / `FromStr` 转发，没有 `#[repr(transparent)]`；真正标了这个属性的是 `StoreObjectIid` 与 `StoreTermHash`。前者的底层是借来的 `&str` 胖指针，不能当成单个 u32 看。
- **以为 OID 字符串完全不落盘。** 键与 posting 里确实只有 u32，但 `set_iid_to_oid` 把原始 OID 以 `oid.as_bytes()` 写进值；反向映射保留了原文，否则查询无法翻译回外部 id。
- **以为 IID 也是哈希算出来的。** 它是 `get_new_iid` 从 `IIDIncr` 自增得到的，缓存键才是 bucket 的哈希；`u32_max` 合并器只保证并发下取最大值，不生成 id。
- **以为 NoopU32Hasher 会把 u32 混合得更均匀。** 它原样返回输入，`finish()` 就是 `res as u64`；均匀性来自上游 xxHash32。把任意字节喂进去会触发 `write()` 的 `unreachable!()`。
- **以为词哈希与 OID 哈希用了不同 seed。** 两者都是 `XxHash32::with_seed(0)`，算法与种子完全一致，区别只在输入是词元归一化文本还是 OID 字符串。
- **以为超过 u32 上限会报错。** `saturating_add` 会一直停在 `u32::MAX`，后续对象共用同一 IID，没有告警；哈希碰撞同样没有检测，后写直接覆盖。
- **以为 `repr(transparent)` 是宏给的。** 它来自结构体上的属性，与 `impl_transparent_wrapper_utils!` 无关；后者只是生成 `Deref`、`FromStr`、`Debug` 的转发实现。把宏名当成布局保证，会误判 `StoreObjectOid` 的内存形态。
- **以为 `Deref` 让包装类型可以随便构造。** `StoreObjectIid` / `StoreTermHash` 的字段是私有的，只能经 `From` 进入；`into_inner()` 又是 `pub(super)`，刻意让内部使用点显式、外部无法伪造。这是类型安全与布局透明同时成立的关键。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/store/types.rs` | `StoreObjectIid` / `StoreObjectOid` / `StoreTermHash` | 三个包装类型；前两个 `#[repr(transparent)]` |
| `core/src/store/types.rs` | `StoreItemPart` / `into_compact` / `from_depth_3` | 1..=128 ASCII 校验与 xxHash32 压缩 |
| `core/src/util/hash.rs` | `NoopU32HasherBuilder` / `write_u32` | 已哈希 u32 的零成本哈希器 |
| `core/src/store/kv/keys.rs` | `oid_to_iid` / `iid_to_oid` / `term_to_iids` | 9 字节键的四种 route 生成 |
| `core/src/store/kv/mod.rs` | `get_new_iid` / `iid_incr_per_bucket` | 桶内自增缓存与写批 merge |
| `core/src/executor/push.rs` | `assign_new_iid` / `last_assumed_new_oid` | 双向映射写入与快路径复用 |
| `core/src/store/kv/util.rs` | `u32_max` / `encode_u32` | 计数器合并器与小端编码 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：本页所有符号的出处，`core/src/store/types.rs` 与 `core/src/util/hash.rs` 为主。
- [Sonic 内部实现说明 INNER_WORKINGS.md](https://github.com/valeriansaliou/sonic/blob/master/INNER_WORKINGS.md)：「只存 id 不存文档」的设计动机。
- [xxHash 官方文档](https://github.com/Cyan4973/xxHash)：`XxHash32::with_seed(0)` 对应的算法与种子语义。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文模态把文档 id 直接作为变长键的一部分，靠段内偏移定位；Sonic 把 id 压成 u32，省空间但放弃了全局唯一性与碰撞检测。对 agent 工程有三条启示：其一，**类型新类型化与 repr(transparent) 是两件事**——前者给编译期语义，后者给内存布局，不能混为一谈；其二，**零成本哈希器必须把误用变成硬失败**，`unreachable!()` 比静默降速好；其三，**压缩键空间等于引入隐式碰撞域**，必须在文档里写清「碰撞时会发生什么」，否则上层会把偶发覆盖当成神秘 bug。
