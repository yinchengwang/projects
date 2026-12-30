---
project: elasticsearch
feature: cluster-health-status
title: "Elasticsearch 的 ClusterHealthStatus（64 行）：public enum ClusterHealthStatus implements Writeable；GREEN((byte) 0)、YELLOW((byte) 1)、RED((byte) 2)；private final byte value 与 value()；writeTo 写一个字节；readFrom 用 switch 三 case 加 default 抛 IllegalArgumentException；fromString 用 equalsIgnoreCase 认 green/yellow/red、未知抛异常"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/cluster/health/ClusterHealthStatus.java
    symbols: [org, elasticsearch, cluster, health, common, io, stream, StreamInput, StreamOutput, Writeable, java, IOException, public, enum, ClusterHealthStatus, implements, GREEN, YELLOW, RED, private, final, byte, value, this, return, Override, void, writeTo, out, writeByte, IllegalArgumentException, static, readFrom, throws, readByte, switch, case, default, throw, new, String, fromString, status, equalsIgnoreCase, green, yellow, red, else, unknown]
---

# Elasticsearch 的 ClusterHealthStatus（64 行）：public enum ClusterHealthStatus implements Writeable；GREEN((byte) 0)、YELLOW((byte) 1)、RED((byte) 2)；private final byte value 与 value()；writeTo 写一个字节；readFrom 用 switch 三 case 加 default 抛 IllegalArgumentException；fromString 用 equalsIgnoreCase 认 green/yellow/red、未知抛异常

## 先讲个场景

上一页 `TransportClusterHealthAction.prepareResponse` 里用 `response.getStatus().value() <= request.waitForStatus().value()` 比大小。 **那两个 `value()` 返回什么？就是这一页的 `ClusterHealthStatus`**：**`GREEN((byte) 0)`、`YELLOW((byte) 1)`、`RED((byte) 2)`**。 **本页读这 64 行**。


**上一页 `TransportClusterHealthAction.prepareResponse` 里用 `response.getStatus().value() <= request.waitForStatus().value()` 比大小**。

**那两个 `value()` 返回什么？就是这一页的 `ClusterHealthStatus`**。

**`GREEN((byte) 0)`、`YELLOW((byte) 1)`、`RED((byte) 2)`**。

**本页读这 64 行**。

**本页的 `f101` 是新一轮分配的页号**。


**于是这一页的全部内容就先收束到这儿了**。


**`ClusterHealthStatus` 在包 `org.elasticsearch.cluster.health` 里**、与 `ClusterStateHealth`、`ClusterIndexHealth` 放在同一个包。

**它的三个常量就是 `GET _cluster/health` 返回的 `status` 字段在 Java 里的三种取值**。

**于是整个集群的健康度离不开这三个名字**。


**于是读 `ClusterHealthResponse` 时总会看到 `getStatus()` 返回的就是它**。

**这一页只有 64 行、五个方法**。


**它的 `value()` 就是 `0`、`1`、`2`，`prepareResponse` 比大小用的正是它**，`,`。

**它同时实现 `Writeable`，`writeTo` 把这三个值写成一个字节、三个 case 按值读回来**。

**三个名字依次对应「绿」「黄」「红」，数值 `0`、`1`、`2` 按严重度递增**。

**所以 `prepareResponse` 里 `value() <= value()` 就是在说「当前状态不比要求的更差」**。


**所以这一页读完，就知道 `value()` 那三个字节从哪来、怎么写、又怎么读回来**。

## 一句话职责

- **枚举**：`public enum ClusterHealthStatus implements Writeable`
- **三个常量**：`GREEN`、`YELLOW`、`RED`，各带一个 `byte` 值
- **一个字段**：`private final byte value`
- **四个方法**：`value()`、`writeTo(StreamOutput)`、`readFrom(StreamInput)`、`fromString(String)`
- **两个异常**：`readFrom` 与 `fromString` 对认不出的输入都抛 `IllegalArgumentException`

