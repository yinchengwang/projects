---
project: tantivy
feature: indexing-context-arenas
title: "IndexingContext（pub(crate)）：三个字段 term_index: ArenaHashMap（词项哈希表、按 table_size 预分配）、arena: MemoryArena（放 posting list / 词频 / 位置）、path_to_unordered_id: PathToUnorderedId（默认构造）；new 只收 table_size 一个参数；mem_usage 只把 term_index 与 arena 的 mem_usage 相加"
page_type: feature
schema_version: 2
refs:
  - path: src/postings/indexing_context.rs
    symbols: [IndexingContext, ArenaHashMap, MemoryArena, PathToUnorderedId, term_index, arena, path_to_unordered_id, new, table_size, with_capacity, default, mem_usage, usize, crate]
  - path: src/index/inverted_index_plugin.rs
    symbols: [IndexingContext, compute_initial_table_size, memory_budget_in_bytes, InvertedIndexPluginWriter, ctx]
  - path: src/postings/mod.rs
    symbols: [IndexingContext, compute_table_memory_size, indexing_context]
---

# IndexingContext（pub(crate)）：三个字段 term_index: ArenaHashMap（词项哈希表、按 table_size 预分配）、arena: MemoryArena（放 posting list / 词频 / 位置）、path_to_unordered_id: PathToUnorderedId（默认构造）；new 只收 table_size 一个参数；mem_usage 只把 term_index 与 arena 的 mem_usage 相加

## 先讲个场景

Tantivy 建倒排索引时，**一批文档的词项、倒排列表、词频、位置**要暂存在内存里，**写出再清掉**。 **这些暂存状态被打包成一个结构 `IndexingContext`**——**于是**它随 `InvertedIndexPluginWriter` 走一段路。 **它是一个 `pub(crate)` 的结构，只在本 crate 里用**。


Tantivy 建倒排索引时，一批文档的词项、倒排列表、词频、位置要暂存在内存里，写出再清掉。

**这些暂存状态被打包成一个结构 `IndexingContext`**——**于是**它随 `InvertedIndexPluginWriter` 走一段路。

**它是一个 `pub(crate)` 的结构，只在本 crate 里用。**

**下面看它装了什么、怎么造出来。**

**它在 `postings` 模块下**——**于是**它属于「倒排索引」那一块。

**于是**它的名字里带「Indexing」。

**一句话**：**它是倒排索引构建时的三个暂存区。**

**最后**：**它不负责逻辑、只是一段暂存**。

**再看一眼「名字」**：**`IndexingContext`**——**于是**它是「构建上下文」那一类。

**这次不再补别的**——**它就是一个三个字段的小结构**。

**下面进正文。**

**再补几句**：**这三个字段各自关乎倒排索引的三个层面、别混淆。**
## 一句话职责

`src/postings/indexing_context.rs` 的 `pub(crate) struct IndexingContext` 有**三个 `pub` 字段**：`term_index: ArenaHashMap`、`arena: MemoryArena`、`path_to_unordered_id: PathToUnorderedId`。 **`new(table_size: usize)`** 用 `ArenaHashMap::with_capacity(table_size)` 造第一样、另两样用 `::default()`。 **`mem_usage()`** 返回 `term_index.mem_usage() + arena.mem_usage()`——**只加两个**。

## 机制是什么

### 三个字段

```
pub(crate) struct IndexingContext {
    pub term_index: ArenaHashMap,
    pub arena: MemoryArena,
    pub path_to_unordered_id: PathToUnorderedId,
}
```

**注释说它「包含建倒排索引所需的全部暂存内存区」**。 **`term_index`** 的注释：**「词项索引是一张临时哈希表、自身由一块专用内存区支撑」**。 **`arena`** 的注释：**「一块存 posting list / 词频 / 位置的内存区」**。 **`path_to_unordered_id`**——**一个（按名字）「给路径一个『无序 id』」的类型**。 **于是**「词项 → 位置」「列表 → 字节」分开放。

