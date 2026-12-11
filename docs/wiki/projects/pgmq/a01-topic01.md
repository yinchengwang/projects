---
project: pgmq
feature: topic01
title: 队列表与归档表的字段布局
page_type: feature
schema_version: 2
refs:
  - path: pgmq-extension/sql/pgmq.sql
    symbols: [create_non_partitioned, create_unlogged, create_partitioned, message_record, archive]
  - path: pgmq-extension/sql/pgmq--1.9.0--1.10.0.sql
    symbols: [last_read_at]
  - path: pgmq-extension/sql/pgmq--1.4.5--1.5.0.sql
    symbols: [headers]
  - path: pgmq-extension/sql/pgmq--0.21.0--0.22.0.sql
    symbols: [is_partitioned]
  - path: pgmq-rs/src/types/mod.rs
    symbols: [Message, VisibilityTimeoutOffset]
  - path: pgmq-rs/src/queue/sql.rs
    symbols: [READ, POP]
---

# 队列表与归档表的字段布局

## 先讲个场景

你按文档敲了一句 `SELECT pgmq.create('orders')`，然后在 psql 里补一句 `\d pgmq.q_orders`，屏幕上出现七列（下面按 `列名 | 类型 | 可空性 | 默认值` 排，其余省略）：

```text
 msg_id      | bigint                   | not null | generated always as identity
 read_ct     | integer                  | not null | 0
 enqueued_at | timestamp with time zone | not null | now()
 last_read_at| timestamp with time zone |          |
 vt          | timestamp with time zone | not null |
 message     | jsonb                    |          |
 headers     | jsonb                    |          |
```

同一个 `\d` 换到 `pgmq.a_orders`，变成八列，而且多出来的那一列不在末尾——它插在 `last_read_at` 与 `vt` 之间：

```text
 msg_id      | bigint                   | not null |
 read_ct     | integer                  | not null | 0
 enqueued_at | timestamp with time zone | not null | now()
 last_read_at| timestamp with time zone |          |
 archived_at | timestamp with time zone | not null | now()
 vt          | timestamp with time zone | not null |
 message     | jsonb                    |          |
 headers     | jsonb                    |          |
```

再看 `pgmq.meta`：四列，`queue_name` 上只有 `UNIQUE`，没有 `PRIMARY KEY`。

这三张表的字段布局不是随手写的，每一处不合直觉的地方都对应一个具体约束：`vt` 没有默认值，因为默认值会让延迟投递出现两个真源；`enqueued_at` 用的是 `now()` 而不是 `clock_timestamp()`，所以同一事务里入队的一批消息时间戳完全相同；`archived_at` 插在中间，因为它必须与 `message_record` 这个复合类型的字段序错开，逼着归档路径显式写列名清单；`meta` 没有主键，因为要嫁给 Diesel 那种"没有主键就不认表"的 ORM。看懂这七列、八列、四列为什么长这样，你就能解释后面所有页面的行为——为什么 `read` 只改三列、为什么 `archive` 不能 `SELECT *`、为什么按时间分区的归档表建不出主键、为什么监控里的 `total_messages` 来自一条序列而不是 `count(*)`。

## 一句话职责

`create_non_partitioned` / `create_unlogged` / `create_partitioned` 三个函数负责把"一个队列"物化成 `pgmq.q_<name>` 与 `pgmq.a_<name>` 两张普通 PostgreSQL 表，七个 / 八个列在同一行里同时承载消息负载（`message`、`headers`）、投递状态（`vt`、`read_ct`、`last_read_at`）与时间锚（`enqueued_at`、`archived_at`），并在 `pgmq.meta` 里登记一条四列的形态记录；字段顺序与可空性就是 `message_record` 复合类型与 Rust `Message` 结构体的物理契约。

## 机制是什么

### 它解决什么

pgmq 不是独立队列服务，它把自己定义成"Postgres 里的表 + 一组 SQL 函数"。这个选择一旦定下，字段布局就必须同时回答四个问题：

1. **一条消息在队列里活着的这段时间，需要记住哪些状态？** 答案是四样：负载（`message`、`headers`）、剩余重试次数或可见时刻（`vt`）、被读过几次（`read_ct`）、最后一次被读的时刻（`last_read_at`）。前两样是业务数据，后三样是租约状态，它们必须在同一行里，否则"读一条消息"就要跨两张表加锁。
2. **哪些状态必须由数据库保证，不能靠应用自觉？** 可见性用"一个绝对时间戳"表达而不是"一个布尔位 + 一个计时器"，因为前者可以被并发事务、崩溃重启、消费者进程消失三种情况同时正确处理，后者每一个都要额外的心跳与清理。这就是 `vt` 非空且无默认值的全部理由：写入方必须显式声明"这条消息什么时候可以被再读"，没有"默认立即可见"这条后门。
3. **归档要保留什么？** 归档表复制全部七列（消息、租约、原始入队时间都在），再加一列 `archived_at`。加的不是"重试次数"也不是"归档者"，是一个时间锚：保留期策略、按时间分区、按时间清理全都只需要它。
4. **队列本身的元信息放哪？** 放 `pgmq.meta`：队列名、是否分区、是否 unlogged、创建时间。四个字段的形态标记决定了 `metrics`、`drop_queue`、`create_fifo_indexes_all` 这些遍历型函数要往哪张表上动刀。

### 它不解决什么

- **不做消息内容校验**。`message` 与 `headers` 都是 `JSONB`，都可空，没有任何 `CHECK` 约束。`send('q', NULL)` 会成功，插进去一行 `message` 为 NULL 的消息，`read` 照样能读出来。类型安全在 Rust 侧（`Message<T, H>` 的泛型）而不是数据库侧。
- **不记录消费者身份**。表里没有 `consumer_id`、没有 `locked_by`、没有 `lease_owner`。谁读走了这条消息，数据库不知道也不关心——`read` 只是一个匿名 UPDATE。
- **不保存投递历史**。`read_ct` 是一个计数器，不是一张日志表。想知道第 3 次重试发生在什么时候、被谁读的，pgmq 答不上来。
- **不保证 `msg_id` 连续**。IDENTITY 序列只保证单调，回滚、显式插入、分区搬迁都会让它出现空洞。任何"用 `msg_id` 的最大值减最小值估算积压"的用法都会错。
- **不保证归档表与队列表的列序相同**。归档表多一列且插在中间，所以两边不能互换着 `SELECT *`。

