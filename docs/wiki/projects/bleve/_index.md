---
project: bleve
page_type: overview
display_name: Bleve
repo: https://github.com/blevesearch/bleve
license: Apache-2.0
language: Go
stars: 11262
stars_as_of: 2026-11-29
refs:
  - path: ./index.go
    symbols: [Index]
  - path: index/scorch/scorch.go
    symbols: [Scorch]
  - path: index/scorch/mergeplan/merge_plan.go
    symbols: [MergePlanOptions]
  - path: index/upsidedown/row.go
    symbols: [TermFrequencyRow]
  - path: search/scorer/scorer_term.go
    symbols: [TermQueryScorer]
  - path: analysis/type.go
    symbols: [Analyzer]
---
## 一句话职责

用纯 Go 实现的全文检索索引库：把 Lucene 的全套概念（倒排索引、不可变段、段合并、BM25 与 tf-idf、分析链）搬进一个可 `import` 的包，并把「怎么存」「怎么查」「怎么打分」三件事分别做成可替换的插件面。

## 机制是什么

Bleve 不是服务，是库——没有进程、没有网络协议、没有集群。它的定位可以从 `go.mod` 直接读出来：模块名 `github.com/blevesearch/bleve/v2`，Go 1.25，依赖里除 `bbolt`、`cobra`、`protobuf` 之外全是自家拆出来的子模块（`bleve_index_api`、`scorch_segment_api`、`upsidedown_store_api`、`zapx/v11` 到 `zapx/v17`、`vellum`、`segment`、`snowball` 等）。「把每个可替换面单独发一个模块」是 Bleve 最重要的架构选择。

因此它的机制地图呈现为三层同心圆。

**外圈是接口层。** `Index` 是唯一主契约，六个扩展接口（`IndexCopyable`、`SynonymIndex`、`TrainableIndex`、`InsightsIndex`、`IndexWithCallbacks`、`IndexFileCopyable`）用类型断言探测。`indexImpl` 是门面，自己不存任何索引结构，全部转发给底层。

**中圈是两代索引实现。** 第一代 `upside_down` 把倒排摊平成有序 KV 行，键的第一个字节区分七种行类型，`0xff` 做前缀分隔符，写穿到 boltdb/moss/gtreap 三种后端之一。第二代 `scorch` 用不可变段 + 可替换根快照：一次批写变成一个 `.zap` 段文件，删除只改 roaring 位图，`root.bolt` 保存快照谱系，三个后台协程（introducer、persister、merger）用纪元通道串起来。

**内圈是执行层。** `Query` 编译成 `Searcher` 树，所有节点都以「文档号递增」推进、靠 `Advance` 对齐，叶子是 `TermSearcher` 包一个 `TermFieldReader` 加一个 `TermQueryScorer`。打分器里 tf-idf 与 BM25 两条公式并存，靠 `avgDocLength > 0` 分流。排序键编码成字符串逐字节比较，前 N 条用堆维护，翻页用 `search_after` 游标。

三圈的黏合剂是映射与分析链：映射把任意 Go 值遍历成字段列表并为每字段指定分析器名，分析器从注册表按名取出、跑「字符过滤 → 分词 → token 过滤」三段流水线。

**盘点范围**：`.cache/repos/bleve` 共 804 个文件，其中 Go 源码 693 个、159196 行（含测试）。按目录分布：`analysis/` 280 文件 37021 行、`search/` 158 文件 40143 行、`index/` 102 文件 31030 行、仓根 35 文件 29112 行、`cmd/` 23 文件 1565 行、`document/` 19 文件 2555 行、`mapping/` 13 文件 5324 行、其余（`geo/`、`geov2/`、`registry/`、`fusion/`、`numeric/`、`util/`、`test/`、`config/`、`size/`）63 文件 12466 行。测试文件占绝大多数——`index/scorch/scorch_test.go` 单文件 9.5 万字节、`search/search_test.go` 14.4 万字节——它们不建页，但反过来是机制存在性的证据。

## 怎么实现的

本文库按 5 个机制领域组织，共 10 篇机制页；顺序恰好是数据从写入到被检索的完整路径。每篇的具体边界、实现路径与取舍以该页正文为准，本页只做导航。

**A-索引接口与文档模型**是入口。`Index` 接口与 `indexImpl` 把「新建/打开」装配成「元数据文件 + KV 子目录 + 底层索引」三层；映射遍历把 Go 值变成字段列表，并把「存/索引/词向量/列存」折成位集。

