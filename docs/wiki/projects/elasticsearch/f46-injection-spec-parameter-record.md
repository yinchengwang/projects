---
project: elasticsearch
feature: injection-spec-parameter-record
title: "把反射结果装进 record：一个带断言的三参数规格、一个把两份类型当一份的参数描述，以及会避开 toString 的既有实例"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/injection/package-info.java
    symbols: [Injector, Planner, PlanInterpreter]
  - path: server/src/main/java/org/elasticsearch/injection/spec/InjectionSpec.java
    symbols: [InjectionSpec, requestedType]
  - path: server/src/main/java/org/elasticsearch/injection/spec/MethodHandleSpec.java
    symbols: [MethodHandleSpec, requestedType, parameters, methodHandle]
  - path: server/src/main/java/org/elasticsearch/injection/spec/ParameterSpec.java
    symbols: [ParameterSpec, from, formalType, injectableType, name]
  - path: server/src/main/java/org/elasticsearch/injection/spec/ExistingInstanceSpec.java
    symbols: [ExistingInstanceSpec, requestedType, instance, toString]
  - path: server/src/main/java/org/elasticsearch/injection/step/InjectionStep.java
    symbols: [InjectionStep]
  - path: server/src/main/java/org/elasticsearch/injection/step/InstantiateStep.java
    symbols: [InstantiateStep, spec]
  - path: server/src/main/java/org/elasticsearch/injection/PlanInterpreter.java
    symbols: [PlanInterpreter, instances, logger]
---

# 把反射结果装进 record：一个带断言的三参数规格、一个把两份类型当一份的参数描述，以及会避开 toString 的既有实例

## 先讲个场景

自研的依赖注入要解决一个老问题：**什么时候做反射、什么时候不再做。** 最自然的写法是把反射留在「真的构造对象」那一刻——于是构造代码里混杂着 `getDeclaredConstructor`、按注解找依赖、递归解析。这条路径一旦出错，错误会在构造途中抛出，而构造途中已有部分对象创建成功，留下的状态难以解释。

`package-info.java` 把解法写成三个阶段：**配置**（把用户意图记成规格）、**规划**（分析规格、校验、排定步骤）、**执行**（按步骤跑，不再做任何决策）。规格与步骤是两族类型，一个声明式、一个命令式。

本页看的是第一阶段的三个 record：它们把**反射的结果**变成**可以反复检查的纯数据**。


这三个 record 的另一个共同点是**都不含逻辑**。`ParameterSpec::from` 只是把反射拿到的三个值装进字段，`ExistingInstanceSpec` 的唯一方法是 `toString`，`InstantiateStep` 甚至没有方法。**逻辑全在规划器与解释器里**，数据类保持纯粹——这是让「反射一次做完」这条设计得以成立的前提。
## 一句话职责

`InjectionSpec` 是密封接口，只声明 `requestedType()`，许可两个实现：`MethodHandleSpec`（用方法句柄构造）与 `ExistingInstanceSpec`（已有一个实例）。`ParameterSpec` 描述「构造器的某个参数」——名字、形式类型、注入类型三样。`InstantiateStep` 是执行阶段的第一步类型，只是一个 `MethodHandleSpec` 的包装。

## 机制是什么

### 三阶段的分界由「谁报错」定义

`PlanInterpreter` 的类注释把这条分界写得很硬：**「执行期不应当检测到任何注入相关的错误；它们应当在规划与校验阶段被检测到。执行期抛出的一切异常都应当由用户提供的代码造成。」**

这句话是整个设计的支点。它意味着：

- 规格里的每一条都必须**可被规划器完整判定**——不能有「等真的构造时才知道缺什么」的信息；
- 执行器必须**简单到不需要判断**——它只按步骤跑，不做选择。

`MethodHandleSpec` 的 `Design note` 也呼应这一点：**「语义完全由这个 record 说明，不需要额外的反射逻辑来判断该怎么注入。粗略地说：所有反射都该已经结束，结果应存进这个对象。」**

于是这些 record 的职责非常明确——**它们是反射结果的容器，不是反射的触发器**。

<figure class="wiki-viz" data-viz="es-f46-injection-three-phases" data-kind="flow-chart" data-title="配置、规划、执行三阶段"></figure>

### `MethodHandleSpec` 的紧凑构造器做了一次一致性断言

