---
project: quickwit
feature: split-stream-and-postgres-metrics
title: "一个借着自己字段的流：用自动生成的自引用结构把「查询 + 连接池」捆成一个可推进的流；以及一组延迟初始化的计数器与四种连接池标尺"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-metastore/src/metastore/postgres/split_stream.rs
    symbols: [SplitStream, self_referencing, pub_extras, connection_pool, sql, inner, borrows, covariant, poll_next, with_inner_mut, Stream, TrackedPool, BoxStream]
  - path: quickwit/quickwit-metastore/src/metastore/postgres/metrics.rs
    symbols: [MetastoreKind, Primary, ReadReplica, as_str, DEFERRED_MIGRATIONS_APPLY, ACQUIRE_CONNECTIONS, ACTIVE_CONNECTIONS, IDLE_CONNECTIONS, MAX_CONNECTIONS, LazyCounter, LazyGauge, lazy_counter, lazy_gauge]
  - path: quickwit/quickwit-metastore/src/error.rs
    symbols: [MetastoreResolverError, InvalidConfig, InvalidUri, UnsupportedBackend, Initialization, MetastoreError]
  - path: quickwit/quickwit-metastore/src/metastore/postgres/mod.rs
    symbols: [QW_POSTGRES_SKIP_MIGRATIONS_ENV_KEY, QW_POSTGRES_SKIP_MIGRATION_LOCKING_ENV_KEY, QW_POSTGRES_SKIP_DEFERRED_MIGRATIONS_ENV_KEY, QW_POSTGRES_READ_ONLY_ENV_KEY, PostgresqlMetastore, PostgresqlMetastoreFactory]
---

# 一个借着自己字段的流：用自动生成的自引用结构把「查询 + 连接池」捆成一个可推进的流；以及一组延迟初始化的计数器与四种连接池标尺

## 先讲个场景

从 Postgres 里把一个查询的结果当**流**读出来：需要一个活的连接池、一句 SQL、以及那个「正在读」的游标。**而那个游标是从前两者造出来的**——**它借它们。**

在 Rust 里「借自己内部的字段」是不允许的：**结构一被移动，借用的地址就失效。** 于是需要一个自引用结构。

另外一组是「连接池的四个标尺」与一个「延迟迁移的计数」。


第二层麻烦是**「流式读结果」**：一次查询会返回很多行，全读进内存不合适。

第三层是**「这些失败怎么分类」**：配置错、URI 错、后端不支持、以及连接失败。

**一个结构、一组指标、一份错误分类。**

**本页只写这两处，不碰 d01 已讲的迁移与环境变量。**

**两个都不长，但都卡在「借」上。**

**一个要借用、一个要分类。**

**一个靠宏、一个靠模板串。**

**两处都短。**

**下面逐一看。**

**三处都要看清楚。**
## 一句话职责

`SplitStream<T>` 有一个 `connection_pool: TrackedPool<Postgres>`、一个 `sql: String`、以及一个 `#[borrows(connection_pool, sql)] inner: BoxStream<'this, ...>`；整个结构由 `#[self_referencing(pub_extras)]` 生成构造与访问器。`metrics.rs` 里一个 `MetastoreKind` 两值枚举与五个 `lazy_counter`/`lazy_gauge` 静态量。

## 机制是什么

### 自引用结构的三个字段

```
#[self_referencing(pub_extras)]
pub struct SplitStream<T> {
    connection_pool: TrackedPool<Postgres>,
    sql: String,
    #[borrows(connection_pool, sql)]
    #[covariant]
    inner: BoxStream<'this, Result<T, sqlx::Error>>,
}
```

**`#[borrows(connection_pool, sql)]` 那句是关键**：**它声明「这个字段借了前两个字段」。** 而 `'this` 是 `self_referencing` 宏引入的生命周期名——**它表示「这个结构自己活着的那段」。

**`#[covariant]` 说明「这个借用是协变的」**——**于是「活得长的流能当活得短的流用」。** 这条让类型更宽松（本页只确认它标在那里）。

**`pub_extras`** 让宏额外生成一些公开的构造/访问方法——**具体生成了哪些由宏决定，本页只能看到用到的两个**（`SplitStream::with_inner_mut` 与 `as_mut` 出现在下面的 `poll_next` 里）。

<figure class="wiki-viz" data-viz="quickwit-f33-split-stream-self-reference" data-kind="flow-chart" data-title="一个自引用的流：它借着自己内部的字段活"></figure>

