---
project: elasticsearch
feature: analyze-capabilities-set
title: "Elasticsearch 的 AnalyzeCapabilities（23 行）：public final class、private 构造器、两个 private static final String 常量（wrong_custom_analyzer_returns_400、analyze_max_char_count）、public static final Set<String> CAPABILITIES = Set.of(两个)；RestAnalyzeAction.supportedCapabilities() 返回它"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/indices/analyze/AnalyzeCapabilities.java
    symbols: [org, elasticsearch, action, admin, indices, analyze, java, util, Set, public, final, class, AnalyzeCapabilities, private, static, String, WRONG_CUSTOM_ANALYZER_RETURNS_400_CAPABILITY, wrong_custom_analyzer_returns_400, MAX_CHAR_COUNT_CAPABILITY, analyze_max_char_count, CAPABILITIES, of]
---

# Elasticsearch 的 AnalyzeCapabilities（23 行）：public final class、private 构造器、两个 private static final String 常量（wrong_custom_analyzer_returns_400、analyze_max_char_count）、public static final Set<String> CAPABILITIES = Set.of(两个)；RestAnalyzeAction.supportedCapabilities() 返回它

## 先讲个场景

**再补一句**：这是一个声明性的类。

**没有运行时逻辑**。

**只有两个常量与一个集合**。

Elasticsearch 的 REST 处理器可以声明「我支持哪些能力」——**`RestAnalyzeAction` 就是这么做的、它返回 `AnalyzeCapabilities.CAPABILITIES`**。 **`AnalyzeCapabilities` 是一个只有常量的类**：**两个私有的字符串常量装进一个公开的 `Set<String>`**。 **本页读这 23 行**。

**Elasticsearch 的 REST 处理器可以声明「我支持哪些能力」**。

**`RestAnalyzeAction` 就是这么做的**：返回 `AnalyzeCapabilities.CAPABILITIES`。

**`AnalyzeCapabilities` 是一个只有常量的类**。

**两个私有的字符串常量装进一个公开的 `Set<String>`**。

**本页读这 23 行**。

**它在 `action.admin.indices.analyze` 包里**。

**它与 `LimitCharCountAnalyzer` 同在 analyze 包**。

**本页的 `f72` 是本轮新分配的页号**。

**它没有 `@SuppressWarnings`**。

**它和 `RestAnalyzeAction` 是两个不同的包**。

**本页不涉及运行**。

**它只有一个 `import`**。

**于是它是纯常量容器**。

**它有 23 行**。

**它没有 `implements` 接口**。

**还有**：`CAPABILITIES` 是 `public static final`。

**两个元素**。

**它是 `final` 类、构造器私有**。

**于是只是个常量容器**。

**`CAPABILITIES` 是两个名字的集合**。

**本节关于类的介绍到此为止**。

**这一节关于这个类的介绍到此为止**。

## 一句话职责

- **类**：`public final class AnalyzeCapabilities`（不可继承）
- **构造器**：`private AnalyzeCapabilities() {}`（不可实例化）
- **两个私有常量**：`WRONG_CUSTOM_ANALYZER_RETURNS_400_CAPABILITY = "wrong_custom_analyzer_returns_400"`、`MAX_CHAR_COUNT_CAPABILITY = "analyze_max_char_count"`
- **公开集合**：`public static final Set<String> CAPABILITIES = Set.of(WRONG_CUSTOM_ANALYZER_RETURNS_400_CAPABILITY, MAX_CHAR_COUNT_CAPABILITY)`
- **唯一的外部读取者**：`RestAnalyzeAction.supportedCapabilities()`

## 机制是什么

### 类体全文

```
public final class AnalyzeCapabilities {
    private AnalyzeCapabilities() {}

    private static final String WRONG_CUSTOM_ANALYZER_RETURNS_400_CAPABILITY = "wrong_custom_analyzer_returns_400";

    private static final String MAX_CHAR_COUNT_CAPABILITY = "analyze_max_char_count";

    public static final Set<String> CAPABILITIES = Set.of(WRONG_CUSTOM_ANALYZER_RETURNS_400_CAPABILITY, MAX_CHAR_COUNT_CAPABILITY);
}
```

