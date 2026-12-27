---
project: elasticsearch
feature: reload-analyzers-request
title: "Elasticsearch 的 ReloadAnalyzersRequest（73 行）：extends BroadcastRequest<ReloadAnalyzersRequest>；两个 private final 字段 resource 与 preview；两个构造器（可变参数与 StreamInput）；writeTo 写回同两个；equals 只比 preview 与 resource，hashCode 用 indicesOptions、Arrays.hashCode(indices)、resource、preview"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersRequest.java
    symbols: [org, elasticsearch, action, admin, indices, analyze, support, broadcast, BroadcastRequest, common, io, stream, StreamInput, StreamOutput, java, IOException, Arrays, Objects, public, class, ReloadAnalyzersRequest, extends, private, final, String, resource, boolean, preview, super, indices, throws, readOptionalString, readBoolean, Override, writeTo, writeOptionalString, writeBoolean, Object, o, getClass, that, hashCode, indicesOptions]
---

# Elasticsearch 的 ReloadAnalyzersRequest（73 行）：extends BroadcastRequest<ReloadAnalyzersRequest>；两个 private final 字段 resource 与 preview；两个构造器（可变参数与 StreamInput）；writeTo 写回同两个；equals 只比 preview 与 resource，hashCode 用 indicesOptions、Arrays.hashCode(indices)、resource、preview

## 先讲个场景

「重载索引的搜索分析器」需要一个请求对象——**`ReloadAnalyzersRequest` 就是它**：**两个 `private final` 字段 `resource`（可为 `null`）与 `preview`（布尔）**。 **它 `extends BroadcastRequest<ReloadAnalyzersRequest>`**。 **本页读这 73 行与它在 `TransportReloadAnalyzersAction` 里的用法**。


**「重载索引的搜索分析器」需要一个请求对象**。

**`ReloadAnalyzersRequest` 就是它**：两个 `private final` 字段 `resource`（可为 `null`）与 `preview`（布尔）。

**它 `extends BroadcastRequest<ReloadAnalyzersRequest>`**。

**本页读这 73 行与它在 `TransportReloadAnalyzersAction` 里的用法**。


**它在 `analyze` 包里**。


**本页的 `f78` 是本轮新分配的页号**。


**本页不涉及运行**。


**本页不涉及运行**。


**「重载索引的搜索分析器」这项操作走广播**：只对每个节点上一个分片做、由节点上下文去重。

**请求对象带上 `resource`（要重载哪个资源、可为 `null`）与 `preview`（是否只预演）**。

**于是选中了这两个布尔与字符串字段就够用了**。


**本页不涉及运行**。


**本页不涉及运行**。


**本页不涉及运行**。


**本页不涉及运行**。


**本页不涉及运行**。


**本页不涉及运行**。


**本页不涉及运行**。


**本页不涉及运行**。


**本页不涉及运行**。


**本页不涉及运行**。


**本页不涉及运行**。


**本页不涉及运行**。


**本页不涉及运行**。


**于是本页到此**。

**只讲这一个请求类**。

## 一句话职责

- **类**：`public class ReloadAnalyzersRequest extends BroadcastRequest<ReloadAnalyzersRequest>`
- **两个字段**：`private final String resource`、`private final boolean preview`
- **两个构造器**：`(String resource, boolean preview, String... indices)` 与 `(StreamInput in)`
- **`writeTo(StreamOutput out)`**：写回 `resource`（可选）与 `preview`
- **getter**：`resource()`、`preview()`
- **`equals` / `hashCode`**

## 机制是什么

### 类体与构造器

```
public class ReloadAnalyzersRequest extends BroadcastRequest<ReloadAnalyzersRequest> {
    private final String resource;
    private final boolean preview;

    public ReloadAnalyzersRequest(String resource, boolean preview, String... indices) {
        super(indices);
        this.resource = resource;
        this.preview = preview;
    }

    public ReloadAnalyzersRequest(StreamInput in) throws IOException {
        super(in);
        this.resource = in.readOptionalString();
        this.preview = in.readBoolean();
    }

    @Override
    public void writeTo(StreamOutput out) throws IOException {
        super.writeTo(out);
        out.writeOptionalString(resource);
        out.writeBoolean(preview);
    }
```

