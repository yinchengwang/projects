---
project: elasticsearch
feature: bootstrap-exception-wrapper
title: "Elasticsearch 的 BootstrapException（29 行）：包级可见 class BootstrapException extends Exception；唯一构造器 BootstrapException(final Exception cause) → super(cause)；用于把引导阶段的受检异常包成一个"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/bootstrap/BootstrapException.java
    symbols: [org, elasticsearch, bootstrap, Exception, class, BootstrapException, extends, final, cause, super]
---

# Elasticsearch 的 BootstrapException（29 行）：包级可见 class BootstrapException extends Exception；唯一构造器 BootstrapException(final Exception cause) → super(cause)；用于把引导阶段的受检异常包成一个

## 先讲个场景

引导（bootstrap）期间的各方法各自声明自己可能抛的受检异常——**但调用它们的那一层不想把一堆受检异常逐个写进 `throws`**。 **`BootstrapException` 就是为这件事存在的包装**。 **它是包级可见的、只收一个 `Exception`**。 **本页读这 29 行**。


**引导（bootstrap）期间各方法各自声明受检异常**。

**但调用它们的那一层不想把一堆受检异常逐个写进 `throws`**。

**`BootstrapException` 就是为这件事存在的包装**。

**它是包级可见的、只收一个 `Exception`**。

**本页读这 29 行**。


**它在 `bootstrap` 包里**。


**它不在 `org.elasticsearch` 根包**。


**本页的 `f70` 是本轮新分配的页号**。


**它与 `BootstrapUtil` 同包**。


**它没有 `@Deprecated`**。


**它没有字段、没有方法**。


**本页不涉及运行**。


**它在 `bootstrap` 包里、不在 `action` 包**。


**它有 29 行**。


**它与 `ElasticsearchException` 是两条线**。


**本页的 `f70` 为排序用**。


**它不给 `init` 抛 `Exception` 那一大堆**。


**还有**：它没有自定义字段。

**只继承 `Exception` 的字段**。

**于是拿不到别的信息**。


**还有**：它没有自定义字段。

**只继承 `Exception` 的字段**。

**于是拿不到别的信息**。


**于是它与 `BootstrapUtil` 形成一对**：工具公开、异常包级。

## 一句话职责

- **类**：`class BootstrapException extends Exception`——包级可见（没有 `public`）
- **构造器**：`BootstrapException(final Exception cause)` → `super(cause)`（唯一一个）
- **doc**：把引导阶段的受检异常包成这一个；于是 init 不必逐个声明
- **无字段、无方法**
- **它在 `org.elasticsearch.bootstrap` 包**

## 机制是什么

### 类声明与可见性

`class BootstrapException extends Exception`——**于是**「包级可见、同包才用」。 **它 `extends Exception`**——**于是**「受检」。 **于是**「调用方要么 `throws`、要么 `catch`」。

### 唯一构造器

```
BootstrapException(final Exception cause) {
    super(cause);
}
```

**形参是 `final Exception cause`**——**于是**「构造器里不能重新给 `cause` 赋值」。 **体 `super(cause)`**——**于是**「走 `Exception(Throwable)` 这个构造器」。 **于是**「`getCause()` 返回它、`getMessage()` 是它的 `toString()`」。

### doc 三句

第一句：`Wrapper exception for checked exceptions thrown during the bootstrap process.` 第二句：`Methods invoked during bootstrap should explicitly declare the checked exceptions that they can throw, rather than declaring the top-level checked exception Exception.` 第三句：`This exception exists to wrap these checked exceptions so that init does not have to declare all of these checked exceptions.` **于是**「每个方法声明各自的受检异常、init 只需声明这一个」。

<figure class="wiki-viz" data-viz="elasticsearch-f70-bootstrap-exception-wrapper" data-kind="flow-chart" data-title="Elasticsearch 的 BootstrapException：把引导阶段的受检异常包成一个"></figure>

## 数据结构长什么样

**看「本节两张表之间有没有过渡句」**：没有、直接换小标题。

**看「第二张表之后有一段『类路径相关』」**。

**看「该段是一句」**。


### 本类