**B-Scorch 段引擎**是写入与合并的核心。段引入靠单 goroutine 换根快照，读侧拿引用计数快照实现读写分离；合并计划器是纯函数，三因子打分 + 分层预算。

**C-持久化与倒排行存储**是两条落盘路线。scorch 把段写文件、把谱系写 bolt、按时间采样保留回滚点；upside_down 以「加新行 + 删旧行 + 词典增量」实现原地更新。

**D-KV 后端与分析链**是可替换面的两端。同一 KV 契约在 boltdb/moss/gtreap 上有三种语义强度；分析链则是极简三段骨架加一堆插件。

**E-查询、打分与排序**是读路径。查询编译成 Searcher 树、文档号驱动对齐；打分器双公式、排序键字符串化、收集器堆 + 游标分页。

### A-索引接口与文档模型（2 篇）

| 页文件 | 标题 |
|---|---|
| [`a01-index-interface.md`](a01-index-interface.md) | 索引接口与实现装配 |
| [`a02-document-mapping.md`](a02-document-mapping.md) | 文档字段与映射遍历 |

### B-Scorch 段引擎（2 篇）

| 页文件 | 标题 |
|---|---|
| [`b01-scorch-segment.md`](b01-scorch-segment.md) | Scorch 段与快照引入 |
| [`b02-scorch-merge.md`](b02-scorch-merge.md) | 段合并计划与执行 |

### C-持久化与倒排行存储（2 篇）

| 页文件 | 标题 |
|---|---|
| [`c01-scorch-persist.md`](c01-scorch-persist.md) | 快照持久化与回滚点 |
| [`c02-upsidedown-index.md`](c02-upsidedown-index.md) | 倒排索引行式存储 |

### D-KV 后端与分析链（2 篇）

| 页文件 | 标题 |
|---|---|
| [`d01-kvstore.md`](d01-kvstore.md) | KV 后端与批写语义 |
| [`d02-analysis-chain.md`](d02-analysis-chain.md) | 分析器与分词链 |

### E-查询、打分与排序（2 篇）

| 页文件 | 标题 |
|---|---|
| [`e01-query-searcher.md`](e01-query-searcher.md) | 查询类型与 Searcher 执行 |
| [`e02-scoring-ranking.md`](e02-scoring-ranking.md) | 打分、排序与分页 |

- **v2 新增**：[`f01-mapping-field-types.md`](f01-mapping-field-types.md) —— Mapping 字段类型与文档解析：三层映射、反射遍历、Options 位集与静默跳过边界

- **v2 新增**：[`f02-dyn-fields-default.md`](f02-dyn-fields-default.md) —— 动态字段与默认字段：Dynamic 路径回退、三级分析器继承与 DefaultField 的查询落地

- **v2 新增**：[`f03-doc-id-stored.md`](f03-doc-id-stored.md) —— 文档 ID 与 Store 字段：id 身份、两路写入与回传字段投影

- **v2 新增**：[`f04-multivalue-nested.md`](f04-multivalue-nested.md) —— 多值字段与嵌套文档：数组展开共享 DocId、Nested 父子归并、类型拒绝分层
- **v2 新增**：[`f05-analysis-pipeline.md`](f05-analysis-pipeline.md) —— Analysis 四段流水线：CharFilter/Tokenizer/TokenFilter 串接，Token 偏移与位置供短语查询和高亮共用
- **v2 新增**：[`f06-builtin-analyzers-language.md`](f06-builtin-analyzers-language.md) —— 内置分析器与语言包：注册表式过滤器组合、各语言能力矩阵与构造失败路径
- **v2 新增**：[`f07-cjk-tokenization.md`](f07-cjk-tokenization.md) —— 中文与 CJK 分词：单字切分 + bigram 环形滑窗、偏移还原与 output_unigram 体积/召回取舍
- **v2 新增**：[`f08-stop-stem-synonym.md`](f08-stop-stem-synonym.md) —— 停用词、词干与同义词：en 过滤链顺序、porter/plural 两条归约路径与查询期同义词扩展
- **v2 新增**：[`f09-upsidedown-row-codec.md`](f09-upsidedown-row-codec.md) —— Upsidedown 行式倒排编码：七种行布局、(term,doc) 键空间、backindex 对账与字典 merge 计数
- **v2 新增**：[`f10-kvstore-pluggable-backends.md`](f10-kvstore-pluggable-backends.md) —— KV Store 可插拔后端：注册表装配、boltdb/leveldb/moss/gtreap 四种语义与批量提交