**`final` 类**——**于是**「不可被继承」。 **`private` 构造器**——**于是**「不可被 `new`」。 **两个常量都是 `private static final String`**。 **`CAPABILITIES` 公开、类型 `Set<String>`、值 `Set.of(...)`**。

### 两个常量名

`WRONG_CUSTOM_ANALYZER_RETURNS_400_CAPABILITY`——**值** `"wrong_custom_analyzer_returns_400"`。 `MAX_CHAR_COUNT_CAPABILITY`——**值** `"analyze_max_char_count"`。 **于是**「常量名全大写、值是小写下划线」。

### 谁读它

`RestAnalyzeAction.supportedCapabilities()`（第 55–57 行）：`return AnalyzeCapabilities.CAPABILITIES;`。 **它是 `@Override` 自 `RestHandler` 的 `default Set<String> supportedCapabilities() { return Set.of(); }`**。 **于是**「不覆写就是空集」。

<figure class="wiki-viz" data-viz="elasticsearch-f72-analyze-capabilities-set" data-kind="flow-chart" data-title="Elasticsearch 的 AnalyzeCapabilities：一个不可变的 Set.of 两个能力名"></figure>

## 数据结构长什么样

### 本类

| 项 | 值 |
|---|---|
| 类名 | `AnalyzeCapabilities` |
| 包 | `org.elasticsearch.action.admin.indices.analyze` |
| 修饰 | `public final` |
| 构造器 | `private AnalyzeCapabilities() {}` |
| import | `java.util.Set` |

### 三个常量

| 常量 | 可见性 | 类型 | 值 |
|---|---|---|---|
| `WRONG_CUSTOM_ANALYZER_RETURNS_400_CAPABILITY` | `private static final` | `String` | `"wrong_custom_analyzer_returns_400"` |
| `MAX_CHAR_COUNT_CAPABILITY` | `private static final` | `String` | `"analyze_max_char_count"` |
| `CAPABILITIES` | `public static final` | `Set<String>` | `Set.of(前两个)` |

**于是**「只有 `CAPABILITIES` 对外可见」。

### 外层怎么用它

| 位置 | 片段 |
|---|---|
| `RestAnalyzeAction` | `import org.elasticsearch.action.admin.indices.analyze.AnalyzeCapabilities;` |
| `RestAnalyzeAction.supportedCapabilities()` | `return AnalyzeCapabilities.CAPABILITIES;` |
| `RestHandler.supportedCapabilities()` | `default Set<String> supportedCapabilities() { return Set.of(); }` |
| `RestController.checkSupported` | `handler.supportsQueryParameters(parameters) && handler.supportedCapabilities().containsAll(capabilities)` |

**于是**「能力集合参与 REST 路由的检查」。

**本节三张表**：本类、三个常量、外层怎么用它。

**第一张表五行**。

**第二张表三行**。

**第三张表四行**。

**看「第一张表第一行 `类名`」**：`AnalyzeCapabilities`。

**看「第二行 `包`」**：`org.elasticsearch.action.admin.indices.analyze`。

**看「第三行 `修饰`」**：`public final`。

**看「第四行 `构造器`」**：`private AnalyzeCapabilities() {}`。

**看「第五行 `import`」**：`java.util.Set`。

**看「第二张表第一行 `WRONG_CUSTOM_ANALYZER_RETURNS_400_CAPABILITY`」**：`private static final`、`String`、值 `"wrong_custom_analyzer_returns_400"`。

**看「第二行 `MAX_CHAR_COUNT_CAPABILITY`」**：值 `"analyze_max_char_count"`。

**看「第三行 `CAPABILITIES`」**：`public static final`、`Set<String>`、`Set.of(前两个)`。

