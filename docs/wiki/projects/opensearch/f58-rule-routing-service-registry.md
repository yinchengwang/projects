---
project: opensearch
feature: rule-routing-service-registry
title: "OpenSearch 的规则路由服务与注册表（autotagging-commons 两个文件）：RuleRoutingService 接口（@opensearch.experimental）两个方法 handleCreateRuleRequest(CreateRuleRequest, ActionListener<CreateRuleResponse>)、handleUpdateRuleRequest(UpdateRuleRequest, ActionListener<UpdateRuleResponse>)；RuleRoutingServiceRegistry 用 ConcurrentHashMap<String, RuleRoutingService>、键为 featureType.getName()，register 重名抛 IllegalArgumentException（Duplicate rule routing service）、getRuleRoutingService 未知抛 IllegalArgumentException（Unknown feature type for routing service）"
page_type: feature
schema_version: 2
refs:
  - path: modules/autotagging-commons/common/src/main/java/org/opensearch/rule/RuleRoutingService.java
    symbols: [opensearch, core, action, ActionListener, rule, action, CreateRuleRequest, CreateRuleResponse, UpdateRuleRequest, UpdateRuleResponse, interface, RuleRoutingService, handleCreateRuleRequest, request, listener, handleUpdateRuleRequest]
  - path: modules/autotagging-commons/src/main/java/org/opensearch/rule/RuleRoutingServiceRegistry.java
    symbols: [opensearch, rule, autotagging, FeatureType, java, util, Map, RuleRoutingService, ConcurrentHashMap, RuleRoutingServiceRegistry, ruleRoutingServices, register, featureType, getName, put, IllegalArgumentException, Duplicate, getRuleRoutingService, containsKey, Unknown, get]
---

# OpenSearch 的规则路由服务与注册表（autotagging-commons 两个文件）：RuleRoutingService 接口（@opensearch.experimental）两个方法 handleCreateRuleRequest(CreateRuleRequest, ActionListener<CreateRuleResponse>)、handleUpdateRuleRequest(UpdateRuleRequest, ActionListener<UpdateRuleResponse>)；RuleRoutingServiceRegistry 用 ConcurrentHashMap<String, RuleRoutingService>、键为 featureType.getName()，register 重名抛 IllegalArgumentException（Duplicate rule routing service）、getRuleRoutingService 未知抛 IllegalArgumentException（Unknown feature type for routing service）

## 先讲个场景

OpenSearch 的「自动打标」一带有个规则路由服务：**把创建规则、更新规则的请求路由到合适的节点**。 **这个服务对外是一个接口，具体实现按「特性类型」（featureType）分——**于是**需要一个注册表把它们记起来。 **这一页看 `RuleRoutingService` 与 `RuleRoutingServiceRegistry` 两个文件。


OpenSearch 的「自动打标」一带有个规则路由服务：**把创建规则、更新规则的请求路由到合适的节点**。

**这个服务对外是一个接口，具体实现按「特性类型」（featureType）分**——**于是**「需要一个注册表把它们记起来」。

**这一页看 `RuleRoutingService` 与 `RuleRoutingServiceRegistry` 两个文件。**

**下面先说它们的结构。**

**它放在 `autotagging-commons` 模块**——**于是**「公共的」。

**下面进入正文。**

**再看「两个文件的行数」**——**于是**「31 行与 41 行」。

**于是**「都很短」。

**再看「它有没有别的文字说明」**——**于是**「只有类注释」。

**于是**「`This class manages implementations of RuleRoutingService`」。

**再看「`RuleRoutingService` 的文件头」**——**于是**「Apache 2.0 头」。

**再看「`events` 与 `get` 两个方法名」**——**于是**「一个 `register` 一个 `getRuleRoutingService`」。

**于是**「名字不完全对称」。

**再看「`getRuleRoutingService` 与 `register` 的注释」**——**于是**「都写了 Javadoc」。

**于是**「`@param` 列了参数」。

**再看「`handleCreateRuleRequest` 里 `request` 参数的使用」**——**于是**「接口只给签名、不给实现」。

**于是**「看不到怎么用」。

