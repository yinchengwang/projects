---
project: typesense
feature: schema-constrained-ingestion
title: "Schema 约束的文档写入：身份与字段校验、可选空值、动态推断、索引和查询的边界"
page_type: feature
schema_version: 2
refs:
  - path: src/collection.cpp
    symbols: [to_doc, add_many, detect_new_fields, validate_and_standardize_sort_fields, Collection::search, prune_document, Collection::alter]
  - path: src/collection_manager.cpp
    symbols: [load_collection, CollectionManager::do_search, CollectionManager::create_collection]
  - path: src/field.cpp
    symbols: [json_field_to_field, filter::parse_filter_query]
  - path: src/index.cpp
    symbols: [validate_index_in_memory, index_field_in_memory, do_filtering, numerical_index, art_tree]
  - path: include/field.h
    symbols: [field, is_string_or_array]
---

# Schema 约束的文档写入

## 先讲个场景

商品导入要求识别 `id=sku-17` 和新建或更新操作。标题是字符串、价格是整数，会员标签在某些行可选。希望新增属性被识别为搜索字段，但也要区分类型不合被拒绝、可转换和可丢弃。批量结果可能因记录而异；即使拿到结构化响应，仍要核对正文、索引和过滤、排序能力。例如同一参数中价格可以用于过滤，却未必为排序建了有效路径，会员标签也可能因可选项和数组值在写入时采用不同处理。这让我们可以独立验证写入、检索条件和输出，而不把一份表单的通过率当成所有读路径的结果。

Typesense 在输入这条路径上不是统一执行一遍“JSON Schema 校验”。`to_doc` 查标识和操作规则；`validate_index_in_memory` 按具体字段检查、转换或拒绝；动态字段可能在写锁内更新元信息与后续索引。本篇把这些关卡分开，再对照 `Collection::search`、`field::parse_filter_query` 与 `Index::do_filtering` 说明查询为什么还有自己条件。

## 一句话职责

`Collection` 和公共字段校验决定一份输入如何成为当前集合的文档，内存索引只接纳校验通过的字段投影；动态规则能把某些新键加入 Schema，但不赋予它们任意查询能力。索引成功、保存成功和查询可见是不同结果。

## 机制是什么

### 解析之后，每条记录还要识别自己的操作与身份

<figure class="wiki-viz" data-viz="typesense-f27-schema-stages" data-kind="flow-chart" data-title="从 JSON 身份、已有记录、字段约束到索引和写入的几个独立检查"></figure>

`Collection::to_doc` 先对字符串做 JSON 解析，输入必须为对象；文档的 `id` 若有就必须是字符串，不能与路径中的显式 ID 冲突，也不能为空。路径给出 ID 但正文缺 id 时可补充；没有提供 ID 的 **非 UPDATE** 操作走自动分配内部序列并可能构造数字字符串 ID。UPDATE 缺少 ID 直接报错；CREATE、UPSERT 等则可按路径分配新编号。UPDATE/UPSERT 走查库分支，CREATE 遇已有映射返回冲突，UPDATE 遇缺失返回未命中，而未找到的 UPSERT 可选新序。同一业务 ID 在正文中多次出现时，批次会先在此处结束，再处理冲突，不是拿批量后面的记录随意覆盖前一条。

这些规则先给出输入的形式与目标路径，尚未要求每个已声明字段都合格。随后要按 `is_update` 和 `index_record` 区分旧文档、新完整正文以及增量字段。建新索引是入口可识别的，但校验可能拒绝或允许规范化的值，不能把最终被接受的文档看成与收到的文本逐字节一样。

### 校验有多种结果，不等于都删掉整份文档

<figure class="wiki-viz" data-viz="typesense-f27-dirty-boundaries" data-kind="matrix-grid" data-title="输入类型的转换与拒绝；可选字段空值和整条数据有各自边界"></figure>

`validate_index_in_memory` 查找默认排序字段并逐项读实际 schema。非 UPDATE/EMPLACE 的缺少默认排序字段会失败；普通 required 字段缺失也报错；optional 缺项可由校验层略过，而 optional 的显式 null 还有单独的处理。它不会从原文把每个未知键自动认定为字段，也不以 JSON 里是 number 就认为 int32 或 int64 的边界都允许。数值、字符串与对象数组有各自的转换分支。

