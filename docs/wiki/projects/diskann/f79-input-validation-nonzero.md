---
project: diskann
feature: input-validation-nonzero
title: "参数校验与非零类型防线：能解析的 JSON 不一定能执行，半合法数组也不自动满足每项约束"
page_type: feature
schema_version: 2
refs:
  - path: diskann-benchmark/src/inputs/graph_index.rs
    symbols: [GraphSearch, validate, search_l, search_n, MultiInsert, batch_parallelism, NonZeroUsize, SearchPhase, IndexLoad]
  - path: diskann-benchmark-runner/src/input.rs
    symbols: [Input, from_raw, Raw, Checker]
  - path: diskann-benchmark-runner/src/checker.rs
    symbols: [Checker, register_output, find_input_file]
  - path: diskann-benchmark-core/src/build/api.rs
    symbols: [Parallelism, dynamic, sequential, fixed]
  - path: diskann-utils/src/views/rowmajor.rs
    symbols: [Layout, TryFromError, try_from_data, from_element, row_unchecked, LayoutError]
  - path: diskann/src/graph/test/provider.rs
    symbols: [Config, ConfigError, max_degree, MismatchedDims, DimCannotBeZero]
---
## 先讲个场景

准备一次搜索基准，输入中有 `search_n` 和一组 `search_l`。若列表前面两项均满足要求，最后一项却比候选数小，那么这份 JSON 虽能读取，整组搜索参数仍不能成立。矩阵配置也常出现另一种误判：尺寸已填好，实际传入元素却少一个；如果只看行列而未核对长度，后续范围访问的前提便没建立。再看强类型，把线程数或批大小表示为 `NonZeroUsize`，零值在构造该值时就会失败；普通整数则可被 JSON 接受，须另经过关检查。两类限制要看的字段与修复办法也不同。关于数与数的关系、数据与布局的对应、有限目录的独占，应该分别由能检查它们的入口报告。下面先看各类检查，再看失败后可用的信息。

<figure class="wiki-viz" data-viz="diskann-f79-validation-layers" data-kind="arch-layers" data-title="从 JSON 到执行的四道门：结构解析、配置约束、构造路径、运行时最后检查"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f79-validation-layers.html" title="从 JSON 到执行的四道门：结构解析、配置约束、构造路径、运行时最后检查" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

为数值域与结构化前提用 `NonZero*`、配置构造函数、错误返回和显式 `validate`/`from_raw` 分不同层把关；只把已核验的值交给批调度、矩阵构造或有前置条件的内部访问。

## 机制是什么

在 benchmark 的图输入里，`GraphSearch` 有 `search_n: usize`、`search_l: Vec<usize>`、`recall_k: usize`。`GraphSearch::validate` 遍历每个 `l`，若有小于 `search_n` 则错误并带位置；它并不亲自限制整组搜索值的上界、不调用实际索引，也不因某个窗口值看起来合理就推断全套 groundtruth 完整。批量建图 `MultiInsert` 的 `batch_size` 和 `batch_parallelism` 直接用 `NonZeroUsize`，反序列化时零数在这些字段的构造点就不能成立；搜索窗口的可配置字段则是普通 `usize`。不要把库中某几个非零字段统一说成所有运行参数都已有强类型保护。

`Input` 定义 `Raw` 与 `from_raw`，raw 是 serde 可解形状；`as_input!` 宏拿来调用目标类型的 `validate`，成功后仍返回一个具体输入对象。路径解析发生在这个阶段：`Checker::register_output` 需要已有目录、能拼成绝对路径或配置了输出目录，并防止两个请求登记同一输出目录。字段有整数、地址是字符串还不够；目录不存在或某个已实现的约束漏过，都可能让运行继续到后一层。这里讨论的是函数真实职责，不是把它们称为一套完整验证系统。

**构造类型本身也能做防线。** `rowmajor::Layout::new(nrows,ncols)` 用 `checked_mul` 查元素个数和字节跨度，限制到 `usize` 与 `isize::MAX` 的安全范围。三种矩阵 `try_from_data(data,nrows,ncols)` 先构造布局，再验证所供数据长度正好等于行×列。`Owned::from_element`、`from_fn` 的捷径会在错时 panic，适合明确编程或测试调用，非把无法恢复情况冒充可用的 Err 值。维度未检查前不去算可能溢出的下标，正靠构造后使用 `layout()` 的已成立前提。