### 上下游是谁

- **上游**：SQL/plpgsql 的建表函数。三个 `create_*` 函数是唯一写这些 DDL 的地方，没有模板表、没有 `LIKE` 复制，列清单在源码里是字面量。
- **下游**：所有按列名或列位置读这两张表的函数——`send` / `send_batch` 只插三列，`read` / `read_grouped*` 更新三列并 `RETURNING` 七列，`pop` 删除并 `RETURNING` 七列，`archive` 删除七列再插七列，`metrics` 只用 `vt` 与 `enqueued_at` 两列加一条序列。
- **邻居**：`pgmq.message_record` 复合类型（七字段）、Rust 侧的 `pgmq::Message` 结构体（七字段）、以及 `pgmq-rs` 里那份 `SELECT msg_id, read_ct, ...` 的 SQL 常量。这三份副本都必须与表列序保持一致，而没有任何自动校验。

<figure class="wiki-viz" data-viz="q-table-columns" data-kind="struct-layout" data-title="q_<name> 的七列：类型、可空性、默认值与谁写它"></figure>

## 数据结构长什么样

### 队列表：七列，三种可空性

`create_non_partitioned` 里的列清单是这一页的正文。逐列看它的类型、可空性、默认值，以及"谁写它"：

| 列 | 类型 | 可空 | 默认值 | 谁写它 |
|---|---|---|---|---|
| `msg_id` | `BIGINT` | NOT NULL | `GENERATED ALWAYS AS IDENTITY` | 数据库（序列） |
| `read_ct` | `INT` | NOT NULL | `0` | `read` / `read_grouped*` 自增 |
| `enqueued_at` | `TIMESTAMPTZ` | NOT NULL | `now()` | 数据库（默认值） |
| `last_read_at` | `TIMESTAMPTZ` | **可空** | 无 | `read` 写，`send` 不碰 |
| `vt` | `TIMESTAMPTZ` | NOT NULL | **无** | `send` 与 `read` 都写 |
| `message` | `JSONB` | 可空 | 无 | `send` |
| `headers` | `JSONB` | 可空 | 无 | `send` |

三种可空性各自有理由。`msg_id`、`read_ct`、`enqueued_at`、`vt` 非空，因为它们参与每个读取路径的判据：`vt <= clock_timestamp()`、`ORDER BY msg_id`、`read_ct + 1`、`NOW() - enqueued_at`，任何一个是 NULL 都会让比较返回 NULL，行被静默过滤掉。`last_read_at` 可空，因为 NULL 有语义——"从未被读过"。`message` 与 `headers` 可空，因为 pgmq 不校验负载。

### 归档表：八列，多一个时间锚

归档表的列清单与队列表只有两处差别：

| 列 | 与队列表的差别 |
|---|---|
| `msg_id` | 去掉 `GENERATED ALWAYS AS IDENTITY`，只剩 `BIGINT PRIMARY KEY` |
| `archived_at` | **新增**，`TIMESTAMPTZ NOT NULL DEFAULT now()`，位置在 `last_read_at` 与 `vt` 之间 |

`msg_id` 去掉 identity 是必须的：归档一条消息时它的 id 必须原样搬过去，如果归档表也有自己的 identity，同一条消息在两张表里就会有两个不同的 id，`delete` / `set_vt` 按 id 定位的语义立刻崩掉。所以归档表的 `msg_id` 是"外来 id"，只做 `PRIMARY KEY`（唯一 + 非空），不分配值。

`archived_at` 插在中间而不是追加在末尾，后果比看上去大：任何 `SELECT * FROM pgmq.a_x` 拿到的列序与 `pgmq.message_record`（七字段）不同，因此**没有任何函数可以把归档表的一行直接当 `message_record` 返回**。归档路径只能显式写两份列清单（RETURNING 一份、INSERT 一份），这也正是 `archive` 那段 SQL 的样子。

### meta：四列，两个布尔位决定形态

| 列 | 类型 | 约束 | 作用 |
|---|---|---|---|
| `queue_name` | `VARCHAR` | `UNIQUE NOT NULL`，**不是主键** | 唯一的查找键，`format_table_name` 的入参 |
| `is_partitioned` | `BOOLEAN` | NOT NULL | 决定 `drop_queue` 要不要清 `part_config` |
| `is_unlogged` | `BOOLEAN` | NOT NULL | 记录建队时是否走了 `create_unlogged` |
| `created_at` | `TIMESTAMPTZ` | `DEFAULT now() NOT NULL` | `list_queues` 直接透出 |

`is_partitioned` 与 `is_unlogged` 这两个布尔位是"表结构不能被自己描述"的补丁：`q_<name>` 到底是普通表、unlogged 表还是分区表，理论上可以查 `pg_class.relpersistence` 与 `relkind`，但那样要 join 系统表还得处理 schema 前缀；写进 meta 一行两个布尔位，`list_queues` 一条 `SELECT *` 就够。

### message_record：七字段，声明顺序就是契约

`CREATE TYPE pgmq.message_record AS (...)` 的七个字段与队列表的七列**同序同名**：`msg_id`、`read_ct`、`enqueued_at`、`last_read_at`、`vt`、`message`、`headers`。类型定义上方那句注释写得很直接：改字段顺序是 breaking change，Rust 的 Diesel 客户端期待一个固定顺序。

同一份顺序在四个地方各写了一遍：SQL 表定义的列序、`message_record` 的字段序、`pgmq-rs` 里那串 `SELECT msg_id, read_ct, ...` 的常量、Rust `Message` 结构体的字段序。四处都是手写的，没有任何自动校验；1.9.0--1.10.0 那次升级之所以要 `DROP TYPE ... CASCADE` 再重建、并且先给所有已存在的表补列，就是因为这几份必须同时对齐。

