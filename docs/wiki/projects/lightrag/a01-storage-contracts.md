---
project: lightrag
feature: storage-contracts
title: 四类存储契约与命名空间
page_type: feature
schema_version: 2
refs:
  - path: lightrag/base.py
    symbols: [StorageNameSpace, BaseKVStorage, BaseVectorStorage, BaseGraphStorage, DocStatusStorage, filter_keys]
  - path: lightrag/namespace.py
    symbols: [NameSpace, is_namespace, CONFIG_CONTAINER_TAG]
  - path: lightrag/kg/factory.py
    symbols: [get_storage_class]
  - path: lightrag/kg/__init__.py
    symbols: [STORAGE_IMPLEMENTATIONS]
  - path: lightrag/exceptions.py
    symbols: [ReferencesIntactFlushError]
---

# 四类存储契约与命名空间

## 先讲个场景

搬一次家，你有四类东西：书（要按册找）、照片（要按「长得像」找）、家谱（要看谁跟谁是什么关系）、还有一张搬家进度清单（哪箱搬了、哪箱没搬）。

正常情况你会找个搬家公司，签一份合同，让他们保证「要么全搬完、要么全不搬」。这就是事务。

但 lightrag 没有搬家公司。四类东西各自找各自的搬运工，每个搬运工只对自己的那类负责，**互相之间没有任何约定**。于是会出现这种状态：书搬完了、照片搬了一半、家谱还在原地、进度清单上写着「已搬完」。

这一页要讲的，就是**没有搬家公司时，该怎么设计合同**。

答案不是「尽量保证一起搬」（做不到），而是两件事：

1. **让残留在已知位置。** 搬了一半的东西必须停在可预测的地方，这样下次开工时能接着干、或者确认该丢掉什么。所以每个搬运工的合同里都有一组「你要丢弃之前必须回答我」的问题。
2. **让「不知道」和「没有」可区分。** 「这箱书里没有《C 程序设计语言》」和「我还没打开这箱」是两件事。混为一谈会让下游做出错误决定——前者可以放心去买，后者得先等。

lightrag 的四类存储契约（`BaseKVStorage` / `BaseVectorStorage` / `BaseGraphStorage` / `DocStatusStorage`）就是这四份搬运工合同，它们共享一个只含三个字段的基类 `StorageNameSpace`，然后**立刻分家**。

## 一句话职责

四类存储各自定义「初始化、提交、丢弃、清空」的语义，用一个只含 `namespace` / `workspace` / `global_config` 的基类维系最小共性，把「无跨存储事务」这个前提转换成一组可回答的契约问题。

## 机制是什么

### 它解决什么

三个问题：

1. **可替换**：同一份逻辑数据要能落到 JSON 文件、PostgreSQL、Neo4j、Milvus、OpenSearch 等任意后端上，而上层代码不改。
2. **残留可定位**：写入跨四个存储、无原子性，中途失败后必须能回答「哪些可能丢了、丢在哪」。
3. **命名不撞车**：多个工作区、多个嵌入模型、多套配置共存于同一个物理后端时，容器名必须互不覆盖。

### 它不解决什么

三条明确边界：

- **不提供跨存储事务**。这不是「暂未实现」，是设计前提。**任何假设「写完四个存储就是一致的」的代码都是错的。**
- **不做迁移**。换后端要自己导数据。契约只定义接口，不定义数据格式转换。
- **不校验业务语义**。`namespace` 是不是合法工作区、容器里装的向量是不是同一个模型——这些由各后端自己判断，基类不介入。

### 上下游是谁

- **上游**：`kg/factory.py` 的 `get_storage_class` 把配置里的后端类名解析成类，注册表在 `kg/__init__.py` 的 `STORAGE_IMPLEMENTATIONS`。
- **下游**：`operate.py` 的抽取/合并流程、`lightrag.py` 的主流程、`api/` 的路由都只依赖基类方法。
- **邻居**：`namespace.py` 提供 13 个物理容器名常量，是四类存储「落到哪」的共同坐标系。

## 数据结构长什么样

### 基类只有三个字段

```python
@dataclass
class StorageNameSpace(ABC):
    namespace: str
    workspace: str
    global_config: dict[str, Any]
```

