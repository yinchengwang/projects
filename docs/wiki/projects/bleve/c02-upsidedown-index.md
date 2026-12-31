---
project: bleve
feature: upsidedown-index
title: 倒排索引行式存储
page_type: feature
schema_version: 2
refs:
  - path: index/upsidedown/upsidedown.go
    symbols: [UpsideDownCouch, NewUpsideDownCouch, batchRows, indexField, UpdateWithAnalysis, mergeOldAndNew]
  - path: index/upsidedown/row.go
    symbols: [UpsideDownCouchRow, ParseFromKeyValue, ByteSeparator, TermFrequencyRow, DictionaryRow, BackIndexRow, StoredRow]
  - path: index/upsidedown/reader.go
    symbols: [UpsideDownCouchTermFieldReader, Next, Advance, Count]
---

<figure class="wiki-viz" data-viz="bleve-c02-upsidedown-index" data-kind="flow-chart" data-title="Bleve 倒排索引行式存储：把倒排摊平成有序 KV 行"></figure>

## 一句话职责
把「一个文档的字段与词项」编码成一串有序 KV 行写进任意 KV 后端，让「查某个词的所有文档」变成一次前缀扫描，并在文档被重写时精确算出该加哪些行、该删哪些行。

场景一：索引一个文档的 words 字段 → 生成若干 TermFrequencyRow。

场景二：更新同一文档 → 先读它的 BackIndexRow 找出旧行，删旧加新。

场景三：查词 foo → 前缀扫描 TermFrequencyRow 得到文档号与词频。

这一页讲三件事：行类型与键编码（机制）、扫描与更新（实现）、以及后端解耦（边界）。

## 先讲个场景
### 为什么是行而不是段

upside_down（第一代）把倒排索引摊平成有序键值 —— 一条词项对应一行；查词就是前缀扫描。这是「把倒排编码成 KV」的最朴素形态：没有段、没有合并，全靠 KV 后端的排序与扫描。作为对照，scorch 是第二代（不可变段）。

### 行类型由键首字节区分

ParseFromKeyValue 看键的第一个字节决定行类型：TermFrequencyRow（词频行）、DictionaryRow（词典行）、BackIndexRow（文档反查行）、StoredRow（存储字段行）。这就是「一字节分发表」。

### 场景四：更新一个文档

Index(id, newData) → 读 BackIndexRow → 计算出要删的旧行与要加的新行 → 一个 Batch 里先删后加 —— 前端看到的是原子替换。

### 场景五：高亮要用 term vector

IncludeTermVectors=true 时词频行里带位置与偏移 —— 高亮与短语查询读的就是这个。

### 场景六：字段级的文档计数

每字段的 FieldCount 记录该字段有几个文档 —— 查询时用来约束。

### 场景七：存储字段的取值

Store=true 的字段写成 StoredRow；读文档时按文档号取 —— 不需要先扫描词项。

## 数据结构长什么样
Bleve 的第一代索引叫 upside_down（Version 为 7）。核心：把倒排索引摊平成有序键值，用键的字典序表达检索语义。

行类型由键的第一个字节区分，ParseFromKeyValue 是一张一字节分发表；UpsideDownCouchRow 是行接口。

行类型：TermFrequencyRow（词频行：字段 + 词项 + 文档号）、DictionaryRow（词典行：词项 → 文档频度）、BackIndexRow（文档反查行：文档号 → 它拥有的所有行）、StoredRow（存储字段）。键用 ByteSeparator 分隔各段。

upsidedown.go 的结构：UpsideDownCouch、NewUpsideDownCouch、batchRows、indexField、UpdateWithAnalysis、mergeOldAndNew。

### 行类型的键编码

TermFrequencyRow 的键：类型字节 + 字段名 + 词项 + 文档号（分三段，用 ByteSeparator 分隔）。文档号在最后 —— 所以同一个词项的文档连续排在一起（前缀扫描）。

### 词典行 DictionaryRow

