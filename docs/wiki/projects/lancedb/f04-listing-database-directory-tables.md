---
project: lancedb
feature: listing-database-directory-tables
title: ListingDatabase 目录即表：一个目录就是一座库
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/database/listing.rs
    symbols: [ListingDatabase, LANCE_EXTENSION, table_name, table_uri, table_names, list_tables, open_table, create_table, lance_dataset_path_hint]
  - path: rust/lancedb/src/utils/mod.rs
    symbols: [validate_table_name, MAX_TABLE_NAME_CHARS, sanitize]
---

# ListingDatabase 目录即表：一个目录就是一座库

## 先讲个场景

你拿到一个现成的目录 `/data/search_db`，里面是十几个名字像 `users.lance`、`orders.lance` 的子目录，没有任何数据库服务在跑，也没有一份中心化的元数据清单文件告诉你「这里有哪些表」。你写 `connect("/data/search_db").execute().await`，然后 `table_names()`，表名就出来了；`open_table("users")` 直接打开对应子目录。你换到 `s3://bucket/search_db`，同样的代码不改一行，表名照样列得出来——只是底层从本地文件系统换成了对象存储。

疑点随之而来。第一，`users.lance` 这个目录名和表名 `users` 之间是什么关系，后缀写死在哪里？第二，如果目录里有一个叫 `notes.lance` 的**普通文件**（不是目录），它算不算一张表？第三，`open_table("../etc/passwd")` 会不会顺着路径逃出库目录？第四，`table_names()` 与 `list_tables()` 都能列目录，它们是一回事吗？第五，如果连接 URI 本身就是 `/data/users.lance`（指到了一张表），为什么不直接当成库用？

这一页回答这些问题，范围停在 `ListingDatabase` 这一层的「名字 → 路径」映射与目录列举。 Lance 数据集内部怎么把列写成文件、清单怎么组织，是 git 依赖里的列式内核，仓内没有源码，这里只写到 `NativeTable::create` / `NativeTable::open_with_params` 接到了哪个 URI 为止。

<figure class="wiki-viz" data-viz="lancedb-listing-array" data-kind="array-segments" data-title="库目录的条目按 common_prefixes 切成表区段：后缀固定、表名与目录名一一对应"></figure>

## 一句话职责

`ListingDatabase` 把一个对象存储前缀（或本地目录）当成数据库：`table_names` / `list_tables` 只取 `list_with_delimiter` / `read_dir_page` 返回的 `common_prefixes`（子目录），用 `table_name` 剥掉固定的 `.lance` 后缀得到表名；`table_uri` 先 `validate_table_name` 校验名字，再拼上分隔符与 `<name>.lance`，把结果交给 `NativeTable` 创建或打开。散落的文件、别的目录、以及 URI 里携带的 query string 都不进入表名集合。

## 机制是什么

### 库与表的对应是约定，不是元数据

源码里那段注释把整个设计压缩成一个例子：`/data` 下有 `/table1.lance` 与 `/table2.lance` 两个子目录，于是得到 `table1` 与 `table2` 两张表。没有中心索引、没有表注册表，唯一规则是「表名 + 固定后缀 = 子目录名」。后缀常量 `LANCE_EXTENSION = "lance"` 定义在 `database/listing.rs`，`dir_suffix` 由调用方 `format!(".{LANCE_EXTENSION}")` 构造一次再传给 `table_name`，避免每个子目录都重新拼一次。

这也解释了为什么换后端不改代码：列举用的是 `ObjectStore` 的 `list_with_delimiter` / `read_dir_page`，本地文件系统与对象存储实现同一个 trait；`ListingDatabase` 只关心返回的 `common_prefixes`，不关心它们来自磁盘还是 S3。

### 只有目录算表，散落文件不算

`table_name(location, dir_suffix)` 的函数体很短：`location.filename()?.strip_suffix(dir_suffix)`，再 `.map(String::from)`，最后 `.filter(|name| !name.is_empty())`。它自己并不检查「是不是目录」——这个判断由调用方完成：`table_names` 和 `list_tables` 都只遍历 `listing.common_prefixes` / `result.common_prefixes`，也就是对象存储已经分离出来的「公共前缀」（子目录），`objects` 里的散落文件根本不会被传进来。源码注释直接点出后果：一个叫 `aaa-loose.lance` 的松散文件不是表，把它列出来只会给出一个「既打不开也删不掉」的名字。

