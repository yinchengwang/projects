---
project: vespa
feature: search-cluster
title: SearchCluster：搜索节点、文档数据库与分片意识的调度
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/vespa/model/search/SearchCluster.java
    symbols: [SearchCluster, deriveFromSchemas, DocumentDatabase, hasStreaming, getQrSearcherConfig, convertVisibilityDelay, Join]
  - path: config-model/src/main/java/com/yahoo/vespa/model/search/IndexedSearchCluster.java
    symbols: [IndexedSearchCluster, getSearchNodes, getSearchNodeCount, getConfig, addSearchNode, getSearchNode]
  - path: config-model/src/main/java/com/yahoo/vespa/model/search/SearchNode.java
    symbols: [SearchNode, getDistributionKey, getBaseDir, getServiceLayerService, getStartupCommand, getConfig]
  - path: config-model/src/main/java/com/yahoo/vespa/model/content/ContentSearchCluster.java
    symbols: [ContentSearchCluster, addSearchNode, getNextSearchNodeSpec, usesHierarchicDistribution, getSearchNodes]
  - path: config-model/src/main/java/com/yahoo/vespa/model/content/StorageGroup.java
    symbols: [StorageGroup, addAllocatedNodes, createStorageNode, buildNode, addExplicitNodes]
  - path: config-model/src/main/java/com/yahoo/vespa/model/content/ContentNode.java
    symbols: [ContentNode, getDistributionKey]
  - path: container-search/src/main/java/com/yahoo/search/dispatch/Dispatcher.java
    symbols: [Dispatcher, getSearchInvoker, getInternalInvoker, getSearchPathInvoker, toNodes]
  - path: container-search/src/main/java/com/yahoo/search/dispatch/InterleavedSearchInvoker.java
    symbols: [InterleavedSearchInvoker, sendSearchRequest, getSearchResult, invokerContentShare]
  - path: container-search/src/main/java/com/yahoo/search/dispatch/searchcluster/SearchCluster.java
    symbols: [SearchCluster, toGroups, updateNodes, findLocalCorpusDispatchTarget, localCorpusDispatchTarget]
  - path: container-search/src/main/java/com/yahoo/search/dispatch/searchcluster/SearchGroupsImpl.java
    symbols: [SearchGroupsImpl, isPartialGroupCoverageSufficient, isGroupCoverageSufficient, medianDocumentCount, maxDocumentCount]
  - path: container-search/src/main/java/com/yahoo/search/dispatch/searchcluster/Group.java
    symbols: [Group, workingNodes, activeDocuments, aggregateNodeValues]
  - path: container-search/src/main/java/com/yahoo/search/dispatch/searchcluster/Node.java
    symbols: [Node, key, group, pathIndex, getActiveDocuments]
  - path: config-provisioning/src/main/java/com/yahoo/config/provision/CapacityPolicies.java
    symbols: [CapacityPolicies, decideCount, decideGroups]
---

# SearchCluster：搜索节点、文档数据库与分片意识的调度

## 先讲个场景

一次查询命中三台搜索节点时，最常见的问题是：究竟应把三台机器都看成藏着同一份资料，还是三台各自只藏了一部分？在 Vespa 的内容集群里，这两种理解对应两条线：分发器的理想状态把同一个桶安排给若干内容节点，形成副本；搜索容器则把一个分组的节点列表作为一次查询的候选后端。在索引模式下，一个组里的各台搜索节点各自持有文档全集的子集，且模型并不按内容侧冗余来复制搜索节点。与此同时，同一群节点在另一种模式里可以只有一份属性数据，查询被广播到全部节点。这个可用数量决定扇出成本的差异，不能仅凭“节点有三台”下结论。

这页跟随 `SearchCluster` 的配置骨架，看它如何连接文档类型、节点和容器使用的调度信息；继续读时请把它与已经讲过的桶归属计算分开。

<figure class="wiki-viz" data-viz="vespa-searchcluster-placement-matrix" data-kind="matrix-grid" data-title="分组拓扑在模型里如何落成搜索节点"></figure>

## 一句话职责

