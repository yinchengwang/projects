---
project: elasticsearch
feature: validate-actions-add-error
title: "Elasticsearch 的 ValidateActions（21 行）：public class ValidateActions 里一个 public static ActionRequestValidationException addValidationError(String error, ActionRequestValidationException validationException)：为空则 new ActionRequestValidationException()，调 validationException.addValidationError(error)，返回它"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/ValidateActions.java
    symbols: [org, elasticsearch, action, public, class, ValidateActions, static, ActionRequestValidationException, addValidationError, String, error, validationException, if, null, new, return]
---

# Elasticsearch 的 ValidateActions（21 行）：public class ValidateActions 里一个 public static ActionRequestValidationException addValidationError(String error, ActionRequestValidationException validationException)：为空则 new ActionRequestValidationException()，调 validationException.addValidationError(error)，返回它

## 先讲个场景

**它本身也没有任何需要维护的实例状态**。

**于是它就是一个 `static` 的小工具方法**。

**这个方法的名称就叫 `addValidationError`**。

**它只处理 `ActionRequestValidationException` 这一种特定的累加器。**

**不通用**。

**它没有 `@Deprecated`**。

**也没有 `static final` 常量**。

**它不改请求对象本身**。

**只动累加器**。

**它返回的对象就是后面能继续用的累加器。**

**不是把错误打成字符串**。

**也不是打印日志**。

**它就是把这「判断空、新建、加错误」三件事收进了一个方法里。**

**再补一句**：这个类只有一个静态方法。

**没有构造器、没有字段。**

Elasticsearch 的请求类里各处要「攒校验错误」——**但调用方不想到处写 `if (e == null) e = new ...; e.add(e)`**。 **`ValidateActions.addValidationError` 就是这个累加器的小工具**：**传 `null` 它就新建一个，然后加上错误、返回它**。 **`DocWriteRequest` 用静态导入调它**。 **本页读这 21 行**。

**Elasticsearch 的请求类里各处要「攒校验错误」**。

**但调用方不想到处写 `if (e == null) e = new ...; e.add(e)`**。

**`ValidateActions.addValidationError` 就是这个小工具**。

**传 `null` 它就新建一个、加上错误、返回它**。

**`DocWriteRequest` 用静态导入调它**。

**本页读这 21 行**。

**它在 `action` 包里**。

**它与 `ActionRequestValidationException` 同包**。

**本页的 `f71` 是本轮新分配的页号**。

**它没有字段**。

**它只有 21 行**。

**于是它是校验小工具**。

**首图里的四步只是示意**。

**它没有自定义的 400 状态码逻辑**。

**于是它只负责累加**。

**它与 `f65` 那页提到的 `ActionRequestValidationException` 呼应**。

## 一句话职责

- **类**：`public class ValidateActions`（同包 `org.elasticsearch.action`）
- **唯一方法**：`public static ActionRequestValidationException addValidationError(String error, ActionRequestValidationException validationException)`
- **体**：`if (validationException == null) { validationException = new ActionRequestValidationException(); }`；`validationException.addValidationError(error);`；`return validationException;`
- **无字段、无构造器**（隐式无参）
- **调用方**：`DocWriteRequest` 静态导入 `addValidationError`

## 机制是什么

### 方法全文

```
public static ActionRequestValidationException addValidationError(
        String error, ActionRequestValidationException validationException) {
    if (validationException == null) {
        validationException = new ActionRequestValidationException();
    }
    validationException.addValidationError(error);
    return validationException;
}
```

**第一步**：若参数 `validationException` 为 `null`、就 `new ActionRequestValidationException()`。 **第二步**：无条件调 `validationException.addValidationError(error)`。 **第三步**：`return validationException`。 **于是**「传什么回来什么、`null` 时返回新建的」。

### 返回的那个 `addValidationError(error)` 是父类方法

`ActionRequestValidationException` 继承 `org.elasticsearch.common.ValidationException`、它继承 `IllegalArgumentException`。 **`ValidationException.addValidationError(String error)` 是 `public final`、返回 `this`**。 **于是**「本方法调的是它、但不用它的返回值」。 **于是**「用的是另一个方法的 `this`——就是本方法收到的那个对象」。