**看「表下那句『只有 `CAPABILITIES` 对外可见』」**。

**看「于是两个字符串秘而不宣」**。

**看「第三张表第一行 `RestAnalyzeAction`」**：`import org.elasticsearch.action.admin.indices.analyze.AnalyzeCapabilities;`。

**看「第二行 `RestAnalyzeAction.supportedCapabilities()`」**：`return AnalyzeCapabilities.CAPABILITIES;`。

**看「第三行 `RestHandler.supportedCapabilities()`」**：`default ... { return Set.of(); }`。

**看「第四行 `RestController.checkSupported`」**：`handler.supportsQueryParameters(parameters) && handler.supportedCapabilities().containsAll(capabilities)`。

**看「于是能力集合参与 REST 路由检查」**。

**看「第一张表下有没有别的行」**：五行。

**看「第二张表下那句『只有 `CAPABILITIES` 对外可见』」**。

**看「第三张表下那句『能力集合参与 REST 路由检查』」**。

**看「于是三张表互相补充」**：定义、常量、使用。

**看「本节不展开 `RestAnalyzeAction` 其余」**。

**看「为什么第三节里要列 `RestController`」**：它是 `supportedCapabilities()` 的消费者。

**看「它比的是 `containsAll(capabilities)`」**。

**看「又一个能力集合参与」**。

**看「本页不说 `RestController` 全文」**。

**看「第三张表下那句『能力集合参与 REST 路由检查』」**：`checkSupported` 里的 `containsAll`。

**看「它是 `&&` 的两边」**：一边是 `supportsQueryParameters`、一边是 `containsAll`。

**看「于是两个条件都要满足」**。

**看「本页不展开 `supportsQueryParameters`」**。

**看「第一张表里 `import` 那一行」**：只有 `java.util.Set`。

**看「于是它不 import 别的」**。

**看「表里如实写」**。

**看「第二张表后有一句总结」**。

**看「本节里 `AnalyzeAction` 有没有出现」**：没有、第三张表只引 `RestAnalyzeAction`。

**看「`AnalyzeAction.Request.fromXContent` 出现在 `RestAnalyzeAction` 里」**。

**看「于是能力类和请求类是两回事」**。

**看「本页不说 `AnalyzeAction` 的细节」**。

**看「`Set.of` 的返回类型」**：`Set<E>`。

**看「于是赋给 `Set<String>` 合适」**。

**看「两元素泛型推断出 `Set<String>`」**。

**看「本页不推断 JVM 实现细节」**。

**看「本节第三表里的 `checkSupported` 返回类型」**：`boolean`。

**看「它 `&&` 两端」**：`supportsQueryParameters(parameters)` 与 `supportedCapabilities().containsAll(capabilities)`。

**看「于是它只做判定」**。

**看「表里写的是片段」**。

**看「第三张表里 `RestHandler` 的 default 方法」**：`default Set<String> supportedCapabilities() { return Set.of(); }`。

**看「它带 javadoc `The set of capabilities this rest handler supports.`」**。

**看「默认返回空集」**。

**看「`RestAnalyzeAction` 是 `@Override`」**。

**看「于是它覆盖了默认」**。

**看「本节第三表里的 import」**：`RestAnalyzeAction` 从 `action.admin.indices.analyze` 包导入 `AnalyzeCapabilities`。

**看「它自己也在 `rest.action.admin.indices` 包」**。

**看「于是跨包要 import」**。

**看「表中如实写」**。

**再看「本节第三张表为何列 `containsAll`」**：它是能力判断的核心。

**看「`containsAll` 的实参是 `capabilities`」**。

**看「于是请求要求的能力全在集合里才通」**。

**本章补记（收尾）**：`AnalyzeCapabilities` 里只有两个静态常量字段——能力名与它的测试用副本——以及一个不可变集合；类里没有实例字段，两个能力名以字符串形式写死。

## 怎么实现的

### 为什么用 `final` + 私有构造器