`SearchCluster` 是配置模型中对应搜索集群的抽象生产者：按激活的文档类型派生 `DocumentDatabase`，把时长、模式与路由等交给容器协议；具体编排索引节点的职责落在它的子类 `IndexedSearchCluster`。

## 机制是什么

### 先分清三个同名物体

配置模型里有 `com.yahoo.vespa.model.search.SearchCluster`，它是部署生成阶段的对象。网络服务端有 `com.yahoo.search.dispatch.searchcluster.SearchCluster`，它是容器已收到探测结果的调度视图。源码目录里另有较早的 `NodeManager<Node>` 组织节点团队、按组统计活跃文档数量，也用于分组的查询调度；它不负责决定磁盘上某个桶应该放在哪台机器。阅读时若只说“搜索集群”，三者最好以支配、装配、查询来区分。

### 模型中的组不只是节点数

`SearchCluster` 的构造只存集群名字，并把它放在配置树的 `cluster.<name>` 之下。真正加入搜索节点的是内容侧的 `ContentSearchCluster`，它遍历 `StorageGroup` 建立的节点，为每个节点登记 `NodeSpec`。组内编号和分区位在登记时生成，之后被容器下发流程用于标识节点及所属行。若干组可以从不同组的容量分配得到，并不是把 `SearchNode` 的数量单独除以一个全局的副本数。

### 查询侧同一份元数据有不同用途

在容器侧 `Node` 同时露出稳定的 `key`、所属分组及组内路径位置。这个键在组内用于到后端消息中定位参与者，分组用于选出一个能覆盖这份语料的组。容器不凭每一次查询去询问配置系统：它先有下发的地图，再根据节点响应和文档计数调整覆盖等判断。因此本页把部署时知道的布局、运行中看到的状态分开写。

## 数据结构长什么样

### 抽象与索引子类的分工

| 字段或方法 | 所在的模型对象 | 读它时要注意什么 |
|---|---|---|
| `schemas`、`documentDbs` | `SearchCluster` | 类型名到 `SchemaInfo`、`DocumentDatabase` 的映射，保留活跃类型，不等同于文件夹里的每个模式 |
| `queryTimeout`、`visibilityDelay` | 同一个骨架 | 进入集群或查询配置的时长；可见延迟转成缓存超时时有特意约定 |
| `searchNodes` | `IndexedSearchCluster` | 明确登记且可遍历的模型节点；非索引集群可能只借用父对象的 `getSearchNodes()`，这里没有同等列表 |
| `distributionKey`、`nodeSpec` | `SearchNode` | 节点身份与 `groupIndex`、`partitionId` 的组合，`proton` 的配置与数据路径都会用到 |
| `serviceLayerService` | `SearchNode` | 一个搜索服务所属的内容服务；启动命令可以同时携带两种身份 |
| `groupToSpecMap` | `ContentSearchCluster` | 从已建好的存储叶组到登记规格的映射，决定下一次该组内编号 |

`DocumentDatabase` 不是用户所理解的那些文档，它是模型中一个已派生文档类型的配置门户。`deriveFromSchemas` 会跳过 `DocumentOnlySchema`，对别的模式构造 `DerivedConfiguration`，创建这一门户。流式模式还会另挂一个 `AttributesProducer`，让快速访问属性从不同的配置生产路径读取。

### 多类型集群由同一个生产者拼合

`SearchCluster` 的 `Join` 是遍历文档数据库的私有记录。它轮流调用各库的生产方法，把排名字段、索引信息、排序模式等写进容器或共享查询配置的累积器，所以不是每个文档类型都生成另一套完整集群坐标。目录导出时使用 `DocumentdbInfoConfig` 将数据库名和 `INDEX`、`STREAMING`、`STORE_ONLY` 等模式写道；`ClusterConfig` 只有两种集群模式的取值，不能拿它替代每个文档类型各自的模式。

### 调度节点与逻辑组

### 两种查询路径看的是同一张表