```
public MethodHandleSpec {
    assert Objects.equals(methodHandle.type().parameterList(), parameters.stream().map(ParameterSpec::formalType).toList())
        : "MethodHandle parameter types must match the supplied parameter info; " + ...
}
```

这是 record 的**紧凑构造器**（compact constructor）：不写参数列表，直接写体。它在记录被创建时校验一件事——**方法句柄自身的参数类型列表，必须与 `parameters` 里每个 `ParameterSpec` 的 `formalType` 一一对应**。

为什么这条校验必要？因为 `methodHandle` 与 `parameters` 是**两个独立来源的数据**：前者来自反射得到的句柄，后者来自「这个参数的描述」。两者若不一致，执行时就会把参数塞进错位的位置，或者类型不匹配地在运行期炸开。**把它变成构造时的一次断言，就等于把这条不一致提前到配置阶段。**

注意这是 `assert` 而不是抛异常——**`assert` 在默认 JVM 配置下是关闭的**。也就是说这条校验在常规运行时并不生效，只在开启断言（通常是测试与开发环境）时起作用。这条选择透露了作者的态度：这是**开发期的护栏**，不是运行期的协议。

断言消息里把两侧的值都拼了进去（`methodHandle.type().parameterList()` 与 `parameters`），于是失败时不必再去翻代码推断哪里不一致。

<figure class="wiki-viz" data-viz="es-f46-parameter-spec-two-types" data-kind="matrix-grid" data-title="参数描述的三段与两份类型"></figure>

### `ParameterSpec`：三样东西，其中两样当前相同

```
public record ParameterSpec(String name, Class<?> formalType, Class<?> injectableType) {
    public static ParameterSpec from(Parameter parameter) {
        // We currently have no cases where the formal and injectable types are different.
        return new ParameterSpec(parameter.getName(), parameter.getType(), parameter.getType());
    }
}
```

Javadoc 说三段的用途各不相同：`name` **只用于排查**（「不是严格需要的」）、`formalType` 是**参数声明的类型**、`injectableType` 是**注入依赖的目标类型**。

而 `from(Parameter)` 这个工厂方法里，两者都填成 `parameter.getType()`——**注释直说了「目前没有形式类型与注入类型不同的情况」**。

这条差异是为将来留的位：一旦引入「声明为接口、注入为实现」或「声明为泛型、注入为具体类型」这类情形，`injectableType` 就会与 `formalType` 分家，而**记录的形状已经容得下它**。当前的工厂只是给出两者相同的那一种情形。

`name` 被标注为「仅用于排查」是一条**明确的分级**：它不参与任何决策，只在出错消息里出现。这条分级避免了「名字成了契约」的陷阱——若下游按名字查找依赖，改名就是破坏性变更。

<figure class="wiki-viz" data-viz="es-f46-existing-instance-tostring" data-kind="state-diff" data-title="两个实现与一次有意的 toString 覆写"></figure>

### `ExistingInstanceSpec` 覆写 `toString` 只为不调用实例的 `toString`

```
@Override
public String toString() {
    // Don't call instance.toString; who knows what that will return
    return "ExistingInstanceSpec[" + "requestedType=" + requestedType + ']';
}
```

record 的默认 `toString` 会把每个字段都拼进去，包括 `instance`——那会调用实例自己的 `toString()`。注释解释了为什么要避开：**「谁知道那会返回什么」。**

这条理由很实在。`toString` 是用户代码，可能：
- 抛出异常（比如某个未初始化的字段被读取）；
- 返回极长的内容（比如一个包含大集合的对象）；
- 返回包含敏感信息的内容。

**在日志与错误消息里调用用户对象的 `toString`，等于把「会不会炸」的控制权交出去。** 这份实现只拼 `requestedType`，牺牲了「日志里能看到实例」这条便利，换来「这条 `toString` 永远安全」。

注意它拼出来的字符串里**没有 `instance=`**，只有 `requestedType=`——也就是说这个 record 的字符串形态**有意不完整**。这是「安全性优先于完整性」的一个明确取舍。


顺带值得对照的是同包外的一个极简接口：`common.PentaFunction<T, U, V, W, X, R>` 只有一个 `apply(T, U, V, W, X)`。**五个参数一个返回值，它存在的理由是「避免为一个特殊组合再造一个类型」**，与本页的 record 一样属于「把形状写清楚、不留实现」的取向。
## 数据结构长什么样