记「词项 → 文档频度」；前缀扫描发现词频项的文档数时，先读词典行给出 cost（用于打分与优化）。

### 反查行 BackIndexRow

每个文档一个反查行，记录该文档「拥有」的所有行（哪些词项、字段）。更新/删除文档时先读它，知道该删哪些行 —— 这是文档重写的基础。

### 存储行 StoredRow

保存某个文档的某个字段的原始值（store=true）—— 取出文档时读它，与词项行的数据是分开的。

### TermFrequencyRow 的字段

TermFrequencyRow：field（字段）、term（词项）、docNum（文档号）、freq（词频）、termVector（位置与偏移数组）。terms 为空时只存元数据。

### 行接口 UpsideDownCouchRow

Key() []byte / Value() []byte / KeySize() / ValueSize() —— 所有行类型都实现它，KV 后端只看 Key/Value 的字节。

### 汇总行：字段的文档计数

upsidedown 维护每字段的文档计数（FieldCount）—— 查询时可用这门限约束。

### 字段与词项的边界

字段名与词项用 ByteSeparator 隔开 —— 所以词项里不允许出现分隔符（分析器的 token 里不会有）。

### 行的字节编码

Key 的编码用 varint 压缩数字段（文档号等）—— 所以键的字节长度不固定，但顺序稳定（数字按编码后的大小排）。

### 版本号 7

UpsideDownCouch 的 Version 是 7（行格式版本）；不同版本的行格式不同，打开时校验。

### 倒排到行的映射

一条倒排项（term → doc → freq）映射为一行 TermFrequencyRow；全量倒排就是行的集合。

### 词典行与词频行的关系

词典行存「词项 → 文档数」（精确），词频行存「词项 + 文档 → 词频」。两者通过前缀扫描一起使用 —— 字典先做定量，再读词频。

### 存储行的编码

StoredRow 的 Key 是「类型字节 + 文档号 + 字段」，Value 是字段值的字节数组 —— 与存储字段的字段顺序无关。

### 行键的格式串

upsidedown 的键是「类型 + 字段 + 词项 + 文档号」的拼接；字段与词项间没有多余分隔时也能区分（因为类型字节与长度编码定界）。

## 一次操作里数据怎么变
读者：UpsideDownCouchTermFieldReader 的 Next/Advance/Count 迭代命中 —— Seek 前缀起点、逐行读、解析出文档号与词频。字典行给出词项的文档频度（cost）。

写：一个文档的更新写成一批行 —— 新行要加、旧行要删。旧行通过 BackIndexRow 找出来（每个文档一个反查行）。UpdateWithAnalysis 生成新行，mergeOldAndNew 合并。

写操作以 Batch 形式交给 KV 后端的批量接口 —— 所以 upsidedown 的写 = 读旧反查 + 算差量 + 批量写。

### 一次 UpdateWithAnalysis

分析完后产生新行（词频行 + 词典行 + 反查行 + 存储行）→ 用 BackIndexRow 找旧行 → 把删旧与加新合并成一个 Batch（mergeOldAndNew）→ 交给 KV 后端批量执行。

### 一次前缀扫描的读者

UpsideDownCouchTermFieldReader：Seek 到前缀、Next 逐行推进、解析每行的文档号与词频；Advance 跳到下一个文档号；Count 给出匹配数。

### 一次合并行（indexField）

indexField 把某字段的 token 流转成行：同一个词项合并多个位置，形成词频行。

### 一次删除文档

Delete(id)：读 BackIndexRow → 逐行删 → 删反查行 → 删存储行。都在一个 Batch 里提交，保证原子性。

### 一次 DictionaryRow 的更新

新文档带来词项 → 词典行频度 +1；删除文档 → 频度 -1，词频为 0 时删行。

### 一次 FieldRow 的更新

字段级行（FieldRow）记录字段的统计 —— 写入时更新。

### 一次 Batch 里行的顺序

Batch 先发删除行（key 已存在），再发新增行 —— 同一个 key 先删后加 = 替换。