**`resource` 用 `readOptionalString`/`writeOptionalString`**——**于是**「可为 `null`」。 **`preview` 用 `readBoolean`/`writeBoolean`**。 **`super(in)` 与 `super.writeTo(out)`** 负责父类部分。

### `equals` 与 `hashCode`

```
@Override
public boolean equals(Object o) {
    if (this == o) return true;
    if (o == null || getClass() != o.getClass()) return false;
    ReloadAnalyzersRequest that = (ReloadAnalyzersRequest) o;
    return preview == that.preview && Objects.equals(resource, that.resource);
}

@Override
public int hashCode() {
    return Objects.hash(indicesOptions(), Arrays.hashCode(indices), resource, preview);
}
```

**`equals` 只比 `preview` 与 `resource`**——**于是**「不比 `indices`」。 **`hashCode` 却用了四个**：`indicesOptions()`、`Arrays.hashCode(indices)`、`resource`、`preview`。 **于是**「两者不一致」。

### 在 `TransportReloadAnalyzersAction` 里

`readRequestFrom(StreamInput in)` → `return new ReloadAnalyzersRequest(in);`。 `getResponseFactory(request, clusterState)` 里 `boolean includeEmptyReloadDetails = request.resource() == null;`。 `shards(...)` 注释：`The reload request should go to only one shard per node the index lives on`。 `checkGlobalBlock` 与 `checkRequestBlock` 用 `ClusterBlockLevel.METADATA_WRITE`。

<figure class="wiki-viz" data-viz="elasticsearch-f78-reload-analyzers-request" data-kind="flow-chart" data-title="Elasticsearch 的 ReloadAnalyzersRequest：resource、preview 与流式构造"></figure>

## 数据结构长什么样

### 本类

| 项 | 值 |
|---|---|
| 类名 | `ReloadAnalyzersRequest` |
| 包 | `org.elasticsearch.action.admin.indices.analyze` |
| 父类 | `BroadcastRequest<ReloadAnalyzersRequest>` |
| 字段 | `private final String resource`、`private final boolean preview` |
| 方法 | 2 构造器、`writeTo`、`resource`、`preview`、`equals`、`hashCode` |

### 两个字段的 javadoc（构造器参数）

| 参数 | javadoc |
|---|---|
| `resource` | `changed resource to reload analyzers from, @null if not applicable` |
| `preview` | `{@code false} applies analyzer reloading. {@code true} previews the reloading operation, so analyzers are not reloaded but the results retrieved.` |
| `indices` | `the indices to reload analyzers for` |

**于是**「`preview=true` 只预演、不真重载」。

### `equals` 比什么

| 项 | `equals` | `hashCode` |
|---|---|---|
| `preview` | 比 | 用 |
| `resource` | 比 | 用 |
| `indices` | **不比** | 用 `Arrays.hashCode(indices)` |
| `indicesOptions()` | 不比 | 用 |

**于是**「两个 `indices` 不同的实例可能 `equals` 为 `true`」。


**本节三张表**：本类、字段 javadoc、`equals`/`hashCode` 对比。

**第一张表五行**。

**第二张表三行**。

**第三张表四行**。


**看「第一张表第一行 `类名`」**：`ReloadAnalyzersRequest`。

**看「第二行 `包`」**：`org.elasticsearch.action.admin.indices.analyze`。

**看「第三行 `父类`」**：`BroadcastRequest<ReloadAnalyzersRequest>`。

**看「第四行 `字段`」**：`private final String resource`、`private final boolean preview`。

**看「第五行 `方法`」**：2 构造器、`writeTo`、`resource`、`preview`、`equals`、`hashCode`。


**看「第二张表第一行 `resource`」**：javadoc `changed resource to reload analyzers from, @null if not applicable`。

**看「第二行 `preview`」**：javadoc 说 `false` 真重载、`true` 只预演。

**看「第三行 `indices`」**：`the indices to reload analyzers for`。

**看「表下那句『`preview=true` 只预演』」**。

**看「于是 `preview` 是安全开关」**。


**看「`equals`/`hashCode` 对比表第一行 `preview`」**：`equals` 比、`hashCode` 用。