### 四个 record 与一个密封接口

| 类型 | 形态 | 字段 |
|---|---|---|
| `InjectionSpec` | `sealed interface` | 单一方法 `requestedType()` |
| `MethodHandleSpec` | record，实现 `InjectionSpec` | `requestedType`、`methodHandle`、`parameters` |
| `ExistingInstanceSpec` | record，实现 `InjectionSpec` | `requestedType`、`instance` |
| `ParameterSpec` | record（不实现 `InjectionSpec`） | `name`、`formalType`、`injectableType` |
| `InjectionStep` | `sealed interface` | 无方法 |
| `InstantiateStep` | record，实现 `InjectionStep` | `spec`（一个 `MethodHandleSpec`） |

**`sealed` 是关键**：`InjectionSpec permits MethodHandleSpec, ExistingInstanceSpec`，于是「规格只有这两种」成为编译期事实。规划器可以穷举，不必写兜底分支；将来加第三种时，编译器会强迫所有穷举点更新。`InjectionStep` 同样密封且只许可 `InstantiateStep`——**当前计划里只有一种步骤**。

`ParameterSpec` 不实现 `InjectionSpec`——它不是「怎么造一个对象」的描述，而是「一个参数长什么样」的描述。**层级上它是 `MethodHandleSpec` 的组成部分，不是它的兄弟。**

<figure class="wiki-viz" data-viz="es-f46-sealed-hierarchy" data-kind="layer-graph" data-title="密封层级：规格两支、步骤一支"></figure>

### 状态在哪

`PlanInterpreter` 只有一个字段 `Map<Class<?>, Object> instances = new LinkedHashMap<>()`——**执行期的一切状态就是这张「类型到实例」的映射**。构造时把「既有实例」逐个填进去，之后步骤读它、写它。

用 `LinkedHashMap` 而不是 `HashMap`：**让迭代顺序确定**。若某个环节要按顺序遍历已建实例（比如初始化顺序），插入顺序可复现比哈希顺序好。这条选择的代价是每次插入多一点开销，收益是不确定性少一点。


### 为什么用 record 而不是普通类

record 在这个场景里给了三样东西：**逐字段的构造参数**（省掉手写构造函数与赋值）、**生成 `equals`/`hashCode`**（规格之间可以按值比较，于是「同一份需求」可以判等）、以及**不可变的字段**（字段是 `final` 的，规格一旦建立就不能被下游改写）。

第三点最关键：**规划器读的是规格，若规格可变，规划期的分析结果可能在执行期被推翻**。`final` 字段把这条风险从「约定」变成「语法」。代价是「想改一个参数就得造一个新 record」，但在配置阶段这本来就是要造新规格。

### `sealed` 与 `record` 一起用

密封接口加 record 实现，是 Java 里表达「和类型」（若干种之一）的标准写法。它给出两个编译期保证：**列举只能来自被许可的那几种**（不会有人偷偷加实现），以及**每种实现都可以带不同的字段**（不需要为了统一形状而牺牲信息）。

对比一个「一个基类带可选字段」的写法：`MethodHandleSpec` 需要句柄与参数列表，`ExistingInstanceSpec` 需要实例，两者字段完全不同。若强行统一成一个类，就会有一半字段对每个实例都不适用。**密封加 record 让每支各带自己的字段，而顶层只共享 `requestedType()`。**
## 怎么实现的

### 规格与步骤的分工被写进了包注释

`spec` 包的 `package-info.java` 用两条对比说明两者的差别：

- 规格描述**要求**，步骤描述**解法**；
- 规格是**声明式**的，步骤是**命令式**的。

这两条不是修饰，而是**可检验的性质**：规格没有副作用（造一个 record 只填字段），所以可以被反复分析、比对、校验；步骤会改状态（`InstantiateStep` 一旦执行就建了一个对象并写进映射），所以只能在规划完成后按序执行。

**「声明式」在这里的具体含义就是「构造 record 不产生副作用」**——包括 `MethodHandleSpec` 的紧凑构造器也只做断言，不调句柄。

### 断言而不是抛异常的选择

回看 `MethodHandleSpec` 的紧凑构造器：它检查了一件**一旦不成立就一定执行失败**的事，却用了 `assert`。