### 一次读取文档

Document(id) 读 StoredRow（字段值）+ 用 BackIndexRow 拼回文档 —— 文档的重建靠这两类行。

### 一次合并更新的行差量

mergeOldAndNew 比较旧行集与新行集：对每个词项，若旧里有而新里没有 → 删；新里有旧里没有 → 加；都有但词频变了 → 删旧加新。

### 一次 KV 层批量提交

Batch 交给 KV 后端的 ExecuteBatch —— 后端保证原子或顺序执行，具体取决于后端（boltdb 是事务、gtreap 是内存树）。

### 一次「词项位置」的保存

IncludeTermVectors=true 时，词频行里还要存该词项的多个 (位置, 偏移) —— 高亮与短语查询要用。

### 一次「文档删除后的重建」

删除文档后它的反查行也没了 —— 若之后重建同 id 文档，直接按新行写即可（没有旧行可删）。

## 边界与常见误解
KV 后端（boltdb/moss/gtreap）负责真实存储在别处（d01）；upsidedown 只说写哪些行 —— 行编码与 KV 后端互相独立。

upside_down 是旧代行式实现；scorch 的段式实现是第二代（b01/b02/c01）。

汇总行记录字段的文档计数；字典行维护词项频度。

查询结果按文档号字典序返回 —— 因为键的字典序就是这样排的。

- upsidedown 不负责持久化

真实存储是 KV 后端（boltdb/moss/gtreap）。upsidedown 只负责「写哪些行」；KV 选哪个是另一页的事。

- 这是旧代实现

scorch 是第二代（段式），升级后的索引默认 scorch。旧代码路径保留是因为仍然可用。

- 行式存储的代价

更新需要「读旧+写新」，所以 upsidedown 的更新比「只追加」的段式实现贵；但查询只要一次 KV 前缀扫描。

- 行格式的版本号（7）要匹配，否则打不开。
- upsidedown 的倒排是全量的，没有段的概念 —— 与 scorch 的段不可变不同。

- 同一个词项可以有多个词频行（不同文档）；一个文档可有多个词项行。

- 版本兼容：upsidedown 的 Version 7 才能打开 v7 的库。
- 行式存储没有后台合并 —— 删除的垃圾不自动回收（靠 KV 层）。

- 行数估算：词典行给出的文档频度就是 cost 的粗略估计（没有段统计）。

## 机制是什么
Bleve 的第一代索引叫 `upside_down`（源码 `Version` 为 7）。它的全部设计就一句话：**把倒排索引摊平成有序键值，用键的字典序表达检索语义**。行类型由键的第一个字节区分，`ParseFromKeyValue` 就是一张一字节分发表：

| 首字节 | 行类型 | 键布局 | 值的含义 |
|---|---|---|---|
| `v` | `VersionRow` | 单字节 `v` | 索引格式版本（1 字节） |
| `f` | `FieldRow` | `f` + 2 字节字段号（小端） | 字段名 |
| `d` | `DictionaryRow` | `d` + 2 字节字段号 + 词项字节 | 该词项在文档里的出现次数（uvarint） |
| `t` | `TermFrequencyRow` | `t` + 2 字节字段号 + 词项 + `0xff` + 文档 id | 词频 + 归一化因子 + 可选词向量 |
| `b` | `BackIndexRow` | `b` + 文档 id | 该文档写过的全部词项键与存储行键 |
| `s` | `StoredRow` | `s` + 文档 id + `0xff` + 2 字节字段号 + … | 存储字段的类型字节与原值 |
| `i` | `InternalRow` | `i` + 用户键 | 用户通过 `SetInternal` 写的任意字节 |

关键在 `ByteSeparator`（值 `0xff`）。它把「前缀部分」与「标识部分」隔开：`t` 行的键是 `t|field|term|0xff|docID`，因此 `ScanPrefixForFieldTerm` 返回 `t|field|term|0xff`，用前缀迭代器一扫就是这个 term 的所有文档，且天然按文档 id 有序。`0xff` 选得讲究——UTF-8 编码里任何合法字符都不会产生 `0xff` 字节，所以它不会与词项内容冲突。

