---
project: sonic
page_type: overview
display_name: Sonic
repo: https://github.com/valeriansaliou/sonic
license: MPL-2.0
language: Rust
stars: 21397
stars_as_of: 2026-11-29
refs:
  - path: server/src/channel/handle.rs
    symbols: [ChannelHandle, handle_stream, ensure_start]
  - path: core/src/store/kv/keys.rs
    symbols: [KvStoreKey, StoreMetaKey, into_prefix]
  - path: core/src/store/fst/mod.rs
    symbols: [FstStore, push_word, lookup_begins]
---
## 一句话职责

Sonic 是「只存 id 的轻量搜索索引」——用一条自定义 TCP 文本协议收命令，把词与对象的对应关系压成一个 9 字节二进制键塞进 RocksDB，再给每个桶配一张 FST 图专管前缀补全与拼写纠错，检索结果只回用户自己的对象 id 而不回文档。

## 机制是什么

盘点范围：仓内 **309 个文件、约 4.54 万行**文本（`.rs` 208 个文件、约 4.11 万行）。三个 crate 分担三层职责（`--src-prefix` 因此是 `core,server` 两个前缀，源码不在单一 `src/` 下）：

- **`core` 126 文件 3.13 万行**是检索内核。扣掉 `core/src/stopwords`（71 文件 2.23 万行的纯数据表）后，真正有逻辑的只有 `core/src/store` 12 文件 0.36 万行、`core/src/lexer` 5 文件 0.19 万行、`core/src/executor` 12 文件 0.13 万行，加 `core/src/config.rs` 与 `core/src/util`——**不足 7000 行**。
- **`server` 55 文件 0.66 万行**是协议与进程外壳：`server/src` 16 文件 0.28 万行（`channel/` 7 文件、`tasker/` 3 文件），其余是 22 个集成测试与 17 个 bench。
- **`client` 27 文件 0.32 万行**是 Rust 客户端（`mio` 事件循环 + 同步/异步封装），不计入机制面。

这个仓库的核心洞察只有一条：**搜索索引不必存文档**。`INNER_WORKINGS.md` 把这条写成显式战略选择——只在盘上留「词 ↔ 紧凑 id」的映射，真实文档由调用方回自己的数据库取。于是整个存储面被判缩成五种键关系，整个打分面被压成三个 0..1 的公式。

五个真实机制面，各两篇：

- **A 协议与命令通道**：一条 TCP 连接先 `START <mode>` 绑定三种模式之一，再按行收发；命令路由是「首词大写 → 静态表查表 → `dispatch_*`」，响应是八值枚举拼字符串。
- **B 倒排键与写入**：`[idx<1B> | bucket<4B> | route<4B>]` 五种 idx；写入靠 RocksDB 的三个 merge operator（取最大 / 带符号累加 / 去重前插）避免读-改-写。
- **C 检索打分与词形扩展**：候选对象维护一列按词位打分的数组，精确 `1.0 × bm25_lite_idf`、前缀 `20/(20+距离比)`、纠错 `1-距离比`，最后按覆盖词数求平均。
- **D 分词归一与语言**：span 表 + 双文本的零拷贝输出，一条七命名组正则切特殊块，语种探测按 20/60/200 三个长度阈值分档。
- **E 删除与后台整理**：POP 用差集决定整摘还是逐词摘，FLUSHB 用键前缀区间删整桶；FST 因不可变只能靠 tasker 每 10 秒整图重写。

## 怎么实现的

十篇机制页按「请求进来 → 写进盘里 → 查出来 → 词怎么来 → 怎么删」的顺序铺开，每页都对着真实源码写。

**A 组讲「话怎么说」**：`a01-channel-transport-modes` 讲 `ChannelHandle` 的 banner → `START` 握手 → 行循环三段生命周期，`MAX_LINE_SIZE = 20000 + 1 + 1` 的分帧窗口与溢出即断连，以及 `CHANNEL_AVAILABLE` 这个关停闸门；`a02-command-dispatch-responses` 讲 `parse_text_parts` 如何靠数反斜杠奇偶判引号边界、`parse_next_meta_parts` 如何解析 `KEY(VALUE)`、`commit_pending_operation` 为何要「先发 `PENDING` 再同步执行」。

