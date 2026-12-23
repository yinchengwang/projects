---
project: lancedb
feature: embedding-trust-boundary
title: "Embedding 基类与远程代码信任边界"
page_type: feature
schema_version: 2
refs:
  - path: python/python/lancedb/embeddings/base.py
    symbols: [UntrustedEmbeddingConfigError, EmbeddingFunction, EmbeddingFunctionConfig, TextEmbeddingFunction, UntrustedEmbeddingFunction, create, __resolveVariables, safe_model_dump, remote_code_model, endpoints, _legacy_trust_remote_code_default, SourceField, VectorField, _error]
  - path: python/python/lancedb/embeddings/registry.py
    symbols: [EmbeddingFunctionRegistry, _restore, _trust, allow_remote_code, allow_endpoint, _remote_code_allowed, _normalize_url, parse_functions, function_to_metadata, _embedding_column_pairs, _ANY_REVISION]
  - path: python/python/lancedb/embeddings/utils.py
    symbols: [retry_with_exponential_backoff, _is_non_retryable_error, MissingApiKeyError]
  - path: python/python/lancedb/embeddings/transformers.py
    symbols: [TransformersEmbeddingFunction, __init__, remote_code_model]
  - path: python/python/lancedb/embeddings/sentence_transformers.py
    symbols: [SentenceTransformerEmbeddings, remote_code_model, get_embedding_model, _legacy_trust_remote_code_default]
  - path: python/python/lancedb/embeddings/openai.py
    symbols: [OpenAIEmbeddings, sensitive_keys, endpoints, _openai_client]
  - path: python/python/lancedb/embeddings/oci_genai.py
    symbols: [OCIGenAIEmbeddings, endpoints, _client, _resolve_service_endpoint, _build_auth, __getstate__]
  - path: python/python/tests/test_embeddings_trust.py
    symbols: [metadata_for, restore, test_restored_remote_code_requires_allowlist, test_blocked_function_does_not_construct_model, test_pinned_revision_must_match, test_restored_trust_flag_follows_allowlist_when_absent, test_create_trusts_only_the_revision_it_selected, test_restored_custom_endpoint_requires_allowlist, test_default_endpoints_need_no_allowlist, test_endpoint_allowlist_ignores_trailing_slash, test_blocked_function_round_trips_metadata, test_table_with_blocked_function_still_opens]
  - path: python/python/tests/test_embeddings.py
    symbols: [test_embedding_function_variables, test_permanent_embedding_error_is_not_retried]
---

# Embedding 基类与远程代码信任边界

## 先讲个场景

服务打开一张业务表，准备做语义检索。表内的文本是数据，但 schema metadata 里还有一段来自写入者 JSON 的嵌入函数配置：模型名称、版本引用、是否执行模型仓库中的代码，以及可能的服务地址。打开表本身可能只需要读取列元数据，可一段普通字符串查询会触发客户端恢复模型并发出请求。若进程仅因为“配置存在”就打开 `trust_remote_code`，写入表的人就能借一段元数据影响读取者；若默认连接任意自定义端点，文档文本或本地凭据也可能被送往另一个服务。

这套代码把两种能力分开：是否加载并执行模型仓库代码，以及是否向非默认端点发送数据或凭据。读取者先决定信任哪一种能力，再允许恢复成真正计算向量或尺寸的对象。不能算向量的表仍可读数据、使用现成的嵌入、拿代码检查成量的函数。另需把普通构造函数期的密钥变量保护和用户明确给的信任选择分开，不能以为不序列化密钥就解决了远程执行风险。

<figure class="wiki-viz" data-viz="lancedb-trust-load-fork" data-kind="flow-chart" data-title="同一份嵌入配置：由本进程的信任决定能否构造"></figure>

## 一句话职责

`EmbeddingFunction` 是嵌入函数的 Pydantic 抽象基类，约定源求值、查询求值和维度三组方法；`remote_code_model` 与 `endpoints` 向解析器报告风险面。`EmbeddingFunctionRegistry` 用进程内集合记录使用者已批准的模型版本和端点；`_restore` 先用探针检查，再决定构造真实实现还是 `UntrustedEmbeddingFunction`。边界不是逐行扫描远端程序，也不是对网络传输提供沙箱。

