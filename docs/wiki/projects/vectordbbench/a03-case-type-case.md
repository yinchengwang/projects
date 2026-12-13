---
project: vectordbbench
feature: case-type-case
title: CaseType 到 Case 类的分派
page_type: feature
schema_version: 2
refs:
  - path: vectordb_bench/backend/cases.py
    symbols: [CaseType, CaseLabel, Case, case_cls, type2case, Custom]
  - path: vectordb_bench/models.py
    symbols: [CaseConfig, get_case_config]
  - path: vectordb_bench/backend/task_runner.py
    symbols: [CaseRunner, _run_capacity_case, _run_perf_case, _run_streaming_case, _run_cloud_insert_case, _run_cloud_cold_latency_case]
  - path: vectordb_bench/backend/assembler.py
    symbols: [assemble, assemble_all]
  - path: vectordb_bench/frontend/config/dbCaseConfigs.py
    symbols: [DISPLAY_CASE_ORDER, CASE_NAME_ORDER]
---

# CaseType 到 Case 类的分派

## 先讲个场景

你在页面上点开一条用例，把数据集换成自定义的，速率改成 800（行每秒），然后点 Run。网络面板里那次提交的请求体大致是这样的一段 JSON：外层是 `case_config`，里面写着 `case_id: 201`，再套一层 `custom_case`，里面有 `dataset_config`、`insert_rate: 800`、`search_stages: [0.5, 0.8]`。你可能好奇这段 JSON 在后端到底变成了什么：它先被 `CaseConfig` 装进口袋（`case_id` 存枚举，`custom_case` 原样存这个字典，不做任何拆解），然后某一次读 `.case` 属性时，才真正按 `201` 查表、把字典摊开成构造参数，造出一个能干活的 `StreamingCustomDataset` 实例。`201` 这个数字本身不带任何语义说明，语义全部压在那张表里。

换另一条路：你在终端里跑 `vdb run --help`，想看一眼流式用例的参数说明。帮助文本告诉你，流式用例有速率、有搜索阶段；可参数表里根本没有「类名」这一项——CLI 那边把 `CaseType` 的名字当成子命令的参数枚举，到了构造 `CaseConfig` 时才把名字换回编号。你以为有三层：字符串、编号、类。实际上经常只剩两层：编号（枚举）和类（实例），字符串只是编号在用户面前的一张脸。

还有一次踩坑发生在读结果文件的时候。你打开一份历史 `result_*.json`，看到某条结果的 `case_config.case_id` 是 `6`（老分档的百分之过滤用例）。框架读回来时没有按 `6` 去找老类，而是把这条配置悄悄改写成 `case_id: 400`（`NewIntFilterPerformanceCase`），顺带把过滤率与数据集尺寸类型塞进 `custom_case`。同一份历史文件，读完之后编号变了，语义看起来没变，但你若拿改写后的配置去和另一份新鲜跑的配置做字典比较，会看到编号不一致——其实那不是两条不同的用例，而是同一条老用例被「翻译」了一次。

这三件事看似无关，其实问的是同一个问题的三个侧面：**代码里到底哪一处决定「用户选的编号对应哪个类」？决定好了之后，`custom_case` 那个裸字典又是怎么变成构造参数的？以及，事先说好的「查不到就补一张表」这句话在真实代码里零不零？** 答案集中在 `vectordb_bench/backend/cases.py` 的一个枚举、一个字典和两个方法上，再加 `models.py` 里对枚举编号的一次历史改写。这一页要讲清的就是这张分派表的形状：它有多少条、哪条缺席、编号分段是不是真有语义、以及它下游如何把「六类标签」喂给运行器。

## 一句话职责

`CaseType` 是用户面（页面、CLI、REST、结果文件）使用的**编号枚举**，`type2case` 是编号到具体用例类的唯一映射表，`CaseType.case_cls` 是从编号出发、经表查类、再把 `custom_case` 字典摊成构造参数造出实例的唯一入口；造出来的实例除了带着数据集、过滤器和超时，还携带着一个 `label`（`CaseLabel` 六选一），这个标签才是运行器真正分派执行路径的依据——**编号管「是哪条用例」，标签管「怎么跑」**。

## 机制是什么

### 它解决什么

四个具体问题，每个都对应一段真实存在的代码：

1. **让「选中的用例」和「执行的实例」之间只有一个转换点。** 页面上有几百个可选条目，CLI 有几十个参数，REST 收的是裸 JSON。它们都先落到「编号 + 可选字典」这一种中间形态（`CaseConfig`），再由 `CaseConfig.case` 这一个属性统一转成实例。转换点只有一个，意味着无论哪条入口进来的请求，走到运行器时面对的是同一种对象。
2. **让编号本身带上粗粒度的分组信息。** 编号不是任意分配的：`1`–`2` 是容量，`3`–`17` 与 `20` 是一大批固定数据集的性能用例，`50` 是补进来的 50K 档，`100`–`101` 是自定义入口，`200`–`201` 是流式，`300` 是标签过滤性能，`400` 是新整数过滤，`500`–`503` 是云面板与统一性能入口加 FTS，`600`、`700`、`800` 分别是云插入、云冷延迟、多租户搜索。十位数以内的密集段、百位起的族群段，这种分段在枚举定义里一眼可见，它让「新增一条用例该取什么号」变成一句可回答的话。
3. **让「没有自定义参数」和「有自定义参数」共用同一张表。** `case_cls` 只有三行：`custom_configs` 为 `None` 时无参构造实例，否则把字典摊成关键字参数构造。前者覆盖二十多条固定数据集用例，后者覆盖所有需要运行时参数的用例（自定义数据集、流式、云面板、多租户）。调用方不需要知道被构造的类是哪一种，更不需要为每种用例写一个工厂函数。
4. **让新增用例的改动面收敛到两处。** 新增一个用例类，需要在 `type2case` 里加一行映射；若还要它出现在页面上，再在 UI 的展示顺序列表里加一个枚举值。除此之外，运行器、装配器、CLI 都不感知新类的存在——它们只认实例的 `label` 和 `filters` 属性。容量类、性能类、流式类、云插入类、云冷延迟类、FTS 类这六类执行路径在运行器里已经写好，新枚举只要归到其中一类即可。

### 它不解决什么

四条边界，都是读这段代码时最容易高估它的地方：

