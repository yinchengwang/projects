---
project: usearch
feature: javascript-native-addon
title: JavaScript 原生附加模块与包装层
page_type: feature
schema_version: 2
refs:
  - path: javascript/library.ts
    symbols: [findBuildDirectory, currentDirectory, compiled, CompiledRows, CompiledMatches, CompiledIndex]
  - path: javascript/CMakeLists.txt
    symbols: [usearch_node]
  - path: javascript/lib.c
    symbols: [NAPI_MODULE_INIT]
  - path: javascript/types.c
    symbols: [usearch_js_bytes_from_value, usearch_js_rows_from_value, usearch_js_keys_from_value, usearch_js_arena_view, usearch_js_tape_from_value]
  - path: javascript/types.ts
    symbols: [RowsView, normalizeKeys, crossing, scalarOf, Matches, Deferred]
  - path: javascript/dense_index.ts
    symbols: [crossing, denseInsert, denseSearch, block, defer]
  - path: javascript/dense_index.c
    symbols: [usearch_js_index_search, usearch_js_finish_multiply]
---

# JavaScript 原生附加模块与包装层

## 先讲个场景

一个 Node 工具想把向量搜索接入现有的 JavaScript 服务，却不想把搜索算法重写一遍。它先安装包，再创建索引、放进查询，拿到的结果是一个带类型化数组的普通对象。项目代码导入时只写包名，看上去许多操作只是一句方法调用。实际上这里有两次不同的边界：JavaScript 的值如何经 N-API 变成原生调用，以及原生结果如何变成带属性和方法的包装对象。前一层知道地址、字节数和 C 结构体；后一层提供容易书写的配置与方法。如果一层不负责的事互相推给对方，就会误解缺省值究竟在哪里决定、装错版本为什么经常在找模块时失败、结果视图为何在下一轮调用后失效。本页从加载路径一直读到输出的类型化数组，观察哪一层真正做了哪些事。

## 一句话职责

Node 包把共享的 C ABI 编译为带 `.node` 后缀的原生附加模块，在外面的 TypeScript 类里选默认值、检查便于检查的形状、适配结果。原生层用位置参数和显式完成模式调用 C 接口，主要提供句柄、结果视图和底层执行对象；它不自己解析同名 JavaScript 配置。

## 机制是什么

### 包装层给用法，附加模块给链接

`javascript/library.ts` 的注释把边界讲得很直接：这里的签名是位置参数，缺省由包装类决定，不让附加模块猜省略值。`CompiledIndex.insert` 的类型列举 executor、completion、键、五个行描述值、扩展因子、统计输出等位置；普通 `DenseIndex.insert(keys, vectors, config = {})` 却能只写两个参数，因为它先由配置默认值、键规范化和行视图转换生成原生所需的一组实参。从名字相近判断谁是抽象类型并不够：两边都有“向量索引”的概念，却不是一份相同类型的代码由编译器在启动时自动翻译。

原生模块通常被视为短而明确的入口，包装类提供文档中公开的索引、计划、游标、执行器和 arena。维护两边需要认真对齐位置约定和类型，包装层的 `Compiled` 接口就是这张边界上的说明。这个分工的代价是一处新增原生参数时，不能只改 C 实现而假定 JavaScript 缺省值会自动补齐；好处是普通用户不必理解每个 C 字段，低级封装也无需靠参数名字猜测要做哪种操作。

### 点到原生模块，先找到文件

JavaScript 的运行环境并不因为一个要求执行搜索的调用而现场编译引擎。安装时准备原生文件，加载时再找匹配的产物。`library.ts` 用 `node-gyp-build` 从包含 `build` 或 `prebuilds` 的祖先目录启动包产物查找。若当前目录名为 `.next` 而自定义 node 让附加模块位于包层之外，它还会从旁边的 `node_modules/usearch` 处去寻找。到根目录仍未找到，便抛出 “Could not find native build for usearch”。这是目录定位阶段，不是索引创建或搜索阶段的错误。

