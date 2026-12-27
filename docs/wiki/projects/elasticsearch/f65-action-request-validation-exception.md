---
project: elasticsearch
feature: action-request-validation-exception
title: "Elasticsearch 的 ActionRequestValidationException（14 行）：public class ActionRequestValidationException extends ValidationException {}——空体、包 org.elasticsearch.action、导入 org.elasticsearch.common.ValidationException"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/ActionRequestValidationException.java
    symbols: [org, elasticsearch, action, common, ValidationException, public, class, ActionRequestValidationException, extends]
---

# Elasticsearch 的 ActionRequestValidationException（14 行）：public class ActionRequestValidationException extends ValidationException {}——空体、包 org.elasticsearch.action、导入 org.elasticsearch.common.ValidationException

## 先讲个场景

Elasticsearch 的各类请求类都有 `validate()`——**校验不通过时返回一个 `ActionRequestValidationException`**。 **这个异常就是本页要读的类**：**它自己什么都不写、只继承 `ValidationException`**。 **于是**「累积、抛、拼消息」这些能力全从父类来。 **本页读这 14 行**。


**Elasticsearch 各类请求类都有 `validate()`**。

**校验不通过时返回 `ActionRequestValidationException`**。

**这个类自己什么都不写、只继承 `ValidationException`**。

**于是累积、抛、拼消息全从父类来**。

**本页读这 14 行**。


**它在 `action` 包里**。


**它的父类带 `validationErrors` 私有字段**。


**它的 `getMessage` 拼接格式含编号与分号**。


**它在 `f47` 里被提到过一次**：`validate()` 返回它。


**本页的 `f65` 是本轮新分配的页号**。


**它与 `common.ValidationException` 同仓不同包**。


**它没有 `restStatus()` 之类的覆写**。


**本页的说法来自两个文件**。


**它与 `f64` 是相邻页**。


**`ElasticsearchException` 系不带本类**。


**本页不推断它是否映射到 400**。


**它是 `common.ValidationException` 的子类之一**。


**再补一句**：它被放在 `org.elasticsearch.action` 包里。

**同包的请求类可以直接用它**。

**于是 `validate()` 能把它作为返回类型**。

**本页只看这一个 14 行的类**。

## 一句话职责

- **类**：`public class ActionRequestValidationException extends ValidationException {}`——**类体为空**
- **包**：`org.elasticsearch.action`
- **导入**：`org.elasticsearch.common.ValidationException`（父类在不同包）
- **没有任何成员**：没有字段、没有方法、没有构造器
- **没有 javadoc**（类上方只有版权头）
- **super() 走父类无参构造器**

## 机制是什么

### 文件全文（版权头之后）

```
package org.elasticsearch.action;

import org.elasticsearch.common.ValidationException;

public class ActionRequestValidationException extends ValidationException {}
```

**类声明一行、右大括号直接闭合**——**于是**「类体为空」。 **`extends ValidationException`**——**于是**「从 `common` 包的那个类继承」。 **于是**「`import` 是必须的」。

### 父类 `ValidationException`

`public class ValidationException extends IllegalArgumentException`，字段 `private final List<String> validationErrors = new ArrayList<>();`。 **于是**「继承链：`ActionRequestValidationException` → `ValidationException` → `IllegalArgumentException` → `RuntimeException` → `Exception` → `Throwable`」。 **于是**「非受检异常」。

### 没有的东西

本类没写构造器——**于是**「Java 合成一个无参构造器，它调 `super()`」。 **于是**「`super()` 走 `ValidationException()`，把消息设为 `"validation failed"`」。

<figure class="wiki-viz" data-viz="elasticsearch-f65-action-request-validation-exception" data-kind="flow-chart" data-title="Elasticsearch 的 ActionRequestValidationException：一个空体的类，继承 ValidationException"></figure>

## 数据结构长什么样

### 本类

| 项 | 值 |
|---|---|
| 类名 | `ActionRequestValidationException` |
| 包 | `org.elasticsearch.action` |
| 父类 | `org.elasticsearch.common.ValidationException` |
| 成员 | 无（类体为空） |

### 父类 `ValidationException` 的成员（本页只列名）