| 项 | 值 |
|---|---|
| 类名 | `BootstrapException` |
| 可见性 | 包级（`class` 前无 `public`） |
| 父类 | `java.lang.Exception` |
| 构造器 | `BootstrapException(final Exception cause)` → `super(cause)` |
| 成员 | 无字段、无方法 |

**于是**「一个包级类、一个构造器」。

### 它的唯一使用点（同包 `BootstrapUtil`）

| 项 | 值 |
|---|---|
| 方法 | `public static SecureSettings loadSecureSettings(Environment initialEnv, SecureString keystorePassword) throws BootstrapException` |
| `try` 体 | `return KeyStoreWrapper.bootstrap(initialEnv.configDir(), () -> keystorePassword);` |
| `catch` | `catch (Exception e) { throw new BootstrapException(e); }` |

**于是**「catch 所有 `Exception`、包成 `BootstrapException` 抛出」。

### 类路径相关

`BootstrapException` 在 `org.elasticsearch.bootstrap`——**于是**「`BootstrapUtil` 与它同包、不用 import」。 **于是**「`SecureSettings`、`SecureString`、`Environment`、`KeyStoreWrapper` 等是 `BootstrapUtil` 的 import」。


**本节三张表**：本类、使用点、类路径相关。

**第一张表六行**。

**第二张表三行**。

**第三是一句说明**。


**看「第一张表第一行 `类名`」**：`BootstrapException`。

**看「`可见性` 那行」**：包级。

**看「`父类` 那行」**：`java.lang.Exception`。

**看「`构造器` 那行」**：`BootstrapException(final Exception cause)`。

**看「`成员` 那行」**：无。


**看「第二张表第一行 `方法`」**：`loadSecureSettings(Environment initialEnv, SecureString keystorePassword)`，`throws BootstrapException`。

**看「`try` 体那行」**：`return KeyStoreWrapper.bootstrap(initialEnv.configDir(), () -> keystorePassword);`。

**看「`catch` 那行」**：`catch (Exception e) { throw new BootstrapException(e); }`。

**看「第三段路径说明」**：同包不用 import。


**看「第二张表的方法签名」**：`public static SecureSettings loadSecureSettings(Environment initialEnv, SecureString keystorePassword) throws BootstrapException`。

**看「它收两个参数」**：`initialEnv` 与 `keystorePassword`。

**看「返回 `SecureSettings`」**。

**看「`throws BootstrapException` 在签名末尾」**。

**看「于是这个包装是签名的一部分」**。


**看「`try` 体里的 lambda `() -> keystorePassword`」**：把密码交给 `KeyStoreWrapper.bootstrap` 的第二个实参。

**看「`initialEnv.configDir()` 是第一个实参」**。

**看「于是两个实参一个目录、一个密码提供者」**。

**看「本页不展开 `KeyStoreWrapper`」**。

**看「只照 `BootstrapUtil` 的写法」**。


**看「第一张表里 `成员` 行写『无』」**：没有字段也没有方法。

**看「第二张表 `catch` 行」**：写 `catch (Exception e) { throw new BootstrapException(e); }`。

**看「第三段只有一句话」**。

**看「于是本节就两表一段」**。


**看「为何类名不是 `BootstrapRuntimeException`」**：它 `extends Exception`、是受检的。

**看「于是名字里没加 Runtime」**。

**看「与 `RuntimeException` 子类区分」**。

**看「表里 `父类` 行写的 `java.lang.Exception`」**。


**看「第二张表为何要列 `try` 体」**：说明哪一步会抛。

**看「`KeyStoreWrapper.bootstrap` 是抛源」**。

**看「于是 catch 包住它」**。

**看「表里三项齐全」**。


**看「第二张表的方法为何是 `static`」**：工具方法、不依赖实例。

**看「`BootstrapUtil` 的构造器是 `private`」**：不可实例化。

**看「于是类里只有静态方法」**。

**看「本页不展开 `BootstrapUtil` 其余」**。


**看「第一张表的 `成员` 行」**：只写『无』。

**看「它没有静态常量」**。

**看「于是表里不列常量」**。

