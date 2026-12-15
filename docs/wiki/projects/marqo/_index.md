---
project: marqo
page_type: overview
display_name: Marqo
repo: https://github.com/marqo-ai/marqo
license: Apache-2.0
language: Python
stars: 5025
stars_as_of: 2026-11-29
refs:
  - path: src/marqo/neural_search/neural_search.py
    symbols: [create_vector_index, add_documents, search]
  - path: src/marqo/s2_inference/model_registry.py
    symbols: [load_model_properties]
  - path: src/marqo/neural_search/index_meta_cache.py
    symbols: [index_info_cache, refresh_index]
---
## 一句话职责

向量检索引擎的 Python 客户端：把文本/图像切块、用 CLIP/BERT 向量化、写入 OpenSearch k-NN 索引，并以 NEURAL/LEXICAL 两条分支完成检索。

## 机制是什么

**这份快照是客户端库而非服务端内核。** README 的定位是「A deep-learning powered, open-source search engine」，但 `.cache/repos/marqo` 里只有 `src/marqo/`（38 个 py 文件、约 7.6k 行）、`tests/`（33 个 py 文件）、无 `.rs` 文件——**真正的向量索引与检索在 OpenSearch 里**（`knn`、`nmslib`、`hnsw`），推理在模型后端里（`clip` / `sbert` / `sbert_onnx` / `hf`）。本 wiki 描述的是这条**客户端调用链**，不虚构服务端不存在的机制。

三个独有机制面：

- **文档/查询双路径的 chunk 级向量化**：`add_documents()` 把每个字段切成 `content_chunks` 与 `text_chunks`，逐块 `vectorise()` 后写进 `__chunks` nested 字段；`_vector_text_search()` 对每个 `__vector_{field}` 发一条 nested knn 查询再按最高块分归并文档。
- **客户端 IndexInfo 缓存**：`index_meta_cache` 把 `{index_name: IndexInfo}` 放在 Python 进程里，模块 docstring 自称「band-aid solution」；`Client.__init__` 预热，`search()` 每次起后台线程刷新。
- **模型注册表 + 多后端加载器**：`load_model_properties()` 把 CLIP / SBERT / ONNX / HF / random 的属性与 loader 汇成一张表，`vectorise()` 以 `(model_name, device)` 为键缓存已加载模型。

**必须说明的边界**：本快照只有 `SearchMethod.NEURAL` 与 `SearchMethod.LEXICAL` 两个分支，`query.py` 只有一行 docstring，`filter_boxes()` 是图像框过滤不是查询过滤，`score modifier` 与 Rust 侧向量索引都**不存在**——不编造。

## 怎么实现的

本文按 5 个机制域、共 10 篇机制页组织：**A 客户端与配置、B 索引与元数据、C 文档写入、D 检索路径、E 模型与并行**，每组 2 篇。

**A 组讲「入口与传输」。** 客户端入口篇讲 `Client.__init__` 的五步顺序（NLTK 准备 → 凭据 URL → Config → HttpRequests → 缓存预热 → 关闭 auto_create_index），`Index` 门面的三条写入分支与「本地引用 vs 发 HTTP 验证」的差别，以及 `index.py` 末尾大段注释掉的方法证明 filter/score modifier 尚未实现。HTTP 篇讲 `HttpRequests` 的白名单、GET+body 的 msearch 用法、TLS 启发式判定与 `MarqoApiError` 从 `root_cause[0].type` 提取错误类型。

**B 组讲「索引与缓存」。** 索引创建篇讲 `create_vector_index()` 的 `knn` 映射、`__chunks` nested 字段、`_meta.neural_settings` 与 `_autofill_neural_settings()` 的图片开关→CLIP 推导。缓存篇讲 `IndexInfo` NamedTuple、`get_vector_properties()` / `get_text_properties()` 的排除法、新字段追加 `knn_vector` 映射并重建缓存对象。