反向索引（`b` 行）是这个设计的另一半：因为要支持「更新/删除一个文档」，必须知道「这个文档当初写了哪些 `t` 行和 `s` 行」，否则无法精确删除。`b` 行把文档写过的词项键与存储键全部记下来，`AllTermKeys`/`AllStoredKeys` 分别返回两组键。这把「倒排」变成了「正排 + 倒排双向可查」，代价是**每个文档多写一行**、且这一行会随字段数增长。

字段号（2 字节）而不是字段名，是为了压缩键长；`FieldCache` 在内存里维持「字段名 ↔ 字段号」双向映射，启动时用 `PrefixIterator([]byte{'f'})` 全扫一遍 `f` 行重建。

还有两个细节决定这套编码能不能真的跑起来。其一是 `FieldCache`：键里只存 2 字节字段号，字段名与字段号的对应关系在内存里维护，`loadSchema` 在 `Open` 时用 `PrefixIterator([]byte{'f'})` 全扫 `f` 行重建；新字段第一次出现时 `fieldIndexOrNewRow` 分配下一个号并写一条 `f` 行。字段号是 uint16，因此**字段数上限是 65536**——这是一条硬约束，不是性能建议。

其二是版本闸门：`loadSchema` 读完 `v` 行后立刻比 `vr.version != Version`，不等就返回 `IncompatibleVersion`。`Version` 当前是 7，意味着键布局的每次不兼容改动都升一版、老库直接打不开。这与 scorch 的「段格式多版本并存」形成鲜明对比：upside_down 选择「快刀斩乱麻」，scorch 选择「长期兼容」。

## 怎么实现的
写路径 `Update` 把分析与加锁分开：先把 `udc.analyze(doc)` 丢进 `analysisQueue` 并阻塞等结果（注释写明「在拿写锁之前做分析」），然后拿 `writeMutex`、开 KV reader 查该文档的 `b` 行，再调 `UpdateWithAnalysis`。

`UpdateWithAnalysis` 是「算差量 → 合并词典增量 → 一批写」。它先 `mergeOldAndNew(backIndexRow, result.Rows)`：若没有旧 `b` 行，说明是新文档，所有行都算 add；若有，则把 `b` 行里的词项键与存储键分别建成集合，遍历新行时若键已存在就归入 update（并从未处理集合里删掉），不存在归 add；遍历结束后集合里剩下的就是「这次没再出现的老词项/老存储字段」，逐个构造成只带键的 `TermFrequencyRow`/`StoredRow` 放进 delete。**这就是「更新 = 加新行 + 删旧行」，而不是原地改行。**

`batchRows` 处理的难点是 `d` 行（词典行）的计数。词项的出现次数是跨文档累加的，所以它不能简单 set/delete，必须用**增量**：先遍历 add 行，对每个 `TermFrequencyRow` 算出对应的 `d` 键并 `dictionaryDeltas[key] += 1`；再遍历 delete 行做 `-= 1`。然后把 deltas 作为「merge 操作」交给后端，由后端原子地做「旧值 + 增量」。这正是 KV 后端契约里 `NewBatchEx(store.KVBatchOptions{TotalBytes, NumSets, NumDeletes, NumMerges})` 三个动作存在的原因——`Merge` 不是通用能力，是为词典计数专门留的。

`batchRows` 还做了一件工程化的事：它先把所有行的键长与值长累加算出 `totBytes`，一次性 `writer.NewBatchEx` 申请缓冲，然后让每行的 `KeyTo(buf)`/`ValueTo(buf)` **直接写进这块缓冲**，不再为每行分配 []byte。这是 `UpsideDownCouchRow` 接口为什么要求 `KeyTo`/`KeySize`/`ValueTo`/`ValueSize` 四件套而不是简单的 `Key()`/`Value()`：零分配编码。`rowBufferPool`（`sync.Pool`，初始 4 KiB）用于临时拼键。