- **不保证每个枚举成员都有类。** `CaseType` 有 30 个成员，`type2case` 只有 29 条。缺席者是 `Custom = 100`：枚举里有它，表里没有它。它没有被任何代码分支特殊处理——`type2case.get(self)` 对缺席者返回 `None`，随后 `None()` 抛 `TypeError: 'NoneType' object is not callable`。也就是说，「写了枚举但忘了补表」在构造期以一种不那么友好的错误形态暴露，而不是被提前拦下的校验错误。仓库里 `Custom` 出现的位置只有枚举定义本身；页面上真正可用的自定义入口是 `101`（`PerformanceCustomDataset`）与 `201`（`StreamingCustomDataset`），它们各有自己的类。
- **不做编号范围的校验。** 枚举成员的编号之间留了大量空洞（`18`、`19` 不存在，`102`–`199` 不存在，`301`–`399` 不存在）。空洞不是预留给未来的规划文档，而是历史增删留下的痕迹：老分档用例曾经稠密，如今 `18`、`19` 已被删去。若你按「编号连续」去写代码（比如用编号做字典键排序或范围判断），会踩到空洞。真正的语义分组靠的是十位与百位的档位，不是「落在某个区间就属于某一类」的判断代码——代码里没有任何一处用编号区间做分支判断。
- **不校验 `custom_case` 的键是否与目标类相符。** `custom_case` 是 `dict | None`，里面装什么完全由调用方决定。`case_cls` 对它只有一个动作：`**custom_configs` 摊开传给构造函数。键错了，报的是构造函数的 `TypeError` 或 `ValidationError`；键缺了，报的是必填参数缺失；键多了，多数类因为 `__init__` 里有 `**kwargs` 兜底，多余的键被静默吞掉或透传给基类。分派表只负责「把字典交给正确的类」，不负责「字典对不对」。
- **不用编号或类名做运行分派。** 实例造出来之后，运行器看的是 `label`，不是 `case_id`，也不是类名。`CaseRunner.run` 按 `label` 的六个值分六条路，未知值抛 `ValueError("unknown case type: ...")`。这意味着同一条编号的语义被拆成了两半：上半截（编号 → 类）在 `cases.py` 里定，下半截（实例 → 执行路）在 `task_runner.py` 里定。分派表不完整时，错误可能在任何一截上出现。

### 上下游是谁

- **上游有四个喂数点。** 页面在 `generateTasks` 里拼 `CaseConfig(case_id=..., custom_case=...)`；REST 的 `/run` 先把请求体里的 `case_config` 重建为 `CaseConfig`；CLI 的 `run` 命令把 click 参数攒成同样的字典；结果文件回读时先经 `get_case_config` 的历史改写，再交给同一套构造。下传到分派的只有两样东西：编号和可选字典。
- **中游是 `CaseConfig.case` 这一个属性。** 它先复制一份 `custom_case`（若顶层给了 `payload_profile`，把键写进副本），再调 `case_id.case_cls(...)`。所有消费者读的都是这个属性返回的实例：装配器读它的 `label` 分桶、读它的 `dataset` 推导数据源、读它的 `filters` 做过滤器准入检查；运行器读它的 `label` 选执行路；前端展示读它的 `name`、`description`。没有第二条实例化路径（唯一例外见下面「历史改写的捷径」）。
- **下游是运行器的六路分派。** `CaseRunner.run` 先跑 `_pre_run`（此时实例已经存在，`label` 已经定型），再按 `label` 进 `_run_capacity_case`、`_run_perf_case`（性能与 FTS 共路）、`_run_streaming_case`、`_run_cloud_insert_case`、`_run_cloud_cold_latency_case`。FTS 与向量性能共用一条路，靠实例的 `is_fts` 属性与数据集类型在路内再分叉打分——这与「六类标签六条路」的表面形状有一处不对齐，后面「怎么实现的」会单独说。

<figure class="wiki-viz" data-viz="vdb-casetype-relate" data-kind="graph-relate" data-title="CaseType、type2case 与 Case 子类的拥有关系：每个枚举值通过表映射到唯一子类"></figure>

## 数据结构长什么样

### CaseType 的三十个成员与编号分段

`CaseType` 定义了 30 个成员，数值分布在六个档位上。档位之间留空，档位内部也并非稠密。下表按数值升序列全，状态一列标出「表中有类」与「表中无类」的差别。

| 编号 | 成员名 | 类别 | `type2case` |
|---|---|---|---|
| 1 | `CapacityDim128` | 容量（128 维反复灌） | 有 `CapacityDim128` |
| 2 | `CapacityDim960` | 容量（960 维反复灌） | 有 `CapacityDim960` |
| 3 | `Performance768D100M` | 性能（LAION 100M） | 有 |
| 4 | `Performance768D10M` | 性能（Cohere 10M） | 有 |
| 5 | `Performance768D1M` | 性能（Cohere 1M） | 有 |
| 6 | `Performance768D10M1P` | 整数过滤性能（1%） | 有 |
| 7 | `Performance768D1M1P` | 整数过滤性能（1%） | 有 |
| 8 | `Performance768D10M99P` | 整数过滤性能（99%） | 有 |
| 9 | `Performance768D1M99P` | 整数过滤性能（99%） | 有 |
| 10 | `Performance1536D500K` | 性能（OpenAI 500K） | 有 |
| 11 | `Performance1536D5M` | 性能（OpenAI 5M） | 有 |
| 12 | `Performance1536D500K1P` | 整数过滤性能（1%） | 有 |
| 13 | `Performance1536D5M1P` | 整数过滤性能（1%） | 有 |
| 14 | `Performance1536D500K99P` | 整数过滤性能（99%） | 有 |
| 15 | `Performance1536D5M99P` | 整数过滤性能（99%） | 有 |
| 17 | `Performance1024D1M` | 性能（Bioasq 1M） | 有 |
| 20 | `Performance1024D10M` | 性能（Bioasq 10M） | 有 |
| 50 | `Performance1536D50K` | 性能（OpenAI 50K，后补） | 有 |
| 100 | `Custom` | 自定义（枚举占位） | **无** |
| 101 | `PerformanceCustomDataset` | 自定义数据集性能 | 有 |
| 200 | `StreamingPerformanceCase` | 流式（固定数据集） | 有 |
| 201 | `StreamingCustomDataset` | 流式（自定义数据集） | 有 |
| 300 | `LabelFilterPerformanceCase` | 标签过滤性能 | 有 |
| 400 | `NewIntFilterPerformanceCase` | 新整数过滤性能 | 有 |
| 500 | `CloudPayloadSearchCase` | 云面板性能 | 有 |
| 501 | `Performance` | 统一性能入口（按数据集名） | 有 |
| 503 | `FTSBm25Performance` | FTS BM25 性能 | 有 |
| 600 | `CloudInsertCase` | 云插入 | 有 |
| 700 | `CloudColdLatencyCase` | 云冷延迟 | 有 |
| 800 | `CloudMultiTenantSearchCase` | 云多租户搜索 | 有 |

