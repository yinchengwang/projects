---
project: meilisearch
feature: tenant-token-isolation
title: "租户令牌与范围隔离：Bearer 策略、签章 Claims、嵌套搜索规则与调用点取集"
page_type: feature
schema_version: 2
refs:
  - path: crates/meilisearch-auth/src/lib.rs
    symbols: [AuthController, AuthFilter, SearchRules, IndexSearchRules, get_key_filters, get_index_search_rules, is_index_authorized, is_key_authorized, is_tenant_token]
  - path: crates/meilisearch-types/src/keys.rs
    symbols: [CreateApiKey, PatchApiKey, Key, Action, IndexScope]
  - path: crates/meilisearch/src/extractors/authentication/mod.rs
    symbols: [GuardedData, Policy, tenant_token_validation, ActionPolicy, authenticate_tenant_token, DoubleActionPolicy, AuthError]
  - path: crates/meilisearch/src/documents_retrieval/mod.rs
    symbols: [DocumentSearch, execute_multi, ExecutionContext]
  - path: crates/meilisearch/src/search/mod.rs
    symbols: [add_search_rules, fuse_filters, perform_similar, hydrate_documents]
  - path: crates/meilisearch/src/routes/indexes/search.rs
    symbols: [search_with_url_query, legacy_search, perform_search]
  - path: crates/meilisearch/src/documents_retrieval/hydration.rs
    symbols: [hydrate_documents, local_fetch_hydration_documents]
  - path: crates/meilisearch/src/routes/chats/chat_completions.rs
    symbols: [format_facet_distributions]
  - path: crates/meilisearch/src/routes/indexes/similar.rs
    symbols: [similar]
  - path: crates/milli/src/search/similar.rs
    symbols: [Similar, execute]
---

# 租户令牌与范围隔离

## 先讲个场景

一个多租户检索服务把若干租户文档放进共享索引，希望前端只拿一枚短时令牌就能查自己的记录。用户输入了带有其它租户名称的过滤表达式，甚至请求金额聚合或者相似文档。服务需要先判断此调用方是否可以用这个接口、被指定索引，然后约束实际参与查询的候选，而不是最后把其它租户的字段打码。若只设置 Key 的索引白名单，或在客户端移除几张卡片，交出的统计值、返回数量与后续派生资料仍可能把其他数据带出来。

本页跟随 Meilisearch 的 Bearer 提取、租户 JWT 与 API Key 两层范围、`AuthFilter`、`IndexSearchRules` 及查询调用链路，说明一份合法令牌如何影响搜索内容。在这里，租户身份是已有 Key 经签名的搜索规则，不是另一个随请求任意自报的用户字段。库里的权限实现与业务 RLS 有相近的机制，但一个字段约束不等于将磁盘、备份和外部缓存一并分区。

## 一句话职责

动作策略先从 Bearer 解析主密钥、普通 API Key 或租户令牌，生成携索引范围和动作资格等信息的 `AuthFilter`；租户令牌将自身 `searchRules` 与发证 Key 的范围取合取。相应路径将该索引对应的 `IndexSearchRules.filter` 与业务请求过滤合成，再用已有查询器求候选、分面或相似目标的可读范围。

## 机制是什么

### 主密钥、API Key、租户令牌不是同一个键名前缀

<figure class="wiki-viz" data-viz="meilisearch-g04-principal-capabilities" data-kind="matrix-grid" data-title="三种 Bearer 路径确认的动作、索引与到期条件"></figure>

`GuardedData` 类型接收策略参数并要求动作路由得到合法认证。`ActionPolicy` 的 `authenticate` 在 token 完全匹配合法主密钥时可直接返回默认 `AuthFilter`；未配置主密钥的普通路径也可走默认，但 `keys.*` 管理动作不能借这个条件越界。`AuthController` 的密钥库保存 API Key 的 UID、动作和 `IndexUidPattern` 范围与到期时间。`is_key_authorized` 会按操作检查范围、动作和是否到期。`Action::deny_index_scope`、各种 `IndexScope` 标记与 Key 创建及无索引条目的检查相互关联，因此索引受限的 Key 不能简单的被认为可以访问所有全局操作。

普通 API Key 是经过配置的主密钥编码识别再读入 Key 存储，不是仅在 token 中附带索引名就会信任。`PatchApiKey` 支持名称与说明改动，实际操作、索引范围和有效时间在代码里不是该更新接口可任意改写的字段。配置 Key 有效到期、删除密钥或改变可签发租户的路径，都有各自作用范围。不要把“服务换了一把 Key”当作所有授权副本的撤回或清除了已进入客户端的数据。

