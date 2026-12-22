---
project: vespa
feature: document-protocol
title: DocumentProtocol：文档消息、路由与回执
page_type: feature
schema_version: 2
refs:
  - path: documentapi/src/main/java/com/yahoo/documentapi/messagebus/protocol/DocumentProtocol.java
    symbols: [DocumentProtocol, DOCUMENT_MESSAGE, DOCUMENT_REPLY, REPLY_WRONGDISTRIBUTION, REPLY_DOCUMENTIGNORED, ERROR_WRONG_DISTRIBUTION, ERROR_BUSY, ERROR_TEST_AND_SET_CONDITION_FAILED, ERROR_MESSAGE_IGNORED, Priority, getPriority, merge, hasOnlyErrorsOfType, encode, decode]
  - path: documentapi/src/main/java/com/yahoo/documentapi/messagebus/protocol/ContentPolicy.java
    symbols: [ContentPolicy, DistributorSelectionLogic, getTargetSpec, handleWrongDistribution, updateCachedRoutingStateFromWrongDistribution, getBucketId, select, merge, safeCachedClusterState]
  - path: documentapi/src/main/java/com/yahoo/documentapi/messagebus/protocol/PutDocumentMessage.java
    symbols: [PutDocumentMessage, getDocumentPut, getTimestamp, getCondition, getCreateIfNonExistent]
  - path: documentapi/src/main/java/com/yahoo/documentapi/messagebus/protocol/UpdateDocumentMessage.java
    symbols: [UpdateDocumentMessage, getDocumentUpdate, getCondition]
  - path: documentapi/src/main/java/com/yahoo/documentapi/messagebus/protocol/ReplyMerger.java
    symbols: [ReplyMerger, merge, mergedReply, handleReplyWithOnlyIgnoredErrors, shouldReturnErrorReply]
  - path: documentapi/src/main/java/com/yahoo/documentapi/messagebus/protocol/WriteDocumentReply.java
    symbols: [WriteDocumentReply, getHighestModificationTimestamp]
  - path: documentapi/src/main/java/com/yahoo/documentapi/messagebus/protocol/RemoveDocumentReply.java
    symbols: [RemoveDocumentReply, wasFound]
  - path: documentapi/src/vespa/documentapi/messagebus/documentprotocol.h
    symbols: [DocumentProtocol, MessageType, DOCUMENT_MESSAGE, DOCUMENT_REPLY, REPLY_WRONGDISTRIBUTION, ERROR_MESSAGE_IGNORED, ERROR_WRONG_DISTRIBUTION, ERROR_TEST_AND_SET_CONDITION_FAILED, merge, hasOnlyErrorsOfType, encode, decode, putRoutableFactory]
  - path: messagebus/src/vespa/messagebus/routing/resender.cpp
    symbols: [Resender, shouldRetry, scheduleRetry, resendScheduled]
  - path: messagebus/src/vespa/messagebus/routing/retrytransienterrorspolicy.cpp
    symbols: [RetryTransientErrorsPolicy, canRetry]
  - path: storage/src/vespa/storage/distributor/externaloperationhandler.cpp
    symbols: [ExternalOperationHandler, bounce_with_result, bounce_with_wrong_distribution, bounce_with_busy_during_state_transition, onPut, onUpdate, onRemove, checkTimestampMutationPreconditions]
  - path: storage/src/vespa/storage/distributor/operations/external/putoperation.cpp
    symbols: [PutOperation, start_direct_put_dispatch, onReceive, shouldImplicitlyActivateReplica]
  - path: storage/src/vespa/storage/distributor/operations/external/removeoperation.cpp
    symbols: [RemoveOperation, onReceive, on_completed_check_condition]
  - path: storage/src/vespa/storage/distributor/operations/external/updateoperation.h
    symbols: [UpdateOperation, PersistenceMessageTracker]
---

# DocumentProtocol：文档消息、路由与回执

## 先讲个场景