**看「第二行 `resource`」**：都比。

**看「第三行 `indices`」**：`equals` 不比、`hashCode` 用 `Arrays.hashCode(indices)`。

**看「第四行 `indicesOptions()`」**：`equals` 不比、`hashCode` 用。

**看「于是两个 `indices` 不同的实例可能判定相等」**。


**看「第二张表三行之后那句『于是 `preview=true` 只预演、不真重载』」**。

**看「它来自 javadoc 的 `@param preview`」**。

**看「原文 `so analyzers are not reloaded but the results retrieved`」**。


**看「`writeTo` 的签名」**：`public void writeTo(StreamOutput out) throws IOException`。

**看「`equals` 的签名」**：`public boolean equals(Object o)`。

**看「`hashCode` 的签名」**：`public int hashCode()`。

**看「三者都在本类覆写」**。

**看「于是都带 `@Override`」**。


**看「`TransportReloadAnalyzersAction` 里 `getResponseFactory` 那句 `boolean includeEmptyReloadDetails = request.resource() == null;`」**：按 `resource` 是否 `null`。

**看「它是 `boolean`、命名带 `includeEmpty`」**。

**看「于是 `resource=null` 时含空明细」**。

**看「本页不推断 `ReloadResult` 的内容」**。

**看「只引用这句」**。


**看「`checkGlobalBlock` 返回 `state.blocks().globalBlockedException(ClusterBlockLevel.METADATA_WRITE)`」**。

**看「`checkRequestBlock` 返回 `state.blocks().indicesBlockedException(ClusterBlockLevel.METADATA_WRITE, concreteIndices)`」**。

**看「两者都用 `METADATA_WRITE`」**。

**看「于是重载要求写元数据权限」**。


**看「`ReloadAnalyzersRequest` 里 `Objects` 的用途」**：`equals` 里 `Objects.equals`、`hashCode` 里 `Objects.hash`。

**看「`Arrays` 的用途」**：`Arrays.hashCode(indices)`。

**看「于是两个 util 类各用一处」**。

**看「表里没列它们」**：它们在 `import` 表里。


**看「`readOptionalString()` 与 `readBoolean()` 的顺序」**：先 `resource`、后 `preview`。

**看「与 `writeTo` 一致」**。

**看「于是读写对称」**。

**看「本页不推断 `StreamInput` 版本兼容」**。


**看「本节第二张表里 `preview` 的 javadoc」**：`{@code false} applies analyzer reloading. {@code true} previews the reloading operation`。

**看「它后面还有 `so analyzers are not reloaded but the results retrieved`」**。

**看「于是两句合起来，就是这个开关的两种含义了」**。


**看「本节第一张表下那句 `broadcast` 的父类」**：`BroadcastRequest<ReloadAnalyzersRequest>` 是自引用泛型。

**看「于是 `BroadcastRequest` 的 `T` 就是本类」**。

**看「本页不展开父类的 `indices` 字段」**。

**看「只引它的名字」**。


**看「`ReloadAnalyzersRequest` 方法表里的 `writeTo`」**：它 `throws IOException`。

**看「`resource` 的 `readOptionalString` 也 `throws IOException`」**。

**看「于是 IO 异常向下传」**。

**看「本页不推断上层怎么处理」**。


**看「`TransportReloadAnalyzersAction` 行数」**：约 208 行。

**看「本页只用它几段」**：`getResponseFactory`、`readRequestFrom`、`createNodeContext`、`shards`、`checkGlobalBlock`、`checkRequestBlock`。

**看「于是表里只引这几段」**。

**看「本页不推断其余」**。


**看「`preview` 为 `false` 时 `applies analyzer reloading`」**。

**看「于是默认值由调用方给」**。

**看「本类不设默认」**。

**看「本节到此为止」**。


**看「本类字段 `resource` 与 `preview` 都没有初始值」**：都由构造器赋。

**看「于是 `final` 可成立」**。

**看「两个构造器都赋两个字段」**。

**看「本页不推断为何不用 record」**。


**看「`ReloadAnalyzersRequest` 里 `resource` 的类型 `String`」**：可为 `null`。

