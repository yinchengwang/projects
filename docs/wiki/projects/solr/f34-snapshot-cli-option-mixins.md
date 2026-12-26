---
project: solr
feature: snapshot-cli-option-mixins
title: "三个快照子命令共用的两个 picocli 混入：SnapshotNameOptions 只装一个必填的 --snapshot-name 字段（paramLabel NAME），被 create / delete / describe 三处用 @Mixin 混入；RecursiveOption 装一个 -r/--recursive 的 boolean，给 ZooKeeper 的 cp / ls / rm 三个子命令用"
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/cli/SnapshotNameOptions.java
    symbols: [SnapshotNameOptions, CommandLine, Option, names, required, paramLabel, description, name, String]
  - path: solr/core/src/java/org/apache/solr/cli/RecursiveOption.java
    symbols: [RecursiveOption, CommandLine, Option, names, description, recursive, boolean]
  - path: solr/core/src/java/org/apache/solr/cli/SnapshotDeleteTool.java
    symbols: [SnapshotDeleteTool, SnapshotDeleteParams, Mixin, SnapshotNameOptions, CollectionNameOptions, CredentialsOptions, ConnectionOptions, ArgGroup]
  - path: solr/core/src/java/org/apache/solr/cli/SnapshotCreateTool.java
    symbols: [SnapshotCreateTool, SnapshotCreateParams, Mixin, SnapshotNameOptions, CollectionNameOptions, CredentialsOptions, ConnectionOptions, ArgGroup]
  - path: solr/core/src/java/org/apache/solr/cli/SnapshotDescribeTool.java
    symbols: [SnapshotDescribeTool, Mixin, SnapshotNameOptions]
---

# 三个快照子命令共用的两个 picocli 混入：SnapshotNameOptions 只装一个必填的 --snapshot-name 字段（paramLabel NAME），被 create / delete / describe 三处用 @Mixin 混入；RecursiveOption 装一个 -r/--recursive 的 boolean，给 ZooKeeper 的 cp / ls / rm 三个子命令用

## 先讲个场景

Solr 的命令行工具有一批子命令：**`snapshot create`、`snapshot delete`、`snapshot describe`** 都要一个「快照名」。**若每个命令各写一遍同样的选项注解**——**同一个名字、同一个说明**就会分成三份、容易写歪。 **于是把那个选项提出来、做成一个「混入类」。**



Solr 的命令行工具里，好几个子命令都要同一个选项，写三遍容易写歪。


于是把那个选项提成一个只装一个字段的小类，各子命令把它注进来即可。


这类小类每个文件只有二十来行，命名空间都在同一个包里，互相可以看见。


下面把这两个混入类与它们的三个使用处分别看一遍。


这一页只讲这两个类与它们被混入的地方，不涉及命令怎么执行。


另外，那个递归开关与快照名没有关系，只是刚好用同样的写法；下面会先说快照的那个。

第二层麻烦是**「ZooKeeper 那几个子命令也有同样的开关」**：递归。**
## 一句话职责

`SnapshotNameOptions` 是一个**包级私有**的小类，里面只有一个带 `@CommandLine.Option` 的 `String name` 字段（`--snapshot-name`、`required = true`、`paramLabel = "NAME"`）。三个快照子命令各用一个 `@picocli.CommandLine.Mixin private SnapshotNameOptions snapshot;` 把它混进来。另有一个同类的 `RecursiveOption`（`-r` / `--recursive`，`boolean recursive`），给 ZooKeeper 的 `cp` / `ls` / `rm` 用。

概括起来，这段代码的职责就是把一个或两个命令行选项封装成可混入的小类而已。


这一段先说清两个类各自是干什么的，后面再讲细节。


## 机制是什么

### `SnapshotNameOptions` 整个类

```
class SnapshotNameOptions {
  @CommandLine.Option(
      names = "--snapshot-name",
      required = true,
      paramLabel = "NAME",
      description = "Name of the snapshot.")
  String name;
}
```