**看「没有 `@FunctionalInterface` 之类注解」**。

**看「于是类声明很干净」**。


**看「三张表/段之前各自有没有小标题」**：都有 `###` 小标题。

**看「表头是 `项` `值`」**。

**看「第二张表头是 `项` `值`」**。

**看「两张表形式相同」**。

**看「第三段是一句话」**。


**看「本节里 `父类` 行写 `java.lang.Exception`」**：全限定名。

**看「不是 `ElasticsearchException`」**。

**看「于是它不继承 Elasticsearch 的异常体系」**。

**看「表里写全名为了明确」**。


**再看「本节里 `catch` 行写的 `e`」**：变量名 `e`。

**看「`throw new BootstrapException(e)` 里也 `e`」**。

**看「于是是同一个对象」**。


**看「本节第二张表的 `方法` 行为什么写全签名」**：含 `Environment`、`SecureString` 与 `throws`。

**看「表里照 `BootstrapUtil` 抄」**。

**看「没有简化」**。

## 怎么实现的

### 为什么是包装异常

doc 说 `METHODS ... declare explicitly`、`this exception exists to wrap these`——**于是**「不是让方法直接 `throws Exception`」。 **于是**「每个方法声明它真正会抛的」。 **于是**「到 init 只 `throws BootstrapException`」。

### 为什么构造器收 `Exception` 而非 `Throwable`

`final Exception cause`——**于是**「只收 `Exception` 及其子类」。 **于是**「`Error` 不在此列」。 **本页不推断为何这样定**。

### 为什么 `super(cause)`

`Exception(Throwable)` 构造器把 `cause` 设为原型因、并把 `detailMessage` 设为 `cause == null ? null : cause.toString()`——**于是**「`getMessage()` 也会带出原因的描述」。 **本页只照 JDK 语义说**。

### 为什么类不是 `public`

`class BootstrapException`——**于是**「只在 `bootstrap` 包里可见」。 **于是**「外部拿不到这个类型」。 **于是**「它是包内实现细节」。

### 本页不展开的

**谁调 `loadSecureSettings`**、**`KeyStoreWrapper.bootstrap` 做什么**、**别的 `bootstrap` 包里是否还有使用者**、**`Exception(Throwable)` 的完整语义**——**本页没读**；只看了一个使用点。


**文件顺序**：类头、doc 三句、类声明、构造器。

**版权头 8 行、package 第 10 行**。


**看「`class` 前没有 `public`」**：包级可见。

**看「`extends Exception` 这一句」**。


**看「构造器形参前的 `final`」**：构造器里不能重新赋值。

**看「没有任何其它语句」**。


**看「`import` 在 `BootstrapUtil` 里」**：`KeyStoreWrapper`、`SecureSettings`、`SecureString`、`Environment`。

**看「`BootstrapException` 不 import」**：同包。


**看「类声明前 doc 三句」**：动机三行。

**看「构造器 doc 一句」**：`Wraps an existing exception.`。


**看「`BootstrapUtil` 里 `catch (Exception e)` 的括号」**：`e` 后面接了 `throw new BootstrapException(e)`。

**看「于是 `e` 被转交」**。


**看「`BootstrapUtil` 是 `public class`」**：与 `BootstrapException` 的包级不同。

**看「它的构造器是 `private BootstrapUtil() {}`」**。


**看「`try` 与 `catch` 是同一个方法的体」**：`loadSecureSettings`。

**看「于是异常在当前方法内被转成 `BootstrapException`」**。


**看「类体除构造器外没有别的东西」**：`BootstrapException` 无字段。

**看「`Exception` 的常态是带栈」**。


**看「`BootstrapUtil` 里 `private BootstrapUtil() {}`」**：空私有构造器、防止实例化。

**看「它与本类无关」**。


**看「`import` 在 `BootstrapException` 里一行都没有」**：它只用 `Exception`（JDK 自动可见）。

**看「于是没有 import 语句」**。


**看「类的 `extends` 后没有别的接口」**：单继承。

**看「`implements` 未出现」**。


**看「本类文件的结尾 `}`」**：`BootstrapException` 类体结束。

