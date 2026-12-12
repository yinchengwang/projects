---
project: pgmq
feature: message-record-j-s-o-n-b
title: message_record 与 JSONB 消息信封
page_type: feature
schema_version: 2
refs:
  - path: pgmq-extension/sql/pgmq.sql
    symbols: [message_record, send, read, pop, set_vt]
  - path: pgmq-extension/sql/pgmq--0.25.0--0.26.0.sql
    symbols: [message_record]
  - path: pgmq-extension/sql/pgmq--1.4.5--1.5.0.sql
    symbols: [headers]
  - path: pgmq-rs/src/types/mod.rs
    symbols: [Message, EMPTY_HEADERS, VT_DEFAULT]
  - path: pgmq-rs/src/queue/sql.rs
    symbols: [READ, POP, SET_VT]
  - path: pgmq-rs/src/queue/diesel/sql.rs
    symbols: [PgMessage, pgmq_send]
---

# message_record 与 JSONB 消息信封

## 先讲个场景

你往队列里塞一条最普通的消息：

```sql
SELECT pgmq.send('orders', '{"id": 7, "total": 120.50}');
```

返回 `1`。接着把它从表里捞出来，看到的不是业务字段，而是一个信封：

```text
 msg_id | read_ct |        enqueued_at         | last_read_at |            vt             |          message           | headers
--------+---------+----------------------------+--------------+---------------------------+----------------------------+---------
      1 |       0 | 2026-12-12 09:00:00.482+08  |              | 2026-12-12 09:00:00.482+08| {"id": 7, "total": 120.50} |
```

再读一次，`read_ct` 变 1、`last_read_at` 有值、`vt` 被推到未来 30 秒，`message` 一个字节都没动。归档之后还是这七个字段，只是搬到了另一张表。

换成 Rust 客户端，同一个信封换了一副面孔：`msg.msg_id` 是 `i64`、`msg.read_ct` 是 `i32`、`msg.vt` 是 `DateTime<Utc>`、`msg.last_read_at` 是 `Option<DateTime<Utc>>`、`msg.message` 是你自己那个结构体、`msg.headers` 是 `Option<serde_json::Value>`。七个字段一个不少，可空性却只对上了四列。

这七个字段合起来就是 `pgmq.message_record` 复合类型，也是 Rust 侧 `pgmq::Message<T, H>` 结构体。理解它的关键不在"列有哪些"——那是上一页的事——而在三个更具体的问题：**为什么一个队列记录要同时装标量和 JSONB 两段**、**写进去的 JSON 和读出来的 JSON 为什么可能长得不一样**、**为什么同一个形状要在 SQL 与 Rust 里各写一遍而且没有任何一处能自动发现另一处改了**。这一页回答这三个问题，顺带解释 `headers` 为什么不是"备注栏"而是一个有约定键的旁路通道，以及为什么"没传 headers"这件事在 SQL 与 Rust 两侧各有两种不同的表达。

## 一句话职责

`pgmq.message_record` 定义 pgmq 对"一条消息"的公开形状：三个时间戳标量（`enqueued_at`、`last_read_at`、`vt`）、两个计数值（`msg_id`、`read_ct`）、两段 JSONB（`message`、`headers`），字段顺序即契约；它是所有 `read*` / `pop` / `set_vt` 函数的返回类型，也是 Rust 客户端 `Message<T, H>` 结构体与 Diesel `PgMessage` 记录类型的唯一来源，而这两段 JSONB 由 PostgreSQL 的 `jsonb` 二进制格式承载，写入时被规范化、读出时被反序列化成调用方指定的类型。

## 机制是什么

### 它解决什么

pgmq 的定位是"Postgres 里的表 + 一组函数"，那么"一条消息"必须在 SQL 层有一个名字，否则每个函数都要自己写一份 `RETURNS TABLE(...)` 列清单，改一次就要改十几处。复合类型就是这个名字：`RETURNS SETOF pgmq.message_record` 一句话，十来个函数的返回形状就绑在一起了。

除此之外它还解决三个具体问题：

1. **让"信封"与"负载"共用一次网络往返。** 如果负载单独存一张表，读一条消息要 join，而 join 在 `FOR UPDATE SKIP LOCKED` 的路径上会引入额外的锁与顺序问题。压进同一行之后，`read` 是一条 UPDATE、`RETURNING` 一次就带回全部七字段。
2. **让负载的类型由调用方决定，而形状由数据库决定。** 数据库只知道"这是 JSONB"，不知道里面是订单还是日志；Rust 侧用 `Message<T, H>` 的两个泛型参数把"我知道它是什么"这件事补上，而 `msg_id`、`read_ct`、`vt` 这些信封字段永远是固定类型。
3. **给"元数据"一个不必改表就能用的位置。** FIFO 分组键 `x-pgmq-group` 没有单独建列，而是住在 `headers` 里。老队列不需要 `ALTER TABLE` 就能启用分组读——代价是这个键没有类型、没有约束、也没有默认值。

