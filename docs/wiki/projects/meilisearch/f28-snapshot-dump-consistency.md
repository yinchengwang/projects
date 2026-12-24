---
project: meilisearch
feature: snapshot-dump-consistency
title: "快照与转储的一致性：LMDB 副本、源文件追加、Dump 分区与重建入口"
page_type: feature
schema_version: 2
refs:
  - path: crates/index-scheduler/src/scheduler/process_snapshot_creation.rs
    symbols: [process_snapshot, process_snapshots_to_disk, remove_tasks, UPDATE_FILES_DIR_NAME, IndexScheduler]
  - path: crates/index-scheduler/src/scheduler/process_dump_creation.rs
    symbols: [process_dump_creation, IndexScheduler]
  - path: crates/meilisearch/src/routes/snapshot.rs
    symbols: [create_snapshot, SnapshotApi]
  - path: crates/meilisearch/src/routes/dump.rs
    symbols: [create_dump, DumpApi]
  - path: crates/meilisearch/src/lib.rs
    symbols: [is_empty_db, check_version, open_or_create_database_unchecked, import_dump, setup_meilisearch]
  - path: crates/dump/src/writer.rs
    symbols: [DumpWriter, KeyWriter, IndexWriter, TaskWriter, BatchWriter, UpdateFile, persist_to, push_document]
  - path: crates/dump/src/reader/mod.rs
    symbols: [DumpReader, DumpReader::open, DumpIndexReader]
  - path: crates/dump/src/reader/v6/mod.rs
    symbols: [V6Reader, V6IndexReader, patch_embedders]
  - path: crates/meilisearch-types/src/tasks/mod.rs
    symbols: [DumpCreation, SnapshotCreation, Dump]
---

# 快照与转储的一致性

## 先讲个场景

升级或搬机器前，团队想为搜索服务备份文档与原权限，又不希望停掉所有查询，于是选了快照。后来需要跨版本导出材料，又从相近数据生成 Dump；这两种任务可能被同一套异步队列处理。一个请求只返回任务号，之后哪些文件可恢复、哪些内容已经用于检索，要靠各自的记录判断。若把两者当同一种复制，容易把旧存储副本、可重新索引的材料和外部模型使用的内容混为一谈；进程成功也不能证明模型已使用新资料。尤其内存中的文档、缓存和上游的向量都可能不同，必须拿备份内容和恢复后的真实查询逐一核对。

快照只决定本地副本的结构和可信来源，不保证外部模型或客户端在某个时钟点同步；这些消费者另有各自的任务、版本与验证。

## 一句话职责

快照任务通过 `process_snapshots_to_disk` 在临时目录整理任务库副本、待办文件、索引与认证环境的压缩副本，发布 tar.gz，随后使它自己的任务报告成功。转储任务 `process_dump_creation` 用 `DumpWriter` 逐区写元数据、任务、批次、文档与设置，外部嵌入向量另行注入，最后由 `import_dump` 按支持版本转换并重建索引，最后纳入任务和批次。

## 机制是什么

### 快照用只读副本，不用停写来保所有区全为同一时刻

<figure class="wiki-viz" data-viz="meilisearch-g03-snapshot-staging" data-kind="flow-chart" data-title="快照分阶段复制、追加任务文件并发布归档"></figure>

`SnapshotApi` 的 POST 创建动作实际登记 `KindWithContent::SnapshotCreation`，返回 202 与 `SummarizedTaskView`，表示已接收处理任务；读到归档还得查任务成功并确认路径版本。处理由调度器运行，`process_snapshot` 按 `s3_snapshot_options` 选择分支；本页展开磁盘路径的 `process_snapshots_to_disk`，并不把两条分支等同。

本机方法先保存版本文件，再对 scheduler 的主 LMDB 环境做 compaction 式的副本，并在该副本里删除当前快照任务自身；这发生在临时快照内，不应与源任务表的状态混淆。接下来再开读取窗口，查到 `Enqueued` 任务，把文件中仍有 `content_uuid` 的关联导入文件按 UUID 复制。代码解释了窗口间隔的意图偏向多带可恢复的文件，并不宣称之前所有新任务的输入都已含有。然后依次复制各索引与认证环境的存储文件，不制作动态搜索图或在线缓存作为额外结构。