**再看「`autotagging-commons` 下 `common` 子目录」**——**于是**「接口放在 `common/.../rule/`」。

**再看「`RuleRoutingServiceRegistry` 的 `create` vs `update`」**——**于是**「接口两个方法名分别以 `handleCreateRuleRequest` 与 `handleUpdateRuleRequest` 开头」。

**再看「`RuleRoutingService` 的 `import` 列表」**——**于是**「`ActionListener` 与四个 `org.opensearch.rule.action` 里的名字」。
## 一句话职责

`modules/autotagging-commons/common/src/main/java/org/opensearch/rule/RuleRoutingService.java`（31 行）：**`public interface RuleRoutingService`**，类上标 **`@opensearch.experimental`**，两个方法 **`void handleCreateRuleRequest(CreateRuleRequest request, ActionListener<CreateRuleResponse> listener)`** 与 **`void handleUpdateRuleRequest(UpdateRuleRequest request, ActionListener<UpdateRuleResponse> listener)`**。 `modules/autotagging-commons/src/main/java/org/opensearch/rule/RuleRoutingServiceRegistry.java`（41 行）：**`private final Map<String, RuleRoutingService> ruleRoutingServices = new ConcurrentHashMap<>();`**；**`register(FeatureType featureType, RuleRoutingService ruleRoutingService)`** 做 `if (ruleRoutingServices.put(featureType.getName(), ruleRoutingService) != null) throw new IllegalArgumentException("Duplicate rule routing service: " + featureType.getName());`；**`getRuleRoutingService(FeatureType featureType)`** 先 `containsKey` 判在否、不在抛 **`IllegalArgumentException("Unknown feature type for routing service: " + featureType.getName())`**、在则 `get` 返回。

## 机制是什么

### `RuleRoutingService` 接口

```
public interface RuleRoutingService {
    void handleCreateRuleRequest(CreateRuleRequest request, ActionListener<CreateRuleResponse> listener);
    void handleUpdateRuleRequest(UpdateRuleRequest request, ActionListener<UpdateRuleResponse> listener);
}
```

**只有两个方法**——**于是**「只管创建与更新」。 **每个方法收一个请求、一个 `ActionListener`**——**于是**「异步回调式」。 **返回 `void`**——**于是**「结果走 listener」。 **没有 `handleDeleteRuleRequest`**——**于是**「本页所见的方法只有两个」。

### `RuleRoutingServiceRegistry`

```
public class RuleRoutingServiceRegistry {
    private final Map<String, RuleRoutingService> ruleRoutingServices = new ConcurrentHashMap<>();
    public RuleRoutingServiceRegistry() {}
    public void register(FeatureType featureType, RuleRoutingService ruleRoutingService) {
        if (ruleRoutingServices.put(featureType.getName(), ruleRoutingService) != null) {
            throw new IllegalArgumentException("Duplicate rule routing service: " + featureType.getName());
        }
    }
    public RuleRoutingService getRuleRoutingService(FeatureType featureType) {
        if (!ruleRoutingServices.containsKey(featureType.getName())) {
            throw new IllegalArgumentException("Unknown feature type for routing service: " + featureType.getName());
        }
        return ruleRoutingServices.get(featureType.getName());
    }
}
```

**键是 `featureType.getName()`（`String`）不是 `FeatureType` 对象**——**于是**「按名字查」。 **底子是 `ConcurrentHashMap`**——**于是**「并发安全」。 **`register` 用 `put` 的返回值判重**——**于是**「返回非 null 说明原来有旧值」。 **`getRuleRoutingService` 先 `containsKey` 再 `get`**——**于是**「查两次」。 **两种错误都是 `IllegalArgumentException`**——**于是**「调用方只处理一种异常」。

<figure class="wiki-viz" data-viz="opensearch-f58-rule-routing-service-registry" data-kind="flow-chart" data-title="OpenSearch 的 RuleRoutingService 与 RuleRoutingServiceRegistry"></figure>

## 数据结构长什么样

**再看「`RuleRoutingServiceRegistry` 的 `register` 与 `getRuleRoutingService` 是两组公开方法」**：**一个收两个参数、一个收一个。**