一条文档更新从容器发出，用户等它返回。刚超过一毫秒，连线断了，但目标分发器未必没收到；于是出现两种完全不同的等待：应用在等本机消息总线报回执，分发器在等内容节点回复写入结果。前者认为没有回复就是不知道结果；后者若确认成功，就会说自己改到了文档。网络故障不会让已经发生的写入自动消失，重试也不总能直接再改一遍。要读懂这条线路，必须先识别：发出去的是哪种类别的消息，谁负责查询桶并选择目标，回执里有无错误，哪个错误码还有重试资格，以及“改成功”究竟以什么状态作依据。

`DocumentProtocol` 是这条线路的消息契约。本页沿一条写入消息从构造、路由、序列化到确认的路径走一遍；它不代替内容存储事务，也不把不同路由阶段的成功混为一谈。

<figure class="wiki-viz" data-viz="vespa-documentprotocol-write-roundtrip" data-kind="sequence-diagram" data-title="投递成功不一定是文档写入成功：写入往返的三种观察"></figure>

## 一句话职责

`DocumentProtocol` 定义文档业务的消息与回执编号，注册版本化的编解码器与路由策略；真正从桶键选择分发器、吸收新集群状态的是 `ContentPolicy`，真正要求多少次内容副本回应的是分发器中的写操作。

## 机制是什么

### 文档消息是协议，不只是网络包

`DocumentProtocol` 实现消息总线给出的 `Protocol` 接口，名称注册为 `document`。它有请求类别、回复类别、错误代码和优先级，还管理走向哪儿的策略。写入正文在`PutDocumentMessage`、`UpdateDocumentMessage` 或删除消息里，外层交通消息带有收件会话及路由指令。把业务字段与总线重试放在两个层次，允许协议独立增加更新类操作，而不改底层通信框架。

### 一路有三个不同角色

应用入口把业务实体转成消息，路由策略靠文档身份和集群快照选目标分发器。分发器并非仅转给一台内容节点；它向相应副本发写，同时追踪所需确认。最后总线搬回的是顶层`Reply`，它可能是一份成功结果、错误结果或状态未定的超时。路由策略处理的是“可能发错分发器、路由表该刷新了”，而不是“有几份内容数据成功写入”。

### 可靠性是逐层合同

业务上看到成功的回执，可以作为分发器对本操作的承诺；但它在客户端重试时没有凭空获得幂等标记。业务缺少一个文档而返回非错误的结果，和连接中断、系统报错是两种场景。解除歧义的机制不在 `DocumentProtocol` 的一个布尔上，而在名称唯一、时间戳和操作前置条件，以及下游仓储的记录规则。

## 数据结构长什么样

### 消息类别、回执类别及优先级

`DOCUMENT_MESSAGE` 是一组消息号的基数之一万，`DOCUMENT_REPLY` 是二万；取等意味着有一对。例如获取消息与回执分别加三，写入加四，删除加五，更新加六。这不是回复先于发送的先后顺序。`REPLY_WRONGDISTRIBUTION` 为回执空间加一千，明确是一种与普通“写入已完成”可区别的结果。`Priority` 从高到低保留十六级，会进入编码或默认回复优先级，不能当作重试次数。

| 业务操作 | 发送消息字段 | 主要处理方向 | 回执可携带的信息 |
|---|---|---|---|
| 替换文档 | `DocumentPut`、`getTimestamp` | 各选取副本替换并追踪写 | 修改时间戳与协议错误码 |
| 局部更新 | `DocumentUpdate`、更新条件 | 各副本处理局部字段或生成完整新版本 | 同属写结果，不保证每个局部语义相同 |
| 删除文档 | `DocumentId`、删除条件 | 向持有副本发删除，并保留 tombstone 语义 | `RemoveDocumentReply.wasFound`，不采用外部消息的裸布尔删除了事 |
| 发错目标 | `WrongDistributionReply` | 不接受此操作，回送它能识别的集群状态 | 用于修正下一次路由 |

`WriteDocumentReply`保存操作类型和最高修改时间戳，`DocumentAcceptedReply`是其共同的已接受回复基础。被受理不等于每一份副本都已回执；消息的确认要等到 `PersistenceMessageTracker`、相应条件校验和发送方结果齐全，才向上层返回。`ReplyMerger`对多个子回执的取舍，还取决于其中哪个成功答复包含了更多有效状态。

