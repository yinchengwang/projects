---
project: vespa
feature: document-db-reconfig
title: 文档库重配置：先备新组件，再在写线程完成切换
page_type: feature
schema_version: 2
refs:
  - path: searchcore/src/vespa/searchcore/proton/server/document_db_reconfig.h
    symbols: [DocumentDBReconfig, _start_time, _ready_reconfig, _not_ready_reconfig]
  - path: searchcore/src/vespa/searchcore/proton/server/reconfig_params.cpp
    symbols: [ReconfigParams, configHasChanged, shouldMatchersChange, shouldAttributeManagerChange, shouldSummaryManagerChange, shouldSubDbsChange]
  - path: searchcore/src/vespa/searchcore/proton/server/documentdb.cpp
    symbols: [DocumentDB, prepare_reconfig, performReconfig, applySubDBConfig, applyConfig, reconfigure, syncFeedView, setActiveConfig]
  - path: searchcore/src/vespa/searchcore/proton/server/documentsubdbcollection.cpp
    symbols: [DocumentSubDBCollection, prepare_reconfig, complete_prepare_reconfig, applyConfig]
  - path: searchcore/src/vespa/searchcore/proton/server/document_subdb_reconfig.cpp
    symbols: [DocumentSubDBReconfig, set_attribute_manager_reconfig, complete]
  - path: searchcore/src/vespa/searchcore/proton/server/searchable_doc_subdb_configurer.cpp
    symbols: [SearchableDocSubDBConfigurer, prepare_reconfig, reconfigure, createMatchers, reconfigureSearchView, reconfigureFeedView]
  - path: searchcore/src/vespa/searchcore/proton/attribute/attributemanager.cpp
    symbols: [AttributeManager, prepare_create, transferExistingAttributes, addInitializedAttributes]
  - path: searchcore/src/vespa/searchcore/proton/attribute/attribute_manager_reconfig.cpp
    symbols: [AttributeManagerReconfig, create]
  - path: searchcore/src/vespa/searchcore/proton/docsummary/summarymanager.cpp
    symbols: [SummaryManager, createSummarySetup]
---

# 文档库重配置：先备新组件，再在写线程完成切换

## 先讲个场景

设想一位工程师调整检索服务里的排序表达式，同时另一个团队在改字段的摘要配置。配置已经抵达节点，文档还在持续写入，查询也没有停。这时并不适合把准备新对象、等待文档数据和接管写入揉成一段前后台共享的流程。旧查询仍引用旧的匹配对象，新配置已经开始准备新对象；区别在于新的匹配或查询方案可能先被建出，却还不能立刻接管旧服务。旧配置仍可服务正在使用的事务，新方案保留在准备结果里等待提交边界；必须经过这一步，才能让新的 lookup 和文档写入依赖对准同一次重配置。

`DocumentDBReconfig` 所代表的设计把这三件事拆开：准备工作有返回对象，完成准备工作有明确的 LID 上限和提交序号，应用才替换活动组件。理解这种分工比记住“热更新”三个字有用。源码里的准备和替换并不是数据库事务，也没有让所有变更立即生效的承诺。

<figure class="wiki-viz" data-viz="vespa-reconfig-switch-sequence" data-kind="sequence-diagram" data-title="Proton 准备、补全和应用三个阶段的时序"></figure>

## 一句话职责

把配置比较转为按组件、按子库的准备任务；利用一个跨阶段存活的重配置对象承接待替换组件，在 `DocumentDB` 主执行线程完成提交后应用。它协调组件生命周期和可见性，不自行生成 schema，也不把配置升级写成一个无条件接受的新版本。

## 机制是什么

### 准备返回一件有主的对象，而非直接改活动视图

`DocumentDB::reconfigure` 在调用线程先保存待应用配置，读取活动配置并调用 `prepare_reconfig`。后者将新旧配置交给 `compare`，构造 `ReconfigParams`，再向子库集合要准备结果。`DocumentSubDBCollection::prepare_reconfig` 分别处理 ready 与 not-ready 子库，并把两个 `DocumentSubDBReconfig` 和准备开始时刻装进 `DocumentDBReconfig`。

