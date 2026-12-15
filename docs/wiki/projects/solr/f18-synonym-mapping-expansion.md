---
project: solr
feature: synonym-mapping-expansion
title: 同义词扩展的映射
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/rest/schema/analysis/ManagedSynonymGraphFilterFactory.java
    symbols: [ManagedSynonymGraphFilterFactory, SYNONYM_MAPPINGS, IGNORE_CASE_INIT_ARG, CasePreservedSynonymMappings, getMappings, SynonymManager, onManagedDataLoadedFromStorage, applyMapUpdates, applyListUpdates, getStoredView, applyCaseSetting, ManagedSynonymParser, parse, mapsToItself, delegate, onManagedResourceInitialized, create]
  - path: solr/core/src/java/org/apache/solr/rest/schema/analysis/BaseManagedTokenFilterFactory.java
    symbols: [BaseManagedTokenFilterFactory, handle, inform, getResourceId, getManagedResourceImplClass, registerManagedResource]
  - path: solr/core/src/test/org/apache/solr/rest/schema/analysis/TestManagedSynonymGraphFilterFactory.java
    symbols: [TestManagedSynonymGraphFilterFactory, testManagedSynonyms, endpoint, ignoreCase, managedMap]
  - path: solr/core/src/test-files/solr/collection1/conf/schema-rest.xml
    symbols: [ManagedSynonymGraphFilterFactory, SynonymGraphFilterFactory, synonyms, expand, managed]
---

# 同义词扩展的映射

## 先讲个场景

用户在搜索框里输入 `happy`，但库里那篇文档写的是 `cheerful`——字面上一个词都不重合，普通倒排查询注定漏掉它。同义词扩展要解决的就是这件事：配一张表把 `happy` 映射到 `glad`、`cheerful`、`joyful` 一组等价词，查询时把 `happy` 展开成这四个词一起去查，命中任意一个都返回文档。Solr 里这件事有两个层面。一个是**静态文件**层面：在 schema 的查询分析器里挂 `SynonymGraphFilterFactory` 指向一个 `synonyms.txt`，随配置文件发布。另一个是**运行时托管**层面：挂 `ManagedSynonymGraphFilterFactory`，通过 REST 接口 `/schema/analysis/synonyms/<handle>` 在线增删改映射，不必重启核心。这一页聚焦后者，因为它把"映射表"变成了一份真正的资源：有 JSON 存储格式、有大小写策略、有显式映射与等价映射两种展开方向，还有核心初始化时的一次性构建。理解这些，才能回答"为什么我加了同义词要 reload 才生效""为什么 `happy => glad` 和 `happy, glad` 的结果不一样"这类问题。

<figure class="wiki-viz" data-viz="solr-synonym-mapping-relations" data-kind="graph-relate" data-title="同义词组到词项集合的展开关系"></figure>

## 一句话职责

`ManagedSynonymGraphFilterFactory` 把 REST 管理的同义词映射（`synonymMappings`）经 `ManagedSynonymParser` 喂给 Lucene 的 `SynonymGraphFilterFactory`，在查询分析链里把一个查询词展开成一组词项，其中"包含自身"的等价组用 `includeOrig=true`、`=>"` 显式映射用 `includeOrig=false`。

## 机制是什么

### 两座桥：过滤器工厂与托管资源

`ManagedSynonymGraphFilterFactory` 同时扮演两个角色。它继承 `BaseManagedTokenFilterFactory`，后者又继承 Lucene 的 `TokenFilterFactory` 并实现 `ResourceLoaderAware` 与 `ManagedResourceObserver`。基类构造函数从参数里 `require(args, "managed")` 取出 `handle`（schema 里写的 `managed="englishgraph"` 中的 `englishgraph`），并要求参数被取空，否则抛 `Unknown parameters`。`inform(ResourceLoader)` 不直接加载数据，而是把这个组件"需要被托管"的事实注册进 `SolrResourceLoader` 的 `getManagedResourceRegistry()`：`registerManagedResource(getResourceId(), getManagedResourceImplClass(), this)`。`getResourceId()` 由子类实现为 `/schema/analysis/synonyms/` 加 `handle`——这正是测试里用的端点路径。这个设计的要点是：**工厂本身不持有映射数据，它只是向 RestManager 登记"我在这个路径上需要一个托管资源"，真正的增删改查由托管资源负责**。