### 租户令牌以可验证搜索规则进入，仍要受母 Key 约束

<figure class="wiki-viz" data-viz="meilisearch-g04-bearer-policy-chain" data-kind="flow-chart" data-title="从 Bearer 提取到签名检查，再构造运行时的 AuthFilter"></figure>

`ActionPolicy::authenticate_tenant_token` 只对 `SEARCH`、`CHAT_COMPLETIONS` 使用租户签章入口，其它动作不会把形似 JWT 的字符串认可为带规则令牌。从 Claims 读发证 Key 的 `api_key_uid`，需要相应 Base64 令牌字段支持提取；验证时由主密钥派生出该 Key 的签名材料并校验 JSON Web Token，读取 `search_rules` 与 `exp`。常用 JWT 库的 Exp 验证在 `tenant_token_validation` 中关闭，代码另取当前 UTC 时间执行 `now > exp`；不存在 Exp 则不再附加这个过期门槛。不能让“解码出某些字段并且参数能解析”当“签名本来就有效”。

通过后仍 `get_key_filters(key_uuid, Some(search_rules))` 读取母 Key 真实值，`AuthFilter::is_index_authorized` 要求它与令牌许可的某一索引模式同时命中。一层的范围不会被另一层扩大；有导入权限的 Key 所签的 token 也不因此具备管理操作或写入资格。没有必要给客户端返回母 Key 的全部授权索引：特定的错误可以说明 Key 层拒绝，而不暴露租户没有看到的其它索引列表。这个区别具有可见性含义，不能为所谓友好错误把所有 Key 权限细节发出去。

### 规则是索引级的结构化表达式，而非仅看名字

<figure class="wiki-viz" data-viz="meilisearch-g04-search-rules-selection" data-kind="state-diff" data-title="Key 与租户范围合取，选出该索引的规则"></figure>

`SearchRules` 是两种反序列化形态：`Set` 是索引模式集合，`Map` 把模式映射到可选 `IndexSearchRules`。令牌可以只为某组索引携带过滤；`None` 表示该匹配规则没带额外条件，不是拒绝整个索引。主 Key 范围在 `AuthFilter` 中总是先变成 `Set`，其中普通授权不给额外搜索过滤。令牌 `None` 时读取 Key 层自身的规则，`Map` 中的每个条目可以是 `IndexSearchRules { filter }` 或无过滤。`get_index_search_rules` 先看是否认证出该索引，再从正确层读规则，不是把 Key 的全体权限和 token 的某条过滤拼接成所有索引通用条件。

`SearchRules::get_index_search_rules` 的 Map 分支遍历匹配的模式并取优先的那一项，排序键区分精确与长度；代码把该选择解释为更具体的规则。**这不是一个过滤表达式的求值引擎**：如果业务需要多个安全条件同时生效，在建 Key、令牌或规则时就要组织明确的安全契约，不要认定键名更短、更长或足够著名的前缀会自动完成交集。也不能把此处索引模式的通配规则说成任意用户过滤表达式都被安全解析，用户过滤的字段声明与是否允许特定操作另有校验。

### 授权路径把规则加到查询，范围限制落在候选上

<figure class="wiki-viz" data-viz="meilisearch-g04-rule-enforcement-points" data-kind="graph-relate" data-title="查询、分面、取相关文档和聊天中的过滤如何接回候选"></figure>

`add_search_rules` 调用 `fuse_filters`。两个可选值都为空则空，一侧为 Some 则保留它；两边皆存在，单个对象或已有数组先转换为一个数组，两侧作为数组元素串联。Meilisearch 用户过滤器对数组通常有合取意义，所以额外租户规则与原来的顶层 OR 对象不会变成后者令其失效的普通并集；原 OR 要在它自己的数组元素中完整保留。这里贡献的是合法的 AND 合取，不是未经类型检查的字符串拼接。真正的解析在后续 `parse_local_index_filter` 检查声明、可过滤与操作，并能在用户尝试关闭条件时拒绝该表达式而不是重新赋予全部查询权限。

新建 `DocumentSearch::execute` 的入口先取得 `GuardedData.filters`，逐项查 `is_index_authorized`，再取索引规则追加到 `federated_query.filter_field()`。这些操作在预过滤前，后面再传 `auth_filter` 到查询上下文。旧搜索路径、聊天、相似查询、部分分面和 multi-search 有显式调用 `get_index_search_rules`/`add_search_rules` 的分支；不能因所有入口经相近验证器就推某条旧路线已自动应用相同规则。读本版代码应沿调用方到实际 Search 的 `filter`，测试权限与过滤同时存在时尤其如此。

