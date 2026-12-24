---
project: typesense
feature: api-key-collection-auth
title: "API Key 与集合级鉴权：静态动作与目标规则、HMAC 搜索子键、参数叠加和撤销边界"
page_type: feature
schema_version: 2
refs:
  - path: include/auth_manager.h
    symbols: [api_key_t, collection_key_t, AuthManager, authenticate, authenticate_parse_params, add_item_to_params]
  - path: src/auth_manager.cpp
    symbols: [api_key_t::validate, AuthManager::init, create_key, remove_key, list_keys, get_key, authenticate, auth_against_key, authenticate_parse_params, add_item_to_params]
  - path: src/collection_manager.cpp
    symbols: [auth_key_matches, do_search, upsert_preset, get_preset]
  - path: src/core_api.cpp
    symbols: [get_keys, get_key, post_create_key, del_key, handle_authentication]
  - path: src/main/typesense_server.cpp
    symbols: [master_server_routes]
---

# API Key 与集合级鉴权

## 先讲个场景

一个公开商品页只需要读某个集合的部分字段，并能给搜索结果附加「仅上架商品」这样的限制。前端如果直接拿着拥有写库权限的主密钥很危险，所以管理员创建一个只允许搜索的父键，再生成携带自定义查询条件的短时子键。管理员用于设置签名参数与记录内容的父值并不等价；那个值能重算摘要，不是从子凭据自身即可得到的公开内容。长期存储身份和内存用于查执行的规则有各自用途。

本页沿 `AuthManager` 和 `CollectionManager` 的鉴权链，区分固定凭据、基于父键 HMAC 的检索作用域、以及管理密钥元数据的路由。作用域不是一套能把所有写入和持久数据变成不可读的通用存储权限系统；也哪些参数被支持要用处理这些值的函数来核对。`query_by`、`facet_by`、`group_by` 在字符串列表参数表里；`prefix` 与 `num_typos` 有专有处理，不能从一个筛选范围推断其他展示字段都已经受到限制，也不能从单纯鉴权通过推断正文不够敏感。

## 一句话职责

`AuthManager::authenticate` 对每个集合与 key 逐项检查：命中静态表时依动作、集合规则与到期校验；未命中时验证有限搜索子键的 HMAC 和附加条件，并返回嵌入参数。`CollectionManager::auth_key_matches` 是前置入口，`do_search` 把被接受的作用域规则并入真实查询；其他管理接口最终仍依赖路由和客户端参数验证。

## 机制是什么

### 先看固定键，再验证作用域子键

<figure class="wiki-viz" data-viz="typesense-g16-scoped-auth-flow" data-kind="flow-chart" data-title="静态完整键和签名子键走不同的验证；不命中静态表不是立即通过"></figure>

`api_key_t` 的门是 `value: String`，存储在 `api_keys` 的 htrie 映射中，可由常驻内存中的管理值提供。`authenticate` 对每个 `collection_key_t` 先 `find(coll_key.api_key)`；命中时调用 `auth_against_key`，它的内部 `search_only=false` 分支检查到期、容许回应请求动作、以及目标集合。这样校验的是具体存储键，不是通过某次请求的客户端身份就凭它任意前往另外的集合。

若完整值未命中，`authenticate_parse_params` 会再验证 **可能为 scoped key 的凭据**。它限制 `action` 必须等于 `documents:search`。解码后需要 44 字节摘要、4 字节父键前缀（来自 `api_key_t::PREFIX_LEN`）和可见的其余自定义参数载荷。对符合的前缀遍历候选父键，先检查父本身可以用作搜索根、再重算 HMAC 并比较，最后才解析附带的 JSON。成功时与父的权限相应返回一个 `embedded_params` 对象；失败不影响其它符合条件的候选既已试过，全部未通过才返回不能使用。

### 固定键与搜索子键各验证什么

<figure class="wiki-viz" data-viz="typesense-g16-revocation-data-boundary" data-kind="state-diff" data-title="请求授权、数据返回与凭据删除分别发生，不能把它们归为同一个清除动作"></figure>

`auth_against_key` 允许动作有 `*`、完全同名或资源级 `<resource>:*`。集合条件逐一检查通配、相等、规则匹配以及空目标；动作通过并不代表目标也已通过。`FAR_FUTURE_TIMESTAMP` 是默认新键的长期到期值，仍然是一个可比较的数值。`search_only=true` 要求父键只拥有唯一的 `documents:search`，防止拥有写权限的父凭据在这种模式下被当作搜索子键的签发根。`AuthManager` 与 `CollectionManager` 的锁保护各自的映射和表，不把请求临时生成的验证结果存成可长期使用的凭据。

