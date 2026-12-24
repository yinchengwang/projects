---
project: diskann
feature: benchmark-job-json-output
title: "基准作业与 JSON 结果：先匹配注册表，再建库或加载，逐项保存结果而不是整轮重跑"
page_type: feature
schema_version: 2
refs:
  - path: diskann-benchmark-runner/src/app.rs
    symbols: [App, Commands, Check, Checkpoint, dry_run, allow_debug]
  - path: diskann-benchmark-runner/src/jobs.rs
    symbols: [Jobs, Partial, Unprocessed, load]
  - path: diskann-benchmark-runner/src/input.rs
    symbols: [Input, from_raw, tag, serialize, Any]
  - path: diskann-benchmark-runner/src/registry.rs
    symbols: [Registry, register, call, debug, find_best_match, register_gated]
  - path: diskann-benchmark-runner/src/result.rs
    symbols: [Checkpoint, checkpoint, save, atomic_save, RawResult]
  - path: diskann-benchmark/src/index/build.rs
    symbols: [single_or_multi_insert, save_index, load_index]
  - path: diskann-benchmark/src/index/benchmarks.rs
    symbols: [IndexSource, BuildResult, run, run_build]
---
## 先讲个场景

同一份索引，要在两种搜索参数下比较，又想在改代码后重新跑一遍查询。开发者希望写出一列待办实验：每项说明数据、索引来源、建图参数、查询量和输出。读作业时缺了数据路径应马上指出哪项有问题；运行中第一项已有结果而第二项还很久，也应保留第一份。DiskANN 的 `diskann-benchmark` 把 CLI 与 benchmark runner 分开：注册一个类型，给它一个输入标签和处理实现，命令行用 JSON 描述多个作业；结果则按作业成对保存，不靠命令行临时打印出来的表再人工转录。尤其当一次性建好索引后再测试若干查询设置，读者要能区分图是怎样得到、实际跑了哪些查询，以及在失败前究竟哪项已有记录。本页沿着输入外壳、注册派发、索引阶段和结果写入的路径回答这些问题，不把一份看似正确的配置等同于一次已完成的测量。


## 一句话职责

命令行加载 `jobs` 数组，按 `type` 找注册的 `Input` 并转成可执行输入，再由 `Registry` 在运行前检查是否匹配到基准实现；实现以 `Output` 报告进度和结果，runner 用 `Checkpoint` 将作业输入与结果写入 JSON。

## 机制是什么

`graph-index.json` 的顶层并非只有作业对象，而是 `search_directories`、可选 `output_directory` 与 `jobs` 列表。各项把 `type` 和 `content` 拆开；`jobs::Unprocessed` 用 `#[serde(rename = "type")]` 读出标签。加载过程两段：`Partial::load` 将通用结构解析出来，`Jobs::parse` 再查对应的 `Input`、执行 `try_deserialize`。同一份文件中可以有多个不同类型的作业；类型自身做路径解析和约束验证，不是 CLI 统一到每个字段的硬编码。

`Input::Raw` 描述可反序列化的 JSON 外形，`Input::from_raw` 检查它并构造运行状态；`tag` 用来识别类型，`serialize`给出作业的序列化视图。注册表还会登记 `Benchmark` 的输入种类、生成可调用的具体实现。有时多个实现能处理同一种输入但各自要求的数据类型不同，`try_match` 会返回得分；`find_best_match` 据得分选，过不了匹配时 `debug` 打印候选和原因。标签查得到不等于这次输入一定能跑。

**建库和加载是同层分支。** 以 `graph-index-build` 的 `IndexSource` 为例，`Build` 分支持有建库配置与数据，构造索引并做单插或多插；`Load` 分支载入之前保存的索引目录。训练或建库后的写盘并非由 TOML 或 JSON 自动发生，`save_path` 与 `load_path` 由基准实现解释。查询阶段在两者之后接入，无论新建还是载入都可以进入搜索。若只想得到一个已有索引的唯一结果，不依赖旧代码悄悄重建。

**结果的保存顺序有独立层次。** `App::run` 先建立结果列表，调用每个作业前从输入列表和已完成结果创建 `Checkpoint`，并把它交给具体 benchmark；有些实现用它保存中间统计。主循环收集返回值，再把新结果加入列表并 `save`。`RawResult` 只有 `input` 和 `results` 两列，而 checkpoint 的实际序列化是 `input`、`results` 配对的数组。两者相关但不等同于“一个含全部顶层配置的单对象”；不能把结果数组简单代替原输入文件交给下一次执行。


## 数据结构长什么样