- **v2 新增**：[`f11-scorch-introduce-epoch.md`](f11-scorch-introduce-epoch.md) —— Scorch 段引入与 epoch：不可变段、单引入器串行换根，读者靠引用计数快照无锁读

- **v2 新增**：[`f12-zap-dict-postings-persist.md`](f12-zap-dict-postings-persist.md) —— zap 段文件落盘与加载：SegmentPlugin 插件边界、root.bolt 快照谱系与按版本校验

- **v2 新增**：[`f13-persistence-rollback.md`](f13-persistence-rollback.md) —— 持久化与回滚：bolt 谱系作提交点、从新往旧恢复、删桶而非删段的离线回滚

- **v2 新增**：[`f14-mergeplan-tiered-selection.md`](f14-mergeplan-tiered-selection.md) —— 合并计划的分层挑选：按对数预算与打分函数挑出该合并的段批次

- **v2 新增**：[`f15-segment-merge-doc-renumber.md`](f15-segment-merge-doc-renumber.md) —— 段合并与文档重编号：重写存活段、回传 DocId 映射、一次性换根
- **v2 新增**：[`f16-facet-builder-total-missing-other.md`](f16-facet-builder-total-missing-other.md) —— 分面三本账：Total 是访问数、Missing 是没通过值、Other 由截断与未入桶的差值给出
- **v2 新增**：[`f17-geo-haversine-sloppy-tables.md`](f17-geo-haversine-sloppy-tables.md) —— 地理距离近似：补角余弦版半正矢、按平均纬度查地球直径、非法纬度静默降级为零
- **v2 新增**：[`f18-fusion-rrf-rsf-window.md`](f18-fusion-rrf-rsf-window.md) —— 分数融合：RRF 名次倒数、RSF 窗口内归一与分母为零兜底、两个比较器的决胜层次
- **v2 新增**：[`f19-nil-receiver-boost-default-and-bits-sort-key.md`](f19-nil-receiver-boost-default-and-bits-sort-key.md) —— 空接收者上的 boost 默认值、JSON 省略与 GoString，以及浮点位模式翻低 63 位成可排序整数
- **v2 新增**：[`f20-build-tag-hooks-and-json-seam.md`](f20-build-tag-hooks-and-json-seam.md) —— 构建标签的两份同名实现（含空函数）与可替换的 JSON 编解码接缝
- **v2 新增**：[`f21-bitset-bucket-and-invert-tail.md`](f21-bitset-bucket-and-invert-tail.md) —— 移位定位、取反后的尾巴清理、排除名单只挡写入、init 里量类型大小
- **v2 新增**：[`f22-interleave-morton-bits-and-float-transposition.md`](f22-interleave-morton-bits-and-float-transposition.md) —— 五步散位与交错、Deinterleave 的反序、Float64ToInt64 保序变换、可替换 JSON 函数
- **v2 新增**：[`f23-index-alias-modes-and-error-enum.md`](f23-index-alias-modes-and-error-enum.md) —— 别名的两种形态与三个原子方法、Error 整数枚举与缺一条目的消息表、IndexStats 登记表与 vectors 构建标签
- **v2 新增**：[`f24-token-frequency-and-index-stats.md`](f24-token-frequency-and-index-stats.md) —— 词频表的两把开关（词向量与频次规范）、跳过频次不等于不建条目；IndexStats 的读写锁、两个原子计数与整表 JSON 输出
- **v2 新增**：[`f25-datetime-optional-and-flexible.md`](f25-datetime-optional-and-flexible.md) —— dateTimeOptional 把六个格式交给 flexible；ParseDateTime 逐条 time.Parse、成功返回命中格式、都失败给 ErrInvalidDateTime；flexible 构造校验 layouts
- **v2 新增**：[`f26-character-tokenizers-letter-whitespace-web.md`](f26-character-tokenizers-letter-whitespace-web.md) —— 三个分词器构造器（letter/whitespace 给 CharacterTokenizer 换判定函数、web 拼四条正则+unicode 兜底）与 Tokenize 的逐 rune 循环
- **v2 新增**：[`f38-regexp-char-filter.md`](f38-regexp-char-filter.md) —— regexp 字符过滤器：两字段（编译好的正则 + 替换字节）、Filter 一句 ReplaceAll、构造器读 regexp/replace、init 注册
- **v2 新增**：[`f39-unique-term-filter.md`](f39-unique-term-filter.md) —— UniqueTermFilter 去重：一遍扫描、map 记见过、只留首次出现、就地压紧返回 input[:j]
- **v2 新增**：[`f40-reverse-filter-rune-order.md`](f40-reverse-filter-rune-order.md) —— reverse token filter：按字素（rune + Mn/Me/Mc 组合记号）整块倒序，不按字节倒
- **v2 新增**：[`f41-token-filters-length-truncate-keyword-apostrophe.md`](f41-token-filters-length-truncate-keyword-apostrophe.md) —— 四个小 token 过滤器：length 按 rune 数筛、truncate_token 删尾留头、keyword_marker 打标、apostrophe 截撇号
- **v2 新增**：[`f42-hierarchy-prefix-filter.md`](f42-hierarchy-prefix-filter.md) —— hierarchy token filter：按分隔符逐级拼出前缀词，soFar 跨 token 累积、到 maxLevels 提前 return
- **v2 新增**：[`f43-html-char-filter.md`](f43-html-char-filter.md) —— Bleve 的 char/html 过滤器：正则匹配标签、换成等长空格