容器从 `DispatchNodesConfig` 读回，把重复组数是否大于一也带入对象，因为只有多组时组号才是路由选择所需的信息。`Group` 的 `nodes()` 是固定列表，而统计值如 `activeDocuments()` 可以更新。这里组是模型的一行，组成员不是把容器分发的每一份文档都列出来。前后两种视图的字段也不同：`SearchNode.getBaseDir()` 在模型侧给出带集群名和节点键的目录，容器的 `Node` 只有主机与节点归属，不自行读后端的本地路径。

模型里的 `NodeSpec` 存的是行号与节点在组内的次序；运行时的 `Group` 按全集群相同的组号集结节点，并计算组内总数与最大份额。从前一项到后一项，需要经过下发的配置和监控里的实时应答。少了一台应该看到的节点，是配置快照或在线状态的问题，而不是给现有 `Node` 补出一份新的逻辑归属。这层差别决定了为什么改变模型布局会重新下发地图，而单单查询活跃文档数只会改变覆盖和路由判断。

<figure class="wiki-viz" data-viz="vespa-searchcluster-provision-to-node" data-kind="tree-ops" data-title="从容量分组到容器可调度的节点和组"></figure>

## 怎么实现的

### 从内容节点建设接入搜索模型

`StorageGroup` 的托管分配先根据 `ClusterMembership` 的 `group()` 分派主机。有多组时以组号建子组，否则就在根组放节点。创建每个存储节点之后，把同一个节点对象追加上 `SearchNode`，spring式的 `distributionKey` 与 `groupIndex`、`partitionId` 不是在线查询哈希。这里的设计使共享宿主机上的容器能看到同机的搜索节点，而不依靠节点名字猜其角色。

### 两组编号范围并不相同

节点键来自分配记录，`ContentNode` 检查范围从零到六万五千五百三十四，因此可以稀疏。`getNextSearchNodeSpec` 返回的是组内连续数：第一次看到一组给 `groupIndex=groupToSpecMap.size()` 再令 `partitionId=0`；随后碰见同组，只把分区位加一。因此它按遍历次序分配，不是把 `ContentNode.groupIndex` 直接赋给 `NodeSpec.groupIndex()`。容器使用的 `group` 来自后者，读取击键时不要把两者画成同一个整数。

### 行号由各组入场决定

如果需要一个新组，他的行号由此前已登记的叶组个数决定；行号连续从零起。看模型不需要知道它们命名为何；`groupIndex` 在 `NodeSpec` 中表达连续分组，分区位在同一组内递进。因此一张两行三列的搜索地图，第三列不是另一个节点角色，而是每组里编号为二的搜索节点。共用一个组索引，可以让其他组存在相同列，但这是同列概念，不表示两个节点有同样的一份文档。

### 模式是类型级的，不是行业级的

父类 `hasStreaming()`、`hasIndexed()` 通过检查各 `SchemaInfo` 的模式来回答；如果同一放置单元中有不同类型分别选了流式和索引，两个判断都可能真。`getQrSearcherConfig()` 只决定下发给容器集群元数据的 `indexingmode`，它把存在流式模式理解成流式不能一概当作集群内所有类型都不走索引入口。更细的各库模式由 `DocumentdbInfoConfig` 分别传，调度时还未解释执行这些文档类型。

### 两个对象之间不强求一一对应

根组可包含所有你手动指定的节点，不需要显式叶子分组。对索引集群来说，这仍就是一组，组里节点却有多个。容器将看到只有一个组，而节点并不因此只有一台。`usesHierarchicDistribution()` 是看模型里有没有多组，不等同于“组内不止一台”；查询要问的另一个问题是组数、每组搜索节点数及当前覆盖，必须一起看。

### 创建节点时不复制存储数据

`SearchNode` 接受 `NodeSpec`、内容节点、关闭时是否刷新、`Tuning` 等参数。它的 `startupCommand` 指向可执行程序并带着自身配置身份，如果有内容服务也加 `--serviceidentity`。由此可知任务是把服务放进配置模型，而不是一旦加搜索节点就派发文档的拷贝。真复制与回收由内容面仓储和分发器去完成，校验和完成的证据走那一边的路径。

### 交给容器的是谁、在哪里