`strip_suffix` 还顺手排除了两类名字：叫 `.lance` 的目录（剥完只剩空串，被 `filter` 掉）与名字里带 `.lance` 但不是结尾的目录（剥不到后缀，`None`）。所以 `users.lance.bak` 不会变成一张表。

### 名字先校验，再拼路径

`table_uri(name)` 的第一步就是 `validate_table_name(name)?`，然后才碰 URI。校验规则在 `utils/mod.rs`：

| 条件 | 结果 |
|---|---|
| 空串、`.`、`..` | `InvalidTableName`，理由 `Illegal table name.` |
| 长度超过 `MAX_TABLE_NAME_CHARS` | `InvalidTableName`，理由含上限数字 |
| 含非 ASCII 字母数字、`-`、`_`、`.` 的字符 | `InvalidTableName`，理由列出允许字符集 |

超长与非法字符两种情况下，错误信息里的 `name` 先过 `sanitize`，它把控制字符全部滤掉——这是防日志注入的考虑，源码注释提到 CVE-2003-0063 这类靠控制字符做文章的历史漏洞。校验通过后才拼路径：`self.uri` 末尾若没有 `/` 或 `\`，按「URI 里有没有 `://`」决定补正斜杠还是平台分隔符；再 `push_str(&format!("{}.{}", name, LANCE_FILE_EXTENSION))`；最后若连接有 `query_string`，把 `?` 加它原样附上。

所以非法名字在**拼路径之前**就被挡下：`../etc/passwd` 含斜杠，压根到不了 `push_str` 那一步。这是「名字先过校验、再拼后缀」这条防线的意义——校验是路径拼接的前置条件，不是事后补救。

### 连接 URI 指到一张表时会给提示

`lance_dataset_path_hint()` 处理一种常见误用：用户把 `connect("/data/users.lance")` 当成库连。它把 URI 去掉尾部斜杠，`rsplit_once(['/', '\\'])` 拆出父目录与末段；末段若能剥掉 `.lance` 且非空，就生成一条提示——「连接 URI 以 .lance 结尾，那是一个 Lance 数据集而不是数据库目录；请连父目录 `{parent}` 再打开表 `{stem}`」。父目录为空时用 `.` 代替。

这条提示只在 `open_table` 的 `TableNotFound` 分支里被加上，而且只在表名来自推导（`derived_location = request.location.is_none()`）时。换句话说，显式给了 `location` 的调用方不会收到这条提示——源码假设他知道自己指向哪里。

<figure class="wiki-viz" data-viz="lancedb-listing-trace" data-kind="trace-path" data-title="open_table 从表名走到实际表目录的轨迹：校验、拼后缀、附 query、交给 NativeTable"></figure>

## 数据结构长什么样

### ListingDatabase 的字段

| 字段 | 作用 |
|---|---|
| `object_store` | 列举与删除用的对象存储实例 |
| `base_path` | 库目录在对象存储里的前缀，`list_with_delimiter` 从这里开始 |
| `uri` | 原始连接字符串，拼表 URI 时作为基底 |
| `query_string` | 连接 URI 里的查询串，拼表 URI 时原样附上 |
| `storage_options` / `storage_options_provider` | 连接级存储选项，建表/开表时继承下去 |
| `read_consistency_interval` | 读一致性间隔，传给 `NativeTable` |
| `new_table_config` | 新表的版本与 manifest 路径配置 |
| `session` | 对象存储与缓存会话，放进读参数 |
| `store_wrapper` | 写路径的存储包装器 |
| `namespace_database` | 带 namespace 参数的操作转发给目录命名空间实现 |

注意有一份字段与「表是什么」无关：`store_wrapper`、`storage_options`、`session` 都是存储访问配置，`namespace_database` 是另一条编目路径。目录即表这件事本身只依赖 `base_path` + `object_store` + `LANCE_EXTENSION` 三个东西。

### 表名的三段表示

同一个表在代码里有三种形态，别混：

