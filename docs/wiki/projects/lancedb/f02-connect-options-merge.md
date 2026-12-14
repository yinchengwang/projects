---
project: lancedb
feature: connect-options-merge
title: ConnectBuilder 的三层选项合并：显式值、环境变量与默认值
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/connection.rs
    symbols: [ConnectRequest, ConnectBuilder, apply_env_defaults, ENV_VARS_TO_STORAGE_OPTS, merge_storage_options, api_key, storage_option, namespace_client_property]
  - path: rust/lancedb/src/database/listing.rs
    symbols: [ListingDatabaseOptions, parse_from_map, inherit_storage_options, prepare_write_params, OPT_NEW_TABLE_STORAGE_VERSION]
  - path: rust/lancedb/src/remote/db.rs
    symbols: [RemoteDatabaseOptions, parse_from_map, OPT_REMOTE_PREFIX, serialize_into_map]
---

# ConnectBuilder 的三层选项合并：显式值、环境变量与默认值

## 先讲个场景

你要把一段连接代码交给三个人用：本机开发的小李、跑在容器里的 CI、以及生产机上负责对象存储凭证的运维。你不希望任何人的密钥出现在源码里，但也不想写三份不同配置的连接代码。于是你决定：`api_key` 交给环境变量，`region` 写死在代码里因为三个环境都一样，`storage_option("timeout", "30s")` 显式给出覆盖默认值，`AZURE_STORAGE_ACCOUNT_NAME` 让容器从环境里带进来。

写完你发现几件事需要确认。第一，如果代码里显式给了一个空字符串 `api_key("")`，环境变量里却有真值，最后发请求的是哪个？第二，如果 `region` 显式给出了，环境变量里也有同名值，谁赢？第三，`storage_option` 和 `namespace_client_property` 看起来都是「往 builder 里塞一个键值对」，它们最终会进同一张表吗？第四，`AZURE_STORAGE_ACCOUNT_NAME` 这个环境变量凭什么知道要变成 `azure_storage_account_name` 这个存储选项？第五，如果什么都没给，选项表里是空的还是会填一批默认值？

这一页只回答这五个问题，范围停在「连接请求的选项怎么合并」这一层：从 `ConnectBuilder` 的各个方法，到 `apply_env_defaults`，再到两条路径各自的 `parse_from_map`。至于 `remote_database_*` 键怎么变成 REST 客户端的认证头、`storage_options` 怎么交给对象存储实现，只写到交接边界为止——Lance 的存储与索引内核是 git 依赖，仓内没有源码，不能往下编。

<figure class="wiki-viz" data-viz="lancedb-connect-options-layout" data-kind="struct-layout" data-title="ConnectRequest 里 options 与 namespace_client_properties 两张独立表的字段布局"></figure>

## 一句话职责

`ConnectBuilder` 把每个选项方法都化简成一次 `HashMap.insert`：显式值落进 `ConnectRequest.options`（或 namespace 专属的 `namespace_client_properties`）；`execute_remote` 在解析前用 `apply_env_defaults` 把声明过的环境变量按「键不存在才插入」的规则补进同一张表；`ListingDatabaseOptions::parse_from_map` 与 `RemoteDatabaseOptions::parse_from_map` 各自按前缀挑走自己认识的键，其余当存储选项。所以优先级是「显式值 > 环境变量 > 默认值」，而且**显式的空串也算显式存在**——键在表里就不会被环境变量覆盖。

## 机制是什么

### 三层分别落在哪一行

**显式层**是 builder 方法链。`api_key`/`region`/`host_override`/`sql_host_override` 把值写进 `options`，键分别是 `remote_database_api_key`、`remote_database_region` 等；`storage_option`/`storage_options` 直接把用户给的键写进 `options`；`namespace_client_property` 写进的是另一张表 `namespace_client_properties`。每个方法都返回 `self`，所以调用顺序不影响结果——同一张表里同一键后写覆盖先写，两张表之间互不相干。

**环境变量层**只在远端分支发生：`execute_remote` 先 `let mut merged_options = self.request.options.clone()`，再调用 `apply_env_defaults(&ENV_VARS_TO_STORAGE_OPTS, &mut merged_options)`。当前版本的映射表只有一个条目：`AZURE_STORAGE_ACCOUNT_NAME` → `azure_storage_account_name`。函数遍历映射，对每个条目判断 `std::env::var(env_key)` 读到了值**且** `!options.contains_key(opt_key)`，才执行 `insert`。两个条件缺一不可：环境变量没设就跳过；目标键已经存在（哪怕值是空串）也跳过。