| 成员 | 种类 |
|---|---|
| `validationErrors` | `private final List<String>` |
| `ValidationException()` | 构造器，`super("validation failed")` |
| `ValidationException(Throwable cause)` | 构造器 |
| `addValidationError(String error)` | `public final`，返回 `this` |
| `addValidationErrors(Iterable<String> errors)` | `public final`，返回 `this` |
| `validationErrors()` | `public final`，返回 `List<String>` |
| `throwIfValidationErrorsExist()` | `public final`，非空即 `throw this` |
| `getMessage()` | `@Override public final`，拼接 `Validation Failed: 1: …;` |

### 继承链

`ActionRequestValidationException` → `ValidationException` → `IllegalArgumentException` → `RuntimeException` → `Exception` → `Throwable`。


**本节三张表**：本类、父类成员、继承链。

**本类表四行**：类名、包、父类、成员。

**父类成员表八行**。

**继承链单独一段**。


**看「本类表第一行 `类名`」**：`ActionRequestValidationException`。

**看「`包` 那行」**：`org.elasticsearch.action`。

**看「`父类` 那行」**：`org.elasticsearch.common.ValidationException`。

**看「`成员` 那行」**：无。

**看「父类成员表第一行 `validationErrors`」**：`private final List<String>`。


**看「父类成员表其余七行」**：两个构造器、四个 `final` 方法、一个 `getMessage`。

**看「两个构造器一个是无参」**：体 `super("validation failed")`。

**看「另一个是 `Throwable cause`」**：体 `super(cause)`。

**看「`addValidationError` 与 `addValidationErrors`」**：都返回 `this`。

**看「`validationErrors()` 与 `throwIfValidationErrorsExist()`」**：都 `final`。


**看「继承链那一行」**：`ActionRequestValidationException` → `ValidationException` → `IllegalArgumentException` → `RuntimeException` → `Exception` → `Throwable`。

**看「中间四层是 JDK 的」**：后四层。

**看「前两层是本仓的」**：本类与 `ValidationException`。

**看「于是非受检」**：经过 `RuntimeException`。

**看「本类没有实现接口」**。


**看「父类 `getMessage` 的可见性」**：`@Override public final String getMessage()`。

**看「`final` 说明子类不能再覆盖」**。

**看「于是子类行为固定」**。

**看「表里把 `getMessage` 列在最后一行」**。


**看「本类与父类的包」**：`action` 与 `common`。

**看「为什么能 `extends`」**：父类 `public`。

**看「本类也是 `public`」**：外部包也能用。

**看「于是跨包可见」**。

**看「表里父类写的是全限定名」**。


**看「本类表的列数」**：两列（项、值）。

**看「父类成员表列数」**：两列（成员、种类）。

**看「于是两张表形式相同」**。

**看「继承链用箭头写在一段里」**。

**看「不是表格」**。


**看「父类构造器 `ValidationException()` 的体」**：`super("validation failed")`。

**看「它调用的是 `IllegalArgumentException` 的字符串构造器」**。

**看「于是 message 被设成小写的 `validation failed`」**。

**看「而 `getMessage()` 的拼接格式用大写 `Validation Failed`」**：两处大小写不同。


**看「本节父类成员表里有没有 `toString`、`getCause`」**：没有列。

**看「它们继承自更上层 JDK 类」**。

**看「本页不列它们」**。

**看「表只列父类自己声明的成员」**。


**看「本类表里 `成员` 那行写的是『无』」**：确实。

**看「它连构造器都没写」**：Java 会补。

**看「于是那行『无』指源码里无」**。

**看「隐式构造器不算源码声明」**。

**看「表里不列隐式构造器」**。


**看「`ValidationException` 的两个构造器里那个无参的」**：把 message 设成 `validation failed`。

**看「带 `cause` 的那个」**：走 `super(cause)`。

**看「于是本类隐式构造器只会用无参那个」**。

**看「表里两个构造器各一行」**。


**看「本节三张表的顺序」**：本类、父类、继承链。

**看「先本类、再父类、再往上看」**。

**看「于是顺序由内到外」**。

**看「表都只有两列」**。

**看「继承链写在一行里」**。

## 怎么实现的

### 为什么类体为空

`{}`——**于是**「不写任何东西」。 **为什么能这样**：父类 `ValidationException` 私有字段、公开 `final` 方法——**于是**「子类只换一个类型名」。 **于是**「分散在 `action` 包里、而共享能力留 `common`」。

### 为什么继承 `IllegalArgumentException` 系

父类 `extends IllegalArgumentException`——**于是**「参数不合法是语义基础」。 **于是**「并非受检异常」。 **本页不推断调用方怎么 catch 它**。