**一个类、一个字段、一个注解。** **注解四样**：**名字是 `--snapshot-name`**（带连字符，是长选项）、**`required = true`**（不给就报错）、**`paramLabel = "NAME"`**（帮助里那个占位符是大写 NAME）、**`description`**（「Name of the snapshot.」）。

**「类是包级私有」**——**`class SnapshotNameOptions` 前面没有 `public`**——**于是**它只在 `org.apache.solr.cli` 包里能被看见。 **而 `RecursiveOption` 是 `public class`**——**两者可见性不同**。

### 混入：`@picocli.CommandLine.Mixin`

```
@picocli.CommandLine.Mixin private SnapshotNameOptions snapshot;
```

**三个快照工具里都有这么一行**——**把它作为一个字段**。 **picocli 会把这个字段里的 `@Option` 当作这个命令自己的选项来解析——这就是「混入」。**

**「字段本身是 `private`」**——**于是**外面（别的类）不能直接 `tool.snapshot.name`。 **同包内或类内才可见。**

### 那个类在三个工具里

**`SnapshotDeleteTool` / `SnapshotCreateTool` / `SnapshotDescribeTool`**——**各有一个 `SnapshotNameOptions snapshot` 字段**。 **于是**三个子命令在 `--help` 里都出现 `--snapshot-name`，且是必填。

**「`SnapshotDeleteTool` 里另有一个 `SnapshotDeleteParams` 的 `record`」**——**其字段是 `(String solrUrl, String credentials, String collectionName, String snapshotName)`**——**于是**「参数记录」与「命令行字段」是两份、分开的（注释说「independent of the command line parser」）。 **同样 `SnapshotCreateTool` 有 `SnapshotCreateParams`。**

### 三个工具还有别的混入

**`SnapshotDeleteTool` 的几个字段**：

```
@picocli.CommandLine.ArgGroup(exclusive = true, multiplicity = "0..1") private ConnectionOptions connectionOptions;
@picocli.CommandLine.Mixin private CredentialsOptions credentialsOptions;
@picocli.CommandLine.Mixin private CollectionNameOptions collection;
@picocli.CommandLine.Mixin private SnapshotNameOptions snapshot;
```

**`ConnectionOptions` 用的是 `@ArgGroup`**（一个「参数组」、`exclusive = true`、`multiplicity = "0..1"`）——**于是**它那组是互斥、可选的。 **另三个是 `@Mixin`。** **于是**同一个命令上「组合」与「混入」两种用法都有。

**`SnapshotCreateTool` 里有同样的一组**——**于是** create 与 delete 的选项结构一致。

### `RecursiveOption` 整个类

```
public class RecursiveOption {
  @CommandLine.Option(
      names = {"-r", "--recursive"},
      description = "Apply the command recursively.")
  public boolean recursive;
}
```

**两个名字**：**短选项 `-r`、长选项 `--recursive`**——**一组 `names`**。 **字段是 `public boolean recursive`**——**一个开关**（没写 `required`、所以默认可选）。 **于是**「带不带 `-r`」决定那个布尔。

**注释说它是给「ZooKeeper 子命令里支持递归遍历的（cp、ls、rm）」用的**。

<figure class="wiki-viz" data-viz="solr-f34-snapshot-cli-mixin" data-kind="flow-chart" data-title="三个快照命令共用的一个选项：--snapshot-name"></figure>

<figure class="wiki-viz" data-viz="solr-f34-mixin-vs-arggroup" data-kind="matrix-grid" data-title="两种组合方式：@Mixin 平铺、@ArgGroup 互斥"></figure>

### 对比：一个私有、一个公开

**`SnapshotNameOptions` 包级私有、字段 `String name` 私有；`RecursiveOption` 是 `public`、字段也 `public`。** **于是**两者是两种「混入类」的风格。



再往下看之前，先记住两件事：一个是必填的字符串，一个是可选的布尔开关。


读完下面几段，你会发现它们几乎没有自己的行为，只是注解的容器而已。