**默认层**散落在两处。一是 `ConnectBuilder::new` 给整个 request 的初值：`read_consistency_interval = None`、`options` 与 `namespace_client_properties` 为空、`manifest_enabled = false`、`session = None`。二是具体选项类型的 `Default`/`unwrap_or_default`：`RemoteDatabaseOptions::parse_from_map` 对没出现的键取默认，`ListingDatabaseOptions::parse_from_map` 同样。`api_key` 还有一条独立的兜底：既没显式设、也没有 oauth 时读 `LANCEDB_API_KEY`，读不到才报缺认证——这条兜底不经过 `apply_env_defaults`，而是 `execute_remote` 里的 `match` 分支直接读环境变量。

### 显式空串为什么压得住环境变量

关键在 `contains_key` 而不是「值是否为空」。如果调用方写了 `.api_key("")`，`api_key` 方法照样执行 `options.insert(OPT_REMOTE_API_KEY, "")`，键就在表里；`apply_env_defaults` 用的是 `!options.contains_key`，看到键已存在就跳过。对 `AZURE_STORAGE_ACCOUNT_NAME` 而言，显式 `.storage_option("azure_storage_account_name", "")` 同理：空串留在表里，环境变量的值不会补进来。

这条规则还和一类真实场景对上：Azure 的账户名有时需要被显式清空以避免继承容器里的旧值。空串在这里不是「没填」，而是「显式填了空」——语义与「键不存在」被 `contains_key` 清楚地分开。源码测试 `test_apply_env_defaults` 直接覆盖了这一点：先塞一个显式值，再设环境变量，断言显式值仍在；清空环境变量后再次调用，显式值还是不变。

### 两张表为什么不合并

`namespace_client_properties` 的 doc comment 写得很明确：这些是「传给等价 namespace 客户端的额外属性」，对本地 `ListingDatabase` 会被合并进背后的 `DirectoryNamespace` 属性，用来放 `table_version_tracking_enabled` 这类**命名空间专有**设置，与存储选项区分开。也就是说它和 `options` 的归属不同：一张进存储/认证解析器，一张进 namespace 客户端。

`execute_remote` 的前置检查把这条边界变成硬约束：`session`、`manifest_enabled`、`namespace_client_properties` 三者只要有一个被提供，远端连接就返回 `NotSupported`。所以 `namespace_client_property` 写多了不是在远端被忽略，而是连接一开始就失败。反过来，在原生路径上它是被 `prepare_namespace_root` / `connect_manifest_enabled_namespace_database` 消费的；`test_connect_with_namespace_client_properties` 验证了 `table_version_tracking_enabled`、`dir_listing_to_manifest_migration_enabled` 这些键确实通过它传下去。

### 两条路径的解析器是镜像

`ListingDatabaseOptions::parse_from_map` 挑出三个 `OPT_NEW_TABLE_*` 键归入 `new_table_config`（`new_table_data_storage_version`、`new_table_enable_v2_manifest_paths`、`new_table_enable_stable_row_ids`），然后**其余所有键**当存储选项收下。`RemoteDatabaseOptions::parse_from_map` 反过来挑 `remote_database_` 前缀的键归认证与 host 配置，`storage_options` 则过滤掉所有以 `OPT_REMOTE_PREFIX` 开头的键，保证不串味。

这解释了一个在 f01 已经出现过、这里要补完的现象：`api_key` 写在本机连接上不报错，是因为它的 `remote_database_api_key` 键被 `ListingDatabaseOptions` 当成「其它键」收进存储选项；而 `storage_option("table_version_tracking_enabled", ...)` 写在 namespace 表里也不会被存储解析器看到。归属是靠**前缀约定 + 两张表**维持的，没有类型系统参与。

### 默认值没有一张总表