**C 组讲「数据进入」。** 文档写入篇讲 add 的五步流程、`__vector_` 字段命名、长度一致性检查、`translate_add_doc_response()` 格式翻译与 `_clean_doc()` 读路径清理，并引用作者自承的三条 FIXME。前处理篇讲 `split_text()` 的四种切法与 overlap 窗口、`chunk_image()` 的 no-op/simple/fastercnn 三路径、原图框前置与 `rescale_box()` 坐标还原。

**D 组讲「检索」。** 分发篇讲 `search()` 的参数校验、后台缓存刷新线程、两分支分发与 docstring 里缓存不一致的行为说明。向量检索篇讲 nested knn 查询体、`score_mode=max`、`k=500`、文档分=最高块分、`hide_vectors` 与两套输出格式；并指出查询只取首块与写入切多块的不对称。

**E 组讲「推理与并行」。** 注册表篇讲六组模型属性、`_get_model_load_mappings()` 的六种 loader、`(model_name, device)` 缓存键与 `_convert_vectorized_output()` 类型归一。并行篇讲 `SBERT_ONNX` 的导出/会话/mean pooling、CUDA 不可用时回退 CPU、`mp.Pool` 分片与 `IndexChunk` 的进程内再分批。

**盘点范围**：83 个文件；`src/marqo/` 38 个 py / 约 7.6k 行（`neural_search/` 12、`s2_inference/` 10、`processing/` 4、顶层 12），`tests/` 33 个 py。源码锚点 `marqo@967d8fa`（codeload tarball）。

- **v2 新增**：[`f01-client-punkt.md`](f01-client-punkt.md) —— Client 入口与启动自举：索引门面、构造期 punkt 检查和非 s2search 集群关自动建索引
- **v2 新增**：[`f02-config.md`](f02-config.md) —— Config 的 URL 归因与设备默认值：两个布尔的 URL 子串推断、cpu 默认设备与警告副作用
- **v2 新增**：[`f03-http-send-request.md`](f03-http-send-request.md) —— HttpRequests 统一四动词与错误翻译：send_request 的 body 三路分支、内容类型策略与三类错误归一
- **v2 新增**：[`f04-error-model.md`](f04-error-model.md) —— 错误分层：五种 MarqoError 的继承关系、MarqoApiError 响应体解析与按类型分派排障
- **v2 新增**：[`f05-create-vector-index.md`](f05-create-vector-index.md) —— create_vector_index：knn 映射、_meta 自描述与建完即写缓存
- **v2 新增**：[`f06-autofill-neural-settings.md`](f06-autofill-neural-settings.md) —— 半填设置的逐层补全：四层判空、CLIP 特例与浅拷贝的副作用
- **v2 新增**：[`f07-index-info-fields.md`](f07-index-info-fields.md) —— IndexInfo 与字段切分：向量列下钻块层、文本字段排除保护名
- **v2 新增**：[`f08-meta-cache-runtime.md`](f08-meta-cache-runtime.md) —— 进程内索引元数据缓存：命中补拉、后台刷新、预热时吞非神经索引异常
- **v2 新增**：[`f09-backend-get-index-info.md`](f09-backend-get-index-info.md) —— backend.get_index_info：三层结构校验、两种缺键拒绝、反解后写回缓存
- **v2 新增**：[`f10-add-customer-field-properties.md`](f10-add-customer-field-properties.md) —— 动态加字段：knn_vector 方法块、双道命名校验、块层合并与缓存覆盖
- **v2 新增**：[`f14-box-postprocess.md`](f14-box-postprocess.md) —— 检测框后处理：filter_boxes 按下标筛框、rescale_box 宽高各乘缩放因子、greedy_select 贪心选帧
- **v2 新增**：[`f15-add-documents-mp.md`](f15-add-documents-mp.md) —— add_documents_mp 多进程写入：进程数按设备分叉、device 列表循环复用、Config 深拷贝与 Pool.map 投递
- **v2 新增**：[`f16-search-entry-dispatch.md`](f16-search-entry-dispatch.md) —— search 入口分发：条数与字段校验、后台刷新线程、NEURAL/LEXICAL 两分支与 500/100 上限错配

- **v2 新增**：[`f17-lexical-search-bool.md`](f17-lexical-search-bool.md) —— 词法检索：bool 查询的 should/must_not 结构与父文档排除