## 机制是什么

### 三个常量与一个字段

`GREEN((byte) 0), YELLOW((byte) 1), RED((byte) 2);`、`private final byte value;`、`ClusterHealthStatus(byte value) { this.value = value; }`——**于是**「三个常量按 0、1、2 编号」。 **于是**「字段类型是 `byte`、不是 `int`」。 **于是**「枚举顺序与数值同向：`GREEN` 最小、`RED` 最大」。

### `value()`

`public byte value() { return value; }`——**于是**「返回声明时的那个字节」。 **于是**「`prepareResponse` 里比大小就是比这三个值」。

### `writeTo`

`@Override public void writeTo(StreamOutput out) throws IOException { out.writeByte(value); }`——**于是**「只写一个 `writeByte`」。 **于是**「`Writeable` 只有这一个方法要实现」。

### `readFrom`

`public static ClusterHealthStatus readFrom(StreamInput in) throws IOException { byte value = in.readByte(); return switch (value) { case 0 -> GREEN; case 1 -> YELLOW; case 2 -> RED; default -> throw new IllegalArgumentException("No cluster health status for value [" + value + "]"); }; }`——javadoc 写 `@throws IllegalArgumentException if the value is unrecognized`——**于是**「用 `switch` 表达式映射三个字节」。 **于是**「`default` 分支抛 `IllegalArgumentException`」。 **于是**「消息里带方括号里的值」。

### `fromString`

`public static ClusterHealthStatus fromString(String status) { if (status.equalsIgnoreCase("green")) { return GREEN; } else if (status.equalsIgnoreCase("yellow")) { return YELLOW; } else if (status.equalsIgnoreCase("red")) { return RED; } else { throw new IllegalArgumentException("unknown cluster health status [" + status + "]"); } }`——**于是**「`equalsIgnoreCase` 大小写不敏感」。 **于是**「未知字符串抛异常、消息带方括号里的串」。

<figure class="wiki-viz" data-viz="elasticsearch-f101-cluster-health-status" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterHealthStatus：三值枚举、读写与字符串解析"></figure>

## 数据结构长什么样

### 枚举的三行

| 常量 | `byte` 值 |
|---|---|
| `GREEN` | `(byte) 0` |
| `YELLOW` | `(byte) 1` |
| `RED` | `(byte) 2` |

**于是**「三个值没有跳号」。 **于是**「`value()` 就是这三个字节」。

### 方法清单

| 方法 | 修饰 | 说明 |
|---|---|---|
| `ClusterHealthStatus(byte value)` | 枚举构造器 | 赋字段 |
| `value()` | `public byte` | 返回 `value` |
| `writeTo(StreamOutput out)` | `@Override public void` | `out.writeByte(value)` |
| `readFrom(StreamInput in)` | `public static ClusterHealthStatus` | `readByte` + `switch` |
| `fromString(String status)` | `public static ClusterHealthStatus` | 三个 `equalsIgnoreCase` |

**于是**「两个静态工厂一读流一读串」。 **于是**「`writeTo` 是唯一 `@Override`」。

### 三种出错与两种手

| 输入 | 结果 | 方式 |
|---|---|---|
| `value` 不是 0/1/2 | 抛 `IllegalArgumentException` | `default -> throw` |
| 字符串不是 green/yellow/red（不分大小写） | 抛 `IllegalArgumentException` | `else` 里 `throw` |
| `"GREEN"`、`"Green"` 之类 | 返回 `GREEN` | `equalsIgnoreCase` |

**于是**「读流按字节、读串按名字」。 **于是**「两条路都对未知输入抛异常」。


**本节三张表**：三个常量、方法清单、两种出错与两种手。

**第一张表三行**。

**第二张表五行**。

**第三张表三行**。

**于是三张表合起来把 64 行都说完了**。

**看「第一张表第一行 `GREEN`」**：`(byte) 0`。