**三个字段、零个数据字段。** 这就是四类存储全部的共性。往下就分家：方法集、不变量、异常语义完全不同。

<figure class="wiki-viz" data-viz="storage-contract-graph" data-kind="graph-relate" data-title="四类存储契约的继承关系与命名空间正交轴"></figure>

### 方法集怎么分家

| 基类 | 独有契约 | 为什么它必须有 |
|---|---|---|
| `StorageNameSpace` | `initialize` / `finalize` 空实现；`index_done_callback` / `drop` 抽象 | 生命周期与「提交/丢弃」是每类存储都要回答的 |
| `BaseKVStorage` | `filter_keys(keys) -> set[str]` | 返回**还不存在**的键（差集），一次往返就知道要写哪些 |
| `BaseVectorStorage` | `requires_embedding_func`、`meta_fields` | 能力位 + 随向量一起被过滤的元数据 |
| `BaseGraphStorage` | 单条 / 批量 / 迭代三档 | 「一次性取全部节点」在大图谱上不可接受 |
| `DocStatusStorage` | 有界分页 + 严格读，三个**抽象方法** | 缺一不可实例化——用可实例化性代替能力位 |

**注意 `DocStatusStorage` 继承的是 `BaseKVStorage` 而不是 `StorageNameSpace`。** 因为文档状态本来就是「键 → 状态」的键值数据，它需要键值那套 `get_by_id` / `filter_keys`。其余三类与键值毫无共性，硬拉成一层只会让契约变虚。

### 命名空间：13 个常量，一个都不能改

```python
# All namespace should not be changed
class NameSpace:
    KV_STORE_FULL_DOCS = "full_docs"
    KV_STORE_TEXT_CHUNKS = "text_chunks"
    KV_STORE_LLM_RESPONSE_CACHE = "llm_response_cache"
    KV_STORE_FULL_ENTITIES = "full_entities"
    KV_STORE_FULL_RELATIONS = "full_relations"
    KV_STORE_ENTITY_CHUNKS = "entity_chunks"
    KV_STORE_RELATION_CHUNKS = "relation_chunks"

    VECTOR_STORE_ENTITIES = "entities"
    VECTOR_STORE_RELATIONSHIPS = "relationships"
    VECTOR_STORE_CHUNKS = "chunks"

    GRAPH_STORE_CHUNK_ENTITY_RELATION = "chunk_entity_relation"

    DOC_STATUS = "doc_status"

    KV_STORE_CONFIG = "config"
```

**7 键值 + 3 向量 + 1 图 + 1 文档状态 + 1 配置 = 13 个。** 注释第一句就是「All namespace should not be changed」——因为它们是**磁盘上的目录名与数据库里的容器名前缀**，改名等于丢数据。

`is_namespace` 用 `endswith` 判断而不是相等：

```python
def is_namespace(namespace: str, base_namespace: str | Iterable[str]):
    if isinstance(base_namespace, str):
        return namespace.endswith(base_namespace)
    return any(is_namespace(namespace, ns) for ns in base_namespace)
```

**为什么是后缀匹配**：后端会把 `workspace` 拼在命名空间前后，形成 `kv_store_full_docs_<workspace>` 这类复合名。相等匹配会把所有带工作区的容器都判成「不是我的」。

**后缀匹配的代价**：`my_full_docs_backup` 也会被判定为 `full_docs` 命名空间。这是一个已知的宽松点——但因为容器名由代码生成、不由用户随意输入，实际不会撞。

### 三套坐标：命名空间、工作区、容器名

实际落到物理后端上，一个数据的位置由三个东西拼出来：

```
物理容器名 = <后端前缀> + <namespace> + <workspace> + <模型后缀（仅向量）>
```

| 维度 | 谁决定 | 何时变 | 变了会怎样 |
|---|---|---|---|
| `namespace` | 代码常量（13 个） | 几乎永不变 | 改了等于丢数据 |
| `workspace` | 运行期参数 | 每个租户/项目一个 | 换了就是另一套数据，互不可见 |
| 模型后缀 | 嵌入模型 + 维度 | 换模型时自动变 | 旧向量被隔离，不再被检索 |

**三个维度的正交性是这套设计的关键。** 少了任何一维都会出问题：

