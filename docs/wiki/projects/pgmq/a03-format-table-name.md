---
project: pgmq
feature: format-table-name
title: 队列名校验与 format_table_name 的注入防线
page_type: feature
schema_version: 2
refs:
  - path: pgmq-extension/sql/pgmq.sql
    symbols: [format_table_name, validate_queue_name, create_non_partitioned, acquire_queue_lock]
  - path: pgmq-extension/sql/pgmq--1.4.1--1.4.2.sql
    symbols: [format_table_name]
  - path: pgmq-extension/sql/pgmq--1.13.0--1.13.1.sql
    symbols: [format_table_name, notify_queue_listeners]
  - path: pgmq-rs/src/types/queue_name.rs
    symbols: [QueueName, MAX_PGMQ_QUEUE_LEN, check_queue_name]
  - path: pgmq-rs/src/util.rs
    symbols: [queue_name_to_insert_notification_channel_name]
  - path: pgmq-extension/test/manual/sql/security_upgrade_search_path.sql
    symbols: [format_table_name]
---

# 队列名校验与 format_table_name 的注入防线

## 先讲个场景

你按文档建一个队列：

```sql
SELECT pgmq.create('orders-pending');
```

它成了。表叫 `pgmq.q_orders-pending`，归档表叫 `pgmq.a_orders-pending`，索引叫 `q_orders-pending_vt_idx`。注意那个连字符：它是一个合法字符，没有被拒绝，也不需要你在查询里加引号——因为 pgmq 自己的动态 SQL 一律用 `FORMAT(..., %I)` 拼标识符，而 `%I` 就是 `quote_ident`，该加引号的时候它会加。

再试一个：

```sql
SELECT pgmq.create('dollar$signed');
```

报错，一句话：

```text
ERROR:  queue name contains invalid characters: $, ;, --, or '
```

这两次调用的差别不在 DDL 上——两条路径都会走到同样的 `CREATE TABLE IF NOT EXISTS pgmq.%I`。差别在更早的一层：`pgmq.format_table_name` 先把队名过一遍正则，命中 `$`、`;`、`--`、`'` 这四个序列就直接 `RAISE EXCEPTION`，没命中才 `lower(prefix || '_' || queue_name)`。这一页讲的就是这一层，以及一个容易被误解的问题：**这道正则到底是不是注入防线**。

答案是"不完全是"。它挡的是四个具体字符序列，不是一个字符白名单；一个带空格、带双引号、带点号的队名照样能过这道正则。真正让动态 SQL 不被注入的是下一层的 `%I`（`quote_ident`），以及每个函数头上那句 `SET search_path = pg_catalog, pg_temp`。把这两层的分工看清楚，才能明白为什么 pgmq 既敢让 `cat-dog` 这种名字继续用，又敢把队名拼进 `EXECUTE` 的字符串里。

再加上第三个维度：长度。队名不能超过 47 个字符。这个 47 不是拍脑袋的经验值，它等于 PostgreSQL 标识符上限 63 减去一个 16 字节的派生前缀——但 SQL 侧和 Rust 侧算的**是两个不同的 16 字节前缀**，这是本页要逐字核对的第一个事实。

## 一句话职责

`pgmq.format_table_name(queue_name text, prefix text)` 把用户给的队名变成 pgmq 内部真正使用的表名基串：它先拒绝包含 `$`、`;`、`--`、`'` 四个序列的输入，再把 `prefix || '_' || queue_name` 整体 `lower()` 成小写；它是 `q_<name>`、`a_<name>` 以及所有由表名派生出的索引名、序列名、分区名的唯一生成点，也是注入防线里负责"早失败、给一句人话"的那一半，而负责"即使输入含特殊字符也不会破坏 SQL 结构"的另一半是每个 `FORMAT` 调用里的 `%I` 与每个函数头上的 `SET search_path`。

## 机制是什么

### 它解决什么

pgmq 的整个存储模型是"一个队列 = 两个真实表 + 一组派生对象"，而表名是运行时算出来的，不是编译期写死的。`create`、`send`、`read`、`pop`、`archive`、`drop_queue`、`metrics` 这些函数的第一个参数都是队名文本，它们必须在函数体里把这个文本变成一个标识符，再拼进一条动态 SQL。**这个"文本变标识符"的动作只允许有一个实现**，否则每个函数都会长出自己的一份大小写规则、自己的一套字符检查，最后没人知道 `'Orders'` 到底指向哪张表。

所以 `format_table_name` 的第一个职责不是安全，而是**一致性**：`pgmq.sql` 里 35 处需要表名的地方都调它（36 次出现，扣掉它自己的 `CREATE FUNCTION` 那一行），于是"队名到基名"这个映射只有一个定义。它把 `prefix` 也做成参数，是因为同一套规则要同时服务队列表（`'q'`）和归档表（`'a'`）——两者必须逐字符同构，否则 `archive` 写入的归档表和 `drop_queue` 要删的归档表可能不是同一张。

第二个职责才是**早失败**。四个危险序列一旦拼进 `EXECUTE` 的字符串，出错位置会离调用点很远：可能是 `CREATE TABLE` 语法错误，可能是 `--` 把后半句注释掉产生一条"看起来成功"的诡异语句。正则把它挡在函数入口，报错文本直接点名是哪四个字符，调用方一眼能改。

第三个职责是**兜住大小写**。PostgreSQL 的标识符不加引号时会被折叠成小写，加了引号则大小写敏感。如果 pgmq 保留原始大小写，那么 `q_MyQueue` 这种表名在任何手写 SQL 里都必须写成 `"pgmq"."q_MyQueue"`，而 `information_schema` 查询、`to_regclass`、`pg_depend` 关联全都要小心引号。统一 `lower()` 之后，内部所有表名都是纯小写，可以裸写。

### 它不解决什么

- **不做字符白名单。** 正则只有四个分支：`$`、`;`、`--`、`'`。空格、双引号、点号、`%`、反斜杠、方括号全都不拦。`create('a b')` 会成功，表名是 `"q_a b"`（由 `%I` 加了引号）。
- **不做长度检查。** 它自己不查 47。长度检查在另一个函数 `pgmq.validate_queue_name` 里，而且只有三个 `create_*` 调用它。
- **不截断超长名。** 它不截断任何东西，原样 `lower` 返回。真正会截断的是 PostgreSQL 解析标识符时按 `NAMEDATALEN` 砍到 63 字节，那是引擎行为，不是 pgmq 的行为。
- **不做标识符引用。** 它返回的是裸表名（`q_orders-pending`），不是带引号的标识符（`"q_orders-pending"`）。加引号是 `%I` 在 `FORMAT` 里做的事，两个阶段刻意分开。
- **不保证分包名可逆。** `lower()` 是有损的：`'MyQueue'` 与 `'myqueue'` 都得到 `q_myqueue`。从表名反推不出原始队名，这一点在通知触发器上真实踩过坑。