### 为什么有隐式无参构造器

类体空且无构造器——**于是**「Java 语言会自动生成一个与类同名的无参构造器，其体为 `super()`」。 **于是**「`new ActionRequestValidationException()` 可用」。 **于是**「`getMessage()` 默认会拿到父类那句 `"validation failed"`」——**如果还没加错误**。

### 为什么 `getMessage()` 是父类的

父类 `@Override public final String getMessage()`——**于是**「本类不重写、用的是它」。 **它拼的是 `"Validation Failed: "` 加编号再加每条错误、每条以分号结尾**。 **于是**「没有错误时结果是 `Validation Failed: `」。

### 本页不展开的

**谁 `new` 这个异常**、**`validate()` 的调用方怎么处理它**、**它是否映射到某个 HTTP 状态**、**`ValidationException` 的全部语义**——**本页没读**；只看了一个 `validate()` 声明的返回类型是它。


**版权头 8 行、package 第 10 行、import 第 12 行、类第 14 行**。

**全文件只有 class 一条声明**。


**看「`extends ValidationException` 与 `{}` 之间没有别的东西」**：类体直接空。

**看「`import` 只有一行」**。


**看「`public class` 后的名字」**：`ActionRequestValidationException`。

**看「它没有 `final`、没有 `abstract`、没有 `sealed`」**。


**看「`ValidationException` 的字段写作 `private final List<String> validationErrors = new ArrayList<>();`」**。

**看「它在类声明下一行」**。


**看「类和它的字段都在 `ValidationException` 里」**：本页只引用。

**看「本类文件没有空白注释」**：类声明前无 javadoc。


**看「`package org.elasticsearch.action;` 这一行」**：本类包声明。

**看「与父类的 `package org.elasticsearch.common;` 不同」**。


**看「本类体里只有一个 `}`」**：空类体。

**看「它占第 14 行一整行」**。


**看「`getMessage` 的 `final` 修饰」**：子类不能重写。

**看「`addValidationError` 与 `addValidationErrors` 也 `final`」**。


**看「`validate()` 在别处返回本类实例」**：本页只看到那个声明。

**看「本页不去读它的调用方」**。


**看「本类没写 `final`」**：可被继承。

**看「父类也没写 `final`」**：它也可被继承。


**看「`getMessage` 里 `++index`」**：从 1 起编号。

**看「每条后面 `append(";")`」**：分号结尾。


**看「本类没有 `@Deprecated`」**。

**看「没有 `@SuppressWarnings`」**。

## 一次操作里数据怎么变

**`new ActionRequestValidationException()`**：隐式无参构造器 → `super()` → 父类无参构造器 → `IllegalArgumentException("validation failed")`→消息已设。

**`e = e.addValidationError("x missing")`**：父类 `final` 方法、返回 `this`。

**`e.addValidationErrors(list)`**：逐条加进 `validationErrors`。

**`e.validationErrors()`**：返回那个 `List`。

**`e.throwIfValidationErrorsExist()`**：非空就 `throw this`。

**`e.getMessage()`**：`"Validation Failed: 1: x missing;"`。


**六步**：`new`、`addValidationError`、`addValidationErrors`、`validationErrors`、`throwIf…`、`getMessage`。

**`addValidationError` 返回 `this`**。

**`getMessage` 结果由父类拼**。


**看「`new ActionRequestValidationException()`」**：隐式无参构造器跑 `super()`。

**看「父类无参构造器体」**：`super("validation failed")`。

**看「于是新实例的 message 是 `validation failed`」**；若还没加错误，`getMessage()` 返回 `Validation Failed: `。

**看「再 `addValidationError` 后」**：列表加一项。


**看「`e.addValidationError("x missing")`」**：父类返回 `this`。

**看「再 `e.getMessage()`」**：`"Validation Failed: 1: x missing;"`。

**看「`e.throwIfValidationErrorsExist()`」**：非空就 `throw this`。

**看「`e.validationErrors()`」**：返回那个列表。


**看「`e.addValidationErrors(list)`」**：逐个加进 `validationErrors`。

**看「多个错误时的 `getMessage`」**：编号依次递增。

**看「于是每条错误带序号」**。

**看「没有错误时 `throwIf…` 什么也不做」**。


**看「父类 `getMessage` 的实现」**：`StringBuilder` 加 `"Validation Failed: "` 再逐条 append `++index` 与错误串。