### 它不解决什么

- **不做负载校验。** `message` 与 `headers` 都是可空 `JSONB`，没有 `CHECK`、没有 schema 校验、没有 JSON Schema 支持。`send('q', 'null')` 会成功，读出来是一个合法的 JSONB 标量 `null`。
- **不保证读回来与写进去逐字节相同。** `jsonb` 是解析后的二进制格式：空白被丢弃、重复键只留最后一个、对象键重排、数字按 `numeric` 存。想保留原始文本只有 `json` 类型一条路，而 pgmq 用的是 `jsonb`。
- **不保证 `message` 的类型稳定。** 同一个队列里可以同时存在对象、数组、字符串、数字、`null` 五种形态的消息。取消息的一端如果用 `Message<MyStruct>`，碰到一条标量消息就是解码失败——数据库不会拦，客户端会报错。
- **不记录负载之外的身份信息。** 信封里没有 `producer_id`、没有 `trace_id`、没有 `content_type`。想传这些只能塞进 `headers`，而 `headers` 没有约定 schema。
- **不保证 Rust 与 SQL 两侧的字段顺序一致。** 两份是手写的，只有 Rust 侧那两份（结构体与 Diesel 记录类型）之间由编译器保证顺序，SQL 侧那份没有任何东西核对。

### 上下游是谁

- **上游**：`pgmq.send` / `send_batch` 的 INSERT 只写三列（`vt`、`message`、`headers`），其余四列由 identity 与默认值填。Rust 客户端在调用前用 `serde_json::to_value` 把任意 `Serialize` 类型编成 `serde_json::Value`，再交给驱动绑成 JSONB。
- **下游**：`read` / `read_grouped` / `read_grouped_head` / `read_grouped_rr` / 各自的 `_with_poll` 版本 / `pop` / `set_vt` 全部 `RETURNS SETOF pgmq.message_record`，且 `RETURNING` 里写的是同一串七列。归档路径把七列搬进 `a_<name>`，归档表比它多一个 `archived_at`。
- **邻居**：Rust 侧 `Message<T = serde_json::Value, H = serde_json::Value>`、Diesel 的 `PgMessage` 记录类型、`queue/sql.rs` 里那串 `SELECT msg_id, read_ct, ...` 常量。三份副本 + SQL 类型定义 = 四份，任何一份改了都不会让另外三份红。

<figure class="wiki-viz" data-viz="message-record-fields" data-kind="struct-layout" data-title="message_record 的七字段：类型、可空性、谁写它、Rust 侧对应什么"></figure>

## 数据结构长什么样

### 七字段：类型与可空性

`CREATE TYPE pgmq.message_record` 的正文只有七行，逐字抄下来是这样：

| 序号 | 字段 | 类型 | SQL 可空 | Rust 类型 | 谁写 |
|---|---|---|---|---|---|
| 1 | `msg_id` | `BIGINT` | 是（类型层）/ 列上 NOT NULL | `i64` | identity 序列 |
| 2 | `read_ct` | `INTEGER` | 是 / 列上 NOT NULL | `i32` | `read*` 自增 |
| 3 | `enqueued_at` | `TIMESTAMPTZ` | 是 / 列上 NOT NULL | `DateTime<Utc>` | 默认值 `now()` |
| 4 | `last_read_at` | `TIMESTAMPTZ` | 是 / 列上**可空** | `Option<DateTime<Utc>>` | `read*` |
| 5 | `vt` | `TIMESTAMPTZ` | 是 / 列上 NOT NULL | `DateTime<Utc>` | `send` 与 `read*` |
| 6 | `message` | `JSONB` | 是 / 列上**可空** | `T`（非 Option） | `send` / `send_batch` |
| 7 | `headers` | `JSONB` | 是 / 列上**可空** | `Option<H>` | `send` / `send_batch` |

注意第三列与第四列的区别：**复合类型的字段全部可空，可空性是表列上的约束，不是类型上的**。这一点经常被读反——`pgmq.message_record` 里 `msg_id` 没有 `NOT NULL`，因为 PostgreSQL 的复合类型语法根本不支持字段级 `NOT NULL`。真正的非空约束在 `q_<name>` 表上，而 `RETURNS SETOF pgmq.message_record` 的函数返回的是"按类型逐字段赋值"的结果，与表上的约束没有直接关系。

第四、第五列（Rust 类型）里最值得盯的是 `message: T` 与 `headers: Option<H>` 这一对不对称：SQL 里两列都可空，Rust 里一个非 Option 一个是 Option。

### 三个标量回答"何时"，两段 JSONB 承载"什么"

把七字段按语义分组，只有两组：

**信封（五个标量）**：`msg_id` 是身份，`read_ct` 是投递次数，`enqueued_at` / `last_read_at` / `vt` 是三个时刻。这五个值的共同点是——它们都不是应用给的，全部由数据库产生或在数据库里被改写。调用方唯一能影响的是 `vt` 的初值（通过 `send` 的 `delay` 参数）。