当前源目录的识别也不是无条件直接读取 `__dirname`。代码先在条件可用时取 `__dirname`，不可用时用 `bindings` 的 `getRoot(getFileName())`，再交给上面的目录逻辑。它考虑打包器改写位置的情况，但没有把所有可能部署布局都变成无条件成功。因此「已安装 TypeScript 类型文件」和「找得到与平台匹配的 `.node`」仍是两个检查项。只安装了纯声明包、或者 bundler 把包装产物放到意料之外的位置，都可以先在加载阶段失败；它不会因此尝试退回到 JavaScript 纯算实现来替代紧邻的那次搜索。

### 原生模块的形状是附加模块，不是第二套算法

`javascript/CMakeLists.txt` 将 `lib.c`、`types.c` 与四个模态的 C 文件加进共享 `usearch_node`，再链接静态的 C 接口库。构建设置 `NAPI_VERSION=8`、C 标准 11，需要 `cmake-js` 提供 Node 相关目录与链接库；这是源仓自己的构建约束，并不意味着 React Native、Deno 或浏览器都能直接加载这个文件。`.node` 后缀与裸名 `usearch` 是产物定位接口的一部分，不能把它只当普通可执行文件。`NAPI_MODULE_INIT` 把 `CompiledIndex`、底层执行器、arena、标量表和各类能力查询放到提供的原生表上。包装层在导入时即取得它，包装类最终调用的是这张表，而不是另从网络上取得 JavaScript 中的图算法。

原生文件与 JavaScript 包装层同为树中源码，类型声明里写着接口，真正进入它们的边界依靠原生函数注册。即便 Node 支持 N-API，也还要符合支持的原生模块版本、平台产物、文件布局及构建设置；这是可以在 `cmake-js` 或打包环节需要额外处理的条件，并非每个 JS 运行环境都会接受任意机器码。插件的库是否用真实引擎或 stub 构建配置，又是另一层能力问题。

### 批次和值：先表述轮廓，再搬动数字

JavaScript 的普通标量键与二进制键不完全是一回事。包装层可把数组键整理为一个十六进制表示连续的 `Uint8Array`；而原生 `usearch_js_keys_from_value` 接 `Uint8Array` 或 `BigUint64Array`，前者必须总共是完整键宽，后者会按每项键生成原生键序列。某一层已检查过，不代表另一层可以放松校验，因为直接调用 `CompiledIndex` 也拥有自己必须拒绝的值空间。面向用户的那层做便于编程的规范化，原生层对明确的二进制形状再检查，这两段职责可以对照。

矩阵也遵循相同做法。裸数组是一行，一维数值数组的标量种类可从其类型读出；成批输入则用 `RowsView` 把 `data`、行数、列数、字节行距和 `Scalar` 同时指出。原生只接收由主包装拆出的五个位置数据，并按字节实际范围检查。不能把一个数字占多个字节的元素个数直接当字节宽度；例如二分一的压缩标量以位而不是本机字节表达，行宽需要相应换算。包层还给单行与矩阵提供参数形状；原生层不把数组对象当作具有形状推理能力的矩阵抽象。

## 数据结构长什么样

| 边界对象 | 可见字段或类型 | 它表达什么 |
|---|---|---|
| `CompiledRows` | 元组：`data`、`rows`、`columns`、`stride`、`scalar` | 输入的已有数据、行数、列数、字节跨度与数字解释，而不是一个拥有独立内存的矩阵副本 |
| `RowsView` | 五个只读字段，另可静态从连续数组构造 | 包装层用来承载同上信息的具名形状；对于单条数组，`rowsOf` 会生成一行描述供后续通信 |
| `CompiledIndex` 的 `insert` | 前面接 executor、completion，后面接键、行值与可选配置位置 | 这是一个方法表；参数以位置对齐，未提供的可选位置通常显式传 undefined |
| `CompiledMatches` | `keys`、`scores`、`counts`、`columns` | 原生的输出对象描述；分数是数值列、计数字为对应查询的有效结果数 |
| `RowsView`／`DenseVectors` | 输入的行描述与输出的形状包装复用相似字段 | 理解同一个“行”概念不代表输入内存归输出所有，归宿是调用与 Arena |
| `CompiledExecutor`、`CompiledArena`、`CompiledDeferred` | 句柄方法、描述或状态；非直接导出的普通矩阵 | 包装层保留对象并选择调用所需的生命周期，不把任意 JS 内存变成原生索引 |