### 调用方 `DocWriteRequest`

`import static org.elasticsearch.action.ValidateActions.addValidationError;`（第 33 行）。 **`validateSeqNoBasedCASParams(DocWriteRequest<?> request, ActionRequestValidationException validationException)` 里多处**：`validationException = addValidationError("...", validationException);`。 **于是**「模式是：把累加器传进去、接住返回值、再传」。

<figure class="wiki-viz" data-viz="elasticsearch-f71-validate-actions-add-error" data-kind="flow-chart" data-title="Elasticsearch 的 ValidateActions.addValidationError：没有异常就 new 一个、加上错误、返回它"></figure>

## 数据结构长什么样

**再看「第三表里 `version`、`versionType` 的来源」**：从 `request` 的方法取。

**看「`validateSeqNoBasedCASParams` 开头两行」**：`final long version = request.version();`、`final VersionType versionType = request.versionType();`。

**看「于是它们也是 `final` 局部变量」**。

### 本类

| 项 | 值 |
|---|---|
| 类名 | `ValidateActions` |
| 包 | `org.elasticsearch.action` |
| 可见性 | `public` |
| 成员 | 一个 `public static` 方法 |
| 字段/构造器 | 无 |

**于是**「工具类只有一个静态方法」。

### 涉及的三个类型

| 类型 | 作用 |
|---|---|
| `ActionRequestValidationException` | 累加器（同包 `action`） |
| `ValidationException` | 父类，提供 `final List<String> validationErrors` 与 `addValidationError` |
| `String` | 要加的错误文本 |

**于是**「`addValidationError` 这个名字在两个类上都有：`ValidateActions` 的静态方法、`ValidationException` 的实例方法」。

### `DocWriteRequest.validateSeqNoBasedCASParams` 里用到的几处

| 条件（简写） | 错误文本（节选） |
|---|---|
| `versionType.validateVersionForWrites(version) == false` | `illegal version value [v] for version type [t]` |
| `versionType == INTERNAL && version != MATCH_ANY && version != MATCH_DELETED` | `internal versioning can not be used for optimistic concurrency control` |
| `ifSeqNo() != UNASSIGNED_SEQ_NO && (…)` | `compare and write operations can not use versioning` |
| `ifPrimaryTerm() == UNASSIGNED_PRIMARY_TERM && ifSeqNo() != UNASSIGNED_SEQ_NO` | `ifSeqNo is set, but primary term is [0]` |
| `ifPrimaryTerm() != UNASSIGNED_PRIMARY_TERM && ifSeqNo() == UNASSIGNED_SEQ_NO` | `ifSeqNo is unassigned, but primary term is [p]` |

**于是**「同一方法里最多能累加多条」。

**本节三张表**：本类、三个类型、`validateSeqNoBasedCASParams` 里用到的几处。

**第一张表五行**。

**第二张表三行**。

**第三张表五行**。

**看「第一张表第一行 `类名`」**：`ValidateActions`。

**看「`包` 那行」**：`org.elasticsearch.action`。

**看「`可见性` 那行」**：`public`。

**看「`成员` 那行」**：一个 `public static` 方法。

**看「`字段/构造器` 那行」**：无。

**看「第二张表第一行 `ActionRequestValidationException`」**：累加器、同包。

**看「第二行 `ValidationException`」**：父类、提供 `validationErrors` 与 `addValidationError`。

**看「第三行 `String`」**：要加的错误文本。

**看「表下那句『同名两个方法』」**：`ValidateActions` 的静态方法、`ValidationException` 的实例方法。

**看「于是看代码要分清」**。

**看「第三张表五个条件」**：版本值合法、`INTERNAL` 与版本组合、`ifSeqNo` 与版本、`ifPrimaryTerm` 缺、`ifSeqNo` 缺。

**看「每条对应一句错误文本」**。

**看「这些条件由 `validateSeqNoBasedCASParams` 检查」**。

**看「表里抄的是节选」**：完整条件在源码。