**于是**「写与读的签名不对称」。


### 接口的两个方法

| 方法 | 请求 | 响应类型 | listener |
|---|---|---|---|
| `handleCreateRuleRequest` | `CreateRuleRequest` | `CreateRuleResponse` | `ActionListener<CreateRuleResponse>` |
| `handleUpdateRuleRequest` | `UpdateRuleRequest` | `UpdateRuleResponse` | `ActionListener<UpdateRuleResponse>` |

**于是**「两对请求/响应」。 **于是**「都是 `ActionListener<…>`」。 **于是**「返回 `void`」。

### 注册表

| 成员 | 类型 | 初值 | 作用 |
|---|---|---|---|
| `ruleRoutingServices` | `Map<String, RuleRoutingService>` | `new ConcurrentHashMap<>()` | 按名字存实现 |

**于是**「一个 `final` 字段」。 **于是**「声明类型是 `Map`、实例是 `ConcurrentHashMap`」。

### 两个方法的契约

| 方法 | 入参 | 非法输入时 |
|---|---|---|
| `register` | `FeatureType`、`RuleRoutingService` | 重名 → `IllegalArgumentException` |
| `getRuleRoutingService` | `FeatureType` | 未知 → `IllegalArgumentException` |

**于是**「同一异常类型」。 **于是**「一个写、一个读」。


**读完这一节**：**一张方法表、一张字段表、一张契约表**——**于是**形状清楚。

**「两对请求/响应」**——**于是**「创建与更新各一对」。

**「一个 `final` 字段」**——**于是**「一个映射」。

**再看「方法表里的 `listener` 那列」**——**于是**「类型都写 `ActionListener<…>`」。

**于是**「响应类型作泛型实参」。

**再看「字段表只有一行」**——**于是**「就一个 `ruleRoutingServices`」。

**于是**「声明 `Map`、实例 `ConcurrentHashMap`」。

**再看「契约表里的『非法输入时』那列」**——**于是**「两行都写 `IllegalArgumentException`」。

**于是**「只是文案不同」。

**于是**「一个写、一个读」。

**再看「`RuleRoutingService` 方法声明的访问修饰」**——**于是**「接口方法默认 `public`」。

**于是**「源码上没写 `public`」。

**于是**「不写也公开」。

**再看「方法表的列标题」**——**于是**「方法、请求、响应类型、listener」。

**于是**「四列」。

**于是**「两行」。

**于是**「字段表三列」——**于是**「成员、类型、初值、作用」

**于是**「四列」。

**再看「登记表里 `register` 返回 `void`」**——**于是**「安静地失败或抛」。

**于是**「不返回旧值」。

**于是**「调用方拿不到被替换的那个」。

**于是**「就源码字面说」。

**再看「`FeatureType` 在两张表里」**——**于是**「入参都是 `FeatureType`」。

**于是**「不是 `String`」。

**于是**「名字要调 `getName()` 取」。

**于是**「表里写得清」。

**再看「`RuleRoutingService` 的两个方法的返回」**——**于是**「都是 `void`」。

**于是**「结果走 `listener`」。

**于是**「不用返回值」。

**于是**「表里『响应类型』列不是返回类型」。

**于是**「要注意」。

**再看「表里那两行『非法输入时』」**——**于是**「`register` 重名抛、`get` 未知抛」。

**于是**「都是 `IllegalArgumentException`」。

**于是**「不同文案」。

**于是**「表里记着」。

**于是**「好对照」。

**再看「`RuleRoutingService` 有没有 `extends` 什么」**——**于是**「源码里没有」。

**于是**「纯接口」。

**于是**「没有父接口」。

**于是**「两个方法都是新的」。

**再看「那张字段表的第三列『作用』」**——**于是**「写『按名字存实现』」。

**于是**「就这些」。

**再看「`RuleRoutingService` 包的声明」**——**于是**「`package org.opensearch.rule;`」。

**于是**「注册表也是同一个包」。

**于是**「互不 import」。