| 形态 | 例子 | 出现在哪 |
|---|---|---|
| 表名 | `users` | 用户 API、`validate_table_name` 入参 |
| 目录名 | `users.lance` | 对象存储的 `common_prefixes`、删除时的 `dir_name` |
| 完整 URI | `/data/search_db/users.lance?foo=bar` | `table_uri` 产出，交给 `NativeTable` |

`table_name` 做「目录名 → 表名」，`table_uri` 做「表名 → 完整 URI」，两者互为逆过程但都不处理 query string（前者只在目录末段上工作，后者把连接的 query 原样续在末尾）。

### 两种列举接口

`table_names(TableNamesRequest)` 返回 `Vec<String>`，支持 `start_after` 与 `limit`：先把所有表名 `sort()`，再用 `position(|name| name > start_after)` 找起点、`drain(0..index)` 丢弃前面的，最后 `truncate(limit)`。这是「排序 + 游标」的分页，游标是用户可读的表名。

`list_tables(ListTablesRequest)` 返回 `ListTablesResponse`，带**不透明**的 `page_token`。它调 `read_dir_page(base_path, ReadDirOptions { page_token, limit: limit - tables.len() })`，循环直到 page 满或 token 耗尽。因为非表条目也会占页面名额但被 `filter_map` 丢掉，所以一页返回的表可能少于 `limit`，源码注释明确要求客户端看 `page_token` 而不是靠返回条数判断有没有下一页。`limit == Some(0)` 直接返回空页，因为存储层拒绝零 limit。

两者在遇到 `namespace_path` / `id` 参数时都把请求转给 `namespace_database`——目录列举只负责根命名空间。

### 删除时的目录名拼接

`drop_tables(names)` 对每个名字做 `format!("{}.{}", name, LANCE_EXTENSION)`，再 `self.base_path.clone().join(dir_name)`，然后 `commit_handler.delete(&full_path)` 与 `object_store.remove_dir_all(full_path)`。它有一个刻意的细节：一个名字删失败不会中断后面的名字，所有名字都尝试完，第一个错误作为整个调用的错误返回——源码注释解释这是为了让「一次删光所有表」不会留下半成品，下次同名调用还能接着删。

### 空间画像：为什么没有额外索引

一个库目录里，表元数据与数据文件都躺在各张表的 `.lance` 子目录内；库这一层只做「列目录 + 剥后缀」，不维护任何表清单文件。换句话说，目录结构**就是**编目数据——这正是「目录即表」的物理含义。Lance 数据集内部的文件布局不在本仓，这里只强调库层没有额外的索引或注册表。

<figure class="wiki-viz" data-viz="lancedb-listing-scale" data-kind="space-scale" data-title="库目录的空间画像：库层只有目录条目，内容全在各 .lance 子目录内"></figure>

## 怎么实现的

### 第一步：连接时确定 base_path 与 query

`ListingDatabase::connect_with_options(request)` 解析 URI，把库目录记进 `base_path`、原始串记进 `uri`、查询串记进 `query_string`。后续所有表操作都从这两个字段派生——`table_names` / `list_tables` 以 `base_path` 为列举起点，`table_uri` 以 `uri` 为拼接基底。本地路径与对象存储 URI 在这里不分家，差别只在 `object_store` 里装了哪个实现。

### 第二步：列目录只取 common_prefixes

`table_names` 调 `object_store.list_with_delimiter(Some(&self.base_path))`，拿到 `common_prefixes`（子目录）与 `objects`（散落文件）。它只对前者 `filter_map(table_name)`，然后排序、截取。这一行是「目录即表」的核心实现：**列目录就等于列全部表**，因为编目数据没有第二份。

`list_tables` 走 `read_dir_page`，逻辑相同但分页方式不同：它把 `page_token` 传给存储层，用 `limit - tables.len()` 控制每一页还要多少条；非表条目被丢掉后，如果页面没满且还有 token，就继续读下一页。这里没有 `sort`，源码注释明确说跨调用的顺序不保证稳定。

### 第三步：`table_name` 的三道过滤

`location.filename()?` 取末段（没有文件名就 `None`）；`strip_suffix(dir_suffix)` 剥掉 `.lance`（不是这个结尾就 `None`）；`filter(|name| !name.is_empty())` 排除空串。三道都是 `Option` 组合子，没有显式分支。调用方传进来的 `dir_suffix` 是 `format!(".{LANCE_EXTENSION}")`，只构造一次。