**负载（两段 JSONB）**：`message` 是业务数据，`headers` 是业务元数据。这两段是应用给的，数据库只做"存进去、原样取出"（原样指逻辑等价，不指字节相同）。

这个分组不是修辞：`read` 的 UPDATE 语句只碰信封的其中三列（`last_read_at`、`vt`、`read_ct`），`message` 与 `headers` 在 SET 子句里根本不出现。所以一条 1 MB 的消息被读一次，写下去的只是三个标量的新值——大 JSONB 不会因为"更新租约"而被重写。物理层还有一层保障：超过约 2 KB 的 JSONB 会被 TOAST 到行外的附属表，而 UPDATE 不修改某个 TOAST 列时，新版本行直接复用旧的 TOAST 指针，不会把整段负载重写一遍。

<figure class="wiki-viz" data-viz="envelope-segments" data-kind="array-segments" data-title="一条消息里五个标量与两段 JSONB 的分段，以及 read 会改写哪一段"></figure>

### message 与 headers 的分工是约定，不是约束

数据库层面这两列完全对称：同类型、同可空性、同无索引。差别全部来自函数怎么用它们。

`message` 被三处代码读过：`read` 与 `read_with_poll` 的 `conditional` 过滤用 `message @> %2$L`；归档与 `pop` 把它原样带走；Rust 侧把它反序列化成 `T`。也就是说 **`message` 是唯一能被"按内容查询"的列**——而且只有 `@>` 一种算子。

`headers` 被一处代码读过：`read_grouped*` 家族用 `headers->>'x-pgmq-group'` 取分组键，取不到就 `COALESCE` 成 `'_default_fifo_group'`。除此之外没有任何函数看 `headers` 的内容，它就是一个随消息走的旁路载荷。

两侧的索引状况也不对称：`create_fifo_index` 会给 `headers` 建一个 GIN 索引，而 `message` 上一辈子没有 pgmq 建的索引。所以"按消息内容过滤"这条路在大队列上是全表扫，"按分组键排序"那条路有索引兜底（能不能用上是另一回事，见"边界与常见误解"）。

### Rust 侧把这份形状抄了第二遍，而且抄出了不对称

`pgmq-rs/src/types/mod.rs` 的 `Message<T = serde_json::Value, H = serde_json::Value>` 七字段与 SQL 类型同序同名，但做了三处 SQL 类型做不到的事：

1. **用泛型把"负载是什么"参数化。** 默认两个参数都是 `serde_json::Value`，也就是说 `Message` 与 `Message<Value, Value>` 是同一个类型——不写泛型时不需要任何额外声明。
2. **用 `Option` 表达可空性。** `last_read_at: Option<DateTime<Utc>>` 与 `headers: Option<H>` 是两处 `Option`；`message: T` 不是。
3. **用属性把解码提示交给驱动。** `message` 上标 `#[cfg_attr(feature = "sqlx", sqlx(json))]`，`headers` 上标 `sqlx(json(nullable))`——后者是给 sqlx 解码器看的一句话："这个 json 列可能是 SQL NULL，别按非空解码"。

Diesel 那条路更直接：`queue/diesel/sql.rs` 里把返回类型声明成一个七元组 `Record<(BigInt, Integer, Timestamptz, Nullable<Timestamptz>, Timestamptz, Jsonb, Nullable<Jsonb>)>`，然后手写 `FromSql` 把这个元组转成 `Message<T, H>`。注意元组里 `message` 是裸 `Jsonb`（非 Nullable），`headers` 是 `Nullable<Jsonb>`——**Diesel 路径比 sqlx 路径更早地、更硬地把"message 不能是 SQL NULL"这件事写进了类型**。

<figure class="wiki-viz" data-viz="headers-group-routing" data-kind="graph-relate" data-title="headers->>'x-pgmq-group' 到 FIFO 分组的指向：为什么分组键不建列"></figure>

## 怎么实现的

### 第一步：类型出生于 0.26.0，落地时只有五个字段

`pgmq.message_record` 不是一开始就七个字段。`pgmq--0.25.0--0.26.0.sql` 里那次 `CREATE TYPE` 只有 `msg_id`、`read_ct`、`enqueued_at`、`vt`、`message` 五个，那一版迁移的注释写的是"Adding message record type, required for the functions"——它是为了把返回类型从 pgrx 生成的 schema 里挪出来、让纯 PL/pgSQL 实现也能返回结构化结果才被创建的。

`headers` 是 1.5.0 那一轮补进来的，`last_read_at` 是 1.10.0 那一轮补进来的。两次走的是**两条不同的 DDL 路线**，这一点决定了它们今天的位置：