值得强调：`apply_env_defaults` 只补它那张映射表里的键，不是「对所有选项填默认」。如果调用方什么都没给，`ConnectBuilder::new` 产出的 `options` 是空的；真正的默认在各解析器里——例如 `RemoteDatabaseOptions` 对未出现的字段取 `None`/`Default`，随后 `execute_remote` 把缺失的 `region` 变成 `InvalidInput`。所以「默认值兜底」这句话的准确含义是：**解析阶段对缺失键取默认，并且某些缺失会变成错误，而不是被环境变量无条件填满**。

<figure class="wiki-viz" data-viz="lancedb-connect-options-machine" data-kind="step-machine" data-title="一次 execute_remote 中选项按显式、环境变量、解析默认三层推进"></figure>

## 数据结构长什么样

### ConnectRequest 的相关字段

| 字段 | 类型 | 初值 | 谁写它 |
|---|---|---|---|
| `options` | `HashMap<String, String>` | 空 | builder 的全部存储/认证选项方法 |
| `namespace_client_properties` | `HashMap<String, String>` | 空 | `namespace_client_property` / `namespace_client_properties` |
| `manifest_enabled` | `bool` | `false` | `manifest_enabled(bool)`，远端路径拒绝为真 |
| `session` | `Option<Session>` | `None` | `session(...)`，远端路径拒绝 |
| `read_consistency_interval` | `Option<Duration>` | `None` | 只读一致性间隔，与选项表无关 |

`options` 是扁平的 `String → String`，没有类型、没有来源标记。后文看到的「来源优先级」不是存在表里的数据，而是**插入顺序 + contains_key 判定**的结果：一旦某个键在表里，就无法区分它是显式给的还是环境变量补的。

### 环境变量映射表

```rust
#[cfg(feature = "remote")]
const ENV_VARS_TO_STORAGE_OPTS: [(&str, &str); 1] =
    [("AZURE_STORAGE_ACCOUNT_NAME", "azure_storage_account_name")];
```

这张表只有一项，写死在 `connection.rs`。换句话说，当前版本里**只有 Azure 账户名走 `apply_env_defaults` 这条通用通道**；`LANCEDB_API_KEY` 走的是 `execute_remote` 里单独的 `match` 分支，两者不要混为一谈。向量库 Wiki 里若看到「所有环境变量统一按三层合并」的说法，是不准确的。

### 远端选项解析器

`RemoteDatabaseOptions` 把 `remote_database_` 前缀的键拆成结构化字段：`api_key`、`region`、`host_override`，加上单独传入的 sql host override；剩余键收进 `storage_options`。`serialize_into_map` 是反方向的镜像，把这些字段写回一张扁平表。所以 `database_options(&remote_opts)` 的实现本质是「序列化到 options map，再由 execute_remote 解析回来」——中间那次往返没有额外校验，校验集中在 `parse_from_map` 与之后的 `ok_or_else`。

### 原生选项解析器

`ListingDatabaseOptions` 的三个 `OPT_NEW_TABLE_*` 键与 `new_table_config` 对应，`serialize_into_map` 同样对称。它的 `parse_from_map` 用一条条件把这三个键排除，剩下的全进 `storage_options`。建表时 `prepare_write_params` 调 `inherit_storage_options`：若连接级选项非空，用 `entry(...).or_insert(...)` 风格把连接级值填进表级选项的空洞——**表级已有同名键则保留表级**。这是三层优先级在建表阶段的延续：表级显式 > 连接级继承 > 存储实现默认。

### 「来源标记」其实不存在

如果把这张表画成「键 + 来源标记」，标记不是数据结构的字段，而是读者依据调用路径推导出的属性：

| 键 | 来源情形 | 判定依据 |
|---|---|---|
| `remote_database_api_key` | 显式 / `LANCEDB_API_KEY` 环境变量 | `match` 分支：显式 `Some` 优先，否则读环境变量 |
| `azure_storage_account_name` | 显式 / `AZURE_STORAGE_ACCOUNT_NAME` | `apply_env_defaults` 的 `contains_key` |
| `region` | 显式 / 缺失报错 | `parse_from_map` 取 `Option`，`ok_or_else` 报错 |
| `table_version_tracking_enabled` | namespace 表专有 | 不在 `options` 表里 |