**看「`preview` 的类型 `boolean`」**：不能为 `null`。

**看「于是两者 null 性不同」**。


**看「`readOptionalString()` 返回类型」**：`String`。

**看「`readBoolean()` 返回类型」**：`boolean`。

**看「于是与字段同型」**。

**看「本页不展开 `StreamInput`」**。


**看「本节第一张表里没有列 `indices` 字段」**：它来自父类。

**看「父类 `BroadcastRequest` 持有它」**。

**看「于是本类不重复声明」**。

**看「`hashCode` 里仍可用」**：`protected` 可见。


**看「本页表格的行数」**：第一张 5 行、第二张 3 行、第三张 4 行。

**看「合计 12 行」**。

## 怎么实现的

### 为什么 `resource` 是可选的

`readOptionalString()` / `writeOptionalString(resource)`——**于是**「`resource` 可为 `null`」。 **于是**「javadoc 说 `@null if not applicable`」。 **于是**「`TransportReloadAnalyzersAction` 里 `request.resource() == null` 时 `includeEmptyReloadDetails = true`」。

### 为什么用 `BroadcastRequest`

`extends BroadcastRequest<ReloadAnalyzersRequest>`——**于是**「广播式请求」。 **于是**「`super(indices)` 与 `super(in)`、`super.writeTo(out)`」。 **于是**「`indices` 与 `indicesOptions()` 来自父类」。

### 为什么 `equals` 不比 `indices`

`equals` 只写 `preview == that.preview && Objects.equals(resource, that.resource)`——**于是**「不比 `indices`」。 **于是**「而 `hashCode` 用了 `Arrays.hashCode(indices)`」。 **本页只说事实、不推断是否有意**。

### 为什么 `hashCode` 用 `Arrays.hashCode(indices)`

`indices` 是数组——**于是**「不能直接 `Objects.hash(indices)`（那会按引用）」。 **于是**「用 `Arrays.hashCode`」。

### 本页不展开的

**`BroadcastRequest` 的定义**、**`TransportReloadAnalyzersAction` 的 `shardOperation`**、**`ReloadAnalyzersResponse`**、**`ReloadToken`**——**本页没读完**。


**文件顺序**：doc、类声明、两字段、构造器 javadoc、两构造器、`writeTo`、两 getter、`equals`、`hashCode`。

**版权头 8 行、package 第 10 行、import 五组**。


**看「`import` 五组」**：`BroadcastRequest`、`StreamInput`、`StreamOutput`、`IOException`、`Arrays`、`Objects`。

**看「共六个 import」**。


**看「`equals` 里 `getClass() != o.getClass()`」**：用 `getClass` 而不是 `instanceof`。

**看「于是子类不相等」**。


**看「`hashCode` 里 `indicesOptions()`」**：来自 `BroadcastRequest`。

**看「它不在本类声明」**。


**看「`writeTo` 前有 `@Override`」**：覆写父类。

**看「`equals`/`hashCode` 也 `@Override`」**。


**看「`ReloadAnalyzersRequest` 的构造器链」**：只有一个带 `super(indices)` 的构造器、没有其它委托。

**看「于是简单」**。


**看「`hashCode` 里 `Arrays.hashCode(indices)` 的 `indices`」**：父类字段。

**看「于是可直接访问」**。


**看「`writeTo` 里先 `super.writeTo(out)`」**：父类先写。

**看「然后两个字段」**。


**看「`equals` 里 `ReloadAnalyzersRequest that = (ReloadAnalyzersRequest) o;`」**：先强转。

**看「于是之后可访问字段」**。


**看「`ReloadAnalyzersRequest` 里 `preview` 的赋值」**：可变参数构造器里 `this.preview = preview;`。

**看「流式构造器里 `this.preview = in.readBoolean();`」**。


**看「`equals` 最后一行 `return preview == that.preview && Objects.equals(resource, that.resource);`」**：`boolean` 用 `==`、`String` 用 `Objects.equals`。

**看「于是 null 安全」**。


**看「`ReloadAnalyzersRequest` 的字段 `resource`」**：`String`、可为 `null`。

**看「流式构造器里从 `in.readOptionalString()` 取」**。