`pgmq--1.4.5--1.5.0.sql` 里那句是 `ALTER TYPE pgmq.message_record ADD ATTRIBUTE headers JSONB;`——复合类型可以在**末尾追加**字段，不需要重建。于是 `headers` 落在第七位，也就是最后一列。同一轮里对着每个已存在的 `q_` 与 `a_` 表执行 `ALTER TABLE ... ADD COLUMN headers JSONB`，类型与表同时长出一列。

`pgmq--1.9.0--1.10.0.sql` 走的是另一条路：`DROP TYPE IF EXISTS pgmq.message_record CASCADE` 然后整段重建，因为 `last_read_at` 要插在 `enqueued_at` 与 `vt` **之间**——`ADD ATTRIBUTE` 只能追加、不能插入，想改中间的位置就必须重建类型，并用 `CASCADE` 把依赖它的那些函数一起带走。

这两条路线的差别解释了为什么今天七字段的列序是"追加的 `headers` 在末尾、插入的 `last_read_at` 在中间"：不是设计时排好的顺序，而是两次迁移各自能力的产物。

类型定义上方那两行注释是这一页最重要的一句话：改字段顺序是 breaking change，Rust Diesel 客户端期待固定顺序。它不是警告读者别改，而是在解释"为什么这个类型一旦发布就没有退路"。

### 第二步：Rust 侧手写同一份顺序，编译器只看得见其中两份

四份副本的分布是这样的：

| 副本 | 位置 | 谁保证它与别的副本一致 |
|---|---|---|
| 表列序 | `create_*` 的 `CREATE TABLE` | 无 |
| 复合类型字段序 | `CREATE TYPE pgmq.message_record` | 无（`DROP TYPE ... CASCADE` 只是让改动可见） |
| Rust SQL 常量 | `queue/sql.rs` 里的 `READ` / `POP` / `SET_VT` / `READ_GROUPED*` | 无 |
| Rust 结构体 | `types/mod.rs` 的 `Message` | 与 Diesel 的 `PgMessage` 元组由编译器对齐 |

值得说明的是第三份：那些常量字符串里的列清单不是可有可无的装饰。`SELECT msg_id, read_ct, enqueued_at, last_read_at, vt, message, headers FROM pgmq.read(...)` 之所以要显式列名而不是 `SELECT *`，是因为 `sqlx::FromRow` 按**列名**取值，而 Diesel 的 `PgMessage` 按**位置**解码。两种解码方式走同一串常量，于是这串常量同时扮演了"列名清单"和"列序清单"两个角色——`SELECT *` 会让位置解码在列序变化时静默错位，显式列名至少把错误推迟到"名字对不上"这一步。

### 第三步：send 只写三列，两段 JSONB 由 serde_json 现编

SQL 侧真正的 `send` 实现只有一条 INSERT：`INSERT INTO pgmq.%I (vt, message, headers) VALUES ($2, $1, $3) RETURNING msg_id`。参数顺序是 `$1 = msg`、`$2 = delay`、`$3 = headers`——注意实参与列序不同序，靠位置对应。

Rust 侧在这条语句之前加了一层编解码：`serde_json::to_value(message)?` 与 `serde_json::to_value(headers)?`。这一步把任意 `Serialize` 类型压成 `serde_json::Value`，再交给驱动绑成 JSONB。也就是说 **`message` 列里最终存的是"经过一次 serde 序列化的结果"，而不是调用方原始的内存布局**。派生宏给结构体加 `#[serde(rename_all = "camelCase")]`、`#[serde(skip_serializing_if = ...)]`、`#[serde(tag = "type")]` 这些属性，全部在这一步生效，数据库完全不知情。

批量路径 `_send_batch` 用的是 `INSERT ... SELECT $2, unnest($1), unnest(coalesce($3, ARRAY[]::jsonb[]))`。`coalesce` 那半句是为了让"不传 headers"成为一种合法输入：`headers` 参数为 NULL 时 `coalesce` 成空数组，`unnest` 出零行，多参数 `unnest` 会把短的那一列按 NULL 补齐——于是整批消息的 `headers` 都是 SQL NULL。

### 第四步：EMPTY_HEADERS 是一个常量，用来吃掉 Option 的语法噪音

Rust 侧的 `send_batch` 签名是 `headers: Option<impl IntoIterator<Item = H>>`。想表达"这批不带 headers"就得写 `Option::<[(); 0]>::None`——一个类型标注都写不利索的表达式。`types/mod.rs` 给出的答案是：

```text
pub const EMPTY_HEADERS: Option<[(); 0]> = None;
```

它没有任何运行时语义，纯粹是把那个难看的类型标注封成一个名字。之所以能用 `[(); 0]`（长度为零的单元数组）而不是 `()`，是因为 `Option<HI>` 要求 `HI: IntoIterator<Item = H>`，而 `[(); 0]` 天然满足"能迭代、元素类型是 `()`"。