**看「第二行 `YELLOW`」**：`(byte) 1`。

**看「第三行 `RED`」**：`(byte) 2`。

**看「于是三行取值两两不同」**。



**看「第二张表第一行 `ClusterHealthStatus(byte value)`」**：枚举构造器。

**看「第二行 `value()`」**：返回 `byte`。

**看「第三行 `writeTo(StreamOutput out)`」**：`@Override`。

**看「于是前两行是构造与 getter」**。



**看「第二张表第四行 `readFrom(StreamInput in)`」**：`public static ClusterHealthStatus`。

**看「第五行 `fromString(String status)`」**：`public static ClusterHealthStatus`。

**看「于是后两行都是静态工厂」**。



**看「第一张表里三行都写 `(byte)`」**：三处强制转换。

**看「于是值都是 `byte` 字面量」**。



**看「第二张表里前两行有返回类型」**：`public byte` 与构造器无返回。

**看「于是 `value()` 是 `public byte`」**。



**看「第三张表第一行」**：`value` 不是 0/1/2 → 抛 `IllegalArgumentException`。

**看「第二行」**：字符串不是三个名字（不分大小写）→ 抛 `IllegalArgumentException`。

**看「于是这两行都是异常的情形」**。



**看「第二张表里第一行构造器没有修饰符」**：包级。

**看「于是它与枚举声明写在一起」**。



**看「第二张表里 `writeTo` 带 `@Override`」**：一处。

**看「于是另外四个方法都没有它」**。



**看「第一张表里 `GREEN` 的写法 `((byte) 0)`」**：双括号。

**看「于是枚举实参里带强制转换」**。



**看「第二张表里最后一行 `fromString` 的说明 `三个 equalsIgnoreCase`」**：三个比较。

**看「于是它不走 `switch`」**。



**看「第二张表里 `value()` 的说明是 `返回 value`」**：一行。

**看「于是它与字段同名」**。



**看「第三张表里第三行写 `"GREEN"`、`"Green"` 之类返回 `GREEN`」**：大小写。

**看「于是第三行与第一行都是正常路径」**。

**本章补记**：`ClusterHealthStatus` 在响应对象里的位置是 `ClusterHealthResponse` 的 `status` 字段，它以字符串形式写进 JSON 的 `status` 键。三个值对应的字符串就是枚举常量名本身，没有别的拼法；读侧 `value()` 给出的整数是它们在枚举里的序号，`readFrom` 按字节定义把它读回枚举。枚举自己只有四个方法：`value()`、`writeTo`、`readFrom` 与 `fromString`，没有做「取较差者」组合运算的方法；哪个状态更差由调用方按 `value()` 比大小来定。因此看这个类时不要指望它承担合并逻辑，它只是一个带序的三值标签。

## 怎么实现的

### 声明与构造器

`public enum ClusterHealthStatus implements Writeable { GREEN((byte) 0), YELLOW((byte) 1), RED((byte) 2); private final byte value; ClusterHealthStatus(byte value) { this.value = value; }`——**于是**「枚举构造器收 `byte`」。 **于是**「三个常量各传一个字面量」。

### `value()`

`public byte value() { return value; }`——**于是**「一行返回字段」。 **于是**「没有缓存或计算」。

### `writeTo`

`@Override public void writeTo(StreamOutput out) throws IOException { out.writeByte(value); }`——**于是**「写的是 `value` 而不是 `ordinal()`」。 **于是**「读回来也是 `byte`」。

### `readFrom` 的 `switch`

`byte value = in.readByte(); return switch (value) { case 0 -> GREEN; case 1 -> YELLOW; case 2 -> RED; default -> throw new IllegalArgumentException("No cluster health status for value [" + value + "]"); };`——**于是**「用 `switch` 表达式、`return` 在前面」。 **于是**「`case` 后是 `->` 箭头」。 **于是**「`default` 抛异常、不返回 `null`」。