准备结果里保存旧对象、新对象，以及还未完成的初始化器。可搜索子库由 `SearchableDocSubDBConfigurer` 读取旧 `_searchView` 的匹配器和属性管理器；若配置要求换匹配器，就调用 `createMatchers`。它依据新 schema、排序 profile、常量、表达式和模型构造新的 `Matchers`，为各 profile 建 `Matcher`。属性管理器则交给旧对象 `prepare_create`，留下的只是 `IAttributeManagerReconfig`，并不是一份已完成替换的管理器。

### 准备工作与写线程之间隔着一次提交

准备完成后，`reconfigure` 把新快照以及准备对象的所有权交给 `DocumentDB` 主执行线程，执行 `performReconfig`。注意：不是主线程接上调用线程就自动获得一个一致的新库。`applyConfig` 还先在 `_configMutex` 下比较活动配置，并视事务日志回放条件保存可回放配置、插入 `NewConfigOperation` 一类记录；接着 `forceCommitAndWait` 等前置提交完成。配置 fast-access 方面可能变化时，它还会 `killJobs`，避免维护任务跨边界持续推进。这里只终止已启动的维护任务，不是停止全部查询或把所有数据重新刷到磁盘。维护任务被停止后，应用阶段会按新的维护配置重建其访问参数。

提交之后的 `complete_prepare_reconfig` 要等真正的主线程上下文。ready 与 not-ready 分别补全，集合级封装再把 `serialNum` 传到 `DocumentSubDBReconfig::complete`。只有当属性管理器重配置存在时，才调用其 `create`。这个调用才把 `AttributeManagerReconfig` 中保存的初始化结果合入新管理器，并把新管理器挂在待应用对象上。此前虽能成功返回准备对象，也还不能认为新属性已经领到了当前上限。

### LID 上限由补全时给出，准备时只能先作规划

`AttributeManager::prepare_create` 一边构建新管理器，一边建 `SequentialAttributesInitializer`，后者的初始化结果留在重配置对象中。`addInitializedAttributes` 随后消费这些结果：未从磁盘加载、创建序号为零的空属性会被 `padAttribute`，然后设 `createSerialNum`；之后注册已拿到的属性。于是准备对象能跨阶段存活，而真正填充尺寸的依据是完成准备的 LID 上限和串行号。

准备阶段虽然也要 LID 上限来规划属性规格，`complete` 用的并不是一份写死后可任意替代的容量快照。对刚新增的空属性，它要当前 `docid_limit`。同名且类型匹配的已有属性和新增属性不是一种情况：`transferExistingAttributes` 从旧管理器找到向量后交给新管理器，并通过相应写线程执行器调用 `update_config`。因此，新建管理器和新建底层属性之间不能画等号。对参数变化而仍保留的属性，这里说的“更新”也不是把全部内容重新拷贝一遍；哪些属性和数据由重处理改变，又是下一层的问题。

### 应用先检查该换谁，必要变化可以一起带出

可搜索子库在 `reconfigure` 里按准备结果定分支：新匹配器存在且与旧对象有差别，就要重组 `MatchView`；新属性管理器存在，不仅影响匹配视图，还要新建 `AttributeWriter`，并通知 `IDocumentDBReferenceResolver` 处理 imported attributes，再创建属性重处理所需初始化器。只有 `shouldAttributeWriterChange` 为真、属性管理器却没换时，可以沿用原管理器再装配一个 writer。所以 `ReconfigParams` 的命名不是要求按名字逐项立即换对象，准备对象会再判断是否确实带来了新对象。摘要和视图也要分别处理：匹配器的替换与已经生成的 `SummarySetup` 是不同层次，只有摘要配置、属性管理器或相关 schema 条件成立时才另建摘要装配。

摘要条件要求变化或属性管理器改变时，`SummaryManager::createSummarySetup` 重建 `SummarySetup`；`SearchableDocSubDBConfigurer` 用它生成新 `SearchView`。创建前先 `CompileCache::wait_pending`，避免首次查询在首次建立排序程序时等待这里相关的表达式编译。这个等待并没有要求重新编译全部表达式，也不能推出任意查询仍会被阻塞。各新对象分别通过持有器写入，后续的 `syncFeedView` 才让新的 feed view 成为 DocumentDB 向 feed 和检索入口发布的活动视图。

### 配置快照和结构更新不是同一个时间点