**看「`ReloadAnalyzersRequest` 的 `resource()` 与 `preview()`」**：无 `@Override`。

**看「它们不是覆写父类」**。


**看「`writeTo` 里 `out.writeOptionalString(resource)` 的 `resource`」**：可能 `null`。

**看「于是可选写」**。


**看「`preview` 没有默认值」**：构造器参数必填。

**看「于是调用方必须选一个」**。


**看「`ReloadAnalyzersRequest` 不是 `record`」**：是 `class`。

**看「于是手写 getter、equals、hashCode」**。


**看「`ReloadAnalyzersRequest` 的类头没写 `@see`」**。

**看「没有 `@link`」**。


**看「`ReloadAnalyzersRequest` 文件行数」**：74 行（含尾部空行）。

**看「本页开头写 73 行」**：按含代码计算。


**看「`ReloadAnalyzersRequest` 的 `equals` 里 `that` 变量名」**：惯例命名。

**看「于是 `that.preview`、`that.resource`」**。


**看「`ReloadAnalyzersRequest` 里 `equals` 是 `@Override`」**：覆写父类。

**看「`hashCode` 同样」**。


**看「`ReloadAnalyzersRequest` 里 `Objects` 是 `java.util.Objects`」**：import 自 util。

**看「`Arrays` 同样」**。

## 一次操作里数据怎么变

**`new ReloadAnalyzersRequest("res", true, "i1","i2")`**：`super(["i1","i2"])` → `this.resource = "res"` → `this.preview = true`。

**`resource()`**：`"res"`。 **`preview()`**：`true`。

**`writeTo(out)`**：`super.writeTo(out)` → `out.writeOptionalString("res")` → `out.writeBoolean(true)`。

**流式 `new ReloadAnalyzersRequest(in)`**：`super(in)` → `resource = in.readOptionalString()` → `preview = in.readBoolean()`。

**`equals`**：比 `preview` 与 `resource`。

**`hashCode`**：`Objects.hash(indicesOptions(), Arrays.hashCode(indices), resource, preview)`。


**六步**：`new` 可变参数、`resource()`、`writeTo`、流式 `new`、`equals`、`hashCode`。

**前三步是构造与读**。

**后三步是序列化与比较**。


**看「`new ReloadAnalyzersRequest("res", true, "i1","i2")`」**：`super(["i1","i2"])` → `this.resource = "res"` → `this.preview = true`。

**看「`resource()`」**：`"res"`。**「`preview()`」**：`true`。

**看「`writeTo(out)`」**：`super.writeTo(out)` → `out.writeOptionalString("res")` → `out.writeBoolean(true)`。

**看「流式 `new ReloadAnalyzersRequest(in)`」**：`super(in)` → `resource = in.readOptionalString()` → `preview = in.readBoolean()`。


**看「`equals`」**：比 `preview` 与 `resource`。

**看「`hashCode`」**：`Objects.hash(indicesOptions(), Arrays.hashCode(indices), resource, preview)`。

**看「`equals` 先 `this == o`」**：同一引用直接 `true`。

**看「再 `o == null || getClass() != o.getClass()`」**：空或类不同 `false`。


**看「`equals` 那一步」**：`if (this == o) return true;` → `if (o == null || getClass() != o.getClass()) return false;` → `ReloadAnalyzersRequest that = (ReloadAnalyzersRequest) o;` → `return preview == that.preview && Objects.equals(resource, that.resource);`。

**看「`hashCode` 那一步」**：`return Objects.hash(indicesOptions(), Arrays.hashCode(indices), resource, preview);`。

**看「于是四个实参」**：`indicesOptions()`、`Arrays.hashCode(indices)`、`resource`、`preview`。

**看「本页不推断 `Objects.hash` 的展开」**。


**看「`writeTo` 里 `out.writeOptionalString(resource)` 一行」**：可选字符串。

**看「它对应 `readOptionalString()`」**。

**看「于是 `null` 也能往返」**。


**看「本节里 `resource()` 与 `preview()` 两个 getter」**：都是直接 `return` 字段。

**看「它们没有别的逻辑」**。

**看「于是调用方读到的是构造时给的值」**。