这条链路的另一半在 `util.rs`：`serialize_optional_list` 对 `None` 直接返回 `None`，对 `Some(list)` 则把每个元素 `serde_json::to_value` 后返回 `Some(Vec<Value>)`。所以"不传"与"传一个空列表"在 Rust 侧是两种不同的输入，落到 SQL 层也对应两种不同的东西：`NULL::jsonb[]` 与 `ARRAY[]::jsonb[]`。

### 第五步：read 的 RETURNING 列清单是信封的第四个真源

`read` 的 UPDATE 里那句 `RETURNING` 抄了七列全名，顺序与类型定义一致。`pop` 的 `DELETE ... RETURNING` 与 `set_vt` 的 `UPDATE ... RETURNING` 也一样。四个函数（`read`、`read_grouped*`、`pop`、`set_vt`）的返回形状因此是同一句话的四个副本。

有一个例外值得单独记：`archive` 的 `RETURNING` 与 `INSERT` 列清单用的是 `msg_id, vt, read_ct, enqueued_at, last_read_at, message, headers`——`vt` 写在 `read_ct` 前面。这**不**影响正确性，因为两份清单同名同序、靠名字对齐；但它说明"信封的列序"在归档路径上本来就被打乱过，任何"按位置从 `RETURNING` 里取第 N 列"的用法都会在归档路径上拿到 `vt` 而不是 `read_ct`。

### 第六步：conditional 过滤走 @>，而且只看 message

`read` 的第 4 个参数 `conditional JSONB DEFAULT '{}'` 是套在子查询 SELECT 里的一个条件：

```sql
WHERE vt <= clock_timestamp() AND CASE
    WHEN %L != '{}'::jsonb THEN (message @> %2$L)::integer
    ELSE 1
END = 1
```

三个细节。

第一，`%L != '{}'::jsonb` 是一道"空条件短路"：调用方不传过滤（默认 `{}`）时，`CASE` 直接走 `ELSE 1`，`@>` 根本不执行。没有这道短路，默认过滤会变成"静默丢掉所有非对象消息"——`message @> '{}'::jsonb` 对对象恒真（空对象是任何对象的子集），对数组与标量则恒假。

第二，`@>` 的语义按 JSON 形态分三种：对象对对象是键值子集、数组对数组是元素包含、标量只有相等才成立。所以 `conditional => '{"id": 7}'` 匹配的是"对象里至少有 `id: 7` 这个键值对"，不要求 `message` 恰好等于它。

第三，这条过滤只作用于 `message`，不作用于 `headers`。想按 headers 过滤没有 SQL 入口，只能用 `read_grouped*` 家族那套隐式分组键。

## 一次操作里数据怎么变

拿一条消息走完 `send` → `read` → `set_vt` → `pop`，队列 `orders` 里只有这一条：

| 步 | 动作 | `msg_id` | `read_ct` | `enqueued_at` | `last_read_at` | `vt` | `message` | `headers` |
|---|---|---|---|---|---|---|---|---|
| 0 | `send('orders', '{"id":7}')` | 1（序列） | 0（默认） | T0（`now()`） | NULL | T0（`clock_timestamp()`） | `{"id":7}` | NULL |
| 1 | `read('orders', vt => 30, qty => 1)` | 1 | 1 | T0（不动） | T1 | T1+30s | 原样 | 原样 |
| 2 | `set_vt('orders', 1, 300)` | 1 | 1（不动） | T0 | T1（不动） | T1+300s | 原样 | 原样 |
| 3 | `pop('orders', 1)` | 返回该行后消失 | 1 | T0 | T1 | T1+300s | 原样 | 原样 |

压成三句话。

**入队只填两个字段。** `send` 的 INSERT 列清单是 `(vt, message, headers)`，`msg_id` 由序列给、`read_ct` 由默认值给、`enqueued_at` 由 `now()` 给、`last_read_at` 留在 NULL。注意 `vt` 用的是 `clock_timestamp()`（墙钟），`enqueued_at` 用的是 `now()`（事务开始时刻），两者在同一语句里可能差几微秒——这是上一页讲过的两个时间函数的分工，在信封上表现为两个相邻字段常常不同值。

**读取只改三个标量。** `read` 的 SET 子句是 `last_read_at = clock_timestamp()`、`vt = clock_timestamp() + interval`、`read_ct = read_ct + 1`。`message` 与 `headers` 不在 SET 里，所以它们的值原样保留——包括 TOAST 指针。

**`set_vt` 只改一个标量，`pop` 一个都不改。** `set_vt` 的 UPDATE 只有 `SET vt = $1`；`pop` 是 `DELETE ... RETURNING`，返回的行是删之前的样子——`read_ct` 不会因为"被 pop 了"再加一，`vt` 也不会被推到未来。