三处细节值得先钉死。第一，`16`、`18`、`19` 不存在，`50` 与 `17`、`20` 之间隔着三十个空号；`502` 不存在（`501` 与 `503` 相邻但中间缺一位）。这种空洞在任何「按编号区间判断类别」的写法下都会变成静默的错位，所以代码从不这样判断——判断类别用的是实例的 `label`，编号只做查表键。

第二，十位以内（`1`–`15`）是历史上最密集的一段：容量两条、768 维四条加过滤八条（`6`–`9`、`12`–`15`）、1536 维两条。过滤那八条的类名里没有 `IntFilter` 前缀，过滤信息靠类属性 `filter_rate` 表达（`0.01` 或 `0.99`），并继承一个共用的中间类 `IntFilterPerformanceCase`。到了 `300` 与 `400`，过滤用例有了独立的枚举值与独立的类，过滤率改由 `custom_case` 的运行时参数决定——同一个「整数过滤」概念在枚举上有两代写法（固定档 vs 参数化），这正是下面历史改写要处理的对象。

第三，`Custom = 100` 是全表唯一的缺席者。它紧挨着真正可用的 `101`，编号上像是「自定义的通用入口」，实际在仓里没有任何构造路径指向它：页面上没有这个选项，CLI 参数里没有这个枚举值，结果文件回读也没见过它。它保留在枚举里，唯一可考的作用是给读代码的人留下一个「曾经设想过一个统一自定义入口、后来拆成了 101 与 201」的化石。如果你写新代码时拿 `CaseType.Custom` 去调 `case_cls()`，得到的不是一个带说明的错误，而是一个 `TypeError`——这个区别后面单独成节说。

### type2case 的二十九条映射与继承树

`type2case` 是 `cases.py` 文件末尾的一个模块级字典，键是枚举成员，值是类对象（不是实例）。29 条映射一一对应上表「有类」的行。字典的顺序与枚举数值顺序大体一致（容量在前、云上在后），但顺序本身没有语义——查表用的是哈希查找，展示顺序另有 `DISPLAY_CASE_ORDER` 维护（见下文）。

29 个类挂在五层继承树上。树根是 `Case`（继承 `BaseModel`），它声明了五个必备字段，并给出 `filters` 的默认实现（返回 `non_filter`）与 `is_multitenant` 的默认 `False`。第二层分出四个分支：

- `CapacityCase(Case)`：容量分支的中间类，`label` 固定为 `Load`，超时取容量专用常量。两个叶类 `CapacityDim128`、`CapacityDim960` 各自写死数据集（SIFT 500K、GIST 100K）、名称与描述，无自定义构造参数。
- `PerformanceCase(Case)`：性能分支的中间类，`label` 固定为 `Performance`，默认超时取通用常量。下面挂三组叶类：固定数据集的那十五条（`Performance768D*`、`Performance1536D*`、`Performance1024D*`，其中八条过滤款经 `IntFilterPerformanceCase` 中间类继承）、参数化的五条（`PerformanceCustomDataset`、`NewIntFilterPerformanceCase`、`LabelFilterPerformanceCase`、`CloudPayloadSearchCase`、`CloudMultiTenantSearchCase`）、以及按数据集名查表的统一入口 `Performance`（编号 `501`）。还有一条旁支 `FtsPerformanceCase(Case)` 不属于这个分支，只有一个叶类 `FTSBm25Performance`，`label` 为 `FullTextSearchPerformance`。
- 直接继承 `Case` 的三条：`StreamingPerformanceCase`、`StreamingCustomDataset`（`label` 均为 `Streaming`）、`CloudInsertCase`（`label` 为 `CloudInsert`）、`CloudColdLatencyCase`（`label` 为 `CloudColdLatency`）。注意多租户搜索虽然名字里带「云」，却继承 `PerformanceCase`，`label` 是 `Performance`——它在运行器里走性能路，只是多了租户标签与 `measure_recall=False` 两项附加行为。

这棵树的标签分布是理解下游分派的钥匙：`Load` 两条、`Performance` 二十二条（含多租户与云面板）、`Streaming` 两条、`CloudInsert` 一条、`CloudColdLatency` 一条、`FullTextSearchPerformance` 一条。标签不是逐类声明的，而是挂在中间类上（`CapacityCase`、`PerformanceCase`）或叶类自身（流式两条、云两条、FTS 一条）——同一中间类下的所有叶类必然同标签，这也就意味着「新增一条性能用例」不需要再碰标签问题。

<figure class="wiki-viz" data-viz="vdb-casetype-label-grid" data-kind="matrix-grid" data-title="CaseType 编号与 CaseLabel 六类的对照格"></figure>

### CaseLabel 的六个成员与 run 分派的对应

`CaseLabel` 用 `auto()` 生成六个成员，数值是 `1` 到 `6` 按声明顺序：`Load`、`Performance`、`Streaming`、`CloudInsert`、`CloudColdLatency`、`FullTextSearchPerformance`。`auto()` 意味着数值不写在源码里，靠声明位置定；任何按数值硬编码的代码都会在调换声明顺序时静默错位——仓里没有这类代码，六路分派写的是成员名本身。

| `label` | 成员类数 | `run` 的去向 | 是否装载 | 是否计召回 |
|---|---|---|---|---|
| `Load` | 2（容量两条） | `_run_capacity_case` | 只装载，反复灌直到上限 | 否，只报 `max_load_count` |
| `Performance` | 22 | `_run_perf_case` | 装载后搜索，可跳过装载阶段 | 是（除多租户子类） |
| `Streaming` | 2 | `_run_streaming_case` | 边写边搜，阶段按插入进度推进 | 按阶段计 |
| `CloudInsert` | 1 | `_run_cloud_insert_case` | 只写，就绪轮询后返回 | 否 |
| `CloudColdLatency` | 1 | `_run_cloud_cold_latency_case` | 不装载、不清旧，只搜 | 否（只测延迟比） |
| `FullTextSearchPerformance` | 1 | `_run_perf_case`（与性能共路） | 装载后搜索 | 是（FTS 口径另算） |

表面是「六类标签对应五条路加一条共路」：`Performance` 与 `FullTextSearchPerformance` 在分派处被写成同一个集合条件 `{Performance, FullTextSearchPerformance}`，共用 `_run_perf_case`。路内再靠实例属性 `is_fts` 与数据集类型分叉打分（FTS 走 qrels 相关的那套指标，向量走邻居集合的那套）。这处「六选五」不是疏漏，而是刻意：两条路的装载、串行搜索、并发扫描骨架完全一致，只有打分口径不同，拆成两条路会复制数百行骨架。