- **v2 新增**：[`f18-vector-text-msearch.md`](f18-vector-text-msearch.md) —— 向量检索：查询切块首段向量化、每字段 nested knn 与 msearch JSONL 排布

- **v2 新增**：[`f19-multi-field-merge-sort.md`](f19-multi-field-merge-sort.md) —— 多字段结果合并：按 _id 归并块、块内按分数降序、文档间按首块分数降序

- **v2 新增**：[`f11-add-documents-main.md`](f11-add-documents-main.md) —— add_documents 主链路：404 兜底建索引、逐字段切块向量化、校验块向量数相等后 bulk 写入

- **v2 新增**：[`f12-split-text-windowed.md`](f12-split-text-windowed.md) —— split_text 文本切块：四种分词方法、windowed 重叠窗口与有损重建

- **v2 新增**：[`f13-chunk-image-grid-detection.md`](f13-chunk-image-grid-detection.md) —— chunk_image 图像切块：no-op/simple 网格/fastercnn 检测框三路分叉与坐标还原

- **v2 新增**：[`f20-highlight-output-formats.md`](f20-highlight-output-formats.md) —— 高亮输出：simple 单键高亮与首块分数、preserving 多高亮与 _clean_doc 三删一补；默认只走 simple

- **v2 新增**：[`f21-searchable-attributes-cache.md`](f21-searchable-attributes-cache.md) —— searchable_attributes 缓存不一致：词法用原集合、向量取交集，后台刷新线程造成暂时行为差异

- **v2 新增**：[`f22-model-properties-registry.md`](f22-model-properties-registry.md) —— MODEL_PROPERTIES 注册表：六组属性 update 合并、短名别名与两次查找分叉

- **v2 新增**：[`f23-vectorise-cache-normalize.md`](f23-vectorise-cache-normalize.md) —— vectorise：模型缓存键 (model_name, device)、加载分叉与输出形状归一

- **v2 新增**：[`f24-encoder-family.md`](f24-encoder-family.md) —— 编码器家族：Model 基类的四个继承者与链外 CLIP、SBERT_ONNX，三套 L2 归一化实现与 CLIP 内容分叉

- **v2 新增**：[`f25-sbert-onnx-export.md`](f25-sbert-onnx-export.md) —— SBERT_ONNX：构造期定 provider、load 三步导出建会话、动态轴与 enable_overwrite 静默跳过

- **v2 新增**：[`f26-random-hash-seed.md`](f26-random-hash-seed.md) —— Random 哈希种子模型：SHA-256 对 10**8 取模播种、单句与多句均值种子、normalize 不生效与形状归一

## 关键取舍

**marqo 最重要的取舍是「客户端包办调用链、存储与执行外包给 OpenSearch 和模型后端」。** 索引映射、查询体、响应翻译都在 Python 侧，换一个宿主搜索服务就要改 `neural_search.py`。

**第二个取舍是「索引元数据自描述」。** `_meta.model` / `_meta.neural_settings` 让写入端与查询端从同一处取参数，代价是这份元数据要复制到客户端缓存。

**第三个取舍是「块级检索、父文档返回」。** 每字段每块一个向量，检索按最高块分归并，`_clean_doc()` 把 chunk 结构藏起来——**检索粒度与展示粒度分离**。

**第四个取舍是「推理能力靠注册表发现，但状态不可查」。** 模型表决定维度与 loader，但已加载模型只有裸 dict + 全清接口。

**与主核（多模态数据库内核）的关系**：两者在「索引自描述」「父行+派生块」「配置默认来源」「保留命名空间」「批量协议」五个问题上同构，但主核在事务原子性、DDL 状态可查、执行路径可解释、错误稳定编码上明显更强——**「写入要原子、状态要可查、路径要可解释」是主核值得坚持的方向**。