`indexField` 体现了归一化因子的算法：`fieldNorm = 1 / sqrt(fieldLength)`，`fieldLength` 是字段的 token 总数。这个值存进 `t` 行的值里，之后查询期取出来做 `tf * norm * idf`——所以旧代的 tf-idf 用的是「预存归一化因子」而不是像 BM25 那样用「文档长度 / 平均长度」。

读路径 `UpsideDownCouchTermFieldReader` 是「先查词典、再扫前缀」两步：构造函数先用 `dictionaryRowKeyTo` 拼出 `d|field|term` 去 `Get`，取不到说明词项不存在，返回一个 `count=0` 的空 reader（**这解释了为什么 `Count()` 可以零成本回答「有多少文档含此词」**）；取到了就 `dictionaryRowParseV` 解出计数，再用 `t|field|term|0xff` 做 `PrefixIterator`。`Next` 用一个巧妙的标志位处理首次调用：`tfrNext != nil` 才调 `iterator.Next()`，第一次跳过——因为 KV 迭代器刚创建时就已指向第一个元素。`Advance(docID, ...)` 则构造 `t|field|term|0xff|docID` 直接 `Seek`，这是「跳跃到某个文档」的实现，也是 conjunction searcher 能高效推进的基础。

## 关键取舍
**源码事实：** `ByteSeparator` 常量值是 `0xff`，用来分隔键的前缀段与标识段。**源码事实：** `b` 行的键只有 `b` + 文档 id，值里存了该文档写过的全部词项键与存储键，`AllTermKeys`/`AllStoredKeys` 直接从中提取。**源码事实：** 词典行的计数通过 `KVBatchOptions.NumMerges` 与增量 deltas 完成，而不是读-改-写。**源码事实：** `Update` 里注释写明「在拿写锁之前做分析」。**源码事实：** `RowBufferSize` 是 4 KiB，行缓冲用 `sync.Pool` 复用。**源码事实：** `UpsideDownCouch` 持有两个锁：`m sync.RWMutex` 只保护 `docCount`，`writeMutex sync.Mutex` 序列化全部写入。

**架构推论：** 「更新 = 加新行 + 删旧行」让 upsidedown 天然是「无删除标记的原地索引」：每次更新都真正改写 KV，不会积累垃圾。代价是**更新一个文档要写两倍的行**（新行 + 旧行删除），且 `b` 行随字段数线性增长。

**架构推论：** 用 `1/sqrt(fieldLength)` 预存归一化因子，让查询期不需要读文档长度；但这也意味着**不支持 BM25 的「文档长度 / 平均长度」项**，所以 BM25 只能在 scorch 里做——这是一条格式层面的硬约束，不是实现选择。

**架构推论：** `0xff` 分隔符让前缀扫描成立，但也让「词项以 0xff 结尾」这类边界变得不可能表示；因为 UTF-8 不会产生 0xff，这个风险被消掉了。

**架构推论：** 两个锁分工明确（读多写少的 docCount 用读写锁、写入串行化用互斥锁），但 `writeMutex` 覆盖了整条写路径，因此 upsidedown 的写吞吐是单线程的。

**而有一处主核明显更强：更新的原子性与垃圾回收。** 主核 `engine/db/` 的更新在一个事务里完成，旧版本通过 `xmax` 标记、由 `VACUUM` 统一回收，中间状态对外不可见；upsidedown 的「加新行 + 删旧行 + 词典增量」是一批 KV 操作，若后端不提供批事务（如 gtreap），中途失败就会留下**词典计数偏斜**——这是一个没有修复路径的持久性缺陷。