`CompiledMatches` 中的键、分数和计数的数组类型不同，允许 JS 程序直接通过 `Uint8Array` 等视图访问；这些是所谓的公布界面，不能把 `keys` 一个字节当分数。`Matches`、`DenseProducts`、`DenseVectors` 的 JavaScript 类使用导出的数组；用枚举对应原生字符串标签，把状态映射回包装层异常。`CompiledRows` 只是一个普通描述，在没有被传入调用前可以随手创建；反过来，原生的 `"ram"` 等字符串与 JS 枚举类别、枚举到字符串的转换都在约定的边界上。名字可查并不能说明每一个对象能直接 `new` 出真实 native 句柄，用户应从包装类方法开始。

以一次两行查询为例，包装层可以保持 `RowsView` 的数据引用，把它拆成上述五个字段送进 native；若原始样本只是普通作为一行的数组，则行数与列数是包装适配临时算出的信息。原生解析之后得到的 `CompiledMatches` 也有行列维度，但它们是调用输出的结果，不是输入矩阵的镜像。键列的字节、数值列的元素计数与计数字的计数单位各不相同；包装层的 `queries` 来自原请求行数，`columns` 取自原生输出描述。若 `wanted` 高于实际能写入的列，输出列数可能由调用决定小于请求值；这不是包装层缺省能补回来的列。

这也使“同一概念跨层的形状”需要一起读。`CompiledExecutor` 有排空、释放入口，`CompiledArena` 有描述及释放，底层执行对象由包装层隐藏起来并用于帮助调用者管理寿命。`CompiledIndex` 的方法表既包含输出打包查询的 `search`，也包含一串其对内存所有权和结果类型的承诺；这些承诺不能被一句“包装类返回普通数组”覆盖。每轮 JS 只看到方法表里的数据类型，不代表表内所有句柄都是可任意复制、无需确认模式的通用资源。最上层的配置接口是对一个调用的选项组合，不和这些底层资源字段逐一同名，读例子时应按字段与调用目的对应。

## 怎么实现的

### 包装类把缺省写在自己的代码里

`DenseIndexOn` 和 `DenseIndexDeferredOn` 的对应方法展示了包装层的选择。例如阻塞接收器上的 `search(queries, wanted, arena, config = {})` 先调用 `denseSearch`，后者把 `config.expansionFactor`、`traversal`、`stats` 位置送到底层，由 `block` 以 completion 零取得返回对象；延迟接收器同方法把调用交给 `defer`，以 completion 一取出原生返回的 pending 包装。这里不需要为每种“缺省”再加一个原生重载。包层决定的是把哪一种语义放到固定位置上，包括请求如何积攒、谁来返回结果对象。一部分数值缺省由下层引擎按原配置推导，包层只是传零或尚未解释；不要把经过这里的固定数当作算法常数。

用户传入的普通对象并不意味着每条参数都有一一对应、同名的原生入口。例如插入会传递扩展因子和统计输出位置，其他内容由包装层安排。改变配置接口时，需找出 `denseInsert`、`denseSearch` 等具体调用。它们借助 `denseCall` 把“执行一次 native”与“把原始结果提升为包装对象”配在一起；没有把已经解析好的缺省重新塞回对象。各类型接收器的许多方法遵循这一结构，极大减少重复的原生缺省解析。

### 先归整键，再把矩阵描述原样过界