### `new(table_size)`

```
pub(crate) fn new(table_size: usize) -> IndexingContext {
    let term_index = ArenaHashMap::with_capacity(table_size);
    IndexingContext {
        arena: MemoryArena::default(),
        term_index,
        path_to_unordered_id: PathToUnorderedId::default(),
    }
}
```

**只收一个参数 `table_size`**——**于是**「哈希表多大」由调用方说。 **`term_index = ArenaHashMap::with_capacity(table_size)`**——**于是**表按这个容量预分配。 **另两个用 `default()`**——**于是**「空内存区」与「空路径映射」。 **于是** `new` 是「一个参数 + 两个默认值」。

### `mem_usage`

```
pub(crate) fn mem_usage(&self) -> usize {
    self.term_index.mem_usage() + self.arena.mem_usage()
}
```

**只加两项**：**词项哈希表 + 内存区**。 **`path_to_unordered_id` 不在式子里**——**于是**按代码字面，它像是没被计入。 **于是** `mem_usage` 的值**可能偏小**。 **本页不推断这是有意还是遗漏。**

<figure class="wiki-viz" data-viz="tantivy-f35-indexing-context" data-kind="flow-chart" data-title="IndexingContext：三个内存区域，建一次、用一回"></figure>

<figure class="wiki-viz" data-viz="tantivy-f35-indexing-context-origin" data-kind="matrix-grid" data-title="IndexingContext 的来路与用处：从内存预算到一张表"></figure>

### 它从哪来

**`src/index/inverted_index_plugin.rs`** 的 `InvertedIndexPluginWriter` 构造里：**`let table_size = compute_initial_table_size(ctx.memory_budget_in_bytes)?;`**——**再 `ctx: IndexingContext::new(table_size)`**。 **于是**「表的大小由每个线程的内存预算算出」。 **`compute_initial_table_size`** 里：**取 `per_thread_memory_budget / 3` 作上界、`(10..20)` 里逐项算、以 2 的幂给出容量**（**注释说「上限 2^19 = 512K 容量」**）。 **于是** `table_size` 不是随便给的。

### 它被导出

**`src/postings/mod.rs`** 里 `mod indexing_context;`（私有模块）**加 `pub(crate) use self::indexing_context::IndexingContext;`**——**于是** crate 内别处能 `crate::postings::IndexingContext`。

## 数据结构长什么样

### 三个字段的类型

| 字段 | 类型 | 注释说的是 |
|---|---|---|
| `term_index` | `ArenaHashMap` | 词项哈希表（由专用 arena 支撑） |
| `arena` | `MemoryArena` | 存 posting list / 词频 / 位置 |
| `path_to_unordered_id` | `PathToUnorderedId` | （按名字）路径到无序 id |

**于是**「一个哈希表、一块 arena、一张映射」。 **「三个字段都 `pub`」**——**于是** crate 内能直接读。 **「结构体本身 `pub(crate)`」**——**于是**不对外。

### 两个方法

**`new(table_size: usize) -> IndexingContext`** 与 **`mem_usage(&self) -> usize`**——**都是 `pub(crate)`**。 **于是**只有这两样对外（crate 内）。

### 依赖

**`stacker::{ArenaHashMap, MemoryArena}`** 与 **`crate::indexer::path_to_unordered_id::PathToUnorderedId`**——**于是**两样来自 `stacker` crate、一样来自本 crate 的 `indexer`。 **于是**它是「内存分配那一套 + 路径编号」。


**读完这一节**：**一个结构、三个字段、两个方法**——**于是**它的形状很小。

**「`term_index` 是 `ArenaHashMap`」**——**于是**它是一个「arena 支撑的哈希表」**。

**「`arena` 是 `MemoryArena`」**——**于是**它是一块内存区**。

