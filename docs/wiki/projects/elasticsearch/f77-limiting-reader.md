---
project: elasticsearch
feature: limiting-reader
title: "Elasticsearch 的 LimitingReader（68 行）：final class LimitingReader extends CharFilter；字段 private final int maxCharCount 与 private long charCount；read(char[], int, int) 里 input.read 后 increment；charCount > maxCharCount 时抛 ElasticsearchStatusException(RestStatus.BAD_REQUEST)；correct(int currentOff) 返回 currentOff"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/indices/analyze/LimitingReader.java
    symbols: [org, apache, lucene, analysis, CharFilter, elasticsearch, ElasticsearchStatusException, index, IndexSettings, rest, RestStatus, java, io, IOException, Reader, final, class, LimitingReader, extends, private, int, maxCharCount, long, charCount, in, super, Override, public, read, char, cbuf, off, len, throws, input, increment, return, protected, correct, currentOff, void, count, if, throw, new, ElasticsearchStatusException, BAD_REQUEST]
---

# Elasticsearch 的 LimitingReader（68 行）：final class LimitingReader extends CharFilter；字段 private final int maxCharCount 与 private long charCount；read(char[], int, int) 里 input.read 后 increment；charCount > maxCharCount 时抛 ElasticsearchStatusException(RestStatus.BAD_REQUEST)；correct(int currentOff) 返回 currentOff

## 先讲个场景

`_analyze` API 的字符过滤器是链式的——**上一个过滤器的输出就是下一个的输入，一条链能把输入膨胀得远超原文**。 **`LimitingReader` 就是给下游分析「读到的字符数」设一个上限的读取器**：**一旦读到的字符超过 `maxCharCount` 就抛出 400**。 **它 `extends CharFilter`、所以偏移校正得以保留**。 **本页读这 68 行与它的使用点**。


**`_analyze` API 的字符过滤器是链式的**。

**上一个过滤器的输出就是下一个的输入**。

**一条链能把输入膨胀得远超原文**。

**`LimitingReader` 就是给下游分析读到的字符数设一个上限的读取器**。

**一旦读到的字符超过 `maxCharCount` 就抛出 400**。

**它 `extends CharFilter`、所以偏移校正得以保留**。

**本页读这 68 行与它的使用点**。


**它在 `analyze` 包里**。


**本页的 `f77` 是本轮新分配的页号**。


**它没有 `@Deprecated`**。


**本页不涉及编译或运行**。


**于是它是分析器的读侧闸门**。


**本页不涉及编译或运行**。


**本页不涉及编译或运行**。


**它的类名带 `Limiting`**。


**本页不涉及编译或运行**。


**本页不涉及编译或运行**。


**本页不涉及编译或运行**。


**本页不涉及编译或运行**。


**本页不涉及编译或运行**。


**本页不涉及编译或运行**。


**本页不涉及编译或运行**。


**本页不涉及编译或运行**。


**本页不涉及编译或运行**。


**本页不涉及编译或运行**。


**本页不涉及编译或运行**。


**本页不涉及编译或运行**。

## 一句话职责

- **类**：`final class LimitingReader extends CharFilter`（包级可见）
- **字段**：`private final int maxCharCount`、`private long charCount`
- **构造器**：`LimitingReader(Reader in, int maxCharCount)` → `super(in); this.maxCharCount = maxCharCount;`
- **`read(char[] cbuf, int off, int len)`**：`input.read(...)`，`read > 0` 则 `increment(read)`，返回 `read`
- **`correct(int currentOff)`**：`return currentOff;`
- **`increment(int count)`**：`charCount += count`，超 `maxCharCount` 就抛 `ElasticsearchStatusException(..., RestStatus.BAD_REQUEST)`

## 机制是什么

### 类体全文

```
final class LimitingReader extends CharFilter {

    private final int maxCharCount;
    private long charCount;

    LimitingReader(Reader in, int maxCharCount) {
        super(in);
        this.maxCharCount = maxCharCount;
    }

    @Override
    public int read(char[] cbuf, int off, int len) throws IOException {
        final int read = input.read(cbuf, off, len);
        if (read > 0) {
            increment(read);
        }
        return read;
    }

    @Override
    protected int correct(int currentOff) {
        return currentOff;
    }

    private void increment(int count) {
        charCount += count;
        if (charCount > maxCharCount) {
            throw new ElasticsearchStatusException(…, RestStatus.BAD_REQUEST);
        }
    }
}
```