## 源码落点
| 路径 | 符号 | 作用 |
|---|---|---|
| `index/upsidedown/upsidedown.go` | `UpsideDownCouch` | 旧代索引主体：KV 存储、字段缓存、分析队列、双锁 |
| `index/upsidedown/upsidedown.go` | `NewUpsideDownCouch` | 建实例并初始化字段缓存与统计 |
| `index/upsidedown/upsidedown.go` | `UpdateWithAnalysis` | 差量计算 + 一批 KV 写 |
| `index/upsidedown/upsidedown.go` | `mergeOldAndNew` | 按 `b` 行把新行分成 add / update / delete |
| `index/upsidedown/upsidedown.go` | `indexField` | 算 `1/sqrt(fieldLength)` 归一化因子并造词频行 |
| `index/upsidedown/upsidedown.go` | `batchRows` | 预计算字节数、词典增量、零分配编码、一次提交 |
| `index/upsidedown/row.go` | `ByteSeparator` | `0xff` 键段分隔符 |
| `index/upsidedown/row.go` | `UpsideDownCouchRow` | 行契约：KeySize/KeyTo/Key/Value/ValueSize/ValueTo |
| `index/upsidedown/row.go` | `ParseFromKeyValue` | 按首字节分派到七种行类型 |
| `index/upsidedown/row.go` | `DictionaryRow` | 词典行：词项 → 文档频次（uvarint） |
| `index/upsidedown/row.go` | `TermFrequencyRow` | 词频行：字段 + 词项 + 文档 id → 词频/归一化/词向量 |
| `index/upsidedown/row.go` | `BackIndexRow` | 反向索引：文档 id → 写过的词项键与存储键 |
| `index/upsidedown/row.go` | `StoredRow` | 存储行：字段原值 |
| `index/upsidedown/reader.go` | `UpsideDownCouchTermFieldReader` | term 维度的文档迭代器 |
| `index/upsidedown/reader.go` | `Next` | 前缀迭代器推进，首调用不 Next |
| `index/upsidedown/reader.go` | `Advance` | 拼 `t|f|term|0xff|doc` 直接 Seek |
| `index/upsidedown/reader.go` | `Count` | 直接返回词典行里的计数，零扫描 |

## 参考
- [Bleve 源码仓库](https://github.com/blevesearch/bleve)
- [bleve_index_api 存储契约](https://github.com/blevesearch/bleve_index_api)
- [upsidedown_store_api](https://github.com/blevesearch/upsidedown_store_api)
- [bbolt 键值存储](https://github.com/etcd-io/bbolt)

## 与主核 / AI 的关系
主核 `engine/db/` 的 B-tree 索引与 Bleve 的 upsidedown 都在做「把有序键值变成索引」，但前者的键是用户定义的列值、后者是「字段号 + 词项 + 文档 id」的三段拼装。

**其一，键布局就是索引语义。** upsidedown 用「首字节区分类型 + 0xff 分隔前缀」让一次前缀扫描等价于一次倒排链读取。**设计 agent 的缓存键、记忆键时，应让「按某维度扫描」直接等于「该维度的前缀」**，而不是在内存里过滤。

**其二，双向可查是删除的前提。** 没有 `b` 行就无法回答「这个文档当初写了什么」，也就无法更新。**任何可更新的索引都必须同时维护正排**；只建倒排的系统最终只能靠墓碑 + 全量重建。

**其三，增量计数要用 merge 语义。** 词典计数靠 `NumMerges` 而不是读改写，避免了「读-加-写」的丢失更新。**共享计数器一律用增量接口**，别在应用层读出来加一再写回。

**其四，零分配编码值得投入。** `KeyTo(buf)`/`ValueTo(buf)` + 预算字节数 + 一次分配，是写密集型索引的标准手法。**热点路径上每次调用都返回新 []byte 的设计，是性能杀手。**

**其五，批事务能力决定正确性上限。** 同一份 upsidedown 代码在 boltdb（有批事务）与 gtreap（无事务）上跑，前者崩溃后自洽、后者可能词典计数偏斜。**同样的逻辑在更弱的后端上会退化出新的故障模式**，选后端时必须把「它能不能原子地做这批操作」作为硬条件。