`DIRTY_VALUES` 的 REJECT、DROP、COERCE_OR_REJECT、COERCE_OR_DROP 控制部分类型不合字段的后果。合法类型通常不必转换，类型不合时可在具体接受规则下转换、丢值或拒绝当前记录。Drop 也可能只删除一个数组元素，不能让整文档在后面的步骤继续。这里的错误或成功通常写入 `index_record.indexed`；后续内存索引与写盘还可能产生新的失败，两者不是同一种保证。

### 动态字段：先能识别，再改变声明与索引

<figure class="wiki-viz" data-viz="typesense-f27-dynamic-promotion" data-kind="sequence-diagram" data-title="动态键到上报失败、元信息、索引刷新与最终逐条结果的阶段性流转"></figure>

`to_doc` 外层的 `add_many` 在启用 `fallback_field_type` 或已有动态字段时，会对每条文档调用 `detect_new_fields`。它遍历尚未在 `search_schema` 的键，忽略 `id` 和已经存在的键。配置的 regex 可以匹配新名称；不匹配通配或备用规则时，未知属性不会自动被搜索。备用的 auto 根据值识别类型，`string*` 对应字符串/字符串数组，显式类型则按它的类型设置字段。检测可因某字段值类型不合、非 optional null 等返回错误；一些常见子形状还可能删除或略过值，而不是采用统一的宽松方案。

新字段若要进入集合，代码先写进 `search_schema`/`fields` 并 `persist_collection_meta()`，成功才 `index->refresh_schemas`。这样可以在批处理前更新表的声明，但元信息写入失败时内存已刷新声明而没有同一时刻的后续结构。若成功，后续字段路径按字段角色建立树、分面与排序结构，由内存 `batch_index` 为文档建立词项、数值等贡献；到这里才谈搜索该字段。动态字段不是整个单独的集合，也不能把一个新键自动说成已满足 fuzz、分面、排序或范围的每种条件。

### 查询还有独立关卡，筛选与返回字段不能混为一谈

<figure class="wiki-viz" data-viz="typesense-f27-query-boundaries" data-kind="flow-chart" data-title="在真实查询中检查字段用途、筛选结构以及输出裁剪"></figure>

`Collection::search` 在未提供搜索字段而 query 不是通配星号时报 400；指定字段需要存在于当前 `search_schema` 并标为 `index=true`，乘全文文字类型还要是字符串/字符串数组。这些约束与题名查询的词数匹配、是否索引、typo 配置不同。通配搜索则不先要求 query_by，枚举候选后仍受过滤、分面、命中数及其他查询参数控制。

排序入口 `validate_and_standardize_sort_fields` 会查实际字段的 sort 标记、缺省默认排序等。即便数字在数据中可见或可作为 filter 条件，数字范围不自动给出 `sort=true`。过滤表达式先经 `filter::parse_filter_query`，其结构会按 schema 和值形式解析。索引 `do_filtering` 使用不同数据路径：数值/浮点由 `numerical_index`、地理由地理词项和无条件空间，字符串或分面通过相应文本结构；ID 过滤器另走映射路径。若字段请求作为匹配查询、作为被排序字段或作为输出字段，使用各自的可用性条件；出现一个同名键不能替代这些验证。

检索后 `prune_document` 按 `include_fields` 和 `exclude_fields` 决定返回给调用者的部分。默认可选输出与 filter 使用的是文档/索引中的值，输出投影不是再删除该文档或整个索引；排除字段也不就等同把检索中的过滤条件清掉。同名 `id` 的获取和外部文档读取还有单独规则。因此 UI 上缺一个字段可能是显示投影、可选无写入、字段被忽略，也可能该条根本没成功。

## 数据结构长什么样

### Schema 声明及错误装在什么上

`field` 含 name、type、facet、optional、index、locale、sort、infix。构造时 `sort` 未指定则用 `is_num_sort_field()` 决定，非数字不因被索引就自动具备 sort。`json_field_to_field` 在建立 Schema 时也处理这些选项并设置默认；字段 `facet`、`optional`、`sort` 等有各自默认，并非所有值都由输入的声明显式提供。保留的 `id` 由服务路径管理，不会作为一个普通 Schema 条目被静默接受为可配置字段。集合识别动态模式的类型与名称后，在数组式 fields 与 `search_schema`/`dynamic_fields` 之间按用途存放。