## 机制是什么

### 批准发生在恢复前，不只是求值前

配置中写 `trust_remote_code=True`，并不等于调用者已批准此模型。`_restore` 会查看函数报告的真实模型和版本，结合本机对模型或具体修订的批准，得到有效的信任标志。表格里缺布尔值时恰恰有旧配置兼容规则：根据类的历史默认值还原，再用它是否被实际允许截断，不把历史默认当成进程许可。

### 信任的是代码来源与传播目标，不是别名

`allow_remote_code("org/model", revision=None)` 的默认含义是任何修订都允许，包括默认分支以及可被其他提交者更新的引用；指定摘要或字符串修订，只会匹配这一份。对同一仓库的其他修订，需要按实际使用目的单独批准；不要把扩展批准范围误认为对同一版本的再一次比对。同样，端点的 URL 尾斜线会规范化，但不进行主机身份认证或保证网络请求只发到该域名。

### 拦截为占位，避免在决定前启动计算

不信任时实际实现不构造。`UntrustedEmbeddingFunction` 保留函数名和拒绝对应的理由，计算或尺寸会被要求就抛异常。真实模型构造可能在 `__init__` 里导入包、下载、加载权重，仅返回可检查的模型名字还不够。探针使用 `model_construct` 跳过真实构造，只带字段，公开里读出风险信息，再决定合法调用。

## 数据结构长什么样

表内保存的是文本 / JSON 元数据与物理列的对应约定，甚至可以是某种地区凭据的环境变量名；磁盘向量列里只有数值，真正的模型对象、端点客户端或签过名的请求留在进程里。打开表时可以先拿到 Arrow 字段与函数关系的原始描述，而后续风险检查将决定本次可用的函数类型。读取元数据而不改变它，和恢复为真正可计算的函数并在对象上存布尔标记，是两个层次。你不能从表上有名为 “密钥” 的字段或字符串想当然确认其值已流入远端，它也可能是尚未解析的变量引用。

`EmbeddingFunction` 的 `max_retries: int = 7` 是 Pydantic 字段，`_ndims` 与 `_original_args` 是私有属性。子类提供 `ndims()`、`compute_source_embeddings()`、`compute_query_embeddings()`；`TextEmbeddingFunction` 把查询的默认计算接到源方法，并用 `generate_embeddings` 留给具体文本模型。基类默认报告 `remote_code_model()` 返回 `None`、`endpoints()` 返回空列表，只有了解一个实现的类才声明其真实风险，解析器不根据任意字段名称猜它要下载哪些代码。

注册表建模了 `_functions`（类别名映射）、`_variables`（局部凭据映射）、`_allowed_remote_code`（模型和版本二元组集合）和 `_allowed_endpoints`（规范化端点集合）。无限制版本用 `_ANY_REVISION = object()` 作哨兵；None 的配置版本代表无固定修订，不会和该对象的身份混淆。端点规范化只除尾斜线，它不是访问策略的外推，不能用允许一个反代路径就以为覆盖其他主机。这些 set 的生命周期在进程内，不是表创建者或 schema 中的授权列。

`EmbeddingFunctionConfig` 的公开字段只有 `source_column`、`vector_column`、`function`。实际存到表里的四字段则来自注册表的 `function_to_metadata`：`name`、`model`、`source_column`、`vector_column`。例如在样例对象上，`api_key` 是敏感键，只能通过 `$var:...` 引用；`safe_model_dump()` 返回的是 `_original_args` 的原始字典，不是把已解析值 dump 给调用者的 `model_dump()`。端点和版本等非秘密选项留在 `model`，用于检查与重建配置；它们不会因为不是密钥就被自动信任。`transformers` 与 `SentenceTransformer` 类上的风险报告分别复用各自的模型名和修订字段，但实际实例的内部状态不同：前者还保存 tokenizer 与 `_model` 等私有属性，后者以缓存模型属性取用被加载的对象。它们共享 Pydantic 基类与风险接口，却不因此有相同的模型生命周期。私有句柄不参与模型字典的可重建配置序列化，也不保证已经分配任何真实权重。三组数据在布局上分离，公开的模型字段与私有运行时对象要分开看；若生产任务真需要共享同一权重，应用应另行安排缓存与部署，而不是把一个函数对象存入字段来实现。

