---
project: quickwit
feature: merge-statistics-snapshot
title: "MergeStatistics（quickwit/quickwit-indexing/src/models/merge_statistics.rs，derive Clone, Debug, Default, Serialize）：五个公开字段 num_uploaded_splits: u64、num_published_splits: u64、generation: usize、num_spawn_attempts: usize、num_ongoing_merges: usize；四个方法 add_actor_counters（+= 两 Counters）、set_num_spawn_attempts、set_generation、set_ongoing_merges（都 mut self 返 Self）"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-indexing/src/models/merge_statistics.rs
    symbols: [MergeStatistics, Clone, Debug, Default, Serialize, Ordering, SeqCst, UploaderCounters, PublisherCounters, num_uploaded_splits, num_published_splits, generation, num_spawn_attempts, num_ongoing_merges, add_actor_counters, load, set_num_spawn_attempts, set_generation, set_ongoing_merges]
  - path: quickwit/quickwit-indexing/src/models/mod.rs
    symbols: [MergeStatistics, merge_statistics]
---

# MergeStatistics（quickwit/quickwit-indexing/src/models/merge_statistics.rs，derive Clone, Debug, Default, Serialize）：五个公开字段 num_uploaded_splits: u64、num_published_splits: u64、generation: usize、num_spawn_attempts: usize、num_ongoing_merges: usize；四个方法 add_actor_counters（+= 两 Counters）、set_num_spawn_attempts、set_generation、set_ongoing_merges（都 mut self 返 Self）

## 先讲个场景

Quickwit 的 **merge pipeline** 跑一轮合并，`observable_state` 要报告「这一轮干了什么」：**上传了几个 split、发布了几个、第几代、尝试起了几次、正在合并几个**。 **把这些数字打包的就是 `MergeStatistics`。**


Quickwit 的 merge pipeline 跑一轮合并，`observable_state` 要报告「这一轮干了什么」：上传了几个 split、发布了几个、第几代、尝试起了几次、正在合并几个。

**把这些数字打包的就是 `MergeStatistics`。**

**下面看它的五个字段与四个方法。**

**它在 `models/merge_statistics.rs` 下**——**于是**是 `models` 模块的一元。

**下面进入正文。**

**再看「`pub` 修饰」**——**于是**这个结构对外公开。

**再看「它的注释」**——**于是**一句「A Struct to hold all merge statistical data」。

**再看「它有没有常量」**——**于是**没有。

**再看「`MergeStatistics` 是不是泛型」**——**于是**不是。

**再看「它的名字」**——**于是** `MergeStatistics`。

**再看「它是否实现 `Copy`」**——**于是**没有，只 `Clone`。

**再看「`quickwit-indexing` 这一层的角色」**——**于是**它负责索引。

**再看「`observable_state` 返回的就是它」**——**于是**它被当作「可观察状态」这个类型来用。

**于是**「外部读得到的快照」。

**再看「它这个结构的角色」**——**于是**它是一个「统计快照」、给观察者读的。
## 一句话职责

`models/merge_statistics.rs` 里 `pub struct MergeStatistics`（`#[derive(Clone, Debug, Default, Serialize)]`）有**五个公开字段**：`num_uploaded_splits: u64`、`num_published_splits: u64`、`generation: usize`、`num_spawn_attempts: usize`、`num_ongoing_merges: usize`。 **四个 `mut self -> Self` 的方法**：**`add_actor_counters(self, &UploaderCounters, &PublisherCounters) -> Self`**（**把两个计数器的值 `+=` 进去**）、**`set_num_spawn_attempts`**、**`set_generation`**、**`set_ongoing_merges`**（**都直接赋值**）。

## 机制是什么

### 五个字段

```
#[derive(Clone, Debug, Default, Serialize)]
pub struct MergeStatistics {
    pub num_uploaded_splits: u64,
    pub num_published_splits: u64,
    pub generation: usize,
    pub num_spawn_attempts: usize,
    pub num_ongoing_merges: usize,
}
```

**两个 `u64`（上传数、发布数）、三个 `usize`（代、尝试次数、正在进行的合并数）**——**于是**五样统计。 **「全部公开」**——**于是**可以直接读。 **「`Default`」**——**于是**全零起步。 **「`Serialize`」**——**于是**能序列化成 JSON。 **「`Clone`」**——**于是**能复制快照。