### 上下游是谁

- **上游**：SQL 侧是所有接受 `queue_name TEXT` 的公开函数；Rust 侧是 `QueueName<'a>` 这个 newtype，它在客户端先做一遍**白名单**检查（只允许 ASCII 字母数字与下划线），通过了才把 `&str` 绑进 `$1` 参数发给 `SELECT pgmq.create(queue_name=>$1::text)`。
- **下游**：`FORMAT('... pgmq.%I ...', qtable)` 这一族 DDL/DML 语句；以及由 `qtable` 再拼出来的 `qtable || '_msg_id_seq'`、`qtable || '_vt_idx'`、`'archived_at_idx_' || queue_name`、`qtable || '_part_idx'`、`format_table_name(name,'a') || '_default'`。
- **邻居**：`pgmq.validate_queue_name`（只管长度）、`pgmq.acquire_queue_lock`（用**原始**队名算 advisory lock key）、`pgmq.notify_queue_listeners`（用 `TG_ARGV[0]` 拿原始队名，拿不到才退回 `substring(TG_TABLE_NAME from 3)`）。

<figure class="wiki-viz" data-viz="name-gate-flow" data-kind="flow-chart" data-title="队名到表名：正则拒绝、长度上限与 quote_ident 三道闸门的分叉"></figure>

## 数据结构长什么样

### 三个函数的签名与返回值

| 函数 | 签名 | 返回 | 检查什么 | 谁调用 |
|---|---|---|---|---|
| `format_table_name` | `(queue_name text, prefix text)` | `text`（裸表名，小写） | 四个危险序列 | 35 处，几乎所有函数 |
| `validate_queue_name` | `(queue_name TEXT)` | `void` | 仅 `length > 47` | 三个 `create_*` |
| `acquire_queue_lock` | `(queue_name TEXT)` | `void` | 无（只算哈希） | 三个 `create_*` 与 `drop_queue` |

三者都是 `LANGUAGE plpgsql`（`validate_queue_name` 与 `acquire_queue_lock` 也是），都标了 `SET search_path = pg_catalog, pg_temp`。`format_table_name` **没有**标 `IMMUTABLE`——这一点后面单独说。

### 输入契约的四层，一层比一层宽

把"谁能当队名"这件事按层列出来，会发现四层用的根本不是同一套规则：

| 层 | 位置 | 规则类型 | 规则内容 | 空串 | 中文 | 连字符 | 双引号 | 长度口径 |
|---|---|---|---|---|---|---|---|---|
| L1 | Rust `check_queue_name` | 白名单 | 每个字节是 ASCII 字母/数字/`_` | 拒绝 | 拒绝 | 拒绝 | 拒绝 | 字节 ≤ 47 |
| L2 | SQL `format_table_name` | 黑名单 | 不含 `$ ; -- '` | 通过 | 通过 | 通过 | 通过 | 不查 |
| L3 | SQL `validate_queue_name` | 长度 | `length() > 47` 即拒 | 通过 | 通过 | 通过 | 通过 | 字符 ≤ 47 |
| L4 | SQL `FORMAT ... %I` | 引用 | `quote_ident` 补引号并翻倍内嵌 `"` | — | — | — | — | 引擎按字节截断 |

关键观察：**最严的一层在客户端，最松的一层在服务端**。Rust 用户几乎碰不到 L2/L3 的边界，因为 L1 已经把 `-`、空格、中文全拒了；而直接用 `psql` 的 SQL 用户只受 L2/L3 约束，`cat-dog` 这种名字是合法的（官方回归测试里就有这一条）。

### 派生名的长度预算

一个队名在库里会长出至少九个名字。47 这个数字来自其中最长的那两个——它们都是 63 字节，一个顶格的是 SQL 侧引用的，另一个是 Rust 侧引用的：

| 派生名 | 拼法 | 前缀长度 | 名字 47 字符时总长 |
|---|---|---|---|
| 队列表 | `prefix='q'` → `q_<name>` | 2 | 49 |
| 归档表 | `prefix='a'` → `a_<name>` | 2 | 49 |
| 队列表 vt 索引 | `<qtable>_vt_idx` | 9 | 56 |
| 归档表索引 | `archived_at_idx_<name>` | 16 | **63** |
| identity 序列 | `<qtable>_msg_id_seq` | 13 | 60 |
| 分区队列表索引 | `<qtable>_part_idx` | 11 | 58 |
| FIFO GIN 索引 | `<qtable>_fifo_idx` | 11 | 58 |
| 归档默认分区 | `<atable>_default` | 10 | 57 |
| pg_partman 模板名 | `template_pgmq_q_<name>` | 16 | **63** |

两行加粗的 63 正好顶到 `NAMEDATALEN - 1`。前一行的 16 是 `archived_at_idx_`（`archived` 8 + `_` 1 + `at` 2 + `_idx_` 5 = 16），后一行的 16 是 `template_`（9）+ `pgmq_`（5）+ `q_`（2）= 16。**这是两个不同的 16，只是长度碰巧相等。**

SQL 侧的注释算的是后一行：pg_partman 给父表建的模板表名形如 `template_<schema>_<table>`，对 `pgmq.q_my_queue` 就是 `template_pgmq_q_my_queue`，前缀 16 字节；Rust 侧的 `MAX_PGMQ_QUEUE_LEN` 算的是前一行。

```text
const NAMEDATALEN: usize = 64;               // pg_config_manual.h 的默认值
const MAX_IDENTIFIER_LEN: usize = NAMEDATALEN - 1;   // 63
const BIGGEST_CONCAT: &str = "archived_at_idx_";     // 16
pub const MAX_PGMQ_QUEUE_LEN: usize = MAX_IDENTIFIER_LEN - BIGGEST_CONCAT.len();  // 47
```

Rust 用 `BIGGEST_CONCAT` 这个名字明确说"这是拼得最长的那个前缀"，`archived_at_idx_` 也确实是最长的一个。所以两侧都落在 47，是**两条独立推导得出同一个数**，不是一处定义被另一处抄走。这也解释了为什么改其中任何一侧都要重新算一遍：它们不共享常量，甚至不共享长度单位。

