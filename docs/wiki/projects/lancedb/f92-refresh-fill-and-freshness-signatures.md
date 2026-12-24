---
project: lancedb
feature: refresh-fill-and-freshness-signatures
title: "按输入签名增量刷新计算列：分片与行级脏状态、持久回执和失败证据"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/freshness.rs
    symbols: [FreshnessState, DirtyRows, FailureEvidence, FreshnessRecord, RowStateToken, RowRepair, InputBasis, Bases, StalenessPlan, StrictFreshness, definition_version, fields_for_paths, input_basis, fragment_input_signature, signatures_for, staleness_against, carried_forward, record_freshness_with_failures, begin_row_repair, finish_row_repair, prune_sidecars]
  - path: rust/lancedb/src/table/refresh.rs
    symbols: [RefreshColumnResult, RefreshColumnOptions, RefreshExecution, execute_refresh_column, execute_refresh_column_with_source, execute_refresh_column_async, ensure_inputs_filled, record]
  - path: rust/lancedb/src/table.rs
    symbols: [function_column_statuses, function_column_status, wait_for_function_column, validate_statuses]
  - path: rust/lancedb/src/table/function_column_status.rs
    symbols: [FunctionColumnStatus, FunctionColumnAutoRefreshState, FunctionColumnVersionStatus, validate_statuses]
---

# 按输入签名增量刷新计算列

## 先讲个场景

团队为文档表补一个用于检索的派生字段，如把正文转换成向量。每天加入几万小片，但这不等于每个片都要重算：能证明某个片的输入与取得该结果时的输入相同，就可跳过；可证明是新出现或有变动的片，要填补或重新算。某些远端批处理会成功得到一部分行，某些行调用失败；下次应该重试什么、哪批值是准确的，需要有持久证据，而不是只靠最终文件数量。

本页沿本地表达式刷新实际路径说明这种增量判断和记录归属，同时说明它为什么不会自动变成任意 SQL 或任意失败的自动重试器。`DirtyRows`、`FreshnessState`、`FreshnessRecord` 等存储的是判断依据；最新的实际列值和失败调用行为分别由刷新/Function 流程处理。不能把有签名当成已有值，也不能把“当前有字段”当成它一定过期。

## 一句话职责

`freshness` 根据定义版本、具体输入字段路径和分片物理来源构造签名，结合持久脏状态生成 `StalenessPlan`，在结果提交后写回已验证的签名与失败证据；`refresh_column` 用局部计划跳过能证为新鲜的片，否则调用表达式流、写出列并更新表。`RowStateToken` 保护特定行修复的最终状态更新。

## 机制是什么

### 计算的是输入，不是上一个输出值

<figure class="wiki-viz" data-viz="lancedb-g71-freshness-branches" data-kind="flow-chart" data-title="签名与定义逐项判断：跳片、整片重算或只对记录的脏行例外处理"></figure>

在 `freshness.rs`，`SignatureMap` 是 `fragment_id → 16 位十六进制签名` 的映射；`definition_version` 把表达式文本哈希为定义标识。`fragment_input_signature` 读取与当前字段及其祖先编号匹配的文件、列和覆盖项，使用存储位置作为输入身份，再生成较短的摘要。它不取组件树图像、不把列值的内存逐字节比对一遍，更不是向量业务内容摘要。相同字节若经重写改变了来源，签名仍可能不同，因而保守地重算。反过来，粒度粗也有例外：某片输入位置和定义没变，签名可为当前，但该片个别单元格可能从未赋值或已被标脏。

所以先问定义是否变；变了就 `recompute_all`。否则比较片级签名与继承/待填充信息，`dirty` 是整片重算集合，`row_dirty` 是只列入物理偏移的例外，`pending_fill` 是把尚未赋值值补上后可形成完整签名的片，`inherited` 是可供落签的继承片。`needs_recompute` 合并整片和行级需要重算；`is_dirty` 只指全片需求，不能把这两个判断互换。根表达式在同一个表还依赖其他计算根时，`ensure_inputs_filled` 会检查那些依赖，以免把占位空值当成真的业务输入；这里先保证上游已有值，父列不会用一次对空值的哈希蒙混过去。