### SynonymManager：一份带大小写保留能力的映射表

真正存数据的是内部类 `SynonymManager`，它继承 `ManagedResource` 并实现 `ChildResourceSupport`。字段 `synonymMappings` 是 `Map<String, CasePreservedSynonymMappings>`。这里套了一层 `CasePreservedSynonymMappings`，它内部又是 `Map<String, Set<String>> mappings`：外层 key 已经按大小写策略归一化，内层却保留原始 key。这样设计是为了在 `ignoreCase=true` 时既能按小写 key 聚合查找，又能记住每个原始大小写词各自映射到了什么。`getMappings(ignoreCase, key)` 在 ignoreCase 为 true 时：若整个 map 只有一个条目就直接返回它（常见的快路径），否则把所有大小写变体的映射并进一个 `TreeSet` 返回；为 false 时只返回精确 key 的映射。测试里先 PUT `sad→unhappy` 再 PUT `SAD→bummed`，随后 GET 子资源 `/sad` 得到 `['bummed','unhappy']` 的并集，正是这条分支的直接证据。

### 加载与更新：单值、列表、非法类型三条路

`onManagedDataLoadedFromStorage` 在资源从存储加载时把 JSON 转成内存结构。它先校验 `format`，非 `solr` 一律 `BAD_REQUEST`；`ignoreCase` 缺省时补 `false`。然后遍历每个 entry：value 必须是 `List`，否则 `SERVER_ERROR`；把列表装进 `TreeSet`（顺手去重排序），按 `applyCaseSetting(ignoreCase, key)` 归一化的 key 存进 cpsm。运行时更新走 `applyUpdatesToManagedData`：`List` 走 `applyListUpdates`（列表里每个词都变成映射到整张词表的一个 key），`Map` 走 `applyMapUpdates`（逐 key 处理 value，允许单个字符串或字符串数组），其他类型一律 `BAD_REQUEST`。这两条入口分别对应 REST PUT 一个词表和一个映射对象的用法。`getStoredView()` 是把带大小写保留的结构摊平回 `Map<String, Set<String>>` 用于持久化，`storeManagedData(getStoredView())` 在删除后回写。

### 核心初始化时构建 SynonymMap

`onManagedResourceInitialized` 只在核心初始化时调用一次。它往 initArgs 里加三项：`synonyms` 指向资源 id、`expand` 固定为 `"false"`、`format` 固定为 `"solr"`，然后把所有值 `toString()` 收进 `filtArgs`。接着创建一个匿名 `SynonymGraphFilterFactory` 子类，覆写 `loadSynonyms` 让它用 `ManagedSynonymParser` 而不是去读文件：`parser.parse(null)`（注释明说传 null 安全，因为没有实际 Reader 要解析），`return parser.build()`。最后 `delegate.inform(res.getResourceLoader())`。`create(TokenStream)` 只在 `delegate != null` 时转发给 `delegate.create(input)`，否则抛 `IllegalStateException`。这段是运行时同义词"只在核心初始化时构建一次"的源码依据——所以测试里新增同义词后要 core reload 才能查到，映射在运行期改了但 SynonymMap 不会自动重建。

<figure class="wiki-viz" data-viz="solr-synonym-map-build-steps" data-kind="step-machine" data-title="托管映射构建成 SynonymMap 的步骤"></figure>

### 显式映射与等价映射的方向差别