**一些索引内部的前提是给调用方的。** `Matrix` 是 `unsafe trait`：配套指针与布局在借用有效期间必须描述正确对齐、初始化、归属在允许范围中的连续切片；`row_unchecked` 有 caller 必须满足范围的前置。`from_data_unchecked` 的调用者必须确保长度与 `layout.num_elements()` 一致。间接能做此事不代表可向用户暴露一个任意数字就能调用的无检查函数；安全封装应检查后再调用或由已检查输入推导其成立。

<figure class="wiki-viz" data-viz="diskann-f79-validation-timeline" data-kind="timeline-gantt" data-title="一项配置在解析、验证、构造和执行时分别被检查，不是把校验都放在 JSON 解析之后"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f79-validation-timeline.html" title="一项配置在解析、验证、构造和执行时分别被检查，不是把校验都放在 JSON 解析之后" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

**类型、配置与视图分别存了什么。** 非零整数保存的是能证明不是零的数值，并未保存某件实际资源成功创建的事实。`Config` 的字段描述想要的维数、距离和出边容量，起点出现在可检索映射里。`Layout<T>` 只有行数、列数及类型标记，不拥有存储；拥有数据的对象才另外保存指向该内存的指针或切片。借用视图再把合法生命期写进类型里。看见这些字段都存在，只能说明它们描述了一个对象，并不自行证明使用者会用同一套范围来解释。

`Parallelism::dynamic(batchsize: NonZeroUsize, ntasks: NonZeroUsize)`、`sequential(batchsize: NonZeroUsize)`，以及 `fixed(batchsize: Option<NonZeroUsize>, ntasks: NonZeroUsize)`，禁止零值进入相应运算；`Fixed` 的 Option 是允许整段一个批次，不是允许批大小为零。线程数进入运行时构造，即使非零也不保证系统资源申请一定成功。类型只保证本层定义的值域，调度是否更快要实际测。

`Config::new` 的 `max_degree` 是 usize 输入，内部转成 `NonZeroUsize`，为零给 `MaxDegreeCannotBeZero`。起点列表至少一个、维数非零、各维相同、ID 不重复；相同维数在各送入者之间核对后才检查是否为空与唯一。配置构造时已检查，后续测试提供者的 `release`、`delete` 或写操作还会各自核对范围、身份与是否存在，不会因已有一个好 Config 而消失。

`Layout<T>` 保存行数与列数，合法范围由构造或预先证明后创建。`rebind<U>` 换小元素时起点可复用原布局，换大元素要再次验证新字节数。`TryFromError` 把原数据放在错误里并说明布局还是长度不符，`into_inner` 可取回传入数据；`as_static` 给出去除该数据依赖的摘要。这只是具体错误返回的能力，并非所有包装错误都能读回原数组。

**在正确元件中仍可能写错组合。** 即使每个 `l` 都是正常 usize、每个目录名都是普通字符串，也不能使两个任务共享同一实际输出目录；目录占用留给 `Checker` 的集合记录核对。一个索引维度正确并不保证配上正确查询宽度或距离，搜索值齐备也不保证召回参数与参照表行宽满足要求。配置值界线之外仍有跨对象与跨阶段的协调。

<figure class="wiki-viz" data-viz="diskann-f79-when-rejected" data-kind="matrix-grid" data-title="哪类错误在哪里暴露：可解析、可构造、可调度与可返回结果不是一种资格"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f79-when-rejected.html" title="哪类错误在哪里暴露：可解析、可构造、可调度与可返回结果不是一种资格" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 1. 输入取值与组合约束分开

`GraphSearch::validate` 对 `search_l` 的每一项比较大小。遇到第 `i` 项不符合立即报 `Err`，错误含从零起的位置与具体限制；别把位置错当 JSON 行号。无符号类型不存在负值，向零或关系错误取下限则看 validate。数组里前几项合法、最后一个值正好大，仍应检查所有元素，没有“只看代表一项通过就全局通过”的捷径。

### 2. 先证明数值可表达，再落到实践参数