`index_record` 保存 `position`、`seq_id`、`doc`、`old_doc`、`new_doc`、`del_doc`、操作、是否更新、`field_index`、`points` 与 `indexed`。`field_index` 和 `points` 是预处理交给索引层的材料；`indexed` 是 `Option<bool>`，失败携带 code 与文本，之后内存索引、持久化等步骤还会改写它。原来的行位置用来把结果写回对应请求行，避免因批顺序配错商品。

`DIRTY_VALUES` 是运行时设置，解释与具体字段处理结合；`COERCE` 并不是“字符串都能变为任意类型”。涉及大小或精度时，schema type 与解析所要求的表示必须先相合。动态字段处理时也考虑 `DIRTY_VALUES`，但因为字段尚未声明，它需要推断类型或确认新类型是否允许；可选的动态规划不等于每一类对象都能成功被编码成字段。

### 元数据、对应表与查询字段

持久集合 meta 表达输出和后续加载需要的声明，包括字段与默认排序。内存中另有 `dynamic_fields`，其中 regexp 模式或 auto 规则并非普通命名字段可随便泛化。索引类别进一步决定哪些节点和值可被读取：`search_index` 关键词树、`numerical_index` 值树、地理词项等不会因新 Schema 的存在而自动填充。外部业务 ID→内部序和内部序→JSON 保存在 Store 不同键，这些内容不是词树的一部分。

`filter` 入口取字段名与文字表达式，经解析后提供值或比较器。`sort_by` 记录字段、方向或缺失值策略。数值过滤把字面数转为相应值，字符串做分词或取分面结构，地理把经纬度转成 S2 项，之后还会准确检查点。`do_filtering` 在对应索引缺失时直接跳过该条件，所以不能把跳过分支当成字段已验证。无效参数可前置报 4xx，无命中则正常是空数组。

`include_fields`、`exclude_fields` 是查询时选输出字段的集合，原始响应对象由命中的内部 ID 加载后处理。它不同于授权、写入规范和动态 Schema。`Collection::get_summary_json` 是字段描述和文档数，不展示这次查询在哪个字段忽略了哪些值。

## 怎么实现的

### 从输入入口到单条失败

`to_doc` 接受 `operation`、`dirty_values` 以及可选的路径 ID。JSON 语法错或根不是对象在入口失败，字段文本与目标类型不合则交由下面校验。返回的 `doc_seq_id_t` 包括内部序号与是否新建两个分量。需要保留旧值时会查 `get_document_from_store` 并放入 `old_doc`，存储错误、缺项与正常存在要分别处理。

`add_many` 按每批文档遍历，识别 id 重复，一次可先处理至某个边界；实际 `batch_index` 对内存写盘分支进行执行。单文档调用 `add` 亦调用 `add_many`，可返回一个对象或错误信息。批量回报的 `num_imported` 是 success 条数的累加语句 `num_indexed == json_lines.size()`，逐条 JSON 中记录 `code`、`error`；解析失败等可能已经被写入该行的 response。不要把只看到总体 false 当作任何字段都没变，后续记录可能成功或某条失败的补偿触及其他表。

### 可选值和数值要求如何具体落实

校验层先看文档是否存在默认排序字段。缺少可选的默认值是否是合法的取决于该操作和是否配置；启用排序数字字段还要经过数值转换及建立 `points` 的步骤。对 INT32/INT64 转法，显式 `is_number_integer()` 是快速匹配分支；其它表示须经 `coerce_*` 判断。浮点字段允许整数等数字，会再按 float 解释，但 float 的取值变化和精度限制不能被当作原值无损。`coerce_*` 函数会把不能接收的类型交由 DROP/REJECT 设置处理，部分数组元素也会走相应分支；最终结果是写进记录的成功/失败位。