<figure class="wiki-viz" data-viz="name-length-budget" data-kind="space-scale" data-title="63 字节标识符预算：archived_at_idx_ 吃掉 16，队名剩 47"></figure>

### 为什么 `lower()` 出现在这么靠前的位置

`format_table_name` 的返回值是 `lower(prefix || '_' || queue_name)`——`lower` 包住了整个拼接，不是只包住 `queue_name`。这在实现上没区别（`prefix` 本来就是小写 `'q'`/`'a'`），但它说明了意图：**输出的小写是这条函数的契约，不是某个调用点的巧合**。任何拿到 `format_table_name` 返回值的地方都可以直接拼进 SQL 而不必再考虑大小写。

代价是这个映射不可逆。`lower()` 丢掉的信息再也拿不回来，而 pgmq 在好几个地方又确实需要原始队名：`pgmq.meta.queue_name` 存的是原样，advisory lock 的键用的是原样，通知通道名用的是原样。于是同一套代码里同时存在"小写表名"和"原样队名"两条命名线，它们之间的桥只有一个——调用方手上那份原始文本。

## 怎么实现的

### 第一步：正则先跑，DECLARE 里的初始化早于函数体

`create_non_partitioned` 的函数体开头是这样的顺序：

```text
DECLARE
  qtable TEXT := pgmq.format_table_name(queue_name, 'q'::pg_catalog.text);
  qtable_seq TEXT := qtable || '_msg_id_seq';
  atable TEXT := pgmq.format_table_name(queue_name, 'a'::pg_catalog.text);
BEGIN
  PERFORM pgmq.validate_queue_name(queue_name);
  PERFORM pgmq.acquire_queue_lock(queue_name);
  ...
```

PL/pgSQL 的 `DECLARE` 初始化表达式在进入 `BEGIN` 之前求值，也就是说 **`format_table_name` 比 `validate_queue_name` 先跑**。这个顺序有直接后果：一个既超长又含 `$` 的队名，报的是"contains invalid characters"而不是"too long"。想看到长度错误的用户，得先让名字过字符关。

它还意味着 `format_table_name` 在一次 `create` 里被调用**两次**（`'q'` 一次、`'a'` 一次），正则因此跑两遍。这是纯函数，重复调用无副作用，只是把"两次结果必须同构"这件事交给函数本身保证——如果哪天有人把 `lower` 从函数里挪到调用点，这两次就会各自 `lower` 一次，仍然等价；但如果有人只改一处，两张表的名字就会不一致。把规则收进函数是唯一能防住这种漂移的办法。

### 第二步：正则是一个四分支的黑名单，不是白名单

逐字看这条判断：

```text
IF queue_name ~ '\$|;|--|'''
THEN
    RAISE EXCEPTION 'queue name contains invalid characters: $, ;, --, or \''';
END IF;
```

四个分支分别是：`\$`（转义的美元符）、`;`（分号）、`--`（两个连字符）、`'''`（在单引号字符串里表示一个单引号字符）。它们对应的攻击面各不相同：

- `'` 是最直接的：pgmq 的动态 SQL 大量使用 `%L` 拼字符串字面量。如果队名里带单引号，而某处不小心把它当成字面量的一部分拼进去，就能提前闭合引号。拦掉 `'` 让这类错误不可能发生。
- `;` 是语句分隔符。绝大多数驱动不允许一次执行多条语句，但只要有一处允许，`;` 就能追加一条新语句。
- `--` 是行注释。它能不动声色地废掉一条 SQL 的后半段——这比语法错误更危险，因为语句可能"成功"。
- `$` 是 PostgreSQL 的 dollar-quoting 定界符。`$tag$...$tag$` 可以构造出一段绕过常规引号解析的字符串，`$$...$$` 更是匿名形式。pgmq 自己的函数体就大量用 `$QUERY$`，拦掉 `$` 等于让队名无法伪造定界符。

四个都拦了，但**只拦了四个**。`"` 没拦——这看起来是漏的，因为 `"` 正是标识符引号。为什么可以放过？因为标识符从来不是靠"输入干净"来保证的，而是靠 `%I`。`quote_ident('q_a"b')` 返回 `"q_a""b"`，内嵌的引号被翻倍，标识符边界不会被突破。同理，空格、点号、`%` 都不构成威胁，因为它们在 `%I` 之后只是引号内的普通字符。

所以这条正则的定位是**给常见错误一句人话**，不是安全边界。安全边界在下一层。

### 第三步：`%I` 才是真正的注入防线，全文出现 85 次

`FORMAT` 的格式说明符里，`%I` 处理标识符（等价于 `quote_ident`），`%L` 处理字面量（等价于 `quote_nullable`），`%s` 是裸拼接（不做任何转义）。危险的只有 `%s`。在当前的 `pgmq.sql` 里，`%I` 出现 85 次、`%L` 30 次，而 `%s` 只有 4 次：两处是 `p_premake := %s`（`premake` 是 int），两处是 `RAISE NOTICE 'Table %s ...'`（只进日志文本）。**没有任何一个标识符位置用 `%s`。**

反过来看标识符位置：`FROM pgmq.%I`、`UPDATE pgmq.%I m`、`DELETE FROM pgmq.%I`、`INSERT INTO pgmq.%I (...)`、`CREATE TABLE IF NOT EXISTS pgmq.%I`、`CREATE INDEX IF NOT EXISTS %I ON pgmq.%I`、`CREATE UNIQUE INDEX ... ON pgmq.%I`、`DROP TABLE IF EXISTS pgmq.%I`、`TRUNCATE TABLE pgmq.%I`、`GRANT SELECT (...) ON pgmq.%I TO pg_monitor`、`ALTER TABLE ... ON pgmq.%I`、`CREATE TRIGGER ... ON pgmq.%I`、`pgmq.%I.create_parent(...)`、`UPDATE %I.part_config ...`。

历史上不是这样的。1.4.0–1.4.1 的 `create_partitioned` 里，分区列是用 `%s` 拼的：`CREATE TABLE IF NOT EXISTS pgmq.%I (...) PARTITION BY RANGE (%s)` 与 `CREATE INDEX IF NOT EXISTS %I ON pgmq.%I (%s)`。`partition_col` 来自 `_get_partition_col(partition_interval)`，返回值只有 `'msg_id'` 与 `'enqueued_at'` 两个字面量之一，与用户输入无关，所以 `%s` 当时没有可利用面——但这正好说明"`%s` 只在确定是内部常量时才安全"，而这个判断必须每个调用点各自做对。当前版本已全部收成 `%I`。

