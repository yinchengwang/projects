---
project: lancedb
feature: server-info-provenance-structs
title: "两个只做诊断的身份结构：一个「编译进可执行文件的三件套」与它的 Display 兜底、一个「回话节点的身份 + 三段版本 + 四个配置镜像」；以及注释反复点明的「配置不等于实情」"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/server_info.rs
    symbols: [ServerBuildInfo, release, git_sha, build_date, Display, ServerInfo, query_node, lance_version, lancedb_version, function_worker_protocol_version, configured_query_node_image, configured_job_worker_image, configured_sql_job_image, configured_gpu_worker_image]
---

# 两个只做诊断的身份结构：一个「编译进可执行文件的三件套」与它的 Display 兜底、一个「回话节点的身份 + 三段版本 + 四个配置镜像」；以及注释反复点明的「配置不等于实情」

## 先讲个场景

要查「对面那个服务到底是哪个版本」，**最直接的办法是问它一句**。**这个文件的模块注释说：这是「远端服务的出身信息、用来做诊断、但不提交任何查询或作业」。

**于是有两个结构**：一个描述「编译进那个可执行文件里的身份」、一个描述「回答这次 discovery 请求的那个节点」。


第二层麻烦是**「身份与配置怎么区分」**：同一份回话里既有「回话的这个节点是什么」、也有「别人给它配的是什么」。

**两样东西：一个「我是谁」、一个「给我配了什么」。**

**下面按字段一看。**

**两者一起回答「这个服务是谁」。**

**下面逐组看字段。**

**一句结束：一份快照、两分法。**

**下面逐条展开。**

**下面看这些字段。**

**一个说「我是谁」，一个说「给我配了什么」。**

**下面逐组区分。**

**这一页只讲这两个结构、不碰怎么从这个结构里取数据。**
## 一句话职责

`ServerBuildInfo` 三个字段（`release`、`git_sha`、`build_date`），后一个为 `Option<String>`，并有一个 `Display` 把它排成 `release (git sha, built date)`。`ServerInfo` 八字段：三个必填版本串（其中一个是 `u16`）与五个 `Option`（一个是 `query_node`，四个是「配置镜像」）。两个都是 `#[non_exhaustive]`、都 `Serialize + Deserialize`。

## 机制是什么

### `ServerBuildInfo`：两个必填、一个可选

```
pub struct ServerBuildInfo {
    pub release: String,
    pub git_sha: String,
    pub build_date: Option<String>,
}
```

**「构建时间」是可选的**——**注释写「when known」**——**于是「不知道构建时间」是合法的一种。

**而前两个是 `String`、必填**——**于是「一个身份里必须有发布号与提交号」。

**它派生了 `Debug, Clone, PartialEq, Eq, Serialize, Deserialize`**——**两个 `Eq` 说明它是「按值比较」的纯数据。** **于是两份身份可以直接判等（判断「是不是同一版」）。

<figure class="wiki-viz" data-viz="lancedb-f115-server-info-two-sources" data-kind="flow-chart" data-title="一份服务身份：三个必填、五个可选"></figure>

<figure class="wiki-viz" data-viz="lancedb-f115-build-info-display" data-kind="matrix-grid" data-title="一行拼出来的身份串"></figure>

### 那个 `Display` 的一行拼法

```
write!(f, "{} (git {}, built {})", self.release, self.git_sha, self.build_date.as_deref().unwrap_or("unknown"))
```

**三处插值**：**发布号、`git 提交`、`built 时间`。**

**那个 `as_deref().unwrap_or("unknown")` 是关键**——**把 `Option<String>` 变成 `Option<&str>`、再在那个 `None` 时给 `"unknown"`。** **于是「构建时间缺失」在显示时写成 `built unknown`、而不会连括号那一半都没了。

**这条让那行格式在「有」与「没有」两种情形下都收获一个完整的串**——**代价是「缺失」与「一个真的叫 unknown 的构建时间」在打印里同形。** **（后者不会发生——它来自构建环境。

**`write!` 而不是 `format! + write_str`**——**于是零中间分配（除格式化本身）。** **本页只按写法确认这一点。

### `ServerInfo` 的八字段分三组

| 组 | 字段 | 类型 |
|---|---|---|
| 身份 | `query_node` | `Option<ServerBuildInfo>` |
| 版本 | `lance_version`、`lancedb_version`、`function_worker_protocol_version` | `String`、`String`、`u16` |
| 配置镜像 | `configured_query_node_image`、`configured_job_worker_image`、`configured_sql_job_image`、`configured_gpu_worker_image` | 四个 `Option<String>` |

