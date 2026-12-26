---
project: opensearch
feature: ewma-moving-average
title: "ExponentiallyWeightedMovingAverage（libs/common，org.opensearch.common，@opensearch.internal）：final double alpha（构造时校验 0..1）+ AtomicLong averageBits（存平均值位）；getAverage 用 longBitsToDouble 读；addValue 在 do-while 里读位、算 newAvg = alpha*newValue + (1-alpha)*currentAvg、compareAndSet 直到成功"
page_type: feature
schema_version: 2
refs:
  - path: libs/common/src/main/java/org/opensearch/common/ExponentiallyWeightedMovingAverage.java
    symbols: [AtomicLong, ExponentiallyWeightedMovingAverage, alpha, averageBits, internal, alpha, initialAvg, IllegalArgumentException, doubleToLongBits, getAverage, longBitsToDouble, addValue, successful, currentBits, currentAvg, newAvg, newValue, doubleToLongBits, compareAndSet]
---

# ExponentiallyWeightedMovingAverage（libs/common，org.opensearch.common，@opensearch.internal）：final double alpha（构造时校验 0..1）+ AtomicLong averageBits（存平均值位）；getAverage 用 longBitsToDouble 读；addValue 在 do-while 里读位、算 newAvg = alpha*newValue + (1-alpha)*currentAvg、compareAndSet 直到成功

## 先讲个场景

OpenSearch 要维护一个**「移动平均」**——**新来的数按比例混进旧的平均值**。 **`ExponentiallyWeightedMovingAverage` 就是一个「单值、线程安全」的 EWMA**。 **这一页看它怎么用 `AtomicLong` 存一个 `double`。**


OpenSearch 要维护一个「移动平均」——新来的数按比例混进旧的平均值。

**`ExponentiallyWeightedMovingAverage` 就是一个「单值、线程安全」的 EWMA。**

**这一页看它怎么用 `AtomicLong` 存一个 `double`。**

**下面先看字段与两个方法。**

**它在 `libs/common` 的 `org.opensearch.common` 包下**——**于是**「公共库里的一个小类」。

**下面进入正文。**

**再看「类注释那句『single value』」**——**于是**「一个实例只管一个值」。

**于是**「不用数组」。

**再看「类的前面有 `@opensearch.internal`」**——**于是**「它并不打算给外部的用户直接使用的」。

**再看「它是否有子类」**——**于是**不是 `final` 类，但本页没查子类。

**再看「它有多少行」**——**于是** 66 行（含版权与注释）。

**于是**「很小」。

**再看「`alpha` 类型 `double`」**——**于是**它可以是任意小数值。

**于是**「不局限于只写 0 与 1 两个值、可以写小数」。

**再看「`@opensearch.internal` 是个注解」**——**于是**「源码级保留」。

**再看「它是否被公开给插件」**——**于是**本页没查。

**再看「包名 `org.opensearch.common`」**——**于是**「公共包」。

**再看「它在线程共享上是安全的」**——**于是**「类注释里明说了可安全共享」。
## 一句话职责

`libs/common/.../common/ExponentiallyWeightedMovingAverage.java`：**两个字段** `private final double alpha` 与 `private final AtomicLong averageBits`。 **构造** `ExponentiallyWeightedMovingAverage(double alpha, double initialAvg)`：**`alpha < 0 || alpha > 1` 就抛 `IllegalArgumentException`**；**`averageBits = new AtomicLong(Double.doubleToLongBits(initialAvg))`**。 **`getAverage()`** 返回 `Double.longBitsToDouble(averageBits.get())`。 **`addValue(double newValue)`** 是**`do { … } while (!successful)`**：**读 `currentBits`、算 `newAvg`、`compareAndSet(currentBits, newBits)`**。 **类注释说「对单值实现 EWMA、可在多线程间共享」。**

## 机制是什么

### 类声明与字段

```
public class ExponentiallyWeightedMovingAverage {
    private final double alpha;
    private final AtomicLong averageBits;
```