`Partial` 有 `search_directories: Vec<String>`、`output_directory: Option<String>` 与 `jobs`。`Unprocessed` 的 `type` 与 `content` 保留到注册类型接管；成功验证后的 `Jobs` 持有若干 `input::internal::Any`，类型擦除但仍可下转。`Registry` 的输入映射是 `HashMap<&'static str, input::internal::Input>`，基准列表是 `Vec<RegisteredBenchmark>`，前者用于 JSON 找标签，后者用于得分与派发，不能当作同名一一对应。

`Checker` 保存输入搜索目录、可选输出根目录，以及当前注册过输出集合 `current_outputs`，用来挡重复占用。`Input` 的检查并不只是“路径字符串存在”：`Checker` 按绝对或相对解析输入文件，按顺序在搜索目录找相对文件，输出注册要求目录和允许的根。`Output` 是进度展示的接口；默认写标准输出/标准错误，`Sink` 与 `Memory` 可隐藏或收集供测试。

`Checkpoint` 持有输入与结果的借用切片和目标路径；`CheckpointInner` 序列化为 `{input, results}` 项组成的数组。`Append` 是实际要写的中间视图，只多一个 `partial` 放在下一个结果槽。若写入一个已满或不存在槽，构建/序列化会失败，不能借 checkpoint 扩张输入清单。`BuildStats` 则是具体实现返回的总结，含有 `total_time`、`vectors_inserted` 及延迟分布；搜索又有独立统计对象，它们如何嵌套进最终 JSON 受实现输出类型控制。`Benchmark` 的 `Output` 类型给出结果意义，`serde_json::to_value` 把具体返回值放入结果列；一张图的结果可能是搜索输出和统计的包装，也可能是逐条或运行中管理的汇总，不能只看 `Benchmark::Input` 名称便预设 JSON 布局。

**校验发生在把路径变成作业的时候。** `Jobs::parse` 给每次解析传入同一个 `Checker` 及已检查的搜索目录和可选输出目录，业务输入才有机会验证配置并解析资源名。较晚才执行的建库或载入也不必由外壳在第一个 JSON 括号闭合时完成全部文件 IO；有些检查是格式层面的，某些运行条件留给实现返回错误。保留“所有可能错误都在解析阶段”的说法会误导，实际工具提供 dry-run 来覆盖已装入的校验链，不替代真实读取全部数据。

**样例里的参数与类型要一起读。** `diskann-benchmark/example/graph-index.json` 展示 `index-source: "Build"` 或 `"Load"`、`data_type: "float32"`、`distance`、`max_degree`、`l_build`，以及 `search-type`、查询文件、groundtruth、`search_n`、`search_l`。这些是具体 `graph-index-build` 的合法结构，不是所有 benchmark 的通用键。另一个输入可要求不同的基础数据类型、不同的阶段或可选配置；不能只照抄 JSON 后援引同一个实现。


## 怎么实现的

### 1. 通用 JSON 外壳不是全部校验

`Jobs::load` 经 `Partial::load` 进入 `Jobs::parse`，为每个 `type` 查注册表。`Unprocessed` 不负责把不同作业强制转成一个业务结构。用户注册的输入在 `try_deserialize` 中作字段、路径和运行条件检查；该阶段会保留第几次作业的语境。只有外壳有问题时才会在早期直接反序列化失败。第一节说要解析期挡住错误，具体落在每个输入的类型与检查器，而不是两份不同库都靠同一个通用 JsonSchema。

### 2. 类型确实决定谁被调用

`Registry::register` 把基准的 `Input` 登记，并保存名称、实现与包装；`register_gated` 保留不可用的理解和指导性错误说明，尤其同一个标签已有具体实现时会拒绝重名冲突。`debug` 的错配结果还可以区分哪些 thunk 因功能未编译或无匹配得分而失败。匹配到一个“最合适”不意味着所有配置由它实现；比如 `graph-index-build` 的实现还需数据类型与搜索插件的支持。具体查询的特征与 `try_match` 对比，不能拿示例里的作用名代替实际编译特性。

### 3. 正式运行比 dry-run 多一点检查

`Commands::Run` 先解析和匹配所有作业，再 `dry_run` 提前返回，不创建索引和结果。正式路径先检查调试模式；源码明确 debug/test 构建默认拒绝基准，以免报告误代表性的性能，`allow_debug` 可显式绕过。随后外层把检查后的输入序列化为 JSON 数组，对每项通过 `Checkpoint` 提供输入与先前结果。对很多基准，这种固定顺序是依据底层切片产生的，不是并发同时完成所有实验。

### 4. 一个新索引与一个旧索引在阶段上会合