optional 的 null 在校验中可擦去这个字段，在更新时则不直接删 JSON 的键，而要保留键供后续字段合并或删除识别。合并对象或不支持自动处理的空值不等同缺字段；若处理完仍缺必需字段会拒绝。一个 optional 字段失去值也可能是从旧值变为无值，并不是删除记录。这个分叉使读取正文、分面计数与过滤中看到的现象可能不同，诊断时应同时确认是新增、更新还是丢弃数组元素。

### 维护 Schema 与运行时对象

`Collection` 的 `alter` 在独占锁中检查增加、删除、修改字段的请求，先应用增删再处理重索引设置。`batch_alter_data` 建立必要的空索引结构，扫描持久正文按批更新旧字段，并在末尾写出元信息。动态探测和修改字段都会改变当前内存对象，不只是改变入口的一份声明。`refresh_schemas` 按字段类型和用途构造或清理这些索引，一个字段调用的结果不等于独立建了另一个数据库。

`validate_and_standardize_sort_fields` 会校验当前排序词、读实际 sort 和缺省排序、确定标准顺序。Search 的 query_by、facet、group、include/exclude 与后置处理有各自输入规则。属性上合法也不代表完整查询可使用同一`sort_by`表达式，代码对括号内的 geo/text match 等从名称取字段而不是做自由文本解码。尤其别把标为 facet 就认为任意排序方向可接受，或者因某个字段进入 String-index 对照表而认定它只能用来做文本匹配。

### 用边界来建模运行语义

索引层负责按字段路径建立词项、数值或数组贡献。内存成功后才尝试写正文，持久化失败可通过 `remove_document(..., false)` 删除刚建的新文档索引，更新时再试着回建旧文档。它不会撤销输入入口在失败决定之前完成的外部业务操作，也不保证重新索引旧文档一定成功。对库存、订单等写入，要记录结果和重试影响，避免因超时再次执行成功但未收到响应的请求。

在副本和批量索引器层面，写入请求仍经 Raft 任务与后台捕集进入集合；查询查看本地的当前状态，另有副本的追赶规则。这里不展开副本同步。Schema 约束在哪个对象上通过，不意味着不同主机同一时间的写入、快照加载以及外存派生字段都已经一致。要表现稳定可用，除了校验和输入，需把默认、数据老化、恢复与观察点一起考虑。

## 一次操作里数据怎么变

**先正确解析并规范化了字段。** 用户提交标题、价格与可选标签，新键命中自动规则后记录可能获得声明。required 不缺、类型经兼容逻辑接收，但某个字符串不符合数值要求则先被标记错误，后面的查询与保存都不会为它增加新的投影。业务响应可能是逐行的一对一结果；即使批量接口作为一个 HTTP 响应，这不使得各文档的输入与输出一定相同。

**有旧文档的更新没有按字面覆盖。** 旧值先供重新索引和必要补偿读取，新值按操作类型验证；若可选字段显式为空，需走对保留的键的判断。处理中有放弃一个值、拒绝整条或改变整篇的选项；每项影响真正的字段内容和字段索引。保存成功也不意味着用户改的是另一副本、外部模型向量或给 UI 的 include/exclude 全局设定。更新后的标签可以正确用于字符串检索，数字排序仍需按目标元数据核对。

**读请求用同一种 Schema，却有不同的核对。** query_by 命名要求字段和类型；filter_by 通过独立的表达式解析与相应索引路径；sort_by 查 allow 排序和目标字段，输出只投影所请求部分。过于严格的权限或表达式错误可读成 HTTP 4xx，不等于候选池中想到的具体文档是否存在；精确结果表明的是此查询这些限制下的命中。从全文查找得到一个候选而无法 helpful sort，可以同时为真，因为两者依赖的性质不同。

**保存元信息失败的动态字段是异常窗口。** 发现新键后，内存 Schema 可能已经变了，但写库的元信息或后续新索引路径可能失败。此时正文仍可能找不到新属性；尝试查询时索引和字段检查也会指出该阶段。不要用一个已修改的 schema 或某条原文出现就断定可用。适当修复由拥有这层的写流程进行，本页不提供一个自动回滚任意部分结果的事务保证。

## 关键取舍