### 在别的内容入口也有范围，不是只有搜索命中

相似查询传入目标文档 ID 和候选查询向量。`SimilarApi` 在调用 milli 前会把 idx 规则合成过滤并传入规则；`Similar::execute` 先由 `filtered_universe` 算出可读候选，如果目标自身不在该 universe 中就拒绝该次相似请求。无目标查询权限，或目标可见但候选必须受另一组条件约束，不可把目标丢失时自动退化成全库近邻。对向量近邻的调用还把该 universe 作为候选集合，再对源项自身排除，这也决定返回的相似关系而非只对输出 ids 打勾。

聊天等路径并不全部使用同一路由提取器，历史查询中的搜索规则应从实际入口再核对；代码中 `format_facet_distributions` 有专门从规则算 universe 并计算 facet distribution 的实现，用来给回答构造上下文。派生分面、调试与摘要可能出现比普通 hits 更多数值信息。如果从有权限的文档中读取了一类属性，或给图做跨文档关联，是否这些内容与约束一致还要继续验证。`hydrate_documents` 会重新以 `user_index(..., auth_filter)` 查目标索引，但相关文档规则不应自动等于主查询值过滤；单凭授权能打开那个索引，不意味着取了全部邻居就不需要确认行级条件。应审查这条派生路径的确切语义，不凭一句透明过滤假定全网成立。

## 数据结构长什么样

### Bearer 之后留下的不是 docid 范围，而是策略对象

`AuthFilter` 包含 `search_rules: Option<SearchRules>`、`key_authorized_indexes: SearchRules` 和 `allow_index_creation: bool`。`is_tenant_token` 意味着确有租户规则层，并不表示自由字符串。索引判断对 Key 与租户层都要求允许，`all_indexes_authorized` 也看两层是否有全授权。返回结构还可调用 `api_key_list_index_authorized` 或 `tenant_token_list_index_authorized`，写错误信息时按自己的权限边界选。`with_allowed_indexes` 另用于特定任务内部过滤，不创建可签发客户端令牌。

`Action` 是操作单位，动作名例如 `search`、`documents.add`、`settings.update`、`keys.get` 或 `snapshots.create`；Key 存 `actions`、`indexes`、`expires_at` 及一般管理字段。`IndexScope` 决定该动作是否支持索引限制、由路由逐一检查、由管理代码检查，还是范围应拒绝。某些 action 展开为子动作的组合在存储层另处理，不能仅凭名称中包含搜索就赋予相同范围。`ChatCompletions` 与普通 `Search` 是不同 action，租户入口封闭在相应枚举集合而不等于共享任何端点白名单。

### JWT Claims、令牌签名与确认键材料

`Claims` 包括 `search_rules: SearchRules`、可选 `exp: Option<i64>`、`api_key_uid: Uuid`。验证策略用 `DecodingKey` 和 HS 系列算法配合真实密钥，签名之后取 Claims。`extract_key_id` 用 `jsonwebtoken::dangerous::insecure_decode` 定位 UID，之后并不能把这次未验真的 UID 当认证结果。验证时密钥派生依赖配置的主密钥；服务未配置时无法生成。签名错误、过期及动作不允许会返回相应 `AuthError`。签名检查、过期、动作授权、索引是否真实存在不是同一步，也没有一个 JWT 自己的权限字段能够替代全部索引范围。

`IndexSearchRules` 在当前定义中可只有可选 `filter: Option<serde_json::Value>`。它保存结构化的过滤条件，交给普通索引过滤器解析，不是自写脚本、SQL 字符串或多个冲突谓词的自动并集。`add_search_rules` 的输入是请求当时 `filter` 的可修改引用；执行后该值已经包含两层语法的组合，不能只拿它逐字段证明哪一段来自租户。下游分面与 query 处理可看到的是由此生成的候选集合和过滤表达式。

### 有效授权包括它限制的调用目标