### 三种计划各自说明什么

<figure class="wiki-viz" data-viz="lancedb-g71-freshness-segments" data-kind="array-segments" data-title="伴随对象：一个持久状态中的签名、行模式、失败覆盖和身份字段"></figure>

脏行模型有两个模式：`DirtyRows::Rows(bitmap)` 直接列明异常行，`AllExcept(clean)` 表示除列出的干净行之外其余均脏，这可以避免极大片段把多数行重复放入正向集合。对外复合类型是 `BTreeMap<u32, DirtyRows>`；拷贝和编码时先归一化，去掉空脏位图、失败证据等，检查坏片段引用等关系。空脏集合与缺片在业务上有不同含义，不能把缺失映射等同于该片所有行安全。

持久标记和明确观测分开：`FailureEvidence.known_rows` 是已知当前代结果的行（包含成功和失败），`failed_rows` 必须是它子集，未列出的行只是未知。较新版本中的这些位图帮助判断哪些失败值得重试，并不声称成功已等于新值可见。行级修复的持久增量必须能让旧调用不能总能结束另一个后来开始的动作；因此会记录行选择范围、接受的输入依据以及每次开始的唯一意图身份。

### 压缩与增量刷新可以共用新输入

压缩可以原样搬移已经被重算好的一批列值，也会产生新的物理片段。它显然改变了文件身份；只把一切新片都当脏会不断重算无变化的数据。`carried_forward` 从最后记录的版本遍历后续提交：对追加和原样重写分组追溯来源、产出 ID 以及列值在重排后是否仍为空，保守决定部分新片可继承。追加新片尚未计算不算脏是可等待填补；一旦该片曾写脏或变了输入，就不能仍拿旧签名宣告为已检查。

继承先建立在该快照的验证和版本窗口内，有读取事务或清单状态不明确时，回退到无法证明的路径；它不试图为任意恢复行为凭空修正后续状态。审核者应区别刚被新计算过的片和仅由另一份新鲜片压缩而来的片，后者的每个值没有被这个刷新再算一次，但有可走通的来源证据。

## 数据结构长什么样

### 一个状态包管多种身份，不按字段分家

`FreshnessState` 包含 `signatures`、`row_state`、`failure_coverage`、`failed_rows`、`failure_evidence_recorded`、`basis`、`intent_id: Uuid`。`SignatureMap` 作为面向输入签名的表面，而内部状态让读端看到一致的一代记录。旧版本 1 可读成清洁行状态，版本 2 增加意图、依据与脏行模式，版本 3 增加失败覆盖和失败子集；它们不是同时代的同义数据，读未知或损坏文件不能假装成当前代失败数据。一个格式文件可以没有某项，不表示内存中那些行确定干净或从未出错。

`InputFields` 是路径组件数组到字段 ID 列表的映射，各 ID 顺序为字段本身然后祖先；路径比较不能用平面字符串拼点，因为字段名带点与嵌套路径可能混淆。针对每个片，`InputBasis` 保存本字段实际输入文件的位置、路径和物理列，以及覆盖文件的来源、物理列、覆盖范围和提交版本；`Bases` 把本地表根与已注册 base ID 分开，决定对读写同一对象的实际 location。删除标记不在输入签名，删除的有效行不参与计算；不加直观的“有 tombstone 就全脏”，但留下活行仍依赖核实。

### 持久结果与报告不能用一个数字表示

