---
project: bleve
feature: build-tag-hooks-and-json-seam
title: "用构建标签把同名函数编成两份实现：一个写入默认存储、一个是空函数；以及那个可被替换的 JSON 编解码接缝"
page_type: feature
schema_version: 2
refs:
  - path: config_disk.go
    symbols: [initDisk]
  - path: config_app.go
    symbols: [initDisk]
  - path: mapping_vector.go
    symbols: [NewVectorFieldMapping, NewVectorBase64FieldMapping]
  - path: util/json.go
    symbols: [MarshalJSON, UnmarshalJSON]
  - path: index/upsidedown/store/boltdb/stats.go
    symbols: [stats, MarshalJSON]
  - path: fusion/fusion.go
    symbols: [FusionResult, Hits, Total, MaxScore]
---

# 用构建标签把同名函数编成两份实现：一个写入默认存储、一个是空函数；以及那个可被替换的 JSON 编解码接缝

## 先讲个场景

同一个库要在两种环境下编译：普通环境里磁盘索引可用，应用引擎环境里**磁盘索引不被支持**。要在不改动调用方的前提下表达这条差异，有三条路：

1. 调用方写运行期判断（比如检查某个全局标志）；
2. 用构建标签把两套实现编进不同的构建，让**同一处调用点**在两种构建里调到不同的实体；
3. 干脆不支持那个环境。

这份代码选的是第二条。`config_disk.go` 与 `config_app.go` 各定义一个**同名同签名的 `initDisk()`**，由文件顶部的构建标签决定哪一个进编译。于是调用方只有一行 `initDisk()`，**不带任何条件编译**。


第四件事是**可替换的编解码**。库内部有若干处要把结构转成 JSON（比如把存储统计暴露出去）。若每处都直接调标准库，日后想换一个更快的编码器就要改遍全仓；若做成一处可替换的绑定，替换只需在启动时改一个变量。
## 一句话职责

`config_disk.go`（标签 `!appengine && !appenginevm`）的 `initDisk()` 把 `Config.DefaultKVStore` 设成本地存储的名字；`config_app.go`（标签 `appengine || appenginevm`）的 `initDisk()` **是空函数**，注释说明「该环境不支持磁盘索引，所以这里不做额外配置」。两文件二选一编译，于是 `initDisk` 恒存在。

## 机制是什么

### 空实现也是一种实现

`config_app.go` 的全部内容（除许可头）是：

```
func initDisk() {
}
```

**它没有任何语句，但它不是遗漏。** 注释写得很清楚：「in the appengine environment we cannot support disk based indexes so we do no extra configuration in this method」。

这条做法的关键在于**「不做」被写成一个有名字的空函数**，而不是「不写这个文件」。若在受限环境里根本不定义 `initDisk`，调用点就会编译失败——除非调用方自己加条件编译，而那就等于把环境差异扩散到了每一处使用。

**空函数让「两种环境都提供同一个名字」成为事实**，于是差异被限制在这两个文件之间。

<figure class="wiki-viz" data-viz="bleve-f20-build-tag-two-files" data-kind="flow-chart" data-title="同一个函数名，两种实现"></figure>

### `init()` 时机的装配与调用点的无知

`initDisk()` 被设计成**只在进程初始化阶段调用**（这一点由函数名与包级 `Config` 的装配位置说明）。于是：

- 后续任何代码读 `Config.DefaultKVStore` 时，**默认值已经就位**；
- 没有代码需要知道「这是哪种环境」——普通环境里它是个具体名字，受限环境里它保持零值（空串），由下游自行处理。

**「在最早时机写入一次，之后所有读者都不必判断」**是这条设计的实际收益。对比「每次打开索引时检查环境」：那样每次都要判、且判断散落在多处。

### 同一手法在别处的两种变体

`mapping_vector.go` 顶部是 `//go:build vectors`——**它没有对应的「空实现」版本**。也就是说，在没开 `vectors` 标签的构建里，`NewVectorFieldMapping` 与 `NewVectorBase64FieldMapping` **根本不存在**。