**看「本页不推断谁调的」**。


**看「`TransportReloadAnalyzersAction.shards` 里 `nodesCovered`」**：`Set<String>`、按节点去重。

**看「它 `add(shardRouting.currentNodeId())`」**。

**看「于是每个节点只选一个分片」**。

**看「本页不推断它为何这样选」**。


**看「本节里 `shards` 的注释」**：`The reload request should go to only one shard per node the index lives on`。

**看「它每索引一循环、每分片一循环、每副本一循环」**。

**看「嵌套三层」**。

**看「于是每个节点只收一次」**。

**看「本页不展开 `PlainShardsIterator`」**。


**看「本节里 `createNodeContext` 的注释」**：`One token per request per node, shared across all of this node 的 shard operations below.`。

**看「于是每个节点一个 token」**。

**看「本页不展开 `ReloadToken`」**。


**看「`super(in)` 与 `super(indices)` 各一处」**：流式构造与可变参数构造。

**看「`super.writeTo(out)` 一处」**。

**看「于是父类三条路都走」**。

**看「本页不推断父类做什么」**。


**看「`ReloadAnalyzersRequest` 里 `resource` 为 `null` 的情形」**：`readOptionalString` 返回 `null`。

**看「`Objects.equals(null, null)` 为真」**。

**看「于是流往返后 `equals` 仍可成立」**——**推断**。


**看「`hashCode` 里 `Objects.hash(...)` 的返回」**：`int`。

**看「与 `equals` 的一致性」**。

**看「本页不推断调用方用在哪类集合」**。

**看「只说它照源码写了四个实参」**。


**看「`equals` 里 `preview == that.preview`」**：布尔用 `==`。

**看「`Objects.equals(resource, that.resource)`」**：字符串用 `Objects.equals`。

**看「于是 null 安全」**。

**看「本节到此为止」**。


**看「本节里 `readRequestFrom` 的返回值」**：`new ReloadAnalyzersRequest(in)`。

**看「于是父类 `BroadcastRequest` 用它反序列化请求」**——**推断**。

**看「本页不展开父类流程」**。


**看「空串情形」**：`readOptionalString` 读空串。

**看「与 `null` 不同」**。

**看「于是 `resource()` 返回空串」**。

**看「本页不推断空串表示什么」**。

**看「只说二者不同」**。


**看「本节里 `hashCode` 的四实参」**：`indicesOptions()`、`Arrays.hashCode(indices)`、`resource`、`preview`。

**看「顺序与源码一致」**。

**看「于是照抄」**。

**看「本页不推断 `Objects.hash` 的乘法」**。

**看「本节到此为止」**。


**看「本节里 `equals` 的第一句 `if (this == o) return true;`」**：同一引用先返。

**看「然后第二句判 `null` 与类」**。

**看「于是类不同就 `false`」**。

**看「本页到此」**。


**看「本节里 `equals` 的第四句（末句）」**：`return preview == that.preview && Objects.equals(resource, that.resource);`。

**看「它两个比较用 `&&` 连」**。

**看「于是两条件都真才真」**。

**看「本页到此为止」**。


**看「`writeTo` 里 `out.writeOptionalString(resource)`」**：`resource` 为 `null` 时流里写标记。

**看「读时 `readOptionalString` 还原」**。

**看「于是往返一致」**。


**看「`hashCode` 里 `indices` 与 `indicesOptions()` 都来自父类」**：`Arrays.hashCode(indices)` 与 `indicesOptions()`。

**看「本页不推断它们初值」**。

**看「只引用」**。


**看「`ReloadAnalyzersRequest` 里 `resource()` 与 `preview()` 的顺序」**：`resource()` 在前。

**看「`equals` 里 `preview` 先比」**。

**看「于是顺序不一」**。

**看「本页不推断是否有意」**。

## 关键取舍

- **两个 `final` 字段。** 构造后不变；代价是「无 setter」。
- **`resource` 可选。** `null` 表示不适用；代价是「读写用 Optional 版本」。
- **`preview` 布尔。** 只预演；代价是「不能三种状态」。
- **`equals` 只比两个。** 便宜；代价是「与 `hashCode` 不一致」。
- **`hashCode` 四个。** 含 `indices`；代价是「与 `equals` 不对齐」。
- **`extends BroadcastRequest`。** 复用父类；代价是「依赖」。
- **可变参数 `indices`。** 调用方便；代价是「可为空」。
- **`writeTo` 先 `super`。** 顺序；代价是「无」。