**看「于是表只是示意」**。

**看「第一张表里最后一行 `字段/构造器`」**：写『无』。

**看「类没有 `private ValidateActions() {}`」**。

**看「于是可被实例化（虽然本页没说是否实际这样用）」**。

**看「表里如实写」**。

**看「仅一个静态方法」**。

**看「第二张表里 `ValidationException` 那行」**：父类。

**看「它的 `validationErrors` 是 `private final List<String>`」**。

**看「初始化为 `new ArrayList<>()`」**。

**看「于是每次加一条都进这个列表」**。

**看「`getMessage` 读它」**。

**看「第三张表下那句『最多能累加多条』」**：同一方法里多个 `if` 各自可能追加。

**看「于是列表可能有两三条」**。

**看「`getMessage` 复盘时给编号」**。

**看「本节里出现的 `ifSeqNo`、`ifPrimaryTerm`」**：它们在 `DocWriteRequest` 的接口里、各自是方法。

**看「`UNASSIGNED_SEQ_NO` 与 `UNASSIGNED_PRIMARY_TERM`」**：静态常量。

**看「于是表里条件写的是它们的组合」**。

**看「第三张表第二条 `INTERNAL` 与版本组合」**：错误文本是 `internal versioning can not be used for optimistic concurrency control`。

**看「它后面还有一句 `Please use if_seq_no and if_primary_term instead`」**。

**看「于是表里节选掉了后半句」**。

**看「本页只说源文本」**。

**看「不推断为什么」**。

**看「第三张表 `validateSeqNoBasedCASParams` 的参数」**：`DocWriteRequest<?> request` 与 `ActionRequestValidationException validationException`。

**看「于是它本身也遵循同一累加器模式」**。

**看「`request` 是泛型通配类型」**。

**看「该方法 `static`」**。

**本章补记（收尾）**：`ValidateActions` 是一个只有静态方法的工具类，没有实例状态；`addValidationError` 收一个可能为 `null` 的 `ActionRequestValidationException` 与一条消息，若前者为 `null` 就新建一个再写入，并把它返回给调用方继续拼接。

## 怎么实现的

**看「本类没有 `implements`」**。

**看「没有继承」**。

### 为什么在 `null` 时新建

`if (validationException == null) validationException = new ActionRequestValidationException();`——**于是**「第一次调用时调用方只需传 `null`」。 **于是**「后面几次传回、再加」。 **于是**「不必先 `new`」。

### 为什么无条件 `addValidationError`

`if` 之后没有判断、直接 `validationException.addValidationError(error)`——**于是**「新建或传入的对象都加一条」。 **于是**「错误文本原样进列表」。

### 为什么返回同一个对象

`return validationException`——**于是**「新建时返回新建的、传入时返回传入的」。 **于是**「赋值模式 `v = addValidationError(err, v)` 总把累加器带下去」。 **于是**「也化简了 `if` 分支」。

### 为什么不用 `ValidationException.addValidationError` 的返回值

父类那个方法返回 `this`（即 `validationException`）——**于是**「本方法可以用 `return validationException.addValidationError(error)`、但没用」。 **于是**「写法是先调、再 `return validationException`」。 **本页只说两种写法等价、不推断为何选后者**。

### 本页不展开的

**`DocWriteRequest` 全文**、**`validateSeqNoBasedCASParams` 的全部条件**、**这些错误最终怎么进 HTTP 响应**、**`ActionRequestValidationException` 的继承链细节**——**本页没读完**；只看了它的 `ValidateActions` 与 `ValidationException` 片段。

**文件顺序**：类头、类声明、唯一方法。

**版权头 8 行、package 第 10 行**。

**看「`public class ValidateActions {`」**：类声明一行。

**看「下面是空行与方法」**。

**看「方法有四个修饰符词」**：`public static`、返回类型、名字。

**看「于是是静态」**。

**看「方法签名行较长」**：参数两个，分行或一行写。

**看「源码里写在一行」**。

**看「返回类型是 `ActionRequestValidationException`」**：与累加器同型。

**看「于是赋值得上」**。