主执行路径上先沿用 `syncFeedView` 发布新的写入视图，之后再处理 IndexManager 条件、设置活动配置，并让 `_writeFilter` 拿到新的维护过滤参数；最后按需调用 `pruneRemovedFields`。`setActiveConfig` 写 `_activeConfigSnapshot` 并唤醒 `_configCV`，这是等待方观察配置世代变化的同步点，不等于代码字段变化在该行前毫无依赖。`_configMutex` 也没有在整个提交和应用过程中一直锁住；持续持锁会让读活动配置的控制路径失去并发性。

这还解释为什么直接讲“切换瞬间更换了一个全局指针，等于所有查询都原子 seeing 新库”不准确。代码用持有器和新旧引用隔离更新，主线程串起重要状态变化，却仍有多个应用点和重处理任务。新 feed view 使用某组依赖，不意味着此前已经发出的查询会倒回重执行；也不能只看 `_activeConfigSnapshot` 的更新时刻证明所有旧引用已经释放。相关对象仍可能由已创建的查询、清理任务或批次继续持有。原子性应从每次通过本层取得和使用的对象理解，而不是把所有存储组件塞进一笔全局事务。

## 数据结构长什么样

### `DocumentDBReconfig` 是跨阶段的准备单

| 成员 | 类型与作用 | 不能从名字推出的保证 |
|---|---|---|
| `_start_time` | `vespalib::steady_time`，记录准备起点 | 是耗时诊断材料，不是版本号，也不决定是否应用 |
| `_ready_reconfig` | `unique_ptr<DocumentSubDBReconfig>`，ready 子库的准备结果 | ready 是角色名称，不是已完成上线的另一份数据库 |
| `_not_ready_reconfig` | 同类型，not-ready 子库的准备结果 | 补全时会分别经过其角色对应的调用路径 |
| `ready_reconfig` / `not_ready_reconfig` | 返回上述对象的引用 | 函数的可变版本不复制一份容器给调用者 |

集合把这些对象返回给 DocumentDB；这个普通类里真正跨准备、补全和应用两次调用存活的是准备结果，不是活动配置本身。ready 内使用安排可以包含新 `Matchers` 和新的属性管理器，旧值也保留，因为应用前必须比较是否真的变了。

### `DocumentSubDBReconfig` 中三种对象各司其职

`_old_matchers` 与 `_new_matchers` 都用 `shared_ptr<Matchers>`；各自还有 `_old_attribute_manager` 与 `_new_attribute_manager`。`_attribute_manager_reconfig` 是 `unique_ptr<IAttributeManagerReconfig>`。三个异常容易在这里出现：新匹配器的赋值不会替你换属性管理器；属性重配置器在补全前不等于新属性管理器；指针不像新旧快照的世代号那样能表示具体变更种类。

`complete(uint32_t docid_limit, search::SerialNum serial_num)` 的实质是先向初始化器要已完成的新属性管理器，把它赋给 `_new_attribute_manager`，再清掉初始化器。没有属性重配置时这个成员为空，可以重复不发生新创建；有重配置器时 `create` 又用 `std::move(_mgr)` 返回内部持有的共享指针。调用后不能把原重配置器当作能再次导出独立管理器。

### `ReconfigParams` 是一种柜台的指示牌

`ReconfigParams` 只有一个 `_res` 字段，指向比较结果副本。这里值本身持有结果，引用的是本对象内的该结果，不是另存一份全局变更表；各 `should…` 是细粒度条件而不是独立开关。比较结果中即使一项为假，其他字段仍可能通过逻辑或把它带入较大范围的组件重建条件。例如 `shouldSubDbsChange` 对匹配、属性、摘要、存储、刷盘等若干条件取或，还包括文档类型仓库和文档类型变更。`shouldMatchersChange` 包括排序 profile、排序常量、排序表达式、ONNX 模型变化，或 `shouldSchemaChange`。`configHasChanged` 又覆盖这些以及索引 schema、维护和分配配置等。读这个类时应看哪些标志会汇入哪个组件，不能认为每新建一个配置对象就新建全部子库。

## 怎么实现的

### 把“改了什么”归类在重建之前