这说明构建标签有两种用途：

| 用途 | 形态 | 后果 |
|---|---|---|
| 提供同名的另一实现 | 两个文件都定义同一个函数 | 符号恒存在，行为随环境变 |
| 提供可选能力 | 只在某标签下定义 | 符号有无取决于标签 |

**第一种用于「差异必须被吸收」，第二种用于「能力是可选的」。** 前者调用方无感，后者调用方必须自己也带上标签才能编译——这正是两条路的分界。


把这四条放在一起看，这一页的共同主题是**「用最小面积的改动表达差异」**：环境差异用两个同名文件吸收、可选能力用一个标签裁掉、编解码差异用一个变量接住。三处改动面积都不超过二十五行，而它们的影响面覆盖了整条链路。

还有一条值得记的细节：`config_app.go` 的空函数连注释都是「解释为什么什么都不做」。**这类注释不是冗余**——若没有它，读代码的人会怀疑是这个函数漏写了内容。空实现需要一句解释，是「不留悬念」的最低成本。
## 数据结构长什么样

### `util.MarshalJSON` 是一个可替换的接缝

```
// Should only be overwritten during process init()'ialization.
var (
	MarshalJSON   = json.Marshal
	UnmarshalJSON = json.Unmarshal
)
```

这两个**包级变量**初值是标准库函数，注释规定「只应在进程初始化时覆盖」。于是任何订阅者都能在启动时把 JSON 编解码换掉，而**所有使用点写的是 `util.MarshalJSON` 而不是 `json.Marshal`**。

这是一个**接缝**（seam）：它把「用哪个 JSON 实现」变成一处可替换的绑定。`index/upsidedown/store/boltdb/stats.go` 的 `stats.MarshalJSON` 就只调 `util.MarshalJSON(s.s.db.Stats())`——**它自己不 import 标准库的 json 包**，于是替换在启动时发生一次就覆盖了全部路径。

注释里「should only be overwritten during init()'ialization」这条限制很重要：**它规定了替换的时间窗**。若某处在运行期改这两个变量，不同 goroutine 可能看到不同的实现——**包级变量没有同步保护**，这条注释是唯一的一致性约束。

<figure class="wiki-viz" data-viz="bleve-f20-json-seam" data-kind="matrix-grid" data-title="接缝的三层：初值、替换点、使用者"></figure>

### `fusion.FusionResult` 只是一个容器

```
type FusionResult struct {
	Hits     search.DocumentMatchCollection
	Total    uint64
	MaxScore float64
}
```

三个字段对应三种结果面：**命中列表**、**总数**、**最高分**。没有方法、没有构造函数。**它是一个「把三样一起交出去」的形状**，因为在融合检索里调用方总是同时需要这三样。

`Total` 是 `uint64` 而 `MaxScore` 是 `float64`——两个类型的选择反映了它们的来源：总数来自计数，最高分来自打分。


### 三个文件各只承担一件事

`config_disk.go` 与 `config_app.go` 各二十二行、`mapping_vector.go` 二十三行、`util/json.go` 二十二行。**四个文件都不写业务逻辑**，写的是「装配」——把一个默认值填进全局配置、把两个构造函数转发给下层、把两个编解码函数暴露成变量。

这类文件的共同特征是**没有控制流**：没有判断、没有循环、没有错误处理。它们的价值在「位置」而不在「内容」——放在哪个构建标签下、叫什么名字、被谁调用，才是它们携带的信息。

对比一个把所有装配逻辑塞进单个 `init()` 的写法：那样读代码的人无法从文件名看出「这一行是为哪种环境准备的」。**拆成两个文件，让构建标签成为文件名的一部分语义。**

`fusion.FusionResult` 放在同一页对照是因为它展示了第三种「极简」形态：**既没有控制流，也没有可替换的接缝**，只是三个字段并排放着。它的价值在于**命名**——`Hits`、`Total`、`MaxScore` 三个词定义了融合检索的结果面，读代码的人不必去别处推断这三个数之间的关系。

