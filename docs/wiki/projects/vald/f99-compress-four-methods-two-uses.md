---
project: vald
feature: compress-four-methods-two-uses
title: "一个压缩接口四个方法分给两类使用者：向量往返与流式包壳共用同一份构造配置，以及传给下级压缩器的那一次手工装配"
page_type: feature
schema_version: 2
refs:
  - path: internal/compress/compress.go
    symbols: [Compressor, CompressVector, DecompressVector, Reader, Writer]
  - path: internal/compress/gzip.go
    symbols: [gzipCompressor, NewGzip, gobc, gzip, compressionLevel, CompressVector]
  - path: internal/compress/gzip_option.go
    symbols: [GzipOption, defaultGzipOpts, WithGzipGob, WithGzipCompressionLevel]
  - path: internal/compress/gob_option.go
    symbols: [GobOption, defaultGobOpts]
  - path: internal/compress/lz4.go
    symbols: [lz4Compressor, NewLZ4, CompressVector, lz4, NewWriterLevel]
  - path: internal/compress/mock.go
    symbols: [MockCompressor, CompressVectorFunc, MockReadCloser, MockWriteCloser, Read, Write, Close]
  - path: internal/conv/conv.go
    symbols: [Btoa, Atob, F32stos, Utf8ToSjis, Utf8ToEucjp]
---

# 一个压缩接口四个方法分给两类使用者：向量往返与流式包壳共用同一份构造配置，以及传给下级压缩器的那一次手工装配

## 先讲个场景

同一个压缩算法要服务两件不同的事：

- **向量存取**：把 `[]float32` 压成字节存进键值库，读时还原成 `[]float32`；
- **备份归档**：把一份 tar 写到对象存储，读回时解压。

这两件事的输入输出形状不同（一个是切片、一个是流），但**应该用同一个算法、同一个压缩级别**。若各建一个压缩器实例，「备份用 gzip 级别 5、向量用 gzip 级别 1」这种分歧就可能出现，而且不会报错。

做法是**一个接口四个方法**：`CompressVector` / `DecompressVector` 服务向量，`Reader` / `Writer` 服务流。两类使用者从同一个构造出来的实例里各取一半。


第二层麻烦在**默认值要在多个后端之间保持一致语义**。「-1 表示库自选级别」这条约定在 gzip 与 zstd 里成立，在 lz4 里不成立——于是同一份配置在四个后端上必须逐个解释。**这条解释不能写在共享代码里，只能写在各自后端里。**
## 一句话职责

`Compressor` 接口声明四个方法（两组互逆操作）。`gzipCompressor` / `lz4Compressor` / `zstdCompressor` 各持一个**下级向量压缩器**（`gobc`）、一个**压缩库包装**与一个**压缩级别**。`NewGzip(opts ...GzipOption)` 先应用 `defaultGzipOpts` 再应用调用方给的选项，任何一个返回错误就把整次构造变成一个 `ErrOptionFailed`。

## 机制是什么

### 四个方法的两组用途不会同时出现在一个调用点

`Compressor` 的四个方法在语义上分成两组，**每组内部互逆**：

| 组 | 方法 | 输入 | 输出 |
|---|---|---|---|
| 向量 | `CompressVector` | `[]float32` | `[]byte` |
| 向量 | `DecompressVector` | `[]byte` | `[]float32` |
| 流 | `Reader` | `io.ReadCloser` | `io.ReadCloser` |
| 流 | `Writer` | `io.WriteCloser` | `io.WriteCloser` |

而**没有任何一个调用方同时用两组**：内存存储只用向量那对，备份存储只用流那对。

这条「接口比任何单个使用者都宽」的安排是有意的：**它把「用哪个算法、什么级别」这件事收到一次构造里**。若拆成两个接口，就得有两个构造函数、两份默认选项、两处可能忘记传同一组选项。

代价是所有实现都必须写四个方法——**哪怕某个实现只用得上其中两个**。对内置的四种算法来说，参与构造成本不高；但若有人想写一个「只支持流」的压缩器，它也得为向量方法编一个返回值。

<figure class="wiki-viz" data-viz="vald-f99-compress-four-methods" data-kind="layer-graph" data-title="一个接口四个方法，两种用法"></figure>