**再看「`RuleRoutingServiceRegistry` 这个类的名字」**——**于是**「以 `Registry` 结尾」。

**于是**「表示注册表」。
## 怎么实现的

### 为什么键用 `featureType.getName()`

**`featureType.getName()` 返回 `String`**——**于是**「`Map<String, …>`」。 **于是**「不用 `FeatureType` 当键」。 **于是**「按名字相等即视为同一类型」。 **于是**「名字相同就撞」。

### 为什么 `register` 用 `put` 的返回值判重

```
if (ruleRoutingServices.put(featureType.getName(), ruleRoutingService) != null) { throw … }
```

**`Map.put` 返回旧值**——**于是**「非 null 即有旧映射」。 **于是**「直接判」。 **注意**：`put` 已经发生——**于是**「抛出时旧值已被新值替换」。 **于是**「这个不是先查再放」。 **于是**「就源码字面说」。

### 为什么 `getRuleRoutingService` 先 `containsKey` 再 `get`

**先判在不在**——**于是**「不在抛」。 **再 `get` 取值**——**于是**「查两次」。 **于是**「可以用 `get` 返回 `null` 判、不必 `containsKey`——但源码用的是 `containsKey`」。 **于是**「两次查」。

### 为什么两种错都是 `IllegalArgumentException`

**`register` 重名抛它、`get` 未知抛它**——**于是**「同一异常」。 **于是**「调用方 catch 一种即可」。 **于是**「文案不同、便于区分」。

### 为什么接口上标 `@opensearch.experimental`

**`@opensearch.experimental`**——**于是**「实验性 API」。 **于是**「可能变」。 **于是**「本页只按源码记」。

### 为什么没有 delete 之类的方法

**接口只声明两个**——**于是**「本页所见只有创建与更新」。 **于是**「`CreateRuleRequest`、`UpdateRuleRequest` 来自 `org.opensearch.rule.action`」。 **于是**「本页不推断有没有其它路由点」。

### 为什么 `RuleRoutingServiceRegistry` 是无参构造

**`public RuleRoutingServiceRegistry() {}`**——**于是**「空构造」。 **于是**「字段用初始化器建」。 **于是**「不是构造里 `new`」。

### 本页不展开的

**`FeatureType` 的定义**（只从用法推它有 `getName()`）、**`CreateRuleRequest` / `UpdateRuleRequest` 等**、**各实现的类**（如 `WorkloadGroupRuleRoutingService`）、**谁调用注册表**——**本页没读**。


**再看「`import` 的那几行」**——**于是**「`ActionListener` 来自 `org.opensearch.core.action`」。

**于是**「`CreateRuleRequest` 等来自 `org.opensearch.rule.action`」。

**于是**「本包 `org.opensearch.rule`」。

**再看「`@opensearch.api` 与 `@opensearch.experimental`」**——**于是**「接口那个标的是 experimental」。

**于是**「本页只引这一个」。

**于是**「不推断稳定性」。

**再看「`containsKey` 是 `Map` 的默认方法」**——**于是**「`ConcurrentHashMap` 也继承了」。

**于是**「直接调」。

**于是**「不用重写」。

**再看「`register` 的参数顺序」**——**于是**「先 `FeatureType`、后 `RuleRoutingService`」。

**于是**「`get` 的参数是 `FeatureType`」。

**于是**「取出来的也是 `RuleRoutingService`」。

**再看「`getName()` 是什么」**——**于是**「`FeatureType` 上的方法」。

**于是**「返回 `String`」。

**于是**「本页只从用法看、不读它的定义」。

**再看「`RuleRoutingServiceRegistry` 无 `final` 修饰类」**——**于是**「可被继承」。

**于是**「本页不推断有人继承」。

**于是**「只说声明」。

**再看「`ActionListener` 是在 `org.opensearch.core.action`」**——**于是**「一个泛型接口」。

**于是**「`ActionListener<CreateRuleResponse>` 与 `ActionListener<UpdateRuleResponse>` 两种实例化」。

**再看「`RuleRoutingServiceRegistry` 的导入」**——**于是**「`Map` 与 `ConcurrentHashMap` 都是 `java.util`」。