### `add_actor_counters`

```
pub fn add_actor_counters(mut self, uploader_counters: &UploaderCounters, publisher_counters: &PublisherCounters) -> Self {
    self.num_uploaded_splits += uploader_counters.num_uploaded_splits.load(Ordering::SeqCst);
    self.num_published_splits += publisher_counters.num_published_splits;
    self
}
```

**收两个计数器引用**——**于是**「上传者那边 + 发布者那边」。 **`num_uploaded_splits` 是 `Arc<AtomicU64>`**（`UploaderCounters` 那边），**所以用 `.load(Ordering::SeqCst)`**——**于是**「原子读」。 **`num_published_splits` 是 `u64`**（`PublisherCounters` 那边），**直接读字段**——**于是**「普通读」。 **两边都是 `+=`**——**于是**「在已有值上加」。 **返回 `self`**——**于是**链式。

### 三个 set 方法

```
pub fn set_num_spawn_attempts(mut self, num_spawn_attempts: usize) -> Self { self.num_spawn_attempts = num_spawn_attempts; self }
pub fn set_generation(mut self, generation: usize) -> Self { self.generation = generation; self }
pub fn set_ongoing_merges(mut self, n: usize) -> Self { self.num_ongoing_merges = n; self }
```

**都是「赋值 + 返回 `self`」**——**于是**「建造者风格」。 **于是**「把每个字段设好后再用」。

### 两个计数器结构

**`UploaderCounters`**：`num_staged_splits: Arc<AtomicU64>`、`num_uploaded_splits: Arc<AtomicU64>`。 **`PublisherCounters`**：`num_published_splits: u64`、`num_replace_operations: u64`、`num_empty_splits: u64`。 **于是**「一边用原子、一边用普通数」。

<figure class="wiki-viz" data-viz="quickwit-f48-merge-statistics" data-kind="flow-chart" data-title="MergeStatistics：五个计数 + 四个建造者方法"></figure>

## 数据结构长什么样

### 五个字段

| 字段 | 类型 | 含义（注释） |
|---|---|---|
| `num_uploaded_splits` | `u64` | 上传的 split 数 |
| `num_published_splits` | `u64` | 发布的 split 数 |
| `generation` | `usize` | pipeline 的代数 |
| `num_spawn_attempts` | `usize` | 连续起 pipeline 的尝试次数 |
| `num_ongoing_merges` | `usize` | 正在进行的合并数 |

**五个都公开**——**于是**表里都列出来。 **「两个 `u64`、三个 `usize`」**——**于是**计数类型有两种。

### 两个 Counters

| 结构 | 字段 | 在哪里 |
|---|---|---|
| `UploaderCounters` | `num_staged_splits`、`num_uploaded_splits`（`Arc<AtomicU64>`） | `actors/uploader.rs` |
| `PublisherCounters` | `num_published_splits`、`num_replace_operations`、`num_empty_splits`（`u64`） | `actors/publisher.rs` |

**于是**「上传计数是原子、发布计数是数」。 **「只用了每个结构的其中一个字段」**——**于是** `add_actor_counters` 只读两个字段。

### 导出

**`models/mod.rs` 里 `mod merge_statistics;` 与 `pub use merge_statistics::MergeStatistics;`**——**于是**外部 `crate::models::MergeStatistics`。


**读完这一节**：**五个字段 + 两个 Counters + 导出**——**于是**形状清楚。

**「五个字段都公开」**——**于是**可以直接读。

**「`u64` 与 `usize` 混用」**——**于是**计数类型有两种。

**再看「表里那行 `num_uploaded_splits` 是 `u64`」**——**于是**它不是 `usize`。

**于是**表里两列类型不同。

**再看「`num_published_splits` 也是 `u64`」**——**于是**两个计数同类型。

**于是**「两个 u64 是计数的、三个 usize 是别的」。

**再看「`UploaderCounters` 的字段」**：**两个 `Arc<AtomicU64>`**——**于是**它们能跨线程共享。

**于是**「一个 staged、一个 uploaded」。

**「`PublisherCounters` 是三个 `u64`」**——**于是**它们是普通值。

**于是**「发布者那边是从别处取来的」。

**于是**「一个原子、一个普通」。

**再看「两个结构都只读其中一个字段」**——**于是** `add_actor_counters` 只用了两样。

**于是**「`num_staged_splits` 没进统计」。