`IndexSource::Build` 运行构建，产出 `Some(BuildStats)`，若有保存路径就调用 `save_index`；`Load` 调用 `load_index`，返回现成索引和 `None` 构建统计。两种都被交入搜索实现，所以“跳过建图”并不等于跳过加载验证、数据配置构造或查询。`graph-index` 的代码在正式搜索前调用 `checkpoint.checkpoint(&build_stats)`，因此可能在最终整个作业完成前已经有构建阶段快照；但具体统计的 JSON 结构不应从这段演示外推到所有实现。

### 5. 结果的持久化不是打印一份 JSON 字符串

`Checkpoint::checkpoint` 给中间值新增一项，`save` 保存当前结果，调用 `atomic_save` 先写到带 `.temp` 后缀的路径，再重命名目标。临时路径存在就会返回错误，它并未删除任意旧临时文件。这是“在本 checkpoint 写法的约定下避免部分写出”的手段；它只保护 JSON 写入这一段，不自动使磁盘索引构建、原数据与结果跨文件事务一致。

### 6. 输出到终端的进度与结果文件不划等号

`Output` 同时提供 `sink` 和 `draw_target`，默认进度展示和普通打印走不同流，也可能在测试中隐藏。`BuildStats` 拥有向量数、总时长、插入延迟分布等，并且通过 `Serialize` 进入结果；很多显示字段只服务于阅读，不能据此假定对应的机器结构也有同样名字或单位。如果写回归比较，应先检查实际结果与检查器；不是把所有 stdout 文本清洗成数字即可获得可信采样。

### 7. 保留已完成的结果，但不会替你省掉重执行

主循环在一项完成后把结果加入 `Vec` 并写文件；中途失败的作业会使当前程序退出，尚未完成的本项没有天然对应的完整值。下次重新运行整份输入文件，按其执行流程仍会重新验证和尝试所有作业，并不自动从结果 JSON 继承索引或跳过前缀。若希望再次只用保存的索引，必须在输入侧配置加载分支；源码没有声称从单份输出文件断点续跑。保留每轮原子写入主要是让已完成值可读，而不是调度状态的续作日志。具体作业可能通过传给它的 `Checkpoint` 保存阶段统计，但外层主循环仍需等作业返回结果后才把该结果压入已完成的数组。一次失败之后，使用者看到的是前一阶与可能的部分统计，不能把每个文件都当成一个已经完成且可自动恢复的实验。

### 8. 命令行与实现接口有两层入口

`main` 先构造自己的 App 参数，再调用 runner 的准备注册函数集合。`benchmarks`、`inputs` 和 `skeleton` 能帮助生成骨架，但骨架里的 `jobs` 或具体示例不保证在市面某台机器已有数据。用户应该用准确的 `--input-file` 与 `--output-file`，先查可用类型和用法，再填输入。此处描述的是该 crate 的 `diskann-benchmark`，不是任意 JSON 配置读进来都会自动启动某个相近实验。

## 一次操作里数据怎么变

准备阶段把通用清单变成 `Jobs` 内存对象，各作业保留原始内容和解析结果；这一步主要不创建图。运行阶段先写出已检查的输入列表，随后对第一项构造 checkpoint 与结果壳。建库分支加一组插入记录并可能写盘索引，加载分支不加构建统计；两者交到查询执行函数。结果 JSON 持久化后，下一个作业以此时已完成的列表为先前结果，继续追加而不是覆写第一项。

一次完整结果若已写入，并不强迫在同一程序内立即释放所有索引或输出缓冲；借用列表、输出文件以及执行中图的生命期仍按执行代码和调用约定管理。不要在第二项仍运行时用另一个写入者盲改同一个结果路径。若某项中途报错，已经保存的前项还可以检查，正在运行的图可能仅在内存或已写入指定索引路径，不一定有对应完整 JSON 结果。输出记录的 `results` 也不能凭空证明所有磁盘保存步骤已完成：做的是外层框架循环和实际基准调用，无需因打印结果再建图。

预先序列化的输入列表在调用具体实现之前已构造，结果文件会在调用返回后加上该项。因此一次失败不会让已经成功的条目从结果文件消失，但尚未成功的项也不会凭输入列表自动补上成功占位；重新运行的程序需重新匹配所有类型并走到具体实现。输出缓冲、构建统计与结果槽各自转为 JSON 值，具体实现在图构建与查询阶段还会用同样的输出接口，但通用信封不定义所有内部阶段的缓存或索引布局。读者要辨别本次输出只是包装还是完整采样，应从实现 `Output` 及 `Serialize` 决定。