未知标签的出口同样值得记：六个分支之外，代码写的是 `log.warning` 加 `raise ValueError(f"unknown case type: {label}")`。新增第七类标签而不补分支，错误在运行期第一步就暴露（`_pre_run` 已跑完，但还没 `init_db` 之外的副作用），不会静默返回空指标。这一条后面在「边界与常见误解」里还会回来。

### case_cls 的两种构造形态

`CaseType.case_cls` 是全仓唯一的编号到实例的转换函数，只有三行函数体（外加两个同形的展示类方法 `case_name`、`case_description`，它们内部同样走这个函数）：

```
def case_cls(self, custom_configs: dict | None = None) -> type["Case"]:
    if custom_configs is None:
        return type2case.get(self)()
    return type2case.get(self)(**custom_configs)
```

注意它的返回值类型标注写的是 `type["Case"]`，但实际返回的是实例。标注与实现不一致是这个文件里最容易误读的一行：名字叫 `case_cls`（单个组件读作类），但查表之后直接 `()` 构造并返回实例。`case_name` 的用法是 `self.case_cls(custom_configs).name`——若返回值真是类，`.name` 会是类的字段默认值（字符串），若返回值是实例，`.name` 会是实例属性。两种读法在固定数据集类上恰好给出同一个字符串（类属性与实例属性的 `name` 同源），这也是这个误标没有被立刻发现的原因之一。下面「怎么实现的」会展开返回值到底是什么、在哪些调用点上可以区分。

`custom_configs is None` 与空字典 `{}` 是两种不同的入参，行为也不同。页面与 `CaseConfig.case` 的拼法是 `custom_case or None`：空字典被折叠成 `None`，走无参构造。CLI 与 REST 若显式传 `{}`，走 `**{}` 摊开——多数类的 `__init__` 有默认参数兜底，空字典摊开等价于无参调用；但少数类的 `__init__` 要求必填键（见下节），空字典摊开会直接报缺参。**`None` 与 `{}` 在固定数据集类上等价，在参数化类上不等价**，这是拼装配置阶段最容易踩的一脚。

## 怎么实现的

### 第一步：case_cls 的三行与 .get 的静默缺席

先把函数本身逐字读完：它没有取类、没有判断、没有报错文案，只有 `type2case.get(self)`。查不到时 `.get` 返回 `None`，`None()` 抛 `TypeError: 'NoneType' object is not callable`。这个错误形态与「用户选了不存在的一条用例」在排查体验上有本质差别：前者看起来像框架自己的代码坏了，后者看起来像输入有问题。仓内唯一可达的缺席路径是枚举值 `100`（`Custom`），它在页面与 CLI 上都不可选，但在结果文件回读与手写代码里可达。

再看两个展示类方法。`case_name` 与 `case_description` 的形状与 `case_cls` 逐行同构：都先 `self.case_cls(custom_configs)` 造实例，再读实例属性。它们存在的理由是「只需要名字或描述、不需要实例其余字段」的调用方（页面排序、CLI 帮助文本生成）。代价是每次读名字都全量构造一遍实例——对固定数据集类而言是复制一份数据集管理器，对统一入口 `Performance` 而言是按数据集名查注册表再深拷贝一份管理器。页面启动时 `CASE_NAME_ORDER` 用 `case_cls().name` 列表推导把展示顺序里十一条的名称都算出来，这正是一次 `import` 阶段就要付出十一次构造的地方。

返回值类型标注不一致的误读风险在这里具体化：如果按标注写 `cls = case_type.case_cls(); cls()`，你会对实例再调一次，报 `TypeError: 'Performance768D1M' object is not callable`；如果按标注写 `case_type.case_cls().name` 求类属性，你拿到的其实是实例属性（值相同，因为 `name` 是类属性且实例未覆写）。真正区分两者的场景只有一种：读实例特有属性（如 `dataset` 的运行时状态、`filters` property 的现算结果）。代码里没有任何一处把 `case_cls` 的返回值当类来用。

### 第二步：无参构造覆盖的固定档与参数化类的分界

二十多条固定数据集类（编号 `1`–`15`、`17`、`20`、`50`）没有自定义的 `__init__`，只有类属性默认值：`case_id`、`dataset`、`name`、`description`、以及覆盖后的超时常量。构造实例等价于 `类()`，什么都不传。`dataset` 的值在类定义时就由 `Dataset.X.manager(size)` 定型——这意味着导入 `cases.py` 时就为每条固定用例构造了一份数据集管理器并挂在类上；运行时同一条用例多次构造，拿到的是类属性引用与构造器复制后的副本，具体走哪条由 `Dataset.manager` 的实现决定，本页不展开数据集侧。

有自定义 `__init__` 的类共九个（两个流式、自定义数据集性能、新整数过滤、标签过滤、云面板、云冷延迟、云插入、多租户、统一性能入口、FTS，共十一个类定义了 `__init__`），它们的共同形状是：先把 `custom_configs` 里来的字符串形式入参（数据集尺寸类型的字符串、数值数组的 JSON 字符串等）收敛成枚举或列表，再算名字与描述，最后调基类构造器把实例字段定死。举三例看清分界：

- `StreamingPerformanceCase.__init__` 接受 `dataset_with_size_type`、`insert_rate`、`search_stages`、`concurrencies` 四个参数，都有默认值（Cohere 小档、500、`[0.5, 0.8]`、`[5, 10]`）。字符串形式的尺寸类型先过 `DatasetWithSizeType(...)` 转枚举，`search_stages` 与 `concurrencies` 若是字符串先 `json.loads`。所以 `case_cls({"insert_rate": 800})` 可行，`case_cls({"insert_rat": 800})`（拼错键）会被 `**kwargs` 吞掉或透传，不会得到速率 800——`insert_rate` 静默留在默认值上。这是裸字典分派最阴险的一种失败：不抛错、只是不对。
- `Performance.__init__` 只接受 `dataset_name` 一个参数，还有一段守卫：`kwargs` 里若出现 `filter_rate` 或 `label_percentage` 且非 `None`，直接抛 `ValueError("Performance does not support filter parameters")`。其余参数经 `**kwargs` 透传给基类。所以 `case_cls({"dataset_name": "Medium Cohere (768dim, 1M)", "filter_rate": 0.01})` 在构造期就死，死在「统一入口不收过滤参数」这条规则上，而不是死在数据集不存在上。统一入口与 `400` 的分工由此清晰：带过滤的跑法必须走 `NewIntFilterPerformanceCase`（编号 `400`），无过滤的任意注册数据集走 `501`。
- `PerformanceCustomDataset.__init__` 是全表参数最多的类：`name`、`description`、`load_timeout`、`optimize_timeout`、`dataset_config` 五个必填，`label_percentage`、`use_filter`、`filter_config`、`filter_metadata` 四个可选。`dataset_config` 是个嵌套字典，先被 `CustomDatasetConfig(**dataset_config)` 收敛，再手工拼成 `CustomDataset` 对象与 `ParquetDatasetManager`。这里还有一条互斥规则：`filter_config` 与 `use_filter/label_percentage` 不能同时给。`case_cls` 对这类类而言只是一次 `**custom_configs` 摊开，摊开后类自己负责把字典里的键逐个收敛——分派表不做任何预检。