<figure class="wiki-viz" data-viz="quickwit-f33-connection-gauges" data-kind="matrix-grid" data-title="四种连接标尺与一个按结果分的计数"></figure>

### `poll_next` 那一行里的三重包装

```
fn poll_next(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
    SplitStream::with_inner_mut(&mut self, |this| Pin::new(&mut this.as_mut()).poll_next(cx))
}
```

**拆开看有四层**：

| 层 | 作用 |
|---|---|
| `Pin<&mut Self>` | 承诺「这个结构不会被移动」 |
| `with_inner_mut(&mut self, ...)` | 借出内部那个流 |
| `Pin::new(&mut this.as_mut())` | 再把它固定住 |
| `.poll_next(cx)` | 真的推进一步 |

**`Pin` 出现在两处**：一次在方法签名上（`self: Pin<&mut Self>`）、一次在闭包里给内部流。**内层那次是必需的**——**因为「借出来的引用本身也不能被移动」**；`BoxStream` 是 `Box<dyn Stream>`，`Box` 里的东西地址稳定、于是 `Pin::new` 是安全的（若不允许，宏会拒绝）。

**`with_inner_mut` 的闭包参数 `this` 是一个「对内部流的可变借用」**——**而 `this.as_mut()` 又是「再取一层可变借用」**（因为 `this` 本身只是个引用包装）。

**这条「每一推都要借一次」是这个封装的代价**——**而它换来的东西是：外部只看到 `SplitStream<T>`，看不到三个字段之间的借用关系。**

### `MetastoreKind` 与 `as_str`

```
#[derive(Clone, Copy, Debug)]
pub(super) enum MetastoreKind { Primary, ReadReplica }
pub(super) fn as_str(self) -> &'static str {
    match self { Primary => "primary", ReadReplica => "read_replica" }
}
```

**两个变体、两个字符串**——**`as_str` 手写而不是用 `strum` 之类**。

**`&'static str` 的返回值说明「那个字符串不复制」**——**它直接引用常量池里的字面量。**

**`pub(super)` 说明它只在 `postgres` 模块内可见。**

### 五个延迟初始化的量

```
pub(super) static DEFERRED_MIGRATIONS_APPLY: LazyCounter = lazy_counter!(
    name: "deferred_migrations_apply_total",
    description: "Number of deferred PostgreSQL migration attempts, by result.",
    subsystem: "metastore",
);
```

**`lazy_counter!` 那个宏带三个字段**：`name`（对外暴露的指标名）、`description`（给人看的说明）、`subsystem`（归到哪个子系统）。

**「延迟」的意思是那个计数器在首次使用时才注册**——**于是「一个进程从没碰过延迟迁移」就不会在指标里多出一条。** **本页只按类型名 `LazyCounter`/`LazyGauge` 与宏名确认这一点；宏的实现不在这个文件里。**

**一个计数、四个标尺**：

| 量 | 类型 | 含义（取自 description） |
|---|---|---|
| `DEFERRED_MIGRATIONS_APPLY` | `LazyCounter` | 延迟迁移尝试次数，按结果分 |
| `ACQUIRE_CONNECTIONS` | `LazyGauge` | 正在获取的连接数 |
| `ACTIVE_CONNECTIONS` | `LazyGauge` | 活跃（使用中 + 空闲）连接数 |
| `IDLE_CONNECTIONS` | `LazyGauge` | 空闲连接数 |
| `MAX_CONNECTIONS` | `LazyGauge` | 池配置的最大连接数 |

**四个标尺都把 `subsystem` 写成 `"metastore"`**——**于是它们在一张子系统视图里归在一起。**

**注意 `ACTIVE_CONNECTIONS` 的定义是「使用中 + 空闲」**——**于是它与 `IDLE_CONNECTIONS` 有重叠、不是互斥的两个池。** **这条容易误读成「活跃 + 空闲 = 最大」，其实「活跃」本身就含了空闲。**


把这两层放在一起看，这一页的主题是**「一个结构怎么才装得下三样」**：自引用解决了「游标借前两者」、装箱解决了「地址与类型」。

`SplitStream` 的名字里有 `Split`——**它大概是「把一个分片列表查询切成一段段流出来」的那个流**，本页不展开那层业务含义。

`thiserror` 那条 `#[from]` 只用在第四个变体——**于是另三个不会从别的错误自动转。**
## 数据结构长什么样