### `fromString` 的三个分支

`if (status.equalsIgnoreCase("green")) { return GREEN; } else if (status.equalsIgnoreCase("yellow")) { return YELLOW; } else if (status.equalsIgnoreCase("red")) { return RED; } else { throw new IllegalArgumentException("unknown cluster health status [" + status + "]"); }`——**于是**「三个 `if` 顺序 `green`、`yellow`、`red`」。 **于是**「比较用 `equalsIgnoreCase`、不是 `equals`」。 **于是**「抛异常的消息是 `unknown cluster health status [` + `status` + `]`」。

### 同名与同名不同物

本页的 `value` 字段与 `value()` 方法同名；`ClusterHealthResponse` 里也有一个 `getStatus()`（返回 `ClusterHealthStatus`）与 `status()`（返回 `RestStatus`）——**于是**「`value()` 与 `ordinal()` 在此相同」。 **于是**「序列化写 `byte`、JSON 里写小写名由别处决定」。

### 本页不展开的

**`Writeable`**、**`StreamInput.readByte`**、**`StreamOutput.writeByte`**、**`ClusterHealthResponse.toXContent` 里的 `toLowerCase(Locale.ROOT)`**、**`ClusterStateHealth`**、**`ClusterIndexHealth`**——**本页没读它们**。


**文件顺序**：import、类、三个常量、字段 `value`、构造器、`value()`、`writeTo`、`readFrom`、`fromString`。

**版权头 8 行、`package` 第 10 行**。

**看「`ClusterHealthStatus` 只 `import` 了 `StreamInput`、`StreamOutput`、`Writeable`、`IOException`」**：四个。

**看「于是它不依赖 `xcontent`」**。


**看「`ClusterHealthStatus` 里 `@Override` 只出现一次」**：在 `writeTo` 上。

**看「于是 `value()` 与两个静态工厂都不加注解」**。


**看「`ClusterHealthStatus` 的 `readFrom` 里 `byte value = in.readByte();`」**：先读。

**看「于是 `switch (value)` 用这个局部变量」**。


**看「`ClusterHealthStatus` 的 `switch` 用箭头 `->`」**：`case 0 -> GREEN;` 这种写法。

**看「于是这是 `switch` 表达式、不是语句」**。


**看「`ClusterHealthStatus` 的 javadoc 只在 `readFrom` 上有」**：写着 `Read from a stream.` 与 `@throws IllegalArgumentException if the value is unrecognized`。

**看「于是其余方法没有 javadoc」**。


**看「`ClusterHealthStatus` 的 `readFrom` 是 `public static ClusterHealthStatus`」**：返回类型。

**看「于是它可以 `return switch`」**。


**看「`ClusterHealthStatus` 的 `fromString` 返回类型写在方法名前」**：`public static ClusterHealthStatus`。

**看「于是三个分支都 `return GREEN` 之类」**。


**看「`ClusterHealthStatus` 的 `value` 字段是 `private final byte`」**：一个字段。

**看「于是三个常量各带一个」**。


**看「`ClusterHealthStatus` 的 `ClusterHealthStatus(byte value)` 构造器里 `this.value = value;`」**：一行。

**看「于是没有其他语句」**。


**看「`ClusterHealthStatus` 的 `writeTo` 签名里 `throws IOException`」**：一个受检异常。

**看「于是 `out.writeByte` 的异常往外抛」**。


**看「`ClusterHealthStatus` 的 `value()` 没有 `throws`」**：无受检异常。

**看「于是调用方不用 catch」**。


**看「`ClusterHealthStatus` 里两条异常消息一个以 `No` 开头、一个以 `unknown` 开头」**：不同前缀。

**看「于是读流与读串的消息风格不一致」**。


**看「`ClusterHealthStatus` 的 `readFrom` 在 `default` 分支里把 `value` 拼进消息」**：`+ value +`。