`normalizeKeys` 保留已有的 `BigUint64Array` 或满足完整键宽的 `Uint8Array`；对于数组或单个键，它整理成规定的二进制键串。`normalizeKey` 负责这一单键转换。一个显眼的分支是数组输入，它先分配 `keys.length * keyBytes` 的新字节数再填充，所以此处不是无条件借用原数组。单键的转换由函数自己返回结果，不等于用户可以假定所有 native 参数都零拷贝。`Uint16Array` 在 `scalarOf` 中不是可自动推断成某种数字标量的类型，应通过行描述指定或改用能表示该含义的数据；并不是任意数值类型化数组都可代换标量定义。

`crossing` 调用 `rowsOf`，再把数值枚举替换成原生标量表里的数字。对 `RowsView` 不重新分配 `data`，对普通一维的类型化数组则构造一个一行描述。`cmake` 所编附件的接口约定使用底层位置值，不直接认识 TypeScript 这个编译期类别。原生代码 `usearch_js_bytes_from_value` 取数值类型化数组的基指针及总字节，并非因它叫 Tensor 就去读取某个 NumPy 或 Arrow 类；`usearch_js_rows_from_value` 会再取行数、列数、跨度及标量，并把有效行的范围与输入字节长做核对。比如行距造成最后一行越过缓冲区，会报告形状不匹配，而不是依赖 JS 数字和属性本身向外兜底。

### 把原生调用做成开关很浅的两条路径

在 `denseSearch` 中，包装层先 `crossing(queries)`，记录它有多少查询行；返回 wrapper 时会把 `new Matches(outputs, rows[1])` 用作答案提升函数。密集插入也先做键与行数据的归一化，再向 native 入口传 expansion factor 和 stats。`denseCall` 把它们组成一个小组合：提交函数接一个 completion 值，答案转换函数把 raw native 结果变成 JS 结果。`block` 只用零提交并立即转换，`defer` 用一提交并可取得 `CompiledDeferred` 包装。同样一套位置参数和输出转换便可服务两种接收器，不另写一套搜索引擎或第二份结果解码协议。

C 端 `usearch_js_index_search` 按固定位置取参数：第十二个参数止于 stats；它从 arguments 中取查询五元组和 wanted、expansionFactor、traversal、stats、Arena，同时填搜索所需的 `usearch_dense_search_t`。原生结构里有 executor、completion、计数、行视图、arena、输出槽等，C ABI 虽然使用具名结构体，JS 调用者不是填这些名字；是 N-API 入口读懂并转换到字段。底层动作完成后，N-API 或者直接返回原生结果对象，或者返回 `CompiledDeferred`。这解释了参数缺省为什么由 TypeScript 一侧决定；也解释虽有 JavaScript 类的 `Deferred.then`，但跨边界最初交付的仍只是底层对象，需要上层构造策略。

### 行数据过界以后，从输出端开始安排对象

输入端的 `crossing` 能传原数组地址，原生接收端再检查尺寸并把它交给搜索结构。这里没有因为出现 TypeScript 方法而自动编出一条给 C 的“字段序列化”，它只提供明确行列。若数据是完整键串或已有 `RowsView`，有的路径可以原地传递；但整数键数组规整和其他声明类型适配仍然会分配新内存。调用者在看到这些数据被用于执行时，不应无条件改掉基数组。多个原生对象、同一个内存域的执行器、以及输入解释都是原生调用语义的一部分。

输出侧则从 `usearch_js_arena_view` 取得显式类型化数组。它先确认此 arena 可供主机读；用数据和字节数创建持有原数据的外部缓冲，空输出使用长度零的数组而不把空指针当可读内存；再把非枚举的 `arena` 属性挂在缓冲区上，让数组视图存在时可维系 Arena，最后建立所需 kind 的类型化数组并记下缓冲，便于 arena 的下一次使用或释放将其 detach。这证明输出数组是在 native 内存上建立的视图，不能仅凭它是 `Uint8Array` 就认为它是一段随手复制出的普通 JS 字节串。对象的回收安全不等同于一直有效：只要发生另一次驻留该 arena 的工作，旧视图可能失去读取资格；内层清理所承诺的可存活关系，不是防止逻辑上复用 arena。

### 返回的层级不同，适配也不同