### 索引与序列：不是列，但由布局决定

- `q_<name>_vt_idx`：`(vt ASC)`。支持 `read` / `pop` / `read_grouped*` 里那个 `WHERE vt <= clock_timestamp()`。
- `archived_at_idx_<name>`：归档表上的 `(archived_at)`。支持保留期清理的范围扫描。
- `q_<name>_msg_id_seq`：`msg_id` 的 identity 序列，归该列所有，`DROP TABLE` 时一起消失。`metrics` 直接读它的 `last_value` 当 `total_messages`。

注意两份索引的命名规则并不一致：队列表索引用的是经过 `format_table_name` 小写化的 `qtable`，归档表索引用的是**原始** `queue_name`。所以 `create('MyQueue')` 得到的索引名一个是 `q_myqueue_vt_idx`，另一个是保留大小写的 `archived_at_idx_MyQueue`。

<figure class="wiki-viz" data-viz="queue-object-relations" data-kind="graph-relate" data-title="meta、队列表、归档表、序列与节流表之间的拥有与引用关系"></figure>

<figure class="wiki-viz" data-viz="archive-column-diff" data-kind="state-diff" data-title="archive 一次：八列里哪七列被搬过去，archived_at 又从哪来"></figure>

## 怎么实现的

### 第一步：两段字面 DDL，没有模板表

`create_non_partitioned` 的正文就是两次 `EXECUTE FORMAT(...)`，两次都包在 `$QUERY$` 里，两次都是 `CREATE TABLE IF NOT EXISTS pgmq.%I (...)`，列清单是字面量。这里没有"先建一张模板表再 `LIKE` 复制"的写法，也没有把列清单抽成一个常量。

选字面量的直接好处是可读：读函数就知道表长什么样，不必再去追一个变量。代价是同一份七列在三个建队函数里各写一遍（彼此只差 `CREATE UNLOGGED`、`GENERATED BY DEFAULT`、`PARTITION BY RANGE` 这几处），再加上升级脚本里的 `ALTER TABLE ... ADD COLUMN`。`IF NOT EXISTS` 让重复 `create()` 不报错，但也意味着**已存在的队列永远不会被新版本的 `create()` 补齐新列**：旧队列补列只能靠升级脚本，`headers` 在 1.4.5--1.5.0 出现过一次，`last_read_at` 在 1.9.0--1.10.0 出现过一次。

### 第二步：msg_id 在五处声明里有四种不同形态

`msg_id` 的声明在五处不一样，这不是疏漏：

| 路径 | 声明 |
|---|---|
| `create_non_partitioned` 的队列表 | `BIGINT PRIMARY KEY GENERATED ALWAYS AS IDENTITY` |
| `create_unlogged` 的队列表 | `BIGINT PRIMARY KEY GENERATED ALWAYS AS IDENTITY` |
| `create_partitioned` 的队列表 | `BIGINT GENERATED BY DEFAULT AS IDENTITY`（无主键） |
| 归档表（普通） | `BIGINT PRIMARY KEY`（无 identity） |
| 归档表（分区） | `BIGINT NOT NULL`（无 identity、无主键） |

`ALWAYS` 与 `BY DEFAULT` 的唯一语义差别是"允许不允许显式赋值"：`ALWAYS` 下 `INSERT INTO q_x (msg_id, ...)` 会被直接拒绝，`BY DEFAULT` 下允许。分区路径选 `BY DEFAULT`，源码里没有注释解释过这个选择，能确定的是它带来的后果——分区表上可以按原 `msg_id` 显式插入。这一点与分区表没有主键是配套的：既然唯一性不再由数据库保证，id 由谁给也就放开了。

归档表没有 identity 则是硬需求：id 必须原样搬过去。普通归档表保留 `PRIMARY KEY`（单列主键与"不分区"不冲突），分区归档表连主键都保不住——下面第九步解释原因。

### 第三步：vt 没有默认值，这是整张表最重要的一处空白

七列里只有 `vt` 是"非空且无默认值"。`read_ct` 有 `DEFAULT 0`，`enqueued_at` 有 `DEFAULT now()`，`msg_id` 有 identity，只有 `vt` 什么都不给。

后果是所有写路径都必须显式给 `vt`：`send` 的实现体是 `INSERT INTO pgmq.%I (vt, message, headers) VALUES ($2, $1, $3) RETURNING msg_id`，第一个实参 `$2` 就是 `delay`（一个绝对时间戳）。`set_vt` 也是 `UPDATE ... SET vt = $1`。

如果这里给了 `DEFAULT now()`，任何一条漏写 `vt` 的 INSERT 都会静默变成"立即可见"——延迟投递失效，但不会报错。`send` 与 `send_batch` 自己确实都显式传了 `vt`（`send` 传 `clock_timestamp() + interval`，`send_batch` 把同一个 delay 实参广播给整批），所以默认值只在"有人绕过函数直接写表"时才起作用；而恰恰是这种时候，一个安静的默认值会让错误潜伏很久。把默认值拿掉，等于让每一次写都必须在语句里回答"这条消息什么时候可以被再读"。

<figure class="wiki-viz" data-viz="queue-form-matrix" data-kind="matrix-grid" data-title="is_partitioned × is_unlogged：三种能建出来的队列形态与一格建不出来的组合"></figure>

### 第四步：enqueued_at 用 now()，而 vt 用 clock_timestamp()

`enqueued_at` 的默认值是 `now()`，而 `now()` 是 `transaction_timestamp()` 的别名——它返回**事务开始**的时刻，不是这条 INSERT 执行的时刻。`send` 拼 `vt` 时用的却是 `clock_timestamp()`（`clock_timestamp() + make_interval(secs => delay)`），`read` 更新 `vt` 与 `last_read_at` 时也用 `clock_timestamp()`。

两个直接后果。第一，同一个事务里连续 `send` 十条消息，十条的 `enqueued_at` 完全相同，而 `vt` 会随每次函数调用差几微秒。第二，同一事务里 `send_batch` 一次插一千行，一千行的 `enqueued_at` 是同一个值，`vt` 也是同一个值——`send_batch` 只算一次 delay，然后把它作为参数广播给 `unnest` 出来的每一行。