**「`path_to_unordered_id` 是 `PathToUnorderedId`」**——**于是**它与 JSON 路径、编号有关**。

**再看那两个方法的签名**：**`new` 不带 `&self`（是关联函数）、`mem_usage` 收 `&self`**——**于是**前者造、后者查。

**于是**「建一个、量一次」。

**「`usize`」这个类型**——**于是** `table_size` 与 `mem_usage` 都是 `usize`。

**于是**容量与字节数都是机器字长相关的无符号整数。

**「三个字段都 `pub`」这一点**——**于是**结构体内部的数据对外（crate 内）是「平的」。

**于是**别的模块能直接取 `ctx.arena`、往里面写。

**「`ArenaHashMap` 带 `arena` 这个词」**——**于是**它自己也由一块内存区支撑**。

**再看「`path_to_unordered_id` 这个名字」**：**path → unordered id**——**于是**它是「路径到一个无序编号」。

**于是**「路径」被映射成「编号」、**编号不分先后**。

**于是**它在三个字段里是「路径那一份」。

**再看「`term_index` 与 `arena` 是两样」**：**一个哈希表、一个 arena**——**于是**「索引」与「数据」分开。

**于是**「词项去哪找」靠哈希表、「数据在哪」靠 arena。

**这也是倒排索引常见的一种分法。**

**它没有任何常量、也没有别的类型定义**——**于是**这个文件只有结构体与方法。

**这个文件大约二十七行**——**于是**可以一眼读完。

**再看「`ArenaHashMap` 这个名字」**：**它是「arena 里的哈希表」**——**于是**它不独自分配。

**于是**「哈希表与 arena 在同一个分配体系里」。

**所以**它能算自己的 `mem_usage`。

**再补一句**：**结构体里没有 `#[derive(...)]`**——**于是**它没派生 `Debug` 之类。

**于是**「不能直接打印它」。

**于是**它就是一个「普通」的暂存结构。

**最后**：**`term_index` 与 `arena` 的类型都来自 `stacker`**，**`PathToUnorderedId` 来自 `indexer`**——**于是**「一个来自外部库、一个来自本库」。

**于是**「两处来源」。

**于是**这一节最后再提一句：**它的两个方法都是 `pub(crate)`**。

**于是**「对外部完全看不到、在同一个 crate 内能使用」。
## 怎么实现的

### 为什么把东西放在一块内存区里

**注释说哈希表「自身由一块专用内存区支撑」**——**于是**它不从系统堆里零散 `malloc`。 **于是**「按 arena 分配」可以整块释放、也能算用量。 **于是** `term_index.mem_usage()` 与 `arena.mem_usage()` 都能量出来。

### 为什么 `new` 只收 `table_size`

**另两个字段「默认构造」就够了**——**于是** `MemoryArena::default()` 一进场是空的、随用随长。 **于是**「只给一个容量参数」是因为只有哈希表需要预分配。

### 为什么「表的大小」由调用方算

**「表该多大」取决于内存预算**——**于是**由 `compute_initial_table_size(per_thread_memory_budget)` 算、**再传给 `new`**。 **于是** `IndexingContext` 自己不拍脑袋定大小。

### 为什么 `mem_usage` 只加两项

**它写出的是 `term_index.mem_usage() + arena.mem_usage()`**——**于是**按代码，第三项没进。 **本页只说这一点，不推断什么原因。** **于是**如果你拿它跟「实际用量」比，要知道它只覆盖两个字段。

### 本页不展开的

**`ArenaHashMap` / `MemoryArena` 的实现**、**`PathToUnorderedId` 的定义**、**`compute_initial_table_size` 的完整循环**——**本页只按用到的部分说。**


**先看那个 `compute_initial_table_size`**：**它取 `per_thread_memory_budget / 3` 作上界**——**于是**「哈希表最多用 1/3 的内存预算」。