`FreshnessRecord` 只有 `version: Option<u64>`、`recorded: usize`、`moved: usize`，表示签名写入落在哪个版本、实际登记多少条以及多少输入位置变动未登记。`None` 版本可能是这次并未新写记录，不能填成表当前版本。`RefreshColumnResult` 有两套外观：本地表达式有 `rows_filled`、`version`；较通用的 Function 侧结果含 `rows_assigned`、`rows_failed`、`rows_remaining`、`source_version`、`published_version` 和失败组等。在本地 `execute_refresh_column_async` 中把已填行数转进 `rows_assigned`，它直接构造结果，失败数为零、失败组为空，因为本机这个异步任务并不把代码交给远端 Function 服务；这不意味着同类 Function 刷新也必有同样保证。表版本与输入快照、落签版本是不同字段，异步成功不能只看列是否已经提交。

`RowStateToken` 字段为 `basis: String`、`intent_digest: String` 和 `selected_rows: BTreeMap<u32, RoaringBitmap>`，指向 begin 确认的行选择与依据。它与持久状态内的完整意图 Uuid 不是同一编码形式；虽然重试同 input basis 会重用传入标识，下一次 begin 还会存新唯一意图，避免相同依据和行选择的前提下误认旧终结与前一次批准为一项。`RowRepair.signature` 核对片当前输入，`RowRepair.rows` 是所选物理偏移。最后完成需要分别报告 filled 与 skipped 子集，不是简单说这批都算处理完成。

### 决定动作的读值不是值本身

`StalenessPlan` 的每个 list 都可能同帧出现（包括新的追加片），也不是一个枚举里仅允许选择一项的组合。`recompute_all` 为真时所有片优先需要重算，不再根据旧的行级位图细分。`recompute_all` 表示定义变了的结论，不能据它断言此前每个工作者的值都被覆盖或失败证据仍适用；`StrictFreshness` 读定义已变时返回的失败证据可以为空，因为旧一代失败不能认作当前代的失败。`StrictFreshness::Absent` 只表示此表版本无伴随证书，不见得历史上从没尝试；`Certified` 含 staleness 和本代失败证据，`Uncertified` 可给 `StalenessPlan` 但不应附上假的失败集合。`DirtyRows.has_clean_rows` 等边界也可以由 `is_explicitly_empty` 及 `live_dirty_rows` 区分活行与已删行；不要把不在当前片位图中的脏行算作仍待算。

## 怎么实现的

### 定义和路径：把各路输入映射到真实列

`fields_for_paths` 解析 Lance 的字段路径，要求从根字段按共享 schema 进入子字段，记下相应的 ID；不存在或空路径会被拒绝。`definition_version` 不是编译器对函数行为的完全证明，只是一个稳定摘要；语义变了就会换值，像仅改空格不一定对应业务改变但也可能触发全重算。`input_basis` 按文件 `fields` / `column_indices` 与覆盖的字段定位关系找实际物理列；其它列共用文件并不会把它们也当成该公式的输出输入。`fragment_input_signature` 把各路径和 basis 序列化后哈希，解析同一文件在不同 base 时不只看相对文件名；压缩能改变 ID/文件身份，所以通过 lineage 另有处理。`Bases::of` 的根地址取 store resolver 以及 dataset path，而非假定万物皆放在共享根下。

### 查看上一次记录：未知要保守，不能说成干净

`staleness_against` 找当前列的持久 freshness。没有记录先给默认 plan；无法读记录则 `recompute_all`，因为没办法证明现有片仍然新鲜。记录可读后，先比对 field metadata 的 definition version；不一致立即全量。提取记录里的签名与位图，查是否存在没有已存签名的活动片，必要时走 `carried_forward` 推继承。`pending_fill` 只有在存在未登记片、referenced sidecar 可读且没有现成行脏计划及 basis 时才用来重用；随后逐个当前片计算输入签名，与 stored、继承比对，不能靠原片 ID 是否出现就认为数据新鲜。最终只留下仍有效的继承和 row_dirty，未归入任何可证明来源的片成为整片 dirty。成功路径支持不清空旧记录就能决定新一轮。