对稠密搜索，底层最终提供已打包的键、分数、计数字与本轮列数；包装层用 count 行构造 `Matches`，并在 `Matches.get` 中按列数和对应 `counts[queryIndex]` 算偏移。它返回 `QueryMatches` 用 `subarray` 取单行的键和分数，注释明确不复制。`QueryMatches.count` 只是两个列视图的匹配数量关系，不是把填充列也强制清掉。原生搜索的 `scores` 名称在图的距离结果路径与包装层距离属性的命名不同，读者须看同一对象究竟提供哪个列。空命中的计数与固定列分配要分开，外层对某行查询的是有限跨度。

带产品输出的其他函数则不同：例如 `maxsim` 和 `multiply` 输出偏移、配对键与分数，`get` 返回行矩阵描述，再分别用 `DenseProducts`、`DenseVectors` 包装。`usearch_js_finish_multiply` 取已写入的对数，构造 `(count+1)` 的偏移数组和实际 pairs 的键、分数组；按查询名分段的稀疏行不能在抵达 JS 后当作稠密固定矩阵读。一个原生结果的字段会变成独立的类型化数组和数值属性，不意味着它们属于不同的独立索引。

### 句柄、执行器与游离视图不是一回事

原生索引有 `free`，包装类支持 `Disposable`，执行器与 arena 也各自表示各自资源。JavaScript 包装层在对外对象中隐藏或容纳原生句柄，但调用方式不是“垃圾回收了 JavaScript 包装就手动回收全部底层资源”的保证。一个结果上的缓冲区属性能托管其来源 Arena，同时不代表每一次搜索后都能忘记解锁、释放或明确处理 Index；`free` 的手动调用次序和原生对象是否仍被视图引用需要区分。对于重用 Arena 的语义，原生数组视图的旧数据可以被新结果取代，在持有它时再开另一轮并继续用旧列，不应把浏览器式防悬垂保证加给这层。正确用法是让读取在一个有充分肯定结果的使用周期内完成；需要跨调用保存则显式准备复制后的值。

原生调用本身还保留 C ABI 的阻塞与延迟方式，native 的 outcome 和引用和包装层的 `Deferred` 缓存、轮询不是同一份职责。包装层另外有 `FinalizationRegistry` 让被抛下而尚未 final 的 `CompiledDeferred` 不被提前回收，它不是在给任意输入区域继续续命，更不是自动取消。GC 登记和沿用句柄策略属于 N-API 适配层，而 C 引擎的完成及资源状态由原生产物和提交配置决定。阅读一次 JS 调用时，不应把这些原生句柄全当成无需关闭的纯数字。

### 加载与部署：找原生产物不代表找到引擎的同一比例

`library.ts` 的 `findBuildDirectory` 从代码加载位置向祖先找 `build` 或 `prebuilds`，并在根目录处报错。这个查找有意优先看文件系统是否拥有熟悉目录，并不根据当前 Node 版本、CPU 或现有索引对象证明产物一定兼容；给 `node-gyp-build` 的目录只是搜寻起点，真正选择哪个构建产物仍由它处理。`currentDirectory` 在可读 `__dirname` 时使用它，没有则寻找绑定文件根目录。打包工具可能让 `__dirname` 的运行时形态不是源码形式，因而有替代入口；它不是猜测电脑上任意目录有 usearch。开发者若移除原生加载，只保留 TypeScript 类型仍会运行失败，因为声明并不执行检查或替代实际模块。

文件的最后还保留了几条 runtime 永远走不到的 `require(__dirname + "/../../../prebuilds/…/node.napi.node")`。注释说它们是为了让 `ncc` 识别预构建文件并随 bundle 携带，而不是运行到尚未达到某个条件后打开 So/So 库。它们不是备用加载链：正常加载仍走 `compiled = build(findBuildDirectory(currentDirectory()))`。这些路径带有平台标签，`staged-prebuild` 等工具也处理包形态。实际读码时把静态追踪标记与实际执行分支分开，才不会误以为每次加载都会把所有平台的 `.node` 插进内存。