把九个参数化类的 `__init__` 签名并排放在一起，可以看到它们在「类里到底收哪些键」上毫无统一约定：有的键名与字段同名（`insert_rate`），有的键名是配置容器（`dataset_config`、`filter_config`），有的键在类里转手成别的字段（`dataset_name` 转成数据集管理器加名字）。这正是裸字典的代价：分派只保证「字典进了正确的门」，门内怎么收敛每类自理。新增一条参数化用例时，要写的不是表里的一行，而是类里的整段收敛逻辑（字符串转枚举、JSON 字符串解析、互斥检查、名字拼接）。

### 第三步：CaseConfig.case 的复制与 payload_profile 注入

上一页（a02）讲过 `payload_profile` 的合并发生在读属性时，这里只补分派侧的那一半。`CaseConfig.case` 的实现是四行：复制字典、若顶层给了 profile 就把键写进副本、把副本（空则折叠为 `None`）传给 `case_id.case_cls`、返回实例。为什么先复制：`custom_case` 是调用方持有的那个字典对象，若原地写键会污染调用方的字典，也会改变后来读到的 `custom_case` 内容；复制之后，注入只发生在副本上，且每次读属性都重新复制、重新构造实例——同一 `CaseConfig` 两次读 `.case` 得到两个不同的 `Case` 实例（对固定档类而言是两个实例、共享类属性引用的差异；对参数化类而言是两次全量收敛）。

这一性质对调用方的影响有两面。好处是测试里断言「传进去的字典没被改」可以成立。代价是别在循环里反复读 `.case`：装配器读一次、运行器构造时读一次、前端取名字时可能再读一次，每读一次就多一次构造。仓库代码里没有缓存这个属性——它就是一个 `@property`，每次访问都执行函数体。想省构造的调用方应把返回值存进局部变量，这也是仓内主流写法的形状（`c = task.case_config.case` 后全程用 `c`）。

### 第四步：Assembler 与 run 的两段分派

实例有了之后，分派换了主角。装配阶段在 `assembler.py`，整个过程分两段：

`Assembler.assemble`（单条）做三件事：读 `task.case_config.case` 拿到实例；若实例 `label` 是 `FullTextSearchPerformance` 且目标库不支持全文检索，直接抛 `ValueError`（其余五类标签在这一段不查支持性，支持性检查在后面按库批量做）；把数据集的 `metric_type` 在满足条件时写回 `task.db_case_config.metric_type`（指令不是检查，见 a02）。最后用实例、`run_id`、数据源造出 `CaseRunner`。注意这一步发生的时机：`TaskConfig` 已经构造成功，`CaseConfig.case` 在此被读第一次。

`Assembler.assemble_all`（批量）按 `label` 分桶：容量的进 `load_runners`，性能的进 `perf_runners`，流式的进 `streaming_runners`，云插入的进 `cloud_insert_runners`，云冷延迟的进 `cloud_cold_latency_runners`，FTS 的进 `fts_runners`。然后把 `perf` 与 `cloud_cold`（注意这里的 `cloud_cold_latency_runners` 与标签同名的变量）合起来按库分组，对每条跑过滤器支持检查：库不支持某种过滤的，要么把 `PerformanceCustomDataset` 带 explicit 过滤配置的那条跳过并记入 `skipped`，要么抛 `FilterNotSupportedError`。跳过的只有一种情形（自定义数据集的 explicit 过滤），其余一律抛错。最后六个桶按「容量、流式、云插入、各库（按数据集尺寸排序）、FTS」的顺序拼成 `all_runners`，全跳过且无一条可跑时拿 `skipped[0]` 抛 `FilterNotSupportedError`。所以装配阶段的标签分桶与运行阶段的标签分派是两套独立的分派逻辑，桶序决定了同批任务里同类用例的相对执行顺序（`TaskRunner` 按列表序逐条跑），而标签分派决定每条用例内部走哪条路。

运行阶段的六路分派在 `CaseRunner.run` 里（已在数据结构节列过对应表）。补两处细节：第一，`run` 的第一步是 `_pre_run(drop_old)`，在 `_pre_run` 里有两处按标签的提前拒绝——云冷延迟要求不清旧数据且不装载（`drop_old` 为假且 `LOAD` 不在 `stages` 里），不满足在造任何东西之前抛错；这意味着云冷延迟那条路的执行前提在进路之前已经验过。第二，性能路与 FTS 路的合并写成集合条件 `in {Performance, FullTextSearchPerformance}`，路内方法 `_run_perf_case` 再用 `is_fts` 分叉。若你在六路表里找「FTS 的专用方法」，找不到——这不是遗漏，是刻意共路。

### 第五步：历史改写的捷径（get_case_config）

`models.py` 里的 `TestResult.get_case_config` 是全仓唯一不走 `case_cls` 的分派点。它做的是历史结果文件的编号翻译：若结果文件里 `case_config["case_id"]` 落在集合 `{6, 7, 8, 9, 12, 13, 14, 15}`（老八条整数过滤分档），就用 `type2case[CaseType(旧编号)]()` 无参造一个老类实例，取其 `filter_rate`；再遍历 `DatasetWithSizeMap`，找到与老实例 `dataset` 相等的项，把尺寸类型枚举键写进 `custom_case["dataset_with_size_type"]`；最后把整条配置的 `case_id` 改写为 `400`（`NewIntFilterPerformanceCase`）、`custom_case` 换成补好的那份字典。其他编号原样返回，字典本身（注意形参是裸 `case_config` 字典而非 `CaseConfig` 对象）被原地修改。

这段代码有三个容易读错的地方。其一，它走的是「先造老实例取属性、再改写成新编号走 `400` 类」的路——造老实例这一步不可跳过，因为 `filter_rate` 与数据集管理器都在老类实例上现成挂着，翻译的字典靠它现取。其二，`dataset_with_size_type` 的查找用的是管理器对象相等比较（`case_instance.dataset == size_type`），遍历的是整张映射表；找不到相等项时这个键就不写，后续走 `400` 类构造时会用入参缺失报错。其三，这段改写只在读结果文件（`read_file`）的路径上触发，新提交的任务不经过它——所以同一条老编号在「新提交」与「读旧文件」两种来源下会进不同的类：新提交走老类本身，读回走 `400`。这解释了场景节里「历史文件编号变了」的那次困惑。