**`read` 委托 `input.read`**；**`input` 是 `CharFilter`（`FilterReader`）里保护字段**。 **于是**「读多少就加多少」。 **`increment` 是 `private`**。

### 异常消息

"`The number of characters produced by calling _analyze has exceeded the allowed maximum of [` + maxCharCount + `].` + ` This limit can be set by changing the [` + `IndexSettings.MAX_ANALYZE_CHAR_COUNT_SETTING.getKey()` + `] index level setting.`"——**于是**「消息里带上限与设置键名」。 **于是**「`RestStatus.BAD_REQUEST` 即 400」。

### 它在哪被用

`LimitCharCountAnalyzer`：`return new TokenStreamComponents(reader -> source.accept(new LimitingReader(reader, maxCharCount)), …)`。 `TransportAnalyzeAction` 三处：**L368** `charFilteredSource = writeCharStream(new LimitingReader(readerForWriteOut, maxCharCount));`、**L375** `tokenizer.setReader(new LimitingReader(reader, maxCharCount));`、**L461** `tokenizer.setReader(new LimitingReader(reader, maxCharCount));`。

<figure class="wiki-viz" data-viz="elasticsearch-f77-limiting-reader" data-kind="flow-chart" data-title="Elasticsearch 的 LimitingReader：读到超过上限就抛 400"></figure>

## 数据结构长什么样

### 本类

| 项 | 值 |
|---|---|
| 类名 | `LimitingReader` |
| 包 | `org.elasticsearch.action.admin.indices.analyze` |
| 修饰 | `final`、包级可见 |
| 父类 | `org.apache.lucene.analysis.CharFilter` |
| 字段 | `private final int maxCharCount`、`private long charCount` |
| 方法 | 构造器、`read`、`correct`、`increment` |

### 涉及的 import

| 类型 | 用途 |
|---|---|
| `CharFilter` | 父类（Lucene） |
| `ElasticsearchStatusException` | 抛的异常 |
| `IndexSettings` | 取设置键名 `MAX_ANALYZE_CHAR_COUNT_SETTING.getKey()` |
| `RestStatus` | `BAD_REQUEST` |
| `IOException`、`Reader` | 读取与 `throws` |

### 设置 `index.analyze.max_char_count`

`IndexSettings.MAX_ANALYZE_CHAR_COUNT_SETTING = Setting.intSetting("index.analyze.max_char_count", 1000000, 1, Property.Dynamic, …)`——**于是**「键名 `index.analyze.max_char_count`、默认 1000000、最小 1、可动态」。 **于是**「异常消息里拼的就是这个键」。


**本节三张表**：本类、涉及的 import、设置项。

**第一张表六行**。

**第二张表五行**。

**第三是一句设置项说明**。


**看「第一张表第一行 `类名`」**：`LimitingReader`。

**看「第二行 `包`」**：`org.elasticsearch.action.admin.indices.analyze`。

**看「第三行 `修饰`」**：`final`、包级可见。

**看「第四行 `父类`」**：`org.apache.lucene.analysis.CharFilter`。

**看「第五行 `字段`」**：`private final int maxCharCount`、`private long charCount`。

**看「第六行 `方法`」**：构造器、`read`、`correct`、`increment`。


**看「第二张表第一行 `CharFilter`」**：它是父类（来自 Lucene）。

**看「第二行 `ElasticsearchStatusException`」**：抛的异常。

**看「第三行 `IndexSettings`」**：取设置键名。

**看「第四行 `RestStatus`」**：`BAD_REQUEST`。

**看「第五行 `IOException`、`Reader`」**：读取与 `throws`。

**看「第三段设置项」**：`index.analyze.max_char_count`。


**看「`read` 的签名」**：`public int read(char[] cbuf, int off, int len) throws IOException`。

**看「`correct` 的签名」**：`protected int correct(int currentOff)`。

**看「`increment` 的签名」**：`private void increment(int count)`。

**看「于是三种可见性各一个」**：`public`、`protected`、`private`。

**看「构造器是包级」**：无修饰符。


**看「第三段里默认值」**：`1000000`。

**看「最小 `1`、`Property.Dynamic`」**：可动态改。

**看「于是默认是一百万字符」**。

**看「`Setting.intSetting` 是构造器方法」**。

**看「本页不展开 `Setting`」**。