若改成抛 `IllegalArgumentException`，这条校验在运行期也生效，代价是每次构造都要跑一次 `stream().map().toList()` 的比对——在配置阶段对每个类各跑一次，量不大。

**选择 `assert` 的实际后果是：生产环境里这条不一致不会被发现，而会在执行期以「参数错位」的形式爆出来——恰好是这段设计最想避免的那类错误。** 这是一个真实存在的不一致：注释说「执行期不应检测到注入错误」，而这条校验默认在执行期之前就被关掉了。

记录它不是为了指责，而是为了让读代码的人知道：**这条护栏的生效范围比注释暗示的更窄。**

<figure class="wiki-viz" data-viz="es-f46-compact-ctor-assert" data-kind="flow-chart" data-title="紧凑构造器里的一次断言"></figure>


这些文件加起来不到一百二十行，其中真正有「逻辑」的只有两处：紧凑构造器里的一次断言、`toString` 里的一次有意省略。**其余都是字段声明。** 这份「薄」正是设计目标——把复杂性推到规划阶段，让数据类保持可读完的体量。
## 一次操作里数据怎么变

设要构造类 `A`，它的构造器有一个参数 `B b`。

**配置阶段**：反射得到构造器句柄，包成 `MethodHandleSpec`。对那个参数调 `ParameterSpec.from(parameter)`，得到 `("b", B.class, B.class)`——名字、形式类型、注入类型三样都填上，后两者相同。`MethodHandleSpec` 的紧凑构造器断言「句柄参数列表 == `[B.class]`」，成立则对象建立。

**规划阶段**：规划器读这份规格，发现需要 `B`，于是要为 `B` 找一份规格，递归下去直到遇到某个 `ExistingInstanceSpec`。

**执行阶段**：`PlanInterpreter` 的映射里预填了那些既有实例。`InstantiateStep` 执行时从映射里取出 `B` 的实例，用它调 `methodHandle.invoke`，得到 `A` 的实例，写回映射。

现在设那两个来源不一致：句柄的参数列表是 `[B.class]`，而 `parameters` 里写的是 `C.class`。断言开启时构造即失败；**断言关闭时构造成功，`MethodHandleSpec` 建立，规划器按 `C` 去找依赖，执行时 `invoke` 收到一个 `C` 的实例放进 `B` 的位置——类型不匹配，抛出 `WrongMethodTypeException`。** 这条异常来自框架而非用户代码，与注释里的承诺相矛盾。

再看 `ExistingInstanceSpec` 的一次日志输出：`toString` 返回 `"ExistingInstanceSpec[requestedType=class ...A]"`——**不含实例内容**。若某处日志想靠它查看实例状态，会发现什么都没有。这是有意的。

最后看一个边界：`ParameterSpec.from` 对无参构造器不适用（没有参数可传），而 `parameters` 是 `List`，可以为空。空列表下断言变成「句柄参数列表等于空列表」，对无参构造器成立。


第六个场景是「规划期发现循环依赖」：`A` 的构造器要 `B`、`B` 的构造器要 `A`。规格上两者都合法（各自的方法句柄类型与参数描述一致），**所以断言不会失败**。这条错误属于规划器的职责——它必须能检测出环并报错，而不是在执行期无限递归。**规格只描述单点事实，全局约束只能在规划期判定。**

第七个场景是「同一份规格被规划两次」：因为 record 有 `equals`，两次分析拿到的是**按值相等**的对象，可以做缓存或去重。若规格是可变对象，第二次分析前它可能已被改动，缓存就会失效。**`equals` 让规划期的记忆化成为可能。**
## 关键取舍

- **反射一次性做完，结果装进 record。** 规划可反复检查；代价是规格类型要多写一族。
- **`InjectionSpec` 与 `InjectionStep` 都密封。** 穷举成为编译期事实；代价是加第三种时要改所有穷举点。
- **一致性校验用 `assert` 而非异常。** 开发期零成本；代价是生产环境里这条不一致会漏到执行期。
- **`ParameterSpec` 保留两份类型，当前填成同一份。** 为「声明与注入不同」留位；代价是当前多一个恒等于前者的字段。
- **`toString` 不调用实例的 `toString`。** 永远安全；代价是日志里看不到实例。
- **状态用 `LinkedHashMap`。** 迭代顺序可复现；代价是插入略慢。