- **按字段做局部拒绝、归一和忽略，保留细粒度导入能力。** 单条坏值不必总是退回到整个初始 Schema 拒绝；但可接受的范围会随 type、字段角色和选项变化。既然允许补值、丢弃与直接拒绝，就必须保留逐条原因，知道是哪一次投影失败，而不是只看一个汇总结论。
- **用动态模式发现新键，减少每一次新增属性的预先 migration。** 这让 schema 声明跟上文档形状，但动态变更要写元信息、创建索引并影响查询，错误可能落在不同时机。正则及其默认值、nullable 与显式空值的分支会让“新数据”不是全接受，不能仍期待与普通字段完全同等的可选组合。
- **分开写入、值投影与查询条件，以便各自做特定索引。** 同份业务文本可以出现在逐 ID 正文、关键词和排序结构中，但读它们的检查分别做。代价是面对同样的缺失不能只归到一处；诊断需要数据库回读、搜索命中和是否允许该字段查询三项并看。

## 边界与常见误解

- **“Schema 通过就会写入所有 JSON 属性，类型只配一个标记。”** 未知键需要动态/备用模式，类型合法、可搜索、可分面和可排序的条件也不全相同。默认字段、array 子形状、整数界限与 `dirty_values` 有局部行为；JSON 正确不等于可以解成每种数值。
- **“DROP/COERCE 都只是跳过，optional 是任何位置都可以缺；UPDATE 类也全部重新检测。”** 值可在字段、数组元素和整条文档层面被拒绝或清除。optional null、缺项和显式字段删除有三个分支，新值索引与 update/merge 的保存不完全相同。具体操作决定是查旧记录、合并差异还是创建，不是名字里带 upsert 就忽略已有 ID。
- **“字段在 Schema 中、可过滤或能输出，就能按任意方式查。”** query_by 限于可索引的文本，sort_by 另有 sort 标记；filter 表达式有自己的字段与值路径。include_fields/exclude_fields 是输出裁剪，`filter_by` 是候选条件，`facet_by` 的结果计数也不是原文字段数。不能因搜出同一篇文章看出所有模式。
- **“批量里的失败已原子回滚，HTTP 错误必表示该字段和任何派生数据都没有改。”** 校验失败是记录级结果，动态修改、内存索引与底层写正文的失败范围不同。`to_doc` 的成功只证实当前输入步骤，最终搜索也有自己的条件与响应规则。具有批式 API 不保证单事务提交，重试仍需要看清上一次效果。

## 源码落点

- `src/collection.cpp`：`Collection::to_doc`、`add_many`、`detect_new_fields`、`validate_and_standardize_sort_fields`、`Collection::search`、`prune_document`；字段怎样经过身份、类型、可选和动态检查。
- `src/collection_manager.cpp`：`json_to_collection`、`load_collection` 与参数解析，将声明及其校验接入真实的集合对象。
- `src/field.cpp`、`include/field.h`：`field`、`json_field_to_field`、过滤式解析；描述与实际字段行为怎么衔接。
- `src/index.cpp`：`validate_index_in_memory`、`index_field_in_memory`、`do_filtering`、`numerical_index` 和文本树，区分同一值在索引和查询中实际如何被使用。

## 参考

- [Typesense Collection 写入与查询](https://github.com/typesense/typesense/blob/main/src/collection.cpp)：ID、字段处理、动态规则与查询边界。
- [Typesense CollectionManager 载入与参数解析](https://github.com/typesense/typesense/blob/main/src/collection_manager.cpp)：集合 Schema 建立及搜索参数解析。
- [Typesense Field 定义](https://github.com/typesense/typesense/blob/main/src/field.cpp)：字段选项默认、JSON 字段解码和过滤表达式。
- [Typesense Index 实现](https://github.com/typesense/typesense/blob/main/src/index.cpp)：字段预处理、投影与筛选。

## 与主核 / AI 的关系

AI 应用的 RAG 索引常有自己的 JSON 模式、缺省标签和动态字段。文档通过校验而检索没命中时，先确认它是否真的进了目标索引，而不是直接更换 embedding 模型或反复改写 prompt。Typesense 的这部分可借鉴给多字段支持材料的可解释设计：分别保存原文、投影、查询条件与输出裁剪；动态属性写入涉及多个组件时要明确失败的效果。对于副本读取、分层缓存、数据和模型版本，它们各自需要验证，文档 schema 正确并没有替任何模型给出全局一致性或召回效果的证明。