### 默认选项先跑，调用方的随后

```
func NewGzip(opts ...GzipOption) (Compressor, error) {
	c := &gzipCompressor{ gzip: gzip.New() }
	for _, opt := range append(defaultGzipOpts, opts...) {
		if err := opt(c); err != nil {
			return nil, errors.ErrOptionFailed(err, reflect.ValueOf(opt))
		}
	}
	return c, nil
}
```

**顺序是「默认在前、调用方在后」**——这是功能选项模式的常规做法：默认值先把字段填上，调用方给的选项覆盖它们。

`append(defaultGzipOpts, opts...)` 这一句有个细节：**`append` 不会修改 `defaultGzipOpts`**（切片容量不足时会分配新底层数组），所以这个包级变量不会被污染。若写成 `defaultGzipOpts = append(defaultGzipOpts, opts...)` 就会让多次构造累积选项——**这条差异是这类模式最常见的错误来源**。

错误包装 `errors.ErrOptionFailed(err, reflect.ValueOf(opt))` 把「哪个选项失败」带进错误里。`reflect.ValueOf(opt)` 对函数值给出的是代码位置（函数名与指针），**足以定位是哪个 `With*` 出的问题**。

`defaultGzipOpts` 有两条：

```
var defaultGzipOpts = []GzipOption{
	WithGzipGob(),
	WithGzipCompressionLevel(gzip.DefaultCompression),
}
```

**第一条是关键**：`WithGzipGob()` **不带参数**，于是它内部调 `NewGob()` 时会用 `defaultGobOpts`（那是一个空切片）。


把这两层放在一起看，这份包的设计是**「一份接口、四份实现、一份默认配置」**：接口定义两类用途、四份实现各自解释配置、默认配置给出「什么都不配」时的行为。三者分层清楚，没有一层同时承担两件事。
## 数据结构长什么样

### `gzipCompressor` 的三个字段各来自一个选项

| 字段 | 类型 | 由谁填 |
|---|---|---|
| `gobc` | `Compressor` | `WithGzipGob()` 内部 `NewGob` |
| `gzip` | `gzip.Gzip` | 构造函数里 `gzip.New()` 直接填 |
| `compressionLevel` | `int` | `WithGzipCompressionLevel` |

**`gobc` 的类型是 `Compressor` 而不是 `GobCompressor`**——也就是说下级压缩器本身就是同一个接口的实现。这条自引用带来一个值得注意的事实：**`gzipCompressor` 的向量压缩路径是「先 gob 编码再 gzip 压缩」两级串联**，而 `gobCompressor` 自己在实现 `Reader`/`Writer` 时可能又是另一条路径。

`WithGzipGob(opts ...GobOption)` 的签名允许调用方替换下级压缩器的选项，但 `defaultGzipOpts` 调它时**不传任何参数**——于是默认的下级 gob 压缩器是用空选项建的。**若某处想改 gob 的行为，只能通过自己传 `WithGzipGob(...)` 覆盖这条默认**，而覆盖是「整条替换」而不是「叠加」。

### 压缩级别的取值范围由选项自己校验

```
func WithGzipCompressionLevel(level int) GzipOption {
	return func(c *gzipCompressor) error {
		if level < gzip.HuffmanOnly || level > gzip.BestCompression {
			return errors.ErrInvalidCompressionLevel(level)
		}
		c.compressionLevel = level
		return nil
	}
}
```

**范围检查在选项里而不是在构造函数里**——于是「非法级别」这条错误在应用选项的那一刻就产生，且被包成 `ErrOptionFailed` 指向这个选项。

注意 `gzip.DefaultCompression` 是 **-1**，而 `HuffmanOnly` 通常也是负数（-2）。于是**默认值 -1 恰好落在合法区间内**，而「-1 在语义上表示库自选级别」——这条约定由下级库解释，这个包只负责把它传下去。

<figure class="wiki-viz" data-viz="vald-f99-gzip-internal-chain" data-kind="flow-chart" data-title="两级串联的向量压缩路径"></figure>


### 三个压缩器共享同一个骨架