这张表要连起来读才有意义：前两行说明「显式值先占坑」这条规则在两个位置用了两种写法，第三行说明缺失并不总由默认值兜住——`region` 缺失会直接变成一条 `InvalidInput`，第四行则说明归属不同的键根本不会进入同一张表。换句话说，合并之后表本身丢掉了来源信息，但**在合并发生的那一刻，插入路径仍然保有完整判定**：谁写的、什么条件写的、写没写进去，都能在源码里逐行对上。这也是为什么这一页反复强调「来源是推导属性」而不是「来源字段」——它决定了排障时该去看 builder 调用、环境变量还是解析器，而不是盯着最终的配置表本身。对需要审计配置来源的系统来说，这正是扁平字符串表最典型的代价：写入瞬间信息完备，写入之后信息流失。

<figure class="wiki-viz" data-viz="lancedb-connect-options-diff" data-kind="state-diff" data-title="合并前后选项表的键与来源差异：环境变量只在键不存在时补齐"></figure>

## 怎么实现的

### 第一步：builder 方法只做插入

`api_key` 的整个实现是 `self.request.options.insert(OPT_REMOTE_API_KEY.to_string(), api_key.to_string()); self`。`region`、`host_override`、`sql_host_override` 同形；`storage_option(k, v)` 更直接，直接 `self.request.options.insert(key.into(), value.into())`。`namespace_client_property` 把同一条语句作用在 `namespace_client_properties` 上。

这里没有任何「只能配某类 URI」的校验——那些限制全写在 doc comment 里，以及后置的 `execute_remote` 前置检查里。builder 之间彼此不知道对方的存在，所以 `.api_key("k").storage_option("remote_database_api_key", "other")` 这种混写是后写覆盖先写，没有任何冲突报错。

### 第二步：`new` 定下初值

`ConnectBuilder::new(uri)` 把 URI 存进 `ConnectRequest.uri`，其余字段取上面那张表的初值。这个动作不涉及任何 I/O。换句话说，在用户调用 `.execute().await` 之前，「三层合并」只完成了显式层——环境变量还没读，默认还没取。

### 第三步：`execute_remote` 先拒绝不兼容选项

`execute_remote` 进来先遍历一个三元组列表：`("session", session.is_some())`、`("manifest_enabled", manifest_enabled)`、`("namespace_client_properties", !map.is_empty())`。任一项为真就返回 `Error::NotSupported`，文案是某选项「is not supported for LanceDB Enterprise connections」。这个顺序很重要：即便用户的 `api_key` 已经显式给了，只要同时设了 `namespace_client_property`，连接不会走到合并那一步——它是先拒绝，后合并。

### 第四步：`apply_env_defaults` 补齐 Azure 账户名

`let mut merged_options = self.request.options.clone()` 之后调用 `apply_env_defaults(&ENV_VARS_TO_STORAGE_OPTS, &mut merged_options)`。函数体只有一个 `for` 循环加一个 `if let`，条件是读到环境变量且目标键不在表里。因为传进来的是 `&mut HashMap`，补的值直接进入将要解析的那张表；原来的 `request.options` 不被修改——`execute(self)` 消耗了 self，所以这次 clone 是安全的。

### 第五步：`parse_from_map` 拆出结构化字段

`RemoteDatabaseOptions::parse_from_map(&merged_options)` 按前缀挑键，用 `.filter(|(key, _)| !key.starts_with(OPT_REMOTE_PREFIX))` 把认证键排除出存储选项。解析完立刻 `options.region.ok_or_else(...)`，所以缺 `region` 是最早报出来的错误之一。随后才轮到 api key 的四路 `match`：

| 情形 | 结果 |
|---|---|
| 有 oauth、无显式 key | 用空字符串，不读 `LANCEDB_API_KEY` |
| 有 oauth、有显式 key | 报两者不能同设 |
| 无 oauth、有显式 key | 用显式 key |
| 无 oauth、无显式 key | 读 `LANCEDB_API_KEY`；读不到报缺认证 |

这份 `match` 就是「显式 > 环境变量 > 默认（此处默认报错）」在认证字段上的完整实现。注意显式空串落在第二或第三行：有 oauth 时显式空串也会报冲突，因为 `Some("")` 仍是 `Some`。

### 第六步：oauth 与 header provider 的冲突检查

`oauth_config` 与 `client_config.header_provider` 同设会报 `InvalidInput`。这也是一个「显式存在就算占位」的例子：源码不检查 provider 是否真的有内容，只看 `is_some()`。和 `apply_env_defaults` 的 `contains_key` 一样，判定的是「有没有」，不是「值是什么」。

