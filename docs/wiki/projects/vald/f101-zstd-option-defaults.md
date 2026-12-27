---
project: vald
feature: zstd-option-defaults
title: "Vald 的 internal/compress/zstd_option.go（45 行）：type ZstdOption func(c *zstdCompressor) error；var defaultZstdOpts = []ZstdOption{ WithZstdGob(), WithZstdCompressionLevel(3) }；WithZstdGob(opts ...GobOption) 里 NewGob 出错即返、否则 c.gobc = gobc；WithZstdCompressionLevel(level int) 把 zstd.WithEncoderLevel(level) 追加到 c.eoptions"
page_type: feature
schema_version: 2
refs:
  - path: internal/compress/zstd_option.go
    symbols: [compress, compress, zstd, ZstdOption, zstdCompressor, error, defaultZstdOpts, WithZstdGob, WithZstdCompressionLevel, GobOption, NewGob, gobc, eoptions, append, WithEncoderLevel, int, return, nil]
---

# Vald 的 internal/compress/zstd_option.go（45 行）：type ZstdOption func(c *zstdCompressor) error；var defaultZstdOpts = []ZstdOption{ WithZstdGob(), WithZstdCompressionLevel(3) }；WithZstdGob(opts ...GobOption) 里 NewGob 出错即返、否则 c.gobc = gobc；WithZstdCompressionLevel(level int) 把 zstd.WithEncoderLevel(level) 追加到 c.eoptions

## 先讲个场景

**再说清一点**：这个文件是 `zstd` 压缩器的选项集合。

**它不定义压缩器本身**。

**它只定义「怎么改压缩器」的函数**。

**默认值告诉我们开箱即用什么**。

**于是本页的后半部分主要讲的就是这两个工厂函数怎么用**。


Vald 的 `zstdCompressor` 要支持「可选配置」。 **上层要能选 gob 层参数、能指定编码级别**。 **于是**有一个函数式选项类型 `ZstdOption` 与两个构造器：`WithZstdGob`、`WithZstdCompressionLevel`。 **默认值是一个切片：`defaultZstdOpts`**。 **本页读这 45 行**。


**Vald 的 zstd 压缩器要支持可选配置**。

**要能选 gob 层参数、要能指定编码级别**。

**于是有一个函数式选项类型 `ZstdOption`**。

**还有两个构造器：`WithZstdGob`、`WithZstdCompressionLevel`**。

**默认切片 `defaultZstdOpts` 装两个**。

**本页读这 45 行**。


**它在 `internal/compress` 包下**。


**它与 `zstd.go` 同目录**。


**它没有 `sync` 或锁**。


**它没有 `var` 以外的副作用**。


**本页的 `f101` 是本轮新分配的页号**。


**本页所述只来自这一个文件**。


**它没有 `NewZstd` 函数**。


**它没有 `init` 函数**。


**它与 `lz4_option.go` 结构对称**。


**它没有导出的默认值变量**。

## 一句话职责

- **类型**：`type ZstdOption func(c *zstdCompressor) error`
- **默认切片**：`defaultZstdOpts = []ZstdOption{ WithZstdGob(), WithZstdCompressionLevel(3) }`
- **`WithZstdGob(opts ...GobOption) ZstdOption`**：内部 `NewGob(opts...)`，出错返回 err、否则 `c.gobc = gobc`、返回 `nil`
- **`WithZstdCompressionLevel(level int) ZstdOption`**：内部 `c.eoptions = append(c.eoptions, zstd.WithEncoderLevel(level))`、返回 `nil`
- **导入只有** `github.com/vdaas/vald/internal/compress/zstd`

## 机制是什么

### 类型与默认值

```
type ZstdOption func(c *zstdCompressor) error

var defaultZstdOpts = []ZstdOption{
	WithZstdGob(),
	WithZstdCompressionLevel(3),
}
```

**`ZstdOption` 是一个函数类型**，收 `*zstdCompressor`、返回 `error`——**于是**「选项就是改一个压缩器的函数」。 **默认切片有两个元素**：不带参数的 `WithZstdGob()` 与带级别 `3` 的 `WithZstdCompressionLevel(3)`。 **于是**「默认就装这两个」。

### `WithZstdGob`

```
func WithZstdGob(opts ...GobOption) ZstdOption {
	return func(c *zstdCompressor) error {
		gobc, err := NewGob(opts...)
		if err != nil { return err }
		c.gobc = gobc
		return nil
	}
}
```

**收可变个 `GobOption`**——**于是**「下属 gob 层也可配」。 **体内先 `NewGob(opts...)`**：出错就 `return err`；没出错才 `c.gobc = gobc`。 **于是**「赋值只在成功时发生」。