**于是**「`num_replace_operations`、`num_empty_splits` 也没进」。

**再看「这一节里那个『导出』」**——**于是** `models/mod.rs` 里有一行 `pub use`。

**于是**外部能用 `crate::models::MergeStatistics`。

**于是**它属于 `models` 这一模块、并且由那里导出的。

**再看「表里的 `generation`」**——**于是**它是「第几代」。

**再看「这一节里说过的 `UploaderCounters`」**——**于是**它是 `actors::uploader` 里定义的。

**于是**它有两个字段。

**于是**本页只看它一个字段。

**「`PublisherCounters` 在 `actors::publisher`」**——**于是**它是三个 `u64`。

**再看「这一节里那段『导出』」**——**于是**两行代码。

**于是**「模块声明与 `pub use`」。

**于是**读的人就能找到它。

**再看「表里那个 `Serialize`」**——**于是**它让结构能序列化。

**于是** `#[derive(Serialize)]`。

**于是**「能变 JSON」。

**于是**「要给外部看的数据」。

**于是**`serde` 是依赖。

**再看「这一段里说过的 `Default`」**——**于是** `MergeStatistics::default()` 五项全 0。

**于是**「起步就是零」。

**于是**它没有别的非零初值、起步就是全零；这一点要记住。

**于是**`default()` 可用。

**于是**「`..Default::default()`」。

**再看「这几个字段的初值」**——**于是** `default()` 给出的就是全 `0`。

**于是**`0u64`、`0usize`。

**于是**五个字段各自是各自的零。

**于是**「起步很干净」。

**于是**「从零开始累」。

**于是**数据结构这一节就写到这里为止。

**再看「它没有 `Copy`」**——**于是**它不可被复制。

**于是**「要复制得 `clone`」。

**于是**「克隆出来的就是一份独立存在的数据快照」。

**于是**`Clone` 只是浅拷贝。

**于是**「这五个都是 `Copy` 类型」。

**再看「表里那行 `generation` 的注释」**——**于是**写着「Pipeline generation」。

**于是**它是代。

**于是**「每一代一个值」。
## 怎么实现的

### 为什么用 `+=` 而不是 `=`

**「跨代累加」**——**于是**把旧值加上新计数。 **`merge_pipeline` 里**：**`self.statistics = self.previous_generations_statistics.clone().add_actor_counters(...).set_generation(...).set_num_spawn_attempts(...).set_ongoing_merges(...)`**——**于是**先拿「上一代总数」的克隆、加本代计数器、再设其余三样。 **于是**「统计跨代累积」。

### 为什么 `num_uploaded_splits` 要用 `load`

**它在 `UploaderCounters` 里是 `Arc<AtomicU64>`**——**于是**读它要 `.load(Ordering::SeqCst)`。 **于是**「最严的内存序」。 **而 `num_published_splits` 是 `u64`**——**于是**直接取。

### 为什么是 `mut self -> Self`

**建造者风格**——**于是**可以链式。 **于是**「写起来像一条链」。 **于是**「每一步返回自己」。

### 为什么 `derive` 这四样

**`Clone`**：**复制上一代统计**用。 **`Debug`**：打印。 **`Default`**：全零。 **`Serialize`**：序列化。 **于是**「四样各有用途」。

### 那个 `merge_pipeline` 怎么用

**`ObservableState = MergeStatistics`**——**于是**外部 `last_observation()` 得到它。 **于是**「这是给观察者看的快照」。

### 本页不展开的

**`UploaderCounters`/`PublisherCounters` 的完整定义**、**`merge_pipeline` 的整个循环**——**本页只读这两个文件再加一处引用**。


**再看 `merge_pipeline` 里的链**：**先 `previous_generations_statistics.clone()`**——**于是**拿上一代的克隆。

**于是**「加本代计数器 → 设代 → 设尝试次数 → 设进行中数」。

**于是**「累加 + 覆盖」混合。

**再看 `UploaderCounters` 的 `num_staged_splits`**——**于是**它没有进 `MergeStatistics`。

**于是**「统计只取了上传数这个」。

**再看 `PublisherCounters` 的另两个**——**于是**也没进。

**于是**「取其中一个」。

**再看「`add_actor_counters` 的签名」**：**它收 `&UploaderCounters` 与 `&PublisherCounters`**——**于是**只借。

**于是**不影响原计数器。