`gzipCompressor`、`lz4Compressor`、`zstdCompressor` 的字段结构完全同构：一个下级向量压缩器、一个压缩库包装、一个压缩级别。**它们的差异只在 「包装」那一个字段的类型**——分别是 `gzip.Gzip`、`lz4.LZ4`、`zstd.Zstd`，各自是本包内对第三方库的一层薄封装。

这条同构不是巧合，而是**选项模式自然带来的**：每个后端的 `With*` 选项都作用于同类型的字段集合，于是构造函数与 `CompressVector` 的形状必然相似。**若某天要加第五种算法，只需照抄这个骨架并换上包装类型。**

代价是**四个 `New*` 函数与四套 `With*` 选项的高度重复**。这里没有把公共部分抽成一个「压缩器基类」——Go 没有继承，抽公共只能靠组合或泛型，而两者在这个规模上都不划算。**重复三份同构代码，换来每个后端能被独立读通。**

`gzip.Gzip` 这个包装类型只有一个职责：把「建写端」与「建读端」两件事暴露成方法，其余全由下级库完成。**包一层而不是直接用库，是为了让本包能同时容纳四种库而不必在各处写类型断言。**
## 怎么实现的

### 四种后端只有一条真实的压缩链路

`gzipCompressor::CompressVector` 的顺序是：建 `bytes.Buffer` → `gzip.NewWriterLevel(buf, level)` → `gobc.CompressVector(vector)` → 把 gob 的字节写进 gzip 写入器 → 收尾。

**「先 gob 再压缩」这个顺序决定了解压必须反着来**：`DecompressVector` 要从 gzip 读端读出 gob 字节，再交给 `gobc.DecompressVector`。若两边顺序不一致，会得到一个「能解压但解不出向量」的失败——**而且错误会来自 gob 解码器而不是 gzip**，定位时容易找错层。

`lz4Compressor::CompressVector` 的注释还揭示了一个跨实现细节：

> 「pierrec/lz4 treats every non-zero level as high compression, so a non-positive level (the Helm default is -1) is mapped to 0, the fast compressor, as Writer does.」

于是 `lz4` 那条路径写的是 `max(l.compressionLevel, 0)`。**这条映射是必须的**：Helm 默认给 -1（在 gzip 里表示「库自选」），而 lz4 把任何非零都当高压缩——**若直接传 -1，lz4 会去做最强压缩，与默认期望相反**。

这条注释是整份代码里最能说明「为什么同一份配置在不同后端上要各自解释」的一处。

### `MockCompressor` 把接口拆成四个函数字段

```
type MockCompressor struct {
	CompressVectorFunc   func(vector []float32) (bytes []byte, err error)
	DecompressVectorFunc func(bytes []byte) (vector []float32, err error)
	ReaderFunc           func(src io.ReadCloser) (io.ReadCloser, error)
	WriterFunc           func(dst io.WriteCloser) (io.WriteCloser, error)
}
```

每个方法都只做一件事：**调对应字段**。于是测试里可以只给一个字段赋值，其余三个保持 `nil`——**只要不调到它们就不会 panic**。

这是「用函数字段做测试替身」的标准形态：比接口实现更灵活（可以每个测试给不同的行为），比 mock 框架更直接（不需要生成代码）。

同文件里还有 `MockReadCloser` 与 `MockWriteCloser`，各有两个函数字段（`Read`/`Close` 与 `Write`/`Close`）。**它们的存在说明「流」也是被替换的一环**——测试可以对一个假的流做压缩，而不碰真实的文件或网络。

### `conv.F32stos`：零拷贝的向量比较工具

```
func F32stos(fs []float32) (s string) {
	if len(fs) == 0 { return "" }
	return Btoa(unsafe.Slice((*byte)(unsafe.Pointer(&fs[0])), len(fs)*4))
}
```

它把浮点切片**按内存布局直接转成一个字符串**（零拷贝），于是「两个向量是否相同」可以退化成「两个字符串是否相同」。上层用它做「重复提交同一向量」的判等。

**这条做法的前提是「同一份浮点值在内存里的字节表示一致」**——对同一个进程内构造的两个 `[]float32` 成立（除非有 `NaN`：**两个 `NaN` 的字节可能相同但它们在浮点语义上不相等**）。于是用 `F32stos` 比较与用 `==` 比较在 `NaN` 上会给出相反结论。