### `MetastoreResolverError` 四个变体

| 变体 | 携带 | 消息模板 |
|---|---|---|
| `InvalidConfig` | `String` | `invalid metastore config: ...` |
| `InvalidUri` | `String` | `invalid metastore URI: ...` |
| `UnsupportedBackend` | `String` | `unsupported metastore backend: ...` |
| `Initialization` | `MetastoreError`（`#[from]`） | `failed to connect to metastore: ...` |

**前三个各带一个字符串**（说明哪里不对）；**第四个带另一个错误类型的转换**——`#[from]` 让 `?` 自动包装。

**第四个的注释写得最长**：「config 与 URI 都合法、也确实该由这个解析器处理，但它连不上后端」——**举例里给了连接错、凭证错、版本不兼容、第三方内部错。**

**于是这四个的分界是**：**前三个是「你给的东西不对」、第四个是「东西对但那边没接住」。**

### `postgres/mod.rs` 的四个环境变量常量

**四个 `&str` 常量**：`QW_POSTGRES_SKIP_MIGRATIONS`、`QW_POSTGRES_SKIP_MIGRATION_LOCKING`、`QW_POSTGRES_SKIP_DEFERRED_MIGRATIONS`、`QW_POSTGRES_READ_ONLY`。

**它们只是「环境变量名」**——**读它们的逻辑在 `options.rs`**（本页只确认这四个名字与它们的位置）。

**`mod.rs` 另外 `pub use` 了两个类型**（工厂与 `PostgresqlMetastore`），**其余九个模块都是私有的**。

### `SplitStream` 的泛型只有一个

`SplitStream<T>` 的 `T` 是「结果里装的类型」——**而错误类型固定是 `sqlx::Error`**。**于是「换错误类型」不可能：这条流只对 `sqlx` 的错。


### 三个类型各在哪个模块

`SplitStream` 是 `pub`、在 `split_stream` 模块里（而那个模块本身是私有的 `mod`）；`MetastoreKind` 与五个指标是 `pub(super)`；`MetastoreResolverError` 是 `pub`、在 crate 根的 `error` 模块。**三种可见性各对一种用途。**

### `TrackedPool` 与 `BoxStream` 各是什么

`TrackedPool<Postgres>` 是对 `sqlx` 连接池的一层包装（名字里有「被跟踪」）——**本页只确认 `SplitStream` 用它、不展开它的内部**（`pool.rs` 是另一处话题）。

`BoxStream` 是「装箱的流」的类型别名——**它带一个生命周期（这里就是 `this`）与元素类型。**

### `SplitStream` 的第一个字段是池、不是连接

**它持的是 `TrackedPool<Postgres>`、不是一条连接**——**于是「从池里借一条」发生在构造 `inner` 的那一刻。**

**`sql` 是 `String`（拥有）、`inner` 借它**——于是那个字符串必须活得比流长。

三个字段的次序不能换——**`inner` 必须在后两个之后。**

### 一个可见性对照

`mod split_stream;` 私有 → 里面那个 `pub struct SplitStream` 只有本模块内能看到。**这条「类型公开、模块私有」是 Rust 里常见的「内部类型」写法。**

**`inner` 的类型是「装箱的流」**——**于是它的具体实现在类型里看不见。**

**一句补充：`inner` 的借用关系由属性表达、不是由类型表达。**

### 一处补充：`T` 由调用方决定

`SplitStream` 的 `T` 是「每一行的类型」——**它由造它的那段代码定**（本页不展开造它的调用方）。**于是这个结构对「行是什么」不关心。**

**三个字段、三种角色。**

**它们的字段数分别是三与零。**



**这一节到此。**
## 怎么实现的

### 为什么要 `BoxStream` 而不是裸的流

`inner: BoxStream<'this, Result<T, sqlx::Error>>`——**`BoxStream` 是「装箱的流」**。**装箱有两个后果**：**一是它的地址稳定（于是能被 `Pin`）**、**二是它的类型被擦除**（`dyn Stream`、不带具体实现）。

**「类型擦除」正是自引用结构需要的**——**因为那个流的真实类型是 `sqlx` 内部的、本文件不该知道的东西。**

### `with_inner_mut` 是「借字段」的官方入口

**宏生成的访问器把「借出字段」这件事变成一次调用**——**于是 `poll_next` 里没有 `unsafe`、没有手写的指针。**