### 把边界读成完整操作

以一次 `search` 为例，先在 TypeScript 一侧变成五元行数据及原生参数，再从 N-API 取本机地址、解析键和 arena 并把 C 搜索动词填入，持有原生调用与结果引用。完成后由 `usearch_js_arena_view` 创建读视图，原始 `CompiledMatches` 交给上层转换器，几个列属性再适当地成为上层 Matches 或子数组。`finished` 的节点名字与谁制造当前数据不同；并非每个标量数组都经过 JavaScript 的数组分配，也不因为包层有很多可读 API 就能保证每份输入都复制一份。保持职责分开，才能正确理解性能和控制边界：写默认值在 TS 层，尺寸校验及原生动作在接口之下，数组视图依赖内存所有权，错误和资源动作要沿两层的实际入口安排。

## 一次操作里数据怎么变

先在建好的索引和指定执行器上准备查询。普通向量数组、显式 `RowsView` 或者一组要插入的键，在进入方法前已有 JS 所有者；包装层选择一层处理，可能整理成一个连续的二进制键数组或保留原数值数组，再以原生枚举对应数字和矩阵描述调用底层。此时数据还没变成图上的项，字段值只是准备发送。若打包器或安装出错，则可能在准备这些参数之前就于加载阶段失败；那个错误不能与一个合法索引提交被拒相混。

通过 N-API 之后，原生入口把指针、字节、行距与输出设置交给引擎，C ABI 填结构体并执行。同步接收器等它给出终态；deferred 接收器取得底层完成对象后再决定怎么轮询。搜索在预先给出的 Arena 中形成输出，JS 侧看到的是外部数组缓冲上的视图，键与分数按列的标量和有效计数来解释，移交到 `Matches` 包装之后单行可再通过 `subarray` 投影。这个阶段改变的是原内存中的结果与之后可用的列对象；它没有把查询抄入索引。

之后如果把同一 Arena 交给下一轮调用，原视图可被 detach；这还可能使一个原本被引用着的 JS 类型化数组失去可用读取能力，即使拥有它的对象仍没有被垃圾回收。若想把结果留成独立数据，需要在视图仍可读时制作某种 JS 自有副本，例如按需要的行切片复制到新数组；也可以只消费所读的有效列。与此同时，回调、统计或键的整合代表不同方向的数据移动：输出行由 Arena 承载，统计对象是写入原来可供引擎看到的小结构，键经对象类型化后可被底层读取或转换成原生键序列。不要把搜索路径与插入、扫描或读取点数据的路径共用一个“已零拷贝”结论。

## 关键取舍

让包装层决定缺省，使调用者较少接触底层参数顺序；原生表仍需要严格的参数位置，两边接口增长时需要协调，但也把保持兼容的重点放在可复查的签名与测试面。TypeScript 的类型可让开发者知道有 `RowsView`、`DenseVectors` 这些用途，而实际跨过边界时还得转成明确的数字标量、列值和 native 结果表。输出用类型化视图避免一份普通 JS 结果对象方阵，却给使用者带来 Arena 复用、释放和读整行有效数量的要求。预构建产物省掉用户本机编译，但模块的架构、Node 支持与打包位置仍决定查找能不能成功；构造从未承诺跨任意 JS 主机直接运行。两组取舍各有成本，但没有必要把它们描述成一种包揽全部语言和部署环境的封装。

## 边界与常见误解

