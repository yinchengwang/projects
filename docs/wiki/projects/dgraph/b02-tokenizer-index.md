---
project: dgraph
feature: tokenizer-index
title: Tokenizer 谓词索引与键布局
page_type: feature
schema_version: 1
refs:
  - path: posting/index.go
    symbols: [indexTokens, addIndexMutations]
  - path: tok/tok.go
    symbols: [BuildTokens, GetTokenizer]
  - path: tok/bleve.go
    symbols: [setupBleve, uniqueTerms]
  - path: x/keys.go
    symbols: [DataKey, IndexKey]
---
## 一句话职责

把谓词值按注册的 tokenizer 切成 token、生成索引边，并用统一的二进制键布局把数据、索引、反向与计数分区存进 Badger。

## 机制是什么

Dgraph 的索引不是附在行上的结构，而是另一批 posting list。`posting/index.go` 的 `indexTokens` 先从 schema 取谓词类型，要求类型必须是标量且谓词确实被索引，否则直接报错；再把值按 schema 类型转换成规范表示，对每个配置的 tokenizer 调用 `tok.BuildTokens` 并汇总 token。换言之，索引写入前会做“类型对齐”，避免不同 tokenizer 对同一值产生不同语义的 token。

tokenizer 体系在 `tok` 包里是可注册的。`tok/tok.go` 的 `init` 注册了 `HashTokenizer`、`TermTokenizer`、`FullTextTokenizer`、`NGramTokenizer`、`Sha256Tokenizer` 等，每个 tokenizer 有唯一的标识字节；`BuildTokens` 调用 token 自己的 `Tokens` 方法后用 `encodeToken` 把标识字节编码进 token 前缀，这样同一个索引键空间里可以共存多种 tokenizer 的 token 而不会冲突。`GetTokenizer` 按名字查找，`LoadCustomTokenizer` 允许从 `.so` 插件加载自定义 tokenizer，并要求标识字节 ≥ 0x80，避免和系统内置冲突。`tok/bleve.go` 的 `setupBleve` 用 bleve 定义了 term 与 fulltext 两个分析器：先做 NFKC Unicode 归一化，再小写化；`uniqueTerms` 去重 token stream。

`addIndexMutations` 负责把 token 变成索引边：对普通值，它按谓词 tokenizer 生成 token，再用 `x.IndexKey(attr, term)` 定位索引 posting list；对向量索引（factorySpecs 非空）则读取当前值，删除时把 UID 记入死节点列表，避免 HNSW 中留下无法清理的节点。索引边最终也是 `pb.DirectedEdge`，走与普通边相同的 mutation 通道，因此索引维护天然继承事务与 Raft 语义。

键布局由 `x/keys.go` 统一定义：`DataKey(attr, uid)` = 前缀字节 + 属性长度 + 属性名 + 类型字节 ByteData + 8 字节 UID；`IndexKey(attr, term)` 把类型字节设为 ByteIndex 并拼接 term；`ReverseKey` 用 ByteReverse；`CountKey` 用 ByteCount/ByteCountRev。分片列表还可在尾部追加起始 UID。这套布局让不同访问模式落在不同的键前缀上，便于 Badger 的范围扫描与前缀删除。

## 怎么实现的

`indexTokens` 里的转换链是：先 `schema.State().TypeOf(attr)` 取类型，`schema.State().IsIndexed` 校验索引开关，`types.Convert` 把值转成 schema 声明的类型，然后对每个 tokenizer 调 `tok.BuildTokens(sv.Value, tok.GetTokenizerForLang(it, lang))`。语言参数会进一步影响 tokenizer 选择，例如全文索引会按语言走 stopwords 与词干分析。`BuildTokens` 调用 `t.Tokens(val)` 得到 token 列表，再用 `encodeToken` 把 tokenizer 标识字节前置，确保查询侧用同样的 tokenizer 能算出同样的键。

`setupBleve` 定义的两套分析器有细微差别：term 分析器只做 unicode 分词、小写与 NFKC 归一化；fulltext 分析器在此基础上依赖 bleve 的语言分析能力做停用词与词干处理。注释明确 NFKC 依据 Unicode TR15，说明归一化是被当作契约而非随意选择的。