注释里那句 `// skipcq: GSC-G103` 是关于 `unsafe` 的静态检查豁免标记。**它在三处出现**（`Btoa`、`Atob`、`F32stos`），意味着这个包的三个零拷贝转换都被显式豁免。

## 一次操作里数据怎么变

设用默认选项 `NewGzip()`。构造时先应用 `defaultGzipOpts`：`WithGzipGob()` 内部 `NewGob()` 建出一个 gob 压缩器填进 `gobc`；`WithGzipCompressionLevel(-1)` 通过范围检查后填进 `compressionLevel`。调用方没传额外选项，于是返回的实例就是这两个默认值。

现在调 `CompressVector([]float32{1.5, 2.5})`：建缓冲、建 gzip 写入器（级别 -1）、让 `gobc` 把向量编码成 gob 字节、写进 gzip、收尾、返回压缩后的字节。**两级都发生了。**

现在让备份侧用同一个实例的 `Writer`：它返回一个包着 gzip 写入器的 `io.WriteCloser`——**这里没有 gob**，因为流方向处理的是原始字节流（tar），不需要把结构体序列化。

**同一个实例在两条路径上的行为不同**：向量路径有两级，流路径只有一级。这条差异不是设计缺陷，而是两类数据本身的差异——**向量需要序列化，tar 不需要。**

再看 `lz4` 的默认级别：`NewLZ4()` 应用 `WithLZ4CompressionLevel(-1)`，而 `CompressVector` 里写的是 `max(level, 0)`。于是**实际生效的是 0（快速压缩器）**，而字段里存的仍是 -1。若某处直接读 `compressionLevel` 期望它是「生效值」，就会读到 -1。**这条「字段存配置、用时解释」的分工值得记住。**


第六个场景是「`DecompressVector` 遇到交错的数据」：若写入端在 gzip 收尾之前就关闭了底层，gzip 流会缺尾部校验，解压时会返回一个 `unexpected EOF`。**这条错误来自 gzip 层而不是 gob 层**——于是「先 gob 再 gzip」的顺序也决定了错误的归属层。

这条区分对排查很重要：**「解压失败」与「解码失败」指向不同的人为失误**——前者是流没写完，后者是字节格式不对。

第七个场景是「调用方传了 `WithGzipGob(WithGobUseProto())`」：这条会**整条替换**默认的下级压缩器，于是 gob 的行为变了而 gzip 的级别没变。**两条默认选项互不干扰**，因为它们作用在不同的字段上。

第八个场景是「同一个实例被两类使用者持有」：备份侧拿到 `Writer`、内存存储拿到 `CompressVector`，两者共用同一个 `compressionLevel` 与同一个下级压缩器。**于是「向量用什么级别、归档用什么级别」这个问题在这里无法产生分歧。**
## 关键取舍

- **一个接口四个方法。** 一次构造、一份配置；代价是每个实现都写四个，哪怕只用两个。
- **默认选项在前、调用方在后。** 可覆盖默认值；代价是「不传」与「传零值」是两种状态。
- **用 `append` 而不是重新赋值。** 包级默认切片不被污染；代价是这个差异很容易写错。
- **选项里做范围检查。** 错误定位到具体选项；代价是每个 `With*` 都要自己校验。
- **向量路径先 gob 再压缩。** 复用同一套算法；代价是解压必须严格反序，否则错误来自错误的层。
- **lz4 把非正级别映射到 0。** 与 gzip 的 -1 语义对齐；代价是字段值不等于生效值。
- **`MockCompressor` 用函数字段。** 测试可以只填空的心；代价是漏填的字段在被调到时 panic。

## 边界与常见误解

- **四个方法不会被同一个调用点同时使用。** 向量与流是两类使用者。
- **`F32stos` 对含 `NaN` 的向量比较会与 `==` 相反。** 字节相同但浮点不相等。
- **gzip 的 -1 与 lz4 的 -1 语义不同。** lz4 把非正映射到 0。
- **`compressionLevel` 字段存的是配置值，不是生效值。** lz4 路径在用时才映射。
- **`WithGzipGob(...)` 是整条替换，不是叠加。** 默认那条不带参数。
- **`MockCompressor` 未赋值的字段被调到时 panic。** 它没有默认行为。
- **选项的错误包装带 `reflect.ValueOf(opt)`。** 用于定位是哪个选项失败。