### `WithZstdCompressionLevel`

```
func WithZstdCompressionLevel(level int) ZstdOption {
	return func(c *zstdCompressor) error {
		c.eoptions = append(c.eoptions, zstd.WithEncoderLevel(level))
		return nil
	}
}
```

**`c.eoptions` 用 `append`**——**于是**「每调一次追加一个」。 **`zstd.WithEncoderLevel(level)` 是 Vald 的 `internal/compress/zstd` 子包里的包装**（上一页 `f100` 讲的就是它）。 **于是**「把 int 转成库的 option」。

<figure class="wiki-viz" data-viz="vald-f101-zstd-option-defaults" data-kind="flow-chart" data-title="Vald 的 zstd_option.go：两个选项函数 + 默认值 gob 与级别 3"></figure>

## 数据结构长什么样

**看「本节的第三张表里两行的顺序」**：先 `c.gobc`，后 `c.eoptions`。

**看「与源码里工厂的顺序一致」**。

**看「于是这两张表的行也按声明顺序排」**。

**看「三张表都以源码顺序为准」**。


### 三个顶层声明

| 声明 | 种类 | 形状 |
|---|---|---|
| `ZstdOption` | 类型 | `func(c *zstdCompressor) error` |
| `defaultZstdOpts` | 变量 | `[]ZstdOption{ WithZstdGob(), WithZstdCompressionLevel(3) }` |
| `WithZstdGob` / `WithZstdCompressionLevel` | 函数 | 各返回一个 `ZstdOption` |

**于是**「类型、默认值、两个工厂」。

### 两个工厂的签名

| 函数 | 参数 | 返回 |
|---|---|---|
| `WithZstdGob` | `opts ...GobOption` | `ZstdOption` |
| `WithZstdCompressionLevel` | `level int` | `ZstdOption` |

**于是**「一个收可变选项、一个收整数」。

### 它们碰的字段

| 字段 | 谁改 | 怎么改 |
|---|---|---|
| `c.gobc` | `WithZstdGob` 返回的函数 | 直接赋值（成功时） |
| `c.eoptions` | `WithZstdCompressionLevel` 返回的函数 | `append` |

**于是**「各改各的字段」。


**本节三张表**：顶层声明、两个工厂的签名、碰的字段。

**第一张表三行**：类型、变量、函数。

**第二张表两行**。

**第三张表两行**。


**看「第一张表 `声明` 行」**：`ZstdOption` 是一个类型。

**看「第二行 `defaultZstdOpts`」**：一个变量。

**看「第三行 `WithZstdGob` / `WithZstdCompressionLevel`」**：两个函数。

**看「第二张表第一行 `WithZstdGob`」**：参数 `opts ...GobOption`、返回 `ZstdOption`。

**看「第二行 `WithZstdCompressionLevel`」**：参数 `level int`。


**看「第三张表里 `c.gobc` 那行」**：只有 `WithZstdGob` 返回的闭包碰它。

**看「`c.eoptions` 那行」**：只有 `WithZstdCompressionLevel` 返回的闭包碰它。

**看「两个闭包各管一个字段」**。

**看「所以互不干扰」**。


**看「类型 `ZstdOption` 的签名」**：`func(c *zstdCompressor) error`。

**看「参数 `c *zstdCompressor`」**：指针。

**看「返回 `error`」**：可以是 `nil`。

**看「闭包体里的 `return nil`」**：表示成功。

**看「`return err`」**：表示失败。


**看「默认切片 `[]ZstdOption{` 后面两个元素」**：第一 `WithZstdGob()`、第二 `WithZstdCompressionLevel(3)`。

**看「第一个不带参数」**：走默认。

**看「第二个传 `3`」**：级别 3。

**看「两个元素类型都是 `ZstdOption`」**。


**看「导入那一行」**：`import "github.com/vdaas/vald/internal/compress/zstd"`。

**看「它用于 `zstd.WithEncoderLevel`」**。

**看「`GobOption` 与 `NewGob` 不导入」**：它们同包。

**看「于是 `compress` 包里的名字直接用」**。

**看「`zstd.` 前缀留给子包」**。


**看「第一张表里 `函数` 那行的 `形状` 列」**：写的是「各返回一个 `ZstdOption`」。

**看「类型那行」**：写的是 `func(c *zstdCompressor) error`。

**看「变量那行」**：写的默认切片。

**看「三行各对应一个顶层声明」**。


**看「第二张表里参数列的 `opts ...GobOption`」**：Go 的可变参数。