这些选择提供一种不必冻结所有索引活动的备份方式：每个 LMDB 副本可按自己的只读事务获得文件，额外文件读在另一个窗口。`copy_to_path` 的压缩和当前处理代码之间的衔接也影响前后一组材料是否同一剪辑，不能把整次任务开始后产生的任何写入必然算进或必然排除。文件夹内的副本是恢复所需各部件及任务表，而非默认涵盖全部网络外部动作或浮动磁盘内容。

### 已取的状态、后续文件与原任务结束不同

任务库副本里删除当前快照任务，目的在于新实例读取时不再重复请求做一次快照。这个处理并不是让源系统收到成功事件，也不表示检查过外部缓存。源码对两次读取之间为什么仍可复制相关文件给出了解释：任务处理是同步的，该间隔内可删的已完成更新文件不会因此突然少掉。需要哪些待办文件仍要结合实际快照读取，而不能把注释理解成所有状态都无时间差。

索引和认证资料引用被复制的目录，文件应由恢复流程打开。压缩流先写同目录临时文件，再持久化为最终目标名，然后将它标为只读，Unix 还另设权限位。这不会自动保护从归档提取出的可读内容。归档成功以后回 `tick` 写任务最终结果，是另一个保存点；请求返回成功与文件可用应分别验证。

### Dump 是进程内重建材料，不是快照的压缩改名

<figure class="wiki-viz" data-viz="meilisearch-g03-dump-layout" data-kind="struct-layout" data-title="DumpWriter 的分区、文本或队列材料和格式版本"></figure>

`process_dump_creation` 建 `DumpWriter::new(instance_uid)`，写入版本和 dump 日期，密钥由任务携带的列表写入 JSON 行，聊天补全配置等另写。读窗口纳入 key、settings、features，环境及队列记录用同一读取过程获取，不是把每个对象确定地都复制进同一事务。导出文档时，流程检查已存的嵌入向量名与内容，重新组成供导出的结构；若带片段，它将相应 regenerate 写成 false，以免在导入恢复时按用户提供值重新生成。注释明确这是转储格式和旧行为相关的处理，不能代替独立评估应携带哪些向量配置。

其中 `must_stop_processing` 用于让转储在检查中止条件时返回 `AbortedTask`，这是调度器内可观察的取消路径。并发工作或外部模型调用是否具有相同的不可选中性，要另外验证。读方法对当前 V6 可按区域打开；较旧格式经转换器，不是直接当同名旧页读取。`DumpWriter` 中 `persist_to` 把临时内容压 tar+gzip、写目标、flush 后退出。创建任务在归档写入后才赋予成功与具体 `dump_uid`，而在转储过程中的那份任务记录被改成镜像里的已成功样式，这一临时表示不应被外部看到当已经生成完毕。

### 导入会重新算索引，原有执行次数与恢复输入分属两层

<figure class="wiki-viz" data-viz="meilisearch-g03-dump-import-layers" data-kind="flow-chart" data-title="空库入口、版本读取、重建索引和最后纳管批次"></figure>

`setup_meilisearch` 在导入前通过 `is_empty_db` 判断目录状态；非空通常是实际文件，拒绝被恢复选项直接替换，要沿用已有库时还有忽略导入的独立分支。快照分支也检查导入路径存在与否，不是每次都给恢复路径开绿灯。对空库的 Dump 路径，仓库使用无版本先验的打开函数、`OnFailure::RemoveDb` 与失败后的目录清理逻辑。对于快照直接解包路径，其恢复后打开和文件存在条件也有自己的走向，不能把 Dump 的分区重建方式套上去。