`strict_freshness_against` 为状态接口保留不同选择：缺失为 Absent，损坏证书或字段不完整明确报错，而不是编出保守全表计算计划。有证书但版本较老给 `Uncertified`；有本代证据才给完整 `Certified`。它只算仍与新签名匹配的片上的失败证据，不同代或已删片不能用此前 failed 位图告诉用户要重试。返回 StalenessPlan 是计划证据，是否从未计算、真过期或真新仍由消费失败覆盖/value/assignment 的调用方分类。

### 压缩后的沿用与源安全

`carried_forward` 从 recorded_at 读后续版本，受支持窗口限制。追加的片可能从未有过值；重写分组需把消费和产生的片对应起来，查看已追加但没填的源贡献在产物中是否仍是空、覆盖和签名是否保留；完全改写的源脏时产物也不能宣告继承，部分干净来源不能清掉别的脏行。若压缩产物中仍保存着新补的非空值，不能当作“新增空值”重复赋值。`step_at` 读取具体提交的写入布局，校验产物能在该版本 manifest 找到；未知来源或越出可追溯范围会落回需要重算。它处理的是列输入搬运如何承载 freshness，不是允许重启/回退后任意版本都继续沿用旧证书。

### 具名记录与两段提交：空叶和失败边缘

`record_freshness` 在数据提交之后，以 pinned plan 或新列尚未登记时的基准合并继承与完全计算过的签名。`record_freshness_with_failures` 同时把当前代的成功与失败行覆盖交来；`FailureEvidence.validate` 要求 failed 是 known 的子集，normalize 丢弃不属于签名引用的错误记录。代码重新在当前 latest 中算签名，只登记仍匹配的片：如果输入在写入结果与写状态之间又变，这一片便不沿用旧依据。`FreshnessRecord.recorded` 是保留下来的数量，`moved` 是移动而未纳入的数量，两者不是所有已计算行数的简单等式。同一批内容按摘要只认一个伴随文件，可保留多处引用，不必把版本数写成伴随文件数。

### 数据更新和历史修复并不自动共享事务

`begin_row_repair` 刷新到最新，检查选中的片段仍活动、定义、签名与旧状态；确认空依据后，在行级 state 上先将选定行标为脏并记录 accepted basis，返回 `RowStateToken`。它先刷新到当前版本，检查选中片仍活动及原始输入签名，不可变写完依据后，将选定行标脏并保存一次单独的意图身份。空依据、损坏的旧状态或变更后的计算定义，会使它无法信任此前整洁行，转按整片脏的状态起步。完成时检查最多三件事：该令牌确实属于这次开始，填入和跳过的行都属于所选集合，提供的失败证据也覆盖已知终态的行且落在其中。失败行必须是明确跳过的子集。它不执行用户代码、不代写实际输出，调用者要做值发布、重读验证和最终终结。发布后若环节产生其他提交，可能需要重读并验证 receipt 与最新版本；`finish_row_repair` 带着该最新验证版本，把已填项标净，处理跳过项并防丢失并发映射到别的值。参数 `verified_version` 提供版本围栏；传 None 就不具备这层保护，必须明确当前调用需要哪些核对。`RowStateToken` 防止另一修复有相同 bitmap 就结束本意图；这种保护属于此读写协作，不是单靠服务器全局锁把杂乱外写都排除。

### 表达式刷新路径：只重写明确受支持的范围

本地 `execute_refresh_column_with_source` 先 `require_experimental_functions`，检查可变、拒绝含 RTE 写规格的表（存在内存 WAL 不能当成所有层已读到），读取并绑定声明；若读取母列还需要补值，先检查它，要求受支持的 SQL 计算列并确保上游可填，而非对旧空占位直接执行。在 dataset 当前快照签出后，它为该列绑定的 `InputFields` 生成 `definition_version` 与 staleness；对每个活动片，没有整片或行脏需求且没可补值的片跳过。整片或行级需要重算时，表达式按整片从源值重算；当前表达式填充以整列文件替换为主，不能据此给 SQL 计算列保证任意个别行就地只改一个数值。真正需要行的局部修复，走专门的带 token 安排，而不是运行普通表达式列来伪装实现该粒度。