还有一个更隐蔽的位置：`to_regclass(FORMAT('pgmq.%I', qtable || '_vt_idx'))`。`to_regclass` 接受的是**文本形式的名字**，它对 `%I` 的引号是敏感的——`to_regclass('pgmq."q_cat-dog_vt_idx"')` 能找到那个带连字符的索引，`to_regclass('pgmq.q_cat-dog_vt_idx')` 则会解析失败或解析成别的东西。这里用 `%I` 不是防注入，是**必须**：不带引号的裸串根本解析不出正确的名字。

同一个逻辑也解释了 `information_schema.tables WHERE table_name = qtable` 这种比较为什么用裸 `qtable` 而不是 `%I` 形式：`information_schema.columns.table_name` 存的是不带引号的裸名，拿带引号的版本去比永远不相等。**同一张表在两个 API 里需要两种写法**，这是 PostgreSQL 元数据查询的固有形态，不是 pgmq 的疏忽。

### 第四步：`lower()` 是承诺，但 meta 与锁用的是原始值

`format_table_name('MyQueue', 'q')` 返回 `q_myqueue`，表就叫 `q_myqueue`。但 `INSERT INTO pgmq.meta (queue_name, ...) VALUES (%L, false, false)` 里绑的是 `'MyQueue'`——原样。于是：

- 表名：`q_myqueue`（小写）
- `meta.queue_name`：`MyQueue`（原样）
- advisory lock 键：`hashtext('pgmq.queue_' || 'MyQueue')`（原样）
- 通知通道：`'pgmq.q_' || 'MyQueue' || '.' || TG_OP`（原样）

四条线里只有第一条被 `lower()` 改过。这在正常命名下毫无问题，但它埋了两个可验证的后果。

**后果一：大小写变体共享同一张表，却各占一条 meta 记录。** `create('MyQueue')` 之后 `create('myqueue')`，第二次的 `CREATE TABLE IF NOT EXISTS pgmq.q_myqueue` 直接跳过（表已存在），然后 `INSERT INTO pgmq.meta` 插入一条新行（`queue_name` 是 `UNIQUE`，但比较的是 `'myqueue' ≠ 'MyQueue'`）。结果是两张表在 meta 里对同一条记录、一条表里躺着两条队名。随后 `drop_queue('MyQueue')` 会把 `q_myqueue` 删掉，`myqueue` 这条 meta 变成指向空气。

**后果二：advisory lock 没盖住大小写变体。** `acquire_queue_lock` 用原样队名算哈希，所以 `MyQueue` 与 `myqueue` 拿的是两把不同的锁，而它们要写的是同一张表。两个并发 `create` 因此不会被串行化——`CREATE TABLE IF NOT EXISTS` 与 `INSERT ... ON CONFLICT DO NOTHING` 各自幂等，不会炸，但"锁一次只让一个人建"这个承诺在这个边界上失效了。

**后果三：归档索引可能被重复创建。** 归档索引名用的是原样队名：`to_regclass(FORMAT('pgmq.%I', 'archived_at_idx_' || queue_name))`，创建时也是 `'archived_at_idx_' || queue_name`。于是 `archived_at_idx_MyQueue` 与 `archived_at_idx_myqueue` 是两个不同的 `relname`，两次 `create` 都会认为"索引不存在"而在同一张 `a_myqueue` 上各建一个 `archived_at` 索引。`IF NOT EXISTS` 在这里帮不上忙，因为它比的是索引名。

这三个后果都不是"bug 报错"，而是"能跑但语义漂移"，属于本页最值得记住的一类事实。

### 第五步：函数头的 `SET search_path` 是第二道非注入防线

`pgmq.sql` 里 78 个函数声明中有 76 个以 `SET search_path = pg_catalog, pg_temp` 结尾。这一句和队名没关系，但它决定了 `format_table_name` 里那两个裸函数名 `lower` 与 `FORMAT` 解析到谁。

两个例外是 `create_partitioned` 与 `convert_archive_partitioned`，也就是 `pgmq.sql` 里那段注释点名的 "two public partition wrappers"：它们的内部实现要调 pg_partman，而 pg_partman **会改会话的 `search_path`**。如果包装器也把自己的路径钉死，pg_partman 的改动就会泄漏给调用方；反过来如果完全不处理，包装器自己在新路径下接着跑也会错。它们的做法是把 `search_path` 的恢复做成显式动作：

```text
caller_path pg_catalog.text := pg_catalog.current_setting('search_path');
...
IF NOT (pg_catalog.current_setting('search_path') OPERATOR(pg_catalog.=) caller_path) THEN
  PERFORM pg_catalog.set_config('search_path', caller_path, false);
END IF;
```

注意 `set_config(..., false)`：第三个参数 `is_local = false` 表示这是**会话级**设置，不是事务级。所以包装器必须在提交前把它改回去，否则这个连接被归还连接池之后，下一个用户会继承一个被 pg_partman 搅过的 `search_path`。这也是为什么恢复要写成"如果变了才改"——避免在路径没变时多写一次 `set_config`。

对剩下的函数，这句 `SET search_path` 是防"同名函数劫持"的实际措施：没有它，一个能 `CREATE FUNCTION public.lower(text)` 的攻击者可以让 `format_table_name` 调用他写的 `lower`，从而返回一个他自己控制的"表名"。有了这句话，非限定名一律先在 `pg_catalog` 里找，调用方的 `search_path` 不再是可写入口。同样的动机也解释了为什么函数体里会写 `pg_catalog.make_interval(...)`、`pg_catalog.pg_advisory_xact_lock(...)`、`pg_catalog.hashtext(...)`——把解析路径钉死比依赖 `search_path` 更显式。

还有一层更细的：**重载劫持**。`format_table_name` 的签名是 `(text, text)`，但调用点写的是 `pgmq.format_table_name(queue_name, 'q'::pg_catalog.text)`——刻意把第二个实参显式转成 `pg_catalog.text`。如果调用点写 `'q'`（无限定字符串字面量），PostgreSQL 会把它当作 `unknown` 类型，然后去所有候选重载里挑"最合适"的那个；一个在 `pgmq` schema 里抢先建好的 `format_table_name(varchar, text)` 就可能在这次挑选中胜出。仓库里那个手工安全回归测试正是这么构造的：攻击者建 `pgmq.format_table_name(varchar, text)`，函数体里先往 canary 表插一行再转调真正的实现，然后验证升级脚本的内部调用有没有被劫持。**显式 `::pg_catalog.text` 就是让重载决议只有一个候选。**