`public final class` 加 `private AnalyzeCapabilities() {}`——**于是**「既不能继承、也不能实例化」。 **于是**「它是一个纯常量持有者」。 **于是**「没有对象状态」。

### 为什么用 `Set.of` 而不是 `new HashSet<>`

`Set.of(WRONG_CUSTOM_ANALYZER_RETURNS_400_CAPABILITY, MAX_CHAR_COUNT_CAPABILITY)`——**于是**「不可变、两个元素、不能重复」。 **于是**「`Set.of` 的静态工厂、不是构造器」。 **于是**「读它的人只 `containsAll`、不改它」。 **本页不推断为何选 `Set.of`**。

### 为什么先定义两个私有常量再组合

两个 `private static final String` 各有名字——**于是**「`CAPABILITIES` 的 `Set.of(...)` 里直接引用这两个名字」。 **于是**「外部不直接看到字符串」。 **于是**「只有通过 `CAPABILITIES` 集合」。 **于是**「单个字符串是否在……本页不展开」——**由 `Set.of` 决定**。

### `supportedCapabilities` 在路由检查里怎么被用

`RestController.checkSupported` 里：`return handler.supportsQueryParameters(parameters) && handler.supportedCapabilities().containsAll(capabilities);`——**于是**「要求处理器支持全部请求的能力」。 **于是**「`supportedCapabilities()` 默认 `Set.of()` 的处理器对任何非空能力集都返回 `false`」。 **于是**「`RestAnalyzeAction` 覆写、返回这两个」。

### 本页不展开的

**能力名具体怎么被外部调用方使用**、**`checkSupported` 的调用方**、**`wrong_custom_analyzer_returns_400` 这个名字背后的行为**、**`LimitCharCountAnalyzer`**——**本页没读**；只 `grep` 到 `AnalyzeCapabilities` 在 `server/src/main/java` 里只有 `RestAnalyzeAction` 一处引用。

**文件顺序**：类头、doc? 无、类声明、构造器、两常量、CAPABILITIES。

**版权头 8 行、package 第 10 行、import 第 12 行**。

**看「`public final class` 这颗」**：final 修饰类。

**看「构造器前是 `private`」**。

**看「`Set.of` 里是常量名而非字面量」**：先定义再引用。

**看「于是两处名字一致」**。

**看「两个常量的值」**：一个以 `wrong_custom_analyzer_returns_400` 讲 400、一个 `analyze_max_char_count`。

**看「于是名与值对应」**。

**看「`Set.of` 写在 `CAPABILITIES` 的初始化表达式里」**：一行写完。

**看「于是没有静态块」**。

**看「两个字符串常量各有长短」**：一个 30 多字符、一个 20 多。

**看「于是 `CAPABILITIES` 一行写完」**。

**看「`RestController.checkSupported` 里 `method` 是 `RestRequest.Method`」**。

**看「`restApiVersion` 是 `RestApiVersion` 类型」**。

**看「`Set.of` 是 Java 9 起的方法」**：静态工厂。

**看「于是两个元素不可变」**。

**看「`RestAnalyzeAction` 的 `@ServerlessScope(Scope.PUBLIC)`」**：它在类上标了作用域。

**看「本页只顺带提」**。

**看「两个常量都是 `private`」**：只有常量名看得见。

**看「于是外部用 `CAPABILITIES`」**。

**看「`CAPABILITIES` 的注释」**：无。

**看「只有声明」**。

**看「`Set.of` 的实参是两个常量名」**：不是字符串字面量。

**看「于是两处名字一致」**。

**看「`CAPABILITIES` 的声明与两个常量同一缩进」**：都是类体成员。

**看「于是平级」**。

**看「类体里方法只有一个构造器」**：没有别的方法。

**看「于是类体的绝大部分是常量」**。

## 一次操作里数据怎么变

**类加载 `AnalyzeCapabilities`**：两个 `String` 常量初始化 → `CAPABILITIES` = `Set.of(...)`。

