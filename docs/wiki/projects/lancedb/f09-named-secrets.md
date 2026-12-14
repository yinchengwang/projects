---
project: lancedb
feature: named-secrets
title: 具名密钥按名分发：函数只记名字，服务端解析凭据
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/secrets.rs
    symbols: [SecretInfo, SecretReference, SecretBinding, Env, Unrecognized, kind, variable, secret]
  - path: rust/lancedb/src/connection.rs
    symbols: [create_secret, alter_secret, list_secrets, drop_secret, describe_secret, CreateSecretBuilder]
  - path: rust/lancedb/src/connection/create_secret.rs
    symbols: [CreateSecretBuilder, exist_ok, execute]
  - path: rust/lancedb/src/function.rs
    symbols: [FunctionVersion, secret_bindings]
  - path: rust/lancedb/src/utils/mod.rs
    symbols: [validate_secret_reference, validate_secret_name, MAX_SECRET_NAME_CHARS]
  - path: python/python/lancedb/secrets.py
    symbols: [EnvVarSecret, SecretInfo, validate_secret_name, validate_env_variable, validate_namespace_path]
---

# 具名密钥按名分发：函数只记名字，服务端解析凭据

## 先讲个场景

一个团队把模型打分函数注册成 LanceDB 的 Function：函数体是一段用户代码，里面照常读环境变量 `MODEL_API_KEY`。如果按传统做法，团队要么把这个 key 明文写进函数定义，要么在每个运行节点上手工导出环境变量。前者让凭据随着函数版本散布到代码仓库、版本记录与日志里，后者让凭据散落到一堆机器的 shell 配置里，轮换时无从下手。

具名密钥（Named Secrets）给出的答案是把「凭据的值」和「引用凭据的名字」彻底分开：运维用 `create_secret` 把一个值注册成数据库作用域下的具名密钥，比如 `model-api-key`；函数注册时只记录一条绑定——「把 `model-api-key` 填进 `MODEL_API_KEY`」；函数体一个字都不用改。凭据的解析发生在服务端运行函数那一刻，客户端从注册到查询的整条链路上都没有任何接口能把它读回来。轮换时调用 `alter_secret` 换掉名字背后的值，所有绑定到这个名字的函数从下一次执行起就用新值，而且不需要生成新的函数版本。

这套设计最反直觉也最值得讲清楚的地方，是「读不到」不是靠调用方自觉，而是靠结构上根本没有出口：`SecretInfo` 没有值字段，`list_secrets` 只返回名字，`describe_secret` 只返回名字与时间戳。源码注释把这句话说得极重——没有任何代码路径能产生一个值，这是 by construction 而不是 by policy。理解了这一点，就能理解为什么绑定结构里那个字段要叫 `secret_ref` 而不是 `secret`：服务端会扫描作业载荷里形似凭据的键名，叫 `secret` 会直接触发那道守卫，无论里面装的是什么。

Lance 内核是 git 依赖不在本仓，这一页只写到绑定结构与调用交接处，不编造服务端如何注入、如何隔离进程，也不碰任何量化、IVF、HNSW 内核。

<figure class="wiki-viz" data-viz="lancedb-named-secrets-binding-relate" data-kind="graph-relate" data-title="密钥名到函数绑定的指向关系：函数只记录密钥名，值由服务端在运行时解析"></figure>

## 一句话职责

`secrets.rs` 定义具名密钥的元数据与绑定形态，`Connection` 上的 `create_secret` / `alter_secret` / `list_secrets` / `drop_secret` / `describe_secret` 提供按名注册、轮换、列举、撤销与查询元数据的动作；整条链路上只传递名字与交付目标，任何返回值里都没有凭据。

## 机制是什么

先看分工。`secrets.rs` 的文件头注释写明：数据库对一个密钥记录了什么、密钥怎么命名、函数怎么绑定它，都在这个文件里；而动作动词挂在 `Connection` 上，并且没有一个是返回值——这被明确写成一种结构性保证，而不是一条约定。`function.rs` 则持有函数版本实际记录的绑定，Sophon 的密钥目录与函数目录也就是这样把「值在哪」和「谁引用它」分成两半。