把这两层放在一起看，这一页是**两个命令行选项的混入类**。**
## 数据结构长什么样

### `SnapshotNameOptions` 只有一个字段

**`String name`**——**没写初始值**——**于是**不给选项时它是 `null`（在注解 `required` 之前）。 **而 `required = true` 让 picocli 解析时拒绝缺失。**

### `RecursiveOption` 只有一个字段

**`boolean recursive`**——**默认 `false`。** **于是**不带开关就是「不递归」。

### 那个 `@CommandLine.Option` 的几样属性

**`names`、`required`、`paramLabel`、`description`**——**四个**。 **`RecursiveOption` 那个少了 `required` 与 `paramLabel`**——**只有名字与说明。** **于是**它不要求参数值。

### 三个快照工具里那个 `snapshot` 字段

**是 `private` 的**——**于是**同一个类里才能读 `snapshot.name`。 **而 `SnapshotDeleteParams` 那个 `record` 把这些值聚成一份不可变参数**——**于是**「命令行」与「业务参数」之间有一次转换（本页不展开那转换在哪）。


### 两个混入类都是「一个字段一个类」

**没有任何方法。** **于是**它们只是「注解的载体」。**

### `SnapshotNameOptions` 字段的可见性

**`String name;` 没写修饰符**——**于是**包内可见。**

### `RecursiveOption` 的字段是 `public`


这两个类的形状都很扁平：一个字段、一个注解，没有别的方法或成员。


两个字段的类型也不一样：一个是字符串、一个是布尔开关，正好对应两种选项。


那个注解放在字段上而不是构造函数上，这也决定了它走的是「字段注入」而不是「参数注入」。


那两个字段本身没有校验逻辑，只负责接住命令行里给出的值，合法与否交给解析器判断。


这一节想说的只有一句：两个混入类都只有一只字段，别无他物；下面的内容再展开它们被谁用了。


上面说的这些东西加起来只有两个字段，而且类型各不相同，一个是字符串、一个是布尔。


那个 `@Option` 注解本身不是字段，它只是附加在字段上的元数据，由解析器在运行时读取。


那两个类都是平铺的小结构，没有嵌套、也没有指针，别的什么都没带。


那个包下面像这样的小类还有好几个，每个只装一到两个命令行选项，命名也都以 Options 或 Option 结尾。


这一段说的都是字段这一层，下一段再去看它们的方法层面；其实方法也不多。


记住那个字段的类型与名字：name 是字符串，recursive 是布尔值，两个都要靠注解才能被认出。


读到这里，字段层面该说的都说了，下面看它们各自的生命周期如何。

**`public boolean recursive;`**——**于是**谁都能读它、改它。**
## 怎么实现的

### 为什么用「混入」而不是继承

**三个子命令各有自己的父类**——**若靠继承来共享选项，就得多一层。** **于是**用 picocli 的 `@Mixin`：组合而非继承。 **于是**一个类可以混入好几个（连接、凭据、集合名、快照名）。

### 为什么 `SnapshotDeleteParams` 要独立成 record

**注释说「independent of the command line parser」**——**于是**参数记录不需要知道 picocli 的注解。 **于是**测试或其它代码也能直接构造它。

### 为什么 `ConnectionOptions` 是 `@ArgGroup` 而不是 `@Mixin`

**它是互斥的一组**（`exclusive = true`、`multiplicity = "0..1"`）——**于是**「几种连接方式只能选一种」。 **而 `@Mixin` 是把选项**平铺**到命令上——**于是**它不适合「互斥」。**

### 本页不展开的

**`CollectionNameOptions` 与 `CredentialsOptions` 里有哪些字段**、**`SnapshotDeleteTool` 怎么执行请求**——**本页都没读。**



之所以把说明文字也写进注解，是为的是命令行帮助里能原样显示那一句英语。


要复用它，只需三个快照工具类里各写上一个带注解的字段，不太费事。


还有一个细节，那个 picocli 的注解写的是全限定名而不是导入后的短名。