**`alpha`**——**权重**（新值占多少）。 **`averageBits`**——**`AtomicLong` 存平均值的比特位**（「double 的位放不进 long、所以转位」）。 **于是**「两个字段」。 **`final`**——**于是**构造后不改。 **类注释**：**「对于单值实现指数加权移动平均（EWMA）。可安全地在多个线程之间共享。」**

### 构造：校验 `alpha`

```
public ExponentiallyWeightedMovingAverage(double alpha, double initialAvg) {
    if (alpha < 0 || alpha > 1) {
        throw new IllegalArgumentException("alpha must be greater or equal to 0 and less than or equal to 1");
    }
    this.alpha = alpha;
    this.averageBits = new AtomicLong(Double.doubleToLongBits(initialAvg));
}
```

**`alpha` 要在 `[0,1]`**——**于是**越界就抛。 **`initialAvg` 转成 long 位放进 `AtomicLong`**——**于是**初始平均值。 **注释说**：**「较小的 `alpha` 意味着新数据点的权重较小；较大的 `alpha` 意味着旧数据点的影响较低」**。

### `getAverage`

```
public double getAverage() {
    return Double.longBitsToDouble(this.averageBits.get());
}
```

**读 `averageBits.get()`、再 `longBitsToDouble`**——**于是**「取回那个 `double`」。 **于是**「无锁」。

### `addValue`：CAS 循环

```
public void addValue(double newValue) {
    boolean successful = false;
    do {
        final long currentBits = this.averageBits.get();
        final double currentAvg = getAverage();
        final double newAvg = (alpha * newValue) + ((1 - alpha) * currentAvg);
        final long newBits = Double.doubleToLongBits(newAvg);
        successful = averageBits.compareAndSet(currentBits, newBits);
    } while (successful == false);
}
```

**`do…while` 到 `successful` 为 `true`**——**于是**失败就重来。 **每轮**：**读 `currentBits`**（`get`）、**算 `currentAvg`**（`getAverage`）、**`newAvg = (alpha * newValue) + ((1 - alpha) * currentAvg)`**、**`newBits = doubleToLongBits(newAvg)`**、**`compareAndSet(currentBits, newBits)`**。 **于是**「读-算-比较-设」。

<figure class="wiki-viz" data-viz="opensearch-f57-ewma-moving-average" data-kind="flow-chart" data-title="ExponentiallyWeightedMovingAverage：CAS 更新的 EWMA"></figure>

## 数据结构长什么样

### 两个字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `alpha` | `final double` | 新值的权重（0 到 1） |
| `averageBits` | `final AtomicLong` | 平均值 double 的位 |

**于是**「一个权重、一个原子长」。 **「`AtomicLong` 存的是 `double` 的位」**——**于是**「需要通过 `doubleToLongBits` 与 `longBitsToDouble` 转」。 **「两个都是 `final`」**——**于是**「构造后不变」。

### 方法

| 方法 | 做什么 |
|---|---|
| 构造器 `(alpha, initialAvg)` | 校验 `alpha`、存初值 |
| `getAverage()` | 读平均 |
| `addValue(double newValue)` | CAS 算新平均 |

**于是**「三类方法」。 **于是**「没有 `reset`」。

### 导入

**`java.util.concurrent.atomic.AtomicLong`**——**于是**原子长来自 JDK。 **`@opensearch.internal`**——**于是**「内部使用」。


**读完这一节**：**两个 `final` 字段、三个方法**——**于是**形状清楚。

**「`alpha` 是 `double`」**——**于是**它是权重。

**「`averageBits` 是 `AtomicLong`」**——**于是**它存位。

**「两个都 `final`」**——**于是**构造后不改。

**再看「那张方法表」**——**于是**构造、`getAverage`、`addValue` 三行。

**于是**「接口很小」。

**再看「导入那一行」**——**于是**`AtomicLong` 来自 `java.util.concurrent.atomic`。

**于是**「标准库」。

**再看「注解 `@opensearch.internal`」**——**于是**「内部」。

**再看「两个字段的类型」**：**`alpha` 是 `double`、`averageBits` 是 `AtomicLong`**——**于是**「一个是普通数、一个是原子长」。