密钥的生命周期有五个动词，全部需要企业版远端连接。`create_secret(name, value, namespace_path)` 返回一个 `CreateSecretBuilder`，调用方可以追加 `exist_ok(true)`，然后 `execute()` 提交；名字已被占用时默认报错，`exist_ok` 为真则保留原有值不动。`alter_secret` 替换名字背后的值，名字不存在就失败；关键的语义写在文档里：每个绑定到该密钥的函数从下一次执行起解析到新值，而且不铸造新的函数版本——这正是轮换能抵达「绑定在旧版本上的列」的原因。`list_secrets` 以 `Listing<String>` 惰性分页返回全部名字，只返回名字。`drop_secret` 撤销密钥：绑定到它的函数在下一次作业时失败并在错误里点出密钥名，这就是撤销路径；名字随即释放，重新注册的同名密钥会被所有仍按该名字绑定的函数捡起。`describe_secret` 返回 `SecretInfo`，里面只有名字与两个毫秒时间戳。

内置数据库（Embedded）对这组动词统一返回不支持。Rust 侧的 `Database` 默认实现里，五个动词都落到 `secret_catalog_not_supported()`，它附带一个指向密钥文档的链接；Python 侧的基类对应方法抛 `NotImplementedError`，同样带文档链接。所以这不是「本地也能用但值存本地」的另一种实现，而是这组能力整个属于服务端目录，本地连接压根不参与。

绑定的交付方式被建模成一个列表，而不是「每种方式一个字段」。这样后来新增交付模式时只需加一个枚举变体，「一个函数能绑多少密钥、哪些是必需的」这类规则仍然可以从一处回答。当前客户端认识的变体是 `Env`：一个目标环境变量名加一个 `SecretReference`。服务端若发来一个客户端不认识的模式，反序列化会落进 `Unrecognized`，只保留它的 `kind` 字符串，载荷被丢弃——客户端不代理目录里的值。枚举被标为 `#[non_exhaustive]`，因此调用方无法穷尽匹配，未来新模式到达时不会编译失败，而是落到他们本来就必须处理的那个分支上。这与 `PythonRuntimeSpec` 处理未知运行时的做法一致：`SecretBinding` 用 `Unrecognized` 给线路一个落脚点，`#[non_exhaustive]` 负责堵住穷尽匹配。

还要说清「数据库作用域」这个限定。密钥不是全局的，它连同命名空间路径一起定位：`SecretReference` 的 `namespace_path` 为空表示根命名空间，在线路上连空列表都不发送。这意味着两个不同命名空间下可以各有一个同名密钥，函数绑定的是自己所在上下文里解析出的那一个。服务端解析时既看名字也看路径，客户端不需要知道目录内部怎么存，只需保证自己发上去的引用是完整的两段。这也解释了为什么 Python 侧要把路径单独校验成元组而不是拼字符串——路径段与名字用的是同一套字符规则，若允许拼接就分不清哪一段是名字、哪几段是路径了。

<figure class="wiki-viz" data-viz="lancedb-named-secrets-ops-matrix" data-kind="matrix-grid" data-title="密钥操作与返回字段的对应矩阵：创建、描述、列举都不返回任何可装凭据的字段"></figure>

## 数据结构长什么样

这一层有四组结构：描述「数据库记得什么」的 `SecretInfo`、描述「密钥在哪」的 `SecretReference`、描述「怎么送到函数」的 `SecretBinding`，以及函数版本里收下这些绑定的 `secret_bindings` 字段。它们共同的形状特征是「只装名字不装值」。

### SecretInfo：一个装不下值的元数据三元组

| 字段 | 类型 | 作用 |
|---|---|---|
| `name` | `String` | 密钥在数据库作用域内的名字 |
| `created_at_millis` | `i64` | 创建时刻，Unix epoch 毫秒 |
| `updated_at_millis` | `i64` | 值最后一次轮换的时刻，Unix epoch 毫秒 |

`SecretInfo` 派生 `Debug`、`Clone`、`PartialEq`、`Eq`、`Serialize`、`Deserialize`，但三个字段里没有任何一个能装凭据。源码特别解释了 `updated_at_millis` 的角色：它是「轮换确实发生了」的唯一可观测信号——既然没有接口返回值，调用方想确认 `alter_secret` 生效，就只能看这个时间戳往前走了。Python 侧的同名类用 `__slots__` 固定为三个字段，并提供 `from_json`、`__repr__` 与 `__eq__`，同样没有任何值的入口。

### SecretReference：名字与命名空间分列存放

