---
project: lancedb
feature: name-validation-single-pass
title: "名字校验：七类对象共用一套字符白名单，两条路径分叉，以及报错前那一次控制字符清洗"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/utils/mod.rs
    symbols: [MAX_TABLE_NAME_CHARS, MAX_NAMESPACE_NAME_CHARS, MAX_NAMESPACE_COMPONENTS, MAX_VIEW_NAME_CHARS, MAX_SECRET_NAME_CHARS, MAX_FUNCTION_NAME_CHARS, MAX_PROPERTY_GRAPH_NAME_CHARS, MAX_DB_NAME_CHARS, sanitize, validate_table_name, validate_view_or_namespace_or_secret, validate_namespace_component, validate_namespace, validate_secret_name, validate_secret_reference, validate_view_name, validate_view_reference, validate_property_graph_name, validate_property_graph_reference, validate_function_name, validate_database_name]
---

# 名字校验：七类对象共用一套字符白名单，两条路径分叉，以及报错前那一次控制字符清洗

## 先讲个场景

表、命名空间、视图、密钥、函数、属性图、数据库——七类对象各有自己的名字规则。如果每类各写一份校验，规则会慢慢漂移：表名允许点号而视图名不允许，某天改一处忘了另一处，就会出现「同一个字符串在这里合法、在那里非法」。

LanceDB 的做法是把七类比成两条路径：**表名走一条独立实现**，其余六类共用一条通用实现，只在「长度上限」与「报错文案」上不同。函数名是唯一的例外——它连点号与短横线都不允许。

校验发生在对象被创建之前，作用是把非法名字挡在「拼路径」之前。这一步一旦放过，非法名会直接变成对象存储里的键或本机目录名，事后清理要按同样的规则再判一遍才知道该删什么。

还有一层现实压力：对象存储的键没有「目录」概念，`events/2026` 与 `events.2026` 在那里是两个不同的键，而在本机文件系统上前者是两级目录、后者是一级。同一个校验函数要同时服务这两种后端，白名单里放不放斜杠就成了必须明说的约定。

## 一句话职责

`utils/mod.rs` 里八个 `validate_*` 函数构成名字校验层：`validate_table_name` 独立实现，`validate_view_or_namespace_or_secret` 是通用实现，`validate_function_name` 与 `validate_database_name` 各自实现。三类 `validate_*_reference` 是「名字 + 所在命名空间路径」的组合校验。所有报错前都会把输入过一遍 `sanitize`。

## 机制是什么

### 两条实现路径与一个共用白名单

`validate_table_name` 与 `validate_view_or_namespace_or_secret` 的判定条件**完全相同**：`is_empty() || == "." || == ".."` 三条并列，长度超限，字符集合检查。差异只有两处：错误类型（前者 `Error::InvalidTableName { name, reason }`，后者 `Error::InvalidInput { message }`）与文案。

字符白名单也相同：`c.is_ascii_alphanumeric() || c == '-' || c == '_' || c == '.'`。也就是说「表名允许的字符」与「视图名允许的字符」是同一集合，区别只在长度上限——表名 128、命名空间组件 64、其余的视图/密钥/图名 128。

这个设计把「字符规则」收敛成一份，把「长度与错误类型」按对象分开。**代价是表名的报错类型与其余六类不同**，调用方若要统一处理得分别匹配。

<figure class="wiki-viz" data-viz="lancedb-f100-name-validation-paths" data-kind="flow-chart" data-title="两条实现路径：表名独立、其余六类共用，函数名与数据库名各自分叉"></figure>

### 三段校验的顺序是固定的

两条路径都是先判「空或点或双点」，再判长度，最后判字符。顺序不能换：`"."` 长度只有 1，若先判长度它会通过；而一个超长的非法字符串若先判字符，报错文案会指向「字符非法」而不是「太长」——调用方看到的第一条错误未必是最根本的问题。

`.is_empty()` 与 `== "."`、`== ".."` 并列在一起，而不是分开写，是因为它们同属「不是一个名字」：空串、单点、双点都是路径操作里的特殊值，而不是格式错误。把它们放进同一个分支让报错文案统一为「非法名字」。

### sanitize 只删控制字符