顺带看第 0 步的两个时间戳：`enqueued_at` 是 T0，来自列默认值 `now()`；`vt` 也是 T0，来自 `send` 里显式传的 `clock_timestamp()`。两个函数在同一个事务里取时刻，前者是事务开始时刻、后者是语句执行时刻，所以它们在同一行上**几乎**相等但通常不逐微秒相等。这个细节决定了 `metrics` 里同一个事务入队的一批消息年龄完全相同（都看 `enqueued_at`），而它们的可见时刻可以彼此差别很小（都看各自的 `vt`）。

### 为什么 pop 返回的 read_ct 不是零

`pop` 的语义是"读即删"，但它并不走 `read` 的 UPDATE，所以 `read_ct` 保留的是**这条消息被 `read` 过几次**的历史，而不是"被 pop 过一次"这个事实。一条从未被 `read` 过的消息被 `pop` 出来，`read_ct` 是 0、`last_read_at` 是 NULL——信封上看不出它被 pop 过。

这是 pop 与 read 在信封语义上的唯一分歧：`read` 会把自己这次消费记进信封，`pop` 不会。所以用 `read_ct` 做"投递次数"统计时，走 pop 的那条路径是盲区。

另一个副作用是 `last_read_at`：pop 出来的消息如果从未被 read 过，这一列仍是 NULL；即使被 read 过，也不会有"被 pop 的时刻"。于是"这条消息最后一次被谁动过"在信封上完全没有记录——pop 是一次不留痕的删除。想把 pop 也纳入审计，只能用归档代替 pop，或者自己在 pop 之前先 `read` 一次（那样会多一次 UPDATE，也多一次 read_ct 自增）。

### 为什么 set_vt 能把 vt 推到未来，却不动 read_ct

`set_vt` 是"续租"原语：消费者处理超时了，把租约再往后推一段。它只写 `vt` 一列，因为其余六列都不该因为"续租"而改变——尤其是 `read_ct`，如果续租也自增，一次处理中多次续租会把投递次数刷虚，基于 `read_ct` 的死信判定就会提前触发。

`set_vt` 有四个重载（单条 / 批量 × 绝对时间戳 / 秒数），最终都落到同一条 `UPDATE pgmq.%I SET vt = $1 WHERE msg_id = ... RETURNING <七列>`；秒数版本在 SQL 层先算 `clock_timestamp() + make_interval(secs => vt)` 再交给时间戳版本，所以"相对"只是语法糖，落库的永远是绝对值。

## 关键取舍

### 取舍一：信封与负载压在同一行，而不是拆成两张表

放弃的是"状态变更不碰负载行"的理想——每次 `read` 都会产生一个包含全部七列的新行版本（PostgreSQL 的 MVCC 是整行复制）。一条 1 MB 的消息被读 100 次，理论上会产生 100 个行版本。

换来的是读取路径只有一条语句、不需要 join、不需要两阶段提交，并且 `FOR UPDATE SKIP LOCKED` 锁的粒度就是"这一条消息"本身。真正的救场是 TOAST：大 JSONB 被挪到行外的附属表，行版本里只留一个 18 字节左右的指针，UPDATE 不碰该列时旧指针被复用，所以"1 MB 消息读 100 次"实际复制的只有指针加五个标量。代价是这套优化对**小**消息不生效——小于 TOAST 阈值的负载会被逐字节复制。

### 取舍二：用 jsonb 而不是 json，放弃"读回来与写进去逐字节相同"

放弃的是负载的原始文本保真。`jsonb` 在写入时就解析成二进制树，于是空白被丢弃、对象键按"长度优先、再按字节序"重排、重复键只保留最后一个、数字统一按 `numeric` 存（`1e2` 读出来是 `100`）。任何"把消息体当字符串签名/校验和"的用法都会在 pgmq 上失败。

换来的是 `@>`、`?`、`->` 这些算子和 GIN 索引全部可用，以及更紧凑的存储与更快的比较。对队列来说这是划算的交易：消息体几乎从不被当作字符串整体比较，而被当作结构化数据过滤。

### 取舍三：headers 是自由 JSONB，分组键只是其中一个约定键

放弃的是"分组键有类型、有默认值、有索引列"的待遇。`x-pgmq-group` 住在 JSONB 里，于是它可以是数字、可以是对象、可以缺失、可以大小写不同；写入方打个错字（`x-pgmq-groups`）不会有任何报错，只会让这条消息掉进默认分组。

换来的是**零迁移**：一个早就存在的队列，不 `ALTER TABLE`、不重建索引，直接开始发带 `x-pgmq-group` 的消息就能用 `read_grouped`。对一个已经在生产里跑着几十亿行的队列，这个性质比"分组键有强类型"值钱得多。

### 取舍四：Rust 侧 `message` 非 Option，把数据库允许的事在客户端禁掉

放弃的是两侧可空性的一致。SQL 里 `message` 可空，Rust 里 `message: T` 不可空——一条 `message` 为 SQL NULL 的消息在数据库层完全合法，但 Diesel 的 `PgMessage` 把它声明成裸 `Jsonb`、sqlx 的 `Message` 把它声明成 `T`，两条路都解不出来。