`fill_stream` 为选定列写暂存列或完整输出，表达式维护 `replacements`。当确实无片需要写，仍可因未登记、继承或状态尚未完成而落一份 record；结果 `rows_filled=0`，`version` 可能是落签版本也可能仍为原版本，另有 `source_version`。有数据时通过 `Operation::DataReplacement` 提交该列替换；`RefreshColumnResult.rows_filled` 报告本目标列值计算出的行数，不累加为它补齐的上游列。外层异步调用先报告可能立即发现的错误，再生成进程内任务，通过 typed Job 给 source_version/published_version 等数据，而不是保证调用返回前已全部写入。

### 落签失败与正文提交的后果不一样

`record` 调用 `record_freshness`，成功返回最终版本，失败只记录 warn 并回 `None`；已经数据落地的刷新不会因缺摘记而撤回，结果仍保留在数据版本。它意味着下次可能重算未验证签名，而不是把本次值恢复原貌。整体 `table.dataset.update` 在持久表句柄里装入已提交数据，即使签名没有新增 `published_version` 可同时表达这次数据版本和记录版本的不同。改写落签而不撤回数据本来就是本地行为的边界；只做检查、没有新值写入的刷新可能另记一份状态。对于 Function 的失败组、续跑和模型选版，要按对应调度协议追踪。

<figure class="wiki-viz" data-viz="lancedb-g71-freshness-fill-steps" data-kind="step-machine" data-title="读取字段和上游、分批写入数据、提交版本及校验后写签名"></figure>

## 一次操作里数据怎么变

假设计算列 `score` 读 `text`，前一次刷新已对片 F1、F2 记了签名，而 F3 新追加空值。定义保持不变，F1 的物理输入没变，F2 有一个被分片重写导致的输入身份变化，F3 没有新鲜来源。`StalenessPlan` 可呈现整片重算的 F2、F3，F1 不进入重算。经由新的表达式刷新，F1 可跳过，F2 重算整个活行，F3 计算其缺失列值；结果只对真正填出新值的范围累计 `rows_filled` 只计实际完成的新值，不与目标源对比。没有新写入也能落签，因此值未更新的请求仍可能在数据或签名版本留下记录。只有检查到既有值尚未填或来源发生变动，才需要重算相应整片；计算费用与输出是否实际改动是两种计数。

如果一次刷新计算出了 F2、F3 的值，也没有新的写入，提交可以形成实际数据版本，再为可验证的签名提交更后版本。假若落签阶段某片输入已经改变，`record_freshness` 重新核对并把它过滤未登记，记录的 moved 变量可用于说明有未保住的事项，但不把下一轮必须计算的范围缩到这一个。若该失败发生在写签名动作本身，数据提交仍然有效，只是刷新结果版本可能仅指数据版，下一次读计划会更保守。用户不要拿数据列已真实更新来否认签名是下一次记录对象的一部分。

若某行已选入脏集，之后成功写值并重读确认，可以凭此次局部修复的令牌，把该行位的脏标记清去；释放已选中的行锁定不是这个协议的目标；调用者要确认这次填值在服务读回的数据上确实仍存在，不能把写入成功回执直接当成完成清洁标记。之后再读取新结果，保留其他不属于当前修复的值，经令牌核对提交各片的本轮结果。

<figure class="wiki-viz" data-viz="lancedb-g71-freshness-cost-curve" data-kind="curve-plot" data-title="增量计算的省时取舍：改变范围接近全量时分片该先重算的仍会增加"></figure>

## 关键取舍