- **「原生附加模块是另一套优化的 JS 搜索，而不是 N-API 与 C 接口的业务转述。」** 原生 `.c` 模块把 Node 的 N-API 类型转成 C 字段与结果视图，再调用共享 C 接口；缺省、便利方法和主要结果包装在 TypeScript 层。
- **「已安装包，所以提供原生能力的 `.node` 肯定能被全部运行时找到。」** `build` 或 `prebuilds` 要出现在查找链上，目录之外的部署也要调整定位或打包。加载不到运行时不能靠 TypeScript 声明挽补救。
- **「包装层已经有类型化数组，所以跨三层都能零拷贝且可永久保留。」** `normalizeKeys` 会为若干键表示分配；返回的列是挂到 arena 的视图，下一轮写入可令其失效；尤其是 `subarray` 是同一底层内存。要留存需制作自己的独立数组。
- **「一个普通键值数组就会让 C 直接读它的内部布局。」** 包装层可能按单键或数组分配新的键缓冲，原生则支持连续二进制数组以及按项生成原生键的 `BigUint64Array`；把键整理成何种表示与是否产生新数据，要看实际路径。
- **「`Uint8Array` 等普通数组之间都能互换，矩阵有任意标量语义。」** 原生只接受其定义的数值类型化数组；压缩标量的行宽与普通数组元素未必一致，显式 `RowsView` 的标量信息决定解析，不能凭数组形状省略。
- **「`RowsView` 有字段，所以所有引擎都会直接填好一份相同的通用对象。」** 矩阵形状、查询数量、原生键缓冲和统计数据都是输入或结果中的具体位置，原生层不会靠猜测每一份输入来恢复其含义。

## 源码落点

| 源码路径 | 符号或位置 | 对应职责 |
|---|---|---|
| `javascript/library.ts` | `findBuildDirectory`、`currentDirectory`、`compiled` | 定位并加载原生模块，在导出包装层前取得它 |
| `javascript/CMakeLists.txt` | `usearch_node` | 将 N-API 的 C 实现与共享静态库合为一个 `.node` |
| `javascript/dense_index.ts` | `denseSearch`、`denseInsert`、`block`、`defer` | 把公开配置变为固定位置的原生参数与结果提升步骤 |
| `javascript/types.ts` | `RowsView`、`crossing`、`normalizeKeys`、`Matches`、`Deferred` | 形状、标量与结果的 JS 适配 |
| `javascript/types.c` | `usearch_js_rows_from_value`、`usearch_js_arena_view`、`usearch_js_tape_from_value` | 原生输入范围核对与输出视图发布 |
| `javascript/dense_index.c` | `usearch_js_index_search`、`usearch_js_finish_multiply` | C 调用装配与 native 结果对象的具体制造 |

## 参考

- 本仓 [`library.ts` 的原生边界说明](https://github.com/unum-cloud/usearch/blob/main/javascript/library.ts)、[`types.ts` 的公开包装](https://github.com/unum-cloud/usearch/blob/main/javascript/types.ts) 与 [Node 附加模块的构建文件](javascript/CMakeLists.txt)。
- [USearch 项目](https://github.com/unum-cloud/usearch) 的 JavaScript 源码及其打包配置。
- [Node.js N-API 文档](https://nodejs.org/api/n-api.html)：用于核对原生模块、外部缓冲和类型化数组接口的概念；这里列的兼容性边界限于本仓实际编译设置。

## 与主核 / AI 的关系

在 Node 的原型、批处理或本地服务里，调用者只要知道哪些输入适合用向量数组表示、哪些只是可复用的视图，就能使用已经存在的引擎，而无需重造图搜索。类型化数组让输出无需逐条复制成字典，但要配合查询计数、输出 Arena 的生命期和明确释放管理。模型应用可以把生成后的嵌入通过明确标量送入索引，把结果按有效行传给下一步；两者交界的表现取决于矩阵是否被复制，而不在于 JavaScript 语法是否熟悉。理解缺省和二进制定位的两重边界，使接入问题更容易区分应用形状错误、部署产物缺失与原生资源生命周期。

<figure class="wiki-viz" data-viz="usearch-f72-napi-layers" data-kind="arch-layers" data-title="TypeScript 包装、N-API 附加模块与 C ABI 的分层"></figure>
<figure class="wiki-viz" data-viz="usearch-f72-row-sequence" data-kind="sequence-diagram" data-title="一行行数据经过包装、原生视图与共享图引擎"></figure>
<figure class="wiki-viz" data-viz="usearch-f72-loader-flow" data-kind="flow-chart" data-title="原生附加模块的目录定位与加载失败分支"></figure>