### 第四步：`table_uri` 的校验与拼接

`validate_table_name(name)?` 先挡下非法名字。然后看 `self.uri` 末尾有没有分隔符，没有就按 `has_scheme = uri.contains("://")` 决定补 `/` 还是 `std::path::MAIN_SEPARATOR`——这一步是为了让 `C:\data\db` 这类无 scheme 的本地路径用反斜杠，而 `s3://bucket/db` 用正斜杠。接着拼 `<name>.<LANCE_EXTENSION>`，最后若有 `query_string` 就加 `?` 续上。

测试里专门覆盖了 Windows 风格路径：早先 `Path::join` 会把 `az://container/prefix` 拼成 `az://container/prefix\test.lance`（混入反斜杠），修正后无论 scheme 都用正斜杠，相关断言出现在 `listing.rs` 的测试里。这提醒读者：拼表 URI 不能用通用的 `Path::join`，必须按 URI 语义处理。

### 第五步：create_table 走同一条拼路径

`create_table` 先看请求有没有显式 `location`：有就用它，没有就 `table_uri(&request.name)`。接着从 `write_options.lance_write_params` 取参数，`take_request_creation_overrides` 拿建表覆盖项，`prepare_write_params` 把连接级存储选项继承进去。然后调 `NativeTable::create(&table_uri, &request.name, ...)`。若返回 `TableAlreadyExists`，交给 `handle_table_exists` 按 `CreateTableMode`（`Create` / `ExistOk` / `Overwrite`）处理。

这里的分工值得记住：`ListingDatabase` 决定表落在哪个目录、把什么参数交给底层；真正的落盘、清单提交、版本分配都在 `NativeTable::create` 里，那属于 git 依赖的列式内核，不在本仓。

### 第六步：open_table 继承读参数

`open_table` 同样先看 `request.location`，没有才 `table_uri(&request.name)`。若连接级 `storage_options` 非空或有 provider，它把选项填进 `lance_read_params.store_options`：先取已有 storage options，调 `inherit_storage_options` 补空洞（表级已有同名键保留），再按有没有 provider 选 `with_initial_and_provider` 或 `with_static_options`。随后取用户给的 `ReadParams` 或用默认，设置 `index_cache_size`，最后 `read_params.session(self.session.clone())`。

`NativeTable::open_with_params` 收到的参数里有两个细节与本页主题相关：`HashSet::new()` 表示 listing 数据库不支持服务端查询下推；`request.managed_versioning` 原样透传。若打开失败且 `derived_location` 为真，`TableNotFound` 错误会被 `lance_dataset_path_hint` 包一层提示。

### 第七步：`storage_options=None` 与 `Some({})` 不一样

`open_table` 的注释专门区分这两种状态：`None` 表示使用连接的 session store registry，`Some({})` 会新建一条连接，而这条连接在 Python GC 表对象时会被丢弃，破坏跨表连接复用。所以代码写成「只有连接级选项非空时才改 store_options」——不是微优化，而是连接复用语义的一部分。

### 第八步：namespace 参数会转走

`table_names`、`list_tables`、`create_table`、`open_table`、`drop_table` 等方法的第一件事都是检查 namespace 参数：非空就转给 `self.namespace_database()`。`rename_table` 更直接：只要 cur 或 new namespace 非空就报 `NotSupported`，即使两边都为空也报「rename_table is not supported in LanceDB Embedded」。所以「目录即表」只在根命名空间成立；一旦涉及 namespace，真相源换成目录 manifest 的 `LanceNamespaceDatabase`。

### 第九步：删除是逐个目录递归删

`drop_tables` 对每个名字拼出 `dir_name` 与 `full_path`，先 `commit_handler.delete` 再 `object_store.remove_dir_all`。`NotFound` 被映射成 `Error::TableNotFound`。它故意不让一个失败的名字中断队列——所有名字都试，错误记第一个。这个设计与「目录就是表」直接呼应：删表在物理上就是删那个子目录。

### 第十步：测试怎么锁定边界