`GuardedData<P,D>` 将实际数据提取器、`AuthFilter` 和只用于标记类型的策略 `P` 绑在一起。作用在普通文档读取路径的授权器说明至少要证明那个 endpoint 动作；例如单文档 `documents.get` 与普通搜索是不同允许行为，不能只看同一个 `AuthFilter` 类型就当 API 已通过所有权限。`get_index_search_rules` 返回 None 与返回一个无过滤的 `IndexSearchRules` 是不同事实；具有索引权限的限制可能只来自动作级把关，搜索内容不因此自动多一条过滤。在错误处理和报表里不要把两者归一成“拒绝访问”。

## 怎么实现的

### 不凭 bearer 的里外形状决定授予，按策略验真实身份

`extract_token_from_request` 先找 `Authorization`。完整 `Bearer <token>` 是新方案；缺失头或 scheme 不匹配产生不同错误。从 URL 参数或数据提取器读出了动作策略后，路由参数能定位要查的索引就交给它，没有单一索引标识的路由则不能自动由路径猜一个允许的对象。没有 master key 时 `GuardedData.auth_bearer` 对照当前认证结论处理未配置主密钥的特殊错误；不能直接照搬“开了浏览器、看接口返回 200 就说明做了用户授权”。

`ActionPolicy::authenticate` 在主密钥匹配或本地允许路径先返回；否则对搜索与聊天先试租户解码，非支持动作归为不匹配普通凭证的分支。若租户解码 `InvalidTenantToken`，会继续尝试旧式编码 Key 识别，但不是任何畸形 JWT 都可被当作 API Key；密钥找不到就返回无效认证。若有效租户已解决发证 key，再读取该 Key 对应的范围与动作。只有全部满足要求才产出带规则上下文，之后解析搜索查询时格式出错可能另有业务错误，没有因此把错误请求默认为无过滤。

### 规则选择保证两层范围，但并不会自动扩散到每个衍生查询

Key 的 `indexes` 转为 `SearchRules::Set` 的存储收集，令牌的 Map 在选择中被交集约束。`SearchRules::Map` 在精确匹配及多个模式均命中时选 `max_by_key` 所定的序号；过滤内容本身不按此键被合并成一个超集。要限制文档子集就要给出约定字段的过滤表达式，要控制结构和访问动作则限定允许动作；例如只给搜索动作并不阻止通过这个入口获得命中的敏感字段，那要靠字段显示策略与业务合同等另外约束。不要将其误解为自动逐字段脱敏。

`fuse_filters` 将条件并进数组。请求外层的自身 bool 结构可能与列表递增作用不同，这需要保持一个原始条件整体被 AND。若原始查询包含异常字段或冲突声明，后续在解析器报错；拒绝不执行比忽略安全过滤继续执行更符合这处控制流。该结构发生在查询边界，应测到规则与请求自身过滤同时存在的情形，不只测空查询。`Query::without_limits` 保留过滤并不使总数可越过租户范围，分页不应只按 hits 列表过滤最终显示。

### 从 query 到过滤的验证先于读取

旧搜索 `legacy_search_with_url_query` 等会在 `perform_search` 前调用 `add_search_rules`；另一批新入口在 `DocumentSearch.execute` 中按索引条件为每项添加。对于多查询，如果有一个不允许的索引，前置检查会带该查询位置返回；其余已知项未全部授权时，不能把整个响应误称部分执行一致。由 `DocumentSearch` 处理的请求还要进入 `preprocess_filters`、命中外键和准备的网络分区器时才使用 AuthFilter；这些步骤的名字不能替代逐条核读。过滤器最终成为 milli `Search` 的 `filter: Option<IndexFilter>`，搜索构建中候选 universe 从过滤器求值，程序只在其中排名、分面、分页。

`search_from_kind` 可以走词法、向量或混合路线，但最终选出的候选集和原始入参的定义相关。若请求里有否定用户过滤或超长的分面过滤，单个部分失败不会自动回退为无过滤模式，还是由实际错误传播。新文档检索路径若开自动分面、提示元数据、再生成排序，额外的派生信息仍须在被允许的 universe 上计算；在有条件规则时检验你真正传给消费者的 `facetDistribution` 与 `facetStats`，不能只拿可见的 `hits` 判断。

### 对象级返回和关联内容跨索引的关系

`search_from_kind` 得到的内容之后才 `make_hits`，源请求字段裁剪和显示设置控制同一批候选如何呈现。启用外键文档填充时，`hydrate_documents` 以每个外部索引为单位打开并读取对应 ids，把关联记录填进原结果对象；字段显示设置并不自动是该关联对象的搜索规则。新检索路径另有预取，`local_fetch_hydration_documents` 同样按 `auth_filter` 打开外部索引，但未在这个方法里应用行过滤。因此它可以检查索引权限，却不应宣称取到的每一行都先按租户过滤；对跨索引关联要按实际约束审查或限制返回字段。