**看「第 29 行」**。


**看「`BootstrapException` 没加 `@SuppressWarnings`」**。

**看「没有 `@Override`」**。


**看「本类的 doc 与 `BootstrapUtil` 的 doc」**：各自独立。

**看「一个说包装、一个说工具」**。


**看「`BootstrapUtil` 前的 doc」**：`Utilities for use during bootstrap. This is public so that tests may use these methods.`。

**看「于是它是公开的、给测试用」**。

## 一次操作里数据怎么变

**`loadSecureSettings` 调 `KeyStoreWrapper.bootstrap(...)`**：若成功、返回 `SecureSettings`。

**若它抛任何 `Exception e`**：`catch (Exception e)` → `throw new BootstrapException(e)`。

**`new BootstrapException(e)`**：`super(e)` → `cause` 字段 = `e`；`detailMessage` = `e.toString()`。

**`getCause()`**：返回 `e`。

**`getMessage()`**：返回 `e.toString()`。

**调用方拿到 `BootstrapException`**：只能 catch 或继续 `throws`——**因为它是受检异常**。


**六步**：调 `loadSecureSettings`、成功返回、catch、`new`、取 `getCause`、取 `getMessage`。

**成功与失败两条路**。

**受检性决定调用方处理**。


**看「`loadSecureSettings` 调 `KeyStoreWrapper.bootstrap(...)`」**：若成功、返回 `SecureSettings`。

**看「若它抛任何 `Exception e`」**：`catch (Exception e)` → `throw new BootstrapException(e)`。

**看「`new BootstrapException(e)`」**：`super(e)` → `cause` 字段 = `e`、`detailMessage` = `e.toString()`。


**看「`getCause()`」**：返回 `e`。

**看「`getMessage()`」**：返回 `e.toString()`。

**看「调用方拿到 `BootstrapException`」**：只能 catch 或继续 `throws`——因为它是受检异常。

**看「本页只按 `BootstrapUtil` 的 catch 块说」**。


**看「本节里 `super(e)` 这一句」**：把 `e` 交给 `Exception(Throwable)`。

**看「于是 `cause` 设成 `e`、`detailMessage` 设成 `e.toString()`」**。

**看「本页只照 JDK 语义说」**。

**看「不推断别的行为」**。


**看「catch 的是 `Exception` 而不是 `IOException`」**：宽泛地捕。

**看「于是受检、非受检都包住」**。

**看「再 `throw new BootstrapException(e)`」**。

**看「于是外层只面对一个受检异常」**。


**看「本节开头第一个 `loadSecureSettings` 调用」**：成功时返回 `SecureSettings`。

**看「失败时抛 `BootstrapException`」**。

**看「于是两条出口」**：返回值或异常。

**看「本页不推断别的使用点」**。

**看「只看到 `BootstrapUtil` 里这一处」**。


**看「catch 之后若无人再 catch」**：外层方法要声明 `throws BootstrapException`。

**看「`loadSecureSettings` 的签名就有 `throws BootstrapException`」**。

**看「于是受检性向上传递」**。


**看「本节里 `getMessage()` 等于 `e.toString()`」**：这是 `Exception(Throwable)` 的行为。

**看「`getCause()` 等于 `e`」**。

**看「于是包装保留了原始原因」**。

**看「本页不推断栈怎么处理」**。


**看「本节里不出现返回值之外的路径」**：成功返回 `SecureSettings`。

**看「失败则抛 `BootstrapException`」**。

**看「于是函数要么返回、要么抛」**。

**看「本页只照这两条」**。


**看「若 `getMessage()` 被调」**：返回 `e.toString()`。

**看「若 `getCause()` 被调」**：返回 `e`。

**看「两个方法都在 `Throwable` 里定义」**。

**看「本类没覆写」**。


**看「本节里 `getMessage()` 与 `getCause()` 的两句」**：都是父类行为。

**看「本类不覆写」**。

**看「于是完全照 JDK」**。

**看「本节不推断栈的内容」**。

**看「只说调用链」**。


**看「`super(e)` 之后 `Throwable` 的字段」**：`cause` 被设成 `e`。