`import_dump` 由 `DumpReader::open` 读入，Gzip 解包进临时目录，从 `metadata.json` 的版本进入兼容链。它按各区分别处理身份、webhooks、keys、chat 设置、网络等，创建 raw index，写入原始主键与设置，按文档输入重新送入 indexer，再写索引环境提交。代码中有 `MustStopProcessing::default()` 与进度，这不等同在线调度器允许任意 abort；同路径也有导入自身遇到文档错误的返回。最后才导入批与任务，并用 `register_dumped_task().finish()` 收束导入任务队列，注释明说必须在索引导入后，否则调度器可能开始处理尚未就绪的源输入。

版本兼容处理不只看一个数据库版本字段即可；版本文件检查与自动原地升级也有自己的限制。Dump Reader 的 `V1..V5` 能沿显式转换链到当前，并不表示任意旧版本都能打开、任意未来版本可被反向导入。一个 dump 版本是内容格式，服务器软件版本及 dump 原始日期另存，不能只从 `V3`/`V6` 标签猜测脚本或者密钥布局并未变化。

## 数据结构长什么样

### 快照目录里的内容各属数据库

本机快照由 `process_snapshots_to_disk` 逐区形成。版本文件 `VERSION_FILE_NAME` 指定它所属的预期数据库版本，任务状态库的副本另置于 `tasks`，已注册用户名下的索引名称映射到 UUID 而目录为 `indexes/<uuid>`，认证环境另存 `auth`。`UPDATE_FILES_DIR_NAME` 的目录存尚未处理的关联更新文件；任务里若还保留一个 `content_uuid`，对应文件不是数据库只读页自动顺带包含的那一类，需要额外复制。

LMDB 文件是按页安排的数据库内容，与直接逐文档打印的 JSONL 相区别。用 compaction 的复制函数生成更紧凑的存储版式，依然依靠相应的数据库读取器。快照抽取的索引目录，文档、主键、settings 及向量索引等内部保存数据有文件内的表达；外部服务调用和进程当前状态不在一个文件夹。`remove_tasks` 对快照中的任务表和多个倒排集合同时删除创建任务；读取后其任务号不出现，而源当前数据库中仍可见。

### Dump 记录文字、原始来源材料与版本

`DumpWriter` 的元数据是 `dump_version`、`db_version`、`dump_date`。每个区域的 Writer 让其 `flush` 或 `persist_to` 收到全部写出，`TaskWriter` 在 `tasks/queue.jsonl` 里逐行写任务及 `tasks/update_files/<uid>.jsonl`，`BatchWriter` 写 `batches/queue.jsonl`，`IndexWriter` 提供文档、设置和元数据。`TaskDump` 的便携结构是由任务转换出来的，不应改写着内部共享锁、批号或内存进度来假装可以直接写回运行中的 Task。

若导入时带回旧引擎未支持的新器物，可能需要合成的目标跨版本读取器为其 `patch_embedders` 调整缺省 pooling 等，环境模型不是只能把原文一字不改地喂给新设置。某些旧格式不返回批、设置区等，空序列不能代表源实例确实无这些数据。版本差异适合识别并把可支持的旧内容变成当前内容，但无法当它已经支持任意新算法或所有未来数据。

### 文档页和恢复一致性有时是不同观察

<figure class="wiki-viz" data-viz="meilisearch-g03-consistency-matrix" data-kind="matrix-grid" data-title="材料、解答任务和外部调用的保证分别核对"></figure>

对恢复后的来源一致性应核对哪几个数据区、哪些版本、以及包含的任务。同一时刻的全局状态不能只凭一个成功字段推断。`process_dump_creation` 写文档时，索引的文档迭代与设置来自同一个索引读事务；不同索引与顶层配置另被读，索引外仍有独立配置状态。数据区之间分别获取，读到的同一个版本说明也不能延伸到所有外部消费者。

Dump 对自己的任务和批次镜像特意写为成功显示，主要是为了不自指循环；完成后调度器在真实队列还写它成功、dump_uid。若出错，这份镜像不证明已完成，实际业务不能只看里面 JSON 的该行；原进程会返回错误或任务失败。让文件可被导入与让外部消费者使用同版本是几项要求。RAG 还要以文档标识及内容版本维护 chunk，不能依据文件生成日期直接批量替换训练靠的旧资料。