`SecretReference` 有两个字段：`name` 是密钥名，`namespace_path` 是持有它的命名空间路径。后者带 `#[serde(default, skip_serializing_if = "Vec::is_empty")]`：空表示根命名空间，而且在线路上干脆不发送空值——一条绑定只在确实有命名空间时才声明它。这条设计被写成一句原则：什么都不解析，于是没有什么能被解析成两种意思。如果改成拼接成一个字符串，就必须约定一个在所有名字与路径段里都被排除的分隔符，还要双方一致同意，凭空多出一类歧义。`SecretReference::new(name)` 构造根命名空间引用，`in_namespace(name, namespace_path)` 构造带路径的引用。Python 侧的 `EnvVarSecret.secret_namespace_path` 也刻意以列表形式与名字并列保存，读回时返回副本，从接口形态上就不鼓励把两者拼起来。

### SecretBinding：交付模式与未知变体

`SecretBinding` 当前有两个变体。`Env` 携带 `variable`（目标环境变量）与 `secret_ref`（被引用的密钥），二者合起来的意思是：函数库本来就从那个环境变量读数，绑定负责把一个值填进去，函数源码不变。`Unrecognized { kind }` 只保留模式名。三个访问器 `kind()`、`variable()`、`secret()` 对 `Unrecognized` 分别返回该模式名、`None`、`None`，让调用方不必穷尽匹配也能安全探测。序列化时 `Env` 落成 `{kind: "env", variable, secret_ref}`，`Unrecognized` 只落 `{kind}`；反序列化先取 `kind` 字段，缺失报缺少字段、非字符串报类型错误，认得 `env` 就解析出 `Env`，其余一律落进 `Unrecognized`。字段命名上有一处细节值得记住：绑定里的名字叫 `secret_ref` 而不是 `secret`，因为服务端会扫描作业载荷里形似凭据的键名，键名一旦叫 `secret` 就会触发守卫，而不管它实际装了什么。

### FunctionVersion：绑定作为版本记录的一部分

`FunctionVersion` 里有一段 `#[serde(default, skip_serializing_if = "Vec::is_empty")] secret_bindings: Vec<SecretBinding>`，对外通过 `secret_bindings()` 返回切片。也就是说一个函数版本记录的是「引用了哪些密钥、送到哪些变量」，而不是任何值。同一结构对来自更新服务端的未知顶层字段采取宽容解码：它们不被纳入本值、不进规范化 JSON，但已知字段保留完整内容；开放式的 `descriptor` JSON 对象内部的未知字段仍然可用。这套前向兼容策略与密钥绑定里的 `Unrecognized` 是同一种思路——旧客户端遇到新服务端不会被整条记录拒之门外。

<figure class="wiki-viz" data-viz="lancedb-named-secrets-reject-flow" data-kind="flow-chart" data-title="密钥名不合规与重名时的拒绝分叉：名字先过正则与命名空间校验，重名走 exist_ok 判定"></figure>

## 怎么实现的

### 第一步：从调用到提交，builder 把校验放在最后一刻

`Connection::create_secret` 本身不是异步动作，它构造一个 `CreateSecretBuilder`，把数据库连接、名字、值、命名空间路径收进去，`exist_ok` 默认 false。builder 实现了 `IntoFuture`，所以调用方既能写 `.execute().await` 也能直接 `.await`。真正的校验发生在 `execute()` 里：先 `validate_secret_reference(&self.name, &self.namespace_path)`，通过后才把名字、值、命名空间和 `exist_ok` 一起交给数据库层。这个顺序解释了「错误发生在提交前而不是运行中」——不合规的名字根本不会形成一次服务端请求。

### 第二步：名字校验的四道本地闸门

`validate_secret_reference` 先校验命名空间路径，再校验密钥名。命名空间路径的约束有三条：以 `public` 开头就不能再多段；段数不能超过上限；每段都要过组件校验。密钥名的核心是 `validate_view_or_namespace_or_secret`：空串、`.` 与 `..` 直接判非法；超过 `MAX_SECRET_NAME_CHARS` 判非法；字符只允许 ASCII 字母数字、短横线、下划线与句点；不满足时错误信息里用 `sanitize` 处理输入，避免把怪字符原样回显。这里有一条容易踩的不对称：Rust 服务端的密钥名上限是 128 字符，Python 客户端本地正则 `_SECRET_NAME` 写的是 1 到 255。本地检查比服务端宽松，所以「本地通过」不等于「服务端接受」；真正的准绳是服务端，本地正则只负责挡掉明显写错的形态。