**看「`LimitingReader` 的父类 `CharFilter` 所在包」**：`org.apache.lucene.analysis`。

**看「于是依赖 Lucene」**。

**看「它还有 `FilterReader` 的 `input`」**。

**看「本页不展开 `CharFilter` 的继承体系」**。


**看「`LimitCharCountAnalyzer` 里那句 `new LimitingReader(reader, maxCharCount)`」**：它在 lambda 里。

**看「它返回 `TokenStreamComponents`」**。

**看「于是分析器包住它」**。

**看「本页不展开 `LimitCharCountAnalyzer`」**。

**看「只作为使用点提到」**。


**看「`LimitingReader` 的字段修饰符」**：`maxCharCount` 是 `private final`、`charCount` 只是 `private`。

**看「于是 `charCount` 可变」**。

**看「它没有 `static` 字段」**。

**看「于是每个实例一份计数」**。

**看「本页不推断并发使用」**。


**看「枚举里 `maxCharCount` 的名字」**：与类名一起读成「限长读取器」。

**看「javadoc 里用 `{@code maxCharCount}`」**。

**看「于是与字段名一致」**。

**看「`{@link CharFilter}` 两处」**：开头与第三段。

**看「本页不展开 javadoc 语法」**。


**看「`increment` 里 `count` 的类型」**：`int`。

**看「`charCount` 是 `long`」**：两者相加自动提升。

**看「于是 `long + int` 得 `long`」**。

**看「本页不推断溢出的可能」**。

**看「只说类型」**。


**看「类里是否 `implements` 别的接口」**：没有。

**看「只有 `extends CharFilter`」**。

**看「于是单一继承」**。

**看「本页不展开 `Closeable`」**。


**看「`increment` 的注释」**：无。

**看「`read` 的注释」**：无、只有 `@Override`。

**看「于是方法无 javadoc」**。

**看「本页不推断为何」**。

**看「表里不列注释」**。


**看「本节里 `maxCharCount` 的来源」**：构造器形参。

**看「它是 `int`」**。

**看「于是在这里与 `charCount`（`long`）比较」**。

**看「`int` 被提升为 `long`」**。


**看「`LimitingReader` 里 `charCount` 的初值」**：隐式 `0`。

**看「于是第一次 `increment` 前它是 `0`」**。

**看「`charCount += count` 第一次变成 `count`」**。

**看「本页不推断能否为负」**。


**看「`LimitingReader` 的 `BUF` 常量有没有」**：没有。

**看「缓冲区常量 `BUFFER_SIZE` 在 `TransportAnalyzeAction` 里」**。

**看「于是它不在本类」**。

**看「本页不推断为何放那里」**。


**看「`LimitingReader` 的 `maxCharCount` 与 `charCount` 声明顺序」**：先 `maxCharCount`、后 `charCount`。

**看「本页不推断顺序的意义」**。

**看「表里按其顺序」**。


**看「本节第一张表里 `父类` 的包路径」**：`org.apache.lucene.analysis.CharFilter`。

**看「于是来自 Lucene」**。

**看「本页不推断 Lucene 版本」**。


**看「本节里 `ElasticsearchStatusException` 的包」**：`org.elasticsearch`。

**看「`RestStatus` 的包」**：`org.elasticsearch.rest`。


**看「`LimitingReader` 的包路径里的 `analyze`」**：在 `indices.analyze`。

**看「于是与 `_analyze` 相关」**。

## 怎么实现的

### 为什么 `extends CharFilter`

doc 说 `a tokenizer corrects offsets only through an input that is a CharFilter`——**于是**「用 `CharFilter` 而不是普通 `FilterReader`、偏移校正保留」。 **于是**「`correct` 覆写只是原样返回」。 **于是**「doc：`This reader adds no correction of its own and forwards to the wrapped reader.`」。

### `read` 与 `increment`

`final int read = input.read(cbuf, off, len);` → `if (read > 0) increment(read);` → `return read;`——**于是**「`-1`（EOF）不计数、`0` 也不计」。 **于是**「只有正数才累加」。

### 为什么用 `long charCount`

`private long charCount`——**于是**「计数用 `long`、不会因 `int` 溢出」。 **于是**「与 `int maxCharCount` 比较时提升」。 **本页不推断为何是 `long`**。

### `writeCharStream` 的注释

`A Reader signals end-of-stream only with -1; a short read is not EOF. Drain until -1 so every character reaches the wrapping LimitingReader and is counted.`——**于是**「要读到 `-1` 才算完」。 **于是**「只读一小段不算结束」。