`listing.rs` 的测试覆盖了几个关键边界：排序时 `users-archive.lance` 的 `-` 排在 `users.lance` 的 `.` 之前；松散文件 `aaa-loose.lance` 不被当成表，也不被 drop；URI 拼接不会出现反斜杠混进对象存储路径；连接 URI 以 `.lance` 结尾时会给出父目录提示。这些断言把「只有目录算表」「后缀固定」「拼路径要按 URI 语义」三条规则逐条钉住。

## 一次操作里数据怎么变

拿 `/data/search_db` 为例，目录里有 `users.lance/`、`orders.lance/` 两个子目录，外加一个松散文件 `notes.lance` 与一个普通目录 `tmp/`。

| 步 | 动作 | 看到的数据 | 结果 |
|---|---|---|---|
| 0 | `connect("/data/search_db").execute()` | — | `base_path = /data/search_db`，`uri` 原样保存 |
| 1 | `table_names()` → `list_with_delimiter` | `common_prefixes = [users.lance/, orders.lance/, tmp/]`，`objects = [notes.lance]` | 只处理 common_prefixes |
| 2 | `table_name()` 逐个剥后缀 | `users`、`orders`、`None`（tmp）、`None`（notes.lance 不在 prefixes 里） | 得到 `[users, orders]` |
| 3 | `sort()` + `start_after`/`limit` | `[orders, users]` | 返回排序后的表名单 |
| 4 | `open_table("users")` → `table_uri` | `validate_table_name("users")` 通过 | `/data/search_db/users.lance` |
| 5 | `open_table("notes")` | `validate_table_name` 通过，拼出 `/data/search_db/notes.lance` | `NativeTable::open_with_params` 拿到的是散落文件路径，不是目录；报 `TableNotFound` |
| 6 | `open_table("../etc/passwd")` | `validate_table_name` 见 `/` | `InvalidTableName`，路径拼接根本没发生 |
| 7 | `list_tables()` 带 `page_token` | `read_dir_page` 每页返回若干 common_prefixes | 非表条目占页面名额但被过滤，循环继续到页满或 token 耗尽 |

第 4 步与第 5 步的对照最能说明「目录即表」的边界：`notes.lance` 是一个文件，它确实以 `.lance` 结尾、`validate_table_name` 也会放行，但列举那条路从来没把它当表；如果用户硬按名字打开，`table_uri` 照样拼出路径，交给底层后由 `NativeTable::open_with_params` 报找不到数据集。所以「散落文件不算表」的判定发生在列举侧（只看 `common_prefixes`），不是 `table_uri` 侧——这是最容易被误读的一处。

### 名字校验的位置

第 6 步说明校验发生在 `table_uri` 的第一行，早于任何路径拼接。`validate_table_name` 允许的字符只有 ASCII 字母数字、`-`、`_`、`.`，所以 `..` 与 `.` 被专门列为非法，`a/b` 与 `../x` 因斜杠被拒。空串同样被拒。这套规则不依赖底层文件系统——即使对象存储能表示带斜杠的 key，lancedb 这一层也不让表名带它。

### query string 的传递

若连接 URI 是 `s3://bucket/db?foo=bar`，`query_string` 存成 `foo=bar`。`table_uri("users")` 拼出 `s3://bucket/db/users.lance?foo=bar`，底层 Lance 据此选择 commit engine 等参数（f01 已讲过 `engine` / `mirrored_store` 的提取）。删除路径也把 query 附上：`drop_tables` 先把 `?{}` 加到 URI 再交给 `commit_handler_from_url`。所以 query 是连接级属性，会被带到每张表的操作里。

### 两种列举接口在同一次操作里的差别

把 `table_names()` 与 `list_tables()` 放进同一场景对照，能看清它们不是同一段逻辑的两层包装。`table_names` 一次 `list_with_delimiter` 把整个前缀下的子目录拿回来，在内存里排序、按 `start_after` 找起点、按 `limit` 截断；它适合「给我一个可逐字翻页的表名列表」的场景，游标就是上次看到的最后一个表名。`list_tables` 则把分页下推给对象存储：`read_dir_page` 每次只返回一页 `common_prefixes` 与一个不透明 token，调用方用 `limit - tables.len()` 告诉存储层这一页还差几条。后者在表很多、对象存储目录很大的场景下省掉一次全量列举，代价是返回顺序不稳定、且一页可能装不满 `limit` 张表——因为 `tmp/` 这类非表前缀也占着页面名额，却被 `filter_map` 丢掉了。