### 路由与恢复所用的对象

`ContentPolicy` 内有 `DistributorSelectionLogic`；`BucketIdCalculator` 从文档号的各位算出桶号；选择逻辑带有分发函数引用`distribution`、监护的目标`hostFetcher`、失败计数和`AtomicReference<ClusterState> safeCachedClusterState`。缓存状态以版本标记，观测页面可能引用不同的旧状态；当前选择返回目标地址时，还带一份 `MessageContext` 记录它是如何算的。

`Resender` 有自己的队列、重试策略，以及在节点上调用的调度逻辑。回执包含延迟建议和错误集合；消息对象含剩余时间与重试次数。出现错误不自动意味着所有类别的消息都应重发，`CanRetry`判断在消息总线层和业务协议层是两道不同检查。内容消息即便不带错误，它的“这个操作无影响”等语义仍需要业务调用者解读。

## 怎么实现的

### 一个构造函数，就有两套路由与编解码

`DocumentProtocol` 持有`DocumentTypeManager`，可选择外部注入或从配置装载。它装载的 `Content`、`DocumentRouteSelector`、`Extern`、`MessageType`等策略名字可见于构造代码。工厂注册表按消息号查询解码器，不只是问“有办法解析这个版本吗”。构造时登记六版与八版两套工厂，版本八在代码中的常量是`8,310`，注释要求与 C++ 实现同调。一篇文章试图单侧新增枚举或误译消息号，跨进程就可能无法修复。

### 发送前处理的是业务，不是按桶名猜测

`ContentPolicy.getBucketId`按对象类别取文档号，从文档类型管理器所提供的桶 ID 工厂构造桶号；`PutDocumentMessage.getDocumentPut`含完整替换内容，更新消息取的是增量内容。当取不到正桶号，策略在`select`前就生成错误回执，而不是向所有分发器广播。`onPut`、`onUpdate`、`onRemove`在分发器中按各自的参数注入检查，未处理前的本地错误和重置也会结束顶层请求，没有转成普通写入回执。

### 路由目标错，回执先返回新事实

若缓存状态评估有结果，目标存在且能解析到服务名，就直接选择。若服务管理器查不到，或失败次数过高，会走随机候选。分发器收到不属于本状态的桶，`bounce_with_wrong_distribution`会构造一个含当前状态的回复，或在不同空间返回默认桶空间的状态，防止同一版本有多种衍生路线让客户端迷路。还没激活任何集群状态时，版本零不走假的全空状态，而返回`BUSY`。这区别对客户端很重要：前者可用作新的配置观察，后者只表示暂时不可服务。

### 退回的状态未必是全面配置

`handleWrongDistribution`会解析状态，低于所引用缓存的版本会按回滚迹象处理，而不是立刻盲信最新。版本不够新或连续次数达到阈值，会清缓存或计入失败。`updateCachedRoutingStateFromWrongDistribution`只在状态版本不低时更新`ClusterState`；如果分发器也返回一个与发送前相同的版本，`markReplyAsImmediateRetryIfNewStateObserved`把它转成稍后再试的标记。这清楚说明：是“发送的节点现在不想接”也可能返回正确布局，不是只要放错地址就一定能用新版本号修正。

### 某些错误不会污染失败分数

`shouldCountAsErrorForRandomSendTrigger`排除`ERROR_TEST_AND_SET_CONDITION_FAILED`与`ERROR_BUSY`：条件没匹配、短期争用是业务或流程中的正常答复，不能都解释成目标坏。其他一般错误才计入`persistentFailureChecker`。否则高频并发写入可能仅仅因为业务拒绝，就把健康分发器逐出候选，客户端也更难知道刚才究竟看到的是服务失败还是数据前置条件失败。

### 状态改变的路径不长，确认路径却较长

分发器接收文档动作后，先检查投递和参数，再准备各副本。以`PutOperation`为例：需要条件时先检查现有版本，不一致会走修复路径，然后按目标分发；找不到合适副本，或发送队列为空，直接报告不可连。还有一项关键保护：发送前见目标在待生效集群状态里已不可用，就回`BUSY`，不向已经要缺席的节点写新副本。它不能和“已经写完再下一轮”混为一谈。