- 只有 `namespace` 没有 `workspace` → 多租户互相污染
- 只有 `workspace` 没有模型后缀 → 换模型后新旧向量混在一个容器里，检索出无关结果
- 只有 `namespace` + 模型后缀 → 同一模型下的不同项目无法隔离

**`config` 容器是唯一不遵守这个公式的**：它是 `_lightrag_config`，不含 `namespace`、不含 `workspace`，`*_WORKSPACE` 环境变量也重映射不了它。**它是整个坐标系的原点**——不能自己也带坐标，否则就回到了「读配置要先知道工作区」的循环。

### 配置存储刻意独立

`KV_STORE_CONFIG = "config"` 单独一个固定容器，标签 `CONFIG_CONTAINER_TAG = "_lightrag_config"`，注释写明「**它不是一个工作区**」：没有校验、不能被 `*_WORKSPACE` 环境变量重映射、调用方不能选。

前导下划线让它在一堆租户容器里一眼能认出是自己的。

**为什么不跟着数据走？** 因为**配置是元数据**。如果配置存储在某个工作区里，而「哪个工作区」这件事本身要靠配置决定，就会出现「配置丢了就再也读不到配置」的死循环。**把配置提到工作区之上，是唯一能打破这个循环的做法。**

## 怎么实现的

### 提交回调要求异常分类

`index_done_callback` 的文档字符串是这份契约里最重的一段。它要求的不是「提交成功」，而是**抛异常时必须说明「是否有持久引用可能已经丢了」**：

- 能证明这次失败什么都没丢的后端，抛 `ReferencesIntactFlushError`（`exceptions.py` 里定义）。
- 其他任何异常，调用方都会假定有操作被丢掉，从而进入「**隔离所有指向它的记录**」这条更昂贵的路径。

它还补了一句更严格的：必须为**整个 flush** 证明，不能逐项。因为「丢了一个永久拒绝的操作、同时保留了一个可重试的」就已经丢了引用。

**这个设计的核心洞察**：无事务系统里，「失败」不是一个二元状态，而是**一个关于「丢了什么」的断言**。后端最清楚自己丢了什么，所以这个断言必须由后端给出，而不是让上层猜。

### pending 三件套：丢弃前必须回答

基类提供三个方法：

| 方法 | 默认值 | 语义 |
|---|---|---|
| `drop_pending_index_ops()` | 有默认实现 | 丢弃待提交的索引操作 |
| `drop_pending_upserts(...)` | 有默认实现 | 丢弃待提交的 upsert |
| `has_pending_index_ops(...)` | 返回 `False` | 有没有待提交的索引操作 |

**默认实现本身就是契约声明。** 基类默认「无缓冲、无待提交」——所以只有真正会缓冲的后端才需要覆盖。这让「简单后端」不必写空方法，同时把「我是延迟写入后端」这件事变成一个必须显式声明的选择。

`has_pending_index_ops` 的默认 `False` 被文档明确标注为「**对延迟写入后端是未实现的答案而不是真相**」，并要求在这种后端上先实现再调用——原话是「在非空缓冲上给出一个自信的 False 比没有这个方法更糟」。

**这句话值得抄进任何设计文档。** 一个返回错误答案的查询方法，比不存在这个方法更危险——因为调用方会基于它做决定。

### `drop` 返回字典而不抛异常

```python
async def drop(self) -> dict[str, str]:
```

「清空」这个操作要通知其他进程、要删文件、要跨多个后端的容器。逐个失败点都抛出，会让调用方**无法继续清理剩下的**。

代价是**失败被降级成返回值**，调用方必须逐条检查 `{"status": ..., "message": ...}`。

**这是一个有意识的取舍**：在「部分失败就中断、留下更多垃圾」和「尽力清完、把失败写进返回值」之间，lightrag 选了后者。因为清理场景下「留下更多垃圾」比「漏报一个失败」更糟。

### 向量容器的命名编码模型

`BaseVectorStorage` 有一个别处没有的问题：**容器名必须编码嵌入模型**。

`_collection_suffix_for` 把模型名与维度折成 `text_embedding_3_large_3072d` 这样的后缀。理由是换嵌入模型意味着换向量空间，新旧向量不能共存于同一容器，所以容器名必须能区分。