`IndexedSearchCluster.getConfig(DispatchNodesConfig)` 写到的是 key、分组号、可用区、主机与端口；不会写一种持久分散的文档映射表。端口取 `SearchNode.getRpcPort()`，来自本节点定义的服务端口；主机名决定容器上监控目标的实际连接地址。因此一个 pod 重建并且名字变化时，可以从新配置重新形成群，“属于哪个组和分片”必须沿用新模型的编号，而不是缓存下来的主机名。

### 集群模型存的是习语和边界

容器在构造时用 `toGroups` 按节点的分组号建立组，以组内节点并集作为调度单位。这排除了把不同组当成一个“更多机器的大池子”。组里的节点可以成为一次查询的多个参与者，但面对的是同一份逻辑语料的覆盖区域。它不参与索引侧解释哪些分片对应字节矩阵；后端会用自己的方式处理路由。

### 服务重启与节点身份

`SearchNode` 声明了自己的重新配置清单，包含 `proton`、状态、通信与日志相关配置；注释提醒，在模型对象上内容服务和搜索服务的关系不明显，但实际运行在同一内容节点环境。重启判断要面对它需要的实际配置，不能仅因对象先建内容服务而漏掉搜索配置。配置身份、主机名从同一个模型发出，但配置变化是否需要服务重启，与何时发送文档完全是另一层检查。

### 单宿主旁路的严格条件

容器 `SearchCluster` 找到本机搜索节点时，要求只有恰好一个节点符合，还要求该组只有这一台，且组覆盖充足、节点没被判为不工作。`localCorpusDispatchTarget()` 还会重新查看覆盖状况，而不会因为同机就一定绕过网络分发。多接口的主机、多个组节点，都使这条旁路失去简单保证。因此只在单节点组上可以明显减少一组 RPC，多组多节点并没有自动同等的捷径。

### 选择组时也会偏离最小负载

`Dispatcher.getInternalInvoker` 优先看查询偏好或能胜任的组，再通过负载平衡器取组。若要重试，最大尝试次数的每一步都可以把先前组列入被拒绝者，最后一个尝试可接受覆盖未尽的条件，并交回覆盖报告。由此可见可以暂时查询不充分组，但并不意味着把缺失的分片补回来。对可能跨组的查询，究竟访问哪些组取决于选择逻辑，也取决于能否找到一个足够覆盖的组。

### 一台节点在查询时代表自己的分摊

`InterleavedSearchInvoker.sendSearchRequest` 给每个后端请求内容份额；`invokerContentShare` 在没有可靠活跃数时假定组内平均，有数据时从节点的 `getActiveDocuments()` 取比例。实际内容可以就不均；这份份额用于调度、估算返回，不是一种对历史文档的拷贝。无论内容份额多大，目录上的分片名仍然是由这份配置给出的组和节点确定的，计算量调整和归属是两件大事。

<figure class="wiki-viz" data-viz="vespa-searchcluster-fanout-coverage" data-kind="sequence-diagram" data-title="一次查询到组的扇出和按覆盖结束"></figure>

## 一次操作里数据怎么变

### 一台待分配的内容节点

先举行 `addExplicitNodes` 或托管分配。托管分配把返回的集群成员按组号分开，当多于一个时先建子树并把节点建在组之下，否则把节点留在根组。每个节点在 `createStorageNode` 或 `buildNode` 后立即从该组请求一次搜索规格。第一次见组，`groupToSpecMap` 增加键，规格的行号为已有键数，列号从零；同组再次请求只换列号。在 `addSearchNode` 中，`SearchNode` 带着同一个 `distributionKey`、该组规格与 `HostResource` 加入索引集群。

### 交给容器前再做一次派生

`SearchCluster.deriveFromSchemas` 此时遍历模式，跳过只供文档定义的，其余创建 `DerivedConfiguration` 与 `DocumentDatabase`；若模式是流式，另外准备快速属性生产者。此后装配过程才向容器查询这些合并结果：一个 `QrSearchersConfig` 的集群名、存储路由、排名字段身份与类型列表；一个 `ClusterConfig` 中的模式、路径与缓存时长；以及一个逐个数据库的目录。因而“什么时候查到可见文档”与“什么时候可在内存中查到文档类型”完全不是同一个变化。