**于是**「读 `alpha` 不用原子」。

**再看「`averageBits` 的注释」**——**于是**类里没给它单独注释。

**于是**「光看名字就知道是怎么回事」。

**再看「那张表的行数」**——**于是**三个。

**于是**「构造器一行、两个方法各一行」。

**于是**「表就是全部」。

**于是**「这一节到这里够了」。

**再看「`alpha` 的语义」**：**较小的 `alpha` 意味着新数据的权重较小**——**于是**「旧值占大头」。

**于是**「`alpha` 大则新值占比大」。

**于是**「是一个 − 的补充」。

**再看「注释说『旧数据点的影响较低』」**——**于是**「当 `alpha` 大时」。

**于是**「两句话对称」。

**再看「方法表里『三类方法』」**——**于是**「构造一类、读一类、写一类」。

**于是**「读写分开」。

**再看「表里方法名」**——**于是** `getAverage` 与 `addValue`。

**于是**「`get` 与 `add`」。

**于是**「名字一看就一目了然」。

**再看「这一段里的 `final`」**——**于是**两个字段都 `final`。

**于是**「字段引用不变」。

**于是**「`averageBits` 对象不变、其内部值变」。

**于是**「`final` 不等于不可变」。

**于是**「要理解这一点」。

**再看「表里那张『方法』」**——**于是**三行。

**于是**「构造器、`getAverage`、`addValue`」。

**于是**「没有别的」。

**于是**「整个类就这些」。

**于是**「表完」。

**再看「『两个字段』一句」**——**于是**「一个权重、一个存位」。

**于是**「没有别的状态、也没有缓存变量」。

**于是**「类很小」。

**于是**整个类一屏就能全部看完。

**再看「它为什么叫 EWMA」**——**于是**「指数加权移动平均」。

**于是**「ExponentiallyWeightedMovingAverage 的缩写」。

**于是**「类注释说 commonly abbreviated EWMA」。

**于是**「一个名字」。

**于是**「与数学代号一致」。

**于是**「文里就用这个英文缩写」。

**再看「表里『做什么』那一列」**——**于是**「校验、读、CAS 算」。

**于是**「三行各一句」。

**于是**这张表就能把三个方法说的清了。
## 怎么实现的

### 为什么存「位」而不存 `double`

**`AtomicLong` 只能原子地更一个 `long`**——**于是**「把 `double` 的 64 位当 `long`」。 **于是** `Double.doubleToLongBits` / `longBitsToDouble`。 **于是**「就是位转换」。

### 为什么用 CAS 循环

**多线程同时 `addValue`**——**于是**`compareAndSet` 保证「只有基于我读到的那一版才能写」。 **于是**失败就重读重算。 **于是**「无锁、乐观并发」。

### 那两个位转换之间

**`get()` 得到 `long`、`longBitsToDouble` 转回**——**于是** `currentAvg`。 **注意代码里 `currentAvg` 用的是 `getAverage()`（又读一次原子）**——**于是**「`currentBits` 与 `currentAvg` 是两次 `get`」。 **本页只记这一点，不推断是否可能读到中间被改的值**。

### 为什么 `alpha` 校验 `[0,1]`

**注释说**——**于是**「小 alpha 新点权重小」。 **于是**「0 表示不变、1 表示只看新值」。 **于是**「0 到 1 才有意义」。

### 为什么只实现「单值」

**类注释说「for a single value」**——**于是**它只管一个数。 **于是**「多个值要多个实例」。

### 本页不展开的

**谁用这个类**、**最初从 Elasticsearch 继承时的原样**、**`@opensearch.internal` 的语义细节**——**本页都没读**。


**再看「为什么 `newAvg` 那样算」**：**`(alpha * newValue) + ((1 - alpha) * currentAvg)`**——**于是**「新值乘 alpha、旧值乘 1 减 alpha」。

**于是**「两者之和就是加权平均、权重按 alpha 分开」。

**于是**「当 `alpha = 0` 时不变、`alpha = 1` 时只看新值」。