**这正是「用一条属性把不许的写法变成可以」的全部意义**：**自引用的安全性由宏一次性证明、调用点都是安全的。**


`MetastoreKind` 的 `Copy` 让 `as_str(self)` 按值收——**于是调用它不消耗原值。**

`error.rs` 里四个变体都带 `#[error("...")]` 一串模板——**于是 `Display` 由 `thiserror` 生成。**

`mod.rs` 里九个 `mod` 加两行 `pub use`——**公开面只有两个类型。**
## 一次操作里数据怎么变

构造一个 `SplitStream<String>`：先放 `connection_pool`、再放 `sql`；**然后在那两个都已固定在结构内的地址上造 `inner`**（`sql` 被执行、得到一个结果流）。**这三步的顺序是宏定的、外面看不到中间态。**

调用方拿它当一个 `Stream`：调 `poll_next` → `with_inner_mut` 借出 `inner` → 包 `Pin` → 推进一步 → 返回 `Poll::Ready(Some(...))` 或 `Poll::Pending`。**若返回 `Ready(None)`，流结束。**

再看指标：进程首次碰 `DEFERRED_MIGRATIONS_APPLY` → 那个延迟计数器被注册到指标系统 → 之后每次尝试都加一。**若一个进程只做只读从库的活、从不碰迁移**，那这条指标就永不出现。

再看错误：`InvalidUri("postgres://bad".to_string())` 的 `Display` 给出 `invalid metastore URI: postgres://bad`。若解析器尝试连接又失败、且那个失败是 `MetastoreError`：`?` 把它 `From` 成 `Initialization`——**`Display` 变成 `failed to connect to metastore: <里面那个错误的文本>。**

`MetastoreKind::ReadReplica.as_str()` → `"read_replica"`（下划线，不是连字符）。


第六条是「流被放掉」：`connection_pool` 与 `sql` 与 `inner` 一起被放掉——**析构顺序由宏保证**（自引用结构的「借的与被借的」必须一起放）。

第七条是「`poll_next` 反复被调」：每次借一次内部流、推进一步。**若前一次返回未就绪、后一次仍可继续。**

第八条是「持有 `SplitStream` 的那个结构自己也被挪动」：**外层可以挪、内层不许挪**——`Pin` 只保护内层。

第九条是「`SplitStream` 被放进一个盒子里」：盒子里的地址稳定 → `Pin::new` 成立。**这与那个 `inner` 的装箱是同一件事的两个层面。**

第十条是「指标名字里带 `_total`」：`deferred_migrations_apply_total` 那个后缀——**四个标尺都不带，只有那个计数带。**

第十一条是「四个连接标尺一起读」：`ACQUIRE` 正在借、`ACTIVE` 含空闲、`IDLE` 空闲、`MAX` 上限——**四者不在同一分母上**。

第十二条是「迁移尝试失败」：`DEFERRED_MIGRATIONS_APPLY` 加一，**那句 description 里说了「按结果分」**——于是同一条计数能被不同结果共用。

第十三条是「`InvalidConfig` 与 `InvalidUri` 都收到同一个串」：两个变体的消息模板不同——**于是「同一个输入」也能表示成两种不同的错。**

第十四条是「流返回一个错」：`Result<T, sqlx::Error>` 的那个 `Err` 被交给调用方——**它不是 `MetastoreResolverError`。**

第十五条是「同一句 SQL 造两条流」：每条流都借自己的那个 `sql`——**不同结构之间互不影响。**
## 关键取舍

- **自引用结构而不是「持有连接 + 每步重查」。** 一次构造、流式推进；代价是一个需要 `Pin` 的怪类型。
- **用宏而不是手写 `unsafe`。** 安全由宏证明；代价是多一个外部依赖（`ouroboros`）。
- **`inner` 装箱。** 地址稳定、类型擦除；代价是一次间接跳转与一层 `dyn`。
- **`covariant`。** 借用更宽松；代价是——协变意味着「可以缩短生命周期」，一旦搞错方向就是未定义行为（宏负责）。
- **每推一次借一次。** 简单；代价是一层闭包。
- **指标延迟初始化。** 没用到的指标不出现；代价是「首次注册」那一刻的一点点开销。
- **`as_str` 手写。** 不引第三方；代价是加一个变体要改两处。
- **错误分四个变体、只用 `String`。** 简单；代价是「哪里不对」只能靠那句文字。


八条取舍的共同背景是**这是 Rust 里一个不得不自引用的场景**：连接池的所有权与游标的借用天然冲突。
## 边界与常见误解

- **`ACTIVE_CONNECTIONS` 含空闲。** 不是「使用中」的互斥计数。
- **`SplitStream` 的错误类型固定为 `sqlx::Error`。** 不是泛型。
- **`inner` 借的是前两个字段。** 不是借 `self` 整体。
- **`Pin` 出现两次。** 签名上一次、内部流一次。
- **`as_str` 给的是下划线命名。** `read_replica`。
- **`Initialization` 的 `#[from]` 让 `?` 自动转。** 前三个不会。
- **四个环境变量名只在 `mod.rs` 里声明。** 读它们的不在这个文件。