监控口径直接受这个选择影响：`metrics` 的 `newest_msg_age_sec` 与 `oldest_msg_age_sec` 都是 `NOW() - enqueued_at`，同一批入队的消息年龄完全相等——所以"最新消息年龄"在一批入队后跳到 0 附近，而不是逐条递减。同理，`queue_visible_length` 用 `vt <= NOW()` 判断，同一批里可能有的可见有的不可见（`delay` 不同时）。

用事务时间戳而不是墙钟，代价是"入队时刻"精度只到事务粒度；收益是这个时间戳在同一事务内自洽——一批同时入队的消息，`enqueued_at` 相等这件事本身就是一个可依赖的性质，按它分组不会把一批拆成两批。

### 第五步：read_ct 默认 0，last_read_at 可空，两列冗余表达同一状态

`read_ct INT DEFAULT 0 NOT NULL` 的理由是自增：`read` 的 UPDATE 里有 `read_ct = read_ct + 1`。如果这一列可空，第一次自增得到 NULL，之后每次都是 NULL，读取次数就永久废掉。给 0 做起点，自增第一次就有定义。

`last_read_at` 没有默认值、可空，NULL 表示"从未被读过"。这与 `read_ct = 0` 是同一件事的两种表达。冗余是有代价的：两列必须始终同步（`read` 的 UPDATE 同时写两者，`send` 两者都不碰），任何一处漏写就会出现"读了一次但 `last_read_at` 还是 NULL"的不一致。

换来的是两条索引/排序路径都不必写 `CASE WHEN read_ct = 0 THEN NULL ELSE ... END`：想按读取次数排序用 `read_ct`，想按最后读取时间排序用 `last_read_at`。

### 第六步：last_read_at 是 1.9.0 才补上的列

`last_read_at` 不是初版就有的。1.9.0--1.10.0 的升级脚本先遍历 `pgmq.meta`，对每个队列的 `q_` 与 `a_` 表各做一次 `ALTER TABLE pgmq.%I ADD COLUMN last_read_at TIMESTAMP WITH TIME ZONE`，而且每次改之前都先用 `information_schema.columns` 查一遍列在不在。

然后才是 `DROP TYPE IF EXISTS pgmq.message_record CASCADE` 与重建类型——把 `last_read_at` 插在 `enqueued_at` 与 `vt` 之间。顺序不能反：先改表再改类型，`RETURNING` 的列清单才能一次对齐；反过来会让复合类型领先于表，任何 `RETURNS SETOF pgmq.message_record` 的函数在中间态都会因列数或列序不匹配而失败。`CASCADE` 之所以必要，是因为所有返回该类型的函数都依赖它，必须先被连带删掉再重建。

这段脚本是"列序一旦发布就动不了"的实证：`message_record` 是复合类型，字段顺序是类型定义的一部分，加一列只能插在中间并连带重建所有用户。

### 第七步：归档表把 archived_at 插在 vt 之前，是刻意的

归档表列序是 `msg_id`、`read_ct`、`enqueued_at`、`last_read_at`、`archived_at`、`vt`、`message`、`headers`。新列插在 `last_read_at` 与 `vt` 之间，不是追加在末尾。

这个位置让"归档表行"与"`message_record`"在结构上永久不同：七字段 vs 八列，且中间错开。于是任何想"把归档表一行直接当消息返回"的写法都编译不过（SQL 层面是列数不匹配）。归档路径因此只能显式写两份列清单：

```sql
WITH archived AS (
    DELETE FROM pgmq.q_x WHERE msg_id = $1
    RETURNING msg_id, vt, read_ct, enqueued_at, last_read_at, message, headers
)
INSERT INTO pgmq.a_x (msg_id, vt, read_ct, enqueued_at, last_read_at, message, headers)
SELECT msg_id, vt, read_ct, enqueued_at, last_read_at, message, headers FROM archived
RETURNING msg_id;
```

注意这两份清单里的列顺序与**归档表**的物理列序不同（`vt` 写在 `read_ct` 前），这不影响正确性——显式列清单的意义正是"名字对齐，不靠位置"。

### 第八步：INSERT 列清单故意漏掉 archived_at

上面那段 SQL 最要紧的一处是它**没有**列 `archived_at`。于是这一列落到 `DEFAULT now()` 上，被数据库填成"归档这个动作发生的事务开始时刻"。

这条"故意漏掉"决定了整列的语义：归档时间是归档动作的时间，不是消息本身的任何属性，所以它不该从队列表搬过来，队列表里也没有对应的值可以搬（`enqueued_at` 是入队时间，`vt` 是最后一次可见时刻，两者都不是归档时间）。

于是 `archived_at` 的取值有两个性质：一是同一事务里归档的所有消息它的值完全相同（`now()` 是事务时间戳）；二是它单调但不连续——回滚的归档不会留下痕迹。按 `archived_at` 做保留期清理时，这两个性质都是想要的：一批归档是一批数据，一起进来一起删。

### 第九步：分区路径把主键换成普通列，归档表连主键都保不住

`create_partitioned` 建的队列表是 `msg_id BIGINT GENERATED BY DEFAULT AS IDENTITY` 加 `PARTITION BY RANGE (msg_id)` 或 `(enqueued_at)`（分区列由 `_get_partition_col` 决定：`partition_interval` 能转成整数就按 `msg_id`，否则按 `enqueued_at`）。没有 `PRIMARY KEY`。

归档表更彻底：`msg_id BIGINT NOT NULL`，同样没有主键。原因在 `_convert_archive_partitioned` 的注释里写明了半句——按 `archived_at` 分区时，旧的 `msg_id` 单列主键与分区键不兼容，必须排除 constraints 与 indexes，所以那条 `LIKE` 用的是 `including defaults including generated including storage including comments` 而不是 `including all`。`create_partitioned` 里的普通分区归档表同样只写 `msg_id BIGINT NOT NULL`，两边一致。