### 副本能回应不是每台都一定等齐

`PutOperation`以 `PersistenceMessageTracker`管理多个响应，`start_direct_put_dispatch`在可用节点上列目标，对新建桶和新副本有初始化安排。分发器的回执是对本次操作的目标集合施加确认规则后的结果，不是拿一条 `PutDocumentMessage`回执就对应单一副本的应答。对操作者而言，某些情况下这台副本失败也可以提交，但应有后续修复；因而不得把它理解为所有目标都没出错，更不能理解为操作成功后不会再出现纠正动作。

### 副本解释更新，消息只表达意图

`UpdateDocumentMessage`装着`DocumentUpdate`的局部信息，实际内容节点仓库可能需与旧版合成，所以产生完整输入不能只靠消息内是否存在一个字段。局部数值、数组元素及映射项怎样生效，要回看``DocumentUpdate``为字段定义的赋值修饰符，不能用替换正文的语义替代。相应分发器实现分有阶段处理，条件未满足可在改变前拒绝，且`create_if_missing`有它自己的回执语义。删除、更新、替换共用“写入确认”的一层，却给人不同可观察结果：例如`RemoveOperation.on_completed_check_condition`在没有找到文档时回的是测试条件失败，而找到并匹配后清除条件才发送删除。后续修复或重复投递看到的实体可能变化，所以不能把请求中的条件当成自动版本锁。

### 删除也沿写入路径收集确认

不能把删除消息理解为向某台磁盘发“删这个标识”就结束。`RemoveOperation.onReceive`既要处理检查条件的中间结果，也会把副本回执交给同一个类型的追踪器；答复中的旧时间戳需要合并保留。待生效布局中目标可用性、写入前条件、发后仍在途的清理等都要一起考虑。`wasFound`是具体操作的答复信息，而顶层跟踪器及路由层最终给应用的回执，仍要消除错误与忽略回复等分支的影响。

### 查询编号和修改时间不是同一个东西

输入 `DocumentPut` 内文档确有名称和字段，但有的字段值由后续存储的状态合成，消息本身不会提前临时写出一份保存的完整文档来充当定义。是否存在文档、局部更新是否命中所寄字段，要看操作读取到的源状态与条件；在发出时，消息无法保证它们。另有一类`RemoveLocationMessage`只针对某桶内的指定位置发出移除请求，不是删整个文档的别名。调用者需要依据操作类别选中路由、字段语义与结果检验，不能只看成功布尔就认定删除、更新与替换等价。

### 时序：总线回执与业务语义各归各层

发送时看到的是 `WriteDocumentReply` 或先看到`WrongDistributionReply`。前者的顶层错误集决定总线可否按策略执行排程，`Resender.shouldRetry`检查全部错误都能重试才算通过，再按消息剩余时间判断是否排入重发；没有足够时间则给原动作标记超时，不新增响应。重试调度并没有给业务实体打唯一编号以抵消两次已生效的写入，这使“已经确认过的回执”和“没能确认的尝试”必须契约式地区别。

### 请求编号与集群版本不要混淆

错误码的分类、消息号与字节编码分组存在跨语言的对应关系。文档协议注释明确增加错误码时要检查 Java 与 C++ 两侧和`ErrorCodesTest`。这不是破坏路由状态的开关。集群状态版本来自内容集群广播，消息号恒定代表种类，重试次数是消息实例内的运行数据。在 排障时把三者混在一起，会很难判断一个“重试了两次”是否意味着集群布局变了、解码器换了，还是只是消息在预算内重发。

<figure class="wiki-viz" data-viz="vespa-documentprotocol-type-path-matrix" data-kind="matrix-grid" data-title="三类写消息经共同协议但各有前置条件"></figure>

## 一次操作里数据怎么变

### 从发送方到最后回执