- **`split_stream` 模块是私有的。** `SplitStream` 类型本身公开。
- **`TrackedPool` 的内部不在本页。** 只确认被用。
- **析构顺序由宏负责。** 自引用结构不能随便放。
- **`Pin` 只保护内层。** 外层结构可以挪。
- **只有计数带 `_total` 后缀。** 四个标尺不带。
- **四个标尺分母不同。** 不能直接相加。
- **那条计数按结果分。** 同一个名字下可以多种结果。
- **同一个输入可表示成两种错。** 模板不同。
- **`sql` 必须活得比流长。** 它是被借的。
- **流的错是 `sqlx::Error`。** 不是那个四变体的错误。
- **类型公开、模块私有。** 内部类型写法。
- **两条流互不影响。** 各自借自己的字段。
- **本页不展开迁移与环境变量。** 那是 d01 的内容。
- **借用关系由属性表达。** 类型里只看到一个装箱的流。
- **`BoxStream` 的实现在类型里看不见。** 类型擦除。
## 源码落点

- [`SplitStream` 的三个字段与两条属性](/D:/opensource-repos/search/quickwit/quickwit/quickwit-metastore/src/metastore/postgres/split_stream.rs#L17-L23)：`#[self_referencing(pub_extras)]`、`#[borrows(connection_pool, sql)]`、`#[covariant]`、`BoxStream<'this, ...>`。
- [`poll_next` 的四层包装](/D:/opensource-repos/search/quickwit/quickwit/quickwit-metastore/src/metastore/postgres/split_stream.rs#L26-L31)：`Pin<&mut Self>`、`SplitStream::with_inner_mut(&mut self, |this| Pin::new(&mut this.as_mut()).poll_next(cx))`。
- [`MetastoreKind` 与 `as_str`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-metastore/src/metastore/postgres/metrics.rs#L15-L27)：两变体、`"primary"` 与 `"read_replica"`、`&'static str`。
- [五个延迟初始化的量](/D:/opensource-repos/search/quickwit/quickwit/quickwit-metastore/src/metastore/postgres/metrics.rs#L29-L63)：`lazy_counter!` 的三个字段、四个 `lazy_gauge!` 与各自 description（含 `active (used + idle)` 那句）。
- [`MetastoreResolverError` 四个变体](/D:/opensource-repos/search/quickwit/quickwit/quickwit-metastore/src/error.rs#L18-L38)：四个 `#[error(...)]` 模板、`Initialization(#[from] MetastoreError)` 与那段长注释。
- [四个环境变量名与两个 `pub use`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-metastore/src/metastore/postgres/mod.rs#L14-L20)：`QW_POSTGRES_SKIP_MIGRATIONS` 等四个常量。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-metastore/src/` 下 `metastore/postgres/split_stream.rs`、`metastore/postgres/metrics.rs`、`error.rs`、`metastore/postgres/mod.rs`，本页所有符号的出处。
- [`std::pin` 文档](https://doc.rust-lang.org/std/pin/index.html)：本页只用它确认「`Pin` 表达的是『这份数据不会被移动』的承诺」这条语义。

## 与主核 / AI 的关系

这是 Rust 里两个相邻的小难题：一个「借自己字段的流」怎么用宏做成安全的，以及一组指标怎么延迟注册。需要记住的三条边界是——`ACTIVE_CONNECTIONS` 含空闲、`Pin` 在这个结构里出现两次、以及自引用让 `SplitStream` 不能被随便移动。把第一条当成「活跃与空闲相加等于最大连接数」，会把一个本就包含关系的一对当成两个不相交的量来算容量。