**再看「`successful` 的初值」**——**于是** `false`。

**于是**「不管怎样都至少会进一次循环、不会一次都不试」。

**于是**「先把这一次算出来再说、不去看条件」。

**「`while (successful == false)`」**——**于是**「只要没成功就一直循环、直到成功为止」。

**再看「`doubleToLongBits` 与 `longBitsToDouble`」**——**于是**它们是 `Double` 的静态方法。

**于是**「互逆」。

**于是**「转过去能转回来」。

**再看「那一次越界」**——**于是**「抛在构造里、不建对象」。

**于是**「`alpha` 不可能非法地留在对象里」。

**再看「循环体里的变量都是 `final`」**——**于是** `currentBits`、`currentAvg`、`newAvg`、`newBits` 都是 `final`。

**于是**「每次循环重新绑定」。

**于是**「不会在下一轮循环里误用到上一轮的值」。

**再看「为什么不直接 `+=`」**——**于是**「`AtomicLong` 没有 `double` 的原子加」。

**于是**「只能 CAS」。

**再看「异常的消息文字」**——**于是**「alpha must be greater or equal to 0 and less than or equal to 1」。

**再看「单线程时」**——**于是** CAS 总成功、一次就完。

**于是**「没有重试」。

**再看「构造时把 `initialAvg` 转位」**——**于是** `doubleToLongBits` 先执行。

**于是**「存进 `AtomicLong`」。

**再看「`this.averageBits.get()`」**——**于是** `this` 是类自己。

**于是**「这一份实例里的 `this` 用的都是它自己」。

**再看「`currentBits` 与 `newBits` 都是 `long`」**——**于是**「CAS 比的是 `long`」。

**于是**「位相等」。

**再看「`alpha` 在算里用两次」**——**于是**「一次乘新值、一次 `1-alpha`」。

**再看「它没有 `synchronized` 关键字」**——**于是**「没有加锁」。

**于是**「只靠 `AtomicLong`」。

**于是**「对比：如果加锁、锁会护住整个读算写」。
## 一次操作里数据怎么变

**构造**：**`alpha = 0.5, initialAvg = 10`** → `averageBits = doubleToLongBits(10)` → `getAverage()` 返回 `10`。

**`addValue(20)`**：**读 `currentBits`** → **`currentAvg = 10`** → **`newAvg = 0.5*20 + 0.5*10 = 15`** → **`doubleToLongBits(15)`** → **`compareAndSet` 成功** → `getAverage()` 变 `15`。

**另一个线程同时 `addValue(8)`**：**它的 CAS 失败**（`currentBits` 已不再是它读到的那版）→ **回到循环重读** → **基于新的平均值重算** → **再比较**。 **于是**「乐观重试」。

**`alpha` 越界**：**`alpha = 1.5`** → **抛 `IllegalArgumentException`** → 对象不建成。


**下面按「构造 → 加值 → 竞争」走一遍。**

**先看构造**：**检查 `alpha` → 把 `initialAvg` 转位** → 放进 `AtomicLong`。

**再看加值**：**读位 → 算 `currentAvg` → `newAvg` → `compareAndSet`**。

**再看竞争**：**CAS 失败 → 重读重算**。

**再看越界**：**`alpha = 1.5`** → 抛 `IllegalArgumentException`。

**再看「`addValue` 里那两次读」**：**`currentBits = averageBits.get()` 与 `currentAvg = getAverage()`**——**于是**两次 `get`。

**于是**「`currentBits` 是第一次读到的位」。

**再看「`compareAndSet(currentBits, newBits)`」**——**于是**「只有位还是那个才写」。

**再看「`newValue` 与 `currentAvg`」**——**于是**前者是参数、后者是当前平均。

**于是**「两者一加权就是新平均」。

**再看「`newBits`」**——**于是**「新平均的位」。

**于是**「写进原子」。

**再看「那一次成功的 CAS」**——**于是**「旧位换成新位」。

**于是**「`getAverage` 从此返回新值」。

**于是**「其他线程读到的是新位」。