PostgreSQL 的规则是：分区表的唯一约束必须包含全部分区键列。按 `archived_at` 分区的表，主键必须是 `(msg_id, archived_at)` 之类的组合，而 pgmq 只想要 `msg_id` 单列唯一。两条路都不通，于是干脆不要主键——`msg_id` 的唯一性退化成"只由队列表的 IDENTITY 序列保证，归档表侧没有唯一索引兜底"。这是一个用正确性换分区能力的交易，代价是归档表上可能出现重复 `msg_id`（比如手工 `INSERT` 两次）。

### 第十步：两份索引，两套命名规则

队列表索引用 `qtable || '_vt_idx'`，`qtable` 已经过 `format_table_name` 处理（小写化并加 `q_` 前缀），所以得到 `q_orders_vt_idx`。

归档表索引名是 `'archived_at_idx_' || queue_name`——用的是**原始** `queue_name`，没有小写化。所以 `create('MyQueue')` 得到的两个索引名并不对称：`q_myqueue_vt_idx` 是全小写的，`archived_at_idx_MyQueue` 保留大小写（`%I` 会给它加双引号，所以大小写被保留）。

两列索引的用途也不同。`vt` 上的 btree 服务于 `WHERE vt <= clock_timestamp()` 的范围过滤与 `ORDER BY msg_id` 的排序组合；`archived_at` 上的 btree 服务于保留期清理，是纯范围扫描，没有等值查找。pgmq 没有在 `message` 或 `headers` 上建索引（`headers` 上的 GIN 是 `create_fifo_index` 单独开的，不在建队路径里）——JSONB 负载的查询不是队列的核心路径。

### 第十一步：meta 用 UNIQUE 而不是主键

`pgmq.meta` 的第一列是 `queue_name VARCHAR UNIQUE NOT NULL`。不是 `PRIMARY KEY`。Rust 侧 `queue/diesel/schema.rs` 对这个选择有一段直白注释：Diesel 不支持没有主键的表，但 `queue_name` 标了 `UNIQUE` 就有索引，所以手写 schema 时把 `queue_name` 当"主键"用——只按它查询、不做 join，够用。

选 `UNIQUE` 而不是主键的两个后果。第一，外键可以引用 UNIQUE 约束：`notify_insert_throttle` 与 `topic_bindings` 都写着 `REFERENCES pgmq.meta (queue_name) ON DELETE CASCADE`，删 meta 行会连带删节流配置与 topic 绑定。第二，这种级联**不会**碰到 `q_` / `a_` 表——它们不是外键目标，只是命名约定。

所以 `drop_queue` 必须手写三步：`DROP TABLE q_`、`DROP TABLE a_`、`DELETE FROM meta`。数据库不会替它级联，这也是 `drop_queue` 里那三段 `EXECUTE FORMAT` 存在的原因。`is_partitioned` 为真时还要多一步删 `part_config` 里的两行——那是 pg_partman 的目录，不是 pgmq 的。

### 第十二步：序列挂在 msg_id 上，归档表没有序列

identity 列会自动创建序列并把它登记成该列的**内部依赖**（`pg_depend` 里 deptype 为 `i`），所以 `DROP TABLE q_x` 会连 `q_x_msg_id_seq` 一起删掉，不需要显式 `DROP SEQUENCE`。归档表没有 identity，也就没有 `a_x_msg_id_seq`。

`metrics` 直接把这个序列当计数器用：`SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM q_x_msg_id_seq`，结果叫 `total_messages`。它表达"累计分配过多少个 id"，与 `queue_length`（当前行数）是两个不同的量：`total_messages - queue_length - 归档量` 大致等于已删除量。

用序列而不是 `count(*)` 的理由很实在：`count(*)` 要扫全表，而队列可能有上亿行；序列读一次是一行系统表。代价是它只统计"由序列分配出去的 id"——如果有人在 `BY DEFAULT` 的分区表上显式插入了 `msg_id`，序列不推进，`total_messages` 就会偏小。

顺带解释了 `pg_monitor` 的授权为什么长成那样：`metrics` 里对队列表的引用只有 `count(*)`、`count(CASE WHEN vt <= NOW() ...)`、`max/min(enqueued_at)` 三处，源码注释也正是这么解释的——"pg_monitor 可以列出队列、算指标，但不能读消息负载，所以只给它 schema 的 USAGE、`pgmq.meta` 的 SELECT、以及每个队列表上 `vt` 与 `enqueued_at` 两列的列级 SELECT，外加 `msg_id` 序列的 SELECT"。字段布局在这里直接决定了最小权限的边界：换一套列，换一套授权。

### 第十三步：列清单在 Rust 侧被复制成第四份

`pgmq-rs/src/queue/sql.rs` 里的常量把列序写死在 SELECT 里：

```text
SELECT msg_id, read_ct, enqueued_at, last_read_at, vt, message, headers FROM pgmq.read(...)
```

`POP`、`SET_VT`、`READ_GROUPED`、`READ_GROUPED_HEAD`、`READ_GROUPED_RR` 用的是同一串。`types/mod.rs` 的 `Message<T, H>` 结构体字段顺序与之一致，且 `last_read_at` 的类型是 `Option<DateTime<Utc>>`——可空性也被复制过来了。

于是这条列序在四处各有一份副本：建表 DDL、`message_record` 复合类型、Rust SQL 常量、Rust 结构体。四处都手写，没有任何一处能自动发现另外三处改了。这是"字段布局"这件事在 pgmq 里最脆弱的地方，也解释了为什么升级脚本里改列序的步骤总是最长的那一段。

### 第十四步：可空性在 Rust 侧被重新解释，而且只对了一半

SQL 侧的可空性与 Rust 侧的 `Option` 本该一一对应，实际只对了一半。

`headers` 对上了：表里 `headers JSONB` 可空，Rust 里是 `pub headers: Option<H>`，sqlx 还额外标了 `sqlx(json(nullable))`——这个属性是给 sqlx 的解码器看的，告诉它"这个 json 列可能是 NULL，别按非空解码"。