`model_container_name` 与 `drop_sibling_models` / `drop_all_models` 是这条规则的延伸：清空工作区时要连**其他模型**的容器一起清，否则下次启动会被遗留容器「收养」，让旧向量污染新空间。

而清兄弟容器要求**所有权证据**（`unvouched_sibling_containers` / `vouched` 参数），「按名字模式猜」被明确禁止——**猜错的后果是删掉别人的数据**。

### 图存储的三档方法集

单条查询（`has_node` / `get_node` / `get_edge` / `node_degree`）、批量查询（`get_nodes_batch` / `get_edges_batch` / `node_degrees_batch` / `edge_degrees_batch` / `has_nodes_batch`）、迭代（`iter_labels` / `iter_edges`，带 `batch_size`）。

**迭代方法的存在本身就是一条设计结论**：一次性取全部节点在后端上不可接受，大图谱必须流式扫。这不是「顺手加的便利方法」，是把「图谱可能很大」这个事实写进了契约。

`get_popular_labels` / `search_labels` 给前端补全用，文档写明「**空列表表示没有匹配，后端错误必须抛而不是返回空列表**」——又是一个「让不知道和没有可区分」的例子。

### DocStatus 用可实例化性当能力保证

文档写明：所有后端都必须实现有界调度与严格读取 API（`get_docs_by_statuses_page` / `get_docs_by_ids` / `resolve_doc_source_strict`），**它们是抽象方法**，所以缺任何一个的后端根本无法实例化。

**没有降级路径、没有能力位。** 对比 `BaseVectorStorage` 用 `requires_embedding_func = True` 这种能力位——为什么两种做法并存？

因为失败后果不同：向量后端不能物化向量只是「某种模式下不可用」，可以说清；而文档状态后端缺了严格读，会让**唤醒信号被消费后那条记录永远不会被重读**——这是静默的数据丢失，不能有降级。

## 一次操作里数据怎么变

一份文档被插入时，四个存储的写入顺序与失败后果：

| 步 | 写入什么 | 落到哪个 store | 中途失败的后果 |
|---|---|---|---|
| 1 | 原文 | `KV_STORE_FULL_DOCS` | 原文在、无块。下次可见「有文档无块」，重建即可 |
| 2 | 文本块 | `KV_STORE_TEXT_CHUNKS` | 块在、无向量。检索不到，需重建向量 |
| 3 | 实体/关系向量 | `VECTOR_STORE_ENTITIES` / `RELATIONSHIPS` | 有向量、无图结构。图谱查询空 |
| 4 | 图节点与边 | `GRAPH_STORE_CHUNK_ENTITY_RELATION` | 图建了、状态没更新 → **会被重复插入** |
| 5 | 文档状态 | `DOC_STATUS` | 前四步成功但状态是「处理中」，会被反复重试 |

**第 4 步与第 5 步的顺序是关键**：状态写在最后。如果反过来（先标「已处理」再写图），崩溃后就永远不会重试这份文档——**静默丢失**。现在的顺序保证最坏情况是「重复处理」，而不是「悄悄不处理」。

**重复处理为什么可接受**：因为实体/关系的合并是**幂等**的（按名字 upsert、描述去重后拼接、`source_id` 求并集）。**「至少一次 + 幂等」是无事务系统的标准组合**，代价是必须证明每一步都幂等——这也是 `d02-node-edge-merge` 那一页要解决的问题。

### 空工作区与锚点

除了 13 个数据容器，工作区目录下还有四个部署级文件（`namespace.py` 里定义）：

| 常量 | 文件名 | 作用 |
|---|---|---|
| `ANCHOR_FILE_NAME` | `config_storage_anchor.json` | 配置存储的地理锚点，标记「这个目录属于哪个部署」 |
| `ANCHOR_LOCK_FILE_NAME` | `.lightrag_anchor.lock` | 共享运行时/迁移锁 |
| `ANCHOR_BIND_LOCK_FILE_NAME` | `.lightrag_anchor_bind.lock` | 首次绑定 / 成员注册锁 |
| `CONFIG_CLAIM_FILE_NAME` | `.lightrag_storage.lock` | 配置的寿命声明 |