`ManagedSynonymParser.parse` 是理解"两种展开方向"的关键。它遍历每个 `CasePreservedSynonymMappings` 的每个 entry：先 `boolean mapsToItself = entry.getValue().contains(entry.getKey());`——如果映射集合里**包含 key 自己**，说明这是一个"等价词组"（`happy, glad, cheerful` 这种），否则是"显式映射"（`happy => glad` 这种单向替换）。对每一项先用 `analyze(...)` 按配置的 analyzer 归一化（大小写、词干等），得到 `casedTerm` 与 `casedMapping`。当 `mapsToItself` 为 true 时，只在两者不同才 `add(casedTerm, casedMapping, true)`——第三个参数 `includeOrig=true` 让原词保留自己的上游类型，只给注入的同义词打上 `SYNONYM` 标记；当为 false 时直接 `add(casedTerm, casedMapping, false)`，`includeOrig=false` 表示**用映射词替换原词，原词不再进入词流**。这就是 `happy, glad` 与 `happy => glad` 的本质差别：前者查询时原词仍在、再加同义词，召回变宽；后者原词被映射词取代，查的其实是另一组词。

## 数据结构长什么样

### 一层归一化的 Map 套一层保留大小写的 Map

用测试里的例子把结构画出来：PUT `{"happy":["glad","cheerful","joyful"]}` 后，`synonymMappings` 里有一个 key `happy`（归一化后仍是 happy），值是 `CasePreservedSynonymMappings`，其 `mappings` 里有一条 `happy → {cheerful, glad, joyful}`（TreeSet 排序去重）。再 PUT `{"sad":["unhappy"],"SAD":["bummed"]}` 且 `ignoreCase=true` 时，两条 key 归一到同一个 `sad`，内层 `mappings` 里同时有 `sad → {unhappy}` 与 `SAD → {bummed}`。`getStoredView()` 摊平后是 `{"sad":{"unhappy"},"SAD":{"bummed"}}` 这样的结构；`getMappings(true, "sad")` 则返回两个集合的并集。这种双层结构在"既要不区分大小写地查、又要原样回显每个词的映射"之间取得了平衡。

### 关键常量与参数

| 常量/参数 | 值 | 作用 |
|---|---|---|
| `NAME` | `managedSynonymGraph` | SPI 名，schema 里 class 用 |
| `SYNONYM_MAPPINGS` | `synonymMappings` | REST 响应里映射表的字段名 |
| `IGNORE_CASE_INIT_ARG` | `ignoreCase` | 是否忽略大小写，缺省 false |
| `managed`（基类 require） | 如 `englishgraph` | 决定 REST 端点路径与资源 id |
| `expand`（初始化时写死） | `false` | 交给 Lucene 工厂的展开参数 |

`format` 也有讲究：加载时只接受 `solr`，其他值直接 `BAD_REQUEST`；初始化时又把它写回 filtArgs 为 `solr`。这保证托管映射的序列化格式与 Lucene 解析器期望的一致——解析器拿到的是已经归一化成 `CharsRef` 的词项边，而不是需要再分词的文本文件。`handle` 作为基类的 protected 字段，从构造期一直带到 `getResourceId()`，它是同一 schema 里区分多份同义词资源的唯一标识：两个 `managed` 名不同，就有两条独立 REST 端点、两份 `SynonymManager`、两张 SynonymMap。反过来说，想让多个字段共享一份同义词表，就给它们配同一个 `managed` 名，注册表按资源 id 归一，不会建出重复副本。这一点和那种"每个字段各自持有一份字典"的过滤器不同，是托管资源模型带来的天然共享能力。

### 静态配置与托管配置并存的 schema

测试用的 `schema-rest.xml` 里，`text_en` 字段类型的查询分析器挂了静态 `SynonymGraphFilterFactory synonyms="synonyms.txt" ignoreCase="true" expand="true"`，索引分析器里同义词那段是被注释掉的——即"只在查询侧展开"。而另一个字段类型挂的是 `ManagedSynonymGraphFilterFactory managed="englishgraph"`。两者可以在同一个 schema 里共存：前者从文件读，后者从 REST 资源读。这个并存的现实解释了为什么 `expand` 参数在一处是 true、在托管实现里却被写死成 false——托管侧把"是否展开"的决定权收到了 `mapsToItself` 判断里，而不是暴露给用户配置。还有一个容易忽略的细节：静态过滤器在索引与查询两侧都可以挂，但这两段配置必须一致；`schema-rest.xml` 的注释明确建议"只在查询时应用同义词"时把索引侧的过滤器连同 `FlattenGraphFilterFactory` 一起注释掉，因为索引侧展开会把同义词写进倒排，查询侧再展开一次就会双重放大。托管实现因为只在查询侧注册过滤器，天然避开了这个双重展开陷阱。