### 第三步：环境变量名单独校验

`validate_env_variable` 用 `_ENV_VARIABLE` 正则检查目标环境变量：必须以字母或下划线开头，其余位置是字母、数字或下划线。它和密钥名用的是两套规则，因为两者约束的来源不同——密钥名要能在命名空间里定位，环境变量名要能被函数库当作合法标识符读出。构造 `EnvVarSecret` 时，密钥名、环境变量名、命名空间路径三者各自校验，任何一项不合法都在本地抛异常，构造失败的对象不会存在。

### 第四步：绑定对象是本地值，构造不 contacting 服务端

Python 的 `EnvVarSecret` 文档明确说：构造它不联系服务端，因此总是成功，也不能说明密钥是否存在。名字是否存在要到注册时检查——写错的密钥名会以清晰的「does not exist」错误浮出来，并且同时点出密钥名与被绑定的变量。写错变量名则任何地方都抓不到，因为没有人知道某个函数到底读哪些变量，于是它只在函数产出第一批行时才暴露。这个类型存在的理由是防止凭据被误传：在同一位置传一个裸字符串看起来很像正确写法，含义却完全相反，而且在 diff 里两者长得一模一样。用专门的类型让「按名引用」成为唯一可表达的形态。

### 第五步：轮换不产生新函数版本

`alter_secret` 的文档给出整组动词里最重要的一条语义：替换一个已存在密钥背后的值，每个绑定到它的函数从下一次执行开始解析到新值，而且不铸造新的函数版本。这是「按名引用」换来的直接好处——如果函数版本里存的是值，轮换就必须重写版本并让所有引用该版本的列重新绑定；存的是名字，轮换只是目录里一次值的替换，版本指针纹丝不动。代价是密钥的值与版本历史不再有绑定关系：一个绕过名字直接读旧快照的执行路径拿不到「当时的值」，因为客户端从来就没有过值。

### 第六步：撤销走「下一次作业失败」

`drop_secret` 不是级联修改所有函数，而是删掉目录项，让绑定到它的函数在下一次作业时失败，并在错误里命名那个密钥。源码把这条路径直接称作撤销路径（revocation path）。随后名字变为可复用，重新注册的同名密钥会被所有仍按名字绑定的函数捡起——这既是优点也是需要解释的行为：撤销再重建等于一次无感的批量换值，而真正的断开绑定必须去改函数自己的绑定列表。

### 第七步：只有远端目录支持这组动词

Rust 的 `Database` 默认实现把五个动词都接到 `secret_catalog_not_supported()`，错误附文档链接；Python 基类把对应方法实现为抛 `NotImplementedError`，同样附文档链接。因此这页描述的不是「本地目录式密钥存储」，而是企业版服务端目录能力在本地连接上的显式缺席。客户端侧的数据结构与校验仍然有用：它们让一份绑定在本地就能被检查形态，从而少一次无谓的往返。

### 第八步：整条链路的可见面收窄

把这七步合起来看，可见面是逐层收窄的：注册时值只作为一次请求体里的字段进入服务端，之后任何读取接口都只返回名字或元数据；绑定结构里只有 `secret_ref` 与目标变量；函数版本里只有绑定列表；`SecretInfo` 里只有名字与时间戳；列举只给名字。服务端会在函数运行时按 `SecretReference` 解析出值并填进目标环境变量，但这一步发生在客户端可见范围之外。客户端既没有解析算法，也没有解析入口——这正是「客户端为什么拿不到明文」的完整答案：不是被拦住了，而是这条链路上从头到尾就没有值这一环。

以上八步就是一次「注册—绑定—轮换—撤销」的完整链路：名字先过本地校验，提交交给服务端目录，函数版本只记名字与目标变量，轮换只换名字背后的值，撤销让绑定方在下次执行时显式失败。

## 一次操作里数据怎么变

下表把四个动作拆开，重点看每一步里客户端、服务端目录与函数版本各自发生了什么，尤其是「值」出现在哪里、又在哪一步之后彻底离开客户端视野。