**B 组讲「盘上长什么样」**：`b01-kv-index-key-schema` 讲五种 idx 常量、u32 压缩 id、`StoreItemPart` 的 128 字节 ASCII 限制，以及 `keys.rs` 开头那条「bucket 应该排前面」的 `TODO(major)`；`b02-push-ingest-merge-operator` 讲 `prepend_u32_list` 的前插去重、`u32_max` 与 `i32_counter` 各自的正确性论证，还有 `last_assumed_new_oid` 如何修掉大文档分片写入导致重复分配 IID 的 issue #405。

**C 组讲「结果怎么排」**：`c01-search-scoring-matrix` 讲四段流水（精确 / 前缀 / 纠错 / 收敛翻页）、`higher_limit` 与 `alternates_try` 两道早退、特殊 token 触发的隐式 AND；`c02-fst-prefix-typo-lookup` 讲受限 unicode 区间正则把前缀查询耗时降到一半、`typo_factor([4,7,10])` 的按词长放开、以及「所有纠错结果返回同一 score」这个被注释承认的近似。

**D 组讲「词从哪来」**：`d01-tokenizer-preprocessor` 讲 `PreprocessorOutput` 为何存 span 不存 token、`SPECIAL_PATTERNS` 七个命名组的先后顺序、`Normalizer` 的四种归一组合；`d02-language-stopwords-detection` 讲 20/60/200 三个长度阈值如何切换 stopwords 法与 n-gram 法，`is_stopword` 的 deny → 无语种 → allow → 语言表 四步判定。

**E 组讲「怎么收场」**：`e01-pop-flush-erase` 讲差集删除的两条分支、`batch_erase_bucket` 的五前缀区间删与「RocksDB end 排他」的补刀、`counto`/`countb`/`countc` 三个统计口径；`e02-tasker-consolidation` 讲 `Tasker::tick` 的三段动作、`consolidate_item` 的双指针归并与 `fs::rename` 原子替换，以及 pending 集合全在内存这一风险。

源码锚点：`sonic@本地 codeload tarball`（`.cache/repos/sonic`，无 `.git` 元数据，无从核对提交号）。

- **v2 新增**：[`f01-collection-bucket-object.md`](f01-collection-bucket-object.md) —— collection/bucket/object 两层命名空间与借用式标识：9 字节键、KV/FST 双存储与租户隔离
- **v2 新增**：[`f02-store-pool-shared-lock.md`](f02-store-pool-shared-lock.md) —— store 池按 id 缓存已打开 store，access 读写闸门让查询与清空/备份互斥
- **v2 新增**：[`f03-kv-fst-backup-restore.md`](f03-kv-fst-backup-restore.md) —— TRIGGER 备份恢复把 KV backup engine 与 FST 文本流分别导出、分别回灌
- **v2 新增**：[`f04-list-count-readonly.md`](f04-list-count-readonly.md) —— LIST 走 FST stream 分页，COUNT 三种形态分别读 KV 倒排、元数据与文件系统
- **v2 新增**：[`f05-rocksdb-open-params.md`](f05-rocksdb-open-params.md) —— KV 配置三层叠加到 RocksDB Options，WAL 逐写开关与「只读」的真实含义
- **v2 新增**：[`f06-config-runtime-params.md`](f06-config-runtime-params.md) —— 五个配置分组的三层装载与 compat 迁移，query_alternates_try 作为整次查询后备预算的扣减
- **v2 新增**：[`f07-nine-byte-kv-key-routing.md`](f07-nine-byte-kv-key-routing.md) —— 9 字节键的 idx/bucket/route 三段布局、五个不可变路由值与整桶区间删除
- **v2 新增**：[`f08-oid-iid-compact-map.md`](f08-oid-iid-compact-map.md) —— 长 OID 经 xxHash32 压成 u32、双向映射与自增 IID，磁盘占用与主键长度无关
- **v2 新增**：[`f09-preprocessing-six-steps.md`](f09-preprocessing-six-steps.md) —— 语种探测到词干化的六步流水线、双文本加 span 表的惰性词元视图
- **v2 新增**：[`f10-token-dedup-lazy-iter.md`](f10-token-dedup-lazy-iter.md) —— UniqueBy 按词哈希流式去重、TokensIter 惰性借出与两级 size_hint 预分配