还有一点在两种路径上都成立：只要请求里带了 `namespace_path`（`list_tables` 看的是 `request.id`），操作就整体转给 `namespace_database`，上面的剥后缀逻辑根本不执行。也就是说，「列目录即列表」只在根命名空间这条路径上成立；一旦进入带 namespace 的表，真相源换成目录 manifest，列举语义也随之改变。理解这一点，才能解释为什么同一个 `Connection` 在不同参数下会看到不同的表集合——不是列举结果不稳定，而是走了两套编目实现。

## 关键取舍

### 取舍一：目录结构即编目，不另建清单

好处是无状态、跨进程与跨后端一致——任何能列目录的存储都能当库，新写入的表立刻出现在列举结果里。代价是「列举」成了 O(目录条目数) 的操作，`list_tables` 因此要做分页循环；而且非表条目会占页面名额，一页可能返回少于 `limit` 张表。这也是为什么 `list_tables` 的注释要求客户端看 `page_token`。

### 取舍二：固定 `.lance` 后缀作为唯一判据

`LANCE_EXTENSION = "lance"` 一个常量把表名与目录名绑定，规则极简。代价是不能用别的后缀、也不能把任意目录当表；叫 `.lance` 的空名目录会被过滤掉，`users.lance.bak` 不是表。这种「约定优于配置」让实现只有几行，但把命名规则写死了。

### 取舍三：校验在拼路径之前

`table_uri` 第一行就 `validate_table_name`，把非法名字挡在路径拼接前。好处是路径穿越、控制字符这类问题在这一层就被消掉，底层不用担心脏输入；代价是表名字符集受限——非 ASCII 字母（中文表名）会被拒。对中文用户这是一个需要提前知道的边界。

### 取舍四：只取 common_prefixes，不看 objects

好处是「松散文件、其它目录一律不是表」，规则清晰；代价是如果用户手工在库目录里放了一个合法名字的文件，它在列举里不存在，按名字打开又会走到底层报 `TableNotFound`——两种失败形态不一致。源码选择让列举侧保持干净，而不是把可疑条目也列出来再在打开侧拒绝。

### 取舍五：namespace 参数转给另一套实现

根命名空间内目录即表，带 namespace 就转给 `LanceNamespaceDatabase`（真相源换成目录 manifest）。好处是两套编目可以共存、迁移路径保留；代价是同一份 API 在不同 namespace 参数下走不同实现，`rename_table` 干脆整体不支持——用户需要从 f01 的连接分叉那层理解自己落在哪条路径上。

## 边界与常见误解

**误解一：以为库里有一份表清单文件。** 没有。`table_names` / `list_tables` 直接列对象存储前缀的 `common_prefixes`，剥掉 `.lance` 就是表名。目录结构本身是编目数据。

**误解二：以为任何 `.lance` 结尾的条目都是表。** 只有子目录算。一个叫 `notes.lance` 的松散文件不会出现在 `table_names` 里；按名字硬打开会拼出它的路径，由底层报 `TableNotFound`。

**误解三：以为 `table_uri` 用通用的 `Path::join` 拼路径。** 不是。它按 `uri.contains("://")` 决定补 `/` 还是平台分隔符，再手工拼 `<name>.lance` 与 query string。测试专门覆盖了对象存储路径混入反斜杠的旧 bug。

**误解四：以为表名可以包含任意字符。** `validate_table_name` 只允许 ASCII 字母数字、`-`、`_`、`.`，并单独拒绝空串、`.`、`..` 与超长名字。非法名字在拼路径前就被 `InvalidTableName` 挡下。

**误解五：以为 `connect("/data/users.lance")` 会自动当成指向表的连接。** 不会。它被当成库目录，打开表失败时才会附带 `lance_dataset_path_hint` 提示改连父目录；显式给 `location` 时连这条提示都没有。

**误解六：以为 `table_names` 与 `list_tables` 是同一个接口。** 前者返回排序后的 `Vec<String>`，游标是表名字符串；后者返回不透明 `page_token`，顺序不保证稳定，且一页可能不足 `limit` 张表。