六条取舍里最容易被忽略的是「断言而非异常」那条。它让本页的其余取舍都建立在一个更窄的前提上：**这套护栏只在开发环境生效**。读代码时若把断言当成运行期保证，就会高估框架的自检能力。
## 边界与常见误解

- **`assert` 在默认 JVM 配置下不生效。** 一致性校验只在开发与测试环境生效。
- **断言关闭时类型不一致会漏到执行期。** 以 `WrongMethodTypeException` 的形式爆出，来自框架而非用户代码。
- **`ParameterSpec` 的三段用途不同。** `name` 仅用于排查，两份类型当前相同。
- **`ParameterSpec` 不是 `InjectionSpec` 的子类型。** 它是组成部分，不是兄弟节点。
- **`ExistingInstanceSpec` 的字符串形态不完整。** 有意不含实例内容。
- **`InjectionStep` 当前只许可一种实现。** 密封意味着计划里只有 `InstantiateStep`。

- **规格只描述单点事实。** 循环依赖这类全局约束要由规划器判定，断言查不出来。
- **record 的字段是 `final`。** 想改一个参数必须造新规格，这是有意的不便。
- **密封加 record 是「和类型」的写法。** 每支带自己的字段，顶层只共享一个方法。
- **record 的 `equals` 让规划期可以做记忆化。** 按值相等的规格可以缓存分析结果。
- **`InjectionStep` 密封但只许可一种实现。** 加第二种步骤时要同步改所有匹配点。
- **规格里没有任何「顺序」信息。** 执行顺序由规划器产出的计划决定，与规格的建立顺序无关。
## 源码落点

- [三阶段的定义](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/injection/package-info.java#L14-L40)：`Injector` 的用法、`Configuration` / `Planning` / `Execution` 三个 `<li>`、以及 Guice 是「将被替换的旧注入器」。
- [密封的规格根](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/injection/spec/InjectionSpec.java#L10-L14)：`sealed interface InjectionSpec permits MethodHandleSpec, ExistingInstanceSpec` 与单一抽象方法。
- [规格与步骤的两条差别](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/injection/spec/package-info.java#L10-L30)：Javadoc 里「要求 vs 解法」「声明式 vs 命令式」两条对比。
- [带断言的紧凑构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/injection/spec/MethodHandleSpec.java#L13-L34)：`ParameterSpec::formalType` 的映射、`assert` 与断言消息、`Design note` 那段「反射应当已经结束」。
- [参数描述的三段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/injection/spec/ParameterSpec.java#L13-L24)：`name` 的「仅用于排查」、两份类型的 Javadoc、`from` 里那句「目前没有两者不同的情况」。
- [避开实例 `toString` 的覆写](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/injection/spec/ExistingInstanceSpec.java#L9-L19)：`// Don't call instance.toString; who knows what that will return` 与只拼 `requestedType` 的返回值。
- [唯一一种步骤](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/injection/step/InstantiateStep.java#L9-L14)：`record InstantiateStep(MethodHandleSpec spec) implements InjectionStep {}`。
- [执行期只有一张映射](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/injection/PlanInterpreter.java#L20-L45)：`Map<Class<?>, Object>` 的 `LinkedHashMap`、构造里逐个填既有实例、类注释里「执行期不检测注入错误」那条承诺。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/injection/` 下的 `spec/`、`step/` 与 `PlanInterpreter.java`，本页所有符号的出处。
- [Java 语言规范：记录类](https://docs.oracle.com/javase/specs/jls/se17/html/jls-8.html#jls-8.10)：本页只用它确认「紧凑构造器不写参数列表、可在其中做校验、默认 `toString` 会拼接所有字段」这几条语法事实。

## 与主核 / AI 的关系

这是「把反射结果固化成纯数据」的一个具体做法：反射做一次、结果装进不可变的 record、规划器在纯数据上反复分析、执行器只按步骤跑。需要记住的三条边界是——一致性校验用的是 `assert` 因此生产环境不生效、`ParameterSpec` 的两份类型当前相同但形状已容得下分家、以及 `ExistingInstanceSpec` 的 `toString` 有意不完整。把第一条当成「框架已经校验过」，就会在排查一个类型错位问题时，去检查调用方而不是去检查两个数据源。