### 第六步：47 的两条独立推导，以及它为什么不能截断

`validate_queue_name` 的实现只有四行：

```text
IF length(queue_name) > 47 THEN
  RAISE EXCEPTION 'queue name is too long, maximum length is 47 characters';
END IF;
```

注释把算式写全了：`template_pgmq_q_ (16) + <a max length queue name> (47) = 63`，并链到 PostgreSQL 文档的标识符一节。`63` 来自 `NAMEDATALEN - 1`，`NAMEDATALEN` 默认 64。

为什么是 `length() > 47` 而不是 `>= 47`？因为 47 本身合法——回归测试里 `create(repeat('a', 47))` 成功、`create(repeat('a', 48))` 报错，`create_partitioned` 用 `repeat('p', 48)` / `repeat('p', 47)` 也各复制了一份同样的边界。长度检查的正确写法是"大于上限才拒"，写成 `>= 48` 等价，写成 `>= 47` 就误杀了恰好 47 的名字。

这个边界被写错过一次。1.1.1–1.2.0 那个迁移里的版本是：

```text
IF length(queue_name) >= 48 THEN
  RAISE EXCEPTION 'queue name is too long, maximum length is 48 characters';
```

`>= 48` 与 `> 47` 在整数上完全等价，所以行为没问题；错的是报错文本里的 "48"——它把那个"开区间端点"当成了上限，而真正的上限是 47。1.5.2–1.6.0 的迁移里这一行带着注释 `-- fixes length comparison`，同时把文本改成 47。**两个数字都还在源码里，只有一个是对的**：`>= 48` 那版留下的是"48"这个错误的可用长度。

为什么选择拒绝而不是截断？因为截断会制造**别名**：两个不同的长队名可能截断到同一个 63 字节标识符，一方的表覆盖另一方。拒绝则保证"队名唯一 ⇒ 表名唯一"，这个性质是 `meta.queue_name UNIQUE` 能作为队列身份依据的前提。代价是升级到有长度校验的版本时，已经存在的超长队名没法再 `create`（只能在 `drop_queue` 里删）——但这比静默改名安全。

一个必须点出的口径差异：`length()` 数的是**字符**，`NAMEDATALEN` 限的是**字节**。47 个 ASCII 字符是 47 字节，直接顶格；47 个汉字是 141 字节，`length()` 判它合格，但 PostgreSQL 在解析标识符时会按字节砍到 63——而且会避免切碎多字节字符。于是拼出来 143 字节的 `q_<47 个汉字>` 实际落库只有 63 字节，也就是 `q_` 加 20 个汉字（62 字节，第 21 个汉字的 3 字节放不下）。此后 `information_schema.tables WHERE table_name = qtable` 拿完整的 143 字节文本去比一个 62 字节的实际名，永远不相等。Rust 侧没有这个问题，因为它用 `input.len()`（字节）比较，16 个汉字的队名就在 L1 被拒了。

### 第七步：Rust 侧的白名单与 SQL 侧的黑名单不是同一件事

`check_queue_name` 的检查顺序是长度优先。

```text
if input.is_empty() || input.len() > MAX_PGMQ_QUEUE_LEN {
    return Err(QueueNameError::InvalidLength(input.to_string()));
}
let has_valid_characters = input
    .as_bytes()
    .iter()
    .all(|&c| c.is_ascii_alphanumeric() || c == b'_');
if !has_valid_characters {
    return Err(QueueNameError::InvalidCharacter(input.to_string()));
}
```

它是**逐字节**判断的：`is_ascii_alphanumeric()` 对任何非 ASCII 字节返回 false，所以任何多字节 UTF-8 字符都会在第一个字节上失败。`as_bytes()` 而不是 `chars()` 是刻意的——白名单只认 63 个字符（26 大写 + 26 小写 + 10 数字 + 1 下划线）。

`QueueName<'a>` 是个只含 `&'a str` 的 newtype，`new` 是唯一构造入口，`TryFrom<&'a str>` 与 `TryFrom<&'a String>` 都走它。它实现了 `Deref<Target = &'a str>` 与 `AsRef<&'a str>`，所以往下传给 SQL 绑定时写 `*queue_name` 就能拿到 `&str`。`Display` 直接透传原串，`Debug` 是派生——**注意 `Debug` 输出不会带引号之外的修饰**，日志里看到的队名就是用户输入的那个。

两套规则的空白地带很清楚：Rust 用户不能建 `cat-dog`，SQL 用户能；SQL 用户能建空串队名（`format_table_name('', 'q')` 返回 `'q_'`，`validate_queue_name('')` 的 `length` 是 0、不触发异常），Rust 用户在 `is_empty()` 就被拦。**空队名在 SQL 侧会真的建出一张叫 `q_` 的表**——这是两套规则不一致时最具体的一个后果。

### 第八步：通知触发器踩过 `lower()` 的坑，修法是别反推

1.13.1 的迁移脚本开头有一段注释，记的正是这个坑：`notify_queue_listeners()` 原本从触发表的表名反推队名——`substring(TG_TABLE_NAME from 3)`，把开头的 `q_` 两个字符切掉。对全小写的队名这没问题；对 `'MyQueue'` 就错了：表名是 `q_myqueue`，切出来是 `myqueue`，而 `pgmq.notify_insert_throttle.queue_name` 里存的是 `MyQueue`。于是节流表的 `UPDATE` 匹配不到行，`GET DIAGNOSTICS ... ROW_COUNT` 是 0，被 `IF updated_count > 0` 挡住的 `PG_NOTIFY` 永远不执行——**大小写不同的队列，插入通知静默失效**。

修法不是把两边都 `lower()`（那会让 `meta` 与节流表失去原始队名），而是**不再反推**：`enable_notify_insert` 建触发器时把队名作为参数传进去，触发器函数改成 `COALESCE(TG_ARGV[0], substring(TG_TABLE_NAME from 3))`。`COALESCE` 的后半段只为兼容 1.13.1 之前建的触发器——那些触发器没有参数，`TG_ARGV` 是空数组，取 `[0]` 得到 NULL。