### 第七步：原生路径的合并在建表时继续

`ListingDatabase` 把连接级 `storage_options` 存进 struct。建表调用 `prepare_write_params` 时，若写参数非空才处理 accessor：连接级选项通过 `inherit_storage_options` 填进表级选项的空洞，表级已有同名键保留表级值；若设了 `storage_options_provider`，用 `StorageOptionsAccessor::with_initial_and_provider` 组合动态凭据，否则 `with_static_options`。`merge_storage_options` 这个函数本身也是同样的语义——先取 `store_params.storage_options().cloned().unwrap_or_default()`，再逐个 `insert` 新键值对，新值覆盖旧值。

这条链把三层优先级又走了一遍：表级显式 > 连接级继承 > provider/静态默认。它和连接期的 `apply_env_defaults` 是两套独立代码，但共享同一条纪律——**已有键不被动，缺失键才被补**。

### 第八步：namespace 表在 `db://` 上直接硬失败

`namespace_client_properties` 虽然是独立表，但它的内容在 `execute_remote` 前置检查里被算作「已提供」。所以哪怕只加了一个键，远端连接也不会进入 `apply_env_defaults`；错误发生在合并之前。这是三层合并的边界条件：**合并规则只对允许走该路径的请求生效**。

## 一次操作里数据怎么变

拿一个同时用到三层的远端连接做例子：`connect("db://x").region("us").storage_option("azure_storage_account_name", "").api_key("")`，容器里设了 `AZURE_STORAGE_ACCOUNT_NAME=prod` 与 `LANCEDB_API_KEY=env-key`。

| 步 | 动作 | `options` 表 | api key 结果 | 说明 |
|---|---|---|---|---|
| 0 | `new("db://x")` | 空 | — | 只有 request 结构，无 I/O |
| 1 | `.region("us")` | `{remote_database_region: us}` | — | 显式层第一键 |
| 2 | `.storage_option("azure_storage_account_name","")` | 上面 + `{azure_storage_account_name: ""}` | — | 显式空串占位 |
| 3 | `.api_key("")` | 上面 + `{remote_database_api_key: ""}` | — | 显式空串占位 |
| 4 | `execute()` → 前置检查 | 不变 | — | 三项不兼容选项都未提供，通过 |
| 5 | `apply_env_defaults` | 不变 | — | Azure 键已存在，环境变量不补 |
| 6 | `parse_from_map` | 拆成结构化字段 | `Some("")` | 显式空串作为 api key 使用 |
| 7 | `ok_or_else(region)` | 不变 | `""` | region 存在，不报错 |
| 8 | api key `match` | 不变 | `""` | `(None, Some(""))` → 用空串，环境变量不读 |
| 9 | 构造 `RemoteDatabase` | 选项被消费 | `""` | 三层合并结束 |

把第 2 步去掉会怎样？`azure_storage_account_name` 键不存在，`apply_env_defaults` 就会插入 `prod`。把第 3 步去掉呢？`remote_database_api_key` 键不存在，`parse_from_map` 得到 `None`，`match` 落到 `LANCEDB_API_KEY` 分支，拿到 `env-key`。两个对照说明同一条规则在两个位置的不同实现：`contains_key` 用于 Azure 键，`Option::is_some` 用于 api key，但都表达「显式值先占坑，环境变量补空缺」。

还有一个容易被误判的时刻是第 4 步与第 5 步的顺序。任何不兼容选项（哪怕只是一个 `namespace_client_property`）都会在第 4 步返回 `NotSupported`，后面的环境变量读取与解析都不会发生。排障时如果看到的是 NotSupported，就不要再去查环境变量——那条路径根本没走到合并。

### 原生路径的对照

换成 `connect("./demo").storage_option("timeout","30s").storage_option("azure_storage_account_name","")`，环境变量同样设了 `AZURE_STORAGE_ACCOUNT_NAME=prod`：这边的 `execute()` 走 `ListingDatabase::connect_with_options`，**不会调用 `apply_env_defaults`**（它只在 `execute_remote` 里）。环境里的 Azure 账户名不会补进来，空串保留。后续建表时 `inherit_storage_options` 把连接级选项传给表级，表级若有同名 `timeout` 则保留表级值。所以「环境变量 > 默认」这一层在本地路径上不存在——这是三层合并最容易被过度推广的地方。