### 映射形态的三次变换

同一份同义词在数据流的三个位置有不同形态：REST 请求体是 JSON 对象（`{"happy":["glad"]}`），内存里是双层 map（`synonymMappings` → `CasePreservedSynonymMappings` → `TreeSet`），SynonymMap 里是 `CharsRef` 词项到 `CharsRef` 词项的有向边。三次变换分别发生在 `applyUpdatesToManagedData`（JSON→内存）、`parser.build()`（内存→SynonymMap）、`SynonymGraphFilter.create`（SynonymMap→词流）。每一步都只做一件事：第一步管大小写与去重，第二步用 analyzer 归一化并决定 includeOrig，第三步在查询时把边展开成词元。把这三步分开看，排查"映射改了但没生效"就容易定位：GET 端点看内存对不对，reload 看 SynonymMap 重建没有，分析接口看词流里有没有同义词。

<figure class="wiki-viz" data-viz="solr-synonym-explicit-vs-equivalent" data-kind="flow-chart" data-title="显式映射与等价映射的展开方向差别"></figure>

## 怎么实现的

### 第一步：schema 里声明过滤器并给出 managed 名

一切从字段类型的分析器声明开始。用户写 `<filter class="solr.ManagedSynonymGraphFilterFactory" managed="englishgraph"/>`。`FieldTypePluginLoader` 按 SPI 名 `managedSynonymGraph` 实例化工厂，构造时基类从 args 里取走 `managed`，剩下的必须为空。这一步决定了端点：工厂后面会把自己注册到 `/schema/analysis/synonyms/englishgraph`。若同一个 schema 里配置两个不同 `managed` 名的实例，就会注册两个独立资源，各自一份映射表；若两个实例用同一个名，基类注释明确说"不希望同一资源有 10 份拷贝"——注册表按资源 id 归一，避免重复。

### 第二步：inform 阶段注册托管资源

核心初始化分析器链时，Lucene 会调用实现 `ResourceLoaderAware` 的工厂的 `inform(ResourceLoader)`。`BaseManagedTokenFilterFactory.inform` 把 loader 转成 `SolrResourceLoader`，调 `getManagedResourceRegistry().registerManagedResource(getResourceId(), getManagedResourceImplClass(), this)`。`getManagedResourceImplClass()` 由子类返回 `SynonymManager.class`。注册之后 RestManager 负责在合适时机创建资源实例、从存储加载数据，并在数据就绪时回调观察者的 `onManagedResourceInitialized`。注意这一步**没有创建 SynonymMap**——它只完成"声明需要一份托管数据"的登记。

### 第三步：SynonymManager 从存储加载映射

RestManager 创建 `SynonymManager` 时调用其构造，继而触发 `onManagedDataLoadedFromStorage(initArgs, managedData)`。方法里先取 `format`，只认 `solr`；`ignoreCase` 缺省补 false。然后遍历 `managedData` 的每个 entry，value 必须是 `List`，转成 `TreeSet<String>`，按 `applyCaseSetting(ignoreCase, key)` 得到归一化 key，取或建 `CasePreservedSynonymMappings`，把 `key → sortedVals` 放进内层 map。日志里记下 `Loaded {} synonym mappings for {}`。这一步把持久化的 JSON 变成内存里的双层 map，同时埋下大小写策略：归一化只发生在外层 key，内层保留原始 key。

### 第四步：REST 增删改走 applyUpdatesToManagedData