`sanitize(input)` 的实现是一行：`input.chars().filter(|c| !c.is_control()).collect()`。注释说明目的是「变成可以安全记录到日志的形式，删除可能被用于 CVE-2003-0063 这类漏洞的控制字符」。

这是一道**只作用于报错文本**的处理：校验判定用的是原始输入（`name.len()`、`chars().all(...)` 都在原串上），只有进入 `reason`/`message` 时才换成 `sanitize(name)`。于是「判定用原文、展示用净化」这条分界很清晰——把 sanitize 当成输入预处理器会改变判定结果。

更细的一处：长度判断里 `name.len()` 是**字节数**，而这几个名字都限定 ASCII 白名单，因此对合法输入字节数等于字符数；但对含多字节字符的非法输入，「超过 128 字节」会先于「字符非法」触发。这是顺序与度量单位共同造成的一个可见后果。

<figure class="wiki-viz" data-viz="lancedb-f100-name-validation-sanitize" data-kind="matrix-grid" data-title="同一个字符串在判定、长度与报错三处分别被怎样读"></figure>

## 数据结构长什么样

### 八个长度上限与一个分量上限

| 常量 | 值 | 作用于 |
|---|---|---|
| `MAX_TABLE_NAME_CHARS` | 128 | 表名 |
| `MAX_NAMESPACE_NAME_CHARS` | 64 | 命名空间的**单个分量** |
| `MAX_NAMESPACE_COMPONENTS` | 10 | 命名空间的**分量个数** |
| `MAX_VIEW_NAME_CHARS` | 128 | 视图名 |
| `MAX_SECRET_NAME_CHARS` | 128 | 密钥名 |
| `MAX_FUNCTION_NAME_CHARS` | 128 | 函数名 |
| `MAX_PROPERTY_GRAPH_NAME_CHARS` | 128 | 属性图名 |
| `MAX_DB_NAME_CHARS` | 64 | 数据库名（含斜杠分隔的整段） |

九个常量全是 `usize` 的私有 `const`，不是可配置项。它们的量级分两档：64 用于「要拼进路径层级」的东西（命名空间分量、数据库名），128 用于终端对象。这暗示了一条未写在注释里的直觉——**层级越深、可拼段越多，单段就限制得越短**。

注意命名空间是唯一出现两个上限的对象：单分量 64、分量数 10。两者是独立的检查，不是「总长度 ≤ 某个值」。

### 两类错误类型与两套文案

| 入口 | 错误变体 | 报错携带什么 |
|---|---|---|
| `validate_table_name` | `Error::InvalidTableName { name, reason }` | 结构化字段：净化的名字 + 原因串 |
| 其余六类 | `Error::InvalidInput { message }` | 一句话，把对象类别拼进模板 |

这两套形态的差别不只是美观：`InvalidTableName` 把名字与原因分成两个字段，调用方可以只取 `name` 用于展示、只取 `reason` 用于分类；而 `InvalidInput` 只有一个 `message`，要拿其中任一部分都得解析字符串。表名之所以被单独建模，是因为它是最高频的建/开表入口。

`validate_view_or_namespace_or_secret` 的第三个参数 `kind` 也是为文案服务的：`"namespace component"`、`"secret name"`、`"view name"`、`"property graph name"` 都由调用方传入，通用实现只负责把 `kind` 拼进「Illegal {kind} '{input}'」这类模板。于是六类的报错句式一致、只有类别词不同——这既省掉六份重复实现，也让新增对象类型时只需要多传一个 `kind` 与一个长度常量。

通用实现的第二个参数是 `max_len`，而不是读某个常量：长度上限由调用方按对象类型传入。这让同一份实现能服务 64 与 128 两档，也让「哪类对象用哪档」这件事留在各自的入口函数里，而不是藏进通用的分支。

### 三类 reference 是组合而不是新规则

`validate_secret_reference`、`validate_view_reference`、`validate_property_graph_reference` 的实现都是两句话：先 `validate_namespace(namespace_path)?`，再调对应的单名校验。

于是「引用」不引入新的字符或长度规则，只是把「路径合法性」与「名字合法性」串起来。这三对函数是六个入口：三对对应三种对象，表名与函数名没有对应的 reference 版本。