## 关键取舍

命令行用注册表把输入形状与实现解耦，让一个二进制包多种图、量化和查询作业，同时保留匹配错误解释。实际执行并不由输入 JSON 任意调库，因此它便于扩大基准覆盖，也要求调用者选对数据类型和模式。对实验计划应只改变想比较的变量，例如在同一份数据和一次构建部署下扫搜索窗口；若把建图阶段和仅加载阶段的数字混列，结果差异就不能全部归因于查询算法。结果树和简单临时文件替换让结果可审查，但操作系统的可见性、内存状态和产物完整性是不同层次。这里需要的是可复现的配置和一致的测量条件，而非一组脱离硬件、数据与编译选项的绝对成绩。

## 边界与常见误解

- **不是所有作业仅靠键名找对应实现。** 标签只定位输入族；`Registry` 还需得分匹配具体基准，不能将所有具备某标签的输入视作已通过。例如同样是建图，距离和数据类型必须被具体实现接受，插件还选择理解哪种搜索阶段；缺失的编译特性则可在匹配错误里单独说明。
- **不是建库后查询和加载后查询有不同的结果模型必然。** 是否带构建统计有分支，但 `IndexSource` 两种来源都接到搜索阶段，具体输出要看接口类型。
- **不是加载分支完全不读输入或无需配置。** `Load` 还需要指明数据类型、距离及加载路径等；直接改一个文件名并不替代匹配设置。
- **不是 JSON 成对保存或 `dry_run` 就意味着图构建事务化。** 检查通过不保证索引正确性，结果保存也不替你重新运行；检查器本身也可能存在需要以后观察的行为。返回的上下文字段一般不替代具体实现的错误处理，紧凑的 JSON 也会丢失原始输入里的换行、注释和键顺序，不应把报错位置要求成原文件精确排版。
- **不是每个 benchmark JSON 都是与旧 `benchmark.py` 相同的结构。** Rust 结构与输入种类可能不同；请从当前 `example`、注册输入定义和当前运行的报告确认，切勿将示例中未用字段挪作义务。

## 源码落点

| 位置 | 符号 | 作用 |
|---|---|---|
| `diskann-benchmark-runner/src/jobs.rs` | `Partial`、`Unprocessed`、`Jobs::parse` | 通用作业骨架和类型调度 |
| `diskann-benchmark-runner/src/app.rs` | `Commands::Run`、`App::run` | 解析校验、dry-run、循环与 Checkpoint |
| `diskann-benchmark-runner/src/result.rs` | `Checkpoint`、`atomic_save`、`RawResult` | 输入与结果成对输出 |
| `diskann-benchmark/src/index/benchmarks.rs` | `IndexSource`、`run_build`、`run` | Build 与 Load 的汇合与查询 |
| `diskann-benchmark/example/graph-index.json` | 示例配置 | `type`、`content` 与真实输入字段 |

## 参考

- [DiskANN 仓库](https://github.com/microsoft/DiskANN)：示例 JSON、基准实现和 runner 源码的权威位置。
- [Rust serde JSON 接口](https://docs.rs/serde_json/latest/serde_json/)：JSON 通用类型和序列化的背景，不是本页对写盘原子性的保证。

## 与主核 / AI 的关系

在线服务关心查询，离线基准关心在稳定数据与构建条件下得到可比较的结果；这里分别保存输入、构建设置和结果，避免成功图表失去配置来源。数据库主核做索引发布时也应有版本化配置与可查看报告，但生产更新还需事务、可见性和生命周期规则；runner 的逐条输出并不自动变成这些机制。对 AI 检索团队，合适的相似性是靠明确 groundtruth 条件来解释实验，而非只看搜索窗口加倍后的单一值。

## 图示：注册、执行与结果核对

<figure class="wiki-viz" data-viz="diskann-f71-job-layers" data-kind="arch-layers" data-title="输入、注册表、benchmark 实现和结果文件的职责边界"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f71-job-layers.html" title="输入、注册表、benchmark 实现和结果文件的职责边界" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f71-job-lifecycle" data-kind="flow-chart" data-title="从 JSON 开工：先能匹配，再做可选运行；dry-run 只做前段"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f71-job-lifecycle.html" title="从 JSON 开工：先能匹配，再做可选运行；dry-run 只做前段" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f71-job-field-matrix" data-kind="matrix-grid" data-title="同一个 JSON 框架承载不同输入与实现，字段必须对齐所选的标签"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f71-job-field-matrix.html" title="同一个 JSON 框架承载不同输入与实现，字段必须对齐所选的标签" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>