<figure class="wiki-viz" data-viz="lancedb-trust-args-layout" data-kind="struct-layout" data-title="一份配置的三层：持久选项、进程凭据与信任决定"></figure>

## 怎么实现的

### 一、基类不留万能钩子，子类声明风险面

基类把 `remote_code_model()` 约定返回 `(name, revision)` 或 `None`。`TransformersEmbeddingFunction` 与 `SentenceTransformerEmbeddings` 把 `self.name` 及可选 `revision` 返回；具体模型模型卡是否真使用动态模块由加载器结合标志决定，但解析器可以前置比较这一对值。其他不运行模型仓库代码的自定义嵌入类继承默认空报告，除非它们如实覆盖，否则系统无法从没有声明的内部调用推断出隐藏的任意代码执行。

普通的 `endpoints()` 也由子类给出“非默认服务 URL”而非全部可能 URL。OpenAI 实现用非空 `base_url` 返回一项；空的默认提供方调用无需本机自定义端点批准。OCI 实现根据是否请求特殊区域或显式服务地址决定返回，强调默认区域不等于任意区域。Ollama 测试说明某些缺省本地配置无需额外批准，但不能从默认行为推导托管或自定义代理一定安全。

### 二、变量解析和信任选择放在不同位置

`__resolveVariables` 遍历每个传给 `create` 的参数：若键处于 `sensitive_keys()` 且值为硬编码字符串，在进入构造前直接拒绝；字符串形式的 `$var:name` 去注册表取已设置变量，带默认值的形式在变量不存在时用默认值。源码建议敏感键通过 `$var:` 引用，这样原实例和表配置保留引用；共享表配置不会自动带出解析过的凭据。变量被重置或在新进程未设置时，恢复也会到取值那一步失败，影响可能早于模型初始化。

这个保护有可实现范围：它检查字符串形式的敏感键并靠声明列表，不是对每个对象字段的完整秘密扫描，不含对任意 dict 内文本的语义鉴别，也不保证所有提供方都声明了所有秘密键。`safe_model_dump` 更不是脱敏引擎；它要求对象由 `create` 产生并返回初始调用参数的字典。Pydantic 私有属性不在此字典内。因此不能先 `Model()` 同时带一条启动时秘密再期待自动安全序列化；这是调用约定与实现各自承担的部分。

`create` 成功后才会回顾函数对象：对真实模型的可信配置，将函数实际选的 `(name, revision)` 写入本机允许集合；对已声明的端点也记录。这是调用者明确发起，因此同进程的下一次配置恢复不需要重复手工授权。测试中的修正是只信任新建对象选中的修订，不会扩大为同仓库所有提交。它不等同于写一个全局通配规则，更不等于远端工具已向你开放任意插件安装。

### 三、恢复先读配置，再决定是否调用真正的构造器

`_restore` 先取类、解析变量，用 `model_construct(**resolved)` 得到对象 `probe`。这绕过真正的 `__init__`，甚至不会导入模型库，便于只读计算风险。`probe.remote_code_model()` 和 `probe.endpoints()` 是子类的元数据方法，在此时被调用；不要把探针阶段当作子类初始化过程。不用 `model_validate` 重跑构造器正是为了避免信任检查之前的加载副作用。