`stats` 结构只有一个字段 `s *Store`，它的 `MarshalJSON` 方法是**唯一成员**。这条极简形态说明了它的用途：它是「给某个存储的统计套一层可被 JSON 编码器识别的外壳」，本身不持有任何数据。
## 怎么实现的

### 两个文件的标签是互补的

`config_disk.go` 的标签是 `//go:build !appengine && !appenginevm`，`config_app.go` 是 `//go:build appengine || appenginevm`。**两个条件互为补集**，于是「恰好一个文件进编译」成为可验证的事实，而不是靠人工小心。

这条互补性也意味着**新增第三种环境时必须同时改这两处**——否则会出现「两个都不进编译」（`initDisk` 缺失、调用点编译失败）或「两个都进编译」（重复定义、编译失败）。**两种错误都在编译期暴露，不会漏到运行期。**

文件顶部的两行 `//go:build ...` 与 `// +build ...` 是同一标签的新旧两种写法——旧写法是为兼容较早的工具链。**两行必须同时改**，这是 Go 生态里一条常见的遗留约束。

### `stats.MarshalJSON` 为什么走接缝而不直调

`stats` 类型只做一件事：把一个存储的统计结构转成 JSON。它调 `util.MarshalJSON` 而不是 `json.Marshal`，于是**若进程启动时把接缝换成了另一个实现（比如更快的编码器），这个统计的输出路径自动跟着换**。

对比一个直调标准库的实现：那样每个使用点都独立绑定，替换需要改遍所有文件。**接缝的价值在「一处替换、处处生效」**，代价是所有使用点都要经过一个函数变量的间接调用——**这对不可内联的包级变量是实打实的开销**。

## 一次操作里数据怎么变

设普通环境构建、进程启动。`initDisk()` 执行一次，`Config.DefaultKVStore` 从空串变成一个具体的存储名。之后任何地方打开索引，读到的默认值已就位。

同一个进程若换成受限环境构建：`initDisk()` 什么都不做，`Config.DefaultKVStore` 保持空串。**调用点完全一样**——它调了同一个 `initDisk()`，只是编进去的实现不同。

再看 `vectors` 标签：某构建没开这个标签，于是 `NewVectorFieldMapping` 不存在。若某处代码无条件调它，**编译失败**。这与前一个例子的行为**正好相反**：一个是「符号恒存在、行为可变」，一个是「符号是否存在本身可变」。

最后看 JSON 接缝的一次替换：进程启动时把 `util.MarshalJSON` 换成一个自定义编码器。之后所有用它的地方（包括 `stats.MarshalJSON`）都走新实现。**若在运行期某处又改回去**，正在并发的另一个 goroutine 可能读到旧值——**包级变量没有同步，注释里那条「只在初始化时覆盖」是唯一防护**。


第六个场景是「两个标签同时被满足」：若某构建同时定义了 `appengine` 与其它让两个条件都成立的值，两个文件都会进编译，于是 `initDisk` 重复定义、**编译失败**。

这条失败是好事：它把「标签写错」变成立即可见的问题而不是隐蔽的行为异常。同一道理，若两个条件都不成立，`initDisk` 缺失也会在调用点编译失败。**互补性是这套写法能被安全维护的唯一前提。**

第七个场景是「接缝被替换后统计输出变了」：同一个 `stats` 结构经两次编码可能得到不同字节序、不同空白、不同浮点格式——**因为接缝换掉了编码器**。

这条变化是可接受的：JSON 的语义相等不依赖字节相等。但若下游有「按字节比较」的测试或缓存，就会看到差异。**接缝的收益与这条副作用是同源的**：换实现能立刻全局生效，也就意味着全局的行为一起变了。
## 关键取舍