**再看它那个 `(10..20)` 的区间**：**注释说这是「上限 2^19」**——**于是**区间上限是 20 还是 19，本页按注释说。

**于是**「容量是 2 的幂、有上限」。

**再看「为什么 `arena` 用 default」**：**`MemoryArena::default()` 是空区**——**于是**它随写入增长。

**于是**「不预分配」是合理的：不知道会写多少。

**而哈希表知道大概谈数**（由预算定）——**于是**它预分配。

**再看「谁调 `ctx.mem_usage()`」**——**本页没查到调用点**，**只说这个方法存在。**

**再看那段 `(10..20)`**：**它是在 10 到 19 之间试**——**于是**找「预算够得着的那个指数」。

**于是**上界与 `memory_budget` 有关。

**本页不展开那个循环怎么找。**

**还有**：**这个文件里 `use` 只有两行**——**于是**它依赖很少。

**于是**「只拿来两个类型」：`ArenaHashMap` 与 `MemoryArena` 从 `stacker` 来。

**再看「它是否暴露给其它模块」**：**`pub(crate) use` 只在 `postings` 模块里**——**于是**别的模块经 `crate::postings::IndexingContext` 拿。

**于是**「一个 crate 内可达的入口」。

**再看「为什么 `mem_usage` 要给 `usize`」**——**于是**它「字节数」是个整数。

**于是**它可以被累加到别的用量里。

**再看「为什么这里是 `pub(crate)`」**——**于是**「只在 Tantivy 内部用」。

**于是**「倒排索引的暂存不该是公开 API」。

**再看「谁在用 `mem_usage`」**——**本页没查到调用点。**

**于是**只能按方法本身说。
## 一次操作里数据怎么变

**建 writer（`inverted_index_plugin.rs`）**：**`table_size = compute_initial_table_size(ctx.memory_budget_in_bytes)?`** → **`IndexingContext::new(table_size)`** → **`ArenaHashMap::with_capacity(table_size)` 建表、`MemoryArena::default()` 建 arena、`PathToUnorderedId::default()` 建映射** → 得到 `IndexingContext` 放进 `InvertedIndexPluginWriter`。

**写入时**：**词项进 `term_index`**（哈希表）→ **posting list / 词频 / 位置进 `arena`** → **JSON 路径进 `path_to_unordered_id`**（本页按各字段的注释与名字说、未读写入端）。

**查用量**：**`ctx.mem_usage()`** → **`term_index.mem_usage() + arena.mem_usage()`** → 返回 `usize`。


**下面按「构造 → 写入 → 查用量」三步走一遍。**

**先看构造**：**`table_size` 由 `compute_initial_table_size(ctx.memory_budget_in_bytes)?` 算出**——**于是**它是「一个 2 的幂」。

**再看写入**：**词项 → `term_index`；posting list、词频、位置 → `arena`；路径 → `path_to_unordered_id`**。

**最后看查用量**：**`mem_usage()` 是两项相加**。

**于是**「三个字段各有各的用途、用量只报两项」。

**再看 `compute_initial_table_size` 的参数**：**`per_thread_memory_budget`**——**于是**预算按线程给。

**于是**「每个写线程有自己的内存预算」。

**而 `ctx.memory_budget_in_bytes` 是那个预算**——**于是** 「用多少内存」这个数来自配置。

**再看 `IndexingContext` 的生命周期**：**它在 writer 构造时被创建、随 writer 存在**——**于是**「一次 writer 一个 ctx」。

**于是**「一个 writer 的暂存区」。

**再看那个「`memory_budget_in_bytes`」**：**它是 `ctx` 的字段**——**于是**那个 `ctx` 是 `InvertedIndexPluginWriter` 的 `IndexWriterContext`（按名字）。

**本页不展开那个类型。**

**再看「`new` 之后的东西」**：**一个 `IndexingContext` 值**——**于是**它被放进 `InvertedIndexPluginWriter` 的 `ctx` 字段。