| 步 | 动作 | 客户端本地 | 服务端目录 | 函数版本 |
|---|---|---|---|---|
| 0 | 构造 `EnvVarSecret` | 校验名字、变量与路径，只存三者 | 未联系 | 未触碰 |
| 1 | `create_secret(...).exist_ok(true)` | builder 收齐名字、值与开关 | 未联系 | 未触碰 |
| 2 | `execute()` | 先 `validate_secret_reference` | 收下值，按名字登记 | 未触碰 |
| 3 | 注册函数并带绑定 | 发送 `secret_ref` 与 `variable` | 校验名字是否存在，不存在则报错 | 记下绑定列表 |
| 4 | `describe_secret` | 收到 `SecretInfo` | 返回名字与两个时间戳 | 未变 |
| 5 | `alter_secret` 换值 | 不解析、不缓存值 | 替换名字背后的值 | 不产生新版本 |
| 6 | 函数下一次执行 | 不再参与 | 按名字解析并填进目标变量 | 仍指向同一个名字 |
| 7 | `drop_secret` | 收到成功 | 删除名字与值 | 绑定不变，下次作业报错 |
| 8 | 同名重新注册 | builder 同样流程 | 新值占用旧名字 | 旧绑定指向新值 |

第 0 步到第 3 步说明为什么形态错误在本地就能拦住、存在性错误要等到注册：前者靠正则与命名空间校验，后者只有目录知道。第 4 步的返回里没有任何可装凭据的字段，`updated_at_millis` 是轮换是否发生的唯一观测。第 5 步与第 6 步是这套设计的核心收益：值换了，版本没动，绑定在旧版本上的列照样拿到新值。第 7 步与第 8 步说明撤销是「让引用方失败」而不是「改写引用方」，以及为什么撤销后重建名字会带来无感的批量换值。

把一次轮换再看细一点，变化其实只发生在一处。注册时携带的值写进服务端目录，客户端既不缓存它也不把它写进任何本地对象；`alter_secret` 提交的新值替换掉同一名字背后的记录，而 `updated_at_millis` 前移。函数下一次执行时才按 `SecretReference` 解析，于是新值自然被取到。整条路径上没有一步需要「找到所有引用这个函数版本的地方再逐一改写」——因为版本里存的是名字而不是值。反过来想，如果当初把值直接塞进函数定义，轮换就会变成一次涉及所有版本与所有列的迁移，代价完全不同。这就是按名分发在运维上真正省下的东西：不是少传几个字符，而是把凭据的生命周期与版本的生命周期解耦。

## 关键取舍

### 取舍一：名字与值分离，换取轮换不改版本

好处是轮换只动目录一次，所有按名绑定的函数与钉住旧版本的列都自然跟上；代价是客户端永远无法审计「某次执行用的是哪个值」，时间旅行只能回到版本而不能回到凭据状态。这个取舍把可轮换性放在了可追溯性前面。

### 取舍二：结构上无值出口，而不是约定不读

好处是任何新增接口都无法不小心把值带出来，因为返回类型里就没有位置——源码注释反复强调这是 by construction 而非 by policy；代价是运维想确认轮换是否生效，只能看 `updated_at_millis` 这种间接信号。

### 取舍三：名字与路径分列，宁可多两个字段

好处是没有任何拼接与反解析，不存在分隔符歧义，空路径在线路上直接省略；代价是每个引用都要多带一个路径列表，不能用一个紧凑字符串表示。源码明确把「什么都不解析」当成正确性来源，而不是性能来源。

### 取舍四：未知模式保留类型名、丢掉载荷

好处是新服务端加交付模式时旧客户端不会整条记录解码失败，也不会代理自己不理解的目录值；代价是遇到未知模式时函数拿不到那份凭据，必须等客户端升级。`#[non_exhaustive]` 与 `Unrecognized` 是这套前向兼容的两半：一个让调用方必须写兜底分支，一个给兜底分支提供落脚点。

### 取舍五：本地校验宽松于服务端

Rust 上限 128、Python 正则上限 255，本地只挡明显写错的形态，真正的接受与否交给服务端。好处是客户端不必跟着服务端的每个长度调整同步发版；代价是本地通过仍可能在注册时被拒，错误信息必须说清楚是哪个名字、哪个变量。

## 边界与常见误解

**误解一：以为 `describe_secret` 能读回值。** 它的返回类型 `SecretInfo` 只有名字与两个毫秒时间戳，源码明确写着没有值的字段、也没有能产生值的方法；轮换是否生效只能看 `updated_at_millis` 是否前移。