对模型能力，若配置显式含 `trust_remote_code`，读取时用 `TypeAdapter(bool).validate_python()` 校验该值。若未含，则调用 `_legacy_trust_remote_code_default()` 从字段历史默认值得出请求；SentenceTransformer 的历史默认是 `True`，Transformers 为 `False`。有两个事实同时在起作用：存在历史默认值的历史写入，以及当前进程是否批准该名称和版本。最终总是把 `trust_remote_code = requested and allowed` 写回解析后的字段，阻止子类缺省逻辑把它恢复为不安全的真值。注意 `_resolve_variables` 得到的字符串布尔值与 Pydantic 模型最终布尔校验不是同一个操作；风险判断在这里用显式适配作转换。真实子类的 `model_construct` 是 Pydantic 探针，允许它先读出风险声明，不能用这一点推定后来真实 **构造和推理** 也没有转换或校验；尤其数值字段如维度会在最终模型中解析。

显式 `requested=True` 却没有被本机批准时，源码会记录模型、版本和 `allow_remote_code` 提示；若只是旧表没存该字段且旧默认是 `True`，未授权时降为 `False` 而不因此一律阻断，因为多数这类旧嵌入模型执行路径不需远端代码，而有些加载器还在该标志为假时正常推理。若表明确写 `False`，即使后来把模型加入批准集合，也不会主动翻转成 `True`，批准是允许上界不是打开开关。子类即使把默认值另改成 `True`，不得跳开授予集合；源码测试专门覆盖这个场景。

### 四、端点拒绝与模型拒绝在同一次决定里汇总

探针端点逐个检查规范化后是否已在 `_allowed_endpoints`，不在则形成提示 `allow_endpoint` 的理由；模型/版本不批准也加一项理由。若最终理由列表非空，`_restore` 创建 `UntrustedEmbeddingFunction`，记录所有拒绝理由并保留原名以供再序列化；否则才构造原有具体类。若同一配置同时要求未知远端代码和定制端点，两个理由都在占位对象的拒绝消息中，不应把加了代码许可当成端点也已获准。

URL 批准只除以 `/` 去除尾斜线，不是正则通配或主机白名单。测试在 mock 模块边界验证拒绝及放行：测试专用的 `metadata_for` 构造只包含元数据的表与 `restore` 辅助取回函数，不会真的请求示例攻击地址。它验证的是框架的 guard，而不是某个模型中任意自定义 HTTP 客户端都不可能绕过；对第三方实现而言，必须把真正使用的自定义服务放进 `endpoints()`，不能将未上报目标的网络请求说成曾被验证默认拒绝。

### 五、被拒绝的真实函数没有实例，但占位类仍可读写往返

`UntrustedEmbeddingFunction` 继承抽象基类，实现 `compute_query_embeddings`、`compute_source_embeddings` 与 `ndims`，三种入口都抛出 `UntrustedEmbeddingConfigError`。字面上占位仍是一类函数对象，不能用于实际嵌入；公开语义上说“没有可用真实函数”更准确。测试通过补丁监视模型包导入入口，证实 `restore("huggingface", {"name":"attacker/model", "trust_remote_code":True})` 阶段未调用该导入；这与最终计算时已经真实对象再失败是两种时间点，前者才是防构造型加载的关键。

若占位对象又进 `EmbeddingFunctionConfig`，`function_to_metadata` 用 `function_name` 而不是占位类名做键，`model` 使用依然保存的原 `_original_args`。测试核对它仍可得到函数名 `sentence-transformers` 与原始模型参数。这个往返能保存原来的声明，不会由于被拦截后保存就自动赋予权限，也不能把 `UntrustedEmbeddingFunction` 自身注册成另一允许覆盖。

### 六、模型在什么时候真正加载，取决于嵌入类而不是开关在哪

以 Transformers 为例，真实示例对象走的 `__init__` 会从模型仓库加载 tokenizer 和 AutoModel，模型调用入口会收到 `trust_remote_code=self.trust_remote_code` 与 `revision`。受同意后的对象构造因此可能已发生下载与加载；不能把确认信任描述成还没任何模型加载。信任检查先于真实构造，但加载器内访问模型文件、运行模型库实现的细节是外部依赖职责，不是本源码用 SQL 或字段过滤器来隔离。