- **v2 新增**：[`f11-lang-detect-dual-path.md`](f11-lang-detect-dual-path.md) —— 语言检测按长度分档：短句走 n-gram、长句走停用词投票，两路互为回退

- **v2 新增**：[`f12-multilingual-stopwords-stemming.md`](f12-multilingual-stopwords-stemming.md) —— 71 张静态停用词表按 ISO 639-3 语言码懒加载，jieba/Lindera 按语言切词，snowball 词干为可选 feature

- **v2 新增**：[`f13-unicode-normalization-byte-offset.md`](f13-unicode-normalization-byte-offset.md) —— 归一化改字节长度，双文本+四区间 span 分离定位与匹配，查询端补查 NFC/NFD

## 关键取舍

**源码事实：** 键长恒 9 字节、id 恒 u32（`KvStoreKey::make` 与三个 `into_compact` 实现）；`WORD_LIMIT_LENGTH = 40` 与 `BUFFER_SIZE = 20000` 是编译期常量；`TASKER_TICK_INTERVAL = 10` 秒；`prefix_score` 里的 `20.` 被注释自称「魔法数字」；`prepend_u32_list` 用 `HashSet<&[u8]>` 去重且注释记录实测 `operands` 曾长到 13761；`lookup_typos` 承认「所有词返回同一 score」是近似并留了 TODO；`iid_incr_per_bucket` 缓存注释给出 `~23%` 吞吐提升。

**架构推论：** 「只存 id」把存储面压到极致，换来的是**召回含 id 但语义由调用方补全**——Sonic 无法返回高亮片段、无法返回摘要，因为位置信息只活在内存态的 span 表里，落盘后就丢了。

**架构推论：** 「FST 当词表、KV 当 posting」拆成两套存储，各自可独立重建，代价是**两侧可能不一致**：`push_word` 在词数或字节超限时返回 `false` 而 KV 照写，于是词在倒排里但不在字典里，前缀与纠错静默查不到。

**架构推论：** 「三种 merge operator 替代读改写」让并发写同一桶互不覆盖，代价是合并函数必须对全部中间态正确——`i32_counter` 那段长注释就是在为这条不变量辩护；一旦有人「优化」成 u32 累加，结果会静默算错。

**而有一处主核明显更强：** 主核 `engine/db/` 把「边界」写成数据——`FtSegment` 的段头显式记录 `doc_count` / `total_len` / `dict_start` / `post_start`，页池按连续块发放，目录（catalog）可查询表与列的元数据，WAL 的 redo/undo 让每次写入可回放；Sonic 的边界全是**命名约定**：五种 idx 值只写在注释里、FST 与 KV 的一致性靠超限时的 `warn` 日志、关停只置一个全局布尔。差距不在代码量（Sonic 逻辑代码不足 7000 行），在于**可查询、可校验、可回退的状态**这一层几乎没有。

- **v2 新增**：[`f14-fst-immutable-graph-pending.md`](f14-fst-immutable-graph-pending.md) —— FST 不可变图与 pending 增量：写集合攒批、去抖合并、临时文件 rename 原子替换

- **v2 新增**：[`f15-fst-prefix-regex-lookup.md`](f15-fst-prefix-regex-lookup.md) —— 前缀查询用按语种收窄的字符类正则（非 .*）在 FST 上做自动机剪枝，prefix 开关控制整条路径

- **v2 新增**：[`f16-runtime-config-reopen-per-collection.md`](f16-runtime-config-reopen-per-collection.md) —— 运行时 CONFIG 按集合登记六个实验键，SET/RESET 会关闭并重开该集合的 KV 库，任务轮询只跳过被显式抑制的动作