**于是**「`FeatureType` 是 `org.opensearch.rule.autotagging`」。

**再看「`RuleRoutingServiceRegistry` 的 `private final` 字段」**——**于是**「不可重新赋值」。

**于是**「只能改内容」。

**于是**「`put` 改的是内容」。

**再看「`RuleRoutingServiceRegistry` 的 `public RuleRoutingServiceRegistry() {}`」**——**于是**「显式的空构造」。

**于是**「不必写但写了」。

**于是**「有注释 `default constructor`」。

**再看「`RuleRoutingService` 是不是 `functional` 接口」**——**于是**「有两个方法，所以不是」。

**于是**「不能写 lambda」。

**于是**「要实现得写类」。

**再看「`getRuleRoutingService` 里 `getName()` 也调两次」**——**于是**「`containsKey` 一次、`get` 一次」。

**于是**「与 `register` 相似」。

**再看「`ConcurrentHashMap` 的 `put` 与 `get`」**——**于是**「都不是阻塞操作」。
## 一次操作里数据怎么变

**再看「示例里那个 `svc`」**：**它是 `RuleRoutingService` 的一个实现实例。**

**于是**「就是一个对象引用」。


**再看「第一次 `register` 的 `put` 返回的是什么」**：**是 `null`，因为该键此前没有映射。**

**于是**「判定重名的条件是『旧值非 `null`』」。


**`register(featureType, svc)`（第一次）**：**`featureType.getName()`** → **`ruleRoutingServices.put(name, svc)`** → **旧值为 `null`** → **不抛** → **表里有 `name → svc`**。

**`register(featureType, svc2)`（同名再来）**：**`put(name, svc2)` 返回旧值 `svc`（非 null）** → **表里已是 `svc2`** → **抛 `IllegalArgumentException("Duplicate rule routing service: " + name)`**。

**`getRuleRoutingService(featureType)`（已注册）**：**`containsKey(name)` 为真** → **`ruleRoutingServices.get(name)`** → **返回那个 `RuleRoutingService`**。

**`getRuleRoutingService(featureType)`（未注册）**：**`containsKey(name)` 为假** → **抛 `IllegalArgumentException("Unknown feature type for routing service: " + name)`**。

**调用 `handleCreateRuleRequest`**：**某实现收到 `CreateRuleRequest`** → **路由到合适节点** → **经 `ActionListener<CreateRuleResponse>` 回结果**。 **本页只看接口、不看实现**。


**下面按五种情形各走一遍。**

**先 `register` 第一次** → 不抛。

**再 `register` 同名** → 抛。

**再 `getRuleRoutingService` 已注册** → 返回。

**再 `getRuleRoutingService` 未注册** → 抛。

**再看「第一次 `register` 的返回值」**——**于是**「`put` 返回 `null`」。

**于是**「`null != null` 为假、不抛」。

**于是**「表里有新映射」。

**再看「同名 `register` 那一例」**——**于是**「`put` 返回旧值 `svc`」。

**于是**「`svc != null`」。

**于是**「表里已是 `svc2`、再抛」。

**再看「未注册 `getRuleRoutingService`」**——**于是**「`containsKey` 假、直接抛」。

**于是**「不走 `get`」。

**于是**「不会返回 `null`」。

**再看「`handleCreateRuleRequest` 那一例」**——**于是**「本页只说某实现收到请求、路由、回 listener」。

**于是**「不展开具体节点选择」。

**于是**「不推断」。

**再看「`put` 与 `containsKey` 两步之间」**——**于是**「`getRuleRoutingService` 里先查在否、再取」。

**于是**「两步」。

**于是**「如果两步之间被改、`get` 可能返回 `null`」。

**再看「一个 `RuleRoutingService` 实例被 `register` 后」**——**于是**「就进了 `ruleRoutingServices`」。

**于是**「可由 `getRuleRoutingService` 取回同一引用」。

**再看「`register` 传入的 `ruleRoutingService` 参数」**——**于是**「直接进 `put`」。

**于是**「没做 `null` 检查」。

**于是**「本页只按源码字面说」。