根模式 `search_only=false` 查静态表；按完整输入值查表，不以字形像某个父 key 的前缀为依据。子键先检查动作，解码、切摘要和父前缀，再比对父键。其四字符前缀只用于缩小候选，不凭这一小段赋予使用权；摘要更不能当可展示的完整令牌。用户在管理输出中见到的 `value_prefix` 仅用于辨认是哪个键，而不用于重新认证。例如启动密钥可越过动态键动作表，管理目录的截断值也并非再次认证用的完整令牌。

### 静态键、单次目标和响应规则

<figure class="wiki-viz" data-viz="typesense-g16-auth-predicates" data-kind="matrix-grid" data-title="动作、集合与父键条件分开核对，HMAC 检查有独立的调用范围"></figure>

`api_key_t` 有自增编号 `id`、完整 `value`、描述 `description`、`actions` 与 `collections` 两个字符串列表，及 `expires_at`。`validate` 要求描述与两组列表存在、类型正确且列表非空，到期须为非负整数；省略 expires_at 时 API 层设置长期默认。管理输出 `truncate_value` 只保留原密钥开头四字符，再通过 `get_keys`、`get_key` 将字段命名为 `value_prefix`，从 JSON 删除完整 `value`。因此拿出列表条目通常不能重新认证得到同一权限。

### 搜索范围怎么进入实际查询

<figure class="wiki-viz" data-viz="typesense-g16-scope-param-composition" data-kind="matrix-grid" data-title="嵌入参数实际如何加入过滤、字段与查询策略"></figure>

`collection_manager.cpp` 的 `do_search` 在任何搜索前遍历 `embedded.params.items()`，跳过到期字段，再用 `AuthManager::add_item_to_params(..., true)` 处理其它项。字符串、整数、浮点、布尔会序列化为待解析文本；若为 `filter_by`，另一个过滤条件追加了 `&&`。不是遇到同名参数就一律让客户端值覆盖；过滤子句会合并，其它支持覆写的参数可能使嵌入值优先覆盖下层请求参数。对不是字符串等的复杂 JSON 参数，代码返回忽略而非一整段转成字符串；因此图里列出的支持和未给出证明的用法不可互换。

文字、数字和字段限制该在何处才生效要看后续解析。例如 `filter_by` 先成为一条已组合的过滤字符串，子孙条件交给过滤解析器和索引求值。`include_fields`／`exclude_fields` 这里在请求参数中给字段显示策略，实际返回也依被请求的字段、分组、高亮等路径决定。在检索入口看到的词、过滤和输出条件，还要检查查询计划里的前缀、搜索字段及排序，不只看结果页面几个最高分文档。例如排序字段本身引用了哪些被授权可见内容，高亮表示什么片段，都属于这次返回的动态处理，不能仅以权限通过代替对已显示值的选择。

## 数据结构长什么样

### 静态键、单次查目标和响应规则

`collection_key_t` 有两个字符串成员：要访问的目标和该次请求用的凭据。每个目标有独立的集合名与 key，适合逐项核对，不必为公共限制构造另一种表。`embedded_params_vec` 的同一个位置必须放对应的 JSON 范围，正常下游要靠等长来对应目标。若认证失败或长度错位，不应采用前一个成功项目的范围来代替。

嵌入参数统一按 JSON 对象传回；通过解析时 `expires_at` 会被单独核对，之后搜索阶段跳过它。父键的到期和自定义到期相互约束，既不把查询字段误当授权时钟，也不要求调用者另行给每个请求手工减去同样的时长。

### 签给别人用的权限和目录条目怎么区别

创建完成后有两类输出：管理上可以定位键编号与描述、查看动作和集合清单、知道前四个字符，便于判断是哪条权限；调用端要返回的则是另一种完整凭据及其编码搜索参数。后者能重复出示，而且在有效期内不因列出动作或显示名称相同而自动继承管理能力。前者用于辨认元数据，截短值并不能供其它用户拿去替代真实值，也不应当作为公共接口中可用的长期身份。