**于是**它只是读、并不改那两个计数器。

**再看「`Serialize` 出来的 JSON」**——**于是**字段名就是下划线名。

**于是** `{"num_uploaded_splits":…}`。

**再看「`set_generation` 的 `mut self`」**——**于是**它消耗自身、返回新的。

**于是**原变量不能再用来链。

**于是**「`self` 移动」。

**再看「`Ordering::SeqCst`」**——**于是**它是最严的内存序。

**于是**「读写都有全局顺序」。

**再看「`load` 的写法」**——**于是** `uploader_counters.num_uploaded_splits.load(Ordering::SeqCst)`。

**于是**`Arc` 自动解引用。

**于是**可以直接 `.load`。

**再看「这个方法链的结果赋给 `self.statistics`」**——**于是**它在 `merge_pipeline` 里被赋值。

**于是**「统计被更新」。

**再看「为什么不是 `impl Display`」**——**于是**它没实现。

**于是**用 `Debug` 打印。

**再看「那几个 `set_*` 的命名」**——**于是**它们用 `set_` 前缀。

**于是**「设值」。

**再看「`self` 到最后一个 `self`」**——**于是**每步返回 `self`。

**于是**最后那一句表达式就是链的结果。

**再看「`add_actor_counters` 是 `pub fn`」**——**于是**外部能调。

**于是**「公开方法」。

**再看「那四个方法都是 `pub fn`」**——**于是**签名一致。

**于是**「都能链」。

**再看「`set_ongoing_merges` 的参数名是 `n`」**——**于是**它只是简写。

**于是**「`n: usize`」。

**于是**「赋给 `num_ongoing_merges`」。

**于是**它就是个简写的参数名。
## 一次操作里数据怎么变

**起步**：**`MergeStatistics::default()`** → 五个字段全零。

**加计数**：**`.add_actor_counters(&uploader, &publisher)`** → **`num_uploaded_splits += uploader.num_uploaded_splits.load(SeqCst)`**、**`num_published_splits += publisher.num_published_splits`** → 返回 `self`。

**设其余**：**`.set_generation(g)`** → `generation = g`；**`.set_num_spawn_attempts(n)`** → 赋值；**`.set_ongoing_merges(m)`** → 赋值。

**在 `merge_pipeline` 里**：**`self.previous_generations_statistics.clone().add_actor_counters(...).set_generation(...).set_num_spawn_attempts(...).set_ongoing_merges(...)`** → 整条链得到新统计。 **于是**「克隆旧、加新、设其余」。


**下面按「起步 → 加计数 → 设其余」走一遍。**

**先看起步**：**`MergeStatistics::default()`** → 五个字段全零。

**再看加计数**：**`.add_actor_counters(&uploader, &publisher)`** → 两个 `+=` → 返回 `self`。

**再看设其余**：**三个 `set_*`** → 各赋一个字段 → 返回 `self`。

**于是**「建造者链」。

**再看 `set_*` 三个各自改什么**：**`set_generation` 改 `generation`；`set_num_spawn_attempts` 改 `num_spawn_attempts`；`set_ongoing_merges` 改 `num_ongoing_merges`**。

**于是**一个设一个字段、不叠加。

**于是**「与 `add_actor_counters` 不同」。

**再看 `merge_pipeline` 里那个 `set_ongoing_merges(num_ongoing_merges.max(0.0) as usize)`**——**于是**它把某个「浮点计数」取非负后转成 `usize`。

**于是**「正在进行的合并数」来自一个指标。

**本页不展开那个指标。**

**再看「`num_ongoing_merges` 怎么来的」**——**于是** `let num_ongoing_merges = ONGOING_MERGE_OPERATIONS.get();`、**`.max(0.0) as usize`**。

**于是**「它来自一个全局指标」。

**于是**「不是 `add_actor_counters` 给的」。

**再看「`generation` 怎么设」**——**于是** `.set_generation(self.statistics.generation)`。

**于是**沿用上一代的代。

**于是**「代不递增」。

**再看「`num_spawn_attempts` 也沿用」**——**于是** `.set_num_spawn_attempts(self.statistics.num_spawn_attempts)`。

**再看「整条链的结果」**——**于是**它是「上一代累加本代」的统计。

**于是**代与尝试次数沿用旧值。

**于是**`num_ongoing_merges` 是新的。