`addIndexMutations` 对向量索引的处理尤其值得注意：删除浮点向量时，它读取 `VecDead` 属性对应的 posting list，把被删 UID 追加进死节点 JSON 写回。注释坦言理想做法是调用 `factory.Remove`，但当时的向量索引实现不支持删除，所以先用死节点标记兜底。这是源码里少见的“明确记录技术债”的位置。

`x.IndexKey` 的构造用 `generateKey(DefaultPrefix, attr, extra)` 统一生成前缀与属性长度，再写入 ByteIndex 与 term；`IndexKeyAfterAllTerms` 用 0xFF 哨兵构造一个字典序大于所有真实 term 的键，用于范围扫描终止。这种“把边界编码进键”的做法让索引扫描不需要额外元数据。

## 关键取舍

**源码事实：**

- `indexTokens` 强制索引谓词必须是标量且已开启索引，并在生成 token 前做 schema 类型转换。
- `BuildTokens` 把 tokenizer 标识字节编码进每个 token，支持多 tokenizer 共存；自定义 tokenizer ID ≥ 0x80。
- `setupBleve` 固定采用 NFKC 归一化 + 小写化，term 与 fulltext 分析器共用归一化链。
- `addIndexMutations` 对向量删除用 `VecDead` 死节点列表兜底，注释承认缺少 `factory.Remove`。
- `x.IndexKey`/`DataKey` 用首字节区分数据、索引、反向、计数键空间。

**架构推论：**

- 索引即 posting list，使索引维护复用事务/Raft/可见性机制，不必另写一套持久化路径。
- token 前缀编码让多 tokenizer 共享键空间而互不误读。
- 键前缀分区降低范围扫描成本，但也要求所有访问点都经过同一套构造函数。

**而有一处主核明显更强：** `engine/db/` 的索引抽象集中在 `src/index/index_key.c` 与 `src/index/btree.c`：键编码与索引操作分离，B-tree 的插入/搜索/游标各有独立文件；Dgraph 把 token 生成（`tok/`）、索引边维护（`posting/index.go`）、键编码（`x/keys.go`）分散在三个包，改一种索引语义要跨包追踪。主核的“键编码单点、索引算法单点”分层更适合让 agent 安全地做局部修改。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `posting/index.go` | `indexTokens` | 按 schema 类型生成 token |
| `posting/index.go` | `addIndexMutations` | 生成索引边与向量死节点兜底 |
| `tok/tok.go` | `BuildTokens` | tokenizer 调用与标识编码 |
| `tok/tok.go` | `GetTokenizer` | 按名字查找 tokenizer |
| `tok/bleve.go` | `setupBleve` | 定义 term/fulltext 分析器 |
| `x/keys.go` | `DataKey`/`IndexKey` | 数据/索引键前缀布局 |

## 参考

- [Dgraph 官方文档：索引与 tokenizer](https://dgraph.io/docs/dql/schema/index/)
- [Dgraph 源码：tokenizer 注册](https://github.com/dgraph-io/dgraph/blob/master/tok/tok.go)
- [Bleve 文档：分析器与 tokenizer](https://blevesearch.com/docs/Analysis/)

## 与主核 / AI 的关系

`engine/db/` 把键编码放在 `src/index/index_key.c`，B-tree 操作放在 `src/index/btree*.c`；Dgraph 的 token 生成、索引边维护与键编码分处三个包。主核的单一职责边界更利于局部改动。

给 agent 的启示：

1. 索引即 posting list：让索引复用事务/持久化路径，比另建一套存储更省事。
2. token 要带类型标识前缀，避免多种索引语义在同一键空间互相污染。
3. 键构造函数必须是唯一入口，范围扫描的边界也要编码成键而不是散落的比较逻辑。
4. 技术债要像 `VecDead` 那样在源码注释里写明“为什么兜底、理想做法是什么”。
5. 对照主核：键编码与索引算法分文件，方便 agent 只改其中一层而不触碰另一层。