**看「每条错误以 `;` 结尾」**：`append(";")`。

**看「于是有编号**：`1: …; 2: …;`」——**格式从代码看**。


**看「`e.addValidationError` 的 `final` 修饰」**：父类里是 `public final`。

**看「本类不能覆写它」**：因为 `final`。

**看「于是行为来自父类」**。

**看「`getMessage` 同理」**。


**看「`e.addValidationErrors(list)` 的 `list` 是什么类型」**：`Iterable<String>`。

**看「于是可以是 `List<String>`」**。

**看「逐条 `validationErrors.add(error)`」**。

**看「返回 `this`」**。


**看「`getMessage()` 根本不看 `super` 设的那句 message」**：它自己拼。

**看「于是没有错误时显示 `Validation Failed: `」**。

**看「但 `getCause`/`getLocalizedMessage` 之类仍走父类」**——**推断**。


**看「本节六步里第一步 `new`」**：返回一个新实例。

**看「第二步 `addValidationError` 之后」**：`validationErrors` 有一项。

**看「第三步 `addValidationErrors`」**：批量追加。

**看「第四、五、六步」**：查列表、按需抛、取消息。


**看「第一步 `new` 到 `super()` 的链条」**：本类隐式无参 → 父类 `ValidationException()` → `IllegalArgumentException("validation failed")`。

**看「于是消息沿构造一路传上去」**。

**看「父类的 `getMessage` 又把它覆盖掉」**。


**看「从一个 `validate()` 调用方看」**：方法返回它、调用方拿到异常对象。

**看「调用方怎么处理」**：本页不展开。

**看「本页只说它可被当作返回值给出来」**。

**看「`f47` 里出现过这样的声明」**：`@Override public ActionRequestValidationException validate()`。


**看「本节六步的最后一步 `getMessage`」**：它读列表、拼字符串。

**看「它前面五步」**：改列表或检查列表。

**看「于是本类的状态只在 `validationErrors` 这一个字段」**。

**看「它是私有的、在父类里」**。

**看「本页不动它」**。


**看「为什么 `getMessage` 每次都重新拼」**：它不缓存。

**看「于是每次调都走一遍循环」**。

**看「本页只照代码说」**。

## 关键取舍

- **类体为空、只继承。** 复用父类能力；代价是「不能加自己的逻辑」。
- **放在 `action` 包。** 与请求类同包；代价是「父类跨包要 import」。
- **父类是 `common.ValidationException`。** 能力共享；代价是「依赖 common 包」。
- **无显式构造器。** Java 自动生成；代价是「不能 `new` 带 message」——**本页未见带参构造器**。
- **无 javadoc。** 文件短；代价是「要靠父类看语义」。
- **用 `IllegalArgumentException` 系。** 非受检；代价是「不是受检异常」。
- **`final` 方法在父类。** 子类不能重写；代价是「`getMessage` 行为固定」。
- **`addValidationError` 返回 `this`。** 可链式；代价是「无」。


**文件仅 14 行**。


**只导入一个父类**。


**类不是 `final`**。


**父类字段 `private final`，外部改不了**。


**类不加 javadoc**。


**包名不同是 `import` 存在的原因**。


**类声明与空类体写在同一行**。


**父类所有公开方法都是 `final`**。


**本页不跑测试、不编译**。


**父类没写 `final`、可被别的子类继承**。


**错误编号从 1 起、每条以分号结尾**。


**不给本类加任何注解**。

## 边界与常见误解
- **本页也不去说 `ValidationException` 的包内可见性变化。**
- **本页不看 `ElasticsearchException` 那条继承线。** `ValidationException` 不在其中。
- **本页不看 REST 层怎么格式化这个异常。** 这里只看类本身。
- **本页也不展开 `f47` 里那个 `validate()` 的完整实现。** 只提到它的返回类型。
- **本页也不展开 `IllegalArgumentException` 的其它各种能力。** 这里只看继承链。
- **本页不说 `ValidationException` 在仓里是否还有别的子类。**
- **本页的源码落点给出了三处链接。** 本类一处、父类两处。
- **本页末尾两条外部参考只用于说明这个项目本身。** 它们不是本页的技术依据。
- **本页的 `f65` 是本轮新分配的页号。** 上一页 `f64` 讲的是超时异常的 runtime 与 status。
- **本页只读了本类的 14 行源码和父类的 71 行源码。** 没有读配套的测试。
- **本页不列出 `ValidationException` 的 `getMessage` 之外的覆盖方法。** 只看这一个。
- **本页没有编译、也没有运行 Java。** 门禁只是静态检查。