**它们必须直接放在 `WORKING_DIR` 下，不能放在某个工作区里。** 注释写明：工作区名如果和这四个文件同名，会让该工作区的目录与文件**撞名**。所以工作区名校验里有一条隐含约束——不能取这四个名字。

**这是命名空间设计里最容易被忽略的一类冲突**：不是「两个容器同名」，而是「目录与文件同名」。前者在数据库后端里会报错，后者在文件系统后端里会静默覆盖。

## 关键取舍

### 取舍一：为什么四类存储不共享方法集

共享会让调用方以为「所有存储都能 `get_by_id`」，而图存储根本没有这个概念（它有的是 `get_node`）。

**强行共享会怎样**：要么图存储提供一堆无意义的 `get_by_id`（返回什么？），要么调用方到处 `isinstance` 判断。**「基类只放真正共性的东西，其余分家」是多态设计的底线**——`StorageNameSpace` 只放三个字段，正是这条底线的极致执行。

### 取舍二：为什么 `filter_keys` 是差集而不是存在性检查

差集语义让调用方**一次往返**就能知道要写哪些键。存在性检查要逐键查。

**换成逐个 `exists` 会怎样**：N 个键 N 次往返（或 N 次查询拼成一个 IN，但后端要返回所有存在的键、调用方自己再算差集）。**差集语义把「计算」放到后端**，因为后端最清楚怎么做最快（一次 `SELECT key WHERE key IN (...)` 就够了）。

### 取舍三：为什么 `drop` 不抛异常

清理路径上，「中断」的代价高于「漏报」。

**换成抛异常会怎样**：清理到第三个容器失败，剩下七个容器不会被清。下次启动时那七个容器被「收养」，旧数据污染新数据。**「尽力清完」比「失败即停」在清理场景更安全**。

### 取舍四：为什么容器名编码模型而不是加校验

编码把「向量空间错配」从**运行时语义错误**（检索到无关结果，很难发现）转成**命名冲突**（容器不存在，立刻报错）。

**换成运行时校验会怎样**：要在每个查询里比对模型指纹，多一次往返、且只在真的查到数据时才触发——**错了但没查到数据的时候，错误不可见**。

**用命名而非校验来防错，因为命名错误是显式的。** 同类手法在别处也出现（表空间隔离、Kafka 的 `baseOffset` 编码在段名里）。

### 取舍五：为什么配置存储在数据命名空间之外

配置跟着数据走，会形成「要读配置得先知道工作区，而工作区由配置决定」的循环。

**提到工作区之上**是唯一能打破循环的做法。代价是配置容器在一个多租户数据库里显得「特殊」——所以用前导下划线 `_lightrag_config` 让它一眼可辨。

## 边界与常见误解

**误解一：以为「四类存储都写成功」就等于数据一致。**
不。四个存储无跨存储事务，中间失败会留下可预测但**不一致**的残留。**正确的心智模型是「最终一致 + 可重试」**，不是「要么全成功」。

**误解二：以为 `has_pending_index_ops` 返回 `False` 就是「真的没有待提交」。**
文档明确说这在延迟写入后端上是「未实现的答案而不是真相」。**默认 `False` 只是为了让无缓冲后端不必写空方法**，不是事实断言。

**误解三：以为 `index_done_callback` 抛异常就是「提交失败」。**
它抛的异常是在回答「**有没有持久引用可能丢了**」。抛 `ReferencesIntactFlushError` 表示能证明没丢；抛别的表示调用方应假定丢了。**这两种情况的处理路径完全不同**，把前者的异常当后者处理会做多余的隔离，反之会漏掉隔离。

**误解四：以为 `is_namespace` 是精确匹配。**
它是 `endswith`。`my_full_docs_backup` 会被判成 `full_docs` 命名空间。**这是有意的宽松**，因为容器名由代码生成。

**误解五：以为 `DocStatusStorage` 和 `BaseKVStorage` 是并列关系。**
它是 `BaseKVStorage` 的**子类**。写后端时如果只实现了 `StorageNameSpace` 的方法，`DocStatusStorage` 会因为没有 `get_by_id` 而无法实例化。