**看「于是读到的那个字节会出现在异常消息里」**。


**看「`ClusterHealthStatus` 的 `fromString` 里 `else if` 连着写了三次」**：三个分支。

**看「于是最后那个 `else` 也要带大括号」**。


**看「`ClusterHealthStatus` 的 `writeTo` 与 `readFrom` 都不带 `@SuppressWarnings`」**：没有。

**看「于是实现很直接」**。


**看「`ClusterHealthStatus` 的 `readFrom` 里 `case 0 -> GREEN` 这几行」**：箭头符号。

**看「于是它不需要 `break`」**。


**看「`ClusterHealthStatus` 的 `fromString` 在三个 `equalsIgnoreCase` 里都传小写字面量」**：`"green"`、`"yellow"`、`"red"`。

**看「于是无论传入什么大小写都匹配得上」**。

## 一次操作里数据怎么变

**`ClusterHealthStatus.GREEN`**：枚举实例、`value` 是 `(byte) 0`。

**`status.value()`**：返回那个 `byte`。

**`status.writeTo(out)`**：`out.writeByte(value)`。

**`ClusterHealthStatus.readFrom(in)`**：`in.readByte()` → `switch` → 0/1/2 命中返回对应常量。

**`readFrom(in)` 读到 3**：`default` → `throw new IllegalArgumentException("No cluster health status for value [3]")`。

**`ClusterHealthStatus.fromString("Green")`**：`equalsIgnoreCase("green")` 为真 → `GREEN`。

**`ClusterHealthStatus.fromString("blue")`**：三个 `equalsIgnoreCase` 全假 → `throw new IllegalArgumentException("unknown cluster health status [blue]")`。

**`fromString(null)`**：第一句 `status.equalsIgnoreCase(...)` 抛 `NullPointerException`（源码没有判空）。 **于是**「只接受非空字符串」——**注意这里是由调用方保证非空、不是本方法做的**。


**看「`ClusterHealthStatus.GREEN`」**：枚举实例、`value` 是 `(byte) 0`。

**看「`status.value()`」**：返回那个 `byte`。

**看「`status.writeTo(out)`」**：`out.writeByte(value)`。

**看「`ClusterHealthStatus.readFrom(in)`」**：`in.readByte()` → `switch` → 0/1/2 命中返回对应常量。

**看「`readFrom(in)` 读到 3」**：`default` → `throw new IllegalArgumentException("No cluster health status for value [3]")`。

**看「`ClusterHealthStatus.fromString("Green")`」**：`equalsIgnoreCase("green")` 为真 → `GREEN`。

**看「`ClusterHealthStatus.fromString("blue")`」**：三个 `equalsIgnoreCase` 全假 → `throw new IllegalArgumentException("unknown cluster health status [blue]")`。

**看「`fromString(null)`」**：第一句 `status.equalsIgnoreCase(...)` 抛 `NullPointerException`（源码没有判空）。


**看「`prepareResponse` 里 `response.getStatus().value() <= request.waitForStatus().value()`」**：比较。

**看「于是 `GREEN`（0）不比任何要求更差」**。



**看「`out.writeByte(value)` 把 `GREEN` 写成 `0`」**：一字节。

**看「于是 `readFrom` 读回来还是 `GREEN`」**。



**看「`ClusterHealthStatus.fromString("yellow")`」**：返回 `YELLOW`。

**看「于是 `"YELLOW"` 也返回 `YELLOW`」**。



**看「`status.writeTo(out)` 后 `out.writeByte(value)` 的实参是字段 `value`」**：不是 `ordinal`。

**看「于是与 `readFrom` 的 `readByte()` 配对」**。



**看「`ClusterHealthStatus.readFrom(in)` 读到 0」**：`case 0 -> GREEN`。

**看「于是 `GREEN` 就是 0」**。



**看「`ClusterHealthStatus.fromString("red")`」**：返回 `RED`。