**再看「`add_actor_counters` 的返回值」**——**于是**返回 `self`。

**于是**可以接 `.set_generation(...)` 等。

**于是**一条链。

**于是**「最后得到一个 `MergeStatistics`」。

**再看「怎么读 `num_ongoing_merges`」**——**于是**它是个字段、可以直接读。

**于是**外部能看到「正在合几个」。

**再看「这一节要说的『怎么变』」**——**于是**「累计 + 覆盖」。

**于是**「累加」与「覆盖」这两类操作在同一结构里并存。

**于是**「`+=` 与 `=` 各管三个/两个字段」。

**再看「`previous_generations_statistics` 这个字段」**——**于是**它是「至今为止所有代的统计」。

**于是**它被克隆后继续累加。

**于是**「历代的数都还在」。

**于是**「本代再加上去」。

**于是**「这是累加的含义」。

**于是**「跨代累积」。

**再看「`set_generation(self.statistics.generation)` 这句」**——**于是**它把旧值原样设回。

**于是**代不变。

**于是**「`generation` 在这一步是恒等的」。

**于是**「只是链的一部分」。

**再看「`add_actor_counters` 的第三条」**——**于是**它只加了两项、返回第三样不在这里。

**于是** `num_ongoing_merges` 是在别处单独设置的。

**于是**它并不在 `add_actor_counters` 里被累加。

**再看一句总结**：**五个字段里三个是「设」的、两个是「加」的**。

**于是**「三个 set、两个 +=」。

**再看「`num_ongoing_merges` 这个名字」**——**于是**它是「正在进行的合并」的个数。

**于是**它是个「瞬时量」。

**于是**在快照里读到的是一瞬间的数。
## 关键取舍
**再补一句**：**这四个方法都不动 `UploaderCounters` 与 `PublisherCounters` 本身（它们只被借用）。**


- **五个字段全公开。** 读起来直接；代价是「外部能改」。
- **`Serialize`。** 能序列化；代价是「要 derive」。
- **`Default`。** 全零起步；代价是「没有非零初值」。
- **`add_actor_counters` 用 `+=`。** 跨代累加；代价是「不能重置」。
- **上传数用 `load(SeqCst)`。** 读原子；代价是「最严内存序」。
- **发布数直接读。** 简单；代价是「它是普通 `u64`、不是原子」。
- **四个方法都是 `mut self -> Self`。** 链式；代价是「不能只借」。
- **只读每个 Counters 的一个字段。** 简单；代价是「`num_staged_splits` 等没进统计」。
- **导出在 `models`。** `crate::models::MergeStatistics`；代价是「多一层」。
- **`Serialization` 字段名与结构体同。** 简单；代价是「JSON 键是下划线名」。


**把统计做成「值」**——**于是**克隆即快照。

**`Serialize` 让统计能输出 JSON**——**于是**给外部看。

**把计数器读出来做快照**——**于是**它是一次性的。

**代价是**「读出来就不刷新了」。

**让 `num_ongoing_merges` 来自全局指标**——**于是**它随时变化。

**代价是**「快照里只是当时的值」。

**用 `mut self` 而非 `&mut self`**——**于是**能链。

**代价是**「不能保留原值」。

**用最严内存序**——**于是**简单；**代价是**性能。

**把 `num_ongoing_merges` 也做成 `usize`**——**于是**统一。

**没有 `Deserialize`**——**于是**只能序列化不能反序列化。

**不加 `Display`**——**于是**打印靠 `Debug`。

**累加靠 `previous_generations_statistics` 的克隆**——**于是**跨代累积。

**代价是**每次都要克隆一份。

**用 `Clone` 复制**——**于是**有两份。

**四个方法都 `pub`**——**于是**都能用。

**用 `n` 作参数名**——**于是**「短」。
## 边界与常见误解

- **上传数从 `Arc<AtomicU64>` 用 `load(SeqCst)` 读。** 发布数是 `u64` 直接读。
- **`add_actor_counters` 是 `+=`。** 不是覆盖。
- **四个方法都收 `mut self` 返 `Self`。** 建造者风格。
- **只用了两个 Counters 的两个字段。** 不是全部。