运行时 PUT 一个映射对象会走到 `applyUpdatesToManagedData(updates, ignoreCase)`。`updates` 是 `List` 就逐词调 `applyListUpdates`：每个词先 `applyCaseSetting`，取出或新建 cpsm，把整张词表做成 `TreeSet` 放到 `cpsm.mappings.put(origTerm, treeTerms)`——列表写法的语义是"这些词互为同义词"。`updates` 是 `Map` 就逐 key 调 `applyMapUpdates`：value 为 String 就加单值，为 List 就加多值，其他类型抛 `BAD_REQUEST`。每条实际改动都置 `madeChanges=true`，方法最后 `return madeChanges ? getStoredView() : null;`——没改动返回 null，让上层知道不必回写存储。`doDeleteChild` 在删除后调 `storeManagedData(getStoredView())` 持久化。`doGet` 不带 childId 时返回 `buildMapToStore(getStoredView())` 包在 `SYNONYM_MAPPINGS` 字段里，带 childId 时返回 `getMappings(ignoreCase, childId)`（ignoreCase 下是大小写变体的并集），查不到抛 `NOT_FOUND`。

### 第五步：核心初始化回调构建 SynonymMap

数据就绪后，`onManagedResourceInitialized(initArgs, res)` 被调用。它往 initArgs 加 `synonyms`=资源 id、`expand`="false"、`format`="solr"，把所有条目 `toString()` 收进 `filtArgs`，然后建匿名 `SynonymGraphFilterFactory`：覆写 `loadSynonyms(loader, cname, dedup, analyzer)`，里面 `new ManagedSynonymParser((SynonymManager) res, dedup, analyzer)` 后 `parser.parse(null)`、`return parser.build()`。接着 `delegate.inform(res.getResourceLoader())` 让 Lucene 工厂完成自己的初始化。`create` 方法对此做守护：`delegate == null` 时抛 `IllegalStateException` 说明没初始化正确。这条链说明托管同义词的 SynonymMap 是**核心初始化时一次性构建**的，运行期 REST 改映射只改了 `SynonymManager` 里的数据，不会触发 `parser.build()` 重跑。

### 第六步：ManagedSynonymParser 把映射写进 SynonymMap

`ManagedSynonymParser.parse` 是真正把映射变成词项边的地方。对每条 `entry`：先 `boolean mapsToItself = entry.getValue().contains(entry.getKey());` 判断这个 key 是否在自己的映射集合里——在，说明是等价组；不在，说明是单向的显式映射。然后 `CharsRef casedTerm = analyze(applyCaseSetting(ignoreCase, entry.getKey()), new CharsRefBuilder());` 用配置的 analyzer 归一化 key；对 `entry.getValue()` 里每个 mapping 同样 `analyze` 成 `casedMapping`。接着按方向分叉：`mapsToItself` 为 true 时，`if (!casedTerm.equals(casedMapping)) add(casedTerm, casedMapping, true);`——跳过自身（避免把自己加进自己），其余用 `includeOrig=true` 添加；为 false 时 `add(casedTerm, casedMapping, false)`。注释解释了 `includeOrig=true` 的用意：让原词保留上游 type，只有注入的同义词被标记为 `SYNONYM`，这样 FlattenGraphFilter 等下游组件能区分谁是谁。

### 第七步：查询分析链里展开词项

运行期查询走到这个过滤器时，`create(input)` 转发给 `delegate.create(input)`，也就是 Lucene 的 `SynonymGraphFilter`。它读取第五步构建好的 SynonymMap，在词流里遇到 `happy` 就按映射产出对应的词项序列。等价组（`happy, glad, cheerful`）产出 `happy`（原词，`includeOrig=true` 保留）加上 `glad`、`cheerful`；显式映射（`happy => glad`）只产出 `glad`，原词被替换。因为过滤器在查询侧，展开后的词项直接进入后续查询构造，命中其中任一同义词都能召回文档。这里有个重要的时序事实：映射在 runtime 改了，但 SynonymMap 是初始化时构建的，所以要让新映射参与查询必须 core reload——测试里"added synonym gets expanded on the query side after core reload"就是这个意思。

### 第八步：大小写策略贯穿加载、更新、解析三处