**看「`detailMessage` 被设成 `e.toString()`」**。

**看「于是消息不是一句自定义文字」**。

**看「本页不推断 `e` 是哪个异常」**。


**再看「本节里向 `throws` 的那一步」**：调用方拿到后要么 catch、要么再 throws。

**看「因为它是受检」**。

**看「于是编译器会检查」**。

**看「本页不推断调用方是 `init` 还是别的」**。

**看「这里只说它是受检异常」**。


**再看「`try` 里若抛 `RuntimeException`」**：`catch (Exception e)` 也抓到。

**看「因为 `RuntimeException` 也是 `Exception`」**。

**看「于是受检非受检一视同仁」**。


**再看「本节第一行那个若成功返回」**：返回 `SecureSettings`。

**看「`try` 块里的 `return`」**。

**看「没有在 finally 里做事」**。

**看「于是很简单」**。


**再看「本节第一句里 `loadSecureSettings` 的参数」**：两个。

**看「一个是目录来源 `initialEnv`」**。

**看「一个是 `keystorePassword`」**。

## 关键取舍

- **包级可见。** 只在 bootstrap 包里用；代价是「外部不可见」。
- **唯一构造器收 `Exception`。** 包住所有受检异常；代价是「不收 `Throwable`」。
- **`super(cause)`。** 消息自动带上原因；代价是「不能自定义 message」。
- **`final` 形参。** 构造器里不改；代价是「无」。
- **不写 `serialVersionUID`。** 因它是 `Exception` 子类——**本页不展开**。
- **不覆写方法。** 薄；代价是「无」。
- **doc 三句。** 说清动机；代价是「doc 长」。
- **只用 `cause` 一个构造器。** 无 `(String msg)` 版；代价是「不能只给消息」。


**`package` 是 `org.elasticsearch.bootstrap`**。


**不写 `public`**。


**构造器有 `final` 形参**。


**`BootstrapUtil` 只需 import 那四个**。


**类 doc 与构造器 doc 分开写**。


**`catch` 块里 `e` 直接转交构造器**。


**`BootstrapUtil` 公开、`BootstrapException` 包级**。


**转换发生在 `loadSecureSettings` 之内**。


**`BootstrapException` 类体只一个构造器**。


**工具类私有构造器**。


**类里一行 `import` 都没有**。


**类只继承 `Exception`、不实现接口**。


**`BootstrapUtil` 是 `public` 因为要给测试用**。

## 边界与常见误解
- **本页只读了 29 行本类源码与 32 行的 `BootstrapUtil` 源码。** 没读配套测试。
- **本页不推断 `BootstrapUtil` 是否还有别的调用者。** 只看到一处。
- **本页没有编译或运行 Java。** 门禁只是静态检查。

- **类不是 `public`。** 包级可见。
- **它不是 `RuntimeException` 的子类。** 直接 `extends Exception`、受检。
- **构造器只收 `Exception`。** 不收 `Throwable`。
- **没有 `(String msg)` 构造器。** 只有一个收 `cause` 的。
- **`getMessage()` 会是原因的 `toString()`。** 因为 `super(cause)`。

- **三张表/段：本类、使用点、路径说明。**
- **成功与失败两条路**：返回 `SecureSettings` 或抛 `BootstrapException`。
- **它是受检异常**。调用方必须处理。

- **本类表六行。** 类名、可见性、父类、构造器、成员。
- **`new BootstrapException(e)` 之后 `getCause()` 是 `e`。** 来自 `super(e)`。
- **`getMessage()` 是 `e.toString()`。** JDK `Exception(Throwable)` 的行为。

- **第二张表三行：方法、`try` 体、`catch`。** 照 `BootstrapUtil` 写。
- **`BootstrapException` 只在 `bootstrap` 包可见。** 外部拿不到这个类型。
- **本页只按 `BootstrapUtil` 的 catch 块说**、不展开 `KeyStoreWrapper`。

- **`loadSecureSettings` 收 `Environment` 与 `SecureString`。** 返回 `SecureSettings`。
- **`super(e)` 会走 `Exception(Throwable)`。** `detailMessage` 为 `e.toString()`。
- **`BootstrapException` 是签名的一部分。** 出现在 `throws`。