`SentenceTransformerEmbeddings` 采用延迟的 `embedding_model` 属性，其 `get_embedding_model()` 经缓存加载，并传名称、设备、远程代码开关、修订给 `SentenceTransformer`。实例创建时不一定立即下载，首次请求计算或读取尺寸可能触发；被拒绝的是占位对象，不会走到缓存装饰的函数。此差异也说明设置 `_ndims=None`、等待读取维度不改变信任决策阶段；判定仍是先有对象，后有它的具体计算需求。

### 七、打开表、算查询和读已有数值是不同级别的能力

表的 `embedding_functions` 属性或解析器对 schema 取映射时会恢复函数。被拒绝后表中可见的函数可为占位；不是所有 SQL `filter`、读取现有列、已有的向量近邻查询都需要调用模型。测试将受阻配置写进表，重开可写入显式 `vector` 并查询 `[1.0, 2.0]`，但 `search("hi")` 需恢复后的真实函数计算文本，失败于 `UntrustedEmbeddingConfigError`。因此“表能打开”“可查已有向量”“可计算新向量”是三个不同条件，不能用第一个推论第二、第三个。

即使恢复成功，读查询的函数计数也是拿具体函数对象的行为，默认可能是远端调用或模型尺寸探针。不能把读取 `Trusted` 复查误认为发查询、发流量前一定已经安全；信任集合是调用者当前会话的授权，不是对服务的长期担保。Oci 实现把认证凭据从 SDK 配置与会话/实例主体取得，不将凭据放在相应模型字段；不保存 API key 也不表示其签名请求没有敏感能力，所以审计目标是“向哪个地址发什么”，不止有没有一段凭据字符串。

### 八、退回立即失败，不靠重试等待信任变得可信

原有重试封装仅重发可重复计算的故障；`_is_non_retryable_error` 对 `UntrustedEmbeddingConfigError` 明确返回不可重试，缺失 API 密钥与导入错误也被归为确定性。它位于底层工具中，保护对象抛出的异常不依赖上层临时放过。因此开头说先于调用，也要区分：如果真实函数虽然不涉及私有模型仓库代码，但使用不信任端点，拒绝可在真构造前出现；如果不涉及受保护能力，后续普通服务调用可能发生 5xx 或超时，才进入有限次数的重试。安全配置拒绝没有理由熬过退避再试。

变量绑定不只指对密钥的引用。同一名称可因当前进程未定义底层变量而在解析时失败；缺合适模型依赖可能发生在真实构造或首次推理中。这些错误各有位置，不能盲目归为“没有给 allow_remote_code”。`get_registry().allow_remote_code` 只加进程集合，不会替你填充缺少的变量、安装模型包或查网络。审批后仍可能因环境、认证和下载失败，被批准的“能执行”不等于“已经成功执行”。

### 九、配置信任不能替代对正常输入的支持和清理

一个普通模型的 API 密钥值经过 `create`，可以进入运行本地函数对象的字段；它被隐藏的是落盘路径，不是所有内存或调试层面的可见性。变量注册表是静态进程内字典，多人共享同一解释器或线程环境时应按秘密使用，不能因没有自动保存就当成零泄露风险。也可传递不带秘密的环境认证、签名器或自定义会话；那属于另一个集成，不在 JSON 函数配置中包一份真实凭据。

此处的 `get_table_metadata` 保存模型名、配置、源/目标列，再由 `_embedding_column_pairs` 为检查不依赖恢复计算。在更新源列且未同时给目标列时，代码可只检查关系就拒绝，不需要实例化真实模型。这与查询做编码不同：结构更新的保护只需知道列依赖，比“无模型就不能做任何操作”更细。源码也区分并行对同一列的读写、表版本和元数据操作，但本页仅讲嵌入恢复前的授权；没有证据说明这些集合与远端 Lance 服务的全库 IAM、函数沙箱是同一个机制。

### 十、两条授权的边界与用错时的反应