**看「`level int`」**：普通参数。

**看「一个是可变、一个是单个」**。

**看「返回列都是 `ZstdOption`」**。


**看「字段表里 `c.gobc` 与 `c.eoptions` 的类型」**：本页只从赋值看出前者是指针或接口、后者是切片。

**看「不推断 `zstdCompressor` 的定义」**。

**看「第三张表两行分别是谁改、怎么改」**。

**看「`gobc` 那行写『直接赋值』」**。

**看「`eoptions` 那行写 `append`」**。


**看「本节的导入一行」**：只导入子包 `zstd`。

**看「它只给级别选项用」**：`zstd.WithEncoderLevel(level)`。

**看「Gob 这边不需要导入」**：`GobOption`、`NewGob` 同包。

**看「于是这个文件里导入只有一行」**。

## 怎么实现的

### 为什么用函数式选项

`type ZstdOption func(c *zstdCompressor) error`——**于是**「不写构造器重载，传若干选项进去」。 **于是**「每个选项拿到 `c` 自己改字段」。 **本页只说形状、不展开 `NewZstd`**。

### 为什么默认很轻

`WithZstdGob()` 不带参数——**于是**「`NewGob` 用它的默认值」。 **于是**「`defaultZstdOpts` 只装两个」。 **本页不推断合并时谁先谁后**。

### 为什么 `WithZstdGob` 先返回错误

`gobc, err := NewGob(opts...)` 后紧跟 `if err != nil { return err }`——**于是**「出错不写 `c.gobc`」。 **于是**「返回 err」。 **于是**「只有成功才赋值并返回 nil」。

### 为什么用 `append` 而不是赋值

`c.eoptions = append(c.eoptions, zstd.WithEncoderLevel(level))`——**于是**「可多次追加」。 **于是**「不是覆盖」。 **本页不展开 `eoptions` 的消费方**。

### 本页不展开的

**`NewZstd` 怎么用 `defaultZstdOpts`**、**`eoptions` 在哪儿被读**、**`gobc` 的接口形态**、**`NewGob` 的实现**——**本页没读**。


**函数体顺序**：类型、默认、Gob 选项、级别选项。

**`WithZstdGob` 在前，`WithZstdCompressionLevel` 在后**。


**看「`WithZstdGob` 的闭包体四行」**：NewGob、if、赋值、return nil。

**看「`WithZstdCompressionLevel` 的闭包体两行」**：append、return nil。


**看「`if err != nil {` 与 `return err` 各占一行」**：Go 常规写法。

**看「`c.gobc = gobc` 在前 `return nil` 在后」**。


**看「`return func(c *zstdCompressor) error {` 是工厂返回闭包的那一行」**。

**看「每个工厂都这样开头」**。


**看「`c.eoptions = append(` 一整行」**：左侧是字段、右侧是 append。

**看「内层 `zstd.WithEncoderLevel(level)`」**：调的是子包。


**看「默认切片里 `WithZstdGob()` 这行没有参数」**：圆括号里空。

**看「第二行 `WithZstdCompressionLevel(3)` 有参数」**：`3`。


**看「`// ZstdOption represents the functional option for zstdCompressor.` 这一行注释」**：说明用途。

**看「两个工厂各有一行注释」**。


**看「`WithZstdGob` 的注释一行」**：`WithZstdGob represents the option to set the GobOption to initialize Gob.`。

**看「`WithZstdCompressionLevel` 的注释一行」**：`WithZstdCompressionLevel represents the option to set the compress level for zstd.`。


**看「`ZstdOption` 注释行 `// ZstdOption represents the functional option for zstdCompressor.`」**：一句。

**看「它写在 `type` 上一行」**。


**看「`defaultZstdOpts` 的初始化在类型之后」**：顺序是类型、默认、两个工厂。

**看「文件名是 `zstd_option.go`」**：选项单列一文件。

## 一次操作里数据怎么变

**不传选项时**：默认切片里两个选项——一个建默认 gob、一个把级别 3 的编码选项追加进 `c.eoptions`。

**传 `WithZstdGob(WithGobCompressionLevel(5))`**：`NewGob` 出错则返回 err、不赋值。

**传 `WithZstdCompressionLevel(9)`**：`c.eoptions` 追加一个级别 9 的选项。

**再传一次 `WithZstdCompressionLevel(1)`**：`append` 再追加一个——**于是**「`eoptions` 变长」。 **本页不推断哪个生效**。

**调选项函数本身**：返回一个 `ZstdOption`，不立刻执行——**于是**「选项函数要等被调用才跑」。


**五步**：不传选项、传 gob 选项、传级别、传两次级别、调选项函数。