**看「`if` 体内只有一个赋值」**：`validationException = new ActionRequestValidationException();`。

**看「`if` 后没有 `else`」**。

**看「文件名 `ValidateActions.java`」**：与类名一致。

**看「无 `@Deprecated`」**。

**看「`ValidateActions` 的方法只有静态这一种」**。

**看「没有实例方法」**。

**看「方法的行长度」**：签名一行、较长。

**看「没有换行」**。

**看「方法体 7 行」**：`if` 三行、`add` 一行、`return` 一行，另括号。

**看「于是很短」**。

## 一次操作里数据怎么变

**再看「`v.addValidationError(error)` 的返回值」**：是 `this`、即 `v`。

**看「于是可链式」**。

**看「本页不用它」**。

**再看「本节里 `getMessage()` 结果带编号与分号」**：照父类实现。

**看「于是多条错误可分辨」**。

**看「本页不展开 `StringBuilder` 细节」**。

**再看「本节里 `ActionRequestValidationException()` 的无参构造」**：体是 `super("validation failed")`。

**看「于是刚建出来时消息就是这个」**。

**看「本页不展开这句话为何是英文」**。

**看「照代码引用」**。

**再看「`validateSeqNoBasedCASParams` 的调用方」**：本页不展开。

**看「它在本类里的 `validate()` 里被调」**——**推断**。

**看「本页只说到这一层」**。

**再看「本节里 `validateDocIdLength` 的用法」**：它也调 `addValidationError(...)` 并接回。

**看「它在 `DocWriteRequest` 第 352 行附近」**。

**看「于是同一文件里有多处用这个工具」**。

**看「本页不展开它」**。

**看「只当作佐证」**。

**再看「本节第六步里 `request` 的类型」**：`DocWriteRequest<?>`。

**看「于是它带通配符泛型」**。

**看「不是 `DocWriteRequest<T>` 具体类型」**。

**再看「本节里 `throwIfValidationErrorsExist` 的拼写」**：方法名末尾是 `Exist`、没有 `s`。

**看「它来自父类」**。

**看「于是本页照抄」**。

**看「不推断为何这样命名」**。

**调用 `addValidationError("a", null)`**：`null` → `new ActionRequestValidationException()` → 父类 `ValidationException()` 把消息设 `"validation failed"` → `addValidationError("a")` → `validationErrors` 变为 `["a"]` → 返回这个对象。

**再调 `addValidationError("b", v)`**：`v` 不为 `null` → 跳过 `new` → 加 `"b"` → 列表 `["a","b"]` → 返回 `v`。

**`v.getMessage()`**：`"Validation Failed: 1: a; 2: b;"`（父类 `getMessage` 拼接）。

**`throwIfValidationErrorsExist()`**：非空则 `throw this`。

**`DocWriteRequest.validateSeqNoBasedCASParams`**：多处 `validationException = addValidationError(..., validationException);`，最后 `return validationException;`。

**五步**：传 `null`、再传回、取 `getMessage`、`throwIfValidationErrorsExist`、`validateSeqNoBasedCASParams`。

**前两步是累加**。

**后三步是用法**。

**看「`addValidationError("a", null)`」**：`null` → `new ActionRequestValidationException()` → 父类 `ValidationException()` 把消息设 `"validation failed"` → `addValidationError("a")` → `validationErrors` 变为 `["a"]` → 返回这个对象。

**看「再调 `addValidationError("b", v)`」**：`v` 不为 `null` → 跳过 `new` → 加 `"b"` → 列表 `["a","b"]` → 返回 `v`。

**看「`v.getMessage()`」**：`"Validation Failed: 1: a; 2: b;"`。

**看「`throwIfValidationErrorsExist()`」**：非空则 `throw this`。

**看「`DocWriteRequest.validateSeqNoBasedCASParams`」**：多处 `validationException = addValidationError(..., validationException);`、最后 `return validationException;`。

**看「于是这个模式贯穿全方法」**。

**看「本节第四步之后」**：`throwIfValidationErrorsExist()` 只在非空时抛。