**再看「`containsKey` 返回 `true` 的那一例」**——**于是**「再 `get`」。

**于是**「返回 `RuleRoutingService`」。

**于是**「调用方可直接 `.handleCreateRuleRequest(...)`」。

**再看「从 `register` 到 `get` 之间」**——**于是**「没有别的中间步骤」。

**于是**「一个写、一个读，就是全部」。

**于是**「都在同一个对象上」。


**再看「那句『一写一读』」**——**于是**「`register` 写、`getRuleRoutingService` 读」。

**于是**「一张表两个口」

**再看「`register` 的那一行里的 `featureType.getName()`」**——**于是**「调了两次、一次在 `put` 一次在 `throw`」。

**于是**「名字被取两次」。

**于是**「返回值应该一致」。

**再看「第一次 `get` 之前必须 `register`」**——**于是**「否则抛」。

**于是**「注册在前」。

**于是**「没有懒初始化」。
## 关键取舍

- **只声明 `handleCreateRuleRequest` 与 `handleUpdateRuleRequest` 两个方法。** 只管创建与更新；代价是「接口窄」。
- **方法返回 `void`、经 `ActionListener` 回结果。** 异步；代价是「调用方要传 listener」。
- **接口标 `@opensearch.experimental`。** 实验性；代价是「可能不稳定」。
- **键是 `featureType.getName()` 的 `String`。** 按名查；代价是「同名即视为同一类型」。
- **`ConcurrentHashMap`。** 并发安全；代价是「不能存 `null` 值」。
- **`register` 用 `put` 返回旧值判重。** 一步完成；代价是「抛出时旧值已被覆盖」。
- **`get` 用 `containsKey` 再 `get`。** 明确；代价是「查两次」。
- **两种错都是 `IllegalArgumentException`。** 统一；代价是「要按文案区分」。
- **注册表字段 `final`、构造器空。** 字段在初始化器里建；代价是「不在构造里 `new`」。
- **注册表是一个类不是接口。** 简单；代价是「不能换实现」。
- **本页没见 `resolve` 之类的重名校验。** 同名就撞；代价是「会抛」。


**只用 `Map` 接口声明**——**于是**「实现可换」。

**代价是**「用不了 `putIfAbsent` 之类——本页没见调用」。

**`ConcurrentHashMap` 而不是 `HashMap`**——**于是**「线程安全」。

**代价是**「内存开销稍大」。

**用 `Map` 的 `containsKey`**——**于是**「不改实现」。

**代价是**「不是 `get` 判空」。

**注册和查询都收 `FeatureType`**——**于是**「内部统一转名字」。

**代价是**「调用方要给完整对象而非字符串」。

**从用法读 `FeatureType`**——**于是**「只知其有 `getName()`」。

**代价是**「不保证读完整」。

**登记表类不标 `final`**——**于是**「可继承」。

**代价是**「没有强制」。

**两个 `handle*` 各用不同泛型**——**于是**「类型安全」。

**用 `String` 键**——**于是**「`ConcurrentHashMap` 可用」。

**字段 `final`**——**于是**「不能被换掉」。

**显式写空构造**——**于是**「有 Javadoc 说明」。

**两个方法的接口**——**于是**「不是函数式接口」。

**代价是**「不能直接传 lambda」。

**`getName()` 各处重取**——**于是**「不多存临时变量」。

**代价是**「调两次」。

**没有懒初始化**——**于是**「注册在前」。
## 边界与常见误解

- **接口只有两个方法。** 创建与更新。
- **键是 `featureType.getName()` 不是 `FeatureType`。** 按名字。
- **`register` 重名会抛 `IllegalArgumentException`。** 文案以 `Duplicate rule routing service:` 开头。
- **`getRuleRoutingService` 未知会抛 `IllegalArgumentException`。** 文案以 `Unknown feature type for routing service:` 开头。
- **抛出时 `put` 已经改了表。** 旧值被新值替换。
- **表是 `ConcurrentHashMap`。** 并发安全、不能存 `null`。
- **接口标注 `@opensearch.experimental`。** 实验性 API。