`DocumentDBConfig::compare` 给 `ReconfigParams` 提供字段比较结果。控制层只针对不同配置需求作分叉；准备器把比较结果翻成对旧对象的查询、对新配置的读取和对具体新组件的生成。这样 schema 与排序族都把新结构交给相当的经验才能确定的使用方，而不是让所有子库无条件按新对象重建。比如：排序配置改变可能只需要刷新匹配对象和相应视图；属性分配或导入字段变化会命中属性管理器分支。是否真的改变，还要经过 prepare 时的对象判断。

### 重配置结果一并保留旧引用

`DocumentSubDBReconfig` 构造时，新旧管理器和新旧匹配器从同一个传入实例起步。若准备没有构造替代属性管理器，管理器对比为空；若 prepare 构造了新管理器，就保存新值供后续比较。这个约定也出现在配置器的急改装配中：它先建 writer，再搭建新的 feed view，然后给重处理初始化器分别传入新、旧管理器与各自 schema。旧管理器仍然是合法的参照，不能因为字典里已有一个新管理器就先行析构它，更不应假定凭新管理器能找回已撤销字段。

### 重建 view 的做法是复用依赖，另接新契约

`reconfigureFeedView` 取当前 view，再构造装载了新的 schema、文档类型仓库、writer 以及相应依赖的 `FastAccessFeedView` 或 `SearchableFeedView`。元数据存储、事务写服务、未提交 LID 追踪器一类依赖继续引用，文档存储并非每次都要被复制；重组的是这一层视图将要使用的依赖组合。`reconfigureSearchView` 复用摘要装配，装入新的 `MatchView`，以 `MatchView` 给出 matchers、index searchable 和属性管理器的关联。查询蓝图和打分实现所在索引未被整库重建，就不能断言向量索引也随表达式改写而重建。

### 新配置还要定义旧数据怎样跟上

`SearchableDocSubDBConfigurer::reconfigure` 由属性管理器的新旧对及文档类型、索引 schema 差异建立 `AttributeReprocessingInitializer`；由它产生的任务进入集合中的 `_reprocessingRunner`。有任务时，`FastAccessDocSubDB` 可以把它们交作 `IReprocessingTask::SP`。`DocumentSubDBCollection::applyConfig` 先把 ready、not-ready 子库返回的任务加入重处理队伍，最后才为 removed 角色按同样返回约定取得需要应用的对象，加入其他任务。

这里的重处理不同于普通 feed：它依据重配置初始化的差异决定哪些属性需要改写。文档库会在适用状态运行该任务，并在完成后继续在线准备。这条路径不应解释成每次配置来一次就全量扫描全部文档，也不能理解为同步修改了所有旧值。需要重整归档时，必须把负责决定差异的初始化器、保存差异任务和实际运行条件一并核对。

### 收集配置事实与发起交换各有责任方

`applyConfig` 是对外协调点，`applySubDBConfig` 建 `DocumentDBReferenceResolver`，把新、旧文档类型、新导入字段配置、引用计数和字段写服务交给子库集合。后面的集合把负责写入和检索的组件切换交给配置器，结合 resolver 决定 imported attributes 的引用连接。主层不会逐个属性寻找其来源，也不会替 `SummarySetup` 排列依赖。具体负责创建视图、复用已有向量、整理重处理差异的分工，使一次跨多子库的应用仍有相对集中的协调点。

### 准备好这一份子库产物，另一个已经完整了吗

`DocumentDBReconfig` 主要列出 ready 与 not-ready 的准备结果；`DocumentSubDBCollection::applyConfig` 对 removed 子库另行调用 `prepare_reconfig`。因此，整个应用在这里并不是只用一份先得的结果就能解释所有角色。移除角色的准备发生在应用过程中，却同样先要结果，再应用，再释放该局部结果。不必把这个时机差猜测为某个任意固定延迟；可直接核验的是三条子库角色的装配顺序与对象持有范围。

### 正常在线、启动重放和关闭都有不同入口

在线收到配置的路径会保存待应用快照并进入 `performReconfig`，调用者等待活动配置达到目标世代。启动和回放路径并不邀请客户端先实时更新：`enterApplyLiveConfigState` 取待应用快照，按启动状态重新准备并走应用；`replayConfig` 先读取历史配置，再经 `DocumentDBConfigScout` 与当前待配置相关部分合并，并经过 `makeReplayConfig` 挑出适用字段，最后准备和应用到当时的省略可选参数与串行号上。两条路都汇入同一个准备—提交—应用骨架，但不该把历史回放理解成每个旧请求又把在线客户端配置整体推一遍。