所以这段实现几乎没什么可讲的：一个字段加一个注解，然后被别处引用。


这里没有手工的 `Option` 构造，一切都交给注解声明，这也是整个包一致的写法。


这也意味着，若以后要给选项改描述，只需改这一处小类，三个命令的帮助会一起变。

**两个混入类加起来几十行**——**都很短。**
## 一次操作里数据怎么变

**用户敲 `snapshot delete --snapshot-name snap1 …`**：picocli 解析到 `SnapshotNameOptions.name` = `"snap1"`。 **不给 `--snapshot-name`** → `required = true` 让它报错。 **给了空值** → 本页不推断。

**用户敲 `zk rm -r /path`**：`RecursiveOption.recursive` = `true`。 **不敲 `-r`** → `false`。

**三个快照命令的 `--help`** 里都出现 `--snapshot-name`、`NAME` 与「Name of the snapshot.」。


**再看「`snapshot describe` 也用同一个混入」**：**同样一个 `--snapshot-name` 选项**——**于是**三个命令的行为一致。**


下面把一次命令行解析里那个字段如何被填、什么时候报错说一下。


不带值时，必填那个会让解析失败，而布尔开关只会在不写时保持默认的假。


还有一处是把命令行值抄进那个 record 里，抄过去之后两边就各自独立了。


注意到三个快照子命令的选项里还有凭据与集合名，它们也走同样的混入方式。


例如敲下一个快照删除命令，那个名字会被文字地填进字段，随后那段字符串再进到 record 里。


另外，那个布尔开关的字段名与长选项同名，读代码时一眼就能对上。


若哪个子命令忘了混入快照名那个字段，那它就不会出现这个选项、解析时会报未知参数。


注意那个 describe 子命令的细节本页没有读完，只看了它混入快照名那一行。


还有一点：这些例子都是按代码推出来的，本页并没有运行过这些命令。


若是用户把 --snapshot-name 写在 --collection 之前或之后，对结果都没有影响，顺序无关。


还有一点要提醒：同一个选项名在三个命令里都出现，是因为共用同一个类，而不是各自重复声明。


下面再总结一遍：解析命令时只涉及这三个小类的字段，别处不会改动它们。


还有一个小细节：混入的字段第一次被解析时才被赋值，在那之前它只是默认的空值，没有任何有效内容。


若是把 -r 换成 --recursive，也会得到同样的效果，两种写法都可以。


至于那个快照名是必填的、而递归开关是可选的，这两者在命令行的体验上差别很明显，也值得留意。

**一个细节是「`ConnectionOptions` 是个 `@ArgGroup`」**：**它不是 `@Mixin`**——**于是**那一组是「互斥」的。**
## 关键取舍

- **选项提成混入类。** 三处一致；代价是「多一个类」。
- **`SnapshotNameOptions` 包级私有。** 只在同包用；代价是「别的包不能混入它」。
- **字段 `private` 但注解在字段上。** picocli 靠反射设值；代价是「外面不能读」。
- **`required = true`。** 少了就报错；代价是「无默认值」。
- **`paramLabel = "NAME"`。** 帮助里是大写占位符；代价是「一处字面量」。
- **`RecursiveOption` 是有短名的开关。** 输入短；代价是「`public` 字段可直接读写」。
- **用 `@Mixin` 组合选项。** 不增继承层；代价是「一个命令混四五个类」。
- **`ConnectionOptions` 用 `@ArgGroup(exclusive, 0..1)`。** 互斥；代价是不能混入那样平铺。
- **参数记录 `record` 与命令行字段分开。** 解耦；代价是「要转换一次」。



另外两个类是平级的：没有谁继承谁，只是各自承担自己的那一个选项。


明白了这些取舍，也就能理解为什么要给两个只有一行的类单独建文件了。

九条取舍的共同背景是**一个命令行工具里的选项复用**。**
## 边界与常见误解