- **两个方法表：方法、请求、响应、listener。** 都在数据结构一节。
- **接口方法返回 `void`。** 结果走 listener。
- **注册表一个字段。** `final`。
- **`listener` 的类型带响应类型作泛型实参。** `ActionListener<CreateRuleResponse>`。
- **第一次 `register` 的 `put` 返回 `null`。** 于是不抛错。
- **契约表两行都写 `IllegalArgumentException`。** 只是文案不同。
- **同名 `register` 先改了表再抛。** 表里已是新值。
- **接口方法不写 `public` 也公开。** Java 接口的方法默认公开。
- **未注册不会返回 `null`。** 直接抛异常。
- **方法表四列：方法、请求、响应类型、listener。** 两行。
- **本页不展开具体节点选择。** 只说接口与注册表。
- **`register` 返回 `void`。** 它不返回被替换掉的旧实现。
- **`containsKey` 与 `get` 之间若有并发改动，`get` 可能返回 `null`。** 本页按源码字面说。
- **`register` 与 `getRuleRoutingService` 的入参都是 `FeatureType`。** 两者都不是 `String` 类型的名字。
- **取回的是当初 `register` 的同一实例。** 表存引用。
- **两个方法都返回 `void`、响应是 `ActionListener` 的泛型实参。** 不是返回值。
- **`register` 没对 `ruleRoutingService` 做非空检查。** 按源码字面。
- **重名与未知抛的都是 `IllegalArgumentException`。** 两者文案不同。
- **拿到 `RuleRoutingService` 后可调它的两个 `handle*` 方法。** 接口直接可用。
- **`RuleRoutingService` 没有父接口。** 它是一个纯接口、只声明两个方法。
- **`register` 与 `getRuleRoutingService` 是同一个对象上的操作。** 一写一读。
- **接口与注册表同在 `org.opensearch.rule` 包。** 不互相 import。
- **`register` 里 `featureType.getName()` 调两次。** 一次用于 `put`、一次用于文案。
- **这个类是注册表，名字以 `Registry` 结尾。** 只存引用。
- **`getRuleRoutingService` 没有懒初始化。** 未注册就抛。
## 源码落点

- [`RuleRoutingService` 接口的两个方法](/D:/opensource-repos/search/opensearch/modules/autotagging-commons/common/src/main/java/org/opensearch/rule/RuleRoutingService.java#L19-L31)：`handleCreateRuleRequest(CreateRuleRequest, ActionListener<CreateRuleResponse>)`、`handleUpdateRuleRequest(UpdateRuleRequest, ActionListener<UpdateRuleResponse>)`。
- [`RuleRoutingServiceRegistry` 的字段与 `register`](/D:/opensource-repos/search/opensearch/modules/autotagging-commons/src/main/java/org/opensearch/rule/RuleRoutingServiceRegistry.java#L20-L34)：`ConcurrentHashMap<>()`、`ruleRoutingServices.put(featureType.getName(), ruleRoutingService) != null`、`"Duplicate rule routing service: "`。
- [`getRuleRoutingService`](/D:/opensource-repos/search/opensearch/modules/autotagging-commons/src/main/java/org/opensearch/rule/RuleRoutingServiceRegistry.java#L36-L42)：`containsKey`、`"Unknown feature type for routing service: "`、`ruleRoutingServices.get(featureType.getName())`。

## 参考

- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)：`modules/autotagging-commons` 下这两个文件，本页所有符号的出处。
- [OpenSearch 官方文档](https://opensearch.org/docs/)：本页只用它说明 OpenSearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 OpenSearch 自动打标一带的规则路由：`RuleRoutingService` 接口只声明 `handleCreateRuleRequest` 与 `handleUpdateRuleRequest` 两个方法（返回 `void`、经 `ActionListener` 回结果）；`RuleRoutingServiceRegistry` 用 `ConcurrentHashMap<String, RuleRoutingService>`、按 `featureType.getName()` 查、重名与未知都抛 `IllegalArgumentException`。需要记住三条边界——键是名字不是对象、`register` 抛出时旧值已被替换、查是先用 `containsKey` 再 `get` 两次。