## 怎么实现的

### POST 只做登记，实际文件处理由任务完成

Dump 路由 `create_dump` 要求动作权限并登记 `KindWithContent::DumpCreation { keys, instance_uid }`，然后用 `spawn_blocking` 把登记返回成摘要。它没在这一请求里按目录遍历全部 documents 后成功返回文件；失败至多表现为该次得到错误或 202 后任务转向失败。在 `process_batch` 的优先分支，转储作为单独任务运行。快照同样登记 `SnapshotCreation`，这两种全局备份在自动批边界是独立项，不像两个普通文档导入那样合并。

若前一次备份还没完成又开始一次，时间命名是否与目标路径冲突、文件是否原位置覆盖、磁盘可用空间等，都需要按实际文件和返回错误检查。本页不承诺多个备份自动互不干扰。应用还需核实它选的是期望备份位置的此轮文件；看到同名旧文件并非新成功，生成任务详情给出的 `dump_uid` 可定位 dump 的此回结果。快照路径则要根据实际开启实例时的配置和生成批次确认。

### 读取旧存储与开新实例是不同的验证层

`check_version` 比较当前二进制与数据库版本，必要时走 `upgrade_db` 对应的升级分支，版本不匹配可返回 `VersionMismatch`。另一边，Dump 导入先经无版本先验的初始化，新建对应环境，再在登记任务之前执行填充；不可用转储任意覆盖非空数据库。恢复快照先解包并打开原有结构，和普通 `import_dump` 的文档重建次序不同。

对于快照导入，当前条件按 `empty_db` 检查目录以及是否在 `opt` 指定；对已经存在的数据库还有忽略选项。目录为空返回真只表示 `is_empty_db` 判空，并非已判断一份备份是有效。若之前失败留下目录时，调用方要按预期和实际返回定位，但本页仅说可见的控制流，不给未验证的通用删除命令。

### 快照的具体恢复从哪里得到可信程度

副本使各部分尽量带有可恢复资料，而不是对整个服务维持同一个写锁。`copy_to_path` 和后续待办文件读取间的注释说明选材的作用。从副本可以查到某些内容，不代表备份开始后的每个成功写入都进入了归档，也不能反过来称所有后来的资料必然缺失。

制作过程检查剩余空间或 I/O 失败时，成功列表不该被除了结果外推断为应有文件全在。那些临时目录与最终命名分别处理；归档流结束时文件才写出权限和整体持久 rename，这个路径表达已完整封包，反过来说没有保证每个外部系统会照它做一份远端备份。若需要特定版本一起恢复，就应直接依赖快照目录版本或转储头的单独映射，而不要混读不同机器的系统时间。

### 转储构建的配额与暂停

遍历文档带 `must_stop_processing.get()` 及返回 `AbortedTask`，批次、任务索引遍历类似，所以此类任务可观察暂停中止而不是一定产出一堆看似完整无影响的结果。此路径仍按运行策略、模型和已配置资源完成，不能自行将暂停接口等作保证全系统冻结同步；对外服务成功后文件已可通过持久命名得到。

索引字段可转成 JSON 文档，嵌入向量按名注入，片段的存在影响 regenerate 的写法；恢复设置又会按模型配置和 builder 处理。不同设置能否恢复应按当前可重建能力读取，不是所有配置都是同样一行值。导出先按实际内容生成检查统计，再让结果进入索引，不能把任何坏值都静默忽略。

### 实际读取不是把包导入内存之后“都成功了”

`DumpReader::open` 将归档解到临时目录并判断 metadata 版本，旧链构造器逐步到当前。`V6IndexReader::new` 打开索引的元数据、文档与设置；其 `settings` 解析后还会 check。手工编辑缺项的当前格式不能假定能被旧版本适配规则接受，不合法的数据区也会解析失败。中途出错可由导入入口清理新库；进程退出码还需结合实际文件、任务和索引状态判读。