**而 `ctx.memory_budget_in_bytes`**——**于是**那个 `ctx` 是另一个东西（写作上下文）。

**本页不展开那个类型。**

**再看那个「`?`」**：**`compute_initial_table_size(...)?` 后面带问号**——**于是**出错就返回。

**于是**「预算算不出容量」时整个 writer 都造不出来。

**再看「`ctx` 是否被 `new` 改变」**：**没有**——**于是**构造只读它的预算、不写。

**于是**「`IndexingContext` 只是被创建、不影响预算本身」。

**下面这个「一次操作」的收束**：**建一次、用一段、量一次**——**于是**它的「数据怎么变」其实就是「哪个字段被写」。

**再看「写完之后」**：**writer 用完、`IndexingContext` 被丢弃**——**于是**那几个区域一起释放。

**于是**「暂存是临时的」。

**于是**「数据写进去 → 暂存在两个区域里 → 写完就扔掉」这三步就完了。

**下面进入边界。**

**所以这一节用「三个字段各自怎么变」来讲，而不是一个状态机。**

**而不是把它当成一种状态机来叙述。**

**下面来看数据在运行时到底是怎样一步步变动的，以及每个字段各自的表现。**
## 关键取舍

- **把三样暂存放一个结构。** 随 writer 走；代价是「结构体只在本 crate 用」。
- **`term_index` 由 `with_capacity(table_size)` 预分配。** 一次分配；代价是「要调用方算大小」。
- **`arena` 用 `default()`。** 随用随长；代价是「不预分配」。
- **`path_to_unordered_id` 用 `default()`。** 同上；代价同上。
- **`mem_usage` 只算两个字段。** 简单；代价是「报告的用量偏小」。
- **`new` 只收 `table_size`。** 简单；代价是「别的容量定不了」。
- **`pub(crate)` 结构 + `pub(crate)` 方法。** 不外泄；代价是「外面用不到」。
- **从 `stacker` 借 `ArenaHashMap` 与 `MemoryArena`。** 不用自写；代价是「多一个依赖」。
- **`table_size` 由 `compute_initial_table_size` 算。** 跟随内存预算；代价是「要理解那个函数」。


**这个结构的取舍主要在「三样放一起」**——**于是**它们随同一个 writer 走、一起被丢弃。

**代价是**它们用量分别是多少、只在 `mem_usage` 里报两项。

**不在 `IndexingContext` 里包一层量法**——**于是**它只给 `mem_usage` 一个数。

**让 `IndexingContext` 只保「计数」**——**于是**它不负责决定什么时候写出。

**把它做成 `pub(crate)`**——**于是**外面看不到。

**这个文件的取舍，也就在于「简单」**——**于是**两个方法、三个字段、没别的。

**使用方要自己算容量、要自己量用量**——**于是** `IndexingContext` 不替你做这些。

**两个方法都很短**——**于是**这个结构几乎就是「三个字段 + 两行代码」。

**把内存用量算在结构自己的方法里**——**于是**调用方直接问它。

**没有写「写多少算多」的判断**——**于是**它不负责决策。

**再补一句**——**这几个字段都是「内部结构」，用不到抽象接口。**

**于是**它们就是具体类型。

**另一个取舍**：**如果要用到第三项的用量，现在这个 `mem_usage` 不够。**

**于是**「要么自己量，要么改它」。
## 边界与常见误解

- **`mem_usage` 只加 `term_index` 与 `arena` 两项。** `path_to_unordered_id` 不在式子里。
- **`IndexingContext` 是 `pub(crate)`。** 不是 `pub`。
- **`new` 只收一个 `table_size`。** 别的容量没有参数。
- **`arena` 与 `path_to_unordered_id` 用 `default()`。** 只有 `term_index` 按容量预分配。
- **三个字段都是 `pub`。** crate 内能直接读。