## 关键取舍

**源码事实：** 主接口 `Index` 只声明读写与生命周期方法，能力扩展全部走独立的单方法接口，由调用点用类型断言探测。**源码事实：** 两代索引共存，`index_meta.json` 的 `index_type` 决定开哪个；元数据里 `IndexType` 为空的老索引会静默回退成 `upside_down`。**源码事实：** scorch 的段文件名是 `%012x.zap` 格式的纪元号，删除从不改段文件、只改 roaring 位图。**源码事实：** BM25 与 tf-idf 的切换判据是 `avgDocLength > 0` 这个数值阈值，而 `BM25_k1`/`BM25_b` 是包级可变变量（1.2 / 0.75），全进程共享。**源码事实：** 最弱的 KV 后端（gtreap）没有持久化、没有批事务，而索引层把「批是否原子」的责任完全交给后端。

**架构推论：** 这个项目最值得学的是「把每个可替换面拆成一个独立 Go 模块」的彻底程度：`bleve_index_api` 定索引契约、`scorch_segment_api` 定段契约、`upsidedown_store_api` 定 KV 契约、`zapx/v11` 到 `zapx/v17` 是七个版本的段格式实现。结果是主仓里几乎没有格式细节，而这些子模块可以被别的项目单独引用。

**架构推论：** 「插件注册表 + init 副作用」是这套设计的代价：所有分析器、分词过滤器、KV 后端、段插件都在 `init()` 里注册，忘记 import 就在运行时报「unknown xxx」，编译器帮不上忙。

**架构推论：** 两代索引并存不是历史包袱，而是有意的迁移路径：老库能原地打开、新写入走新实现、合并时才统一重写。这套「格式版本并存 + 惰性迁移」比一次性大版本升级安全得多。

**架构推论：** 这套设计的第三层取舍是「谁来承担格式兼容」。upside_down 用单版本号硬性拒绝老库（`Version` 为 7，不等即 `IncompatibleVersion`），scorch 用「段类型 + 段版本」两级注册表让 v11 到 v17 并存；两条路对应两种运维现实：索引可重建时硬拒绝最省事，索引不可重建（或重建代价极高）时必须并存。

**而有一处主核明显更强：日志与事务的统一入口。** 主核 `engine/db/` 有一条横切的 WAL——任何页修改前先追加日志，恢复时按 LSN 重放，事务提交点由日志定义；Bleve 把持久化拆给两代实现各自处理（scorch 靠快照谱系、upside_down 靠后端批），没有统一的提交点，因此无法给出跨索引的一致恢复语义。

## 源码落点