聊天、facets、相似搜索另有具体路径。`perform_similar` 用源目标可见的过滤 universe 检查目标，再用候选过滤约束近邻；源码明确将该目标检查与候选过滤分开。聊天里调用 `format_facet_distributions` 形成分面，显式把该索引的规则转为 universe。因此不能把主 hits 的做法机械复制到其他端点；已验证的路径也须按实际过滤传播逐一分析。

### 生命周期和撤销靠对象与操作，而不是一个搜索方法

租户 JWT 将母 Key identity 和相应规则放进 claims，每一层都在相应的认证检查。过期本身是当时时间比较，不会自动把先前查询得到的材料、被写进浏览器地址的参数或模型已用的上下文删除。修改 API Key 的一般可改属性路径、删除 Key 与更换主密钥的后果不同。若立即阻止继续检索，删除所用签名根或键路径可行但要按部署核清；已发出的 JWT 若执意要求某个秒点全部失效，不能凭“请求查询时没看旧缓存”或把到期日期改成过去来宣称全链路结束了。

索引授权和行过滤是数据处理的两个门槛，可同时存在于搜索中。令牌上写额外允许动作不能打开原 Key 不具备的操作；某些母 Key 信息在租户上下文也应限制返回。记录访问权限、业务过滤和字段展示各有职责；业务标记字段只有在被正确维护与测试后才可能形成行级隔离。

## 一次操作里数据怎么变

某服务给租户「甲」签发短时令牌：其母 Key 索引范围是 `workspace_*`，令牌声明只允许 `workspace_alpha` 且过滤 `owner = "a"`。浏览器用这个令牌发一条请求，附带了 `category = "announcement"` 或是可能跨租户过滤。动作策略根据凭证解析搜索规则，与母 Key 两层索引范围核对，授权索引为其有效范围；如果令牌对不存在的其它候选索引没权限，就不能用它通过该次指定索引，光靠母 Key 的宽范围做不到。

相应路径选出 alpha 规则并将其与业务查询条件合取，整棵 OR 树不被展开成一个低估约束的并列项。查询器在可见 universe 里做词法、语义或其混合分析，候选数、分面与命中均对应那个过滤后集合。哪怕最终只展示三条命中，后台相关计数和排序也并不绕开原始权限条件。路由若需要产生跨索引的关联对象，另须看目标是否可以被认证、相应规则是否适用于这个附加读；此时配置好的 display 字段和对象筛选不能直接当同等语义。

若甲换成无权租户令牌再提交相似查询以另一文档为目标，服务会在此次目标查询的过滤集里判断该 id 是否允许，拒绝而非把它当候选；候选里的内容也需要按授权范围集合筛。若仍持有效目标，但候选外还有其它租户资料，名单也不应包含它们。使用聊天入口时，模型能否正确回答还取决于组装提示时取的是哪个 universe、哪些分面以及外部提示中是否提供其他租户资料；聊天返回一段看起来通顺的内容，不能反证之前查询的记录都已过滤。刷卡换租户令牌、修改母 Key、撤销旧令牌有效期，只是新一轮请求的决策；已被应用保存的会话、向量缓存和日志属于需各管的数据。

## 关键取舍

- **在路由前确实认证，并让租户规则与时效以对象形式传递。** 不需对每个索引手工包不同认证代码；同一种 AuthFilter 可参与 API、后台任务、查询和错误处理。代价是每种动作与范围的组合需单独验证，旧路线可能显式调用而新路线在中间层添加，Kwargs 或中间类别名容易让维护者误以为仍在统一链。数据派生与外键更须有明确规则适用范围。
- **用索引模式与过滤表达式做相对轻量的租户切分。** 其自然可由两级授权限定和普通过滤组合，不需要为每次按用户重建索引。代价是多租户共享索引的统计、内存、向量索引页和后台失效仍可全局；误配 schema、否定谓词、ID 猜测或跨索引关联都可能放大影响。安全和业务还可以为重要租户使用独占索引，但不能把这种部署决定当此库默认保证。
- **错误响应要具体但不泄露不该见的母 Key 数据。** 认证代码分别保存公共租户范围和母 Key 范围，可按条件给不同的诊断。代价是不能总是报告所允许的全部索引或暴露原因来源；运维有用信息可放受控日志，而不塞进租户可读响应。指纹和签名材料也不应出现在诊断文本中。