**`WithZstdGob` 出错不写 `c.gobc`**。

**`eoptions` 用 `append` 变长**。


**看「`c.eoptions` 每次 append 一个」**：多个级别选项会累积。

**看「`c.gobc` 是直接赋值」**：后来的覆盖先前的。

**看「两步对比」**：一个累积、一个覆盖。

**看「本节例子里 `WithZstdGob(WithGobCompressionLevel(5))`」**：`WithGobCompressionLevel` 这个名本页没读源码、只是演示。


**看「调用 `WithZstdGob()` 本身」**：只返回一个 `ZstdOption`、没跑闭包。

**看「真正改 `c` 要等它被调用」**。

**看「于是选项函数是延迟的」**。

**看「本节默认切片里的两个也都如此」**。


**看「若 `NewGob` 返回错误」**：闭包返回错误、不写 `gobc`。

**看「若成功」**：写 `gobc`、返回 `nil`。

**看「级别选项永远 `nil`」**：它不返回错误。

**看「于是只有 Gob 选项会出错」**。


**看「`append` 的返回值再赋回 `c.eoptions`」**：是 Go 的惯用写法。

**看「不这样写可能丢引用」**——**推断**。

**看「本页只看代码里的写法」**。


**看「本节五个场景里的两个『传』」**：一个是 Gob 选项、一个是级别。

**看「一个可能失败、一个不会」**。

**看「还有一个『调两次级别』」**：看累积。

**看「一个『不传』」**：看默认。


**看「本节五个场景的顺序」**：不传、传 Gob、传级别、传两次、调选项函数。

**看「前四个是在说选项怎么进」**。

**看「最后一个在说工厂本身」**。

**看「顺序是由浅入深」**。


**看「本节开头那句『五步』**：说清了五步都在列举场景。

**看「前两步与 Gob 有关」**。

**看「中间两步与级别有关」**。

**看「最后一步与工厂有关」**。


**看「本节最后那句『选项函数要等被调用才跑』」**：因为工厂体里 `return func(…)`。

**看「于是本节所有『传』都指把闭包交给构造器」**——**推断**。

**看「本页只说工厂返回闭包」**。


**看「本节五个场景里两个『传』的区别」**：Gob 可能出 `err`、级别不会。

**看「于是传 Gob 时要检查错误」**。

**看「传级别直接返回 nil」**。

## 关键取舍

- **用函数式选项。** 传若干可选配置；代价是「要读闭包」。
- **默认切片只两个元素。** 简单；代价是「级别固定为 3」。
- **`WithZstdGob` 出错立即返回。** 不写半成品；代价是「多一次判断」。
- **`eoptions` 用 `append`。** 可多次追加；代价是「可能多个」。
- **`WithZstdCompressionLevel` 不返回错误。** 直接追加；代价是「级别校验交给库」。
- **导入只有子包 `zstd`。** 依赖少；代价是「无」。
- **`GobOption` 是可变参数。** 下层也可配；代价是「`NewGob` 的实现本页没读」。
- **注释每项一句。** 简洁；代价是「没写级别范围」。


**工厂函数顺序与默认切片顺序一致**。


**两个闭包体长短不同**。


**错误判断用两行 if**。


**两个工厂结构相同、都是返回闭包**。


**一行里同时赋值与 append**。


**默认切片逐行写两个元素**。


**每个声明都有一句注释**。


**两个工厂注释都以函数名开头**。


**注释只一句、不加 `@` 标签**。


**选项单列文件、不与压缩器实现混放**。

## 边界与常见误解
- **本页也不展开 `zstd_option` 与 `lz4_option` 的对比。** 只说对称。
- **本页不评价级别 3 是否最优。** 只说它是默认。
- **本页也不列出 `lz4_option.go` 的代码。** 只说它们结构对称。
- **本页没有读端点、服务或存储层。** 只看这一个压缩选项文件。
- **本页的 `f101` 是本轮新分配的页号。** 上一页是 `f100`，讲的是子包里的 `WithEncoderLevel`。
- **本页不列出 `f95`、`f99` 两页的页面内容。** 只说它们同属压缩子系统。
- **本页只读了这 45 行源码。** 没有读配套的测试文件。
- **本页没有列出 `zstdCompressor` 的定义。** 它是另一文件。
- **`ZstdOption` 的首字母大写是导出的。** `defaultZstdOpts` 的首字母小写、不导出。
- **本节里的 `WithGobCompressionLevel` 只是演示名字。** 它不是本页读到的符号。
- **本页不读 `NewZstd`。** 只说 `defaultZstdOpts` 这个切片。
- **本页不读 `NewGob`。** 只说它在出错时返回 `err`。