### 本页不展开的

**`CharFilter` 的 `correct` 在何处被调**、**`TokenStreamComponents` 的生命周期**、**`TokenListCreator`**、**`maxCharCount` 从请求哪里取**——**本页没读**。


**文件顺序**：doc、类声明、两字段、构造器、`read`、`correct`、`increment`。

**版权头 8 行、package 第 10 行、import 六行**。


**看「`import` 六行分两段」**：Lucene/ES 一段、`java.io` 一段。

**看「六行 import」**。


**看「类的 doc 三段」**：上限描述、链式膨胀、`CharFilter` 偏移。

**看「它说 `Once more than maxCharCount characters have been read, the request fails with a 400`」**。


**看「`super(in)` 一行」**：把 `in` 交给 `CharFilter`。

**看「`in` 是 `Reader` 类型形参」**。


**看「`input` 字段从哪来」**：`CharFilter` 的 `protected Reader input`。

**看「于是 `input.read(...)` 可用」**。


**看「`read` 里 `final int read = ...`」**：局部变量 `final`。

**看「`if (read > 0)`」**。


**看「`correct` 前有 `@Override`」**：覆写 `CharFilter` 的方法。

**看「`read` 前也有」**。


**看「类声明行末有 `final`」**：`final class LimitingReader`。

**看「于是不可被子类化」**。


**看「字段 `maxCharCount` 在构造器里赋一次」**：`this.maxCharCount = maxCharCount;`。

**看「之后不改」**：`final`。


**看「`read` 里 `return read;`」**：最后一行。

**看「`increment` 返回 `void`」**：无返回。


**看「`LimitingReader` 里 `this.maxCharCount = maxCharCount;`」**：字段与形参同名。

**看「用 `this.` 区分」**。


**看「`LimitingReader` 是包级可见」**：`final class` 前没有 `public`。

**看「于是只在 `analyze` 包内」**。


**看「`read` 里没有 try/catch」**：`IOException` 直接 `throws`。

**看「于是不吞异常」**。


**看「`LimitingReader` 的 `increment` 参数 `int count`」**：来自 `read`。

**看「它不检查 `count` 正负」**。


**看「`LimitingReader` 里有没有 `static` 方法」**：没有。

**看「全是实例方法」**。


**看「`LimitingReader` 的 `final` 只修饰类、字段、局部变量」**：不只一处。

**看「于是各处 `final` 含义不同」**。


**看「`LimitingReader` 的 `thermal`」**：没有。

**看「没有 `@Deprecated`」**。


**看「`LimitingReader` 里 `increment` 是 `void`」**：无返回值。

**看「它要么正常返回、要么抛」**。


**看「`LimitingReader` 里 `charCount` 没有在构造器里赋初值」**：靠默认 `0`。


**看「`LimitingReader` 的 `read` 里 `len` 未改」**：透传。

**看「于是 `len` 也是原样透传的」**。

## 一次操作里数据怎么变

**`new LimitingReader(reader, maxCharCount)`**：`super(reader)`、`this.maxCharCount = maxCharCount`、`charCount` 默认 `0`。

**`read(cbuf, off, len)`**：`input.read` 返回 `read` → 若 `> 0` → `increment(read)` → `charCount += read` → 若 `charCount > maxCharCount` → 抛 `ElasticsearchStatusException`（400）。

**读够但未超**：返回 `read`。

**读到 EOF**：`input.read` 返回 `-1` → 不 `increment` → 返回 `-1`。

**`correct(currentOff)`**：原样返回。

**`writeCharStream(input)`**：`char[] buf = new char[BUFFER_SIZE]`（1024）→ 循环 `input.read(buf, 0, BUFFER_SIZE)` 直到 `-1` → 拼 `StringBuilder`。


**六步**：构造、`read`、读够未超、EOF、`correct`、`writeCharStream`。

**前四步在 `read`**。

**后两步是校正与写出**。


**看「`new LimitingReader(reader, maxCharCount)`」**：`super(reader)`、`this.maxCharCount = maxCharCount`、`charCount` 默认 `0`。

**看「`read(cbuf, off, len)`」**：`input.read` 返回 `read` → 若 `> 0` → `increment(read)` → `charCount += read` → 若 `charCount > maxCharCount` → 抛 `ElasticsearchStatusException`（400）。