## 边界与常见误解

- **“租户令牌是完全独立的权限：有了它就能添加文档，或者可到任何母 Key 能用的动作皆可用。”** 此入口仅对搜索、聊天等范围尝试验签；非搜索组会回到普通 Key 解释。有效租户仍要动作、指定索引与母 Key 范围共同通过。请求产生新会话、转导派生内容和修改索引需要检查对应 role/动作及独立服务约束。
- **“JWT 自带 exp 就没有必要再看别的，验过签就是数据已按用户隔离；签名能过即意味着所有路径都按相同范围读。”** 当前代码专门自己核对 Exp，不依赖库的额外开关；多个入口分别处理规则，旧搜索与聊天、facet、相似、新建文档检索的读取点不会由文档节名自动约束。尤其关联读取和分面必须追实际 universe，不可把返回掩码当保存范围的证据。
- **“Key 允许全部索引、token 仅允许一个，就取较宽的那个；或者 Key 的 filter 默认会跟 token 叠加。”** `is_index_authorized` 两层合取；关键字规则按当前层的 Map 模式选其一，最终合到用户过滤的只是该规则。不是把所有 Map filter 都交执行器 AND，也不是只有最后加的那条有效。建立多角色时要分清限制的数学含义和存储选择。
- **“找到 ID 后直接搜相似、开聊天时给模型提供分面，只有页面展现受范围限制。”** 目标通过候选检查，结果受过滤约束，多个专门的派生路径另外实现取集。跨索引 hydration 与聊天上下文要核查实际过滤器是否有影响、是否用到外部副本。缓存、模型上下文、备份和离线索引都保留数据，不因你给响应加静态标记而改成同一隔离域。

## 源码落点

- `crates/meilisearch-auth/src/lib.rs`：`AuthController`、`AuthFilter`、`SearchRules`、`IndexSearchRules`、`is_key_authorized` 与 `get_index_search_rules`；`crates/meilisearch-types/src/keys.rs` 的 `Action`、`IndexScope`、`CreateApiKey` 等范围结构。
- `crates/meilisearch/src/extractors/authentication/mod.rs`：`GuardedData`、`ActionPolicy`、`authenticate_tenant_token`、`tenant_token_validation`、Claims 与错误分支。
- `crates/meilisearch/src/documents_retrieval/mod.rs`：`DocumentSearch`、`execute_multi`、`ExecutionContext`；`crates/meilisearch/src/search/mod.rs` 的 `fuse_filters`、`add_search_rules`、`perform_search`、`perform_similar`。
- `crates/meilisearch/src/routes/indexes/similar.rs`、`crates/milli/src/search/similar.rs`、`crates/meilisearch/src/documents_retrieval/hydration.rs` 与 `crates/meilisearch/src/routes/chats/chat_completions.rs`：实际读取目标、关联和 facet universe 的调用点。

## 参考

- [Meilisearch AuthFilter、搜索规则与 Key 范围](https://github.com/meilisearch/meilisearch/blob/main/crates/meilisearch-auth/src/lib.rs)：真实类型和范围判断。
- [Meilisearch 认证策略与租户令牌验证](https://github.com/meilisearch/meilisearch/blob/main/crates/meilisearch/src/extractors/authentication/mod.rs)：Bearer 分支、Claims、签名、到期与动作检查。
- [Meilisearch 文档检索执行与授权入口](https://github.com/meilisearch/meilisearch/blob/main/crates/meilisearch/src/documents_retrieval/mod.rs)：多查询权限检查、检索上下文；`search/mod.rs` 的 `fuse_filters` 显示实际条件合并。
- [Meilisearch 关联文档填充](https://github.com/meilisearch/meilisearch/blob/main/crates/meilisearch/src/documents_retrieval/hydration.rs)：外键读取、目标索引认证与返回字段的材料。

## 与主核 / AI 的关系

RAG 服务不能只拿一个用户 ID 或令牌把这当成全部可读证据。训练例的知识片段、向量查询候选、分面摘要、关联结果和提交给模型的聊天上下文都可能保留或传递材料。某次带租户规则搜索成功，只证明在当次组合里的过滤逻辑、凭证和索引版本可读到这些内容；并不确保嵌入模型不记历史、浏览器缓存已清或旧训练数据撤回。若做本地资料管理，可按这些实践给每一步承上同一用户维度，但保存隔离域、可撤销的索引与测试要对齐，不能把 UI 的隐藏当作真实可恢复的安全边界。