### 第六步：UI 侧的第二张表（DISPLAY_CASE_ORDER）

分派表在后端只有一张（`type2case`），但前端另有一张展示顺序表 `DISPLAY_CASE_ORDER`（`dbCaseConfigs.py`），列十一条：`100M`、`10M`、`1M`、`5M`、`500K`、`50K`、`1024D1M`、`1024D10M`、`CapacityDim960`、`CapacityDim128`、`FTSBm25Performance`。它不查表、不做分派，纯粹是「页面上这十一条按什么次序显示」的清单；紧随其后的一行推导是 `CASE_NAME_ORDER = [case.case_cls().name for case in DISPLAY_CASE_ORDER]`——这是该文件导入时实测会调 `case_cls` 的一处，在模块级执行十一次无参构造（注意这十一条全是固定档类，无参可行；若有人把参数化枚举误放进这张表，导入期就会抛缺参错误）。

两张表的分工需要分清：`type2case` 决定「编号是什么」，`DISPLAY_CASE_ORDER` 决定「页面先看哪几条」。页面上有三百条可选条目走的是另外的簇定义（`UI_CASE_CLUSTERS`），展示顺序表只管排行榜/默认值那一组老分档的排序。把两张表混为一谈会得到一个常见误判——以为往 `DISPLAY_CASE_ORDER` 里加一条就能多出一个可跑的页面选项；实际加了也只是多一个排序位置，选项本身由簇定义生成，类由 `type2case` 决定，三处都得改。

<figure class="wiki-viz" data-viz="vdb-casetype-construct-path" data-kind="trace-path" data-title="case_cls() 带上 custom_configs 构造实例的轨迹"></figure>

## 一次操作里数据怎么变

用三条真实路径走完，每步标明谁在读谁。第一条走流式自定义、第二条走固定档查不到、第三条走历史改写。

| 步 | 动作 | 此时手里有什么 | 谁在做决定 | 结果 |
|---|---|---|---|---|
| 0 | 页面提交：`CaseConfig(case_id=201, custom_case={"dataset_config": {...}, "insert_rate": 800, ...})` | 编号 201、字典原样 | 页面拼装 | 一个 `CaseConfig` 对象，实例还没造 |
| 1 | 读 `config.case`（副本注入 `payload_profile` 若顶层给了） | 副本字典 `{dataset_config..., insert_rate: 800}` | `CaseConfig.case` 属性 | 调用 `201.case_cls(副本)` |
| 2 | `type2case[201]` 查到 `StreamingCustomDataset` 类 | 类对象 | `case_cls` | `类(**副本)` 摊开构造 |
| 3 | 类的 `__init__` 收敛：`CustomDatasetConfig(**dataset_config)`、`dataset_with_size_type` 转管理器、拼名字 | 数据集管理器对象 | `StreamingCustomDataset.__init__` | `ParquetDatasetManager(data=CustomDataset(...))` 定型 |
| 4 | 调基类构造，实例字段定死；`check_scalar_labels` 若需要标量标签且数据集没有则抛错 | 一个 `Case` 实例 | `Case` 基类 | 实例的 `label` 是 `Streaming` |
| 5 | 装配：`assemble` 读实例、`assemble_all` 按 `label` 分桶进 `streaming_runners` | `CaseRunner(ca=实例, ...)` | 装配器 | 排进「容量之后、云插入之前」的位置 |
| 6 | 运行：`CaseRunner.run` 先 `_pre_run`，再按 `label == Streaming` 进 `_run_streaming_case` | 执行流 | 运行器 | 边写边搜，按插入速率推进搜索阶段 |

第二条走缺席枚举：

| 步 | 动作 | 状态 | 决定者 | 结果 |
|---|---|---|---|---|
| 0 | 手写 `CaseConfig(case_id=CaseType.Custom)`（或读到一份 case_id=100 的旧文件） | 编号 100 在枚举里合法 | pydantic 枚举校验 | `CaseConfig` 构造成功，枚举认它 |
| 1 | 某处读 `.case` → `100.case_cls(None)` | `type2case.get(100)` 是 `None` | `case_cls` | `None()` 抛 `TypeError` |
| 2 | 异常落点取决于读 `.case` 的调用点 | 装配读到则整批装配失败；页面取名字读到则页面报错 | 调用方 | **没有一句指向「枚举 100 没补类」的文案** |

第三条走历史改写（读老结果文件）：

| 步 | 动作 | 状态 | 决定者 | 结果 |
|---|---|---|---|---|
| 0 | `result_*.json` 里一条记录 `case_id: 6, custom_case: None`（老 1% 过滤分档） | 裸字典配置 | 文件回读 | 进 `read_file` 的翻译分支判断 |
| 1 | `6 ∈ {6,7,8,9,12,13,14,15}` 为真，造老实例取 `filter_rate=0.01` | 老类实例 | `get_case_config` | 拿到过滤率 |
| 2 | 遍历 `DatasetWithSizeMap` 找到管理器相等项，写 `custom_case["dataset_with_size_type"]` | 尺寸类型枚举键写入字典 | `get_case_config` | 拼出新字典 |
| 3 | `case_id` 改写为 `400`，字典替换 | 配置变成参数化形态 | `get_case_config` | 后续走 `case_cls` 造 `NewIntFilterPerformanceCase` 实例 |
| 4 | 若老编号不在集合内（如 `3`、`11`） | 原样返回 | 同上 | 直接走 `type2case` 查老类，无翻译 |

四点值得留意。第一，三条路径的失败点依次后移：流式那条在类的 `__init__` 里失败最常见（键拼错、数据集不存在），缺席那条在查表后一步失败，历史改写那条的失败点在翻译的遍历找不到相等项时——三处错误文案互不相干，排查时先认清自己在哪一条路径上。

第二，流式那条里 `insert_rate` 的拼写错误不会在任何一步报错：拼错的键被 `**kwargs` 吞掉，速率悄悄留在默认值 500 上，直到你发现结果里的速率不对才回头查。这与 a02 讲的「流式速率必须能被批大小整除」是两个不同位置的防线——a02 那条在 `TaskConfig` 构造期拦数值关系，这一条在类的 `__init__` 里连键名都不认。

第三，编号 `100` 在 pydantic 那层是合法的（枚举成员真实存在），在查表那层是非法的。这个「半合法」状态意味着任何只做一层校验的调用方都会放行它，直到真正读 `.case` 才炸。

第四，历史改写把「老编号 → 参数化新类」的翻译写在读路径上而非写在类上，代价是同一份语义有两个类的实现（老固定档类仍在表里可正常构造，新类是翻译后的目标）。新提交用老编号走老类、读旧文件用老编号走新类，两条路的实例类不同、数据集与过滤率相同，指标口径一致；但若你在读回后把配置再提交出去，提交的是 `400` 而非原编号——编号在一来一回之间漂移了一次。