| 路径 | 符号 | 对应职责 |
|---|---|---|
| `index.go` | `Index` | 唯一主契约：写入、读取、检索、字典、内部键值、生命周期 |
| `index_impl.go` | `indexImpl` | 八字段门面，新建/打开装配链的落点 |
| `index_meta.go` | `indexMeta` | 索引目录的元数据：storage / index_type / config |
| `mapping/index.go` | `IndexMappingImpl` | 映射总配置与 `MapDocument` 遍历入口 |
| `mapping/field.go` | `FieldMapping.Options` | 六个布尔折成 `FieldIndexingOptions` 位集 |
| `document/document.go` | `Document` | 索引器输入：字段、复合字段、嵌套子文档 |
| `index/scorch/scorch.go` | `Scorch` | 段引擎主体：根快照、纪元、四个通道 |
| `index/scorch/introducer.go` | `introduceSegment` | 构建新快照、原子换根 |
| `index/scorch/mergeplan/merge_plan.go` | `MergePlanOptions` | 合并策略旋钮：分层、增长倍率、每任务段数 |
| `index/scorch/persister.go` | `prepareBoltSnapshot` | 把快照谱系写进 root.bolt |
| `index/scorch/rollback.go` | `RollbackPoints` | 列举可回滚的历史快照 |
| `index/upsidedown/row.go` | `TermFrequencyRow` | 词频行：`t|field|term|0xff|doc` |
| `index/upsidedown/upsidedown.go` | `batchRows` | 词典增量 + 零分配编码 + 一次提交 |
| `index/upsidedown/store/boltdb/store.go` | `Store` | 唯一开箱即用的持久化 KV 后端 |
| `analysis/type.go` | `Analyzer` | 分析链对外入口 |
| `analysis/token/lowercase/lowercase.go` | `toLowerDeferredCopy` | 就地小写快路径，变宽时回退 |
| `search/query/query.go` | `ParseQuery` | 键名嗅探式查询反序列化 |
| `search/searcher/search_conjunction.go` | `ConjunctionSearcher` | 文档号对齐（leapfrog）求交 |
| `search/scorer/scorer_term.go` | `TermQueryScorer` | tf-idf 与 BM25 双公式打分器 |
| `search/collector/topn.go` | `TopNCollector` | 前 N 收集、提前停、游标过滤 |
| `search.go` | `SearchRequest` | 请求体与分页/排序/融合的组合约束 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)
- [Bleve 官方文档](https://blevesearch.com/docs/)
- [bleve_index_api 索引契约](https://github.com/blevesearch/bleve_index_api)
- [upsidedown_store_api 键值契约](https://github.com/blevesearch/upsidedown_store_api)
- [zapx 段格式实现](https://github.com/blevesearch/zapx)
- [bbolt 嵌入式键值库](https://github.com/etcd-io/bbolt)

## 与主核 / AI 的关系

Bleve 与主核（多模态数据库内核 `engine/db/`）是同一问题的两种解法：主核是「一个数据库」，Bleve 是「一个可嵌入的索引库」。把两者逐机制对照，能看清「库」与「数据库」的分界线在哪里。

**其一，事务边界。** 主核的 WAL 是横切的，写入的提交点由日志定义，崩溃后按 LSN 重放；Bleve 把持久化下放给两代索引与三种 KV 后端，`scorch` 的恢复是「从新往旧试快照，第一个成功即用」，**已确认的写入可能丢失**。对 agent 的启示：**记忆写入若要求不丢，必须自己拥有日志，而不是依赖底层存储的「尽力而为」快照**。

**其二，模式与类型。** 主核的 schema 在 catalog 里强类型，tuple 编码按 schema 固定；Bleve 的映射是动态的、类型靠推断、字段可带自己的分析器。对 agent 的启示：**工具输出入库时，留一列显式的「动态区」（JSON/全文）比全量推断更可控**。

**其三，索引与存储的解耦程度。** 主核自持 pager/heap/WAL，索引与存储同层；Bleve 把 KV 后端、段格式、索引类型三层全部外置成注册表插件。对 agent 的启示：**凡是「可能换实现」的面，都值得抽成窄接口 + 注册表；但必须同时提供「列出已注册项」的诊断入口**，否则忘记注册就是运行时故障。

**其四，可观测性。** Bleve 的 `StatsMap` 暴露了相当细的计数器（分析时间、合并耗时、落盘纪元、按查询类型分桶的 IO 成本、term searcher 起止数），但这些都是**事后指标**；主核的 `EXPLAIN` 是**事前+事中的执行路径可见性**。对 agent 的启示：**指标能回答「花了多少」，只有计划视图才能回答「为什么这么走」**——两者都要有。

**其五，随数据变的进 schema，随部署变的进配置，协议带版本号。** Bleve 把 BM25 的两个参数做成包级变量、同进程所有索引共享，却把分析器名写进映射随索引持久化；同时 `zapx` 从 v11 到 v17 七个段格式并存，老段用老插件读、新段用新插件写。对 agent 的启示是三类东西必须分清：**随数据而变的（分析器名、字段映射）进 schema 并随索引持久化；随部署而变的（k1、b、超时、限额）进配置并能按索引覆盖；协议与提示模板带显式版本号并允许并存**，「全局升版」在大规模部署里几乎不可行。