- **`--snapshot-name` 是必填。** `required = true`。
- **`SnapshotNameOptions` 是包级私有。** 不是 `public`。
- **`RecursiveOption.recursive` 是 `false` 默认。** 不带 `-r` 就是 false。
- **`ConnectionOptions` 是 `@ArgGroup`、不是 `@Mixin`。** 互斥组。
- **`SnapshotDeleteParams` / `SnapshotCreateParams` 是 record。** 与命令行字段分开。

- **三个快照命令选项一致。** 同一个混入类。**

- **必填与可选这两种选项都有。** 字符串那个必填、布尔那个可选。


- **命令行字段与业务 record 是两份。** 要拷过去才隔离。


- **字段本身不做校验。** 合法性由解析器看注解判断。


- **两个混入类各管一个选项。** 互不相关，只是都在这一个包下。


- **选项的出现靠混入。** 不混入就没有这个选项。


- **describe 工具只看了一行。** 其余方法是本页没读的。


- **pico CLI 的报错文本本页未验证。** 只是按注解推断。


- **参数出现的先后不影响解析。** 解析器按名字找选项。


- **同一选项名只声明一处。** 三命令共用这个类。


- **只有解析这一步会填这些字段。** 命令执行时不改它们。


- **未解析前字段是默认值。** 字符串为空引用、布尔为假，都没有效内容。


- **三个子命令都用了这个混入类。** 快照的创建、删除、描述。

- **`ConnectionOptions` 是互斥组。** 不是混入。**
## 源码落点

- [`SnapshotNameOptions` 整个类与那个注解](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/cli/SnapshotNameOptions.java#L21-L28)：`class SnapshotNameOptions { @CommandLine.Option(names = "--snapshot-name", required = true, paramLabel = "NAME", description = "Name of the snapshot.") String name; }`。
- [`RecursiveOption` 两个名字与那个布尔字段](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/cli/RecursiveOption.java#L24-L29)：`names = {"-r", "--recursive"}`、`public boolean recursive;`。
- [`SnapshotDeleteTool` 的混入与 `@ArgGroup`](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/cli/SnapshotDeleteTool.java#L77-L85)：`@picocli.CommandLine.ArgGroup(exclusive = true, multiplicity = "0..1") private ConnectionOptions connectionOptions;`、`@picocli.CommandLine.Mixin private SnapshotNameOptions snapshot;`。
- [`SnapshotDeleteTool` 的 `SnapshotDeleteParams` record](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/cli/SnapshotDeleteTool.java#L67-L69)：`record SnapshotDeleteParams(String solrUrl, String credentials, String collectionName, String snapshotName) {}`。
- [`SnapshotCreateTool` 的 `SnapshotCreateParams`](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/cli/SnapshotCreateTool.java#L67-L69)：`record SnapshotCreateParams(String solrUrl, String credentials, String collectionName, String snapshotName) {}`。
- [`SnapshotCreateTool` / `SnapshotDescribeTool` 也混入 `SnapshotNameOptions`](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/cli/SnapshotDescribeTool.java#L79-L85)：三个工具里都 `@picocli.CommandLine.Mixin private SnapshotNameOptions snapshot;`。

## 参考

- [Solr 源码仓库](https://github.com/apache/solr)：`solr/core/src/java/org/apache/solr/cli/SnapshotNameOptions.java` 与同包文件，本页所有符号的出处。
- [picocli 的 `@Mixin` 文档](https://picocli.info/#_reusable_option_classes)：本页只用它确认「用 `@Mixin` 可以把一组选项平铺到命令上」这条语义。

## 与主核 / AI 的关系

这一页是两个 picocli 的「选项混入类」：`SnapshotNameOptions`（包级私有、一个必填的 `--snapshot-name`）被三个快照子命令用 `@Mixin` 混入；`RecursiveOption`（`-r` / `--recursive`）给 ZooKeeper 的递归子命令用。需要记住的三条边界是——前者包级私有所以只在同包可用、`--snapshot-name` 是必填、以及三个工具里另一个 `ConnectionOptions` 用的是 `@ArgGroup` 而不是 `@Mixin`（因为它互斥）。