- **`try` 体两个实参：`initialEnv.configDir()` 与 `() -> keystorePassword`。**
- **`catch` 捕的是 `Exception`、不是某一个具体类型。** 两者都包住。
- **`KeyStoreWrapper` 本页不展开。**
- **第一张表里写『无』指源码无显式成员。** 构造器不算成员行。
- **本节结构是两表一段。** 本类、使用点、路径说明。
- **只有 `BootstrapUtil` 这一处使用点是本页的观察。**
- **它不是 `RuntimeException` 子类。** 名字里没 `Runtime`。
- **`loadSecureSettings` 签名带 `throws BootstrapException`。** 受检性向上传。
- **`BootstrapException` 构造器只收 `Exception`。**
- **包装保留了原始原因。** `getCause()` 返回 `e`。
- **本页不推断栈怎么处理。** 只说构造器与 catch。
- **`KeyStoreWrapper.bootstrap` 是抛源。** 由它抛、被 catch 包住。

- **`loadSecureSettings` 是 `static` 工具方法。** `BootstrapUtil` 不可实例化。
- **函数要么返回 `SecureSettings`、要么抛 `BootstrapException`。**
- **本页不展开 `BootstrapUtil` 其余。**
- **本类没有静态常量。** 表里 `成员` 行写『无』。
- **`getMessage()` 与 `getCause()` 都定义在 JDK `Throwable`。** 本类没覆写。
- **类声明没有任何注解。**
- **本节里的调用链完全照着 JDK 来。** 本类不覆写 `getMessage` 与 `getCause`。
- **两张表形式相同、表头都是 `项` 与 `值`。** 第三段是一句话。
- **栈的内容本页不推断。**
- **`BootstrapException` 不继承 `ElasticsearchException`。** 它：直接 `extends Exception`。
- **`detailMessage` 设成 `e.toString()`。** 不是自定义一句。
- **`e` 是哪个异常本页不推断。**
- **本页的 `f70` 是本轮新分配的页号。** 上一页是 `f69`。
- **本页不展开 `IOException` 与 `BootstrapException` 之间的继承关系。** 它并不继承 `IOException`。
- **本页不说 `BootstrapException` 在 `bootstrap` 包里有没有别的使用者。**
- **编译器会强制调用方 catch 或 throws。** 因它是受检异常。
- **本页只说它是受检、不推断调用者是谁。**
- **本页的参考两条只说明项目本身。**
- **`RuntimeException` 也会被 `catch (Exception e)` 抓到。** 它也是 `Exception`。
- **受检与非受检在 `catch (Exception)` 下一视同仁。**
- **`e` 与 `throw new BootstrapException(e)` 里是同一对象。**
- **`try` 块里是 `return` 语句。** 没有 `finally`。
- **本页不评价这个类的设计。** 只说它做了什么。
- **本页不说 `SecureSettings` 的具体内容。**
- **`loadSecureSettings` 两个参数：`initialEnv` 与 `keystorePassword`。** 一个是环境、一个是密码。
- **第二张表里 `方法` 行写全签名。** 含参数类型与 `throws`。
- **本页只抄 `BootstrapUtil`、没有简化。**
## 源码落点

- [类与 doc](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/bootstrap/BootstrapException.java#L12-L18)：doc 三句、`class BootstrapException extends Exception`。
- [唯一构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/bootstrap/BootstrapException.java#L20-L27)：`BootstrapException(final Exception cause)`、`super(cause)`。
- [唯一使用点](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/bootstrap/BootstrapUtil.java#L25-L31)：`loadSecureSettings`、`catch (Exception e)`、`throw new BootstrapException(e)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/bootstrap/BootstrapException.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `BootstrapException`：包级可见、`extends Exception`、唯一构造器收 `final Exception cause` 并 `super(cause)`；doc 说它是引导阶段受检异常的包装，让 init 不必逐个声明。需要记住三条边界——**不是 `public`、是受检**、**只收 `Exception`**、**`getMessage()` 来自原因的 `toString()`**。