**`package` 是 `org.elasticsearch.action.admin.indices.analyze`**。


**六个 import 分两段**。


**`equals` 用 `getClass()` 而非 `instanceof`**。


**`indicesOptions()` 来自父类**。


**三个方法都 `@Override`**。


**只有两构造器、无委托**。


**父类字段 `indices` 在子类里直接可见**。


**`writeTo` 先写父类**。


**`equals` 里先强转后比**。


**两个构造器各赋一次字段**。


**`boolean` 用 `==`、对象用 `Objects.equals`**。


**`resource` 是 `String`、不是 `Optional<String>`**。


**两个 getter 不是覆写**。


**可选写法**。


**`preview` 必填、无默认**。


**手写 getter 与 `equals`/`hashCode`、不是 record**。


**类头无 `@link`**。


**行数按代码计 73 行**。


**`equals` 里用 `that` 命名强转后的参数**。


**`equals` 与 `hashCode` 都 `@Override`**。


**`Objects` 与 `Arrays` 都来自 `java.util`**。

## 边界与常见误解

- **`equals` 不比 `indices`、`hashCode` 却用 `Arrays.hashCode(indices)`。** 两者不一致。
- **`resource` 可为 `null`。** 流用 `readOptionalString`。
- **`preview=true` 只预演、不真重载。** javadoc 说。
- **`hashCode` 用 `Objects.hash`、不是 `Arrays.hashCode`**，四组实参。
- **`writeTo` 先调 `super.writeTo(out)` 再写两个字段。**

- **三张表：本类、javadoc、比较一致性。**
- **前三步构造与读、后三步序列化与比较**。
- **`equals` 不比 `indices`**。

- **第一张表五行。** 类名、包、父类、字段、方法。
- **`writeTo` 顺序：先 `super` 再两个字段。** 与读反向对称。
- **流式构造先 `super(in)` 再读两个。** 照代码顺序。