## 关键取舍

### 取舍一：一张手写字典表，而不是注册装饰器或反射扫描

分派表是 `cases.py` 文件末尾一个手写的 29 行字典字面量，键是枚举成员、值是类对象。放弃的是「类定义时自动登记」——新增一个类若忘了在表里补一行，运行时查表才暴露（`TypeError` 或 `KeyError`，取决于走 `.get` 还是下标）。换来的是可读性与可 grep 性：29 行映射在文件末尾一字排开，新老用例各归其位，读代码的人不用追装饰器或扫描类注册表就能数清一共多少条。更重要的是，这张表是静态的——导入即定型，运行时不会因为某处多定义了一个类就多出一条可达的分派。它也是仓内查找「编号对应哪个类」唯一需要看的地方（页面排序那张表是展示用的，不是分派用的）。

若把这张表换成自动注册（装饰器在类定义时往注册表写一行），导入顺序与循环导入都会成为新的失败源，且「类定义了但不该被分派」这种情形（中间类 `IntFilterPerformanceCase`、基类 `Case` 本身不该进表）必须再加排除逻辑。手写字典用「多写一行」的显性成本换掉了这些隐性成本。

### 取舍二：编号分段即语义，但不写成分支判断

编号的档位（十位内密集、百位起成族、600/700/800 专项）全靠命名与取值约定表达，代码里没有一处 `if 200 <= value < 300` 这样的分支。放弃的是「拿到一个编号就能推出它的类别」这层自动化——任何需要类别信息的地方都必须先造实例再读 `label`。换来的是编号的自由：新增用例取号时只需避开已占用段，不必与某个全局的区间函数对齐；删掉一条用例留下的空洞（`16`、`18`、`19`）也不会破坏任何区间判断，因为没有区间判断。代价是「光看编号认不出类型」：读结果文件时看到 `501` 不查表不知道是统一入口非云面板，看到 `503` 不查表不知道是 FTS。排行榜与文档里需要一份编号对照表（就是本页数据结构节那张 30 行表）。

### 取舍三：custom_case 用裸字典摊开，而不是每类一个配置模型

`custom_case: dict | None` 意味着 30 种用例的入参形状全靠约定与类里自己的收敛代码，没有一个统一的 schema 可以在构造期静态校验。放弃的是「键名拼错在构造期就报错」——拼错的键在多数参数化类上被 `**kwargs` 吞掉或透传，静默留在默认值。换来的是「字典直通构造函数」的灵活性：页面、CLI、REST、结果文件四条入口拼出的字典形状天然一致（都是 JSON 对象），分派只需一次 `**` 摊开；新增参数时只改类里的一行收敛，不必再定义一层配置类并维护两处字段表。这一取舍与 a02 的「custom_case 用裸 dict」是同一条决策在分派侧的投影：a02 讲的是校验为什么难，这里讲的是分派为什么也难——两页共同指向的结论是，裸字典的每个下游消费者都要自己做键名与类型的收敛检查，漏一处就是一处静默错误。

### 取舍四：六类标签五条路，性能与 FTS 共路

`run` 按标签分六路、写五条方法（性能与 FTS 共用 `_run_perf_case`）。放弃的是「标签与方法名一一对应」这层整齐——读分派代码时，FTS 的方法名里没有 FTS 字样，要进方法体靠 `is_fts` 再分叉。换来的是骨架的复用：装载、串行延迟、并发扫描、指标回填这四段在两条负载上完全一致，只有打分口径不同（向量按邻居集合求交、FTS 按 qrels 分级加权），拆路要复制数百行。代价是路内分叉把两种打分口径写进了同一处，出问题时要先认清自己是哪一侧的口径——装配阶段的 FTS 支持性检查、结果文件名里的 FTS 标记、排行榜的 FTS 视图都在别处认 `label == FullTextSearchPerformance`，与路内的分叉是两套认法，改一处要记得另一处。

## 边界与常见误解

**误解一：以为 30 个枚举成员就一定有 30 个类。** `type2case` 只有 29 条，`Custom = 100` 没有类。`CaseType.Custom.case_cls()` 走到 `type2case.get(self)` 得到 `None`，`None()` 抛 `TypeError`，错误文案里没有任何字样指向「枚举有成员但表里缺类」。想验证自己走的路径上有没有这个缺口，一句 `CaseType.Custom in type2case` 就能定性——但仓内代码从不这样查，它假设枚举值永远可达。

**误解二：以为编号分段是代码判断类别的依据。** 代码从不用编号区间判断任何事。档位是给人看的约定：读枚举定义时能一眼看出同族成员，但运行时认类别只靠实例的 `label`。按区间写判断（比如「编号 ≥ 600 的都是云上用例」）会把 `800` 的多租户误判进云插入的路——它实际走的是性能路。空洞（`16`、`18`、`19`、`502`）也是这条误解的直接反例：区间写法遇到不存在编号时行为未定义。

**误解三：以为 `case_cls` 返回类对象。** 函数名与类型标注都指向「类」，实现返回的是实例（查表后直接 `()` 构造）。按标注把返回值当类用（再构造一次、或当类属性读）会在实例特有属性上出错。读名字时两种读法恰好同值，所以这个误标在固定档类上从没暴露过；一旦读到 `filters` 这类实例才现算的属性，差异立刻显形。

**误解四：以为 `custom_case={}` 与 `custom_case=None` 完全等价。** `CaseConfig.case` 把空字典折叠为 `None` 走无参构造，但直接调 `case_cls({})` 走 `**{}` 摊开。固定档类上两者等价；参数化类上摊开空字典等于用类自己的默认值构造（多数可行），而走 `None` 同样用默认值——结果等价，但路径不同。真正不等价的场景是「必填键缺失」：摊开空字典缺必填报 `TypeError`，走 `None` 无参调用同样缺参报错，报错一致。等价性在固定档与参数化类上结论不同，别统一背一条。

**误解五：以为拼错 `custom_case` 的键会在构造期被拒。** 多数参数化类的 `__init__` 带 `**kwargs` 兜底，拼错的键被吞掉或透传基类，目标参数悄悄留在默认值上（如 `insert_rat` 拼错时速率留在 500）。分派层不校验键名，基类也不认多余键。只有统一入口 `Performance` 对两类过滤参数有显式守卫，其余类的键名错误全靠读代码的人自己核对。

**误解六：以为每个标签对应一条独立的运行方法。** 六类标签实际走五条方法：`Performance` 与 `FullTextSearchPerformance` 共用 `_run_perf_case`。装配阶段的「FTS 不支持就拒绝」是对标签的判断，运行阶段路内「按什么口径打分」是对实例属性的判断，两套认法别混。