换来的是应用代码里少一层 `Option` 解包：绝大多数消息确实有负载，让每一次 `msg.message.foo` 都写成 `msg.message.unwrap().foo` 是把边界情况泄漏到主路径。代价是"NULL 负载"这个数据库允许的状态在客户端变成了运行时错误，只能靠使用方自己守——不要 `send` NULL，或者用能容忍 NULL 的客户端。

## 边界与常见误解

**误解一：以为 `pgmq.message_record` 的字段有 `NOT NULL`。** 复合类型语法不支持字段级非空约束，七个字段在类型层面全部可空。非空是 `q_<name>` 表列上的事；`RETURNS SETOF pgmq.message_record` 的函数可以把 `last_read_at` 返回成 NULL，这完全合法。

**误解二：以为读出来的 `message` 与写进去的文本逐字节相同。** `jsonb` 写入即解析：`{"a": 1, "b": 2}` 读出来键序可能变、空白全部消失；`{"a": 1, "a": 2}` 读出来只剩 `{"a": 2}`；`1e2` 读出来是 `100`。想保留原始文本，pgmq 没有提供路径——两列都是 `jsonb`，不是 `json`。

**误解三：以为 `headers IS NULL` 与 `headers = 'null'::jsonb` 是同一件事。** 前者是"列值缺失"，后者是"一个只含 `null` 标量的 JSON 文档"。SQL 侧两条空值来源不同：2 参数的 `send` 重载显式传 `NULL::jsonb`；Rust 侧走 `serde_json::to_value(Option::<&()>::None)`，得到一个 `Value::Null`。这两条路写进列里的东西不一定相同，所以"没传 headers"读回来在 Rust 侧是不是 `None`，取决于驱动把 `Value::Null` 编成了 SQL NULL 还是 JSON 文档 `null`——写断言之前先确认自己走的是哪条路。

**误解四：以为 `conditional` 过滤能按 `headers` 走。** `read` 的 `conditional` 只出现在 `message @> ...` 一处，与 `headers` 完全无关。想按 headers 内容过滤只能自己写 SQL，或者用 `read_grouped*` 那套隐式分组键。

**误解五：以为 `create_fifo_index` 建的 GIN 索引能加速 `read_grouped*`。** GIN 的默认 `jsonb_ops` 操作符类支持的是 `@>`、`?`、`?|`、`?&` 这一族；而 `read_grouped*` 用的是 `headers->>'x-pgmq-group'`——提取文本再相等比较，不在这个操作符类里，规划器用不上那个索引。它在别的路径（比如自己写 `headers @> '{"x-pgmq-group":"g1"}'`）才有用。

**误解六：以为 `read_ct` 是"投递次数"。** 它只统计 `read*` 系列的自增，`pop` 不会让它加一。而且任何直接 `UPDATE pgmq.q_x SET read_ct = 5` 的手工操作都能让它与真实投递历史脱钩——数据库没有触发器维护这一列。

**误解七：以为同一个队列里所有 `message` 都是同一个类型。** 数据库层面没有任何东西拦着 `send('q', '{"a":1}')` 之后再来一条 `send('q', '[1,2,3]')`。Rust 侧 `Message<MyStruct>` 碰到数组那条会解码失败，而 `Message<serde_json::Value>` 两条都能读——这就是为什么泛型默认值是 `serde_json::Value`。

**误解八：以为 `Message<T, H>` 可以用结构体字面量构造。** 它标了 `#[non_exhaustive]`，下游 crate 不能写 `Message { msg_id: 1, ... }`，也不能用 `Message { .. }` 语法把它补全。信封的形状属于库而不属于使用方：只有数据库返回的实例是合法的，测试里想造一个只能靠自定义 `Deserialize` 或从队列真读一条。