### 请求不能生存的存储形态，不能在热路径硬塞进去

`DocumentDB::reconfigure` 备出的快照先经 `makeDelayedAttributeAspectConfig` 与原活动配置处理延迟属性方面。`applyConfig` 在相应标志成立时设置 `DDBState::ConfigState::NEED_RESTART`；状态报告也能看到正在延迟的方面变化。这样的配置可以保留进快照和待重建组件，却不能把它描述为依赖重启的新存储形态已经被原地改成新格式。对索引、字段新增和普通排序参数也应按实际分支区分，而不是把 `NEED_RESTART` 当成所有热更新的统一答案。

## 一次操作里数据怎么变

以下把运行在线服务时的一份排序配置更新拆成三段。A 是原配置和旧对象，B 是新配置和准备对象，C 是应用后由新持有器观察到的组合；这不是对内存地址或所有并发读者时刻的承诺。

1. **只读旧库，留下 B。** `reconfigure` 在准备前保存 `pending` 与新版本 A→B；随后 `prepare_reconfig` 基于活动 A 比较。排序配置走到 `shouldMatchersChange`，配置器从新配置生成匹配器，持有旧、新两类指针。共享的 summary 重配置对象和两个子库的重配置对象在当前调用的局部，准备一返回，被保留的是其重配置内容。
2. **旧库整理提交线。** `performReconfig` 在提交后的 handler 上等主线程前置提交；必要时先记录新配置，避免它应用后才以其他方式插进日志。`sync` 和 `forceCommitAndWait` 给出的滑动边界使新接收序列与补全复制的序号有所区分；这里没有把 `save_config` 为 false 的分支硬写成也新增一条配置记录。
3. **从计划到可用物。** 补全取该序号和 LID 上限，有条件地完成属性管理器建立，匹配器可能已经在 B 中存在。应用阶段再把 `Matchers` 与已有索引搜索对象、属性管理器组成 `MatchView`，必要时也建摘要装配；新视图替换持有器的内容，最后 `syncFeedView` 把 DocumentDB 这一层的 feed view 发出去。尚未被可回溯查询踢出的旧对象，由旧引用继续保全。
4. **把可见配置与整理工作耦合。** 应用更新快照和等待方看到的世代；若有可执行重处理任务，并不以存在任务就宣布已完成。`killJobs` 停的是现有维护工作，重处理的差异收集与执行又是另一条可观察的路径。写入线程在应用之前还必须先收到完成准备的边界；新接收文档、已提交的序列和被纳入同一处理的旧数据不是同一个观察单位。`pruneRemovedFields` 也要看重处理队伍是否为空。由此，一个工具可以同时观测到活动配置世代、检索视图、持久记录和剩余任务，分别说明各自进度；这些事实不能只用一个布尔值“新库已切换”表示。

<figure class="wiki-viz" data-viz="vespa-reconfig-package-diff" data-kind="state-diff" data-title="配置变化的计划对象与实际替换的区别"></figure>

## 关键取舍

### 选择传播新装配，而不是每次复制数据库

旧索引和文档存储是昂贵状态；新配置一般只需要具有新契约的依赖和视图。复用已有属性及可搜索对象，配合替换持有器，能限制大量无关数据的复制。代价是对象存活期变复杂：旧 view、旧管理器和已经存在的查询引用可能在边界外继续被访问，不能以持有器指向新对象推断旧内存立刻回收。

### 选择显式的完成边界，而不是等任意一次读到时重建

准备阶段在别处构造可复用的对象，主线程将 LID 边界和序号一并参与最后补全，必要时清掉旧维护任务。这让昂贵建构不必都挤在写线程，又不会忽略写线程掌握的实时上限。代价是准备好不等于申请者可以立刻返回，也不支持拿同一份旧上限无限次改动，更不能靠这个步骤解决所有类型演化。

### 保留局部失败的安全边界，但别冒充自动回滚