**三组里「版本」那一组三个都必填**——**于是「这个节点用的 Lance 与 LanceDB 是哪个版本、支持的 function worker 协议是哪个版本」都必须答。

**协议版本是 `u16`（一个数字）**——**而另两个是字符串**——**这条「一处用数字、两处用字符串」是按语义分的：** 协议版本是要被比较的、库版本是给人看的。

**「配置镜像」四个都带 `configured_` 前缀、都是 `Option<String>`**——**于是「没配」与「配了某个镜像名」分开。

### 一个结构套另一个：`query_node` 是 `Option<ServerBuildInfo>`

**「回话节点的身份」是那个构建三件套本身**——**一个可选的。**

**注释说它「absent if its identity was not initialized」**——**于是空值有明确的原因：这个节点的身份没被初始化过。** **而不是「查询失败」。


把这两层放在一起看，这一页的主题是**「诊断信息的两分法」**：观测到的、与别人告诉你的。

**注释里那句「请求可以到达不同版本的服务」是这份结构会被误用的根源。**

**`configured_` 那四个前缀的命名与注释是配套的。**
## 数据结构长什么样

### 两个结构各带 `#[non_exhaustive]`

**两处都标了 `#[non_exhaustive]`**——**于是从外面不能直接构造它们、也不能穷尽匹配。**

**这条与「全是 `pub` 字段」放在一起有个意思**：**外面能读能改字段、但不能凭字面量造一个。** **于是「新增一个字段」不会破坏外面的代码。

**而这个属性还意味着**：**外部 crate 里不能写 `ServerInfo { ... }` 这种构造**——**于是这个类型只能被它自己所在的 crate（或反序列化）造出来。

### 两个结构的派生清单相同

**两者都是 `Debug, Clone, PartialEq, Eq, Serialize, Deserialize`**——**六个。**

**`Eq` 而不是只 `PartialEq`**——**于是这两个类型可以当「按值可比较」的。** **而它们没有 `Hash` / `Ord`**——**于是不能直接当 map 的键、也不能排序。**

**`Serialize`/`Deserialize` 让这两个结构能过那条 JSON 通道**——**而这个文件的用途就是「从服务端拿一份这个、给调用方看」。

### `ServerInfo` 的 `u16` 是唯一的数字字段

**八字段里七个是字符串（或可选的字符串）、只有 `function_worker_protocol_version` 是 `u16`。** **于是「协议版本」是被设计成能被数字比较的。

### 「配置镜像」四条注释的措辞对照

**四条注释的措辞值得逐条读**：

| 字段 | 注释原话里的限定 |
|---|---|
| `configured_query_node_image` | 「配置的查询节点镜像、**不是独立观测到的摘要**」 |
| `configured_job_worker_image` | 「**已存在的作业可能保留更早的钉住**」 |
| `configured_sql_job_image` | 「新启动的 SQL 作业所用的 CLI 镜像」 |
| `configured_gpu_worker_image` | 「**不是对一个在跑的 worker 的观测**」 |

**四条里两条点明「不是观测到的」**——**另外两条用别的措辞说「它可能不反映现状」（保留更早的钉住、只对新启动的有效）。** **这不是随口写的注释、而是一个明确的不变量声明。


### 「版本」那三个里有两个是字符串

**`lance_version` 与 `lancedb_version` 都是 `String`**——**注释各说一句「链进那个回答请求的服务端里的那个库的版本」。**

**于是「哪一层的库是哪个版本」被分开报。** **而两者都没有「未知」这个取值——**必填、于是服务端总得给一个。

### 字段名的前缀 `configured_`

**四个配置镜像的字段名都以它开头**——**于是「它是配置、不是事实」这件事写在名字里。** **这条与注释里的限定相呼应。**

### 另一个细节：两个结构都没有 `Default`

**派生清单里没有 `Default`**——**于是不能靠「取默认」造一份空白身份。** **这条让「一份没有发布号的身份」无法被构造。**

**两个结构、三个必填版本、四个配置镜像。**

### 六个派生的取舍

**`PartialEq` 与 `Eq` 同时派生**——**`Eq` 是对「相等关系是自反、传递」的承诺。** **本页只按派生确认，不评价是否合理。**

### 两个结构的体积

**一个三个字符串、一个八个字段**——**它们都是「开源数据、无方法（除 `Display`）」的纯结构。**
## 怎么实现的