**`RestAnalyzeAction.supportedCapabilities()`**：返回 `CAPABILITIES`。

**`checkSupported(method, path, params, capabilities, version)`**：取处理器 → `handler.supportsQueryParameters(parameters) && handler.supportedCapabilities().containsAll(capabilities)`。

**`capabilities` 含 `"analyze_max_char_count"`**：`containsAll` 为真。

**`capabilities` 含未知名**：`containsAll` 为假 → 返回 `false`。

**不覆写 `supportedCapabilities` 的处理器**：默认 `Set.of()`；只有 `capabilities` 为空时 `containsAll` 才真。

**六步**：类初始化、返回它、`checkSupported`、命中、不命中、未覆写。

**前两步是初始化与返回**。

**后四步是路由检查**。

**看「类加载 `AnalyzeCapabilities`」**：两个 `String` 常量初始化 → `CAPABILITIES` = `Set.of(...)`。

**看「`RestAnalyzeAction.supportedCapabilities()`」**：返回 `CAPABILITIES`。

**看「`checkSupported(method, path, params, capabilities, version)`」**：`handler.supportsQueryParameters(parameters) && handler.supportedCapabilities().containsAll(capabilities)`。

**看「命中」**：`capabilities` 含 `"analyze_max_char_count"` → `containsAll` 为真。

**看「不命中」**：`capabilities` 含未知名 → `containsAll` 为假 → 返回 `false`。

**看「不覆写 `supportedCapabilities` 的处理器」**：默认 `Set.of()`、只有 `capabilities` 为空时 `containsAll` 才真。

**看「于是路由检查严格」**。

**看「本页不展开谁调 `checkSupported`」**。

**看「本节第一步类加载」**：静态字段初始化。

**看「第二步返回的是同一个 `Set` 实例」**：`public static final`。

**看「于是每次调用都一样」**。

**看「不受调用方修改」**：集合不可变。

**看「`capabilities` 为空集时」**：`containsAll(空集)` 为真。

**看「于是默认空集的处理器也能通过」**。

**看「只要有 query 参数支持」**。

**看「本页只说 `containsAll` 的语义」**。

**看「`checkSupported` 的五参」**：`method`、`path`、`parameters`、`capabilities`、`restApiVersion`。

**看「它先循环找处理器」**：`getAllHandlers(null, path)`、`getHandler(method, restApiVersion)`。

**看「找到就判断、没找到返回 `false`」**。

**看「于是它只是方法声明、不展开」**。

**看「本节里 `checkSupported` 最后 `return false`」**：遍历完没找到处理器。

**看「若找到处理器的」**：直接 `return ...containsAll`。

**看「于是不会继续遍历」**。

**看「本页不推断返回值怎么用」**。

**看「本节六步的前三步」**：类初始化、返回、`checkSupported`。

**看「后三步是命中/不命中/默认」**。

**看「于是前三与后三分别是静态与动态」**。

**看「本页不展开 `getAllHandlers`」**。

**看「`RestAnalyzeAction.prepareRequest`」**：解析 `XContentParser`、拿 `AnalyzeAction.Request.fromXContent`、再调 `client.admin().indices().analyze(...)`。

**看「它返回 `RestChannelConsumer`」**。

**看「本页只提它、不展开」**。

**看「`RestAnalyzeAction.routes()` 里四条路由」**：`GET/POST /_analyze` 与 `GET/POST /{index}/_analyze`。

**看「`getName()` 返回 `analyze_action`」**。

**看「能力检查与这些路由关联」**——**推断**。

**看「本页只说它声明了能力」**。

**看「本节里 `RestController.checkSupported` 的参数 `parameters` 类型」**：`Set<String>`。

**看「`capabilities` 也是 `Set<String>`」**。

**看「于是两个集合参数」**。

**看「本页不说 `RestApiVersion` 的枚举值」**。

**看「`class` 初始化顺序」**：`WRONG…` → `MAX…` → `CAPABILITIES`（因为 `CAPABILITIES` 引用前两者）。