这里也包含计算和重建成本，不是所有导出都是逐字节复制。导入时不能假定旧索引的缓存和结构已可用，需给重建留有资源。就本机文档重建阶段而言，写回结果之后还会调用 `refresh_index_stats`，重新计算统计并存入索引映射；它不是在读取上次保存的数字。

### 不同层出错从哪里表现

文件生成和任务成功不能证明外部模型或回调已经见到同一版本。文件也可能含秘密，需要读访问控制、选对恢复主机；tar.gz 与只读权限并不提供加密。备份可以下载不等于所有人都应按普通查询权限读取其中全部资料。

Dump 导入旧数据后，`V6Reader` 对缺项可能回落到明确的缺省，部分改动会变得有意义。对这修订应通过源码而不只是假定旧文件失效。升级旧模型的相关参数用源码中设置检查而非从旧的嵌入设置原名推出行为；文档倒入和索引错也许来自坏文档、远端不足或配置，需要解决对应问题。已存在数据库和快照/task 等对象的归属至授权不要被转储中的同名对象掩盖，也不可认为导入新的后会自动删掉其它本机已有存储。

## 一次操作里数据怎么变

创建任务可能显示成功，但网络回调或外部模型仍不知道这个版本。记录只证明文件写出与此任务的本地完成，不表示外部已经全部同步。处理线程启动后先复制版本、scheduler 环境，并在副本里删创建快照的任务；之后另开读取窗口收待办文件，再取各索引、认证资料，最后压包并设只读。若另一个写入已发生，最初的环境读事务不会使该写入出现在所有区里。要用实际文件查哪些内容到了哪里。压包前出错可能留下临时目录而没有可用归档；读到成功任务后仍需确认自己打开的是此轮备份。文件包含秘密时须控制访问，归档和明文输出不能替代权限检查。

若同一轮实际产出文件，可按该任务下载并限制访问；文件成功不等同于已做远端同步或加密。若将 Dump 当成新实例启动材料，由开发者先确认入口接受的空库与版本条件，再观察读取转换和重建是否完成；样本查询和源文件的版本应一起核对。不能因旧工具支持某一转换就假定新引擎反向可读，须按实际格式族与本次导入结果判断。

Dump 在包内的副本提前把它们描述为成功，以免自包含递归；外部调度还没最终回来，出错时可能已有部分材料写成功。原调度器会在文件写完时再登记真正的成功结果和导出标识。读取器按版本整理当前数据，空库导入新建索引、还原配置、重建索引，之后才纳管批次。旧版设置被转换后不一定与原来选择的面板选项完全相同，外部嵌入也可能被重新请求。

示例必须区分两种记录：快照的成功任务指向可查询的文件，而该文件内某些目录的读写时间差仍可通过实际内容检验。对于另一份迁移输出，要读回源区与文档版本，核对恢复后的索引结构和样本查询，不能只凭成功或文件存在就放行。

## 关键取舍

- **快照按数据库副本读取，换在线可用性并保留恢复资料。** scheduler 文件、文档索引和认证环境为各自的快照，任务登记与待办文件在后续读取；代价可能是几类时点差异，要区别完整所需资料与实际每个最后更新均出现。它不像一个对所有查询和写入都暂停到同一时钟的全局复制。
- **用 Dump 做重建而非旧页搬运，换版本与配置重整。** 文档、设置和队列都有可读结构，导入器能重算索引并适配部分旧格式。代价是文件大、计算和嵌入服务可引发失败，而且回不到每个旧二进制内部的页或不可能跨所有版本。两类恢复手段会在实现和恢复状态上相互区别。
- **保存能重建的东西，也须为秘密、身份、任务处理写清边界。** Dump 显式携带 key/webhook 等区域，能保留会话和去重线索；客户端不应让普通查询权限等同于备份权限。Snapshot 任务自身的内部行为只是保护文件打包和后续报告成功，不替模型侧删除已拥有的旧副本，更不把历史空响应填成已验证数据。

## 边界与常见误解