### 分发之后由状态覆盖构建

容器收到节点列表后，`toGroups` 依分组号组合 `Group`，从监控收到的文档计数形成活跃语料数量。某组不足以作为可用的整体，不代表它从此消失在对象里，只是选路可能偏好另一个覆盖更高的组。`Group.aggregateNodeValues` 在组中每个节点都回应时才计算总和；尚无完整回应时，文档总数可以是零，这与实际零条文档不要混淆。调度所计算的内容份额也因而有默认与实测的差别。

### 节点更新时保留还能供监控用的对象

`SearchCluster.updateNodes` 会从新配置列出节点，但如果新旧列表中有相等的节点实例，它会保留旧对象并使用新列表的排列。这些对象把自己统一为 `monitoredGroups`，连续记录各节点的可用性；同时把对外给查询的 `groups` 换成新对象。这样更新时间点上的文档计数不会因为旧实体被新配置替换而凭空变成零；新映射会继续向监控传递，而运行中可用性仍随探测更新。

### 内容偏斜有可见的后果

`Group.aggregateNodeValues` 登记每个工作节点的最多活跃数量及组的平均偏差，形成 `maxContentShare()` 和平衡状态。后续顶层调度跑 `invokerContentShare` 就可以按该节点在组中的份额分配内容估算，不知道计数时取平均值；`topKOptimize` 在可能偏斜时考虑最大节点份额。这让查询较少需要搜索的部分不必凭空当作均匀存在，但所谓最优分配不是固定元数据的一部分。另一方面，优化只是向每个后端索取足够的本地候选，不是把文档重新按等量划片，更不是确认某节点真已接管了新划分。

<figure class="wiki-viz" data-viz="vespa-searchcluster-rebalance-diff" data-kind="state-diff" data-title="一台节点消失前后容器看到的分片地图"></figure>

## 关键取舍

### 把文档类型派生物作为配置对象

而不是每张查询表都把模式文件再编译一遍：这样容器拿的是预先解析的编排数据，查询不必付出构造验析的代价。代价是每类信息都可能按同一模式派生，配置失效会同时影响容器提供的多个生产接口。选项的差别可从 `Join` 的职责看出，它只协调多个生产者的输出，不替它们纠正冲突。

### 组内连续编号，与节点键分开

`NodeSpec` 的连续数便于容器判断分组、定位同行；并存的 `distributionKey` 为跨节点定位保留自己的身份。不把键直接当作列号，即使某个配置恰巧二者相等，也不能假定一般成立。这避免共享主机的主 container 推断节点名时，与某种分发位置混在一起。路径用的 `n<distributionKey>`，正是服务层需要回到它的内容对象。

### 分发节点时只承诺发送时看到的目录

容器有一份，运行时看得到响应和活跃数，部署与查询保持不同步会带来误差。开启不同组的新查询有覆盖差，旧组有跟不上响应的情况，通常要靠比较处理的覆盖判断。不会因为准备了一组就声称它是完整的：当最后一组仍不覆盖时，逻辑给予的是有标注的查询结果。

### 查询开销来自被访问的分片

按组放开并行，而不是向所有组都发一份再猜测哪一组的分数更高。每种副本有完整的组角色，容器在选择组时不把跨组当作同一份数据的分片。另一方面，一个组里的多台节点通常都需要问，调用数量会跟该行节点数增长。可见的延迟优化必须看见这个基本扇出，而不是只增大单机能力。

## 边界与常见误解