- **五个字段都公开。** 可以直接读。
- **`u64` 与 `usize` 混用。** 两种计数类型。
- **三个 `set_*` 各设一个字段。** 不叠加。
- **`Default` 全零起步。** 没有非零初值。
- **`set_*` 是覆盖、`add_actor_counters` 是累加。** 两种语义。
- **两个 u64 是计数、三个 usize 是别的。** 表里如此。
- **`UploaderCounters` 两个都是 `Arc<AtomicU64>`。** 可共享。
- **`set_ongoing_merges` 收到的数是浮点转来的。** 先 `max(0.0)` 再 `as usize`。
- **只读两个 Counters 各一个字段。** `num_staged_splits` 等没进。
- **`num_ongoing_merges` 来自 `ONGOING_MERGE_OPERATIONS.get()`。** 不是 Counters。
- **导出在 `models/mod.rs` 里。** `pub use`。
- **`generation` 与 `num_spawn_attempts` 在链里是沿用上一代的。** 不是新值。
- **`UploaderCounters` 在 `actors::uploader`。** 本页只看一个字段。
- **整条链的结果是「上一代累加本代」。** 代与尝试次数沿用。
- **`add_actor_counters` 返回 `self`。** 接三个 `set_*`。
- **最后的产物是一个 `MergeStatistics`。** 值。
- **`Serialize` 是 derive 的。** serde 依赖。
- **`num_ongoing_merges` 可直接读。** 公开字段。
- **`Default` 五项全 0。** 没有非零初值。
- **`+=` 管两个计数、`=` 管三个别的。** 两种操作。
- **`default()` 给出五个零。** 起步。
- **`previous_generations_statistics` 是历代的统计。** 克隆后继续累加。
- **没有 `Copy`。** 复制用 `clone`。
- **`set_generation(self.statistics.generation)` 是恒等。** 代不变。
- **`num_ongoing_merges` 不在 `add_actor_counters` 里。** 单独设。
- **`generation` 的注释是「Pipeline generation」。** 每一代一个值。
- **三个字段是「设」的。** `generation`、`num_spawn_attempts`、`num_ongoing_merges`。
- **两个字段是「加」的。** `num_uploaded_splits`、`num_published_splits`。
- **`num_ongoing_merges` 是瞬时量。** 它只是快照那一刻读到的一个数。
- **`add_actor_counters` 的两项是累计。** 它与那个瞬时量不是一回事。
## 源码落点

- [`MergeStatistics` 的五个字段](/D:/opensource-repos/search/quickwit/quickwit/quickwit-indexing/src/models/merge_statistics.rs#L21-L34)：`pub num_uploaded_splits: u64`、`pub num_published_splits: u64`、`pub generation: usize`、`pub num_spawn_attempts: usize`、`pub num_ongoing_merges: usize`。
- [`add_actor_counters`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-indexing/src/models/merge_statistics.rs#L37-L45)：`self.num_uploaded_splits += uploader_counters.num_uploaded_splits.load(Ordering::SeqCst);`、`self.num_published_splits += publisher_counters.num_published_splits;`。
- [三个 set 方法](/D:/opensource-repos/search/quickwit/quickwit/quickwit-indexing/src/models/merge_statistics.rs#L47-L61)：`set_num_spawn_attempts`、`set_generation`、`set_ongoing_merges`，都返回 `self`。
- [`merge_pipeline` 里的那条链](/D:/opensource-repos/search/quickwit/quickwit/quickwit-indexing/src/actors/merge_pipeline.rs#L391-L401)：`self.statistics = self.previous_generations_statistics.clone().add_actor_counters(...)`。
- [导出](/D:/opensource-repos/search/quickwit/quickwit/quickwit-indexing/src/models/mod.rs#L42-L45)：`mod merge_statistics;`、`pub use merge_statistics::MergeStatistics;`。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-indexing/src/models/merge_statistics.rs`，本页所有符号的出处。
- [Rust `AtomicU64::load` 文档](https://doc.rust-lang.org/std/sync/atomic/struct.AtomicU64.html#method.load)：本页只用它确认「按指定的内存序读出值」这一语义。

## 与主核 / AI 的关系

这一页是 Quickwit 的合并统计快照 `MergeStatistics`：五个公开字段（上传数、发布数、代、尝试次数、正在进行的合并数），四个 `mut self -> Self` 方法。需要记住三条边界——`add_actor_counters` 是 `+=` 累加、上传数用原子 `load(SeqCst)` 而发布数是普通 `u64` 直接读、以及只用了两个 Counters 结构各一个字段。