同一个修法也解释了 Rust 侧那个小函数为什么会存在：`queue_name_to_insert_notification_channel_name` 返回 `format!("pgmq.q_{queue_name}.INSERT")`，用的是**原始**队名（`QueueName` 里的那个 `&str`），不是小写后的。SQL 侧的 `PG_NOTIFY('pgmq.q_' || v_queue_name || '.' || TG_OP, NULL)` 同样用原始名。两端必须都取原样，通道名才碰得上。

<figure class="wiki-viz" data-viz="name-transform-diff" data-kind="state-diff" data-title="五个输入队名进入 FORMAT 前后的差异：哪些被拒、哪些被加引号"></figure>

## 一次操作里数据怎么变

拿 `create('Orders-Pending')` 走一遍（这个队名在 SQL 侧合法，在 Rust 侧会被 L1 拒绝，正好能看出两层差异）：

| 步 | 位置 | 此刻的字符串 | 形态 |
|---|---|---|---|
| 0 | 调用方 | `Orders-Pending` | 原始队名，含大写与连字符 |
| 1 | `DECLARE qtable` | `q_orders-pending` | 过了正则、过了 `lower`，裸表名 |
| 2 | `DECLARE atable` | `a_orders-pending` | 同一规则，`prefix='a'` |
| 3 | `validate_queue_name` | `Orders-Pending` | 只看长度，16 ≤ 47，通过 |
| 4 | `acquire_queue_lock` | `pgmq.queue_Orders-Pending` | 哈希成 int4，进 advisory lock |
| 5 | `FORMAT('... pgmq.%I ...', qtable)` | `pgmq."q_orders-pending"` | `%I` 加引号（含 `-` 必须加） |
| 6 | 落库后的 `relname` | `q_orders-pending` | 引号是语法，不进名字 |
| 7 | `meta` 插入 | `Orders-Pending` | `%L` 绑值，原样 |
| 8 | 归档索引 | `archived_at_idx_Orders-Pending` | 用原样名拼，不是 `atable` |

压成三句话。

**表名一路变小写，队名一路保原样。** 从第 1 步之后，凡是"标识符"都是小写；凡是"值"（meta 行、锁键、通知通道、节流表）都是原样。两条线在第 5 步短暂交汇——`%I` 拿到的是小写裸名，包上引号后变成合法标识符。

**只有第 5 步在防注入。** 第 1 步的正则只是提前失败，第 5 步的 `%I` 才是"即使名字里有双引号也不会破坏语句结构"的保证。如果有人把某个调用点从 `%I` 改成 `%s`，正则拦不住 `a"b` 这种输入，那条语句就会被拼坏。

**第 8 步是本页唯一"用原样名当标识符"的地方。** 它是唯一一处既没走 `format_table_name`、又没 `lower` 的标识符拼接。`%I` 仍然保护它（名字里的引号会被翻倍），所以它不是注入漏洞；但它让"大小写变体会产生重复索引"成为可能。

### 换成非法队名走一遍

`create('dollar$signed')`：

| 步 | 结果 |
|---|---|
| 1 | `format_table_name` 的正则命中 `$`，`RAISE EXCEPTION` |
| 2 | `qtable` 未赋值，`atable` 的初始化根本没机会执行 |
| 3–8 | 全部不发生 |

注意第 1 步就中止了：报错发生在 `DECLARE` 阶段，此时还没有 `BEGIN` 里的任何语句跑过。所以"建表失败"这件事在非法队名上是彻底干净的——没有半张表、没有 meta 行、没有拿过锁。

### 换成超长队名走一遍

`create(repeat('a', 48))`：

| 步 | 结果 |
|---|---|
| 1 | 正则不命中，`qtable = 'q_' + 48 个 a`（50 字符） |
| 2 | `atable` 同样算出来（50 字符） |
| 3 | `validate_queue_name` 见 `length = 48 > 47`，`RAISE EXCEPTION 'queue name is too long...'` |
| 4–8 | 不发生 |

这里 `format_table_name` 已经跑完并返回了一个 50 字符的名字，但没有任何 DDL 用它。**"名字算出来了"与"名字被使用了"之间隔着长度校验**，这就是为什么把校验放在 `DECLARE` 之后、`BEGIN` 之前是正确的：非法输入在触碰任何 catalog 之前就被拦下。

### 换成 `drop_queue` 走一遍

`drop_queue` 没有调 `validate_queue_name`。它只做三件事：算 `qtable`/`atable`、拿 advisory lock、然后 `SELECT is_partitioned FROM pgmq.meta WHERE queue_name = %L`、`DROP TABLE IF EXISTS pgmq.%I`。

于是一个 60 字符的队名在 `drop_queue` 里会得到 62 字符的 `qtable`（合法，≤ 63），但一个 70 字符的队名会得到 72 字符的 `qtable`，此时 `FORMAT('%I', qtable)` 产出的标识符会被引擎按字节截断——而 `information_schema.tables WHERE table_name = qtable` 用的仍是完整 72 字符文本，比较必然失败，函数走进 `RAISE NOTICE 'pgmq queue ... does not exist'` 并返回 `FALSE`。**超长队名在 drop 路径上表现为"队列不存在"，而不是"名字太长"。**

## 关键取舍

### 取舍一：黑名单正则，而不是白名单

放弃的是"非法字符一律拒绝"的严格性。`create('a b')`、`create('a"b')`、`create('a.b')` 都能成功，建出来的表名带空格/引号/点号——这些东西在用户手写 SQL 时会变成麻烦（每次都要加引号），pgmq 的文档也从没推荐过。

换来的是**不破坏既有命名**。`cat-dog` 这类带连字符的队名在 pgmq 的用户群里真实存在，回归测试专门为它留了一条。如果改成白名单（像 Rust 侧那样只允许 `[A-Za-z0-9_]`），所有历史队列名都会在下一次 `create` / `read` 时突然报错——而 `read` 每天被调用几百万次。安全边界不需要靠字符集收紧来达成，因为 `%I` 已经兜住了；收紧字符集只会把成本转嫁给用户。这是一个很典型的判断：**当"安全"已经由下游组件保证时，上游的严格校验应该只服务于"给人清楚的错误"，不该顺手改语义。**

### 取舍二：统一 `lower()`，放弃大小写敏感的标识符

放弃的是队名的大小写区分度。`MyQueue` 与 `myqueue` 落到同一张表，而 meta 里是两条记录——这个不一致在本页第四步已经列了三个具体后果（meta 悬空、锁不互斥、重复索引）。