一次替换操作先把文档实体放进 `PutDocumentMessage`，赋予条件或提议时间戳；状态化分发器在选择阶段可能加上新时间戳并规范化条件。随后的 `ContentPolicy.select`只认那个布局下的分发器目标：若已无合适目标就送回错误，不编造成功回执。发到候选后，分发器可能马上以`BUSY`或`WRONG_DISTRIBUTION`拒绝，也可能在本地准备好操作后把若干写入交给对应位置。若副本发回部分进展，只有 `PersistenceMessageTracker`达到当前动作允许的结果，发给上层的才是完成回执。

### 发生结果未知之后的重试

如果发送时间很长仍没有受理，消息可能进入重发；建议延迟被改写或重新排入队列。另一个场景是发到曾经正确的分发器时，本地状态变了，它回的是状态版本，随后策略更新缓存。再次选路时用的数据换了，但原消息的文档号、局部更新条件和重试次数仍是原来那个。发送方或策略无法说明已经写入的内容。因此，重试可以重新走一遍选择与写入；用户需要的操作不重复不等于每个网络调用至多执行一次。

### 条件缺失并不总以业务错误出现

代码对不同反馈的判定并非只分成败。删除或更新时，某个成功答复可能包含文档曾存在的信息；别处未发现文档的正常回执，仍可能伴随另一个已命中的副本。合并时优先保留这类结果更丰富的成功答复；如果出现真正执行错误或业务拒绝，则不能把它伪装为一条平凡成功。这个合并逻辑解释业务语义，和底层`Resender`只看所有错误能否重试的规则并不相同。它具体针对可识别的子路径分支，不是取消任意一类的错误码。

<figure class="wiki-viz" data-viz="vespa-documentprotocol-routing-fork" data-kind="flow-chart" data-title="从缓存状态选分发器失败后的分叉与回执"></figure>

## 关键取舍

### 用不可变消息定义业务请求

消息交给总线后，内部仍旧能被路由过程追踪；但请求正文不会因选择哪副本而改变其归档字段。选择逻辑通过额外视图和子路由处理。这样，同一发送意图可以被重选接收者，发送方还能辨识原始业务；代价是外层观察必须与业务正文区分。阻止写错副本的逻辑在重试之间可能更新状态，不会自动为你修好业务实体。

### 在路由层回送状态而不是让客户端不停试错

`WRONG_DISTRIBUTION`是一个正常可处理的流程回执，不应当被当成数据服务故障统一划为致命。它带上分发器采用的集群状态信息，让客户端修正路由。`clean cache`只在失败次数阈值或不可用之类的条件发生，所以它并非挑最新版本号的随意更新。`markReplyAsImmediateRetryIfNewStateObserved`把两轮版本作对照，表明相同版本仍拒绝时，可能只能等状态转换完成。

### 确认与幂等由操作与仓储定义

多副本处理有不同确认路径，也允许后续修复，所以并非要求所有可能目标都当场回执。`DocumentProtocol`不能替写操作定义跨重试的结果等价；同一个局部更新的多次合成未必结果相同。超过有效预算后报告`TIMEOUT`是有意义的，告诉调用者结果尚未确认。应用应当使用持久化标识与业务状态去判断是否重做，不应把任意错误都当“一定没有发生”。

### 不同的消息共用基础设施，保留不同字段

更新保留`create_if_missing`，替换可带`createIfNonExistent`并配合条件，删除保留是否找到过文档的标志。`UpdateDocumentReply`和 `RemoveDocumentReply`各推明确`wasFound`，而`PutDocumentReply`不需要用“曾找到过”来证明写入是否完成，它在回执编码上有相应内容，反序列化也应按类型读取。因此，统一重试只看传输层规则，不足以表达操作结果。

## 边界与常见误解