- **解压失败与解码失败来自不同层。** gzip 缺尾部是前者，字节格式不对是后者。
- **三种后端的字段结构完全同构。** 差异只在包装字段的类型。
- **`WithGzipGob(...)` 与 `WithGzipCompressionLevel(...)` 作用在不同字段。** 互不干扰，各自可覆盖。
- **包装类型的存在是为了容纳四种库而不写类型断言。** 它不是额外的抽象层。
- **一个实例被两类使用者同时持有是常态。** 于是配置无法在两边分叉。
- **`defaultGobOpts` 是空切片。** 默认下级压缩器没有任何选项。
- **`NewGzip` 返回接口而不是具体类型。** 调用方拿不到 `compressionLevel`，只能观测行为。
## 源码落点

- [四个方法的接口](/D:/opensource-repos/vector/vald/internal/compress/compress.go#L19-L25)：`CompressVector`、`DecompressVector`、`Reader`、`Writer` 的签名。
- [默认选项在前、调用方在后](/D:/opensource-repos/vector/vald/internal/compress/gzip.go#L31-L45)：`append(defaultGzipOpts, opts...)`、`errors.ErrOptionFailed(err, reflect.ValueOf(opt))`。
- [默认选项的两条](/D:/opensource-repos/vector/vald/internal/compress/gzip_option.go#L18-L28)：`WithGzipGob()` 不带参数、`WithGzipCompressionLevel(gzip.DefaultCompression)`。
- [选项里的范围检查](/D:/opensource-repos/vector/vald/internal/compress/gzip_option.go#L30-L45)：`level < gzip.HuffmanOnly || level > gzip.BestCompression` 与 `ErrInvalidCompressionLevel`。
- [空的下级选项](/D:/opensource-repos/vector/vald/internal/compress/gob_option.go#L17-L20)：`GobOption` 类型与空的 `defaultGobOpts`。
- [两级串联的向量压缩](/D:/opensource-repos/vector/vald/internal/compress/gzip.go#L47-L70)：建缓冲、`NewWriterLevel`、`gobc.CompressVector`、写入、收尾。
- [lz4 的级别映射](/D:/opensource-repos/vector/vald/internal/compress/lz4.go#L48-L60)：`max(l.compressionLevel, 0)` 与那句关于 Helm 默认 -1 的注释。
- [用函数字段做替身](/D:/opensource-repos/vector/vald/internal/compress/mock.go#L17-L56)：`MockCompressor` 的四个函数字段与四个直调方法、`MockReadCloser` 与 `MockWriteCloser`。
- [零拷贝的三个转换](/D:/opensource-repos/vector/vald/internal/conv/conv.go#L33-L60)：`Btoa` / `Atob` 的空输入早退、`F32stos` 的 `unsafe.Slice(..., len(fs)*4)`、三处 `skipcq: GSC-G103`。
- [两个编码转换](/D:/opensource-repos/vector/vald/internal/conv/conv.go#L62-L70)：`Utf8ToSjis` / `Utf8ToEucjp` 与共用的 `encode`。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)：`internal/compress/` 与 `internal/conv/conv.go`，本页所有符号的出处。
- [Go 的 `append` 语义](https://go.dev/ref/spec#Appending_and_copying_slices)：本页只用它确认「`append` 返回新切片、不修改传入的那个」这条事实。

## 与主核 / AI 的关系

这是「把两类用途收进一个接口、把配置收进一次构造」的一个具体做法：向量往返与流式包壳共用同一份算法与级别，而两个方向各自只取自己那两个方法。需要记住的三条边界是——gzip 的 -1 与 lz4 的 -1 语义不同、`compressionLevel` 存的是配置值而非生效值、以及 `F32stos` 对含 `NaN` 向量的判等与 `==` 相反。把第一条忽略，会让一次「按默认配置切换算法」的操作把 lz4 推到最强压缩。