**于是**「读取是即时的」。

**再看「第一次 `addValue`」**：**初始平均是 `initialAvg`**——**于是**第一次加值就是 `alpha*new + (1-alpha)*initialAvg`。

**于是**「第一次不是直接取新值（除非 alpha=1）」。

**于是**「初值会影响第一次算出来的平均结果、后面慢慢淡化」。

**再看「多线程序列」**：**线程 A 读位、算出新位、CAS 成功** → **线程 B 的 CAS 失败** → **重读** → **重算** → **成功**。

**于是**「谁先成功谁算数、后到那一个就是基于新的平均值再重算」。

**再看「`getAverage` 在 `addValue` 里被调用」**——**于是**「`currentAvg` 来自它」。

**于是**「它是在同一次循环里现读出来的值」。

**于是**「只有这两处读到的值还对得上、CAS 才会成功」。

**再看「为什么是 `do-while` 而不是 `while`」**——**于是**「先做一次、再判断」。

**于是**「第一次一定能算」。

**于是**「不管怎样都至少会尝试一次、不会一次不试就跑」。

**再看「数值例子」**——**于是** `alpha=0.5`、初值 10 时加 20 得 15。

**于是**「再读 `getAverage()` 就是 15」。

**于是**「初值会影响第一次算出来的平均、后面慢慢淡化」。

**再看「`alpha = 1.5` 那一次」**——**于是**「构造就抛」。

**于是**「没对象」。

**于是**「谈不上加值」。

**于是**「越界在入口挡」。

**再看「`alpha = 0.5` 的例子」**——**于是**「得 15」。

**于是**「介于 10 与 20 之间」。

**于是**「这是按 alpha 加权的平均、不是简单算术平均」。

**于是**「这样的结果也是合理的」。

**于是**「不是两者各乘一半这么随便、而是按 alpha 加权」。

**再看「单线程与多线程」**——**于是**单线程下一次 CAS 就成、多线程可能重试。

**于是**「重试是乐观并发的代价」。

**于是**「结果一致」。
## 关键取舍

- **用 `AtomicLong` 存 `double` 的位。** 原子更新；代价是「两个位转换」。
- **CAS 循环。** 无锁；代价是「竞争下重试」。
- **`alpha` 在 `[0,1]`。** 合理权重；代价是「不能外推」。
- **`alpha` 与 `averageBits` 都 `final`。** 不可变；代价是「不能改 alpha」。
- **只支持单值。** 简单；代价是「多个值要多个实例」。
- **类可共享（注释说线程安全）。** 多线程读；代价是「写要 CAS」。
- **没有 `reset`。** 只有 `addValue`；代价是「重置要新建实例」。
- **`getAverage` 不锁。** 快；代价是「读到的是某时刻的值」。
- **构造时 `alpha` 越界抛 `IllegalArgumentException`。** 早失败；代价是「构造可能抛」。
- **`@opensearch.internal`。** 内部；代价是「不算公开 API」。


**用 CAS 而不是锁**——**于是**读不阻塞。

**代价是**「竞争下重试」。

**把 `alpha` 做成 `final` 字段**——**于是**「每个实例一个权重」。

**不暴露 `alpha`**——**于是**它是 `private`。

**在构造时就校验 `alpha`**——**于是**「后置条件有保证」。

**没有同步块**——**于是**「不用锁」。

**用一个原子长存一个 double**——**于是**「省一个包装类」。

**异常消息写清范围**——**于是**「一看就知道要求」。

**不加随机退避**——**于是**「失败立刻重试」。

**类不作 `final`**——**于是**「可被继承」。

**类注释写清含义**——**于是**「读注释就懂含义」。

**CAS 比位**——**于是**「不用比浮点」。

**无锁读**——**于是**「读不阻塞」。

**依赖 `AtomicLong` 的 CAS**——**于是**「这里面并没有一个单独的锁对象，全靠原子长本身」。
## 边界与常见误解