**与 AI 工程的关系**：marqo 的十个机制对 agent 系统直接有用。**其一，入口对象显式持有配置**；**其二，破坏性默认值要主动关掉**（auto_create_index）；**其三，缓存要声明一致性语义**；**其四，分块要保留可回溯性**（lossy 重组会破坏引用）；**其五，能力注册表要单一来源**；**其六，设备回退要显式暴露**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/marqo/client.py` | `Client` | 客户端入口与索引门面 |
| `src/marqo/_httprequests.py` | `HttpRequests` | HTTP 统一门面 |
| `src/marqo/neural_search/neural_search.py` | `create_vector_index` | 建 knn 索引 |
| `src/marqo/neural_search/neural_search.py` | `add_documents` | 文档切块与向量化写入 |
| `src/marqo/neural_search/neural_search.py` | `search` / `_vector_text_search` | 检索分发与 nested k-NN |
| `src/marqo/neural_search/index_meta_cache.py` | `index_info_cache` | 客户端元数据缓存 |
| `src/marqo/processing/text.py` | `split_text` | 文本切分 |
| `src/marqo/processing/image.py` | `chunk_image` | 图像 patch |
| `src/marqo/s2_inference/model_registry.py` | `load_model_properties` | 模型注册表 |
| `src/marqo/parallel.py` | `add_documents_mp` | 多进程并行写入 |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)
- [marqo 官方文档](https://docs.marqo.com/)
- [OpenSearch k-NN 插件文档](https://opensearch.org/docs/latest/search-plugins/knn/index/)
- [PostgreSQL 系统目录文档](https://www.postgresql.org/docs/current/catalogs.html)

## 与主核 / AI 的关系

marqo 与主核（多模态数据库内核，PostgreSQL 风格）在五个核心问题上给出同构的答案，但成熟度差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，索引自描述。** `_meta.model` / `_meta.neural_settings` 对应主核 `pg_class` / `pg_index` / `pg_attribute` 的联合目录——**「索引要能解释自己」**。但主核的目录可 `SELECT` 查询，marqo 的元数据只存在于 OpenSearch mapping 和客户端缓存里。

**其二，父行 + 派生块。** `__chunks` nested 字段对应主核 TOAST 外置块——**「一个逻辑行展开成多个物理项，检索后归并」**。`add_documents()` 的三条 FIXME 明确承认这个展开过程没有事务，而 TOAST 写入在主核事务内。

**其三，配置来源。** `_autofill_neural_settings()` 的补全对应主核默认 GUC + `pg_settings.source`——**「用户给的 vs 系统补的」**。但 marqo 没有记录来源，主核能回答每个设置的出处。

**其四，保留命名空间。** `validate_field_name()` 禁止 `__vector_` / `__chunks` 前缀对应主核系统列保护——**「用户对象不能撞系统对象」**。marqo 只挡了两个前缀，主核用完整的系统 catalog 隔离。

**其五，批量协议。** `dicts_to_jsonl()` + `_bulk` 对应主核 `COPY`——**「装载走专用批量路径」**。主核 COPY 在一个命令内原子，marqo 的 bulk 写入失败会留下不可搜索的父文档。

**但有一处成熟度差距值得主核与 agent 特别警惕：「写入要原子、状态要可查、路径要可解释」。** 主核有事务 + WAL、`pg_index.indisvalid` / `pg_stat_activity` / `EXPLAIN ANALYZE` 回答「写成功了吗、现在什么状态、为什么这么走」；marqo 只有 `processingTimeMs` 与日志——**这三问是 agent 自动化检索系统必须能回答的**。

对 AI 工程，marqo 的十个机制直接可用。其一，**入口对象显式持有配置**，别把连接参数散落。其二，**破坏性默认值主动关掉**（auto_create_index）。其三，**缓存声明一致性语义**，后台刷新不 join 要写明。其四，**分块保留原文可回溯性**，lossy 重组会破坏引用。其五，**能力注册表单一来源**，维度/loader 别散在调用处。其六，**设备回退显式暴露**，别只写日志。其七，**检索结果保留命中证据**，不要只留一个高亮。其八，**查询与写入预处理对称**，否则长查询被截断。其九，**错误带稳定机器可读码**，别让 agent 解析自然语言。其十，**并行 worker 进度可查询**，不只是可打印。