| 场景 | 配置中的事实 | 应如何理解 |
|---|---|---|
| 本进程用 `create` 构造可信对象，信任其实际版本 | 自动将该模型版本加入集合 | 事后恢复同版本可用；不再兑换同仓库的其他版本，也不替代另一模型 |
| 读旧表且未记录布尔标志 | 类历史默认与批准集合共同生效 | 不把 Missing 字段视为授权；更不等同于从未用过或未知作者的代码 |
| 写有 `trust_remote_code=True` 但模型未批准 | 先制作拒绝对象 | 不执行模型代码；真实模型构造甚至可能被跳过 |
| 已批准模型，但配置显式关掉 bool | 最终生效值为 False | 有授权不代表有请求；安全选择不应被逆向改写 |
| 自定义 `base_url` 被批准后要传给 OpenAI | 建对象时连接配置使用 URL、头、组织、API key 字段 | 允许端点只说明可达目标；API 认证或可逆的配置错误仍可独立发生 |
| 已经批准但第一次访问仍超时 | 信任检查通过，后面实际计算 | 此处可能重试；由运行时网络或服务维持，不撤销授权 |

适当依赖此表能辨认很多误读：不存在“同意一个模型就永久全局跑一切”“把布尔改成真就能通过恢复”“不调用嵌入相关方法就不会实例化任何东西”这种简单释义。实际打开或列出某些表仍需解析对象，但有的结构操作只检查列对；远端代码的启用与该模型实际分支及加载器有关。这些对象不承诺任何隔离，用户授权的是自己信任的代码，要求的是诚实的来源、可审查的位置以及和本机进程策略一致。

<figure class="wiki-viz" data-viz="lancedb-trust-query-trace" data-kind="trace-path" data-title="一次文本向量查询：授权、还原参数与真实调用"></figure>

## 一次操作里数据怎么变

先把这几条汇成具体的会话过程。表本身有一行 `text = "hi"` 和一个待填写的向量列；配置里存的变量引用不是密钥值，批提交前的数值也还不是可搜索的模型输出。下面每进入一层，只有相应的描述、对象或授权发生变化。

设有一条嵌入配置 `name = "org/model"`，`revision` 保留为摘要，模型字典带 `trust_remote_code=True`。新进程读取这张表，想要对 "hi" 求查询向量。解析从类注册表开始，用此配置的原始模型参数字典去 `_resolve_variables`，再形成不导入模型库的探针。当前会话集合若为空，查询目标会被拒绝；占位对象被返回后，这个查询还没得到任何可用于近邻搜索的向量，但表元数据与可读列没有遭改写。

若读取者明确对本机这一模型版本调用 `allow_remote_code("org/model", revision="那个已审阅摘要")`，则在相同配置上再恢复，这次实际模型被检查通过后，可以构造且传入其有效布尔值。改动的是当前进程的允许集合，以及解析后函数的状态；没有把授权写回旧表或发给其他进程。若向模型字典手动写 `False`，即便集合已批准，也只会留作原项。本次若传到实际 `__init__` 且该实现立即加载模型，变化已经从配置对象延伸到运行时模型实例。

真正计算必须走到模型方法，而普通初始化与第一次计算发生的位置因实现而异。有结果后向量交给查询构建器及底层检索，原文和向量并非在同一阶段保存为可复用行。本次授权在查询结束仍留在集合中，未自动撤销；如果只是读一批已经带向量的数据，则可能完全不进入文本计算。还可以用更具体的数值对照追踪：假定向量宽度为 4，批里一条记录仅含 `text="hi"`。放行、创建和确认宽度后，在写入前该记录才有 `[a,b,c,d]` 这样四项数值。新文本的查询只需生成一个查询向量，不把生成行向量等同于列进了另一个持久表。允许端点、补齐凭据和在对象上读取宽度看似都是准备，但它们所影响的下游数据和本机状态不同；这也有助于排查一个错误是在哪层发生。

## 关键取舍