这两类对象都由同一管理模块接受登记和撤销，却服务不同职能。普通管理员要确认某个外部用户的权限范围，应查看登记过的动作目标及到期，再考虑其负载是否支持需要的搜索。凭据若是自定义搜索子键，可能不显示为一条独立管理的普通键；不能用「键库里没有完整字符串」推断签名无效，也不能因父键存在就把嵌入条件视为管理员自己可以随意丢弃的说明文字。

`api_key_t` 的 `value` 和动作、目标清单载入内存中的 htrie 映射；持久层 `$KP` 目录里的条目可被管理输出重新读取。`authenticate_parse_params` 解析到的参数是搜索范围，不是管理员授权：相同父键前缀的不同候选都以自己的到期、允许动作和集合规则为前提，HMAC 的计算与文本摘要、库内扩展的哈希都不能相互替代。`embedded_params_vec` 与入口的 `collection_keys` 逐项对应，静态键认证后的对应嵌入对象直接为空，长度对齐仍然必须成立。

## 怎么实现的

### 普通请求怎样集中进入验证

`api_key_t::validate` 先核对必填 `description`、`actions`、`collections`，给出类型与数组非空检查；输入 expiry 要么缺省，要么非负整数。HTTP `post_create_key` 对 JSON 解析、调用验证、用请求原有 value 或 HTTP 层生成的 metadata 作为随机值，再由 `create_key` 查冲突、发编号并入库。`AuthManager::init` 从 `$KP` 前缀扫描已存记录到内存 htrie；`create_key` 在 Store insert 成功后 emplace，`remove_key` 在 Store 删除成功后 erase，重复值或启动键影的冲突不会两次接收。实现的不同锁保护挂着这些操作，不用连接池耗尽或普通查询缓存作为权限判定对象。

`CollectionManager::auth_key_matches` 先拒绝空 key，并先比较 bootstrap auth key；启动特例是满足就直接 true，不经过动态键的动作表。否则交 `AuthManager::authenticate`。`handle_authentication` 在分发层提取目标、压入列表并按长度确定能否检查。不要跳过外层的`rpath.action`：投票、配置更新、批量变换等都可能有自己动作名，API key 管理也是路由访问且在处理方法还在专门校验已授权范围。`auth_manager.authenticate` 本身只知动作、目标和嵌入规则，不是完整管理 API 的自动安全开关。

### 静态键的匹配规则与容易忽略的空集

`auth_against_key` 以其资源和冒号前缀方式接受允许动作。资源片段为 `documents` 的 `documents:*` 可覆盖 `documents:search`；完全 `*` 也满足动作。如果请求动作本身是 `*`，与带资源的 `documents:*` 不是相同匹配。因此不能仅把允许串写成通配即认定适配上任意动作。

目标循环中 `*`、请求目标和正则都能满足条件。`req_collection.empty()` 也是匹配循环中会放行该候选的分支；对它是否足够安全要回到调用路径，而不是认为空名就代表任意集合已经被授权。多搜索时每个子集合或继承 key 必须分别通过，任一目标未通过会拒绝整个认证，不会因其它项有权限就整体放行。

### 被拒绝的父键与到期比较

子键验证先检查动作只可为 `documents:search` 再解 base64、最小长度和字段偏移；查组名 `htrie` 前缀候选逐父检查。静态父键的过期为 `now > expires_at` 时拒绝。父键允许动作必须恰为唯一搜索，防止用有写权限根签一个自命只读的 token。父键集合规则仍要覆盖所请求子目标；HMAC 使用父值，不是把子凭据本身拿来签自己。

候选通过签名后才会解析 custom_params 为嵌入 JSON。JSON object、expires_at 非负整数、`std::time` 到期检查都是后续条件；若一条失败就继续下一个父候选。成功调用返回嵌入 JSON，不可把参数对象里写有管理命令、容器、任意嵌套结构当它必然被允许；`do_search` 只把它已知的参数交给后续，并使用 `add_item_to_params` 支持类型而不是整段字符串化。`expires_at` 在 search 的泛化参数复制阶段被跳过，避免变成无关查询字段。子键的短期期限不延长父键；父更早到期取更小值仍是无效。

### 管理接口要回退到创建和列出返回什么