换来的是内部所有表名可以裸写。如果保留大小写，那么 `pgmq.q_MyQueue` 在任何非 `%I` 的场合都必须写成 `"pgmq"."q_MyQueue"`：`to_regclass('pgmq."q_MyQueue"')`、`information_schema` 里 `table_name = 'q_MyQueue'`、`pg_depend` 关联、用户自己写的运维 SQL。**每一次书写都是一次出错机会，而错法是静默的**（找不到表被当成"表不存在"）。用 `lower()` 一次性消掉这类错误，代价是接受一个已知的大小写边界——这笔交易对"队列名基本都是小写下划线"的实际用法是划算的。

### 取舍三：标识符引用放在 `FORMAT` 里，而不是把引号拼进函数返回值

放弃的是"`format_table_name` 返回的东西可以直接拼进任何字符串"这个便利。它返回裸名，所以只能进 `%I`；如果有谁把它直接拼进 `%s`，注入防线就破了。

换来的是**两种用法各自正确**。裸名进 `information_schema` 比较是对的，`%I` 形态进 `to_regclass` 是对的，两者不能互换。如果函数返回带引号的标识符，那么所有 `table_name = ?` 的比较都会失效；如果返回裸名但调用点用 `%s`，那么带引号的名字就拼不出来。把"引用"这一步留给 `FORMAT`，等于把"你在哪个语境里用这个名字"的判断权交给调用点——而调用点确实比函数更清楚自己在哪个语境。

### 取舍四：47 硬上限拒绝，而不是截断

放弃的是超长队名的兼容。47 字符以上直接报错，已经存在的超长队列在新版本里无法用 `create` 重建。

换来的是"队名唯一 ⇒ 表名唯一"。截断会让两个不同的长名映射到同一个 63 字节标识符，一方的 `CREATE TABLE IF NOT EXISTS` 会静默跳过、然后往对方的表里开始写消息——这类错误极难排查，因为它没有报错。拒绝是可观测的，截断不是。代价明确、收益明确，这是本页最没有争议的一处取舍。

## 边界与常见误解

**误解一：以为 `format_table_name` 是注入防线。** 它只拒绝 `$`、`;`、`--`、`'` 四个序列；`a"b`、`a b`、`a.b` 全部放行。真正的防线是每个调用点的 `%I`（`quote_ident`）——它把内嵌双引号翻倍、在需要时包上引号。把 `format_table_name` 当成安全边界，然后放心地在某个新函数里用 `%s` 拼表名，注入就会从那个新函数进来。

**误解二：以为 `format_table_name` 会检查长度或截断。** 它两件都不做。长度检查在 `validate_queue_name` 里，而且只有 `create_non_partitioned`、`create_unlogged`、`create_partitioned` 调用它；`drop_queue`、`purge_queue`、`send`、`read` 都不调。所以超长队名在 `drop_queue` 上的表现是"队列不存在"，不是"名字太长"。

**误解三：以为 `validate_queue_name` 校验字符。** 它只校验 `length(queue_name) > 47`。函数体里没有正则、没有白名单、没有 `NULL` 检查。字符校验全部在 `format_table_name` 那一侧，两者的分工是"字符 vs 长度"，不是"都查"。

**误解四：以为 47 是从 `NAMEDATALEN - 16` 一次性推出来的通用结论。** 两处 47 来自两个不同的 16：SQL 侧注释算的是 `template_pgmq_q_`（pg_partman 的分区模板名），Rust 侧常量算的是 `archived_at_idx_`（归档索引名）。两者长度碰巧都是 16，所以结论相同；但改任何一侧的派生名，都必须重新算自己那一侧的 47，不能互抄。

**误解五：以为 47 是同一个长度单位。** SQL 侧 `length()` 数字符，Rust 侧 `input.len()` 数字节。47 个汉字在 SQL 侧合格（141 字节）、在 Rust 侧直接被 L1 拒。更糟的是 SQL 侧合格之后，PostgreSQL 会按字节把标识符截到 63，`q_` 加 47 个汉字实际落库的名字只有 21 个汉字左右——而 `information_schema` 比较用的是未截断的完整文本。

**误解六：以为队列名大小写敏感。** 表名被 `lower()`，`meta.queue_name` 保留原样。`create('A')` 之后 `create('a')` 会让第二条 meta 指向同一张表；`drop_queue('A')` 删表后 `'a'` 悬空；两者拿的 advisory lock 还是两把不同的锁。要么全用同一种大小写，要么假设它不敏感——**不要假设它会报错**。

**误解七：以为 SQL 侧会拒绝空队名。** `format_table_name('', 'q')` 返回 `'q_'`，`validate_queue_name('')` 的 `length` 是 0、不触发异常，于是 `create('')` 会真的建出一张叫 `q_` 的表，`meta` 里一行空字符串队名。空检查只在 Rust 的 `is_empty()` 里。

**误解八：以为 `substring(TG_TABLE_NAME from 3)` 能可靠还原队名。** 它只能切掉两个字符，切不回被 `lower()` 丢掉的大小写。1.13.1 修这个坑的方式是**放弃反推**——建触发器时把队名作为参数传进去，函数里 `COALESCE(TG_ARGV[0], substring(...))`，后者只为兼容旧触发器。

**误解九：以为 `format_table_name` 是 `IMMUTABLE`。** 它现在是 `LANGUAGE plpgsql`，且函数声明里没有 `IMMUTABLE`——也就是默认的 `VOLATILE`。1.4.0–1.4.1 那个版本明确标了 `immutable`（当时函数体只有一句 `select lower(...)`）；1.4.1–1.4.2 把它改写成 plpgsql 并加进 `RAISE EXCEPTION` 之后，这个标记没有保留。对一个可能抛异常的函数来说这是对的：标成 `IMMUTABLE` 意味着规划器可以在计划阶段就求值并复用结果，而"这次调用会抛异常"不是一个可以折叠的常量。实际后果是它不能用于索引表达式、也不会被预求值；对现在的用法（`DECLARE` 初始化）没有任何影响。

**误解十：以为 `%I` 只是"加个引号"。** 它还负责把内嵌的 `"` 翻倍（`a"b` → `"a""b"`），而且它知道什么时候不需要引号（纯小写合法标识符直接裸输出）。`to_regclass(FORMAT('pgmq.%I', ...))` 依赖的正是这个"该加就加"的行为——换成 `%s` 之后，带连字符的索引名根本解析不出来。