`message` 没对上：表里 `message JSONB` 同样可空，Rust 里却是 `pub message: T`，不是 `Option<T>`。后果是一条 `message` 为 NULL 的消息在 SQL 层完全合法（`send('q', NULL)` 会成功），但被 Rust 客户端 `read` 出来时解码会失败——Diesel 与 sqlx 都不会把 NULL 塞进一个非 `Option` 的字段。

同一个类型里还有第三处需要注意：`msg_id` 是 `i64`、`read_ct` 是 `i32`，与 SQL 的 `BIGINT` / `INT` 对齐；`enqueued_at` 与 `vt` 是 `DateTime<Utc>`（非 Option），`last_read_at` 是 `Option<DateTime<Utc>>`（Option）。也就是说四列时间戳里三列非空一列可空，这个分布与 SQL 侧完全一致——`last_read_at` 是唯一一处"Rust 也承认可空"的时间列。

这个不对称不是笔误，而是 pgmq 的取舍在客户端侧的延续：数据库不校验负载（所以 `message` 可空），但 Rust 客户端假定"消息体存在"（所以 `T` 非 Option）。想让两边一致，要么在表上加 `message JSONB NOT NULL`，要么把 Rust 侧改成 `Option<T>`；pgmq 两个都没做，于是这条边界只能靠使用方自己守——不要 `send` NULL，或者用能容忍 NULL 的客户端。

## 一次操作里数据怎么变

拿一条消息走完 `send` → `read` → `archive`：队列 `orders`，`create` 之后表是空的。

| 步 | 动作 | `q_orders` 一行 | `a_orders` 一行 | `meta` |
|---|---|---|---|---|
| 0 | `create('orders')` | 0 行，表已建好，`q_orders_vt_idx` 与 `archived_at_idx_orders` 就位 | 0 行 | 1 行：`(orders, false, false, now())` |
| 1 | `send('orders', '{"id":7}')` | 1 行：`msg_id=1`、`read_ct=0`、`enqueued_at=T0`、`last_read_at=NULL`、`vt=T0`、`message={"id":7}`、`headers=NULL` | 0 行 | 不变 |
| 2 | `send('orders', '{"id":8}', 60)` | 2 行，新行 `msg_id=2`、`vt=T1+60s` | 0 行 | 不变 |
| 3 | `read('orders', vt => 30, qty => 1)` | `msg_id=1` 一行的 `read_ct` 变 1、`last_read_at=T2`、`vt=T2+30s`；其余列不动 | 0 行 | 不变 |
| 4 | 消费者崩溃，30 秒过去 | `msg_id=1` 的 `vt` 已过期（`vt <= now()`），重新可见 | 0 行 | 不变 |
| 5 | 另一个消费者 `read` | `msg_id=1` 的 `read_ct` 变 2、`last_read_at=T3`、`vt=T3+30s` | 0 行 | 不变 |
| 6 | `archive('orders', 1)` | `msg_id=1` 被 **DELETE**，剩 1 行（`msg_id=2`） | 1 行：七列原样搬来，`archived_at=T4` | 不变 |
| 7 | `metrics('orders')` | `queue_length=1`、`queue_visible_length` 看 `vt`、`total_messages=2`（序列 `last_value`） | 不参与 | 不变 |

把这张表压成三句话。

**第 1 到第 2 步只写三列**：`send` 的 INSERT 列清单就是 `(vt, message, headers)`，剩下四列全由 identity 与默认值填。所以一条刚入队的消息，调用方真正给出值的只有 `vt` 与一个 JSONB 负载。

**第 3 到第 5 步只改三列**：`read` 的 UPDATE 只写 `last_read_at`、`vt`、`read_ct`，`message` 与 `headers` 一个字节都不动——这也是为什么把大 JSONB 放在同一行不会让"读一条消息"变成大写入。

**第 6 步是唯一一次行搬迁**：`q_orders` 少一行、`a_orders` 多一行，两件事在同一个事务里，靠 `DELETE ... RETURNING` 接 `INSERT ... SELECT` 完成。`archived_at` 不是搬过来的，是 INSERT 那一刻由默认值生出来的。

### 为什么 read 之后 vt 就已经是未来时刻

`read` 的语义不是"把消息标成已读"，而是"把消息租出去一段时间"。所以它在同一条 UPDATE 里把 `vt` 推成 `clock_timestamp() + make_interval(secs => vt)`——租约到期时刻。这三个动作（置 `last_read_at`、推 `vt`、`read_ct + 1`）必须在同一条 UPDATE 里，否则会出现"读过但还可见"的窗口，第二个消费者就会拿到同一条消息。

`FOR UPDATE SKIP LOCKED` 与 `vt` 是两层互补的保护：前者防并发事务同时选中同一行（行锁层面），后者防"事务已经提交但消费者还没处理完"（语义层面）。行锁在事务结束就释放，租约不会。

### 为什么 archive 之后 q 表少一行而 a 表多一行，且这一步不可分割

`archive` 的单条版本是一条 SQL：

```sql
WITH archived AS (
    DELETE FROM pgmq.q_x WHERE msg_id = $1
    RETURNING msg_id, vt, read_ct, enqueued_at, last_read_at, message, headers
)
INSERT INTO pgmq.a_x (msg_id, vt, read_ct, enqueued_at, last_read_at, message, headers)
SELECT msg_id, vt, read_ct, enqueued_at, last_read_at, message, headers FROM archived
RETURNING msg_id;
```

CTE 里的 DELETE 与外层的 INSERT 在同一个语句、同一个快照里执行，所以只有两种结果：两边都改了，或者两边都没改。不存在"从队列删掉了但没进归档"的中间态——那正是丢消息的经典形态。

返回的是 `RETURNING msg_id` 转成的布尔值（`NOT (result IS NULL)`），所以 `archive` 的返回值回答的是"这条 id 现在还在不在队列里"，不是"归档成功写了几行"。

## 关键取舍

### 取舍一：归档表带自己的 archived_at，而不是复用 vt 或 enqueued_at