- **v2 新增**：[`f17-graceful-shutdown-flush-ordering.md`](f17-graceful-shutdown-flush-ordering.md) —— 优雅停机：先经全局闸门拒绝新命令，再对仍打开的 KV 强制刷写、对登记桶强制整图重建，失败不被进程退出抹去
- **v2 新增**：[`f18-channel-statistics-snapshot.md`](f18-channel-statistics-snapshot.md) —— 通道统计：四个全局计数、best 跳过零毫秒、RAII 守卫递减连接数、采集时再问池
- **v2 新增**：[`f19-lexer-script-stopword-language-guess.md`](f19-lexer-script-stopword-language-guess.md) —— 语种判定：文系到区间、停用词命中数猜语言、四层瀑布与三处「失败即退」
- **v2 新增**：[`f20-lexer-script-range-regex-class.md`](f20-lexer-script-range-regex-class.md) —— 文字判定的码位区间表：26 分支、多段区间、写正则字符类，以及同目录两个执行器的锁纪律
- **v2 新增**：[`f21-fst-backup-text-roundtrip-lock.md`](f21-fst-backup-text-roundtrip-lock.md) —— 词表备份的文本往返：遍历导出一行一词、恢复整图重建、单图写锁范围与完整性缺口
- **v2 新增**：[`f22-as-pretty-lock-and-zero-sized-inline.md`](f22-as-pretty-lock-and-zero-sized-inline.md) —— 调试打印用试锁拿三态、按数据大小分流输出、repr(transparent) 的引用包装
- **v2 新增**：[`f23-serde-env-var-indirection-and-none-string.md`](f23-serde-env-var-indirection-and-none-string.md) —— env 写法的整串正则、描名取值与缺变量 panic、none 字符串当空值、untagged 枚举技巧
- **v2 新增**：[`f24-flusho-object-batch-erase.md`](f24-flusho-object-batch-erase.md) —— flusho 的三跳解析与单次写批、池读守卫与存储写锁、元数据元组与类型别名
- **v2 新增**：[`f25-executor-macros-lock-guard-expansion.md`](f25-executor-macros-lock-guard-expansion.md) —— 三个宏的展开（克隆 + 守卫 + 下划线绑定）、为何先克隆、`_` 与 `_name` 的差别、记录型与返回型两种失败
- **v2 新增**：[`f26-pretty-rwlock-and-query-types.md`](f26-pretty-rwlock-and-query-types.md) —— AsPrettyRwLock 的三种试读结果与按大小分的内联打印；查询侧的五个别名、两个元组与 QueryGenericLang 的两变体
- **v2 新增**：[`f27-executor-suggest-word.md`](f27-executor-suggest-word.md) —— Executor::suggest：只认恰好一个词、原始长度定容错/归一化前缀、结果只吐键；拿不到图或词数不对给 Err(())
- **v2 新增**：[`f28-transparent-wrapper-utils-macro.md`](f28-transparent-wrapper-utils-macro.md) —— 透明包装宏 impl_transparent_wrapper_utils!（base→Deref+FromStr、Debug、Display，匹配可带引用与生命周期）与 NoopU32Hasher 直通哈希器
- **v2 新增**：[`f29-flusho-object-erase.md`](f29-flusho-object-erase.md) —— flusho 对象级删除：OID→IID→取词→批删；不存在与写失败都返回 Ok(0)
- **v2 新增**：[`f30-executor-query-types.md`](f30-executor-query-types.md) —— Sonic executor 的 QueryGenericLang 枚举与一组类型别名、两个元组别名
- **v2 新增**：[`f31-executor-flushc-collection-erase.md`](f31-executor-flushc-collection-erase.md) —— Sonic 的 flushc：集合级擦除、KV 与 FST 两把写锁

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/channel/handle.rs` | `ChannelHandle` / `handle_stream` / `ensure_start` | 连接生命周期、行分帧、模式握手与鉴权 |
| `server/src/channel/command.rs` | `ChannelCommandBase` / `parse_text_parts` | 命令与正文解析、三个 `commit_*` 包装 |
| `server/src/channel/message.rs` | `ChannelMessage` / `gen_channel_message_mode_handle` | 按模式路由到 `dispatch_*` |
| `core/src/store/kv/keys.rs` | `KvStoreKey` / `StoreMetaKey` / `into_prefix` | 9 字节键布局与五种 idx |
| `core/src/store/kv/util.rs` | `default_merge_operator` / `prepend_u32_list` | 全局合并器与去重前插 |
| `core/src/executor/push.rs` | `push` / `last_assumed_new_oid` | 推文写入与分片 IID 复用 |
| `core/src/executor/search.rs` | `search` / `bm25_lite_idf` / `overall_score` | 打分矩阵与三档分数折算 |
| `core/src/store/fst/mod.rs` | `FstStore` / `lookup_begins` / `typo_factor` | FST 查询与 typo 因子放开 |
| `core/src/lexer/token.rs` | `Preprocessor` / `SPECIAL_PATTERNS` | 分词、特殊模式、归一化 |
| `core/src/lexer/stopwords.rs` | `is_stopword` / `guess_lang` | 停用词判定与语种投票 |
| `core/src/executor/pop.rs` | `pop` / `batch_flush_bucket` | 差集删除的两条分支 |
| `core/src/store/fst/pool.rs` | `consolidate` / `consolidate_item` | 三阶段加锁与整图重写 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)
- [Sonic 协议规范 PROTOCOL.md](https://github.com/valeriansaliou/sonic/blob/master/PROTOCOL.md)
- [Sonic 内部实现说明 INNER_WORKINGS.md](https://github.com/valeriansaliou/sonic/blob/master/INNER_WORKINGS.md)
- [Sonic 配置说明 CONFIGURATION.md](https://github.com/valeriansaliou/sonic/blob/master/CONFIGURATION.md)
- [fst crate：Rust 有限状态转换器](https://docs.rs/fst/latest/fst/)
- [RocksDB Merge Operator 文档](https://github.com/facebook/rocksdb/wiki/Merge-Operator)

## 与主核 / AI 的关系

Sonic 与主核（`engine/db/`）是两种「搜索该建在哪」的答案：Sonic 把检索从数据库里**切出来**、只保留 id 映射；主核把全文做成**多模态内核的一个模态**、与结构性数据共享 catalog / WAL / 页池。

**「9 字节键族」对应主核的 `ft_segment` 字典区与倒排区。** 主核用段头字段显式声明两段边界，可校验、可回收；Sonic 用首字节 idx 区分五种关系，边界只存在于注释。前者的边界是**数据**，后者是**约定**。

**「merge operator」对应主核的 WAL redo。** 主核靠日志顺序保证可重放；Sonic 靠合并函数对所有中间态正确保证幂等。前者能回答「这条写入重放后是什么」，后者只能回答「最终会收敛到什么」。

**「FST 整图重写」对应主核的段合并四步时序。** 主核标 MERGING → 写新段 → 标 DEAD → 回收页，每步可观察、可中断、可恢复；Sonic 的 `consolidate_item` 是线性代码，tmp 已写而未 rename 的中间态没有标记，崩溃恢复只能靠启动时删残留文件。

**「打分矩阵平均」对应主核的闭式 BM25。** 主核 `ft_bm25_score` 参数钉死、可对照 TF-IDF 验算；Sonic 的 `20` 与 `1 - 距离比` 是三段魔法公式，无长度归一、无基准实现可验。

**「连接绑模式」对应主核的 latch 成对入口。** 主核每个入口成对 `latch_lock()` / `latch_unlock()`、xid 显式传参；Sonic 的模式与锁序只活在连接线程的局部变量与调用点注释里。

对 agent 工程最直接的五条启示：其一，**边界要写成数据而不是命名**——Sonic 的五种 idx 值若有一个字节的版本位，格式演化就不必整体重建；其二，**跨存储的复合操作必须声明原子性边界**，POP 改 RocksDB 又改 FST 却没有跨存储事务，这类设计至少要把「不对齐是可能的」写进文档；其三，**内存态待处理队列是静默丢数据的入口**，pending 集合崩溃即丢，而 KV 里的 posting 还在，这种「半边存在」比全丢更难诊断；其四，**不可变结构 + 定时整图重写适合变更稀疏的场景**，但要配一个「合并触发是累了就做还是静下来就做」的明确判断（Sonic 选后者，高频写入的桶会长期只在内存）；其五，**魔法常数必须配实测理由与可解释性出口**，`WORD_LIMIT_LENGTH = 40`、`prefix_score` 的 `20`、`BUFFER_SIZE = 20000` 都被解释了，但排序结果没有可解释字段，调参等于盲改。