### 模块注释一句话说清了用途

**模块顶部那一行 doc 注释：「Remote server provenance for diagnostics without submitting a query or job.」**——**把「诊断」与「不提交查询或作业」两件事绑在一起。** **于是这份身份信息的获取本身不该有副作用。

### `ServerInfo` 的文档也在讲同一个提醒

**它的 doc 注释第二段说：「请求可以到达不同版本的服务——滚动升级期间；配置的镜不代表一个正在跑的作业用的是哪个版本。」**

**这条把「为什么不能拿配置当实情」讲完了**——**两点：** **一、同一个集群里多个请求可能到不同版本；二、配置写的是「打算用什么」、不是「此刻在用什么」。**

**而 `ServerInfo` 的文档第一句「Identity of the query node that answered a discovery request」——「回答这次 discovery 请求的那个节点」**——**于是「这份身份只代表那一个节点」，不代表集群。**

### 为什么「配置镜像」还是要给

**既然它不等于实情、为什么还要放进这份结构？** **本页能给出的解释来自那四条注释：它们是「排查时的一条线索」**——**比如「配的镜像是这个，而作业跑出来不对」本身就是一个值得看的信号。** **这条是从「诊断」这个用途推的、注释没有直说。


`Display` 那个实现在 `impl fmt::Display for ServerBuildInfo` 里——**于是它只是给那个构建身份用、不给整个 `ServerInfo`。**

**`ServerInfo` 八个字段全是 `pub`**——**于是外部能读到每一个。**

**模块里只有两个 `pub struct` 与两个 `impl`**——**没有任何函数常量或测试模块。**
## 一次操作里数据怎么变

某处要展示服务端的出身：**拿到一份 `ServerInfo`**——**于是 `release`/`git_sha`/`build_date` 三样在一个可选的 `query_node` 里、三段版本是必填的、四个配置镜像是四个可选的串。**

要把它打出来：**`format!("{}", build_info)` → 得 `1.2.3 (git abc123, built 2026-01-01)`**——**若 `build_date` 是 `None` → `1.2.3 (git abc123, built unknown)`。**

要判断「回话的这个节点和我以为的是不是同一版」：**拿 `query_node` 里的 `git_sha` 与本地记录比**——**若 `query_node` 是 `None`，那个判断无从做起（注释说了原因是「身份没初始化」）。**

要比较两个节点：**`ServerInfo` 的 `Eq` 让两份直接判等**——**它们相等当且仅当八个字段全相等**——**于是「两个节点的配置镜像不同」也会让它们不等。


第六条是「一次序列化再读回」：**六个派生里有 `Serialize`/`Deserialize`**——**于是这份结构能进 JSON。** **读回后八个字段与原来相等（`Eq`）。**

第七条是「`query_node` 是 `None`、但版本串都在」：**那份 `ServerInfo` 依然完整可用**——**只是「是哪个可执行文件答的」不知道。**

第八条是「一份 `ServerInfo` 被判等」：**八个字段全相等才相等**——**于是「只有某个配置镜像不同」也算不等。**

第九条是「`build_date` 是一个空串、不是 `None`」：**它会被原样打出来（`built ` 后面什么都没有）**——**于是「空串」与「没给」在打印里一个空、一个打 `unknown`。**

第十条是「`function_worker_protocol_version` 被拿来与本地支持的比」：**它是 `u16`、于是直接比大小即可**——**另两个版本串要按版本号规则解析。**

第十一条是「两个 `ServerInfo` 只在一个 `configured_gpu_worker_image` 上不同」：**`Eq` 给假**——**于是「判等」不能当「已知版本相同」的判据。**

第十二条是「一份 `ServerInfo` 被序列化成 JSON」：**八个字段全出去**——**可选的那几个写成 `null` 或省掉、取决于字段上的注解（本页只确认它们都是 `Option`）。**

第十三条是「拿 `ServerInfo` 当键放进一个 `HashMap`」：**做不到**——**它没派生 `Hash`。**

第十四条是「`query_node` 读出来是 `Some(build)`」：**于是 `build.release` 与 `git_sha` 都拿得到**。

第十五条是「`ServerBuildInfo` 喂给 `format!` 的 `{}`」：**走 `Display`**——**于是得到那一行三段的串。**

第十六条是「`query_node` 是 `Some` 但里面的 `release` 是空串」：**照样是 `Some`**——**于是「有身份」与「身份有效」不是一件事。**
## 关键取舍