- **没有回执不代表副本没写入。** 连接断、处理未结束、策略暂不发送，都可让调用方还没收到顶层回复。真正的持久结果应由之后可验证的状态或其他幂等操作工具处理。
- **一次成功回执不是所有副本都回了“成功”。** 跟踪器在按规则收集所需确认，失败副本可能导致进一步修复；所以不能由“一次成功”推出存储层各处已经一致。
- **不是所有错误都能重试。** 先看 `Reply` 里全部错误，再让`RetryTransientErrorsPolicy.canRetry`分类；有不可重试项就不应盲做；条件失败、过载有特殊语义。网络客户端的自动或手工重试，不是这个协议保证一定会代做。
- **错误的目标可重路由，不意味着原目标没写完整文档。** 本例中策略先路由到分发器，并不是向另一个内容副本直接补发同一份文档；内容副本选择、读取目标和回执处理仍由分发器处理。最终也不能凭入口状态快照证明只有一处有效。
- **请求的兼容性不是由消息号唯一决定的。** `RoutableFactories60`与`RoutableFactories80`在不同版本中建立差异的原因应由对应工厂证实；本页只确认注册及读解码边界，不把两者当作可互相兼容的字节格式。
- **本页不主张已被否定的规则。** `DocumentProtocol`中的`ERROR_MESSAGE_IGNORED`及 `ReplyMerger`是合并规则，不是业务忽略一条用户拒绝的通用开关；`TEST_AND_SET_CONDITION_FAILED`与`BUSY`不计入触发随机分发，不等于客户端可自动无限重试。
- **内容确认与发布版本是不同事实。** 具体写入结果看操作对副本的回复，路由错误会带回集群状态信息；源码不会把任意一条成功回执自动当成集群控制器的状态版本更新。

## 源码落点

- [DocumentProtocol.java](D:/opensource-repos/vector/vespa/documentapi/src/main/java/com/yahoo/documentapi/messagebus/protocol/DocumentProtocol.java)：消息与回执编号、错误表、优先级、`merge`及版本化编解码注册。
- [ContentPolicy.java](D:/opensource-repos/vector/vespa/documentapi/src/main/java/com/yahoo/documentapi/messagebus/protocol/ContentPolicy.java)：`DistributorSelectionLogic`的`getTargetSpec`、`handleWrongDistribution`、`updateCachedRoutingStateFromWrongDistribution`、`select`与`merge`。
- [ReplyMerger.java](D:/opensource-repos/vector/vespa/documentapi/src/main/java/com/yahoo/documentapi/messagebus/protocol/ReplyMerger.java)：忽略型错误、成功候选和合并结果的选择。
- [resender.cpp](D:/opensource-repos/vector/vespa/messagebus/src/vespa/messagebus/routing/resender.cpp)：`shouldRetry`、`scheduleRetry`与时间预算下的重发。
- [ExternalOperationHandler.java](D:/opensource-repos/vector/vespa/storage/src/vespa/storage/distributor/externaloperationhandler.cpp)：错误回复、状态未激活、转换期间的握手与三个写入口的差异。
- [PutOperation.java](D:/opensource-repos/vector/vespa/storage/src/vespa/storage/distributor/operations/external/putoperation.cpp)：快速写入任务、目标制定与回执追踪。
- [RemoveOperation.java](D:/opensource-repos/vector/vespa/storage/src/vespa/storage/distributor/operations/external/removeoperation.cpp)：条件检查后分配删除、来自副本的旧时间戳与回复追踪。

## 参考

- [Vespa 文档 API](https://docs.vespa.ai/en/reference/document-json-format.html)：文档格式，用于对照替换和局部更新的输入。
- [Vespa 更新与条件操作](https://docs.vespa.ai/en/writing-to-vespa.html)：面向应用的写入约束；实现仍以此处代码为准。
- [Vespa 分发服务](https://docs.vespa.ai/en/content/content.html)：理解分发器、内容存储与集群架构的背景。

## 与主核 / AI 的关系

主核若接受向量写入和删除，最容易遗漏的不是请求序列化，而是“何时提交、失败要不要重发、另一个版本是否会覆盖它”。Vespa 把三层分开：协议决定类别与路由，分发器识别哪些副本回执和哪些业务条件，内容节点处理持久数据。这对向量索引的可重复导入很有启发：片级别的变更不能只靠同一网络消息重发保证一致，还要有每次写入的业务身份、版本或条件，明确读者何时才认为新向量可见。AI 管线在把新文本或嵌入模型更新送入在线索引时，也应把模型版本变化当作写操作，而不是只换查询端的参数；替换和局部更新已有不同的有效条件，不能靠一个全网翻新触发器寄托给重试策略。