缺的这两类有共同点：表由「库 + 表名」定位，但库名与表名的校验分别发生在连接层与建表层，不在这里合成一个 `validate_table_reference`；函数由「库 + 函数名」定位，同理。也就是说 reference 型校验只为「需要跨命名空间引用」的对象提供，而三对恰好覆盖了这类对象。

## 怎么实现的

### 命名空间多两条结构性规则

`validate_namespace` 除了逐个分量调用 `validate_namespace_component`，还额外检查两条：

其一，若 `namespace.len() > 1` 且首分量为 `"public"`，直接报 `InvalidInput`，文案是「以 public 开头的命名空间不能有多个分量」。这条规则没有任何格式上的理由，它是语义约定——`public` 是保留根，只能在单分量时出现。

其二，分量数超过 `MAX_NAMESPACE_COMPONENTS`（10）报错。

两条检查在逐分量校验**之前**执行，因此「分量数太多」会先于「某个分量非法」报出。这与三段校验的顺序原则一致：结构性问题优先于格式问题。

### 函数名与数据库名各自的特例

`validate_function_name` 的白名单是 `is_ascii_alphanumeric() || c == '_'`——**没有短横线与点号**。注释直接写明「这些不允许短横线或点号」。所以一个合法的表名 `my-table.v2` 不能直接当函数名。

`validate_database_name` 则相反，白名单**多加了斜杠**：`is_ascii_alphanumeric() || '-' || '_' || '.' || '/'`。判完字符后还要 `split('/')` 逐段检查两件事：空分量（连续斜杠或以斜杠结尾）与 `.`/`..` 分量。于是「数据库名可以含斜杠」与「表名不能含斜杠」形成对照——前者是路径式的，后者是单段式的。

还有一处不对称值得记：`validate_database_name` **不检查 `is_empty()`**。空串长度 0、字符集合检查对空迭代器恒为真、`split('/')` 得到一个空分量——于是空串会在最后的分量检查里被拦下，报的是「invalid empty path component」而不是「非法名字」。

<figure class="wiki-viz" data-viz="lancedb-f100-name-validation-namespace" data-kind="layer-graph" data-title="引用校验的两层：先路径后名字，命名空间内部再分结构与分量"></figure>

## 一次操作里数据怎么变

设有人要创建一个名为 `events.2026` 的表。`validate_table_name` 先判它不是空、不是 `.`、不是 `..`；长度 11 小于 128；逐字符检查——`e`…`s` 是字母、`.` 在白名单里、`2026` 是数字，全部通过，返回 `Ok(())`。这一步之后表名才被拿去拼 `<name>.lance` 目录。

若名字是 `events/2026`：字符检查在 `/` 处失败，报 `InvalidTableName`，`reason` 是「Only alphanumeric characters, dashes, underscores, and periods are allowed in table names.」，`name` 字段是 `sanitize(原串)`。

若名字是 `events\u{0007}2026`（含一个 BEL 控制字符）：长度判断通过（字节数仍小于 128），字符检查在 BEL 处失败，`reason` 走字符分支，而 `name` 字段里那个 BEL 已经被 `sanitize` 删掉，日志里看到的是 `events2026`。**注意此时展示的名字与实际输入不同**——这正是净化想要的效果，也让「按日志里的名字去查代码」变成不可靠的定位手段。

再看命名空间 `["public", "team_a"]`：长度 2 大于 1，首分量是 `public`，命中第一条结构规则，直接报「以 public 开头的命名空间不能有多个分量」，连分量字符检查都没跑。

换成 `["team_a", "team_b"]`：结构规则通过、分量数 2 不超过 10、两个分量各自 6 字符不超过 64 且字符全合法，返回 `Ok(())`。若把其中一个换成 `team/a`，分量的字符检查在 `/` 处失败——命名空间分量与表名一样不允许斜杠。

最后换成函数名 `my-function`：白名单不含短横线，在 `-` 处失败。把同一字符串当表名校验则通过——这就是两条路径分叉在具体输入上的样子。

再看一个长度与字符同时不合法的输入：128 个 `!` 组成的串。长度判断先跑，`name.len()` 已超上限，报的是「名字太长」而不是「字符非法」；而 128 个字母组成的串长度恰好等于上限、字符也全合法，通过。若把这串换成 128 个多字节汉字，`name.len()` 会数出 384 字节，同样先报「太长」——尽管它其实还只是 128 个字符。这条差别只在非法输入上可观察，却足以让「按字符数估算是否超限」的判断失准。