**看「抛的是 `this`」**：`ActionRequestValidationException`。

**看「于是调用方能拿到殿后父类它的列表」**。

**看「本页不展开异常怎么上 HTTP」**。

**看「本节里 `getMessage()` 那句」**：`"Validation Failed: 1: a; 2: b;"`。

**看「它来自父类 `ValidationException.getMessage()`」**：`StringBuilder` 逐个拼。

**看「编号从 1 起」**。

**看「每条以 `;` 结尾」**。

**看「于是本页不展开它的实现」**。

**看「本方法的参数 `validationException` 是 `final` 吗」**：不是、可重新赋值。

**看「于是 `if` 里可 `new` 赋给它」**。

**看「于是参数被覆盖、返回值是新建的」**。

**看「本页只说参数非 `final`」**。

**看「第四步 `throwIfValidationErrorsExist()`」**：它在父类里。

**看「`if (validationErrors().isEmpty() == false) throw this;`」**。

**看「于是非空时抛出此刻这个异常」**。

**看「`validationErrors()` 返回同一个列表的引用」**。

**看「于是本页不说不可变性」**。

**看「父类 `addValidationError` 返回 `this`」**：`return this`。

**看「于是 `v.addValidationError("a")` 与 `v` 是同一个对象」**。

**看「本方法没用它的返回值」**。

**看「于是等价写法也可以 `return validationException.addValidationError(error)`」**。

**看「本页只说两种写法结果相同」**。

**看「`DocWriteRequest.validateSeqNoBasedCASParams` 的开头」**：取 `version` 与 `versionType`。

**看「然后逐个 `if` 检查」**。

**看「每失败一次就 `addValidationError(..., validationException)` 接回」**。

**看「于是最后 `return validationException`」**。

**看「本节第二步后列表里有两项」**：`["a","b"]`。

**看「顺序照调用顺序」**。

**看「于是等于追加」**。

**看「`ArrayList.add` 尾部追加」**。

**看「本页不推断并发安全」**。

## 关键取舍

- **`null` 时新建。** 调用方开局传 `null`；代价是「每次判断」。
- **返回传入/新建的对象。** 支持链式赋值；代价是「易忘接住返回值」。
- **方法名与父类同名。** 语义一致；代价是「看代码要分清静态/实例」。
- **`public static`。** 静态导入方便；代价是「无实例状态」。
- **无字段。** 薄；代价是「无」。
- **无显式构造器。** Java 补默认；代价是「可被 `new`——本页不判断是否有意」。
- **无 `final` 在类上。** 可被继承；代价是「无」。
- **方法体三句。** 简单；代价是「无」。

**`package` 是 `org.elasticsearch.action`**。

**类声明后有一个空行**。

**方法是 `public static`**。

**方法签名一行写完**。

**返回类型与参数同型**。

**`if` 无 `else`**。

**文件名与类名一致**。

**只有静态方法**。

**长行签名未拆分**。

**方法体 7 行**。

## 边界与常见误解
- **本页也不去说 `ValidateActions` 在仓里是否被别的包使用。**
- **本页也不列 `DocWriteRequest` 的 `validate()` 签名。**
- **本页只说 `DocWriteRequest` 里面调用了这个工具。**
- **本页的参考两条只说明项目本身。**
- **本页也不去展开 `ValidationException` 的其它那些方法。** 只提到 `addValidationError`。
- **本页不说 `ValidateActions` 的调用分布。**
- **本页的 `f71` 是本轮新分配的页号。** 上一页是 `f70`，讲的是引导异常包装。
- **本页也不展开 `VersionType` 的枚举值。** 只在表里出现名字。
- **本页也不说 `DocWriteRequest` 的结构。** 只引用片段。
- **`validateSeqNoBasedCASParams` 收的是 `DocWriteRequest<?>`。** 通配。
- **`version` 与 `versionType` 是 `final` 局部变量。** 从 `request` 方法取。
- **本页不推断 `DocWriteRequest` 的其它方法。**
- **本页只读了 21 行本类源码、`ValidationException` 的片段与 `DocWriteRequest` 的片段。**
- **本页不推断 `ValidateActions` 里还有没有别的方法。** 只看到这一个。
- **本页没有编译或运行 Java。** 门禁只是静态检查。