`post_create_key` 先解析严格 JSON，`validate` 不通过会返回代码；默认不提供过期时间时写 FAR_FUTURE_TIMESTAMP。没给 key 字段时用请求外层生成的随机 metadata，创建接口生成原始凭据交还调用者，默认不提供过期时间时使用 FAR_FUTURE_TIMESTAMP。`create_key` 的冲突索引也查启动键；得到 id 后保存带 full value 的 JSON 到 store，再放内存表。`get_keys` 和 `get_key` 结果是管理目录而非检索引擎新增集合，两者都会截取前缀且删除 `value`，所以不能用输出列表做普通 bearer 发送。`del_key` 返回 id 并透传可能失败码，未找到键时不会把它伪报删除成功。此处持久化的是身份和规则，数据 score、文档集合与索引并不是由这条 route 被重建。

### 搜索怎样真正收窄字段和过滤器

`do_search` 首先将嵌入中可序列化项加到传入 `req_params`，保留它的 overwrite 语义；只有简单 `filter_by` 走追加 `&&`。后续会读取 collection、必填查询词和 `query_by` 等参数，确认是否已有可读字段、过滤、分组、分面、分页以及权重设置。可以限制搜索字段或返回字段不代表可原样返回所有存储字段；须把控制输入与列出结果的字段限制关联起来，才能让构建作用域的期望与观察一致。

`simple_filter_query` 经过下层解析成一组编译器条件，遇到结构化条件或复杂字段路径不凭页面上的例子泛化。强制过滤与用户提交的过滤应同时成立才有命中。分面计数和其它返回项目也可能带出被限制范围以外的信息；如果授权源于用户字段选择，还要考虑分面、高亮、排序可能暴露了哪个字段。实现上这些项目进入不同的搜索选项，不能只验证主结果数组包含允许的字段，就断言整个响应中每个可读值已受限。

### 持久撤销和已有响应的边界

`remove_key` 读原 key，先从 store 删除，成功后同步清理内存 htrie 并返回截断值。查询时日常通过现有表和 bootstrap 检查，而管理列表从 Store 重新扫描并再截断。删除后新请求不应再凭该 key 合法认证；可以检查实际失败响应，不必把删除报成功当用户已删掉索引的底层资料。`create_key` 成功验证也不等于独立反代、外发客户端缓存或已签发搜索子键必须立即做外部撤销。对子键所称 short-lived 的权限，要同时理解如何保管父键、主动轮换和合理到期，不能只在响应里承诺。

粒度受 client 自行指定的字段和参数集合影响；权限检查是每个搜索请求当时的步骤。如果父键基于集合限定、签名规则修改了 `filter_by` 等，反映的是查询约束而非通用表级内存加密。存在过期、子键请求受限和全库网络保护是几个事项，拆除一个 HTTP 集合访问限制并不一定拆掉已有的返回缓存或搜索引擎的其他端点。

## 一次操作里数据怎么变

某应用搜索一个商品集合，子键只允许搜索、对应父键限到该集合，并携带 `user_id` 和 `is_public` 条件的过滤规则。发起客户端仍带查询词和只读字段列表，进入 HTTP 时分发确认读方法和目标；`AuthManager` 查不到完整子键值，于是检查前缀及父只允许搜索，确认父有权访问该目标后，用父值验证 HMAC，再解析自定义范围与期限。授权成功后，搜索用的嵌入参数进位；若签名被改、期限已过或父已经不能访问该集合，只有已合法认证、尚未过期，且嵌入范围与请求动作合法，查询才会继续。否则应在认证层失败，而不是按客户端自行声明原本允许。

请求层随后把 `filter_by` 合并，客户端裸过滤器不能把嵌入条件变为或分支而免除。一个只拿搜索结果字段的字段白名单需要依靠此版本真实可解析的支持；其他请求参数像分页或前缀开关按合并逻辑处理，服务不会自动把全部可读内容变成无约束。当前数据的返回和分面统计需要同最后编译条件关联，这样可将授权层过滤与业务自己的范围筛选区分。当它还在执行时，管理员删除别的事情或发布更新的调用，也不改已得到的搜索结果。

管理方创建读取凭据后，得到主键和前缀；用户拿到的搜索密钥和先前未入库的临时签名参数不应跨用户自动重用。撤销一项使用 `del_key` 时，查询该接口成功回传的是 id，而列出方法只返回前缀；迷失的原始完整值不应被写入应用日志或模型提示。既往客户端保存的正文、训练样本里的检索结果，可能仍可在本服务之外读取。此类外部副本不会因删除凭据回执自动消失。若业务需要真正删除内容，应使用对应的删除文档动作和后续数据/副本/备份管理，不可用删 API key 代劳。