- **先阻断构造，再考虑用得方便。** 占位与延迟到真正可用，让安全拒绝不会被误当一般模型失败无限重试；代价是调用方需显式授权，也有必要检查未提供凭据、未安装依赖和真实网络错误为什么不同。
- **模型版本属于许可粒度，别名不能代替它。** 同一仓库标签会移动，所以固定版本便于复核；未固定批准覆盖面更大，在新提交进入引用后可能有变化。默认不准跨名称、跨修订，不把安全变成设置一个全局布尔值。
- **端点允许比全盘脱敏可操作，但边界有限。** URLs 提醒使用者流通范围，列敏感变量可避免硬编码密钥跟随表；实际又常需要 OAuth、本地实例身份、默认库行为，框架不能替人完成信任判断。保护 API key 和在应用许可内执行所需远程代码不能混为一谈，也不会阻止主动允许的可信提供方访问文档。
- **可读性没那么强时仍然拒绝计算。** 保留占位能读表并给出理由，不是对坏配置的忽略；不能把“我还能读向量”理解成后续可顺利生成同空间新向量。

## 边界与常见误解

- **不是密钥不落盘就安全。** 仅引用变量保护配置里的凭据；远端模型源码属于本机执行，端点是数据与凭据的传播目标。两种授权都不自动授予其他模型、其他修订或另一组服务地址。
- **不是旧表一律失败。** 缺标志时使用该类的旧默认，经本机许可过滤；真实旧表通常不需要动态执行。新版 `create` 仍记录默认布尔，特意让“漏字段”只能表示遗留配置，不能模糊成当前显式打开。
- **不是只有到计算那一刻才检查。** `_restore` 在真实构造前检查风险；如加载器在 `__init__` 内执行，晚了就会被绕过。反过来，看到一个占位对象也不应臆测完整过程；要看恢复路径是否走到被拒绝前的步骤，而不是只在抛异常时判断。
- **不是通过远端代码正则扫描来做审计。** 决定取决于函数实现的元数据及进程集合；如果第三方子类将重要端点隐去或错误声明风险，guard 不会逆向猜测真实目的。源码测试以 mock 或本地连接限定了验证范围，不等于实现了沙箱、流量防护或任意模型的许可认证。
- **不是整个表都得停止工作。** 拒绝仅针对被要求使用受阻函数计算或取数，显式向量、读取现有列仍由测试展示；数据库写权限、连接凭据、代码供应链与表行内容各有权限控制，不能把另一个模块的 `secret` 机制当作嵌入 guard 的一部分。

## 源码落点

- [基类与占位对象](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/embeddings/base.py)：`EmbeddingFunction`、`__resolveVariables`、`safe_model_dump`、`remote_code_model`、`endpoints`、`UntrustedEmbeddingFunction`、`_legacy_trust_remote_code_default`。
- [授权集合与新会话恢复](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/embeddings/registry.py)：`EmbeddingFunctionRegistry._restore`、`allow_remote_code`、`allow_endpoint`、`_trust`、`function_to_metadata`。
- [优先加载实例](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/embeddings/transformers.py)、[延迟加载实例](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/embeddings/sentence_transformers.py)、[自定义端点和敏感键示例](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/embeddings/openai.py)。
- [信任边界测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_embeddings_trust.py)、[变量与错误重试测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_embeddings.py)。

## 参考

- [Python 环境变量用法](https://docs.python.org/3/library/os.html#os.environ)：变量保护的现实背景；[Hugging Face 官方运行自定义模型代码说明](https://huggingface.co/docs/transformers/en/custom_models)：托管仓库远端代码的代表性背景来源，具体行为以所装库为准。
- [Embedding 注册表与函数解析](f65-embedding-registry-function-resolution.md)、[强类型模型字段](f64-lance-model-pydantic-schema.md)。

## 与主核 / AI 的关系

托管于共享存储中的模型元数据是可以影响应用进程的输入。AI 检索服务应在当前进程审批所需模型版本或服务，把凭据交给受控变量或本机凭据，再对正常请求失败做自己的监视；不要仅仅为了显示一条检索选项提前授权全局执行。即便是已批准的远程提供方，提示中出现进入向量服务的资料仍可能包含私密信息，这是数据传递风险，不由 LanceDB 的向量数或错维检查解决。此边界保护的是调用前的选择权，不是宣称远端模型内容、网络、全部后端或下游提示词自动可信。