`ignoreCase` 不是一个只在查询时生效的开关，它在三个地方都起作用。存储加载时 `applyCaseSetting(ignoreCase, key)` 决定外层 key 是否小写；REST 更新时 `applyCaseSetting` 决定新词落到哪个归一化 key；解析时 `analyze(applyCaseSetting(ignoreCase, ...))` 决定写进 SynonymMap 的词项形态。`CasePreservedSynonymMappings.getMappings(ignoreCase, key)` 又让 GET 子资源在 ignoreCase 下返回所有大小写变体的并集。测试里先确认 `initArgs/ignoreCase==false`，再 PUT `{"initArgs":{"ignoreCase":true}}` 改成 true，然后 PUT `sad` 与 `SAD` 两个条目，GET `/sad` 拿到并集——这条链验证了大小写策略是资源级别的运行时属性，而不是写死在分析器里。

### 第九步：与静态 SynonymGraphFilterFactory 的分工

同一个 schema 里静态与托管两种同义词可以并存。静态 `SynonymGraphFilterFactory` 从 `synonyms.txt` 读，支持 `expand=true/false` 让用户显式指定；托管实现把 `expand` 写死为 false，把展开方向交给 `mapsToItself` 判定。为什么这么设计？因为托管映射以 JSON 对象形式存在，天然表达"key 映射到一组 value"的单向关系；当 value 里包含 key 自己时才是等价组。这比让用户再配一个 expand 参数更贴合 REST 的数据模型。代价是用户若想要静态文件那种纯粹的等价组行为，得保证把词自己也写进 value 列表——`applyListUpdates` 把整张词表设为每个词的映射，正好满足这一点。

## 一次操作里数据怎么变

跟踪一次 REST PUT 加查询的链路，看六个量：端点、请求体、内存结构、SynonymMap、查询词项、命中文档。

| 阶段 | 输入 | 输出 | 改了什么 |
|---|---|---|---|
| REST PUT | `PUT /schema/analysis/synonyms/englishgraph` + `{"happy":["glad","cheerful"]}` | 返回 `responseHeader/status==0` | 触发 `applyUpdatesToManagedData` |
| 内存更新 | JSON Map | `synonymMappings["happy"].mappings["happy"]={glad,cheerful}` | 按 `applyCaseSetting` 归一化 key，value 进 TreeSet |
| 持久化 | `getStoredView()` | 摊平的 `Map<String,Set<String>>` | `storeManagedData` 回写 |
| 核心 reload | 资源就绪 | `ManagedSynonymParser.parse` 建出 SynonymMap | happy→glad/cheerful 两条边，includeOrig=true |
| 查询展开 | 查询词 `happy` | 词项 `happy` + `glad` + `cheerful` | 等价组保留原词并注入同义词 |
| 命中 | 文档里只有 `cheerful` | 文档被返回 | 同义词词项命中倒排索引 |

再看这张表在内存里的落地形态。`applyMapUpdates` 处理 `{"happy":["glad","cheerful"]}` 时，先对 key 做 `applyCaseSetting`，取出或新建 `CasePreservedSynonymMappings`，再对每个 value 调 `output.add(strVal)`——`TreeSet` 的 `add` 同时完成去重与排序，所以无论 PUT 时写的顺序如何，内存里都是排好序的 `{cheerful, glad}`。测试里 PUT 的是 `[glad, cheerful, joyful]`，GET 回来变成 `['cheerful','glad','joyful']`，正是 `TreeSet` 排序的痕迹。`getStoredView()` 把双层结构摊平时，对每个 cpsm 的每个 entry 调 `storedView.put(entry.getKey(), entry.getValue())`——内层 key 保留原始大小写，所以 `sad` 与 `SAD` 在持久化视图里是两条独立记录。这张表从 REST 请求体到内存、再到磁盘、再到 SynonymMap，形态一路变化但语义不变，理解每一步的变换点，才能定位"改了没生效"到底停在哪一步。