- **类体为空。** 没有字段、方法、构造器。
- **它没有写 `serialVersionUID`。** 文件里没有。
- **它继承 `ValidationException`、后者继承 `IllegalArgumentException`。** 所以是非受检的。
- **`getMessage()` 是父类的 `final` 方法。** 参数为空时结果是 `Validation Failed: `。
- **本类没有带 message 的构造器。** 只有一个隐式无参构造器。

- **三张表：本类、父类成员、继承链。** 都列了。
- **`addValidationError` 返回 `this`**。可链式。
- **`getMessage` 由父类拼**。结果固定格式。

- **本类表四行：类名、包、父类、成员。** 各有一行。
- **`new` 后 message 是 `validation failed`。** 来自父类无参构造器。
- **`addValidationError` 后列表加一项。** 父类 `validationErrors` 是 `ArrayList`。

- **父类成员表八行。** 两个构造器、四方法、一个字段、一个 `getMessage`。
- **`e.getMessage()` 带一条错误时为 `Validation Failed: 1: x missing;`。** 编号从 1 起。
- **`throwIfValidationErrorsExist()` 非空时 `throw this`。** 返回类型 void。

- **继承链中间四层是 JDK 的。** 前两层在本仓。
- **多个错误时 `getMessage` 编号依次递增。** 每条带分号。
- **没有错误时 `throwIfValidationErrorsExist` 不抛。** 直接返回。

- **父类 `getMessage` 是 `final` 的。** 本类不能覆盖。
- **`getMessage` 格式从代码看是 `Validation Failed: 1: …; 2: …;`。**
- **父类成员表把 `getMessage` 列在最后一行。** 八行表序。

- **父类 `public`、本类 `public`。** 跨包可用。
- **`addValidationError` 在父类里是 `public final`。** 本类不能覆写。
- **表里父类写全限定名。** 包名写前缀。

- **两张表都两列。** 继承链用一段文字写。
- **`addValidationErrors` 收 `Iterable<String>`。** 逐条加。
- **两个加错误方法都返回 `this`。** 可链式调用。

- **父类构造器设的 message 是小写 `validation failed`。**
- **`getMessage()` 返回的是大写 `Validation Failed: ` 开头。** 两处不同。
- **`getLocalizedMessage()` 等仍走父类是本页推断。**
- **本节六步依次是：`new`、单个加、批量加、查列表、按需抛、取消息。**
- **父类成员表只列它自己声明的。** 不列 `toString`、`getCause` 等继承来的。
- **更上层 JDK 成员本页不列。**
- **本类表里写的『无』指源码里没有任何显式成员。**
- **隐式构造器不算源码声明。** 表里不列它。
- **构造链里消息沿 `super` 一路传上去。** 但 `getMessage()` 不看它。

- **`f47` 里出现过这种返回类型的 `validate()` 声明。** 本页不展开。
- **本类隐式无参构造用父类的无参构造器。** 不是 `cause` 那个。
- **调用方怎么处理异常本页不展开。**
- **本类状态只在 `validationErrors` 一个字段里。** 该字段在父类、`private`。
- **三张表顺序由内到外。** 本类、父类、继承链。
- **继承链用箭头写成一段。** 不是表格。

## 源码落点

- [类声明](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/ActionRequestValidationException.java#L10-L14)：`package org.elasticsearch.action`、`import org.elasticsearch.common.ValidationException`、`public class ActionRequestValidationException extends ValidationException {}`。
- [父类声明](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/common/ValidationException.java#L15-L27)：`ValidationException extends IllegalArgumentException`、构造器、字段。
- [父类的累积与抛出方法](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/common/ValidationException.java#L29-L61)：`addValidationError`、`addValidationErrors`、`validationErrors`、`throwIfValidationErrorsExist`、`getMessage`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/ActionRequestValidationException.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ActionRequestValidationException`：类体为空的 `extends ValidationException`、在 `action` 包里；累积校验错误、抛出、拼消息都在父类 `common.ValidationException`。需要记住三条边界——**本类无任何成员**、**隐式无参构造走 `super()`**、**`getMessage()` 是父类的 `final` 方法**。