- **“快照制作期间所有读写都锁住，一份快照就是全实例严格的一次同步拷贝。”** 实现有复制数据库读事务、副本内清理、另开窗口查待办文件等；创建任务和索引等产物有时间差，不能一律假设同一边界。锁或冻结与否要看具体区和上下层，失败、临时文件不应掩盖成功结果。
- **“就是给同一份数据起 .snapshot 和 .dump 两个扩展名；Dump 仍直接复制旧索引页，导入不用重新算。”** 快照随开放文件恢复结构；Dump 按 Libre files 和 JSON lines 提供文档、设置与队列，老版本需显式适配，导入程序创建索引重新索引。格式版本、服务器版本、软件升级支持条件也不是同一个数字。
- **“转储失败也一定回滚所有写入；把单个 Dump 任务记录改成成功就能保证文件可以使用。”** 转储内部的事件主要避免递归，原任务最终由实际文件与流程结束写回。已经发生索引或其他写入按各阶段处理，恢复源文件也不能自动提升外部动作的可靠性。
- **“有备份文件表示可以任意覆盖现有数据库；模型只在学到新文件也会立即换成同一版本。”** 打开路径有对空目录、版本和命令选项的不同分支，还有一些数据不经过这里而被省略或兼容处理。读取方要核对来源、权限、当前资料与生成版本；文件成功更像一个记录背书，不等于远端模型或下游复制都已同步。

## 源码落点

- `crates/meilisearch/src/routes/snapshot.rs`、`crates/meilisearch/src/routes/dump.rs`：创建 endpoint 真正只登记任务并返回；`crates/index-scheduler/src/scheduler/process_snapshot_creation.rs` 和同目录的 `process_dump_creation.rs` 展示各文件区的实际复写。
- `crates/dump/src/writer.rs`：`DumpWriter`、`IndexWriter`、`TaskWriter`/`BatchWriter`、`UpdateFile`、`persist_to`；`crates/dump/src/reader/mod.rs` 的 `DumpReader` 与 `crates/dump/src/reader/v6/mod.rs` 的 `V6Reader`、`V6IndexReader` 提供解释与转换。
- `crates/meilisearch/src/lib.rs`：`setup_meilisearch` 的导入/空库选择，`is_empty_db`、`check_version`、`open_or_create_database_unchecked`、`import_dump` 中的设置、重建索引与任务注册次序。
- `crates/meilisearch-types/src/tasks/mod.rs`：`DumpCreation` 中的键与实例标识、`SnapshotCreation` 和 `Dump` 等结构；`crates/index-scheduler/src/lib.rs` 提供 `register_dumped_task` 的接口。

## 参考

- [Meilisearch 快照的任务处理与文件组织](https://github.com/meilisearch/meilisearch/blob/main/crates/index-scheduler/src/scheduler/process_snapshot_creation.rs)：LMDB 拷贝、副本内任务自身删除、待办文件及最终归档。
- [Meilisearch 转储导出](https://github.com/meilisearch/meilisearch/blob/main/crates/index-scheduler/src/scheduler/process_dump_creation.rs)：文档向量注入、配置与批记录。
- [Meilisearch Dump Writer 与 Reader](https://github.com/meilisearch/meilisearch/blob/main/crates/dump/src/writer.rs)：目录结构、JSONL 与版本链接，另含 Reader 的当前格式读取。
- [Meilisearch 导入入口与重建顺序](https://github.com/meilisearch/meilisearch/blob/main/crates/meilisearch/src/lib.rs)：空库、还原权限与设置、导入索引后才登记任务。

## 与主核 / AI 的关系

备份是模型服务恢复前的一道资料准备，不自动回答“模型刚才有没有看到新索引”。训练或 RAG 应有独立的文档、模型和向量版本，验证被恢复的语义检索是否按当前输入重建；从 dump 重算甚至可能重新调用嵌入服务，造成供应成本或读取侧错误。若应用要给用户回滚建议，必须明确采用的是恢复全部库文件还是只导回文档，本页所列的限制不因模型输出再精练一遍就消失。