## 关键取舍

- **离散动作、对象和时间的组合，换灵活给不同人发不同 key。** 静态键允许按具体集合、动作规则或通配运作，并由到期形成限制；更宽动作能满足更多接口，也更依赖发键的审查。它并非关系数据库式任意行级表达式模型，不能指望规则数组写成复杂联合条件后自动获得另外的行为。
- **给网页发短期搜索子凭据，而不是交写权限密钥。** HMAC 带检索参数、父可集合限域、到期取小值，使限制随请求到达；代价要保管父值、核对生成与到期，并正确把参数叠加到搜索和展示。保留同父候选、验完内容再绑定，比单看前缀严格；搜索能力仍然表现有限，不能用来验证你拥有所有管理权限。
- **在应用查询前组合条件，换复用索引与分面。** 受支持的过滤、可选字段、词改变等组合让已有索引能处理查询，不必为每个用户复制全库。某些覆盖规则可改变客户端默认模式，因而在应用逻辑要把授权参数和未授权客户端值分清；对自定义行为仍以真实解析与字段白名单为准。

## 边界与常见误解

- **“任何以部分父键前缀开头的字符串都能用；找到任意父键就跳过动作和集合条件。”** 先确认父只允许搜索且访问集合，再核对 HMAC 和短期限；同一前缀下可能有多个候选，需要其中一个同时满足这些条件。静态键、父键和子键的字段期限也不是同一个授权结论。
- **“管理员拿到的 key 列表能直接作 bearer，查出 value_prefix 就是完整密钥。”** 管理输出会截短为四字符，无完整 value；创建时的外部服务端给出主值和 id 的分工要分开。凭据问题不能用 HTTP 成功但返回 JSON 的列表修复。
- **“给父键签发子键意味着子键继承全部权限；嵌入的 filter 总是覆盖客户端原始子句。”** 子键只解除文档搜索范围，父键还要仅搜索；`filter_by` 以 `&&` 接合；前缀、纠错或字段展示等参数的定义各不相同，必须逐项追踪，不能只看一个范围条件的名字。显露的正文取决于具体读法，不能把凭据与通用数据脱敏混成一项。
- **“删除 key 立即删除所有生成过的资料；或某条 key 拒绝请求意味着底层文档不存在。”** 删除管理的是后续凭据有效性与元数据，文档和以前发出的响应另有生命周期。权限可以禁止某操作，不能代其做更广的存储管理。

## 源码落点

- `src/auth_manager.cpp`、`include/auth_manager.h`：`api_key_t`、`collection_key_t`、`AuthManager::authenticate`、`auth_against_key`、`authenticate_parse_params`、`add_item_to_params`，`create_key/remove_key` 与 JSON 验证。
- `src/collection_manager.cpp`：`auth_key_matches` 的 bootstrap 特例、`do_search` 中嵌入参数与过滤组合。
- `src/core_api.cpp`：`get_keys`、`get_key`、`post_create_key`、`del_key` 和 `handle_authentication`。
- `src/main/typesense_server.cpp`：实际管理及搜索路由，指出普通集合操作和根管理动作的边界。

## 参考

- [Typesense 身份表与验证接口](https://github.com/typesense/typesense/blob/main/include/auth_manager.h)：密钥、目标、嵌入选项的对象。
- [Typesense API key 校验与签发](https://github.com/typesense/typesense/blob/main/src/auth_manager.cpp)：动作/目标规则、HMAC 子键、到期和参数叠加。
- [Typesense 集合权限入口和搜索处理](https://github.com/typesense/typesense/blob/main/src/collection_manager.cpp)：启动凭据路径、过滤组合和可查询参数。
- [Typesense 主服务管理路由](https://github.com/typesense/typesense/blob/main/src/main/typesense_server.cpp)：key 接口和集合写入分开映射。

## 与主核 / AI 的关系

对外模型或 RAG 应用可以通过短期读子键访问检索结果而不向浏览器交出管理凭据，并把用户可见字段与过滤范围通过签名带入查询。但文本输出仍可能从被允许的列泄漏身份，嵌入范围不是模型输出审核，删除凭据也不是召回缓存和先前上下文的擦除。应用要维护服务端权柄、保留用户边界与可撤销输出策略，模型看到引用和实际被授权的查询结果不等于它天然拥有数据库任意范围的查询权。