- **根据来源跳片，换少重算并容纳复用。** 记录定义和各输入物理来源比扫描全列业务内容便宜，并能承接到原样压缩产生的片；代价是改写即使值一样也可能触发重算。它不是基于内容去重的精确增量物化，正例是少量追加、局部变化且未变来源可被证明的表；大量分布变化、全量重训或定义变化不一定能用跳过已有分片降低多少成本。
- **一个持久记录，换原子读一致的证据。** 签名、行级脏位和失败覆盖必须一起检查，不能从其中某项的缺省或为空推断其他字段状态；压缩产物可以借血缘继续记录，但记录没有可靠来源就不能宣告最新。计算与落签分次也带来可能重算，换来不让未验证签名的旧数据阻止已写结果存在。
- **局部例外用 token，换有据清除但不遮盖其他写。** 行修复可避免某个脏行牵动整片重算，而最终收尾必须核对生命周期和发布后状态。若无版本的 `finish_row_repair` 传入 None，它可以走普通元数据提交而不提供严格的版本围栏。令牌保护意图匹配，却不会自动替任意并发写定制映射。

## 边界与常见误解

- **“签名一致就表示每行值已经计算，只是变换行为的摘要。”** DirtyRows 可记录行级例外，定义变更会全量重算，未落签失败留下未知；定义摘要也不是对函数运行的性能或确定性验证。计划不是业务结果批复，实际标志值和失败证据由各自路径处理。
- **“序列化表有旧格式 1、2、3，缺失值一定是零，字面签名就是字段值内容。”** 读通旧记录不等于具有当前代失败覆盖；缺失也可能未知，复用的根本是输入来源和 lineage。签名摘要基于文件、列与覆盖身份，不能拿来证明某个向量文本内容几乎相同或模型重训不该做。
- **“增量就是自动增量，健康合并后永远不用重算。”** 重新训练、模型版本、计算定义和源变化会改变适用性；本页处理输入 freshness 和就地补值，未承诺代替全部模型管理。失败记录不等于下一条会自动重试成功；局部修复的完成也不会撤销外部进入的写入。
- **“刷新后返回最新版本就是凭据，所有字段都写在同一事务里。”** `RefreshColumnResult.version` 可能对应落签版本或没有新写签时的数据版本；本页还区分 source、data、record 及失败作业版本。`record` 失败不撤回已写值，状态读取的严格模式将损坏证书报错而不是默认它仍新鲜。

## 源码落点

- `rust/lancedb/src/table/freshness.rs`：`DirtyRows`、`FailureEvidence`、`FreshnessState`、`Bases`、`staleness_against`、`strict_freshness_against`、`carried_forward`、`record_freshness_with_failures`、`begin_row_repair`、`finish_row_repair`。
- `rust/lancedb/src/table/refresh.rs`：`execute_refresh_column_with_source`、`execute_refresh_column_async`、`ensure_inputs_filled`、`record` 和 `RefreshColumnResult`。
- `rust/lancedb/src/table.rs`：`refresh_column`、`refresh_column_async`、带选项的入口与远端/本地能力说明。
- `rust/lancedb/src/table/function_column_status.rs`：列状态路径与 freshness 证据的消费边界；本页的存储字段由上述类型和带证据测试核验，不扩展为未实测的模型调度细节。

## 参考

- [LanceDB 输入签名与脏行状态](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/freshness.rs)：持久状态、压缩继承、行修复及失败覆盖。
- [LanceDB 计算列刷新执行](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/refresh.rs)：上游检查、计划分派、数据提交与落签。
- [LanceDB 表刷新公共接口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table.rs)：同步返回、异步结果与资源选项分界。

## 与主核 / AI 的关系

文档经常追加新片而模型嵌入或重排计算昂贵，保留可验证的输入签名可以少算没变化的字段，同时让新行进入搜索支持的计算列。上一步算过的向量并不意味着新数据语义已经更新其模型；重算仅给指定列恢复派生值，不替上游自动编写答案或确认模型结果无误。保存数据、输入签名、失败行和作业版本，模型侧的处理才能对下一步检索和重试有理有据。