`NonZeroUsize` 的值可通过 `.get()` 取得普通大小，强类型界定与消费时的转换并不矛盾。零批调度让循环可能永远没有进展，因此这些构造器不会提供这种没有明确含义的数值。上层数字未受类型约束时，可用 `NonZeroUsize::new` 返回 Option 并映射为 validator 错误，再由成功获取的值调用下游。不要逢零就设成默认 1，使输入里的非法配置被悄悄改写，让后续配置记录不再反映真实请求。

### 3. 先验字节上界，不把分配失败变成溢出

`Layout` 用 `checked_mul` 先检查行×列，再查乘元素大小后的字节上限。`try_from_data` 即使已通过这点，还查实际 `data.len()`；它接受 Box、只读切片或可变切片，不同所有权得到对应的 TryFromError，可退回原数据调整布局。布局与其元素类型配套；把布局给另一类型时 `rebind` 可以改变结论，单凭内存字节数不够。失败的借用构造不是为了在错误里保存一个活的可变引用，而是由各具体适配器提供可退回的原数据。

### 4. 显式错误与 Panic 的边界

带 `try_` 的构造、带 Option 的 row 获取、带 false 的状态验证等是可判断路径。`ref.subview(range)` 对反序或越界返回 None，不能假定无效后会自动取邻行。非 `try_` 的构造在某些已确定布局上直接 panic，适合测试里的假设；不要当线上总能优雅报告失败。超过行数的 `row(row)` 也可能 panic；`get_row` 或先自行界检查才给错误分支。`unsafe` 函数省去检查是出于成立前提的调用契约，并非给普通业务输入的一条更快的合法路径。

### 5. 跨字段验证不同于单个字段类型

`Config::new` 靠收集与后续检查判断起点 ID 独特、共同维数、起点存在和度非零；这与向量是否属于同一数据集、邻居列表是否有重边是另外的检查。输入验证器也只在被调用入口作已实现约束，不能预言未创建索引的实际执行情况。`type` 标签的匹配与最终算法的匹配都要看支持矩阵；可解析整数不等于匹配了那种库。该链把快速报错和需要读取数据的报错区分开，但不把常见失败称为全部错误已被穷尽。

### 6. 文件与输出约束也有自己的构造检查

`GraphRangeSearch::construct_params` 调用 `Range::builder(...).build()` 组合半径、窗口、beam 等搜索参数；组合规则归所在构造函数，不能靠 JSON 解析器替它宣布全部配置正确。路径探测中，`register_output` 的拒绝也可能是目录已被其他请求使用，重新创建同名同内容的索引不会让占用集合变空。可以改变内部使用的目录名，或为独立测试准备隔离目录；不存在路径不自动等于可替你递归创建。不要把上述校验误当成速度和资源限制。

### 7. 构造检查后使用现值，不绕过必要前提

对内部需要访问某行的函数，先验证 `r < nrows`、`c < ncols` 再进入 unchecked 指针操作；这些函数依靠范围已满足。外部尚未检查时走 `get_row`、`get_element`。`from_element_with_layout` 与 `from_fn_with_layout` 接收已有布局，取其中元素数量，构造的数据与布局必须一致；未验证入口不给未知尺寸建设“随便填长度也许就行”的约定。调用审查要确认是否握有这些前提，不仅看测试没触发 panic。

## 一次操作里数据怎么变

下面的一次主动校验和一次借数组尝试，只说明各层报告失败时哪些数据仍未变成可用结果。实例中的数只供对照，不是运行某个基准的实测数据。

假设一份 JSON 在 `search_l` 给出几个大于 n 的窗口，末项小于 n。serde 把它反成包含数字的 Vec，此时没有索引操作。进入 `from_raw` 后，`validate` 遇到末项便返回错误，报告该项从零数的位置。之前大值各自正常并不结束检查；循环提前返回，不再造搜索任务。若批参数保存为 `NonZeroUsize`，零数则先在类型构造处以 None 被拒，根本没机会进入批调度起点的循环。