- **三个字段各有各的用途。** 词项、倒排数据、路径各一份。
- **用量只报两项。** 第三项不在 `mem_usage` 里。
- **`table_size` 是 2 的幂。** 由 `compute_initial_table_size` 在 `10..20` 里算出。
- **`new` 是关联函数。** 不带 self。
- **预算是按线程给的。** `per_thread_memory_budget`。
- **三个字段都 `pub`。** 是平的。
- **一个 writer 一份 `IndexingContext`。** 随 writer 存在。
- **`path_to_unordered_id` 是路径到编号。** 编号无序。
- **预算来自 `ctx` 的字段。** `memory_budget_in_bytes`。
- **哈希表与 arena 是两样。** 各自存不同的东西。
- **`ctx` 与 `IndexingContext` 不是同一个东西。** 一个是 writer 的上下文、一个是暂存区。
- **算不出容量会报错。** 用 `?` 向上传。
- **整个文件约二十七行。** 只有结构体与方法。
- **构造只读预算。** 不改它。
- **哈希表在 arena 体系里。** 所以能报自己的用量。
- **结构体没有 derive。** 不能直接 Debug 打印。
- **三个字段各被写一次。** 词项、倒排、路径。
- **两个类型来自外部库。** stacker。
- **写完就丢。** 暂存是一次性的。
- **没查到 `mem_usage` 的调用点。** 本页只说这个方法存在、没大用到。
- **没查到 `path_to_unordered_id` 被谁写。** 按类型名说。
## 源码落点

- [`IndexingContext` 的三个字段](/D:/opensource-repos/search/tantivy/src/postings/indexing_context.rs#L5-L14)：`pub(crate) struct IndexingContext { pub term_index: ArenaHashMap, pub arena: MemoryArena, pub path_to_unordered_id: PathToUnorderedId }`。
- [`new` 的构造](/D:/opensource-repos/search/tantivy/src/postings/indexing_context.rs#L16-L25)：`let term_index = ArenaHashMap::with_capacity(table_size); IndexingContext { arena: MemoryArena::default(), term_index, path_to_unordered_id: PathToUnorderedId::default() }`。
- [`mem_usage` 只加两项](/D:/opensource-repos/search/tantivy/src/postings/indexing_context.rs#L26-L29)：`self.term_index.mem_usage() + self.arena.mem_usage()`。
- [创建者在 writer 构造里](/D:/opensource-repos/search/tantivy/src/index/inverted_index_plugin.rs#L185-L188)：`let table_size = compute_initial_table_size(ctx.memory_budget_in_bytes)?;`、`ctx: IndexingContext::new(table_size)`。
- [`compute_initial_table_size` 的上界](/D:/opensource-repos/search/tantivy/src/index/inverted_index_plugin.rs#L48-L52)：`let table_memory_upper_bound = per_thread_memory_budget / 3; (10..20) // We cap it at 2^19 = 512K capacity.`。
- [从 `postings` 模块导出](/D:/opensource-repos/search/tantivy/src/postings/mod.rs#L5-L27)：`mod indexing_context;`、`pub(crate) use self::indexing_context::IndexingContext;`。

## 参考

- [Tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/postings/indexing_context.rs` 及 `src/index/inverted_index_plugin.rs`，本页所有符号的出处。
- [Rust `Default` trait 文档](https://doc.rust-lang.org/std/default/trait.Default.html)：本页只用它确认「`::default()` 给出一个「默认值」」。

## 与主核 / AI 的关系

这一页是 Tantivy 倒排索引构建时的暂存结构 `IndexingContext`：三个字段（词项哈希表、内存区、路径映射）。 `new(table_size)` 只给哈希表容量、另两样用默认；`mem_usage` 只把前两样的用量相加。需要记住三条边界——`mem_usage` 不含第三项、结构与方法都是 `pub(crate)`、以及 `table_size` 不是自己定的而是由 `compute_initial_table_size(内存预算)` 算出。