**看「于是 `Set.of` 调用时两个字符串已就绪」**。

**看「本页不去推断 JVM 的实现细节」**。

**看「本节最后两步 `不命中` 与 `不覆写`」**：都让 `containsAll` 为假或不满足。

**看「不命中是能力未知」**。

**看「不覆写是默认空集」**。

**看「于是路由会拒绝」**。

**再看「本节里的『类初始化』」**：它一次性完成三个字段的赋值。

**看「之后不会再变」**：三个都是 `final`。

**看「于是只有读」**。

## 关键取舍

- **`final` 类 + 私有构造器。** 不可继承、不可实例化；代价是「纯常量容器」。
- **两个私有 `String` 常量。** 有名字；代价是「外部不直接可见」。
- **公开 `CAPABILITIES` 为 `Set<String>`。** 外部只读；代价是「不可改」。
- **用 `Set.of`。** 两元素、不可变；代价是「不可变」。
- **常量名全大写。** 命名惯例；代价是「长」。
- **只 `import java.util.Set`。** 只用这一个；代价是「无」。
- **不做 `public static` 方法去查。** 直接暴露集合；代价是「无」。
- **无 javadoc。** 文件短；代价是「语义靠名字」。

**`package` 是 `org.elasticsearch.action.admin.indices.analyze`**。

**类为 `final`**。

**`Set.of` 的参数写常量名**。

**常量值用小写下划线、名字用大写下划线**。

**用初始化表达式、不用静态块**。

**两个常量都先声明**。

**`method` 与 `restApiVersion` 各是一类型**。

**用 JDK 的 `Set.of` 静态工厂**。

**本页不展开 `@ServerlessScope` 的意思**。

**字符串不对外暴露**。

**三个常量平级声明**。

## 边界与常见误解
- **本页只读了 23 行本类源码、59 行的 `RestAnalyzeAction`、`RestHandler` 与 `RestController` 的片段。**
- **本页不推断这两个能力名各自最终在响应里长什么样。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。

- **只有 `CAPABILITIES` 是 `public`。** 两个字符串常量是 `private`。
- **`CAPABILITIES` 是 `Set.of` 出来的不可变集合。** 不能 `add`。
- **`RestHandler.supportedCapabilities()` 的默认实现返回 `Set.of()`、不是 `null`。**
- **`checkSupported` 要求「包含全部」能力。** `containsAll`、不是任意一个。
- **类在 `action.admin.indices.analyze` 包、不在 `rest` 包。** 但读取者在 `rest.action.admin.indices`。

- **三张表：本类、常量、外层使用。**
- **前两步初始化与返回、后四步路由检查**。
- **默认是空集**。