把这张表再往下一层看 Lucene 侧发生了什么。`SynonymGraphFilter` 拿到查询词 `happy` 的 `CharTermAttribute`，在 SynonymMap 里查到一条边，于是产出 `happy`（上游类型原样保留）、`glad`、`cheerful`（打上 `SYNONYM` 类型标记）三个词元，后两个的位置增量是 0，与 `happy` 同位置。下游的 `FlattenGraphFilterFactory` 或短语查询会依据这些标记与位置决定怎么处理——这也是 `includeOrig=true` 的注释特意强调"保留上游 type、只给注入词打 SYNONYM"的原因：下游能据此区分原词与注入词，避免短语查询把同义词当成真实相邻词。如果换成显式映射 `happy => glad`，词流里只剩 `glad` 一个词元，原词彻底消失，查的其实已经不是用户输入的那个词了。这一层解释了为什么同义词配置不只是"召回变宽"，它还会通过位置与类型标记影响短语、高亮等下游组件。

三个观察点。**第一，运行期 PUT 不会立刻改变查询**：`SynonymMap` 在 `onManagedResourceInitialized` 里构建一次，`create()` 只是转发给持有那份 map 的 delegate；要让新映射进查询必须 reload。**第二，`includeOrig` 决定原词去留**：等价组里 `happy` 自己也在映射集合中，`mapsToItself=true`，于是 `add(..., true)` 保留原词；显式映射 `happy => glad` 里集合不含 happy，`add(..., false)` 把原词替换掉。**第三，大小写策略是资源属性**：`ignoreCase` 从 initArgs 来，可在运行时通过 REST 改，且同时影响 key 归一化与 GET 返回形态——测试里 `sad`/`SAD` 分存却在 `/sad` 查询里合并，就是这个原因。

## 关键取舍

**源码事实**：`ManagedSynonymGraphFilterFactory` 的 `expand` 在初始化时写死 false；展开方向由 `ManagedSynonymParser` 的 `mapsToItself`（映射集合是否含 key 自己）决定；托管映射的 SynonymMap 只在 `onManagedResourceInitialized` 构建一次；`ignoreCase` 缺省 false 且可在运行时改；`getMappings` 在 ignoreCase 下对多大小写变体取并集。

**架构推论**：把"是否展开"的判断从用户参数（静态工厂的 `expand`）搬到数据结构本身（value 是否含 key），让 REST 数据模型自描述。好处是映射的语义跟着数据走，一份 JSON 就能表达等价组与单向替换；代价是用户得理解"要把词自己也写进 value 才是等价组"这个不太直观的约定。

**取舍点**：SynonymMap 只在核心初始化时构建，换来查询期零重建开销与全集群一致的分析语义（类注释明确说 distributed 环境下不希望各服务器用不同同义词集）。代价是 REST 改映射后必须 reload 才生效——牺牲实时性换一致性与 simplicity。

**架构推论**：`CasePreservedSynonymMappings` 用两层 map 保留大小写，让"归一化查找"与"原样回显"共存。这是典型的"读路径用规范化 key、写路径保留原始值"模式，代价是结构比单层 map 复杂，`getMappings` 要分快路径与并集路径。

## 边界与常见误解