再看一次完全不传任何选项的远端连接：`execute_remote` 仍会 clone 一张空表、仍会调用 `apply_env_defaults`，但容器若没设 `AZURE_STORAGE_ACCOUNT_NAME`，这张表就保持为空；随后 `parse_from_map` 对 `region` 取到 `None`，`ok_or_else` 报缺 region。可见「默认兜底」在这里不等于「填一个可用默认」，而是「缺失时由解析器决定是取 `Default` 还是报错」。把这条与上面的显式空串例子放在一起，三层优先级的全貌才完整：显式键一旦存在就锁定结果；环境变量只在它声明的唯一映射里、且键为空时补位；剩下的缺失交给解析器，可能落成默认值，也可能直接失败。

## 关键取舍

### 取舍一：扁平 map 而不是带来源的结构

`options` 用 `HashMap<String, String>`，显式值、环境变量补的值、默认值都在同一张表里，之后无法区分。好处是 builder 方法极简、新增选项不用改结构体；代价是「空串 vs 缺失」只能靠 `contains_key` 区分，且没有类型检查——`storage_option` 写错一个键也不会在编译期报错。源码用 doc comment 和 `parse_from_map` 的前缀规则承担了这部分约束。

### 取舍二：`contains_key` 而不是「值非空」

如果判定写成「值为空则补」，显式空串就会被环境变量顶掉。选择 `contains_key` 让空串成为有效的显式值，代价是调用方无法表达「我给了这个键但想让环境变量决定值」——想用环境变量就别插这个键。这是一条清晰的二选一契约，省掉了三态（未给/给空/给值）的复杂性。

### 取舍三：环境变量映射表只列 Azure 一项

`ENV_VARS_TO_STORAGE_OPTS` 是写死的单元素数组。好处是行为可预测、不会因为容器里多设了变量就悄悄改变连接；代价是新增一个走通用通道的环境变量必须改 Rust 源码。`LANCEDB_API_KEY` 因此走单独的 `match` 分支——认证字段的优先级和通用存储选项的优先级是两套代码，只是恰好都符合「显式优先」。

### 取舍四：namespace 属性单独成表，且在远端直接拒绝

把 `namespace_client_properties` 从 `options` 拆出来，避免命名空间设置被误当成存储选项。好处是归属清楚、远端可以通过「表非空」一次性拒绝；代价是两个表都要维护序列化/解析逻辑，且用户必须知道哪个键该放哪张表——放错了在原生路径上会变成无人消费的存储键。

### 取舍五：拒绝前置，合并后置

`execute_remote` 先查不兼容选项再做合并。好处是错误发生得早，不会让一个本该失败的连接带着被环境变量改写过的 options 走半程；代价是错误文案只说某个选项不支持，不会提示「你同时设的三个选项里哪个先被检测到」。三元组数组顺序决定了报哪个：`session` → `manifest_enabled` → `namespace_client_properties`。

## 边界与常见误解

**误解一：以为三层合并发生在所有连接上。** `apply_env_defaults` 只在 `execute_remote` 里调用。本地路径与 `manifest_enabled` 路径根本不读那张环境变量映射表；说「所有 URI 都按三层合并」是错的。

**误解二：以为显式空串等于没填。** `contains_key` 与 `Option::is_some()` 都把空串算作已提供。显式 `.api_key("")` 会压住 `LANCEDB_API_KEY`，显式 `.storage_option("azure_storage_account_name","")` 会压住 `AZURE_STORAGE_ACCOUNT_NAME`。

**误解三：以为 `LANCEDB_API_KEY` 也走 `apply_env_defaults`。** 不在 `ENV_VARS_TO_STORAGE_OPTS` 里。它由 `execute_remote` 的 api key `match` 分支单独读取，而且一旦设了 oauth 就不读——通用通道不存在这个例外。

**误解四：以为 `storage_option` 和 `namespace_client_property` 进同一张表。** 前者进 `request.options`，后者进 `request.namespace_client_properties`。两张表在原生路径上分别被存储解析器和 namespace 客户端消费，在远端路径上后者直接触发 `NotSupported`。

**误解五：以为默认值是一批预先插好的键。** `ConnectBuilder::new` 只把两张表置空；真正的默认在各 `parse_from_map` 里对缺失键取 `None`/`Default`，某些缺失会变成 `InvalidInput` 错误。环境变量映射表也只补它列出的键，不是「填满所有默认」。