最后看引用校验的顺序效果：`validate_view_reference("bad/name", &["team_a"])` 先校验命名空间路径 `["team_a"]`（合法），再校验视图名 `bad/name`（在 `/` 处失败）。若把参数换成 `validate_view_reference("ok_name", &["public", "x"])`，报错来自路径的 `public` 规则而不是名字——因为路径校验在前。

## 关键取舍

- **六类共用一套字符白名单。** 规则只在一处定义，避免漂移；代价是表名的错误类型与其余六类不同，调用方要分两支匹配。
- **长度用字节数而不是字符数。** 与 ASCII 白名单配套，正常输入下等价；代价是含多字节字符的非法输入会先在长度处失败。
- **sanitize 只作用于报错文本。** 判定仍用原串，日志里看到的可能与实际输入不一致；这是为了防止控制字符污染日志。
- **结构性检查排在格式检查之前。** `public` 前缀与分量数先报；代价是「多个问题并存」时调用方看不到后面的格式错误。
- **函数名与表名规则刻意不同。** 函数名更严（无点号无短横线），数据库名更宽（允许斜杠）；代价是用例里同一个字符串在不同入口的结果不同。

## 边界与常见误解

- **`sanitize` 不改判定结果。** 它只在拼错误消息时调用；把日志里的净化串拿去推断校验逻辑会得出错误结论。
- **空串在数据库名校验里不是「非法名字」。** 它最终由 `split('/')` 的空分量检查拦截，报的是「invalid empty path component」，与表名的「Illegal table name.」不同。
- **命名空间的两个上限相互独立。** 单分量 64 与分量数 10 不构成总长度约束；一个 10 段、每段 64 字符的命名空间在两个上限下都合法。
- **`validate_*_reference` 不引入新规则。** 它只是把路径校验与单名校验按顺序串起来，先报的是路径的问题。
- **函数名白名单没有点号。** 带扩展名风格的名字（`fn.v2`）在表上合法、在函数上非法。
- **表名的 `InvalidTableName` 会把原因与名字分开。** 其余六类只有一条 `message`；写统一处理逻辑时不能假设两者同形。
- **`validate_namespace` 先报结构再报格式。** 首分量是 `public` 且有多段时，即使某个分量本身也不合法，先看到的是 `public` 那条。
- **长度上限的度量是字节，注释说的是字符。** 常量名带 `CHARS`，判定用 `len()`；这套等价只对 ASCII 白名单内的合法输入成立，对非法输入不成立。

## 源码落点

- [八个长度常量与 sanitize](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/utils/mod.rs#L29-L113)：九条 `const` 定义与那行 `filter(|c| !c.is_control())`。
- [表名独立实现](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/utils/mod.rs#L115-L142)：三条并列判断、字节长度上限与字符白名单。
- [通用实现](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/utils/mod.rs#L144-L175)：`validate_view_or_namespace_or_secret` 的三段结构与 `kind` 参数化的文案。
- [命名空间的两条结构规则](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/utils/mod.rs#L177-L202)：`public` 单分量限制与分量数上限，以及逐分量委托。
- [三类 reference 的组合写法](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/utils/mod.rs#L204-L235)：先路径后名字的两句实现。
- [函数名与数据库名的特例](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/utils/mod.rs#L237-L307)：函数名不含短横线与点号、数据库名允许斜杠且逐段查空与点号。

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/utils/mod.rs`，本页所有符号的出处。
- [CVE-2003-0063 说明（NVD）](https://nvd.nist.gov/vuln/detail/CVE-2003-0063)：源码注释点名的终端转义序列注入漏洞；本页只用它解释「为什么要删控制字符」这一动机。

## 与主核 / AI 的关系

名字校验是「用户输入进入存储路径」的第一道闸门。这里的几条规则会直接决定哪些名字能被建出来：表名与视图名共用一套字符集、函数名更严、数据库名是路径式的、命名空间受两条结构规则约束。对依赖按名字定位对象、按日志排查问题的流程而言，还需要知道报错文本里的名字可能已被净化——把日志里的字符串当成实际输入回查，会在含控制字符的输入上找不到对应记录。