- **身份单独一个结构。** 可复用；代价是 `ServerInfo` 里多一层 `Option`。
- **`build_date` 可选。** 「不知道构建时间」合法；代价是显示时多一个兜底字面量。
- **`Display` 里用 `unknown` 兜底。** 输出总是完整的；代价是「缺失」与「一个叫 unknown 的值」同形。
- **两个结构都 `#[non_exhaustive]`。** 加字段不破坏外部；代价是外部不能字面量构造。
- **版本用 `String`、协议用 `u16`。** 一个给人看、一个能比较；代价是字段类型不统一。
- **四个配置镜像都是 `Option<String>`。** 「没配」与「配了」分开；代价是四条都只是线索、不是实情。
- **`Actor` 都没标 `Display`**——**只有那个构建身份有。** 代价是「整份 info 怎么打」要调用方自己拼。
- **没有 `Hash`/`Ord`。** 只判等；代价是不能直接当键或排序。


八条取舍的共同背景是**这是一份只读的诊断快照**：它不该用副作用去拿、也不该被当成权威。
## 边界与常见误解

- **配置镜像不等于实情。** 注释里两处点明「不是观测到的」。
- **滚动升级期间同一个集群的多个请求可到不同版本。** 文档里写了。
- **`ServerInfo` 只描述回答那次请求的那个节点。** 不代表集群。
- **`query_node` 为空的意思是「身份没初始化」。** 不是查询失败。
- **`ServerBuildInfo` 的 `Display` 在构建时间缺失时打 `unknown`。** 输出仍完整。
- **两个结构都 `#[non_exhaustive]`。** 外部不能字面量构造。
- **没有 `Hash`/`Ord`。** 不能当键、不能排序。

- **两个结构都没有 `Default`。** 造不出一份空白身份。
- **`query_node` 为空时 `ServerInfo` 仍可用。** 版本串照样在。
- **某个配置镜像不同也算不等。** 八个字段全比。
- **空串与 `None` 的打印不同。** 一个空、一个 `unknown`。
- **协议版本是数字、可直接比。** 另两个是串。
- **`Eq` 判等包含配置镜像。** 不等不代表版本不同。
- **`ServerInfo` 不能当 map 的键。** 没派生 `Hash`。
- **可选字段到 JSON 的写法本页不下断言。** 只看它是 `Option`。
- **拿到 `Some` 才谈得上哪个提交。** 否则只是 `None`。
- **`build_date` 缺省时 `Display` 打 `unknown`。** 输出照样完整。
- **配置镜像只配了「打算用」的。** 不是观测。本页只按注释确认。
- **`{}` 打构建身份走那个 `Display`。** 得三段串。
- **`{:?}` 才走 `Debug`。** 默认派生。
## 源码落点

- [模块注释：诊断、不提交查询或作业](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/server_info.rs#L1-L8)：`Remote server provenance for diagnostics without submitting a query or job.`。
- [`ServerBuildInfo` 的三个字段](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/server_info.rs#L10-L20)：`release`、`git_sha`、`build_date: Option<String>`、`#[non_exhaustive]`。
- [那个 `Display` 的 `as_deref().unwrap_or("unknown")`](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/server_info.rs#L22-L29)：`"{} (git {}, built {})"`。
- [`ServerInfo` 的文档与八字段](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/server_info.rs#L31-L57)：`query_node: Option<ServerBuildInfo>`、`lance_version`、`lancedb_version`、`function_worker_protocol_version: u16`、四个 `configured_*_image`。
- [四条配置镜像注释的限定措辞](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/server_info.rs#L44-L57)：`not an independently observed digest`、`existing jobs can retain earlier pins`、`Configured GPU worker image, not an observation of a running worker`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/server_info.rs`，本页所有符号的出处。
- [`#[non_exhaustive]` 参考](https://doc.rust-lang.org/reference/attributes/type_system.html#the-non_exhaustive-attribute)：本页只用它确认「该属性让外部 crate 不能构造或穷尽匹配这个类型」这条语义。

## 与主核 / AI 的关系

这是一对只做诊断的身份结构：一个构建三件套加一处 `Display` 兜底、一个八字段的节点身份（三版本、一节点身份、四个配置镜像）。需要记住的三条边界是——配置镜像说的是「打算用什么」不是「此刻在用什么」、`query_node` 为空表示「身份没初始化」、以及这两个结构都带 `#[non_exhaustive]` 因而外部不能字面量构造。把第一条当成真实版本信息，会在滚动升级期间读到一份过时的「版本」、并据此做出错误的判断。