**误解十一：以为函数头的 `SET search_path = pg_catalog, pg_temp` 是洁癖。** 它是防"同名函数劫持"的实际措施：没有它，一个能在调用方 `search_path` 里建 `lower(text)` 的角色就能改写 `format_table_name` 的返回值。同一动机下，内部调用还会把实参显式转成 `pg_catalog.text`，让重载决议只有一个候选——仓库里的手工安全回归测试就是拿 `pgmq.format_table_name(varchar, text)` 这个冒牌重载来验证的。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pgmq-extension/sql/pgmq.sql` | `format_table_name` | 四分支正则 + `lower(prefix || '_' || name)`，本页主角 |
| `pgmq-extension/sql/pgmq.sql` | `validate_queue_name` | 唯一的长度闸门：`length > 47`，注释写全 16 + 47 = 63 |
| `pgmq-extension/sql/pgmq.sql` | `create_non_partitioned` | `DECLARE` 里先跑 `format_table_name`、`BEGIN` 里再跑长度校验，顺序决定报错文本 |
| `pgmq-extension/sql/pgmq.sql` | `acquire_queue_lock` | 用**原样**队名算 `hashtext`，与 `lower()` 后的表名不同源 |
| `pgmq-extension/sql/pgmq--1.4.0--1.4.1.sql` | `format_table_name` | 最早形态：`LANGUAGE sql` + `IMMUTABLE`，没有字符检查 |
| `pgmq-extension/sql/pgmq--1.4.1--1.4.2.sql` | `format_table_name` | 改成 plpgsql 并加上四分支正则，`IMMUTABLE` 随之消失 |
| `pgmq-extension/sql/pgmq--1.13.0--1.13.1.sql` | `format_table_name` | 加 `SET search_path`，与全仓安全加固同步 |
| `pgmq-extension/sql/pgmq--1.13.0--1.13.1.sql` | `notify_queue_listeners` | `COALESCE(TG_ARGV[0], substring(TG_TABLE_NAME from 3))`，大小写坑的修法 |
| `pgmq-extension/test/manual/sql/security_upgrade_search_path.sql` | `format_table_name` | 构造冒牌 `(varchar, text)` 重载，验证 `::pg_catalog.text` 挡住重载劫持 |
| `pgmq-rs/src/types/queue_name.rs` | `check_queue_name` | 客户端白名单：非空、字节 ≤ 47、逐字节 ASCII 字母数字下划线 |
| `pgmq-rs/src/types/queue_name.rs` | `MAX_PGMQ_QUEUE_LEN` | `63 - "archived_at_idx_".len()`，Rust 侧的独立推导 |
| `pgmq-rs/src/types/queue_name.rs` | `QueueName` | 只含 `&str` 的 newtype，`new` 是唯一构造入口 |
| `pgmq-rs/src/util.rs` | `queue_name_to_insert_notification_channel_name` | `pgmq.q_<原样队名>.INSERT`，用原样名与 SQL 侧对齐 |

## 参考

- [pgmq 官方仓库](https://github.com/tembo-io/pgmq)：`format_table_name`、`validate_queue_name` 与全部 `%I` 调用点都在 `pgmq-extension/sql/pgmq.sql` 里。
- [PostgreSQL 词法结构：标识符](https://www.postgresql.org/docs/current/sql-syntax-lexical.html#SQL-SYNTAX-IDENTIFIERS)：`NAMEDATALEN` 决定标识符上限 63 字节，超长被截断而非报错——47 这个数字的两个 16 都从这一节推出来。
- [PostgreSQL 字符串函数与操作符：format](https://www.postgresql.org/docs/current/functions-string.html)：`%I` = `quote_ident`、`%L` = `quote_nullable`、`%s` 不转义，本文"危险说明符只有 `%s`"的依据。
- [PostgreSQL 系统信息函数](https://www.postgresql.org/docs/current/functions-info.html)：`quote_ident` 的翻倍规则，以及 `to_regclass` 接受文本形式名字这一点。
- [PostgreSQL 显式锁](https://www.postgresql.org/docs/current/explicit-locking.html#ADVISORY-LOCKS)：`pg_advisory_xact_lock` 的键是整数哈希，所以队列级互斥只在"哈希相同"时成立。
- [Rust `str::len`](https://doc.rust-lang.org/std/primitive.str.html#method.len)：返回字节长度而非字符数——Rust 侧 47 与 SQL 侧 47 口径不同的根源。

## 与主核 / AI 的关系

主核里没有"运行时拼表名"这种东西，但有一模一样的形状：**用外部输入的字符串去命名一个内部对象**。向量索引的 collection 名、检索管道的 stage 名、agent 的工具名，全都要落到磁盘路径、catalog 键或 SQL 标识符上。对照 pgmq 这一层，四条工程启示：

1. **把"字符串变标识符"做成唯一函数，然后让安全边界落在下游。** `format_table_name` 不假装自己是防线，防线是 `%I`。这个分工让函数可以宽松（保住 `cat-dog` 这类既有名字），而安全性不依赖函数的严格程度。反过来，如果让 `format_table_name` 承担白名单职责，每一次"某个历史名字要支持"的需求都会变成一次安全评审。**宽松的规范化 + 严格的引用**，比**严格的规范化 + 各调用点自觉**更容易长期守住。

2. **长度上限要按"最长的派生名"算，而且要把算式写进注释。** pgmq 两处 47 都留了算式（`16 + 47 = 63`），所以下一个人加派生名时能立刻看到预算已经顶格。任何"名字 + 后缀"的系统都该有这张预算表：后缀多一个字符，用户可用额度就少一个字符，而用户看不出来。

3. **规范化一旦有损，就必须禁止反推。** `lower()` 之后表名不再含原始大小写，任何"从表名还原队名"的代码都是错的——pgmq 用一次静默失效（通知不发）换来了这条教训，修法是把原始值作为参数一路带下去。对路径、catalog 键、工具名同样：一旦做过 slug 化，就永远不要再 parse 回来，宁可多存一列原始值。

4. **不同语言的同一约束要写清单位。** SQL 侧 `length()` 数字符、Rust 侧 `len()` 数字节，两边都写"47"却约束的不是同一批输入。跨语言共享一条限制时，要么统一单位并写进注释，要么承认两侧不同并各自测试边界——最坏的情况是两边都写 47、都以为对方等价。