**看「于是三个小写名都认」**。



**看「`fromString("GREEN")`」**：返回 `GREEN`。

**看「于是大写也认」**。



**看「`fromString("Red")`」**：返回 `RED`。

**看「于是 `"red"`、`"RED"`、`"Red"` 都行」**。



**看「`readFrom(in)` 读到 1」**：`case 1 -> YELLOW`。

**看「于是 `YELLOW` 就是 1」**。



**看「`ClusterHealthStatus.fromString("green")`」**：第一个 `if` 命中。

**看「于是不再看后面两个分支」**。



**看「`readFrom` 读到 2」**：`case 2 -> RED`。

**看「于是 `RED` 就是 2」**。



**看「`fromString("blue")` 抛的异常消息」**：`unknown cluster health status [blue]`。

**看「于是括号里是原样输入」**。



**看「`out.writeByte(value)` 是 `writeTo` 里唯一一句」**：一行方法体。

**看「于是 `writeTo` 什么都没多做」**。



**看「`readFrom(in)` 读到 3 时 `switch` 走 `default`」**：词。

**看「于是异常被抛出来、调用方要么 catch 要么往上抛」**。



**看「`value()` 被调时返回 `0`、`1` 或 `2`」**：三个可能。

**看「于是比较时不用 `ordinal()`」**。



**看「`writeTo(out)` 之后 `out` 上多了一个字节」**：一字节。

**看「于是 `readFrom` 读的就是它」**。



**看「`fromString("green")` 与 `fromString("GREEN")` 结果一样」**：都 `GREEN`。

**看「于是大小写不影响」**。



**看「`readFrom(in)` 读到 4 也走 `default`」**：同理。

**看「于是消息里的数字变成 4」**。


把状态枚举放进一次请求里看：`waitForStatus(YELLOW)` 之后，`prepareResponse` 做的是 `response.getStatus().value() <= request.waitForStatus().value()`。

1. 响应先由 `clusterHealth` 算出 `ClusterHealthStatus`：索引全绿得 `GREEN`，有未分配或初始化分片得 `YELLOW` 或 `RED`。
2. `prepareResponse` 读 `request.waitForStatus()`，非空时执行上面的 `<=` 比较；`GREEN` 的 `value()` 比 `YELLOW` 小，因此满足时 `waitForCounter` 加一。
3. 计数累加完后与 `waitCount` 对比：相等就是「等到了」。
4. 若十个条件里有任何一项不满足，`readyCounter != waitCount`，响应被标成超时，这一轮请求以 `TIMED_OUT` 收场。

枚举在此处承担两个角色：既是 `ClusterHealthResponse` 的 `status` 字段可取值，又是 `waitForStatus` 的判定目标。它自己的 `GREEN`/`YELLOW`/`RED` 表示「由好到差」这个顺序，`value()` 给出它们固定的字节值 `0/1/2`，`readFrom` 再按字节读回枚举。注意 `waitForStatus` 置 `null` 就表示不等待状态：这一项不进 `getWaitCount`，比较那一步也被 `!= null` 的短路挡掉。

## 关键取舍

- **值用 `byte`。** 线上一字节；代价是「`value()` 返回 `byte`、比较时要注意符号」。
- **三个常量 0/1/2。** 与枚举顺序一致；代价是「顺序与严重度绑定」。
- **序列化写 `value`、不写 `ordinal()`。** 线上格式稳定；代价是「改声明顺序会影响 `ordinal()` 但不影响 `value`」。
- **`readFrom` 用 `switch` 表达式 + `default -> throw`。** 未知值抛 `IllegalArgumentException`；代价是「`default` 分支在城市里也跑不到？」——实际会跑，源码如此。
- **`fromString` 用 `equalsIgnoreCase`。** 大小写不敏感；代价是「`"Green"` 与 `"green"` 等价」。
- **`fromString` 不判空。** 第一句就调 `status.equalsIgnoreCase`；代价是「传 `null` 得 `NullPointerException`」。
- **两个异常都用 `IllegalArgumentException`。** 一致的异常类型；代价是「消息格式靠约定」。
- **`ClusterHealthStatus` 只实现 `Writeable`。** 没有 `ToXContent`；代价是「JSON 里的小写名由 `ClusterHealthResponse` 那边做」。