- **以为 REST 加了同义词立刻能查到**：其实 SynonymMap 在 `onManagedResourceInitialized` 里一次性构建，`create()` 只转发给持有该 map 的 delegate；新映射要 core reload 后才会被 `parser.build()` 收进去。
- **以为 `expand=false` 就等于不展开**：其实 `expand` 是交给 Lucene 工厂的固定参数，展开方向由 `ManagedSynonymParser` 的 `mapsToItself` 决定；等价组仍会注入同义词。
- **以为 `happy => glad` 和 `happy, glad` 一样**：其实前者映射集合不含 happy（`mapsToItself=false`），`includeOrig=false` 让原词被替换；后者含 happy，`includeOrig=true` 保留原词并追加同义词，召回更宽。
- **以为 `ignoreCase=true` 会把所有词合并成一条**：其实归一化只发生在外层 key，内层 `mappings` 保留每个原始大小写词；GET 子资源才把变体并集返回，`sad` 与 `SAD` 仍分存。
- **以为托管同义词从 synonyms.txt 读**：其实 `loadSynonyms` 被覆写成用 `ManagedSynonymParser` 从 `SynonymManager` 的数据构建，`parse(null)` 明确不读任何 Reader；静态文件那条是另一个工厂 `SynonymGraphFilterFactory` 的事。
- **以为工厂自己管理映射数据**：其实它只在 `inform` 里注册"需要被托管"，真正的数据在 `SynonymManager`（`ManagedResource` 子类）里，工厂通过 `onManagedResourceInitialized` 回调拿到构建好的资源。
- **以为 replace 写法也能召回原词**：其实 `happy => glad` 这类显式映射集合不含 key，`mapsToItself=false`，`add(..., false)` 让原词被映射词替换；只有等价组写法才保留原词，选错写法会让"搜 happy 找不到写着 happy 的文档"。
- **以为 `format` 参数可以随意填**：其实 `onManagedDataLoadedFromStorage` 只认 `solr`，其他值一律抛 `BAD_REQUEST`；初始化时又把 `format=solr` 写回 filtArgs，整个链路不兼容自定义格式。
- **以为多个字段配同一个 managed 名会有多份数据**：其实 `BaseManagedTokenFilterFactory` 注释明确说不希望同一资源被复制多份，注册表按 `getResourceId()` 归一，同名的多个字段共享一份 `SynonymManager`。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/rest/schema/analysis/ManagedSynonymGraphFilterFactory.java` | `ManagedSynonymParser.parse` / `mapsToItself` | 按映射方向决定 includeOrig，构建 SynonymMap |
| `solr/core/src/java/org/apache/solr/rest/schema/analysis/ManagedSynonymGraphFilterFactory.java` | `SynonymManager` / `applyMapUpdates` / `applyCaseSetting` | 托管映射的内存结构与 REST 更新 |
| `solr/core/src/java/org/apache/solr/rest/schema/analysis/ManagedSynonymGraphFilterFactory.java` | `onManagedResourceInitialized` / `delegate` / `create` | 初始化时一次性构建并转发查询 |
| `solr/core/src/java/org/apache/solr/rest/schema/analysis/BaseManagedTokenFilterFactory.java` | `inform` / `registerManagedResource` | 声明托管端点，登记资源 |
| `solr/core/src/test/org/apache/solr/rest/schema/analysis/TestManagedSynonymGraphFilterFactory.java` | `testManagedSynonyms` | 验证 PUT/GET/DELETE、ignoreCase 与 reload 生效 |

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)
- [Solr 参考指南：同义词与多词同义词](https://solr.apache.org/guide/solr/latest/indexing-guide/filters.html#synonym-graph-filter)
- [Lucene SynonymGraphFilter 与 SynonymMap](https://lucene.apache.org/core/9_0_0/analysis/common/org/apache/lucene/analysis/synonym/SynonymGraphFilter.html)
- [Solr Schema API：托管分析资源](https://solr.apache.org/guide/solr/latest/indexing-guide/schema-api.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的查询改写：主核把 SQL 里的别名、视图展开成执行计划里的实际对象；Solr 把查询词经同义词映射展开成一组词项，再交给倒排索引。两者都是"在查询入口处把用户的简短表达扩成一个更大的搜索空间"，以提升召回。

**其一，展开方向要可解释。** 等价组保留原词、显式映射替换原词，差别就藏在 `includeOrig` 一个布尔量里。agent 系统做查询改写（query rewriting）时也要明确：是把原查询与改写结果并集检索，还是用改写结果完全替代——这直接影响召回与精度的平衡，不能含糊。

**其二，配置变更的生效边界要讲清。** 托管同义词 REST 可改但必须 reload，这是因为 SynonymMap 在初始化时一次性构建。agent 的记忆/词典类配置若做了缓存，也要明确"改了之后何时生效"，否则用户会以为改了立刻有用，实际命中还是旧数据。