- **同名函数 + 构建标签，而不是调用点条件编译。** 差异收在两个文件里；代价是新增环境时要同时改两处。
- **受限环境写成空函数而非不定义。** 调用点无感；代价是「不做」这件事需要注释才能传达。
- **可选能力（`vectors`）不提供空实现。** 符号有无本身携带信息；代价是调用方必须自己也带标签。
- **JSON 编解码做成包级变量接缝。** 一处替换、处处生效；代价是间接调用开销与无同步的一致性约束。
- **`FusionResult` 无方法。** 纯容器；代价是调用方要自己理解三个字段的关系。

## 边界与常见误解

- **受限环境的 `initDisk` 不是遗漏，是刻意的空实现。** 它保证调用点两种环境都能编译。
- **两个文件的构建标签必须互为补集。** 否则要么符号缺失、要么重复定义。
- **`//go:build` 与 `// +build` 两行要同时改。** 它们表达同一个标签。
- **`vectors` 标签下不存在空实现版本。** 没开标签时那个函数根本没有。
- **`util.MarshalJSON` 没有同步保护。** 只应在初始化阶段覆盖。
- **`stats.MarshalJSON` 不 import 标准库 json 包。** 它只经过接缝。

- **两个标签同时成立会导致重复定义。** 编译失败是保护而不是麻烦。
- **装配文件没有控制流。** 它们携带的是「位置」信息，不是逻辑。
- **换接缝会改变所有 JSON 输出的字节形态。** 语义相等不保证字节相等。
- **`vectors` 标签控制的是符号存在与否，不是行为。** 与 `initDisk` 那对正好相反。
- **`stats` 只持一个存储指针，方法只有一个。** 它是给统计套的可编码外壳。
- **空函数需要一句注释解释「为什么不做」。** 否则读者会怀疑是漏写。
- **接缝的替换时间窗由注释规定。** 运行期替换没有同步，只能靠约定。
## 源码落点

- [普通环境的唯一一行](/D:/opensource-repos/search/bleve/config_disk.go#L14-L22)：`//go:build !appengine && !appenginevm` 与 `Config.DefaultKVStore` 的赋值。
- [受限环境的空函数](/D:/opensource-repos/search/bleve/config_app.go#L14-L20)：`//go:build appengine || appenginevm`、空体与那句「cannot support disk based indexes」。
- [可选向量映射的构建标签](/D:/opensource-repos/search/bleve/mapping_vector.go#L14-L23)：`//go:build vectors` 与两个只在该标签下存在的构造函数。
- [可替换的 JSON 接缝](/D:/opensource-repos/search/bleve/util/json.go#L17-L22)：`MarshalJSON` / `UnmarshalJSON` 两个包级变量与「should only be overwritten during init()'ialization」。
- [接缝的唯一使用者示例](/D:/opensource-repos/search/bleve/index/upsidedown/store/boltdb/stats.go#L16-L24)：`stats` 结构、`s.s.db.Stats()` 与经接缝的 `util.MarshalJSON`。
- [三字段的结果容器](/D:/opensource-repos/search/bleve/fusion/fusion.go#L14-L23)：`FusionResult` 的 `Hits`、`Total`、`MaxScore` 与各自的类型。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`config_disk.go`、`config_app.go`、`mapping_vector.go`、`util/json.go`、`index/upsidedown/store/boltdb/stats.go`、`fusion/fusion.go`，本页所有符号的出处。
- [Go 构建约束文档](https://pkg.go.dev/cmd/go#hdr-Build_constraints)：本页只用它确认「`//go:build` 与 `// +build` 是同一约束的两种写法、约束不满足的文件不参与编译」这两条规则。

## 与主核 / AI 的关系

这是「把环境差异与可替换的实现收进极少数文件」的一组做法：同名空函数吸收环境差异、构建标签决定符号存在与否、包级变量做替换接缝。需要记住的三条边界是——空实现不是遗漏而是设计、两处互补标签必须同时维护、以及包级变量接缝没有同步保护。把第三条当成「随便改也行」，会在并发路径上得到「一部分请求用旧编码器、一部分用新的」这种极难复现的差异。