夹具准备过程中，这些边界通常在还没有创建任何索引时就会暴露。同样一组维度数值成功构造后，仍要明确对象保持视图和底层借用约定；构造一次不是对之后所有修改的保证。另一份矩阵尝试给 `Owned::try_from_data` 传入长度不足的数组。行数与列数都看起来正常，构造仍返回长度不符的错误，原数据可以取回；布局与内容不会作为成功矩阵交给后续切片。若数据齐全、布局合格，之后 `get_element` 对越界列返回 None，`element` 会 panic，而无检查版本要求已证明索引成立。修改数据不应静默补零，选择另一种实际合法布局要明确重验字节范围。交回构造器的视图仍属借用，不能因一次借用成立就当成对原底层的长期独占保证。

拿到错误以后，出于诊断还是恢复的目的也要区分。想把矩阵重读成另一形状，要看错误里有没有原数据、它是不是布局而非长度不合，以及另一布局验证能否通过。若只读到带错误的文字，就不能假设原数组仍被程序保存。给搜索窗口保留一条错误文案时，更先要看那一项是否已校验、为何而错，再决定改输入还是换对应实现。

## 关键取舍

零值由类型限定可减少内部对特定错误情况的处理，并把已成立条件带入编译器；代价是更多字段必须在构造处提供明确合法的值。普通参数解释更通用，但额外需要返回错误。安全 `get` 和 `try_` 能报告，热路径在已验范围可不重复分支；早期错误让实验配置可走，却没有替代所有运行状态检查。输入在调用前验证能防大量常见失误，却不能把数据、查询或磁盘内容互相证明一致；对真实向量或 AI 生成嵌入的合法性仍需数据来源负责。

## 边界与常见误解

- **不是所有整数都用 NonZero 类型。** 有的字段在强类型构造就拒零，有的普通 usize 留给较晚的 `validate`、函数或运行时；没有一处总表涵盖全部。`Option<NonZeroUsize>` 只允许 None 而非零。
- **不是 JSON 反序列化成功就能执行。** 数值满足类型还需满足字段关系、路径指向规矩、匹配到具体实现与可运行模式；不同阶段给出不同错误。
- **不是 `validate` 能证明消费者的所有需求。** 输入级、布局、数据读取和索引前置分别检查；依赖已决定时也无须用无检查接口，不能只看输入类型是 usize。
- **不是 `from_element`、`element` 一定返回错误。** 部分构造和下标访问是 panic 路径，错误返回或 None 的 API 另列。`unsafe` 的契约不代表参数已检查；既要看使用者的先决条件，也要知道它允许承担什么未定义风险。
- **不是把非法值换成默认值就是恢复。** 零线程改一、缺失目录自动新建可能掩盖输入与实际情况；用默认值重跑和按原请求重试是不同动作。应先看当前层定义的是拒绝、错误传播还是专门的修正方案。

## 源码落点

| 位置 | 符号 | 校验内容 |
|---|---|---|
| `diskann-benchmark/src/inputs/graph_index.rs` | `GraphSearch::validate`、`MultiInsert` | 搜索窗口下界和部分构造值域 |
| `diskann-benchmark-runner/src/input.rs` | `Input::from_raw`、`as_input!` | 解析后委托目标校验 |
| `diskann-benchmark-runner/src/checker.rs` | `register_output`、`find_input_file` | 文件定位与目录占用 |
| `diskann-benchmark-core/src/build/api.rs` | `Parallelism` | 不允许零任务或零批的内部调度输入 |
| `diskann-utils/src/views/rowmajor.rs` | `Layout::new`、`try_from_data`、`Matrix::get_row` | 上界、数据长度与访问选项 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann-benchmark` 输入、`benchmark-core` 调度和 `diskann-utils` 观点类型。
- [Rust `NonZeroUsize`](https://doc.rust-lang.org/std/num/struct.NonZeroUsize.html)：值域与转换语义，不代替项目自定义检查。

## 与主核 / AI 的关系

主核接入搜索查询时，对向量维数、返回上限及过滤条件不能只检查是否非空，还要核对组合是否与索引兼容。构造出合法大小的内部值，把跑批、偏移与切片假定一次解释，比各线程临时查缺更易审。AI 图中维度或量化宽度错误可能能反序列化出整数，但有数值风险；准备阶段拒掉它，比生成坏索引候选再靠召回低猜测要稳。层内能强建的值和层外负责落实的条件应明确交接，不将测试当真输入万无一失的证明。