本地准备、补全和持有器更新并不像一个事务管理器那样提供公开的“换人失败就自动恢复整库”。若准备过程中一个必须对象无法建立、或有检查失败，当前这份应用拿不到成立的新产品，多数应用点之前也可能已发生提交或保存。不能写成“应用一半失败，旧库必然完全没变化”，也不能把 `reconfigure` 的 `CHECK(_state->getAllowReconfig())` 失败包装成平静的降级分支。

<figure class="wiki-viz" data-viz="vespa-reconfig-failure-fork" data-kind="flow-chart" data-title="准备成功并非一切失败回滚的保证"></figure>

## 边界与常见误解

**误解一：新 `DocumentDBReconfig` 等于一个切换中的混合子库。** 结果主要保管待应用组件，新旧搞清后，才在受控执行环境把应用结合到 DocumentDB 和子库的视图中。只看到持有器变旧就认为任何已经排出的查询能读到半份新属性，是把不同生命周期强行压成同一读屏障。

**误解二：只有参数改变才准备组件；结构变了直接新建整个库。** 两张图的边界都由配置比较和配置器决定。参数一样，不代表配置变更没来；参数变化，不代表属性或索引必须新建。同名同类型向量可转交新管理器，类型不匹配也要从初始化分支看。

**误解三：配置被接受就能处理所有历史文档。** 这里承接的是新配置的可用组件和需要重处理的入口。可 postpone 的属性方面仍可能要求重启，正在跑的任务或 future 状态也不是配置切换的替代品。若需判断长期补全是否结束，应检查对应处理任务的结果，而不是只看活动配置世代。

**误解四：没有全量图、没有索引证明就不是查询原子性。** 此处关注视图、配置和相关持布边界的变更，不宣称建立了某个数据库事务或全局 MVCC 粒度。它利用了所有权、明确的上下文和对外可见的活动装配；在其他层中如何回收使用中的对象，要另查。

## 源码落点

- [ReconfigParams 源码](<D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/reconfig_params.cpp>) 给比较标志到组件需求的映射；[SearchableDocSubDBConfigurer 源码](<D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/searchable_doc_subdb_configurer.cpp>) 真正选分支并创建视图与重处理初始化器。
- [DocumentDB 源码](<D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/documentdb.cpp>) 的 `reconfigure`、`applyConfig`、`syncFeedView` 串起待应用配置、提交点和组件发布；它也是重新检查配置而非只认请求的一个位置。
- [DocumentDBReconfig 源码](<D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/document_db_reconfig.h>) 标出三个步骤；[DocumentSubDBReconfig 源码](<D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/document_subdb_reconfig.cpp>) 给出完成初始化时的对象转换。[AttributeManagerReconfig 源码](<D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/attribute/attribute_manager_reconfig.cpp>) 缩小到真正合并初始化结果的入口。
- [AttributeManager 源码](<D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/attribute/attributemanager.cpp>) 和 [SummaryManager 源码](<D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/docsummary/summarymanager.cpp>) 负责装配已有引用或提供摘要句柄；没有这些下层入口，就不能靠上层类名证明已有数据被重建。

## 参考

- [DocumentDB｜文档数据库与子数据库组织](f72-document-db.md)
- [IndexManager：内存段与磁盘段的统一管理](f73-index-manager.md)
- [Vespa Proton 总览](https://docs.vespa.ai/en/proton.html) 与 [Vespa schema 参考](https://docs.vespa.ai/en/reference/schema-reference.html)：了解文档库运行语境，组件代号仍以本页源码为准。
- [DocumentDBReconfig 源码](<D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/document_db_reconfig.h>)；[SearchableDocSubDBConfigurer 源码](<D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/searchable_doc_subdb_configurer.cpp>)。

## 与主核 / AI 的关系

这类机制值得借鉴的是“准备好、提交边界、发布”分开；不是照搬一个重配置类就获得可热升级的向量库。主核若做在线加索引，同样应明确新结构何时接收新写入，旧查询怎样保住旧引用，以及在变更中掉线的新写入如何被捕获。对需要持续回答的智能检索服务，返回的“索引已可搜”应是实际状态，不能把配置快照已更新当作所有历史文档已适用新模型。把 generation 与重处理结果同时可见，比一个笼统的 ready 标志更利于运维判断。