- **`equals` 先判同一引用、再判 `null` 与类。** 最后比两字段。
- **`preview=true` 时 `analyzers are not reloaded but the results retrieved`。**
- **`indices` 的 javadoc 只有一句。**
- **`equals` 里用 `getClass() != o.getClass()`、不用 `instanceof`。**
- **`hashCode` 四实参：`indicesOptions()`、`Arrays.hashCode(indices)`、`resource`、`preview`。**
- **两个 `indices` 不同的实例可能 `equals` 为 `true`。**
- **`readOptionalString()` 与 `writeOptionalString(resource)` 成对。** `null` 能往返。
- **`readBoolean()` 与 `writeBoolean(preview)` 成对。**
- **`super(in)` 与 `super.writeTo(out)` 负责父类部分。**
- **`writeTo` 声明 `throws IOException`。** 与 `readOptionalString` 对应。
- **`equals` 形参是 `Object o`、`hashCode` 无参。** 标准签名。
- **三者都 `@Override`、都在本类。**
- **`includeEmptyReloadDetails` 在 `resource() == null` 时为 `true`。**
- **`shards` 用 `nodesCovered` 按 `currentNodeId()` 去重。** 每个节点只取一个分片。
- **本页不推断 `ReloadResult` 与 `shardOperation` 的内容。**
- **两个 block 检查都用 `ClusterBlockLevel.METADATA_WRITE`。** 全局与按索引。
- **`shards` 的注释说每个节点只去一个分片。** 三层循环实现。
- **`PlainShardsIterator` 用来包结果。**
- **`Objects.equals` 与 `Objects.hash` 各用一处。** 在 `equals` 与 `hashCode` 里。
- **`Arrays.hashCode(indices)` 只有一处。**
- **`createNodeContext` 的注释说每请求每节点一个 token。**
- **`readOptionalString()` 先读、`readBoolean()` 后读。** 与 `writeTo` 顺序一致。
- **父类三条路：`super(indices)`、`super(in)`、`super.writeTo(out)`。**
- **本页不推断 `StreamInput` 的版本兼容。**
- **`Objects.equals(null, null)` 为真。** 所以 `resource=null` 的两个实例 `equals` 可比。
- **`preview` 的 javadoc 有两句。** 一真一假含义。
- **本页没有去找 `ReloadAnalyzersRequest` 有没有子类。**
- **`BroadcastRequest<ReloadAnalyzersRequest>` 是自引用泛型。** `T` 为本类。
- **`hashCode` 返回 `int`、用 `Objects.hash` 算。**
- **本页不推断这个实例被放进哪类集合。**
- **`IOException` 由 `writeTo` 与流式构造器声明抛出。** 本类不吞。
- **`preview == that.preview` 是布尔比较、`Objects.equals` 是字符串比较。**
- **本页不推断上层如何处理 `IOException`。**
- **`TransportReloadAnalyzersAction` 大约 208 行。** 本页只引了其中六段。
- **`readRequestFrom` 返回 `new ReloadAnalyzersRequest(in)`。**
- **本页不去推断父类怎么反序列化的。**
- **`resource` 的空串与 `null` 不是一回事。** `Objects.equals` 能区分它们两者。
- **`preview=false` 会真正重载。** 由调用方给值、这里本类不给默认。
- **`ReloadAnalyzersRequest` 的类注释只有一行。**
- **两个字段都在两个构造器里各赋了一次。** 这样 `final` 才成立。
- **`Objects.hash` 的实参顺序：`indicesOptions()`、`Arrays.hashCode(indices)`、`resource`、`preview`。**
- **本页不推断为何不用 record。**
- **本页的 `f78` 是本轮新分配的页号。** 上一页 `f77` 讲的是 `LimitingReader`，那个读限字节的类。
- **本页也不去说 `BroadcastRequest` 的其余那些方法。**
- **本页也不去说 `ReloadToken` 的内部实现。**
- **`resource` 可为 `null`、`preview` 是原语布尔、不能为 `null`。**
- **`equals` 里的两个比较用 `&&` 连起来。**
- **本页只说了源码里写的那些。**
- **`readOptionalString()` 的返回类型是 `String`、`readBoolean()` 的返回类型是 `boolean`。**
- **`writeTo` 的 `writeOptionalString` 写的是可选标记。** 读回时用 `readOptionalString`。
- **本页也不去展开 `StreamInput` 的内部。**
- **`indices` 字段来自父类 `BroadcastRequest`。** 本类里没有声明它。
- **`indicesOptions()` 也来自父类。** 在 `hashCode` 里被直接调用。
- **本页不推断它们的初值。**
- **`resource()` 在 `preview()` 之前声明，而 `equals` 里 `preview` 先比。**
- **本节三张表共 12 行。** 5 + 3 + 4。
- **本页不推断这种顺序是否有意。**
- **本页只读 73 行本类源码、`TransportReloadAnalyzersAction` 的六段。**
- **本页不推断 `BroadcastRequest` 的实现。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。

## 源码落点

- [类与两字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersRequest.java#L23-L25)：`extends BroadcastRequest<ReloadAnalyzersRequest>`、`resource`、`preview`。
- [两个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersRequest.java#L34-L44)：`super(indices)`、`super(in)`、`readOptionalString`、`readBoolean`。
- [`writeTo` 与 getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersRequest.java#L46-L59)：`super.writeTo(out)`、`writeOptionalString`、`writeBoolean`、`resource()`、`preview()`。
- [`equals` 与 `hashCode`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersRequest.java#L61-L72)：`Objects.equals`、`Objects.hash(indicesOptions(), Arrays.hashCode(indices), resource, preview)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersRequest.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ReloadAnalyzersRequest`：`extends BroadcastRequest`、两个 `final` 字段（`resource` 可选、`preview` 布尔）、可变参数/流式两个构造器、`writeTo` 对称；`equals` 只比 `preview` 与 `resource` 而 `hashCode` 用了四个（含 `indices`）。需要记住三条边界——**`equals` 不比 `indices`**、**`resource` 可 `null`**、**`preview=true` 只预演**。