- 「订阅式集群多一台节点，新节点就自动分走已存在于其他节点上的一片文档」——不是。模型中的 `partitionId` 可按组内建节点顺序改变，但已存储的分片如何再平衡、有没有结算在旧节点，要看真正管理索引分片的代码与节点状态。本页的组内格位是配置中的布局，不是再平衡决策的实际执行日志。
- 「每行有若干搜索节点，就是内容侧每个文档有若干搜索副本」——不。组的划分与索引侧分散文档的计划不同。同组内各检索节点可保存不同片段，容错组则可能保存一个完整片段。
- 「三台搜索节点一定需要向三台 RPC」——不一定，有同机且独自成组等严格条件下可直连；另一方面，跨组也不是必然全部访问，取决于选择对象、覆盖与重试条件。
- 「`getSearchNodes()` 总由索引子类给出同一种数据结构」——非索引路径可使用内容封装持有的节点，索引路径则走真正的列表；两种集群都需要各自的生产接口。不要只看列表长度判断所有类型使用同一个处理逻辑。
- 「模型有 `redundancy` 就能给搜索侧副本加倍」——不是。调度配置里的冗余值用于解释覆盖，与搜索节点本身是否分片不是同一变量。搜索模型的节点数也不是该字段乘以一个有关数字。
- 「可见延迟应与后端缓存时间按同样阈值转换」——`convertVisibilityDelay` 的注释特意说明二者不同，小于一秒的延时被转为容器一秒以下触发缓存停用的值；不要在配置阅读时把它当成简单的原值传递。

## 源码落点

- [SearchCluster.java](D:/opensource-repos/vector/vespa/config-model/src/main/java/com/yahoo/vespa/model/search/SearchCluster.java)：`deriveFromSchemas`、`getQrSearcherConfig`、`getConfig`、`Join`，看模式到数据库、以及同一集群多种配置出口。
- [IndexedSearchCluster.java](D:/opensource-repos/vector/vespa/config-model/src/main/java/com/yahoo/vespa/model/search/IndexedSearchCluster.java)：`getConfig(DispatchNodesConfig.Builder)`、`getConfig(DispatchConfig.Builder)`，看节点键、分组与覆盖条件。
- [ContentSearchCluster.java](D:/opensource-repos/vector/vespa/config-model/src/main/java/com/yahoo/vespa/model/content/ContentSearchCluster.java)：`addSearchNode`、`getNextSearchNodeSpec`，看子组如何变为搜索规格并在组内递增。
- [StorageGroup.java](D:/opensource-repos/vector/vespa/config-model/src/main/java/com/yahoo/vespa/model/content/StorageGroup.java)：`createStorageNode`、`addExplicitNodes`，看内容分配后同时建搜索模型。
- [Dispatcher.java](D:/opensource-repos/vector/vespa/container-search/src/main/java/com/yahoo/search/dispatch/Dispatcher.java)：`getSearchInvoker`、`getInternalInvoker`，看从组到后端调用的边界。
- [InterleavedSearchInvoker.java](D:/opensource-repos/vector/vespa/container-search/src/main/java/com/yahoo/search/dispatch/InterleavedSearchInvoker.java)：`sendSearchRequest`、`getSearchResult`，看内容份额、异步返回和合并。
- [CapacityPolicies.java](D:/opensource-repos/vector/vespa/config-provisioning/src/main/java/com/yahoo/config/provision/CapacityPolicies.java)：`decideGroups`，在容量被调整而不再等于请求总数时，组数要能合理分到各组。

## 参考

- [Vespa 内容节点的弹性伸缩](https://docs.vespa.ai/en/content/elastic-vespa.html)：说明组、搜索节点和历史内容如何构成可伸缩集群。
- [Vespa 的查询调度](https://docs.vespa.ai/en/reference/document-json-format.html)：相关文档入口，用于对照类型定义与写入序列化。
- [Vespa 的应用程序配置](https://docs.vespa.ai/en/cloudconfig/application-packages.html)：理解构建阶段派生的配置与部署包之间的关系。

## 与主核 / AI 的关系

向量索引的分片有两种常见用途：把版图切成多份以并行搜索，或复制几个版本来保证在线。Vespa 把副本交给分发器，把同一组的多个搜索节点当作要发多个请求的对象；这份页的重点是用一份节点元数据解释这种调度行为，而不是去复制一套目标桶计算。对向量存储的设计启发是，把片的主归属、物理存放位置、当时可用并愿意参与的成员分开传。这样主动摘机不会改写片的主归属；一次带覆盖说明的查询也能如实说明少读了哪部分。迁移算法本来可以离开查询路径，不应把在线查询的“还能返回多少结果”和“该保留谁的所有数据”混成掉一条相同的查询条件。