**误解六：以为 `api_key` 与 `oauth_config` 的冲突发生在建客户端时。** 冲突在 `execute_remote` 解析阶段的 `match` 里就报了，早于 `OAuthHeaderProvider::new`；`oauth_config` 与 `header_provider` 的冲突则在其后一行。两个错误的先后顺序是固定的。

**误解七：以为建表阶段继承会覆盖表级选项。** `inherit_storage_options` 的方向是「连接级填进表级的空洞」，表级已有同名键时保留表级值。所以连接期的显式值并不能覆盖表级显式值——优先级在写路径上又倒了一次。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/connection.rs` | `ConnectRequest` | `options` 与 `namespace_client_properties` 两张表的容器 |
| `rust/lancedb/src/connection.rs` | `ConnectBuilder` | 全部 builder 方法只做 `insert`，`execute` 里三路分派 |
| `rust/lancedb/src/connection.rs` | `api_key` / `storage_option` / `namespace_client_property` | 显式层的三个写入点，分别落到不同表 |
| `rust/lancedb/src/connection.rs` | `ENV_VARS_TO_STORAGE_OPTS` | 单元素映射表：`AZURE_STORAGE_ACCOUNT_NAME` → `azure_storage_account_name` |
| `rust/lancedb/src/connection.rs` | `apply_env_defaults` | 环境变量层：`contains_key` 为假才 `insert` |
| `rust/lancedb/src/connection.rs` | `merge_storage_options` | 写路径的同语义合并：新值覆盖旧值 |
| `rust/lancedb/src/database/listing.rs` | `ListingDatabaseOptions` | 三个 `OPT_NEW_TABLE_*` 键，其余当存储选项 |
| `rust/lancedb/src/database/listing.rs` | `inherit_storage_options` / `prepare_write_params` | 连接级选项继承到表级空洞 |
| `rust/lancedb/src/remote/db.rs` | `RemoteDatabaseOptions` | `remote_database_` 前缀键与存储选项的镜像解析 |
| `rust/lancedb/src/remote/db.rs` | `OPT_REMOTE_PREFIX` | 过滤认证键，防止串进存储选项 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/connection.rs` 的 `apply_env_defaults`、`execute_remote` 与两条 `parse_from_map`，本页所有符号的出处。
- [LanceDB 存储配置文档](https://docs.lancedb.com/storage/)：`storage_options` 的可用键与对象存储凭据来源，builder 的 `storage_option` 文档指向这里。
- [Rust std::env::var 文档](https://doc.rust-lang.org/std/env/fn.var.html)：环境变量读取返回 `Result<String, VarError>`，空串是 `Ok("")` 而非缺失——这正是 `contains_key` 与 `Option` 判定能区分空串的基础。

## 与主核 / AI 的关系

主核的配置系统把「来源」显式存进字段（例如 PG 的 `pg_settings.source` 能区分 default / env / user），LanceDB 这一层把它压缩成了插入顺序。对照这一页，五条工程启示：

1. **「显式 > 环境 > 默认」要落到可判定的条件上。** 这里用 `contains_key` 与 `Option::is_some()` 实现，而不是靠文档承诺。给 agent 写配置合并时，应要求写出「什么算已提供」的判定，并覆盖空串用例。
2. **来源不可追溯是技术债。** 合并后表里只有键值对，事后无法回答「这个值是用户给的还是环境补的」。需要审计或诊断时，必须额外记录来源，不能指望从最终配置反推。
3. **环境变量通道要白名单化。** `ENV_VARS_TO_STORAGE_OPTS` 只有一项，避免了容器环境意外改写配置；给 agent 设计配置入口时也应收窄环境变量映射，而不是把全部环境注入选项表。
4. **拒绝要前置。** 不兼容选项在合并前就被 `NotSupported` 拦下，避免半合并状态继续流动。给 agent 写多路径入口时，先校验路径兼容性，再做默认值填充。
5. **同一优先级可能有多套实现。** 认证字段用 `match`，Azure 键用 `apply_env_defaults`，写路径用 `inherit_storage_options`。表面一致的「三层合并」实际分散在三处代码，改动一处时要同步检查另外两处。