- **`ZstdOption` 是一个函数类型。** 它并不是一个结构体。
- **默认级别是 `3`。** 来自 `WithZstdCompressionLevel(3)`。
- **`WithZstdGob` 出错时不写 `c.gobc`。** 只有成功才赋值。
- **`eoptions` 用 `append`、可多次追加。** 不是覆盖。
- **调用选项函数只返回一个闭包。** 要到被调用时才改 `c`。

- **三张表：声明、签名、字段。** 各列全了。
- **出错不写 `c.gobc`**。先 `return err`。
- **`eoptions` 用 `append` 变长**。不是覆盖。

- **`eoptions` 是累积、`gobc` 是覆盖。** 这两种改法不同。
- **本节里 `WithGobCompressionLevel` 只是用来演示的名字。** 本页没有读它的源码。
- **`ZstdOption` 是一个函数类型。** 它并不是一个结构体。

- **两个闭包各管一个字段。** `gobc` 与 `eoptions`。
- **调用选项函数本身不改 `c`。** 只返回闭包。
- **改 `c` 要等返回的闭包被调一次。** 默认切片里那两个也如此。

- **闭包体里 `return nil` 表示成功、`return err` 表示失败。** 两种返回。
- **级别选项永远返回 `nil`。** 它不返回错误。
- **只有 `WithZstdGob` 返回的闭包可能返回错误。** 来自 `NewGob`。

- **默认切片第一个元素不带参数。** 第二个传 `3`。
- **`append` 结果赋回 `c.eoptions` 是 Go 惯用写法。** 本页照抄。
- **不赋回是否丢引用是推断。** 页内不展开。

- **导入只有子包 `zstd` 一行。** `GobOption`、`NewGob` 同包不导入。
- **传 Gob 选项可能失败、传级别不会。** 前者有 `err`。
- **传两次级别是为了看累积。** 不是说必须传两次。

- **第一张表三行对应三个顶层声明。** 行序照源码。
- **本节前四个场景说选项怎么进。** 最后一个说工厂本身。
- **本节顺序由浅入深。** 不含额外承诺。

- **第二张表参数列一个是可变、一个是单个。** 返回都是 `ZstdOption`。
- **本节的前两步与 Gob 有关。** 中间两步与级别有关。
- **最后一步与工厂本身有关。** 不涉及字段值。

- **`gobc` 与 `eoptions` 的类型本页不推断。** 只从赋值看。
- **『传』指把闭包交给构造器是推断。** 本页只说工厂返回闭包。
- **`zstdCompressor` 这个类型的定义本页没有读。** 只说了它的两个字段名。

- **导入只有一行、只给级别选项用。** Gob 这边的名字同包、不用导入。
- **传 Gob 时要检查返回的错误。** 级别选项不会出错。
- **本节五个场景里没有运行结果。** 它们都是按源码结构写出的说明。

- **本页不推断 `append` 会不会影响别的切片。** 只看写法。
- **本页不推断多个级别选项里哪个生效。** 只看累积。
- **本页没有编译或运行 Go 代码。** 门禁只是静态检查。
## 源码落点

- [类型与默认切片](/D:/opensource-repos/vector/vald/internal/compress/zstd_option.go#L19-L25)：`ZstdOption`、`defaultZstdOpts`、`WithZstdGob()`、`WithZstdCompressionLevel(3)`。
- [`WithZstdGob`](/D:/opensource-repos/vector/vald/internal/compress/zstd_option.go#L27-L37)：`NewGob(opts...)`、`if err != nil`、`c.gobc = gobc`。
- [`WithZstdCompressionLevel`](/D:/opensource-repos/vector/vald/internal/compress/zstd_option.go#L39-L45)：`append(c.eoptions, zstd.WithEncoderLevel(level))`。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)：`internal/compress/zstd_option.go`，本页所有符号的出处。
- [Vald 官方文档](https://vald.vdaas.org/docs/)：本页只用它说明 Vald 这个项目本身。

## 与主核 / AI 的关系

这一页是 Vald 的 `zstd_option.go`：`ZstdOption` 是一个 `func(c *zstdCompressor) error` 的函数类型；默认切片是 `WithZstdGob()` 与 `WithZstdCompressionLevel(3)` 两个；前者建 gob 并把出错即返，后者把 `zstd.WithEncoderLevel(level)` 追加进 `c.eoptions`。需要记住三条边界——**默认级别是 3**、**`eoptions` 用 `append` 可多次追加**、**选项函数只返回闭包、调用时才改 `c`**。