**误解七：以为历史文件里的老编号读回来还是老编号。** 读 `result_*.json` 时编号 `6`–`9`、`12`–`15` 会被 `get_case_config` 改写为 `400`，并把过滤率与数据集尺寸类型写进 `custom_case`。同一条用例新提交走老类、读旧文件走新类，回去再提交就是 `400`。若你按编号聚合历史结果，老编号与 `400` 会被算成两条。

**误解八：以为多租户与云冷延迟同属「云上专项」路径。** 两者标签不同、走法不同：多租户（`800`）继承 `PerformanceCase`，`label` 是 `Performance`，走性能路（装载后搜索，只是多了租户标签与 `measure_recall=False`）；云冷延迟（`700`）继承 `Case` 直接，`label` 是 `CloudColdLatency`，走只搜不装的专路，还要求预先满足「不清旧、不装载」。「名字都带云」在分派上没有任何意义。

**误解九：以为新增用例只需在表里补一行。** 补类、补表、（若上页面）补展示排序与簇定义，三处缺一不可。只补表不上页面，则该用例对页面用户不可见；只补类不补表，枚举可查到类却造不出实例；把参数化枚举误放进 `DISPLAY_CASE_ORDER` 会在模块导入时因缺参直接崩页。仓内新增用例的历史改动面（看 `Performance` 与 `400` 的引入方式）始终是「类 + 表 + 页面入口」三件套。

**误解十：以为 `case_name`、`case_description` 是廉价的属性读。** 它们每次调用都全量构造一遍实例。`CASE_NAME_ORDER` 的模块级推导在导入时把十一条固定档类的名字都算出来——固定档类构造便宜（含数据集管理器类属性引用），所以没人察觉；但若把任一参数化类放进那张表，导入就会因缺参失败。页面端需要名字时应缓存实例，而不是循环里反复调这两个方法。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `vectordb_bench/backend/cases.py` | `CaseType` | 30 个成员的编号枚举；`Custom = 100` 是无类的缺席者 |
| `vectordb_bench/backend/cases.py` | `case_cls` | 编号 → 查表 → 摊字典 → 实例的唯一入口（三行）；返回实例非类 |
| `vectordb_bench/backend/cases.py` | `type2case` | 29 条编号→类映射，文件末尾的手写字典 |
| `vectordb_bench/backend/cases.py` | `CaseLabel` | 六个成员（`auto()`）；运行分派的真正依据 |
| `vectordb_bench/backend/cases.py` | `Case` | 树根：五字段、`filters` 默认实现、`is_multitenant` 默认 |
| `vectordb_bench/backend/cases.py` | `Custom` | 枚举占位成员，无对应类，查表得 `None` |
| `vectordb_bench/models.py` | `CaseConfig` | 编号与裸字典的中间形态；`.case` 属性是分派的实际触发点 |
| `vectordb_bench/models.py` | `get_case_config` | 历史文件的编号翻译：老八条改写为 `400` 并补字典键 |
| `vectordb_bench/backend/task_runner.py` | `CaseRunner` | `run` 的六路标签分派（五条方法，性能与 FTS 共路） |
| `vectordb_bench/backend/task_runner.py` | `_run_capacity_case` | 容量路：只报最大条数 |
| `vectordb_bench/backend/task_runner.py` | `_run_perf_case` | 性能路（含 FTS 路内分叉） |
| `vectordb_bench/backend/task_runner.py` | `_run_streaming_case` | 流式路 |
| `vectordb_bench/backend/task_runner.py` | `_run_cloud_insert_case` | 云插入路 |
| `vectordb_bench/backend/task_runner.py` | `_run_cloud_cold_latency_case` | 云冷延迟路 |
| `vectordb_bench/backend/assembler.py` | `assemble` | 单条装配：读实例、FTS 支持性检查、造 `CaseRunner` |
| `vectordb_bench/backend/assembler.py` | `assemble_all` | 按标签分桶、过滤器准入、桶序拼装（决定相对执行序） |
| `vectordb_bench/frontend/config/dbCaseConfigs.py` | `DISPLAY_CASE_ORDER` | 页面展示的十一条固定档排序（非分派表） |
| `vectordb_bench/frontend/config/dbCaseConfigs.py` | `CASE_NAME_ORDER` | 导入时调十一次 `case_cls()` 取名字 |

## 参考

- [VectorDBBench 源码仓库](https://github.com/zilliztech/VectorDBBench)：本页所有符号的出处，`vectordb_bench/backend/cases.py` 的 `CaseType`、`type2case` 与 `CaseLabel` 覆盖了整页的分派链。
- [Python 枚举文档](https://docs.python.org/3/library/enum.html)：`auto()` 的取值规则与枚举成员为类属性的语义，是 `CaseLabel` 六成员数值的依据。
- [Python 字典文档](https://docs.python.org/3/library/stdtypes.html#dict)：`dict.get` 对缺席键返回 `None` 的行为，是「缺席枚举抛 `TypeError` 而非 `KeyError`」的依据。

## 与主核 / AI 的关系

主核的“配置对象”是启动时的全局参数（页大小、缓冲策略），数量少且形态固定，对照这一页的「编号 → 类」分派，有几条可平移的结论：

1. **当分派目标只有几十种且全是静态已知时，手写一张显性映射表比注册机制更耐读。** 表的每一行都是一条已存在的事实，读代码的人数一遍就数清；自动注册省的是「补一行」的体力，换来的是导入顺序与误登记两种长期成本。对 agent 生成代码而言，手写表还有一个额外好处：表与类定义在同一文件里，增删用例时两处改动在 diff 里相邻可见，不容易漏改。
2. **用整数编号做对外标识、内部另用标签做行为分派，是值得学的双键设计。** 编号管「落盘与传输时怎么存」（JSON 里一个整数，跨版本稳定），标签管「运行时走哪条路」（枚举值含义随实现演进）。两键分离后，改编号（插入新用例）与改 label（调整执行路径）互不干扰。主核若有「落盘格式编号」与「运行时模式枚举」两套值，值得显式分开命名，别让前者兼作后者。
3. **裸字典摊开构造的代价是键名错误静默化，分派层要有显式收敛点。** 这一页的教训是：参数化类的 `__init__` 里那几行字符串转枚举、JSON 解析、互斥检查，就是「没有 schema」时的手写 schema。写 AI 的配置生成代码时，若跳过这一层直接摊字典，拼写错误会以「默认值悄悄生效」的形式潜伏到结果阶段才暴露。给每个分派目标写一小段显式收敛，比全局加一个校验框架便宜得多。