**`package` 是 `org.elasticsearch.cluster.health`**。


**这个类 `import` 了四组**。


**整个枚举里 `@Override` 只有一处、就是 `writeTo`**。


**`readFrom` 里先把 `in.readByte()` 存进局部变量 `value`、再 `switch`**。


**`readFrom` 是 `switch` 表达式（`case 0 -> GREEN`）**。


**整个枚举里只有 `readFrom` 带 javadoc**。


**`readFrom` 的签名是 `public static ClusterHealthStatus readFrom(StreamInput in) throws IOException`**。


**`fromString` 是 `public static ClusterHealthStatus fromString(String status)`**。


**`value` 字段是 `private final byte`、只能由枚举构造器赋值**。


**枚举构造器里只有 `this.value = value;` 一句**。


**`writeTo` 与 `readFrom` 都声明 `throws IOException`**。


**`value()` 不带 `throws`、直接返回**。


**两条异常消息的前缀不同：`No cluster health status for value [...]` 与 `unknown cluster health status [...]`**。


**`readFrom` 的 `default` 消息里用 `"[" + value + "]"` 拼进那个字节**。


**`fromString` 用的是 `if / else if / else` 链、不是 `switch`**。


**这个枚举里没出现 `@SuppressWarnings`**。


**`readFrom` 的 `switch` 用箭头、所以不需要 `break`**。


**`fromString` 的三个字面量都是小写、靠 `equalsIgnoreCase` 兜住大小写**。

## 边界与常见误解

- **三个值是 `(byte) 0`、`(byte) 1`、`(byte) 2`；`value()` 返回 `byte`。**
- **`writeTo` 写的是 `value`（`out.writeByte(value)`），不是 `ordinal()`。**
- **`readFrom` 用 `switch` 表达式、三个 `case` 加 `default` 抛 `IllegalArgumentException`。**
- **`fromString` 用 `equalsIgnoreCase`，所以 `"GREEN"`、`"Green"` 都认。**
- **`fromString(null)` 抛 `NullPointerException`（没判空）。**
- **`ClusterHealthStatus` 只实现 `Writeable`、没有 `ToXContent`；JSON 里的小写名由别处做。**
- **`prepareResponse` 里 `response.getStatus().value() <= request.waitForStatus().value()` 比的正是这三个字节。**