放弃的是"两张表列完全一致"这条整齐规则，代价是列序错开、`SELECT *` 不能互换、归档路径必须显式写两份列清单、以及任何按位置映射的客户端代码（比如 Diesel 的 `FromSqlRow`）都要为归档表单独定义一次。

换来的是保留期策略有一个语义正确的时间锚。`enqueued_at` 是消息产生的时间，`vt` 是最后一次租约的到期时间，两者都不能回答"这条消息什么时候进的归档"。如果复用 `enqueued_at`，一条重试了三天才归档的消息会在归档第一天就被保留期清掉；如果复用 `vt`，一条 `vt` 被 `set_vt` 推到未来十年的消息会永远不被清理。

### 取舍二：meta 用 UNIQUE 而非主键，把级联交给应用层

放弃的是数据库层面的"队列必须有主键"这条纪律，代价是 `drop_queue` 必须手写三步（删 q 表、删 a 表、删 meta 行），任何新增的清理逻辑都要记得把三处补齐，漏一处就留下孤儿表或孤儿 meta 行。

换来的是 Diesel 能认这张表。Diesel 的 `table!` 宏要求一个主键列；没有主键的表在 ORM 层根本没法声明。标 `UNIQUE` 后 `queue_name` 有索引、可以当查找键、也可以被外键引用，于是 `pgmq.meta` 在 Rust 侧就是一个正常的表定义，不需要为它写特例。

### 取舍三：列清单一字一字写在三个建队函数里，而不是抽成模板

放弃的是"列定义只有一个真源"。同一份七列现在出现在 `create_non_partitioned`、`create_unlogged`、`create_partitioned`，加上 `_convert_archive_partitioned` 里那条 `LIKE`，以及每个升级脚本里的 `ALTER TABLE ADD COLUMN`。改一列要改好几处，而且编译器不会提醒。

换来的是每个建队函数都是一份可独立读懂的完整 DDL。`create_unlogged` 里那个 `CREATE UNLOGGED TABLE` 与 `create_non_partitioned` 里的 `CREATE TABLE` 只差两个词，读者一眼就能看出"unlogged 加速的是队列表，归档表仍是普通表"——这个信息如果藏在模板拼接里，就要追三层才能确认。

### 取舍四：分区队列放弃主键，换分区能力

放弃的是 `msg_id` 在分区队列上的唯一性保证。分区归档表上没有任何唯一索引，同一条消息的 id 可以出现两次；任何依赖"`msg_id` 唯一"做幂等的逻辑（比如"重复 ack 不报错"）在分区队列上都要靠应用的 `WHERE msg_id = ?` 语义而不是约束。

换来的是能按 `archived_at` 分区。保留期清理从"`DELETE FROM a_x WHERE archived_at < ?`"变成 detach 一个分区——后者不产生死元组、不锁全表、不写 WAL 的海量日志。对归档表这种"只追加、按时间淘汰"的表，这是数量级上的差别。

## 边界与常见误解

**误解一：以为 `vt` 有默认值，插入时不写也能得到立即可见。** `vt` 是七列里唯一"非空且无默认值"的列，任何 INSERT 不给它会直接报 `null value in column "vt" violates not-null constraint`。这不是遗漏：给了默认值，`send` 的 `delay` 参数就会与默认值形成两个真源，延迟投递的 bug 会变成"有时生效"。

**误解二：以为 `enqueued_at` 是这条消息被 INSERT 的那一刻。** 它取的是 `now()`，也就是**事务开始**的时刻。所以一个事务里 `send_batch` 一千条，一千条的 `enqueued_at` 完全相同；而在一个长事务里最后才 `send` 的那一条，`enqueued_at` 会早于它的 `vt` 很多。要拿"墙钟时刻"必须显式用 `clock_timestamp()`，`vt` 就是那样拼的。

**误解三：以为归档表的 `archived_at` 是从队列表里某一列复制过去的。** 队列表里没有这个值。`archive` 的 INSERT 列清单故意不含 `archived_at`，它由 `DEFAULT now()` 生成，因此是"归档动作发生的事务开始时刻"。同一批归档的 `archived_at` 完全相等。

**误解四：以为 `last_read_at` 一定非空，或者一定与 `read_ct` 同步。** 它可空，NULL 表示"从未被读过"。而 `read_ct > 0` 与 `last_read_at IS NOT NULL` 只是**通常**同时成立，不是约束：任何直接 `UPDATE pgmq.q_x SET read_ct = 5` 的手工操作都能让两者脱钩，数据库不会拦。

**误解五：以为 `pgmq.meta` 有主键。** 只有 `UNIQUE`。这带来两个实际差别：一是 `ON DELETE CASCADE` 只从 meta 往 `notify_insert_throttle` 与 `topic_bindings` 传，不往 `q_` / `a_` 表传，删 meta 行不会删队列表；二是 `queue_name` 上没有"主键"这个名字，任何按 `pg_index.indisprimary` 找主键的工具（包括某些 ORM 的代码生成）都会把这列当成普通唯一索引。

**误解六：以为 `create('MyQueue')` 建出来的表叫 `q_MyQueue`。** `format_table_name` 做的是 `lower(prefix || '_' || queue_name)`，所以表名是 `q_myqueue`。但归档表的索引名是 `'archived_at_idx_' || queue_name`，用的是原始大小写，得到 `archived_at_idx_MyQueue`。同一个队列的两个索引命名规则不一致，写清理脚本时按前缀匹配会漏。

**误解七：以为 unlogged 队列连归档表也不写 WAL。** `create_unlogged` 只把**队列表**建成 `UNLOGGED`，归档表仍是普通 `CREATE TABLE`。这是有意的：队列允许崩溃后丢消息（那正是 unlogged 换来的速度），但已经归档的消息不该被 crash 抹掉。所以 `is_unlogged = true` 只描述队列表。

**误解八：以为归档表可以随时改成按时间分区。** 按 `archived_at` 分区时，原来的 `msg_id` 单列主键与分区键不兼容（PostgreSQL 要求唯一约束包含全部分区键），`_convert_archive_partitioned` 因此用 `LIKE ... including defaults including generated including storage including comments` 显式排除了 constraints 与 indexes。改造完成后归档表没有主键，也没有 `msg_id` 唯一性。