**误解九：以为 `archive` 之后信封形状不变。** 归档表多一列 `archived_at` 且插在 `last_read_at` 与 `vt` 之间，所以八列不是七字段的超集——它是错位的八列。`SELECT * FROM pgmq.a_x` 结果的前七列与 `message_record` 对不上（第六列是 `vt`，第七列是 `message`），任何按位置映射的客户端都要为归档单独定义一次。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pgmq-extension/sql/pgmq.sql` | `message_record` | 七字段复合类型，字段序即契约，注释声明改序是 breaking change |
| `pgmq-extension/sql/pgmq.sql` | `send` | 唯一写 `(vt, message, headers)` 三列的地方；六个重载都归到同一个实现 |
| `pgmq-extension/sql/pgmq.sql` | `read` | `conditional` 的 `@>` 过滤、只改三个标量的 UPDATE、七列 RETURNING |
| `pgmq-extension/sql/pgmq.sql` | `pop` / `set_vt` | 信封的另外两条出口：一个不改任何标量直接删，一个只改 `vt` |
| `pgmq-extension/sql/pgmq--0.25.0--0.26.0.sql` | `message_record` | 类型落地时只有五个字段，`headers` 与 `last_read_at` 是后续两次追加 |
| `pgmq-rs/src/types/mod.rs` | `Message` | Rust 侧七字段结构体，`message: T` 与 `headers: Option<H>` 的不对称在此 |
| `pgmq-rs/src/types/mod.rs` | `EMPTY_HEADERS` | `Option<[(); 0]>::None` 常量，吃掉"不传 headers"的类型噪音 |
| `pgmq-rs/src/types/mod.rs` | `VT_DEFAULT` | `vt` 的客户端默认值 30 秒，与列上"无默认值"是两回事 |
| `pgmq-rs/src/queue/sql.rs` | `READ` / `POP` / `SET_VT` | 七列列清单在 Rust 侧的第二份副本，同时服务按名与按位两种解码 |
| `pgmq-rs/src/queue/diesel/sql.rs` | `PgMessage` | Diesel 的七元组记录类型，`message` 裸 `Jsonb`、`headers` `Nullable<Jsonb>` |
| `pgmq-rs/src/queue/diesel/sql.rs` | `pgmq_send` | Diesel 侧 `send` 的函数声明：三个标量参数 + 两个 `Jsonb` 参数 |
| `pgmq-rs/src/queue/macros.rs` | `serialize_list` / `to_value` | 任意 `Serialize` 类型编成 `serde_json::Value` 再绑成 JSONB 的那一步 |

## 参考

- [pgmq 官方仓库](https://github.com/tembo-io/pgmq)：`message_record` 类型与所有返回它的函数都在 `pgmq-extension/sql/pgmq.sql` 一个文件里。
- [pgmq 文档：消息与可见性超时](https://tembo.io/pgmq/)：信封里三个时间戳各自的语义，以及 `vt` 与租约的关系。
- [PostgreSQL 复合类型](https://www.postgresql.org/docs/current/rowtypes.html)：复合类型不支持字段级 `NOT NULL`，以及 `RETURNS SETOF` 与表列约束无关。
- [PostgreSQL JSON 类型](https://www.postgresql.org/docs/current/datatype-json.html)：`json` 与 `jsonb` 的差别（空白、键序、重复键、`numeric`）以及 `jsonb` 的规范化规则。
- [PostgreSQL JSON 函数与操作符](https://www.postgresql.org/docs/current/functions-json.html)：`@>` 与 `->>` 的语义，以及哪些算子能被 GIN 的 `jsonb_ops` 加速。
- [PostgreSQL TOAST](https://www.postgresql.org/docs/current/storage-toast.html)：超阈值列被移出行外，以及 UPDATE 未修改该列时复用旧 TOAST 指针——本文"读一次不重写负载"的依据。

## 与主核 / AI 的关系

主核里没有"消息队列"这一类对象，但有大量"一条记录同时装结构化元数据与不透明负载"的场景（向量索引的元数据、检索结果的原始文档、agent 的工具调用记录）。对照 pgmq 的信封设计，四条工程启示：

1. **给"不透明负载"配一段带约定键的旁路元数据，而不是让它去挤独立列。** `message` 存业务数据、`headers` 存路由与分组这类"系统需要看但应用自由填"的信息，两者的分界线是"有没有函数会读它"。这条线一旦画清，新增一种路由需求就不必改表——`x-pgmq-group` 就是这么加进来的。反过来，把每个新元数据都做成独立列，表会随着功能长胖，而多数列在多数队列上是 NULL。
2. **形状一旦跨语言复制，就必须有"变更脚本"这个概念。** 同一份七字段存在于 DDL、复合类型、Rust SQL 常量、Rust 结构体，四处手写、没有自动校验。pgmq 的应对是升级脚本里那段 `DROP TYPE ... CASCADE` 加重建——它不是历史包袱，而是多副本契约的必然成本。任何把结构复制到两种语言的系统，第一天就该把"结构变更脚本"当一等公民。
3. **可空性要用来说明语义，不要用来图省事。** `last_read_at` 的 NULL 是"从未读过"这个事实，必须被处理；`message` 的可空只是"pgmq 选择不校验负载"，于是 Rust 侧干脆用非 Option 把它禁掉。同样是可空，一个必须写 `CASE`，一个可以直接断言不存在——把这两种情况分开，能省掉大量"这个 NULL 到底什么意思"的注释。
4. **让负载的"读回来"允许与"写进去"不同构，但要写进文档。** `jsonb` 的规范化让消息体读回来不再逐字节等于写进去，换来了算子与索引。这类"逻辑等价但物理不同构"的约定，必须在文档第一屏说清，否则总会有人拿消息体做校验和。对 agent 的执行记录同理：序列化后的工具参数会被 JSON 库重排、丢精度、丢重复键，任何"用原始 JSON 字符串做幂等键"的设计都会在某个边界上崩掉。
