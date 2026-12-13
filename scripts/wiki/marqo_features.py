# -*- coding: utf-8 -*-
r"""marqo 的特性清单与图规划（wiki v2，T0-微档 20–32 页）。

marqo 是「neural search for humans」的 Python 客户端：它自己**不做向量检索**，
而是把「文本/图像切块 → 模型向量化 → 写入 OpenSearch 的 nested k-NN 文档 →
查询向量化 → 每字段一条 nested knn 查询 → 按 chunk 分数合并父文档」这条链路
包成 `Index.add_documents()` / `Index.search()` 两个动作。真正的倒排、图索引与
打分发生在 OpenSearch（`knn` + `nmslib` 引擎 + `hnsw` 方法块），模型推理发生在本
进程（torch / sentence-transformers / onnxruntime）。卡点集中在四处：索引
`_meta` 里必须同时有 `model` 与 `neural_settings` 才能被认成神经索引、
半填的 `neural_settings` 要按层补默认值、块文档与父文档共处一个索引靠
`must_not exists __field_name` 区分、以及 `__vector_<字段>` 的命名约定必须与
`knn_vector` 映射、查询体、结果合并三处同时对齐。

**源码规模（实测，2026-12）**：`repo_scale.info_for("marqo")` 对
`D:\opensource-repos\vector\marqo` 的扫描结果是 **36 文件 / 4,379 行**，档位
T0-微。这与本目录里更早的 `marqo_mechanism_specs.py`（codeload tarball 快照，
记 38 个 py、约 7.6k 行）不是同一份快照；下面所有锚点都是**在当前盘上文件里数
出来的行号**，以磁盘版本为准。

源码锚点（路径相对源码根 D:\opensource-repos\vector\marqo，行数为实测全文件跨度）：
  src/marqo/__init__.py                   1-10   —— 导出 Client/logger/SearchMethods 与 set_log_levels
  src/marqo/client.py                    1-198  —— Client 门面、punkt 自举、关自动建索引
  src/marqo/index.py                     1-500  —— Index 路由包装与 _batch_request（281 行后全为注释掉的预留路由）
  src/marqo/config.py                    1-51   —— URL 归因（localhost/s2search）、两个 device 默认值
  src/marqo/_httprequests.py             1-125  —— 四动词、body 三分支、超时/连接错误翻译
  src/marqo/errors.py                    1-63   —— MarqoError 五兄弟与 API 响应体解析
  src/marqo/enums.py                     1-12   —— SearchMethods / Devices
  src/marqo/utils.py                     1-21   —— construct_authorized_url
  src/marqo/version.py                   1-7    —— qualified_version 头
  src/marqo/marqo_logging.py             1-8    —— logger 与 formatter
  src/marqo/query.py                     1-1    —— 只有一行 docstring，没有查询语言实现
  src/marqo/parallel.py                  1-221  —— 多进程写入、IndexChunk、设备分片
  src/marqo/neural_search/neural_search.py 1-724 —— 建索引、写文档、两条检索、结果合并
  src/marqo/neural_search/backend.py     1-126  —— _mapping 反解、动态加字段、集群索引清单
  src/marqo/neural_search/configs.py     1-30   —— 默认 neural_settings、进程/线程上限
  src/marqo/neural_search/constants.py   1-10   —— 结果上限、忽略索引名、非法字符
  src/marqo/neural_search/enums.py       1-47   —— MediaType / MlModel / NeuralField / NeuralSettingsField
  src/marqo/neural_search/index_meta_cache.py 1-80 —— 进程内 IndexInfo 缓存与刷新
  src/marqo/neural_search/models/index_info.py 1-39 —— IndexInfo NamedTuple 与字段切分
  src/marqo/neural_search/routing.py     1-1    —— 只有一行 docstring，分片路由未实现
  src/marqo/neural_search/utils.py       1-40   —— dicts_to_jsonl、generate_vector_name、截断
  src/marqo/neural_search/validation.py  1-108  —— 字段名/向量名/可检索属性校验
  src/marqo/processing/text.py           1-154  —— 分词器映射、windowed 切块
  src/marqo/processing/image.py          1-446  —— 网格与检测框两条切图路径、框后处理
  src/marqo/s2_inference/s2_inference.py 1-246  —— vectorise、模型缓存键、输出形状归一
  src/marqo/s2_inference/model_registry.py 1-355 —— 六组属性字典与 loader 映射
  src/marqo/s2_inference/sbert_onnx_utils.py 1-236 —— ONNX 导出、provider 选择、会话编码
  src/marqo/s2_inference/sbert_utils.py  1-93   —— Model 基类、SBERT、TEST
  src/marqo/s2_inference/hf_utils.py     1-79   —— HF_MODEL 与 mean/cls pooling
  src/marqo/s2_inference/clip_utils.py   1-216  —— CLIP 双编码器与 _is_image 判定
  src/marqo/s2_inference/random_utils.py 1-50   —— 哈希种子随机模型
  src/marqo/s2_inference/configs.py      1-9    —— cpu / 归一化 / 128 三个默认值
  src/marqo/s2_inference/types.py        1-14   —— 类型别名出口
  src/marqo/s2_inference/logger.py       1-10   —— 带线程名的 logger
  src/marqo/neural_search/models/__init__.py 1-5 —— 一个占位类，与 index_info.py 的同名类不是一回事

**README 与源码的核对（按源码写，不按 README 的措辞写）**：
  - README 说多模态用的是「CLIP models from HuggingFace」，源码里 `clip_utils.py` 是
    `import clip` 直接 `clip.load(model_type)`（OpenAI CLIP 包），没走 transformers；
    `transformers` 只在 `hf_utils.py` 里给文本模型 `AutoModelForSentenceEmbedding` 用。
  - README 的示例输出里 `_score` 出现 1.2387788 这类大于 1 的值：建索引时 mapping 写的是
    `space_type: innerproduct`，分数口径由 OpenSearch 决定；客户端只透传 `_score`，
    自己不做归一，也不做二次打分。
  - README 的 Warning「不要在同一 OpenSearch 集群上跑别的应用，因为 Marqo 会自动改集群设置」
    在源码里对应的就是 `Client.__init__` 对非 s2search 集群写
    `persistent.action.auto_create_index=false`，以及 `create_vector_index` 每次重建 mapping。
  - README 说 `add_documents()` 会在索引不存在时自动建索引，源码确实如此（404 兜底）。
  - README 没写、但源码里明确是空壳的三处：`query.py` 与 `neural_search/routing.py`
    各只有一行 docstring（没有查询语言、没有分片路由），`index.py` 第 281 行之后全是
    注释掉的预留路由。`image.py` 的 `filter_boxes()` 过滤的是**图像检测框**（按面积与
    长宽比），不是查询过滤器。本版本也没有 hybrid 检索——`search()` 只有 NEURAL 与
    LEXICAL 两条分支，没有合并层。
  - `neural_search.py` 的模块 docstring 自己承认：缓存与 searchable_attributes 的交互在
    词法检索与向量检索下表现不同（未缓存字段在向量检索下直接搜不到）。这是源码承认的
    已知行为，本清单照实写成一页（D 组第 6 条），不写成缺陷也不写成卖点。

**与同域前序项目的对照（防串扰）**：
  - faiss / hnswlib 是**进程内**索引库：索引对象自己持有码本、倒排表、图结构，`search()`
    直接算距离。marqo 的进程里没有倒排表也没有导航图，它把 knn 查询体发给 OpenSearch，
    索引结构与打分参数（`ef_construction`、`m`、`hnsw`、`nmslib`）只是写进 mapping 的字符串。
  - pgvector / Milvus / Qdrant 是**数据库/服务端**实体：有自己的存储格式、段管理、WAL。
    marqo 没有这些，它是纯客户端；`index_meta_cache` 只是本进程里的一个字典。
  - 因此本清单不出现他库的类型系统、段合并、LSM 之类词；反面例子：`hnsw` 与 `nmslib`
    在本项目里是**合法的 mapping 字段值**，不列入禁用表。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字（跨多文件、多次状态
跃迁、失败模式多），不看挂几张图。这里把 8 条真正跨文件、带状态跃迁、失败模式明确的
机制链标成深页，每条都点出它跨的那几个文件：
  HttpRequests统一四动词与错误翻译 —— _httprequests.py + errors.py
  index_meta_cache进程内缓存与populate_cache —— index_meta_cache.py + backend.py
  add_documents主链路：兜底建索引与bulk写入 —— neural_search.py + backend.py + processing/text.py
  chunk_image图像切块：网格与检测框两条路径 —— processing/image.py + s2_inference/clip_utils.py
  add_documents_mp多进程写入与设备分片 —— parallel.py + neural_search.py + neural_search/configs.py
  search分发：校验、刷新线程与两条分支 —— neural_search.py + index_meta_cache.py + validation.py
  _vector_text_search的nested knn与多字段msearch —— neural_search.py + neural_search/utils.py + s2_inference/s2_inference.py
  SBERT_ONNX导出与会话provider选择 —— sbert_onnx_utils.py + model_registry.py + s2_inference.py
`Random` 模型、`filter_boxes` 这类单函数机制按标准页写，不硬凑深页。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式真的多的机制链。
DEEP = {
    "HttpRequests统一四动词与错误翻译",
    "index_meta_cache进程内缓存与populate_cache",
    "add_documents主链路：兜底建索引与bulk写入",
    "chunk_image图像切块：网格与检测框两条路径",
    "add_documents_mp多进程写入与设备分片",
    "search分发：校验、刷新线程与两条分支",
    "_vector_text_search的nested knn与多字段msearch",
    "SBERT_ONNX导出与会话provider选择",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 客户端与HTTP", [
        ("Client入口与启动自举：索引门面与punkt分词器",
         "用户 new Client(url) 就拿到索引门面，可直接 create_index/get_index/delete_index；构造期顺手补装 NLTK punkt，并在非 s2search 集群上关掉自动建索引",
         [("arch-layers", "Client到Index再到neural_search的三层转发分层",
           "让读者看到 Client 只持有 Config 与 HttpRequests、真正拼请求体的是 neural_search 模块函数，从而理解为什么删索引从两个入口进来都落到同一个函数"),
          ("sequence-diagram", "构造期punkt检查、缓存填充与关自动建索引的时序",
           "让读者看到 _ensure_nltk_setup 先跑、populate_cache 在后、关自动建索引只在非 s2search 集群执行，从而理解第一次 new Client 为什么会卡几百毫秒"),
          ("flow-chart", "index()与get_index()是否发HTTP请求的分叉",
           "让读者看到 index() 直接返回门面而 get_index() 先 GET 一次验证存在，从而理解离线拿门面为什么不会报错")]),

        ("Config的URL归因与设备默认值",
         "用户给一个 URL 和可选的索引/检索设备，Config 自己判断这是本机集群还是远程集群，并补上 cpu 默认值",
         [("matrix-grid", "localhost、0.0.0.0与远程域名三类URL的属性对应矩阵",
           "让读者看到只有本机两种写法会把 cluster_is_remote 置假、含 s2search.io 才额外置 cluster_is_s2search，从而理解 TLS 校验为什么只对远程地址开启"),
          ("state-diff", "set_url前后TLS警告抑制与cluster_is_remote的差异",
           "让读者看到本机 URL 走 disable_warnings、远程 URL 走 resetwarnings，从而理解同一份代码在两种部署下警告数量不同"),
          ("step-machine", "Config构造中url、timeout与两个device的赋值推进",
           "让读者看到 url 先经 set_url 归一、两个 device 各自独立回落到 cpu，从而理解检索与索引用不同设备时不用建两个 Config")]),

        ("HttpRequests统一四动词与错误翻译",
         "用户无论走哪个索引方法，底层都是同一个 send_request：四种动词、三种 body 形态，超时与连接错误被翻译成 marqo 自己的异常",
         [("flow-chart", "send_request对bytes、str与dict三种body的分支",
           "让读者看到 bytes 与 str 直接进 data、dict 先 json.dumps，从而理解 bulk 的 JSONL 字符串为什么不会被二次序列化"),
          ("matrix-grid", "四个动词与各自content_type默认值的对应矩阵",
           "让读者看到 get 与 put 只在有 body 时补 application/json、post 默认就带，从而理解删改请求为什么可能缺类型头"),
          ("sequence-diagram", "一次post从拼URL到__validate抛错的往返时序",
           "让读者看到 raise_for_status 在解 JSON 之前、HTTPError 被包成 MarqoApiError 并附上原响应，从而理解调用方拿到的异常里为什么还有响应体"),
          ("state-diff", "超时、连接失败与状态码失败三条出路的异常字段差异",
           "让读者看到 Timeout 与 ConnectionError 只带消息、HTTPError 带 status_code 与解析后的 message，从而理解重试逻辑该按哪个字段分派")]),

        ("错误层级：五种MarqoError与API响应体解析",
         "调用方 except MarqoError 就能兜住全部异常，需要细节时再看子类的 status_code 与 type 字段",
         [("graph-relate", "MarqoError到四个子类的继承与字段关系",
           "让读者看到只有 MarqoApiError 多出 status_code/code/type/link 四个字段，从而理解想按状态码分支时该先 isinstance 哪一类"),
          ("flow-chart", "MarqoApiError从响应体抽root_cause的分支",
           "让读者看到 text 为空就用原错误串、有 error.root_cause 才取第一项的 type，从而理解同一句报错为什么有时带错误类型有时不带"),
          ("matrix-grid", "五种错误类与触发位置的对应矩阵",
           "让读者看到非神经索引报 MarqoNonNeuralIndexError、连不上报 MarqoCommunicationError，从而理解排障时先看异常名就知道卡在哪一层")]),

    ]),

    ("B 索引创建与meta缓存", [
        ("create_vector_index：knn映射与_meta骨架",
         "用户调一次建索引，marqo 就把 knn 开关、ef_search、分片数、__chunks 的 nested 结构以及 model 与 neural_settings 一起写进 mapping",
         [("struct-layout", "创建请求体里settings、mappings与_meta的三段字段布局",
           "让读者看到 settings 里有 knn 与 ef_search、mappings._meta 里有 media_type 与 model、properties 只有 __chunks 一项，从而理解客户字段是后加而不是建索引时就有的"),
          ("step-machine", "从neural_settings取model名到写回缓存的推进",
           "让读者看到 model_name 从 index_defaults 里取出、同时写进 _meta 与本进程缓存，从而理解刚建完就能搜是缓存先有了值"),
          ("state-diff", "建索引前后进程内缓存多出的那条IndexInfo",
           "让读者看到 PUT 成功后缓存里立刻有一条带 properties 副本的记录，从而理解为什么紧接着的写入不会再去拉 _mapping")]),

        ("_autofill_neural_settings：半填设置的逐层补全",
         "用户只填一两个字段也能建索引，缺的键按层补默认值，treat_urls_and_pointers_as_images 为真而 model 为空时还会自动选 clip",
         [("flow-chart", "index_defaults整段缺失时的补全分叉",
           "让读者看到先整段补、再逐键补、最后补两级子字典，从而理解半填与全空走同一条补全路径"),
          ("matrix-grid", "四个补全层次与各自判空条件的对应矩阵",
           "让读者看到判空既看键缺失也看值为 None，从而理解显式写 None 与不写效果相同"),
          ("step-machine", "从用户半填字典到逐层填满的推进",
           "让读者看到每一步只补当前层、不覆盖已有值，从而理解用户显式给的值不会被默认值顶掉"),
          ("state-diff", "treat_urls_and_pointers_as_images为真但model为空时被改写成clip的前后差异",
           "让读者看到该分支只动 model 一个键、其它键照常补，从而理解图像索引为什么能只声明一个布尔量")]),

        ("IndexInfo与向量/文本字段切分",
         "调用方拿到一条索引信息后，用 get_vector_properties / get_text_properties 分出「哪些是向量字段、哪些是客户字段」，不必自己认前缀",
         [("struct-layout", "IndexInfo三个NamedTuple字段与properties的嵌套形状",
           "让读者看到 model_name 与 neural_settings 是平坦字段、properties 里还嵌着 __chunks.properties，从而理解取向量名为什么必须往下钻两层"),
          ("matrix-grid", "properties条目与两个切分方法的归类矩阵",
           "让读者看到以 __vector_ 开头的进向量集、受保护字段名两个集都不进，从而理解 __chunks 为什么不出现在文本字段里"),
          ("trace-path", "一个__vector_title字段穿过两个过滤器的轨迹",
           "让读者看到它在 get_text_properties 被前缀挡掉、在 get_vector_properties 被前缀收下，从而理解同一份 mapping 如何喂给两套逻辑")]),

        ("index_meta_cache进程内缓存与populate_cache",
         "用户检索与写入都不必每次拉 _mapping：进程内字典记住每个索引的模型名与字段，缓存未命中时向集群补拉一次",
         [("cache-hierarchy", "调用方、进程内字典与集群_mapping三层数据位置",
           "让读者看到缓存在进程内存里、真值在集群 mapping 里、两者靠 refresh_index 同步，从而理解多客户端进程为什么会看到不同字段集"),
          ("sequence-diagram", "search前缓存未命中的补拉时序",
           "让读者看到命不命中都只补一次、后台线程另开一路刷新，从而理解首次检索为什么比后续检索慢一点"),
          ("flow-chart", "populate_cache遇到非神经索引时吞异常的判定",
           "让读者看到 MarqoNonNeuralIndexError 被 pass 掉、其它异常照常抛，从而理解集群里混着普通索引时启动为什么不炸"),
          ("state-diff", "缓存命中与未命中两条路径前后字典的差异",
           "让读者看到未命中会多一条记录、命中连一次 HTTP 都不发，从而理解缓存是纯读路径上的加速而不是一致性保证")]),

        ("backend.get_index_info：从_mapping反解与非神经拒绝",
         "开发者给一个索引名，backend 把 _mapping 响应解成 IndexInfo，同时校验它确实是神经索引，不是就抛专门的异常",
         [("struct-layout", "_mapping响应里index名到_meta两个必填键的路径",
           "让读者看到必须 index_name → mappings → _meta 三级都在，且 model 与 neural_settings 都非空，从而理解少一个键就会换一种报错"),
          ("flow-chart", "三个校验点失败时的三种拒绝分支",
           "让读者看到结构不对与缺 model、缺 neural_settings 分别抛不同消息，从而理解排障时异常文案直接指出缺哪一层"),
          ("state-diff", "反解成功后写回缓存的字段对照",
           "让读者看到 properties 取的是原始 mapping、model 与 settings 被提成平坦字段，从而理解后续切分方法拿到的形状")]),

        ("add_customer_field_properties：动态加字段与knn_vector方法块",
         "用户写入新字段时 marqo 自动给它在 __chunks 下加一个 knn_vector 子字段，维度和方法块由模型属性决定",
         [("struct-layout", "knn_vector字段里dimension与method四层嵌套",
           "让读者看到 dimension 来自模型属性、method 里写死 hnsw/nmslib/innerproduct 与 ef_construction=128、m=24，从而理解换模型就必须换索引"),
          ("step-machine", "新字段名到向量名的三步推进",
           "让读者看到先 generate_vector_name 加前缀、再用 validate_vector_name 校验前缀与保留名，从而理解客户字段名为什么不能以 __vector_ 或 __chunks 开头、也不能叫受保护字段名"),
          ("state-diff", "PUT _mapping前后缓存properties的合并差异",
           "让读者看到客户字段被加到顶层、向量字段被合进 __chunks.properties，从而理解一次写入为什么同时改两处映射")]),

    ]),

    ("C 文档写入与预处理", [
        ("add_documents主链路：兜底建索引与bulk写入",
         "用户丢一批文档进去，marqo 逐字段切块、逐块向量化、塞进 __chunks，再用一条 bulk 请求把父文档与块一起写进去",
         [("flow-chart", "索引不存在404时先建再取的兜底分叉",
           "让读者看到只有 404 且消息含 index_not_found_exception 才兜底建索引，其它 API 错误照抛，从而理解写错集群地址不会被静默建成新索引"),
          ("step-machine", "逐字段判定字符串或图像到切块向量化的推进",
           "让读者看到字符串且不像图像才走文本切块、否则一律当图像切、最后校验块数与向量数相等，从而理解长度不一致时为什么直接 RuntimeError"),
          ("struct-layout", "bulk请求体相邻两行的index指令与文档体布局",
           "让读者看到每篇文档占两行、第一行只放 _index 与 _id、第二行是去掉 _id 的正文字段加 __chunks，从而理解 JSONL 为什么必须是偶数行"),
          ("state-diff", "写入前后文档从客户字段变成带块数组的差异",
           "让读者看到客户字段原样保留、额外多出 __chunks 数组，从而理解检索时为什么父文档与块文档能共处一个索引")]),

        ("split_text文本切块与windowed重叠",
         "用户丢一段长文本，marqo 按句/词/字/段落切开，再按 split_length 与 split_overlap 组成有重叠的块，避免切在句子中间",
         [("step-machine", "分词到窗口切分再到重建文本的三步推进",
           "让读者看到先选分词函数、再用窗口取段、最后按分隔符拼回字符串，从而理解重叠是在分词序列上做的而不是在字符上做的"),
          ("array-segments", "分词结果在窗口里按长度与重叠滑动的分段",
           "让读者看到步长等于长度减重叠、每段窗口各不相同，从而理解 split_overlap 一旦逼近 split_length 步长就会退化成零"),
          ("matrix-grid", "四种split_by与各自分隔符的对应矩阵",
           "让读者看到字符切分用空串连接、其余用空格，从而理解自定义分隔符为什么要单独传"),
          ("state-diff", "重叠为0与为1时同一段文本切出的块差异",
           "让读者看到相邻块从互不共享到共享一句，从而理解重叠调大时块数与向量数同步变多")]),

        ("chunk_image图像切块：网格与检测框两条路径",
         "用户给一张图片，既能按固定网格切，也能用目标检测框切；两种路径都保证原图整张也在块列表里",
         [("flow-chart", "method为空、simple与fastercnn三条分叉",
           "让读者看到空方法直接把原图当唯一块、simple 走网格、fastercnn 走检测，从而理解为什么 method 不做默认值就不会多切"),
          ("matrix-grid", "三种patch方法与是否带原图整块的对应矩阵",
           "让读者看到两种切法都把 (0,0,宽,高) 放在块列表首位，从而理解检索结果里为什么总能有整图命中"),
          ("trace-path", "一张图从加载到patch列表与原始坐标框的轨迹",
           "让读者看到先在缩略尺寸上切、再把框按比例还原到原始尺寸，从而理解 bboxes_orig 与 patches 一一对应"),
          ("step-machine", "PatchifySimple与PatchifyPytorch里infer到process的推进",
           "让读者看到 infer 只做前向拿到框、process 里再过滤与抑制、最后统一还原坐标，从而理解检测模型的输出为什么不能直接用")]),

        ("检测框后处理：filter_boxes与rescale_box与贪心选帧",
         "用户拿到的检测框先按面积与长宽比筛掉细长碎片、再把坐标换回原图尺度；库里另有一个贪心选帧助手，可从一批框里挑出彼此最远的几个（当前没有被切图主流程调用）",
         [("array-segments", "候选框数组按面积与长宽比筛出的下标子集",
           "让读者看到过滤只返回下标、不复制框本身，从而理解后续面积数组要按下标同步裁剪"),
          ("step-machine", "贪心选帧从起点到当前参考中心的推进",
           "让读者看到每轮算到全部剩余点的距离、取最远者、再用已选前三点的均值当新参考，从而理解选出来的点为什么互相分散"),
          ("state-diff", "rescale_box前后四元组坐标的缩放差异",
           "让读者看到宽高各自乘一个比例、x 与 y 用不同因子，从而理解非等比缩放时框为什么不会变形")]),

        ("add_documents_mp多进程写入与设备分片",
         "用户文档多时打开 use_parallel，marqo 按进程数切分文档、给每进程分一个设备、并行跑同一套写入流程",
         [("timeline-gantt", "多个进程在时间轴上重叠处理各自分片",
           "让读者看到每个进程内部还按 batch 串行、进程之间才重叠，从而理解并行加速来自进程而不是块"),
          ("flow-chart", "cpu与cuda的进程数分叉",
           "让读者看到 cpu 取核数与上限的较小值、cuda 直接给固定上限，从而理解同一台机器换设备后并行度会变"),
          ("sequence-diagram", "主进程切分到Pool.map再到子进程写入的往返",
           "让读者看到 IndexChunk 被整对象投递、子进程各自建 Config 副本，从而理解为什么 Config 要做深拷贝"),
          ("matrix-grid", "进程数与GPU数组合出的device列表矩阵",
           "让读者看到 cuda 设备编号按 GPU 数循环重复再截到进程数，从而理解四进程两卡时会出现两两复用")]),

    ]),

    ("D 搜索分发与向量检索", [
        ("search分发：校验、刷新线程与两条分支",
         "用户一次 search 调用先被校验结果条数与字段名，起一个后台线程刷新索引缓存，再按 NEURAL 或 LEXICAL 分到具体检索函数",
         [("flow-chart", "NEURAL与LEXICAL与未知方法的三条分叉",
           "让读者看到 method 大小写归一后只认两个常量、其余直接抛错，从而理解写错枚举值不会被当成默认检索"),
          ("sequence-diagram", "search里起后台刷新线程与主线程查询的时序",
           "让读者看到后台线程与主查询并发、结果拼上耗时与 query 字段，从而理解首次检索可能用到旧缓存"),
          ("matrix-grid", "NEURAL与LEXICAL在结果条数上限上的对应矩阵",
           "让读者看到外层放到 500、向量检索内层只认 100，从而理解 search(limit=200) 为什么在 NEURAL 下会被内层拒掉"),
          ("state-diff", "highlights为False时命中项被删掉高亮字段",
           "让读者看到只在返回前删 _highlights、查询本身不变，从而理解关高亮省的是传输量不是计算量")]),

        ("_lexical_search的bool查询与块文档排除",
         "调用方走词法检索时，查询文本对每个可检索字段做 match，再用 must_not exists 把块文档排除掉，只留父文档",
         [("struct-layout", "bool查询里should数组与must_not的存在性条件",
           "让读者看到 should 里每个字段一个 match、must_not 只针对 __field_name，从而理解块文档为什么不会混进结果"),
          ("flow-chart", "searchable_attributes为空与给定时选字段的分叉",
           "让读者看到未指定就用缓存里的全部文本字段、指定了才与缓存取交集，从而理解未知字段名不会报错而是少搜"),
          ("trace-path", "一条命中文档从块到被排除的轨迹",
           "让读者看到父文档没有 __field_name、块文档有，从而理解同一索引里两类文档如何被一条条件分开")]),

        ("_vector_text_search的nested knn与多字段msearch",
         "用户一句自然语言查询先被向量化，然后每个向量字段各一条 nested knn 查询，合成一条 msearch 一次性发出",
         [("sequence-diagram", "查询向量化到msearch往返的时序",
           "让读者看到 text 先经 split_text 取第一段再向量化、随后拼 body 发 msearch，从而理解查询文本为什么要先切块"),
          ("struct-layout", "nested查询里path与inner_hits与score_mode三段",
           "让读者看到 path 指向 __chunks、inner_hits 排掉向量字段、score_mode 取 max，从而理解父文档分数为什么等于最好块分数"),
          ("array-segments", "body数组里每个向量字段占两行",
           "让读者看到一行 index 指令加一行查询体、多个字段首尾相接，从而理解 msearch 与 bulk 用的是同一种 JSONL 排布"),
          ("flow-chart", "没有向量字段时提前返回空hits的分叉",
           "让读者看到 body 为空就直接返回空结果、根本不发请求，从而理解空索引检索为什么返回空而不是报错")]),

        ("多字段结果合并与两级排序",
         "调用方看到的一条结果可能来自多个字段：marqo 按 _id 归并块、块内按分数降序、文档间按首块分数降序",
         [("graph-relate", "同一个_id的父文档与它多个块chunk的聚合关系",
           "让读者看到 gathered_docs 以 _id 为键、doc 只留一份、chunks 不断追加，从而理解多字段命中如何变成一条结果"),
          ("step-machine", "gathered_docs按_id合并chunks的推进",
           "让读者看到第一次见到就建档、之后再见到只追加块，从而理解同分块为什么不会丢"),
          ("collection-state", "排序后每个文档的chunks列表与首个分数",
           "让读者看到 sort_chunks 排块、sort_docs 只读每个文档的第一块分数，从而理解文档排序其实只由最好块决定"),
          ("trace-path", "一次查询结果从多份responses到有序文档的轨迹",
           "让读者看到先剔掉没有 inner_hits 的父文档、再排序，从而理解为什么有些命中最后消失了")]),

        ("高亮输出：simple与preserving两种格式",
         "用户拿到的检索结果默认是简化格式（一条高亮加分数），也可以要保留原文档的高亮数组格式",
         [("matrix-grid", "两种输出格式与字段的对应矩阵",
           "让读者看到 simple 把高亮塞进 _highlights 字典、preserving 给 highlights 列表，从而理解同一份块数据能拼出两种外观"),
          ("state-diff", "_clean_doc前后受保护字段的删减",
           "让读者看到 __chunks 与 __chunk_ids 被删、doc_id 非空时才补 _id，从而理解返回体里为什么看不到内部字段"),
          ("struct-layout", "simple格式里_highlights与_score的字段位置",
           "让读者看到 _highlights 只取首块、_score 也取首块，从而理解两处分数为什么永远一致")]),

        ("searchable_attributes与缓存不一致的已知行为",
         "用户指定只搜某些字段时，marqo 用缓存里的字段集做交集；缓存还没刷新到新字段时，向量检索会直接搜不到那个字段",
         [("matrix-grid", "词法与向量检索在未缓存字段上的行为矩阵",
           "让读者看到词法检索搜单个未缓存字段仍能命中、向量检索同情形返回空，从而理解两条路径对缓存的依赖程度不同"),
          ("flow-chart", "raise_on_searchable_attribs为真时校验失败的分叉",
           "让读者看到严格模式抛错、宽松模式取交集，从而理解同一组参数为什么有两种结果"),
          ("state-diff", "缓存未命中前后查询字段集合的差异",
           "让读者看到没缓存的新字段被交集剔掉、缓存刷新后自动回来，从而理解这段行为是暂时的而不是永久丢字段")]),

    ]),

    ("E 模型注册与ONNX", [
        ("MODEL_PROPERTIES注册表与load_model_properties合并",
         "用户写模型名就能用，维度和分词上限由注册表决定；注册表把 CLIP、SBERT、HF、ONNX、测试与随机六组属性合成一张表，再挂上 loader 类",
         [("struct-layout", "注册表顶层models与loaders两个键的结构",
           "让读者看到 models 里每条含 name/dimensions/tokens/type、loaders 里是 type 到类的映射，从而理解模型名与实现类是两条独立的查找"),
          ("matrix-grid", "六类模型前缀与loader类的对应矩阵",
           "让读者看到 clip/sbert/hf/sbert_onnx/test/random 各指一个类，从而理解换个前缀就换了一套加载逻辑"),
          ("step-machine", "六组属性字典依次update的合并推进",
           "让读者看到先后顺序决定同名键谁赢、SBERT 还额外加了去前缀的短名别名，从而理解简写模型名为什么也能命中"),
          ("flow-chart", "取模型属性与取loader的两次查找分叉",
           "让读者看到先查 models 拿 type、再查 loaders 拿类，缺任一步就抛 KeyError，从而理解加模型要改两处")]),

        ("vectorise与模型缓存键与输出形状归一",
         "调用方只要给模型名和内容，vectorise 负责加载或复用模型、编码、并把各种输出类型统一成二维浮点列表",
         [("flow-chart", "缓存键缺失时加载模型的分叉",
           "让读者看到缓存键是模型名与设备的二元组、命中就复用实例，从而理解换设备会重新加载一份模型"),
          ("state-diff", "编码输出从张量到二维列表的转换差异",
           "让读者看到一维张量被补成 1×N、numpy 与张量走不同转换、长度为零直接抛错，从而理解单句查询为什么也拿到二维结果"),
          ("matrix-grid", "三种输入容器与三条转换路径的矩阵",
           "让读者看到张量、数组、列表各走各的转换分支，从而理解自定义模型返回元组时会落到 TypeError")]),

        ("编码器家族：CLIP、SBERT与HF的encode与归一化",
         "用户换模型名就换编码器：SBERT/TEST/HF/random 四个继承 Model 基类，CLIP 与 SBERT_ONNX 各自独立成类，但都提供 load/encode 两个同名方法",
         [("arch-layers", "Model基类下的SBERT与TEST与HF与Random，以及链外的CLIP与SBERT_ONNX",
           "让读者看到 CLIP 与 SBERT_ONNX 并不是 Model 子类、只是凑巧同名方法，从而理解 vectorise 只依赖鸭子类型而不依赖继承"),
          ("state-diff", "归一化为真与假时同一条向量的差异",
           "让读者看到为真时按 L2 逐行缩放、为假时保持原尺度，从而理解内积检索为什么要求建索引与查询时归一化一致"),
          ("flow-chart", "CLIP按_is_image判定走encode_image或encode_text的分叉",
           "让读者看到先看后缀名与 URL、再回落到 default 参数，从而理解同一模型为什么能同时接文本与图片字段")]),

        ("SBERT_ONNX导出与会话provider选择",
         "用户选 onnx 前缀的模型名就走 ONNX：先导出成文件、再建推理会话，cpu 上跑 CPU provider，有 CUDA 才用 CUDA provider",
         [("sequence-diagram", "load里prepare到convert到session三步时序",
           "让读者看到先加载 tokenizer 与 torch 模型、再导出、最后建会话，从而理解第一次加载为什么慢而之后只走会话"),
          ("flow-chart", "cuda请求但onnxruntime缺CUDA provider时的回落分叉",
           "让读者看到 cuda 请求在没有 CUDA provider 时静默回落到 CPU，从而理解同一份配置在两种机器上行为不同"),
          ("struct-layout", "导出ONNX时输入输出名与动态轴的声明",
           "让读者看到三个输入名与两个输出名都被声明成动态轴、输出名沿用了 start/end 这套命名，从而理解批量大小为什么不必固定"),
          ("state-diff", "enable_overwrite为真与假时是否重导出的差异",
           "让读者看到文件已存在且不覆盖就跳过导出、否则重写，从而理解改模型后必须手动打开覆盖")]),

        ("Random哈希种子模型",
         "用户测试与压测可以选 random 系列模型，它不下载任何权重，用句子哈希当随机种子，同一句话永远得到同一个向量",
         [("step-machine", "句子到哈希到取模到设种子的推进",
           "让读者看到 sha256 取十六进制后转整数再对一亿取模，从而理解不同句子的种子碰撞概率极低但并非为零"),
          ("state-diff", "同一句两次编码与不同句编码的向量差异",
           "让读者看到同句两次完全相同、换句整条变化，从而理解它适合测链路不适合测语义"),
          ("matrix-grid", "单句与多句在种子算法上的对应矩阵",
           "让读者看到多句先用各句哈希的平均值当种子，从而理解一批句子的向量会一起变")]),
    ]),
]


def totals():
    pages = figs = deep = 0
    for _, items in GROUPS:
        for feat, cap, figlist in items:
            pages += 1
            figs += len(figlist)
            if feat in DEEP:
                deep += 1
    std = pages - deep
    return dict(pages=pages, figs=figs, deep=deep, std=std,
                words=deep * 6800 + std * 4500)


if __name__ == "__main__":
    t = totals()
    print(f"features {t['pages']} -> pages {t['pages']}")
    print(f"figures {t['figs']}, avg {t['figs']/t['pages']:.2f}")
    print(f"deep {t['deep']} / std {t['std']}")
    print(f"words ~ {t['words']:,}")
    print()
    for name, items in GROUPS:
        n = sum(len(f) for _, _, f in items)
        print(f"  {name:<28}{len(items):>3} pages {n:>3} figs")