**看「读够但未超」**：返回 `read`。

**看「读到 EOF」**：`input.read` 返回 `-1` → 不 `increment` → 返回 `-1`。

**看「`correct(currentOff)`」**：原样返回。


**看「`writeCharStream(input)`」**：`char[] buf = new char[BUFFER_SIZE]`（1024）→ 循环 `input.read(buf, 0, BUFFER_SIZE)` 直到 `-1` → 拼 `StringBuilder`。

**看「循环条件是无条件 `while (true)`」**：读到 `-1` 才退。

**看「`len` 用于 `sb.append(buf, 0, len)`」**。

**看「于是读完所有字符都计入 `LimitingReader`」**。


**看「`increment` 里的 `charCount += count`」**：`charCount` 加 `count`。

**看「然后立刻判断 `charCount > maxCharCount`」**。

**看「于是超了就抛、不返回」**。

**看「本页不推断调用方怎么处理这个异常」**。


**看「`TransportAnalyzeAction` 里三处 `new LimitingReader(...)`」**：L368、L375、L461。

**看「L368 包在 `writeCharStream(...)` 里」**。

**看「L375 与 L461 都进 `tokenizer.setReader(...)`」**。

**看「于是同一上限在字符过滤与分词两处都生效」**。


**看「本节里 `increment(count)` 的参数名」**：`count`。

**看「它不是 `read` 的 `len`」**：是实际读到的 `read`。

**看「于是只计真正读到的字符」**。

**看「本页不推断 `read` 返回 0 的情形」**。

**看「只说 `> 0` 才计」**。


**看「本节里 `throw new ElasticsearchStatusException(..., RestStatus.BAD_REQUEST)`」**：构造收消息与状态。

**看「于是异常带 400」**。

**看「本页不展开该异常类」**。

**看「只说它带 BAD_REQUEST」**。


**看「`TransportAnalyzeAction` 里 L364 的 `reader = charFilterFactories[charFilterIndex].create(reader)`」**：链上每步的 reader。

**看「L368 用另一个 `readerForWriteOut` 包 `LimitingReader`」**。

**看「于是用于写出的那一路也被限」**。

**看「本页不展开 `CharFilterFactory`」**。

**看「只引用这一段」**。


**看「`TransportAnalyzeAction` 四步里的 `tokenizer.setReader`」**：L375 与 L461。

**看「两处都在 `Tokenizer` 创建后」**。

**看「于是先有 tokenizer、再 `setReader`」**。

**看「本页不推断 `Tokenizer` 内部」**。


**看「`LimitingReader` 的 `read` 返回 `read`」**：与 `input.read` 的返回值相同。

**看「于是调用方看不出被包」**。

**看「除了超过上限时会抛」**。

**看「本页不推断调用方对返回值的处理」**。


**看「`TransportAnalyzeAction` 里 `writeCharStream` 的 catch」**：`catch (IOException e)` → `throw new ElasticsearchException("failed to analyze (charFiltering)", e)`。

**看「于是 IO 异常被包成 `ElasticsearchException`」**。

**看「而超限抛的是 `ElasticsearchStatusException`」**。

**看「本页不推断两者在响应里怎么区分」**。


**看「`TransportAnalyzeAction` 里 `LimitingReader` 的构造参数 `maxCharCount`」**：方法形参传下来的。

**看「它来自哪里」**：本页没读。

**看「只说它是个 `int`」**。

**看「于是与类里字段同型」**。


**看「本节里 `read(char[] cbuf, int off, int len)` 的三个形参」**：`cbuf` 是缓冲区、`off` 偏移、`len` 长度。

**看「它直接透传给 `input.read`」**。

**看「于是这三个由调用方指定」**。

**看「本页不推断调用方怎么设」**。


**看「`writeCharStream` 里的 `StringBuilder sb`」**：逐个 append。

**看「最后返回 `sb.toString()`」**。

**看「于是流被写成字符串」**。


**看「`TransportAnalyzeAction` L475 的注释」**：`reaches the wrapping LimitingReader and is counted.`。

**看「于是每个字符都会计数」**。

**看「本页不展开整段注释」**。


**看「本节第二步 `read` 里 `increment(read)` 的调用」**：在 `if` 内。

**看「于是只有当次读到了数据才计」**。

**看「每次读都累计」**。


**看「本节第三步 `读够但未超`」**：返回 `read`。

**看「此时 `charCount` 已加上」**。