**误解六：以为工作区名可以随便取。**
不能取四个部署级文件名（`config_storage_anchor.json`、`.lightrag_anchor.lock`、`.lightrag_anchor_bind.lock`、`.lightrag_storage.lock`）。JSON 后端下工作区就是目录，**撞名会静默覆盖而不是报错**。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lightrag/base.py` | `StorageNameSpace` | 四类存储的公共基类：三个字段 + 生命周期 + 提交/丢弃 |
| `lightrag/base.py` | `BaseKVStorage` | 键值契约，`filter_keys` 差集语义 |
| `lightrag/base.py` | `BaseVectorStorage` | 向量契约、能力位、容器名编码模型 |
| `lightrag/base.py` | `BaseGraphStorage` | 图契约，单条/批量/迭代三档 |
| `lightrag/base.py` | `DocStatusStorage` | 文档状态，三个抽象方法当能力保证 |
| `lightrag/base.py` | `filter_keys` | 「还不存在」的键集合 |
| `lightrag/namespace.py` | `NameSpace` | 13 个物理容器名常量 |
| `lightrag/namespace.py` | `is_namespace` | 后缀匹配（兼容 `<ns>_<workspace>` 复合名） |
| `lightrag/namespace.py` | `CONFIG_CONTAINER_TAG` | 配置容器的固定标签 `_lightrag_config` |
| `lightrag/kg/factory.py` | `get_storage_class` | 后端类名 → 类的唯一解析入口 |
| `lightrag/kg/__init__.py` | `STORAGE_IMPLEMENTATIONS` | 后端注册表 |
| `lightrag/exceptions.py` | `ReferencesIntactFlushError` | 「能证明没丢引用」的专用异常 |

## 参考

- [lightrag 源码仓库](https://github.com/HKUDS/LightRAG)
- [lightrag 文档](https://github.com/HKUDS/LightRAG/blob/main/README.md)
- [lightrag 源码：base.py](https://github.com/HKUDS/LightRAG/blob/main/lightrag/base.py)
- [lightrag 源码：namespace.py](https://github.com/HKUDS/LightRAG/blob/main/lightrag/namespace.py)

## 与主核 / AI 的关系

lightrag 的存储契约与主核（多模态数据库内核）的存储层在**同一个问题上给出了相反的答案**：多后端可插拔 vs 单一自研内核。

**契约厚度与事务的关系。** 主核有 WAL 与事务，所以它的存储接口可以很简单——「写成功」就是成功了，不需要 `has_pending_index_ops` 这种问题。lightrag 没有事务，于是契约必须把「可能没写成功」这件事显式建模，接口因此厚了三四倍。**接口复杂度是可靠性保证的替代品而不是补充品**：保证越弱，契约必须越啰嗦。

**「严格读 vs 宽松读」与数据库的读已提交。** 数据库用隔离级别统一描述读能看到什么；lightrag 没有隔离级别，只能在每个读方法上手工标注两种模式。差别在于数据库把一致性做成**全局属性**，lightrag 做成**每个调用点的局部选择**。前者更强、后者更灵活，但后者的正确性依赖每个调用点选对——**把责任从系统下移到调用方**的典型取舍。

**容器名编码模型 vs 主核的表空间隔离。** 主核换存储格式或编码时需要显式迁移，工具化且可见；lightrag 把模型指纹塞进容器名，于是换模型自动隔离，但也自动积累了孤儿容器。**用命名做隔离的代价是清理责任转移给了调用方**——主核里不需要处理的负担。

**文档状态存储的游标设计**值得单独比：`CursorPosition` 的三态（`CURSOR_START` / `CursorAfter` / `CURSOR_END`）且文档写明「`next_position is CURSOR_END` 是唯一终止信号，空 `docs` 不是」——这与数据库 keyset 分页的经典陷阱完全一致（部分过滤的页可能是空的但没扫完）。主核的 B-tree 区间扫也面对同一问题，解法相同：**用位置而不是用结果判断结束**。

**最后一条给 agent 的通用启示**：`has_pending_index_ops` 的默认值争议，本质是「**一个返回错误答案的查询，比不存在这个方法更危险**」。设计任何「状态查询」类接口时，先问一句——如果实现不出来，返回什么才不骗人？