**误解九：以为 `metrics.total_messages` 是"当前队列里的消息数"。** 它读的是 `q_<name>_msg_id_seq` 的 `last_value`，是"累计分配过多少个 id"。当前行数是 `queue_length`，可见行数是 `queue_visible_length`。三个数各不相同，`total_messages` 在删除消息后不会回落（序列不回退），在 `BY DEFAULT` 分区表上显式插入 `msg_id` 时又会偏小。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pgmq-extension/sql/pgmq.sql` | `create_non_partitioned` | 队列表七列与归档表八列的字面 DDL，两份索引，meta 插入，`pg_monitor` 列级授权 |
| `pgmq-extension/sql/pgmq.sql` | `create_unlogged` | 同一份列清单，但队列表是 `CREATE UNLOGGED TABLE`，归档表仍是普通表 |
| `pgmq-extension/sql/pgmq.sql` | `create_partitioned` | `msg_id` 降为 `GENERATED BY DEFAULT`、去掉主键、`PARTITION BY RANGE`，归档表分区列映射到 `archived_at` |
| `pgmq-extension/sql/pgmq.sql` | `message_record` | 七字段复合类型，字段序与队列表列序一致，注释声明改序是 breaking change |
| `pgmq-extension/sql/pgmq.sql` | `archive` | `DELETE ... RETURNING` 接 `INSERT ... SELECT`，INSERT 列清单故意漏 `archived_at` |
| `pgmq-extension/sql/pgmq--1.9.0--1.10.0.sql` | `last_read_at` | 补列 + `DROP TYPE ... CASCADE` + 重建类型，列序变更的完整代价 |
| `pgmq-extension/sql/pgmq--1.4.5--1.5.0.sql` | `headers` | `headers` 列是 1.5.0 才加上去的，同一轮还补了序列的扩展成员关系 |
| `pgmq-extension/sql/pgmq--0.21.0--0.22.0.sql` | `is_partitioned` | meta 的形态标记是逐版本长出来的，不是一次设计成型 |
| `pgmq-rs/src/types/mod.rs` | `Message` | Rust 侧七字段结构体，`last_read_at` 是 `Option<DateTime<Utc>>`，可空性也被复制 |
| `pgmq-rs/src/types/mod.rs` | `VisibilityTimeoutOffset` | `vt` 参数在 Rust 侧是 `Duration<Seconds>`，与表里的绝对时间戳是两种表达 |
| `pgmq-rs/src/queue/sql.rs` | `READ` / `POP` | 列序在 Rust 侧被复制成第四份，七列顺序写死在常量字符串里 |

## 参考

- [pgmq 官方仓库](https://github.com/tembo-io/pgmq)：本文所有符号的出处，`pgmq-extension/sql/pgmq.sql` 一个文件覆盖建表、索引、归档全部路径。
- [pgmq 文档：架构与队列模型](https://tembo.io/pgmq/)：`q_` / `a_` 两张表的设计意图，以及可见性超时的语义说明。
- [PostgreSQL CREATE TABLE](https://www.postgresql.org/docs/current/sql-createtable.html)：`GENERATED ALWAYS AS IDENTITY`、`UNLOGGED`、列级默认值与可空性规则的权威定义。
- [PostgreSQL 标识列](https://www.postgresql.org/docs/current/ddl-identity-columns.html)：`ALWAYS` 与 `BY DEFAULT` 的唯一语义差别就是"允许不允许显式赋值"。
- [PostgreSQL 表分区](https://www.postgresql.org/docs/current/ddl-partitioning.html)：为什么分区表的唯一约束必须包含全部分区键——本文第九步与误解八的依据。
- [PostgreSQL 时间函数](https://www.postgresql.org/docs/current/functions-datetime.html)：`now()` 是事务开始时刻、`clock_timestamp()` 是墙钟，作者在同一张表里同时用了这两个。

## 与主核 / AI 的关系

主核目前没有"队列"这一类对象，也没有"一行数据同时承载负载与租约状态"的表设计。对照 pgmq 的七列，四条工程启示：

1. **把"状态"压进同一个行，而不是拆成状态表。** `vt` / `read_ct` / `last_read_at` 三列与 `message` 同在一行，换来的是"读一条消息"永远是一次单行更新，不需要 join、不需要跨表加锁、不需要两阶段提交。任何"负载表 + 状态表"的拆分都会把一个原子操作变成两个，然后就要用事务、锁、或者补偿逻辑把它们缝起来。给 agent 设计任务队列时，把"任务内容"和"租约状态"放在同一条记录里，比放到两张表更容易做对。
2. **关键状态不留默认值，是一种防错设计。** `vt` 是唯一没有默认值的列，代价是每个写路径都必须显式给值；收益是"忘记设置延迟"这个错误在插入时就报错，而不是在运行三小时后表现为偶发的重复投递。默认值让错误变得安静，而安静的默认值在分布式场景里是最贵的一种。
3. **可空性要用来表达语义，不要用来图省事。** `last_read_at` 可空是因为 NULL 就是"从未读过"这个事实；`message` 可空只是因为 pgmq 选择不校验负载。两种可空在代码里的后果完全不同：前者必须被 `CASE` 处理，后者可以直接透传。设计表时把这两种情况分开，能省掉大量"这个 NULL 到底是什么意思"的注释。
4. **一个语义在四处各存一份时，必须有升级脚本这个概念。** 列序同时存在于 DDL、复合类型、Rust SQL 常量、Rust 结构体；改一次要改四处，而编译器只看得见后两处。pgmq 的应对是升级脚本里那一大段 `DROP TYPE ... CASCADE` 加遍历所有队列补列——它不是历史包袱，而是"多副本契约"这种设计的必然成本。任何把同一份结构复制到多个语言/多个层的系统，都应该在第一天就把"结构变更脚本"当一等公民，而不是等到第一次改列序时才发现没有地方写。