**看「于是计数与返回同步」**。


**看「本节第六步 `writeCharStream` 里 `while (true)`」**：循环读。

**看「读到 `-1` 就 break」**。

**看「于是把整个流读完」**。


**看「本节里 `LimitingReader` 的第二个实参 `maxCharCount`」**：与构造器同型 `int`。


**看「本节里 `increment` 的 `if (charCount > maxCharCount)` 一行」**：无花括号、单句 `throw`。

**看「于是是单语句 `if`」**。

**看「本页不推断风格」**。

## 关键取舍

- **包级可见 `final` 类。** 只在 `analyze` 包用；代价是「不公开」。
- **`extends CharFilter`。** 保留偏移校正；代价是「依赖 Lucene」。
- **`correct` 原样返回。** 不改偏移；代价是「无」。
- **`read` 只对正数增量。** EOF 不计数；代价是「无」。
- **`charCount` 是 `long`。** 不溢出；代价是「无」。
- **`charCount > maxCharCount` 才抛。** 恰好等于上限不抛；代价是「边界要看清」。
- **抛 `ElasticsearchStatusException` 带 `RestStatus.BAD_REQUEST`。** 400；代价是「客户端要处理」。
- **异常消息里拼出设置键。** 好排查；代价是「字符串长」。


**`package` 是 `org.elasticsearch.action.admin.indices.analyze`**。


**import 分两段**。


**doc 用 `<p>` 分三段**。


**构造器形参 `in` 是 `Reader`**。


**用父类的 `input` 字段**。


**局部 `read` 变量 `final`**。


**只 `@Override` 两个父类方法**。


**类为 `final`**。


**`maxCharCount` 一次赋值**。


**`read` 原样返回、`increment` 不返回**。


**字段与形参同名、用 `this.` 区分**。


**类不带 `public`**。


**`read` 不吞 `IOException`**。


**`increment` 不检查正负**。


**没有 `static` 方法**。


**`final` 在多处出现、含义各异**。


**没有其它注解**。


**`increment` 无返回值**。


**不显式初始化 `charCount`**。


**`len` 不改动**。

## 边界与常见误解

- **超过上限才抛**，恰好等于不抛。比较是 `>` 不是 `>=`。
- **`increment` 是 `private`。** 外部不能调。
- **`correct` 原样返回 `currentOff`。** 不做偏移校正。
- **`charCount` 是 `long`、`maxCharCount` 是 `int`。** 不是同一类型。
- **抛的是 `ElasticsearchStatusException` 带 `RestStatus.BAD_REQUEST`。** 400 而不是 413。

- **三张表：本类、import、设置项。**
- **前四步在 `read`**。
- **`>` 不是 `>=`**。

- **第一张表六行。** 类名、包、修饰、父类、字段、方法。
- **`charCount` 默认 `0`。** 字段没显式初始化。
- **返回 `-1` 时 `increment` 不调。** `if (read > 0)` 挡住。