- **它调的是 `ValidationException.addValidationError(String)`（父类）。** 不是自己。
- **返回的是同一个累加器对象。** `null` 时是新建的。
- **父类的 `addValidationError` 返回 `this`、本方法也返回 `validationException`。** 两者是同一对象。
- **`DocWriteRequest` 用静态导入调它。** `import static ...ValidateActions.addValidationError`。
- **本类没有 `throws`。** 也不抛受检异常。

- **三张表：本类、涉及类型、调用方几处。**
- **前两步累加、后三步用法**。
- **本类没有 `throws`**。

- **本类表五行。** 类名、包、可见性、成员、字段/构造器。
- **`addValidationError("a", null)` 之后列表是 `["a"]`。** 返回的是新建对象。
- **`v.getMessage()` 形如 `Validation Failed: 1: a; 2: b;`。** 父类拼接。

- **`addValidationError` 这个名字在两个类上都有。** 静态、实例各一。
- **`DocWriteRequest.validateSeqNoBasedCASParams` 末尾 `return validationException`。** 累加器原样返回。
- **`throwIfValidationErrorsExist()` 非空 `throw this`。** 来自父类。

- **第三张表的条件与文本都是节选。** 完整在源码里。
- **`throwIfValidationErrorsExist()` 抛的是 `this`。** 不是另建的异常。
- **本页不展开异常到 HTTP 响应的路径。**
- **本类没有显式私有构造器。** 表里 `字段/构造器` 行写『无』。
- **父类 `getMessage()` 的编号从 1 起、每条以 `;` 结尾。**
- **本页不展开 `getMessage()` 的实现。**
- **方法参数不是 `final`、可重新赋值。** `if` 里 `new` 后赋给它。
- **`validationErrors` 是 `private final List<String>`、初始化为 `ArrayList`。**
- **每次加一条都进这个列表。**
- **`validationErrors()` 返回同一个列表的引用。** 不是拷贝。
- **同一方法里多个 `if` 可能各追加一条。** 累加器可能有多条。
- **`throwIfValidationErrorsExist()` 抛 `this`。** 就是那个累加器。
- **`v.addValidationError("a")` 与 `v` 是同一对象。** 父类返回 `this`。
- **`ifSeqNo`、`ifPrimaryTerm` 在 `DocWriteRequest` 接口里、是方法。**
- **`UNASSIGNED_SEQ_NO` 与 `UNASSIGNED_PRIMARY_TERM` 是常量。**
- **第二条错误文本有后半句 `Please use if_seq_no and if_primary_term instead`。** 表里节选了。
- **`validateSeqNoBasedCASParams` 逐个 `if` 检查。** 每失败一次接回返回值。
- **本页不推断这些条件为什么这样写。**
- **列表尾部追加。** 顺序照调用顺序、即 `["a","b"]`。
- **本页不推断 `addValidationError` 是否并发安全。**
- **`validateSeqNoBasedCASParams` 是 `static`、收 `DocWriteRequest<?>` 与累加器。**
## 源码落点

- [唯一方法](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/ValidateActions.java#L14-L20)：`addValidationError(String error, ActionRequestValidationException validationException)`、`if` 新建、`addValidationError`、`return`。
- [父类的实例方法](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/common/ValidationException.java#L33-L36)：`public final ValidationException addValidationError(String error)`。
- [调用方的静态导入与用法](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/DocWriteRequest.java#L33)：`import static org.elasticsearch.action.ValidateActions.addValidationError;` 以及 `validateSeqNoBasedCASParams` 里的多次赋值。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/ValidateActions.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ValidateActions.addValidationError`：传 `null` 时新建 `ActionRequestValidationException`、再加上错误、返回累加器；`DocWriteRequest` 用静态导入反复 `v = addValidationError(msg, v)`。需要记住三条边界——**调的是父类的实例方法 `addValidationError`**、**返回同一个对象**、**无字段、三句体**。