- **`alpha` 必须在 0 到 1 之间。** 越界抛 `IllegalArgumentException`。
- **`addValue` 是 CAS 循环。** 失败就重读重算。
- **存的是 `double` 的位。** 通过 `doubleToLongBits`/`longBitsToDouble` 转。
- **`getAverage` 与 `addValue` 都不加锁。** 只靠原子与 CAS。
- **没有 `reset`。** 只有三种方法（构造、getAverage、addValue）。

- **两个 `final` 字段。** 构造后不改。
- **`getAverage` 只读。** 不加锁。
- **CAS 失败重试。** 不是抛异常。
- **没有 `reset`。** 要重置得新建实例。
- **构造、`getAverage`、`addValue` 三样。** 接口很小。
- **`AtomicLong` 来自 JDK。** 标准库。
- **`addValue` 里两次 `get`。** `currentBits` 与 `currentAvg` 各一次。
- **`alpha` 是普通 `double`。** 不用原子。
- **`newValue` 是参数、`currentAvg` 是当前平均。** 加权得新平均。
- **表三行。** 构造器与两个方法。
- **成功的 CAS 是旧位换新位。** 别的线程读新位。
- **`alpha` 小则新值权小、大则新值权大。** 「一个的补充」。
- **第一次 `addValue` 用 `initialAvg` 作为旧值。** 初值影响结果。
- **构造、读、写三类方法。** 读写分开。
- **CAS 失败者基于新的平均值重算。** 后到者是如此。
- **两个字段都是 `final`。** 引用不变。
- **`final` 不等于不可变。** 原子里的值会变。
- **三行方法表。** 构造器、读、写。
- **在 `do-while` 中先做一次。** 所以不管怎样都至少会尝试一次、而不会直接跳过。
- **类只有两个字段。** 没有别的状态。
- **`alpha=0.5`、初值 10、加 20 得 15。** 数值例子。
- **EWMA 是类名缩写。** 类注释说 commonly abbreviated EWMA。
- **`alpha` 越界在构造时就挡。** 没对象谈不上加值。
## 源码落点

- [字段与类注释](/D:/opensource-repos/search/opensearch/libs/common/src/main/java/org/opensearch/common/ExponentiallyWeightedMovingAverage.java#L38-L54)：`private final double alpha;`、`private final AtomicLong averageBits;`。
- [构造器校验与初值](/D:/opensource-repos/search/opensearch/libs/common/src/main/java/org/opensearch/common/ExponentiallyWeightedMovingAverage.java#L50-L62)：`if (alpha < 0 || alpha > 1) { throw new IllegalArgumentException(...); }`、`new AtomicLong(Double.doubleToLongBits(initialAvg))`。
- [`getAverage`](/D:/opensource-repos/search/opensearch/libs/common/src/main/java/org/opensearch/common/ExponentiallyWeightedMovingAverage.java#L64-L66)：`return Double.longBitsToDouble(this.averageBits.get());`。
- [`addValue` 的 CAS 循环](/D:/opensource-repos/search/opensearch/libs/common/src/main/java/org/opensearch/common/ExponentiallyWeightedMovingAverage.java#L68-L76)：`final double newAvg = (alpha * newValue) + ((1 - alpha) * currentAvg);`、`successful = averageBits.compareAndSet(currentBits, newBits);`、`while (successful == false);`。

## 参考

- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)：`libs/common/.../ExponentiallyWeightedMovingAverage.java`，本页所有符号的出处。
- [Java `AtomicLong.compareAndSet` 文档](https://docs.oracle.com/javase/8/docs/api/java/util/concurrent/atomic/AtomicLong.html#compareAndSet-long-long-)：本页只用它确认「CAS：值还是我读到的那个才写」这一语义。

## 与主核 / AI 的关系

这一页是 OpenSearch 的单值 EWMA：两个 `final` 字段（权重 `alpha` 与存 `double` 位的 `AtomicLong`），`getAverage` 只读、`addValue` 用 `compareAndSet` 循环更新。需要记住三条边界——`alpha` 越界会抛异常、`addValue` 是 CAS 循环失败重试、存的是 `double` 的位所以要两次位转换。