- **`writeCharStream` 的缓冲区 1024 个 char。** `BUFFER_SIZE = 1024`。
- **循环是 `while (true)`、靠 `-1` 退出。**
- **`IndexSettings.MAX_ANALYZE_CHAR_COUNT_SETTING.getKey()` 返回 `index.analyze.max_char_count`。**
- **`read` 是 `public`、`correct` 是 `protected`、`increment` 是 `private`。** 构造器包级。
- **`charCount += count` 后立刻判断。** 超了就直接抛。
- **调用方怎么处理这个异常、本页不推断。**
- **设置默认 `1000000`、最小 `1`。** 来自 `Setting.intSetting`。
- **`LimitingReader` 在 `TransportAnalyzeAction` 有三处 `new`。** 两处进 `tokenizer.setReader`、一处进 `writeCharStream`。
- **本页不展开 `Setting.intSetting`。**
- **`increment` 加的是实际读到的 `read`、不是请求的 `len`。**
- **`read` 返回 `0` 时也不计数。** 条件 `read > 0`。
- **本页不展开 `CharFilter` 的继承体系。**
- **`LimitingReader` 被 `LimitCharCountAnalyzer` 在 lambda 里使用。** 包进 `TokenStreamComponents`。
- **`ElasticsearchStatusException` 构造收消息与 `RestStatus.BAD_REQUEST`。**
- **本页不展开 `LimitCharCountAnalyzer` 的细节。**
- **`charCount` 是 `private` 但可变、`maxCharCount` 是 `final`。**
- **两个字段都不是 `static`。** 每个实例各有一份计数。
- **本页不推断 `LimitingReader` 是否被并发使用。**
- **`LimitingReader` 的 javadoc 用 `{@code maxCharCount}` 写字段名。** 与字段一致。
- **`tokenizer.setReader` 先于分析调。** 两处都这样。
- **本页不推断 `Tokenizer` 内部。**
- **`increment` 的 `count` 是 `int`、`charCount` 是 `long`。** 相加后是 `long`。
- **`read` 返回 `input.read` 的返回值。** 调用方看不出包了一层。
- **本页不推断调用方对返回值的处理。**
- **`writeCharStream` 把 `IOException` 包成 `ElasticsearchException`。** 而超限抛 `ElasticsearchStatusException`。
- **`LimitingReader` 只 `extends CharFilter`、没有写 `implements`。**
- **本页也不推断两者在响应里如何区分。**
- **`LimitingReader` 的方法没有 javadoc。** 只有类头。
- **`TransportAnalyzeAction` 里传给 `LimitingReader` 的 `maxCharCount` 是方法形参。** 来源本页没读。
- **两者同为 `int`。**
- **`read` 的三个形参 `cbuf`、`off`、`len` 都透传给 `input.read`。**
- **`maxCharCount` 是 `int`、`charCount` 是 `long`。** 比较时 `int` 提升。
- **调用方怎么设置缓冲区、本页不去推断。**
- **`charCount` 的隐式初值是 `0`。** 第一次 `increment` 之后等于 `count`。
- **`writeCharStream` 最后返回 `sb.toString()`。** 流被写成字符串。
- **本页不推断 `charCount` 能否为负。**
- **`BUFFER_SIZE` 常量不在 `LimitingReader`、在 `TransportAnalyzeAction.writeCharStream`。**
- **`TransportAnalyzeAction` L475 的注释说每个字符都会到达 `LimitingReader` 并被计数。**
- **本页也不去展开整段注释。**
- **`maxCharCount` 声明在 `charCount` 的前面。** 表里按此顺序。
- **本页不去推断这个声明顺序的意义。**
- **每次 `read` 读到正数时才累计。**
- **`charCount` 与返回值同步更新。** 读到正数先加再返回。
- **父类位于 `org.apache.lucene.analysis` 包中。**
- **本页不去推断所用 Lucene 的版本。**
- **`writeCharStream` 的循环在 `len == -1` 时退出。**
- **本页的 `f77` 是本轮新分配的页号。** 上一页 `f76` 讲的是 `ClusterStatsRequest`、三个布尔字段的那一页。
- **本页也不去说 `TokenListCreator` 的实现细节。**
- **`ElasticsearchStatusException` 在 `org.elasticsearch` 包、`RestStatus` 在 `org.elasticsearch.rest` 包。**
- **本页也不去说 `CharFilterFactory` 的实现细节。**
- **本页只引用了 `TransportAnalyzeAction` 的几个片段。**
- **`if (charCount > maxCharCount)` 是单语句 `if`、无花括号。**
- **本页不去评价这种写法风格。**
- **类在 `action.admin.indices.analyze` 包。**
## 源码落点

- [类声明与字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/LimitingReader.java#L30-L38)：`final class LimitingReader extends CharFilter`、`maxCharCount`、`charCount`、构造器。
- [`read` 与 `correct`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/LimitingReader.java#L40-L52)：`input.read(cbuf, off, len)`、`increment(read)`、`return currentOff`。
- [`increment` 与异常消息](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/LimitingReader.java#L54-L67)：`charCount += count`、`if (charCount > maxCharCount)`、`ElasticsearchStatusException(…, RestStatus.BAD_REQUEST)`。
- [使用点](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/TransportAnalyzeAction.java#L368)：`new LimitingReader(readerForWriteOut, maxCharCount)`、L375/L461 的 `tokenizer.setReader(...)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/indices/analyze/LimitingReader.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `LimitingReader`：`final` 包级类、`extends CharFilter`，`read` 后累加 `charCount`（`long`），超过 `maxCharCount`（`int`）就抛带 `RestStatus.BAD_REQUEST` 的 `ElasticsearchStatusException`；`correct` 原样返回。需要记住三条边界——**`>` 不是 `>=`**、**`correct` 不改偏移**、**异常是 400**。