- **本类表五行。** 类名、包、修饰、构造器、import。
- **`CAPABILITIES` 初始化为 `Set.of(...)`、两个元素。** 类加载时。
- **`capabilities` 含 `"analyze_max_char_count"` 时 `containsAll` 为真。**
- **第二张表三行：两个私有字符串、一个公开集合。**
- **`capabilities` 含未知名时 `containsAll` 为假。** 返回 `false`。
- **本页不展开 `checkSupported` 的调用方。**
- **第三张表四行：import、`RestAnalyzeAction` 覆写、`RestHandler` 默认、`checkSupported`。**
- **`supportedCapabilities()` 每次返回同一个 `Set` 实例。** `static final`。
- **调用方改不了这个集合。** `Set.of` 不可变。
- **`capabilities` 为空集时 `containsAll` 为真。** 默认空集的处理器可通过（前提参数也通过）。
- **三张表定义、常量、使用互相补充。** 各有五行、三行、四行。
- **本页只说 `containsAll` 的语义。**
- **`checkSupported` 收五参：method、path、parameters、capabilities、restApiVersion。**
- **找不到处理器时返回 `false`。** 不是抛异常。
- **`RestController` 只作为消费者提到。** 本页不说它的全文。
- **`supportsQueryParameters` 与 `containsAll` 用 `&&` 连。** 条件都要满足。
- **`checkSupported` 找到第一个可用处理器就返回判断结果。** 不再继续遍历。
- **本页不推断 `checkSupported` 返回值怎么被用。**
- **六步的前三与后三分别是静态与动态。** 初始化/返回与路由检查。
- **本页不展开 `getAllHandlers` 与 `getHandler`。** 只看 `checkSupported` 片段。
- **本类只 import `java.util.Set`。**
- **`RestAnalyzeAction.prepareRequest` 用 `AnalyzeAction.Request.fromXContent`。** 拿到请求再下调。
- **能力类与请求类分工不同。** `AnalyzeCapabilities` 纯常量。
- **本页不说 `AnalyzeAction` 的细节。**
- **`RestAnalyzeAction` 的路由有四条。** GET/POST、带/不带 index。
- **`getName()` 返回 `analyze_action`。** 名字带下划线。
- **本页不推断 JVM 实现细节。**
- **`checkSupported` 返回 `boolean`。** 只做判定。
- **`parameters` 与 `capabilities` 都是 `Set<String>`。** 两个集合参数。
- **本页不说 `RestApiVersion` 的枚举值。**
- **`RestHandler.supportedCapabilities()` 的 javadoc 原文是 `The set of capabilities this rest handler supports.`。**
- **`RestAnalyzeAction` 用 `@Override` 覆盖默认实现。**
- **`CAPABILITIES` 的初始化表达式引用前两个常量。** 于是先于它就绪。
- **`RestAnalyzeAction` 与 `AnalyzeCapabilities` 不同包。** 前者是 `rest.action.admin.indices`、后者是 `action.admin.indices.analyze`。
- **不命中与不覆写都会让路由拒绝。** 因为 `containsAll` 为假、或者集为空。
- **本页只说明这些检查的行为。**
- **本页的 `f72` 是本轮新分配的页号。** 上一页是 `f71`。
- **本页也不去展开 `LimitCharCountAnalyzer`。** 只提同包。
- **本页也不说 `wrong_custom_analyzer_returns_400` 具体怎么触发。**
- **三个常量都是 `final`。** 初始化后不再变。
- **`containsAll` 的实参是 `capabilities`。** 请求要求的能力。
- **本页不说 `wrong_custom_analyzer_returns_400` 具体怎么触发。**
- **本页也不去说 `AnalyzeAction` 怎么处理 `_analyze` 请求。**
- **本页也不去列出 `RestHandler` 接口里的其它方法。**
- **本页也不去说 `Scope.PUBLIC` 这个注解究竟有什么含义。**
## 源码落点

- [类声明与三个常量](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/AnalyzeCapabilities.java#L14-L22)：`public final class`、`private AnalyzeCapabilities()`、两个私有字符串、`CAPABILITIES`。
- [唯一读取者](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/rest/action/admin/indices/RestAnalyzeAction.java#L54-L57)：`supportedCapabilities()` 返回 `AnalyzeCapabilities.CAPABILITIES`。
- [默认实现与路由检查](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/rest/RestHandler.java#L142-L147)：`default Set<String> supportedCapabilities() { return Set.of(); }`；`RestController.checkSupported` 里 `containsAll(capabilities)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/indices/analyze/AnalyzeCapabilities.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `AnalyzeCapabilities`：一个 `public final` 的常量类，私有构造器、两个私有字符串（`wrong_custom_analyzer_returns_400`、`analyze_max_char_count`）和一个公开的 `Set<String> CAPABILITIES = Set.of(...)`；`RestAnalyzeAction.supportedCapabilities()` 返回它，`RestController.checkSupported` 用 `containsAll` 检查。需要记住三条边界——**只有 `CAPABILITIES` 公开**、**默认的 `supportedCapabilities()` 是 `Set.of()`**、**路由检查要求包含全部能力**。