**误解二：以为轮换会产生新的函数版本。** 恰好相反，`alter_secret` 的文档写明不铸造新版本，这正是按名引用能让旧版本上的列也拿到新值的原因。

**误解三：以为本地连接也能存密钥。** Rust 的默认实现把五个动词都接到 `secret_catalog_not_supported()`，Python 侧抛 `NotImplementedError`；这组能力只属于服务端目录。

**误解四：以为命名空间路径可以和名字拼成一个字符串。** `SecretReference` 刻意分列保存，空路径在线路上省略；拼接就需要一个被所有名字与段排除的分隔符，正是设计要避免的歧义来源。

**误解五：以为未知交付模式会让整条函数记录解码失败。** 反序列化会把它落进 `Unrecognized`，只留 `kind`、丢弃载荷；枚举的 `#[non_exhaustive]` 也保证了调用方不能穷尽匹配，未来新模式有既存的兜底分支。

**误解六：以为本地正则通过就一定能注册成功。** Python 的 `_SECRET_NAME` 允许 1 到 255 字符，Rust 的密钥名上限是 128；存在性也只有服务端知道，写错的名字会在注册时报「does not exist」并点出被绑定的变量。

**误解七：以为删掉密钥会同步改写所有绑定。** `drop_secret` 只删目录项，让绑定方在下一次作业失败并点出密钥名；绑定列表本身不动，重建同名密钥会被所有旧绑定自动捡起。

**误解八：以为绑定字段叫 `secret` 更自然。** 源码特意命名为 `secret_ref`，因为服务端扫描作业载荷里形似凭据的键名，键名一旦叫 `secret` 就会触发守卫，与它实际装的内容无关。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/secrets.rs` | `SecretInfo` | 只有名字与时间戳的元数据，结构上无值字段 |
| `rust/lancedb/src/secrets.rs` | `SecretReference` | 名字与命名空间分列的引用 |
| `rust/lancedb/src/secrets.rs` | `SecretBinding` | `Env` 与 `Unrecognized` 两种交付模式 |
| `rust/lancedb/src/connection.rs` | `create_secret` | 返回 builder，动词挂在连接上 |
| `rust/lancedb/src/connection.rs` | `alter_secret` | 换值不换版本，下次执行生效 |
| `rust/lancedb/src/connection/create_secret.rs` | `CreateSecretBuilder` | `exist_ok` 默认 false，`execute` 里先校验 |
| `rust/lancedb/src/function.rs` | `secret_bindings` | 函数版本记录的绑定列表 |
| `rust/lancedb/src/utils/mod.rs` | `validate_secret_reference` | 名字与命名空间路径的本地校验 |
| `python/python/lancedb/secrets.py` | `EnvVarSecret` | 本地绑定对象，构造不联系服务端 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/secrets.rs`、`connection.rs` 与 `function.rs`，本页所有符号的出处。
- [LanceDB 文档：Secrets](https://docs.lancedb.com/)：具名密钥的注册、轮换与函数绑定的用户侧说明。
- [十二要素应用：配置](https://12factor.net/config)：把凭据从代码移到环境变量这一做法的通用背景。

## 与主核 / AI 的关系

主核里「敏感值不进公开结构」「按名引用而非按值传递」「未知枚举要留兜底分支」三条纪律，在这一页都能找到对应物，给 agent 系统设计三条启示。

1. **让秘密从类型上无法被序列化出来。** `SecretInfo` 没有值字段，比约定「不要填值」可靠得多；给 agent 设计状态对象时，凭据应当只能通过专用通道注入，公开视图只暴露名字与指纹。
2. **轮换要能抵达已经固化的引用。** 函数版本钉住的是密钥名而不是值，所以轮换不需要重发版本；agent 的工具凭证也应如此——提示词与工具描述里只写凭据名，执行时由服务端解析，才能做到密钥轮换不改动已经发布的 agent 配置。
3. **未知变体是协议演化的正常路径，不是异常。** `SecretBinding::Unrecognized` 与 `#[non_exhaustive]` 让旧客户端遇到新服务端时仍能安全工作；agent 消费外部事件与工具结果时，同样应为未知种类保留可读字段并丢弃不理解的有效载荷，而不是整条拒绝。