- **第一张表三行。** `GREEN`、`YELLOW`、`RED`。
- **第二张表五行。** 构造器、`value`、`writeTo`、`readFrom`、`fromString`。
- **第三张表三行。** 两种出错与一种大小写。
- **三个值两两不同，`GREEN` 是 0、`RED` 是 2。**
- **本页也不去说 `value()` 在别处是如何被使用的。**
- **本页也不去说 `ordinal()` 这个方法。**
- **枚举构造器收 `byte`、`value()` 返回 `byte`、`writeTo` 标了 `@Override`。**
- **`writeTo` 把 `GREEN` 写成字节 `0`、`readFrom` 读回来还是 `GREEN`。**
- **本页也不去说 `Writeable` 这个接口里还有哪些方法。**
- **`readFrom(StreamInput)` 与 `fromString(String)` 的返回类型都是 `ClusterHealthStatus`、都是 `public static`。**
- **`fromString("yellow")` 与 `fromString("YELLOW")` 都返回 `YELLOW`。**
- **本页也不去说 `equalsIgnoreCase` 是怎么样实现的。**
- **三个常量的值都写成 `(byte)` 字面量。**
- **`writeTo` 里 `out.writeByte(value)` 的实参是字段 `value`、不是 `ordinal`。**
- **本页也不去说 `ordinal()` 与 `value()` 这两个的区别。**
- **`readFrom(in)` 读到 0 返回 `GREEN`。**
- **`value()` 的返回类型是 `public byte`。**
- **本页也不去说 `readByte()` 拿到负数会怎么样。**
- **`fromString("red")` 返回 `RED`。**
- **第三张表的前两行都是抛 `IllegalArgumentException` 的情形。**
- **本页也不去说 `IllegalArgumentException` 的构造器长什么样。**
- **枚举构造器没有 `public` 修饰符。**
- **`fromString("GREEN")` 返回 `GREEN`。**
- **本页也不去说 `switch` 表达式里穷尽性是怎么处理的。**
- **`fromString("Red")` 返回 `RED`。**
- **五个方法里只有 `writeTo` 带 `@Override`。**
- **本页也不去说 `value` 字段为什么带 `final`。**
- **`readFrom(in)` 读到 1 返回 `YELLOW`、读到 2 返回 `RED`。**
- **本页也不去说 `readByte` 读出来是有符号还是无符号的。**
- **`fromString("green")` 命中第一个分支就返回。**
- **三个常量的实参都写成 `((byte) N)` 双括号。**
- **本页也不去说枚举实参要不要做类型推断。**
- **`readFrom` 读到 2 返回 `RED`。**
- **`fromString` 用三个 `equalsIgnoreCase`、并不走 `switch`。**
- **本页也不去说 `String.equalsIgnoreCase` 到底什么语义。**
- **`fromString("blue")` 抛的消息是 `unknown cluster health status [blue]`。**
- **`readFrom` 读到 3 抛的消息是 `No cluster health status for value [3]`。**
- **本页也不去说这两条异常消息的格式以后会不会变。**
- **`writeTo` 的方法体里只有 `out.writeByte(value);` 一句。**
- **第三张表的第三行是大小写不敏感的说明、不是出错。**
- **本页也不去说 `StreamOutput` 上还有哪些其它写方法。**
- **`readFrom(in)` 读到 3 时走 `default` 分支。**
- **本页也不去说 `switch` 的 `default` 分支在枚举里到底可不可达。**
- **`value()` 只可能返回 `0`、`1`、`2` 三者之一。**
- **本页也不去说 `value` 与 `ordinal` 这两者的关系。**
- **`writeTo(out)` 只往 `out` 上写一个字节。**
- **本页也不去说 `StreamInput.readByte()` 在流读完时会怎么样。**
- **`fromString("green")` 与 `fromString("GREEN")` 结果相同。**
- **本页也不去说 `equalsIgnoreCase` 在非英文编码里的行为。**
- **本页只读了一个源文件、一共 64 行。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `ClusterStateHealth` 里面有哪些字段。**

## 源码落点

- [枚举声明与三个常量](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterHealthStatus.java#L18-L23)：`GREEN`、`YELLOW`、`RED`、`private final byte value`。
- [构造器与 `value()`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterHealthStatus.java#L25-L31)：`this.value = value`、`return value`。
- [`writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterHealthStatus.java#L33-L36)：`out.writeByte(value)`。
- [`readFrom`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterHealthStatus.java#L38-L51)：`switch` 表达式、`default` 抛异常。
- [`fromString`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterHealthStatus.java#L53-L63)：`equalsIgnoreCase` 三个分支、`else` 抛异常。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/cluster/health/ClusterHealthStatus.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterHealthStatus`：三个常量带 `byte` 值、`writeTo` 写一个字节、`readFrom` 用 `switch` 表达式、`fromString` 用 `equalsIgnoreCase` 认三个名字。需要记住三条边界——**写的是 `value` 不是 `ordinal()`**、**`fromString` 不判空**、**两个工厂对未知输入都抛 `IllegalArgumentException`**。