**误解七：以为 `storage_options=None` 与 `Some({})` 没区别。** `open_table` 的注释明确区分：前者沿用连接的 session store registry，后者新建连接并在 Python GC 表对象时被丢弃，影响跨表连接复用。

**误解八：以为 listing 数据库支持 rename 与服务端下推。** 都不支持。`rename_table` 一律 `NotSupported`；传给 `NativeTable::open_with_params` 的 server-side query 集合是 `HashSet::new()`。带 namespace 参数的操作会转给 `LanceNamespaceDatabase`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/database/listing.rs` | `ListingDatabase` | 目录即表的数据库实现，`base_path` / `uri` / `query_string` 等字段 |
| `rust/lancedb/src/database/listing.rs` | `LANCE_EXTENSION` | 固定后缀 `lance`，表名与目录名的唯一约定 |
| `rust/lancedb/src/database/listing.rs` | `table_name` | 目录末段剥后缀得到表名，三道 `Option` 过滤 |
| `rust/lancedb/src/database/listing.rs` | `table_uri` | 校验名字、按 URI 语义补分隔符、拼 `<name>.lance` 与 query |
| `rust/lancedb/src/database/listing.rs` | `table_names` / `list_tables` | 两种列举：排序 + 表名游标 / 不透明 page_token |
| `rust/lancedb/src/database/listing.rs` | `open_table` / `create_table` | 派生表 URI、继承读/写参数、交给 `NativeTable` |
| `rust/lancedb/src/database/listing.rs` | `lance_dataset_path_hint` | 把表目录误当库目录时的错误提示 |
| `rust/lancedb/src/database/listing.rs` | `drop_tables` | 逐目录删除，失败不中断后续名字 |
| `rust/lancedb/src/utils/mod.rs` | `validate_table_name` | 表名字符集、长度与 `.`/`..` 的校验 |
| `rust/lancedb/src/utils/mod.rs` | `sanitize` / `MAX_TABLE_NAME_CHARS` | 错误信息过滤控制字符、名字长度上限 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/database/listing.rs` 与 `rust/lancedb/src/utils/mod.rs`，本页所有符号的出处。
- [LanceDB 存储文档](https://docs.lancedb.com/storage/)：本地路径与对象存储 URI 的连接方式，`storage_options` 的可用键。
- [Apache Arrow ObjectStore list_with_delimiter API](https://docs.rs/object_store/latest/object_store/trait.ObjectStore.html)：`common_prefixes` 与 `objects` 的区分，是「只有目录算表」的底层依据。

## 与主核 / AI 的关系

主核用中心化的系统表（如 `pg_class`）登记对象，LanceDB 这一层把编目退化成目录结构，用约定换掉了元数据服务。对照这一页，五条工程启示：

1. **约定即接口，但要写清判据。** `.lance` 后缀与「只取 common_prefixes」两条规则撑起了整个编目，代价是散落文件按名字打开时走另一条失败路径。给 agent 写约定式系统时，应同时给出列举侧与访问侧的一致判据。
2. **路径拼接前必须校验名字。** `table_uri` 第一行校验、第二行才拼，是防路径穿越的硬纪律。给 agent 写任何「名字 → 路径」的映射，都应把校验放在拼接之前，并覆盖 `.`/`..`/斜杠/控制字符用例。
3. **URI 不是文件路径。** `table_uri` 按 scheme 选分隔符，专门避开 `Path::join` 在对象存储路径里混进反斜杠的旧 bug。给 agent 写跨后端路径代码时，URI 语义与本地路径语义必须分开。
4. **分页语义要看 token 不看条数。** `list_tables` 一页可能不足 `limit`，因为非表条目占了名额。给 agent 写分页客户端时，应要求以不透明 token 为唯一终止条件，而不是拿返回条数猜。
5. **同一 API 背后的真相源可能不同。** 根命名空间用目录列举，带 namespace 参数转给 manifest 实现；`rename_table` 干脆不支持。给 agent 写封装时，应把「哪条路径、什么真相源、哪些能力不可用」显式暴露，而不是假设所有参数组合都走同一实现。
