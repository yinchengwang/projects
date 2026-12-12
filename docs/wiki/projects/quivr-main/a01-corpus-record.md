---
project: quivr_main
feature: corpus-record
title: Corpus、Record 与 Version 的三层身份
page_type: feature
schema_version: 2
refs:
  - path: internal/content/content.go
    symbols: [Source, Command, Record, Version, ManifestFor, Digest, StableID]
  - path: internal/content/steps.go
    symbols: [Title]
  - path: internal/corpus/corpus.go
    symbols: [Scope, Contains]
  - path: internal/adapters/postgres/submissions.go
    symbols: [acceptAttempt, acceptGeneral, resolveDigestSlot, withdrawAttempt]
  - path: internal/adapters/postgres/content.go
    symbols: [publishAttempt, preparePublication, Work]
  - path: internal/adapters/postgres/eligibility.go
    symbols: [recordGoneSQL, eligibleVersionSQL]
---

# Corpus、Record 与 Version 的三层身份

## 先讲个场景

你在做一个新闻聚合服务，用 quivr 的 HTTP API 灌数据。第一版是这样的：

```go
resp, err := client.Accept(ctx, quivr.Command{
    Key:    "news-2026-0312-a",
    Source: quivr.Source{CorpusID: "news", Namespace: "wire", RecordKey: "2026-0312-a"},
    Content: quivr.Text{Kind: "text", Text: "某地发生……"},
})
```

三个月后稿子改了。你按直觉写第二版：把同一篇文章的新正文再提交一次，`RecordKey` 不变，只把 `Key`（idempotency_key）换掉。然后你去查这条记录，发现返回的 `current_version_id` 变了，但老的 `version_id` 用同样的接口**仍然读得到**；再过一阵子你做了第三次提交，把正文改回第一版的样子，你以为系统会复用第一个 Version，结果拿到的是**第三个** id。

再往后，你开始做多租户：有的客户只能看 `news` 这个 Corpus，有的客户还得看 `research`。你给两个 Corpus 各建了 API key，却发现**一条 Record 只能属于一个 Corpus**——想在两个 Corpus 里放同一篇稿子，只能提交两次，得到两个 Record id。

这几件事背后是同一套设计：quivr 把「内容」拆成三层身份，每层负责的事情完全不同。**Corpus 是权限与检索的边界**（scope 能不能看见）；**Record 是来源身份的锚**（同一篇稿子的所有更正挂在它下面）；**Version 是不可变的内容快照**（一旦发布，字节永不改写）。三层里只有 Record 的两个指针（`current_version_id`、`desired_version_id`）会变，Corpus 的名字和 Version 的字节都不变。

这一页要讲清的就是这三层各自的字段、它们之间靠什么指针连起来，以及为什么「更正」在这套模型里必然产出新 Version——包括那个最反直觉的推论：**回退也是新版本**。

## 一句话职责

`content` 包把一次提交拆成三层身份落地：`Source` 的 `corpus_id`、`namespace`、`record_key` 三元组经 `StableID("record", …)` 派生出**稳定的 Record id**，Record 只持有 `current_version_id` 与 `desired_version_id` 两个可移动指针；每次提交又由 `Digest(c)`（对 `ManifestFor(c)` 与 `Extensions` 做 SHA-256）派生出**不可变的 Version id**，Version 一旦由 `preparePublication` 写入 `record_versions` 就永不改写；而 `corpus.Scope.Contains` 用 Corpus 列表在每一次读取上做一次边界检查，越界的 Record 直接当作不存在。

## 机制是什么

### 它解决什么

三个具体问题，对应三层身份：

1. **「同一篇稿子」这件事需要一个不随内容变化的主键。** 稿子会改，`RecordKey` 不会。所以 Record id 必须只从 `(organization, corpus_id, namespace, record_key)` 派生，**一个字节的内容都不能进它的哈希**。这就是 `StableID("record", scope.Organization, c.Source.CorpusID, c.Source.Namespace, c.Source.RecordKey)` 的全部含义：换内容、换幂等键、换 revision 都不影响它，只有换来源三元组才换 Record。

2. **「内容」这件事需要一个随内容变化的指纹，且这个指纹要让「同一份字节」天然收敛。** Version id 是 `StableID("version", org, recordID, slot)`，而 `slot` 默认是 `"digest:" + Digest(c)`。所以两个客户端各自提交了**字节完全相同**的一篇稿子，会算出同一个 slot、同一个 Version id——数据库里 `record_versions` 的主键冲突让第二次变成 `duplicate` 而不是产生第二个版本。这是幂等性的第二道闸（第一道是 `idempotency_key` 对应的 Receipt）。

3. **「谁能看见」这件事必须能在每一次读上重算，而不是存在内容里。** Corpus 不是 Version 的一个字段，而是 `records.corpus_id` 的外键加 `corpus.Scope.Corpora` 列表。`scopedRecord` 与 `scopedVersion` 在单条读里各调一次 `scope.Contains(stored.CorpusID)`，`Lookup` 批量读走同一条判断。这意味着**授权不需要把权限信息写进不可变对象**：Version 的字节里没有任何 ACL 字段，ACL 挂在 Record 上（`record_acl`）或者挂在来源策略上（`visibility_grants`）。

### 它不解决什么

四条边界，都是读代码时最容易高估它的地方：

- **Record 不跨 Corpus。** `records` 表的主键是 `(organization, id)`，唯一约束是 `(organization, corpus_id, namespace, record_key)`，外键要求 `(organization, corpus_id)` 在 `corpora` 里存在。因为 Record id 的哈希里含 `CorpusID`，把同一条稿子放进两个 Corpus 会得到两个完全不同的 Record id。这不是疏忽，而是「Corpus 是边界」的直接推论：一条 Record 的可见性由一个 Corpus 决定，跨 Corpus 复用会让「归档这个 Corpus」这个动作的语义变得含糊。
- **Version 不带「它是不是当前版本」这个事实。** `Version` 结构体里没有 `IsCurrent` 字段。`Availability` 里有 `Current bool`（json `is_current`），但它是 `VersionStore` 在读取时**现算**的：`coalesce(r.current_version_id=v.id,false)`。所以一个 Version 对象被序列化出去之后，它对「当前性」的判断就过期了——当前性是 Record 的属性，不是 Version 的属性。
- **Record 不保证 `current_version_id` 一定指向「最新提交的那个」。** 它指向的是**最新被投影成功、且仍是 desired 的那个**。写入 `current_version_id` 的代码有三处，全都带条件：批量流水线里是 `if guard.desired == seg.VersionID`，`promoteCanonical` 里同样是 `if desired == seg.VersionID`，服务投影里是 `WHERE (desired_version_id=$3 OR current_version_id=$3)`。所以一个提交成功、但基线还没建好的 Version，不会立刻变成 current。
- **三层身份都不管「内容里写了什么」。** `Digest` 只对 Manifest 与 Extensions 求哈希，它不解析正文、不判断语义。两篇正文完全不同但 Manifest 结构碰巧一样的稿子会撞在同一个 slot 上——这种情形在实践中不会发生（因为 Manifest 里带着正文），但代码层面没有任何语义校验在兜底。

### 上下游是谁

- **上游**：提交路径上，`Service.accept` 第一件事是 `scope.Contains(c.Source.CorpusID)`，失败直接返回 `corpus.ErrNotFound`——注意是 NotFound 而不是 Forbidden，越界与不存在对调用方是同一个答案。单条提交走 `Service.Accept`（那里先 `scope.Require(corpus.ActionContentAccept)`），批量提交走 `Submitter.Accept`（动作检查在 `Service.Submit` 里对整批做一次）。**注意 `accept` 不检查 `archived`**：归档挡的是读、目录与投影授权，不是写。
- **下游**：`SubmissionStore.acceptAttempt` 把命令落成 `accepted_revisions`（一次「预约」，此时还不是 Version）与 `ingestion_receipts`（Receipt），并往 outbox 里塞一条待派发记录。真正产出 Version 的是后台的 `Materialize`/`PreparePublication` → `MaterializationStore.Publish` → `preparePublication`。
- **邻居**：`Withdrawal` 共用 `Source` 这套身份词汇，但走自己的 route family（`ingestion_receipts.route_family='withdrawal'`），并且**从不发布 Version**。它只把 `records.withdrawn` 置真并写一条 Tombstone。

<figure class="wiki-viz" data-viz="quivr-corpus-record-version" data-kind="graph-relate" data-title="Corpus→Record→Version→Part 的拥有关系：Source 三元组定位 Record，current_version_id 指向当前 Version，Part 挂在 Version 的 Manifest 下"></figure>

## 数据结构长什么样

### Source：三层里唯一进哈希的东西

`Source` 是三个 json 字段，本身就是 Record 身份的全部输入：

| 字段 | json 标签 | 在哈希里 | 说明 |
|---|---|---|---|
| `CorpusID` | `corpus_id` | 是 | 同时是 `records.corpus_id` 外键，决定可见性边界 |
| `Namespace` | `namespace` | 是 | 来源命名空间，落到 `records.namespace`，也参与可见性 grant 的键 |
| `RecordKey` | `record_key` | 是 | 来源侧的主键，改了它等于换了一条 Record |

`StableID(prefix, values...)` 的实现是把 `values` 做 `json.Marshal` 再 SHA-256，然后拼成 `prefix + "_" + hex`。它对参数顺序敏感——`(org, corpus, namespace, key)` 与 `(org, corpus, key, namespace)` 是两个不同的 id。所以全仓所有 `StableID("record", …)` 的调用点必须用同一套实参顺序，而它们确实只有两处：`submissions.go` 的 `acceptAttempt` 与 `withdrawAttempt`。这个「两处必须完全一致」的约束是隐式的，靠代码评审而不是类型系统维持。

### Command：哪些字段参与身份，哪些只是引擎元数据

`Command` 有十来个字段，但只有两个半进 `Digest`。这张表是整个三层身份里最容易看错的地方：

| 字段 | 类型 | json 标签 | 进 Version 身份 | 作用 |
|---|---|---|---|---|
| `Key` | `string` | `idempotency_key` | **否** | 只决定 Receipt id，不决定 Version id |
| `Source` | `Source` | `source` | **否** | 决定 Record id；改它会换一条 Record |
| `Revision` | `string` | `source_revision` | **是**（改为 slot） | 非空时 slot 变成 `revision:<值>` |
| `Position` | `string` | `source_position` | 否 | 来源顺序，决定 `desired_version_id` 往哪走 |
| `Content` | `Text` | `content` | **是**（经 Manifest） | `ManifestFor` 把它折成一个 Part |
| `Manifest` | `*Manifest` | `manifest` | **是** | 显式结构时直接进 Digest |
| `Companions` | `[]Part` | `companions` | **是**（经 Manifest） | routed blob 的伴随附件 |
| `Extensions` | `Extensions` | `extensions` | **是** | 直接进 Digest |
| `Provenance` | `map[string]any` | `provenance` | 否 | 来源溯源，可写但 `normalization` 键禁写 |
| `ACL` | `[]string` | `record_acl` | 否 | 归一化后写到 Record 上 |
| `ConnectorInstanceID` | `string` | `-` | 否 | 只有可信采集能设，`Accept` 第一行就清空 |
| `SourceMediaType` | `string` | `-` | 否 | 引擎自己的路由元数据，故意不进 canonical |

`Digest(c)` 的实现是 `Hash(json.Marshal(struct{Manifest; Extensions}))`——注意它**不哈希 `Key`**。所以「用不同 idempotency_key 提交同样的内容」这件事，两道闸的行为不同：Receipt 层是两条不同 Receipt（因为 receipt id 含 key），Version 层却收敛到同一个 Version（因为 slot 相同）。这正是「重复提交得到 duplicate 而不是新版本」的机制来源。

`ConnectorInstanceID` 与 `SourceMediaType` 的 `json:"-"` 有一个明确的理由：`acceptAttempt` 第一行就是 `canonical, _ := json.Marshal(c)`，而这个 canonical 字节会进 `ingestion_receipts.canonical_request` 并参与 `requestMatchesDigest` 的重放判定。把引擎元数据放进 canonical，会让一次「同一命令、不同路由」的重放被判成冲突。

### Record：两个可移动的指针

`Record` 的字段少得可疑，但每一个都在讲一个决定：

| 字段 | 类型 | json 标签 | 会不会变 |
|---|---|---|---|
| `ID` | `string` | `record_id` | 不变（来源三元组的哈希） |
| `Source` | `Source` | `source` | 不变 |
| `Withdrawn` | `bool` | `withdrawn` | 单向变真 |
| `CurrentVersionID` | `string` | `current_version_id` | 会变 |
| `ACL` | `[]string` | `-` | 提交时写入，之后 `slices.Equal` 校验才允许新提交 |
| `CurrentAcceptedAt` | `*time.Time` | `-` | 跟着 current 变 |

`CurrentAcceptedAt` 那个 `json:"-"` 有个旁证：数据库里 `records.current_accepted_at` 是**触发器维护**的。`record_catalog_acceptance_time` 在 `records` 的 `BEFORE INSERT OR UPDATE OF current_version_id` 上重算这个时间，好让目录分页只查一张表、不用回连历史 Version。这是「读路径要快，所以把冗余事实物化在可变行上」的典型手法。

`ACL` 的语义值得单独说：`accept` 里先跑 `visibility.Normalize(c.ACL)`，不合法直接 `ErrInvalid`；然后 `acceptGeneral` 里 `withdrawn || len(c.ACL) > 0 && !slices.Equal(c.ACL, acl)` 就返回 `ErrConflict`。也就是说**改了 ACL 的提交不是新版本，而是冲突**。这条规则的后果是：一条 Record 的 ACL 一旦写下，就只能靠改 Corpus 级的来源策略或 visibility grant 来调整，不能靠「再提交一次带新 ACL 的同样内容」来实现。

### Version：不可变的那些字节

`Version` 的字段分两半，一半是发布时定死的事实，一半是读取时现算的投影：

| 字段 | json 标签 | 归属 |
|---|---|---|
| `RecordID` | `record_id` | 发布时定死 |
| `ID` | `version_id` | 发布时定死 |
| `Manifest` | `manifest` | 从不可变 Manifest blob 反序列化 |
| `Extensions` | `extensions` | 发布时定死 |
| `Provenance` | `provenance` | 发布时定死 |
| `AcceptedAt` | `accepted_at` | 来自 Receipt，nil 表示没有 Receipt 记录它 |
| `Availability` | `availability` | **现算**（`State`/`Current`/`Searchable`） |
| `Relations` | `relations` | **现算**（每次读都重新解析） |
| `Processing` | `processing` | 现算 |
| `Diagnostics` | `diagnostics` | 现算 |
| `RecordACL` | `-` | 内部，不出去 |
| `SourceMediaType` | `-` | 内部，路由用 |
| `Steps` | `-` | 内部，只给 public reads |

`Relations` 的现算有一个写得非常明确的注释：`RelationResolver` 展开时「never mutates the Manifest」。Relation 的目标是一条独立 Record 的 `Source` 三元组，展开结果里 `ResolvedRelation` 带 `Status`、`TargetRecordID`、`TargetVersionID`——目标那条 Record 撤稿了、没就绪、或者当前 scope 看不见，`Status` 就是 `unavailable`，而且**不暴露目标是否存在**。这是「源引用不可变、解析结果实时」这条设计的完整形态：Manifest 里存的是指向，指向的答案每次现问。

<figure class="wiki-viz" data-viz="quivr-command-layout" data-kind="struct-layout" data-title="Command 的字段顺序与 json 标签：哪些进 Digest、哪些是 json:\"-\" 的引擎元数据"></figure>

## 怎么实现的

### 第一步：Accept 先做三道边界检查，再碰存储

`Service.Accept` 的三行代码定下了整条路径的顺序：

```go
c.ConnectorInstanceID = ""
if err := scope.Require(corpus.ActionContentAccept); err != nil { return Receipt{}, err }
return s.accept(ctx, scope, c, scope.Allows("content:read"))
```

第一行清空连接器身份——**客户端永远不能自称是某个采集实例**，只有可信采集路径能在进 `accept` 之前把它设上（`Submitter.Accept` 同样第一行清空它）。第二行查动作表：`ActionContentAccept` 要求 `content:write` 权限且 `allCorpora: false`，所以一个「能读所有 Corpus」的 key 不能往任何一个 Corpus 写。第三行算出 `reveal`，它决定返回的 Receipt 里带不带 `RecordID` 与 `VersionID`。

`reveal` 这件事值得多说一句。它在 `accept` 的最后一段生效：

```go
if !reveal { result.RecordID = ""; result.VersionID = ""; result.Availability = nil }
```

所以「能写但不能读」的 key 提交成功之后，拿到的 Receipt 里这两个字段是空的。这不是信息丢失，是刻意的最小披露：写入权限不自动带来读取权限，连「你刚写进去的东西叫什么 id」都不给。

### 第二步：Content 的 kind 决定后面整条路，四条分支

`accept` 里那个 `switch c.Content.Kind` 是三层身份分叉的地方，四条路的语义完全不同：

- **`text`**：拒绝任何 companion（`ErrUnsupported`），拒绝在 `Provenance` 里声明 `source_blob_ids`（内联正文不能声称自己有 Blob 溯源）。这里不做任何 Blob 解析。
- **`blob` + 路由命中**：`s.Routes.Routed(ctx, c.Content.MediaType)` 为真时，**只校验不读取**——`verifyPartBlob` 拿到校验和，把它塞进 `c.Content.BlobSHA256`，然后 `c.Content` 被重写成 `Text{Kind:"blob", …, BlobSHA256: checksum}`。注释写得很直白：「the Version identity derives from the verified submitted input」。所以一个 PDF 的 Version 身份来自**提交时那一份字节的哈希**，而不是归一化之后抽出来的文本。
- **`blob` + 未路由**：`resolveBlob` 真的把字节读进来，逐个校验：media type 必须是 `text/` 前缀、`BlobSource` 与 `Blobs` 都非 nil、读取后 `len(data)` 与 `verified.Blob.Size` 相等且 `Hash(data)` 与 `verified.Blob.SHA256` 相等。全部通过之后 `c.Content` 被替换成 `Text{Kind:"text", Text: string(verified)}`，同时 `Provenance["source_blob_ids"]` 记下原始 Blob id。这一步把「Blob 提交」降维成「文本提交」，后续路径完全一致。
- **`manifest`**：`c.Manifest` 必须非空，然后 `validateManifest` → `CheckManifest` 逐 Part 检查，Blob Part 同样走 `verifyPartBlob` 并把校验和写回 `m.Parts[i].Content.BlobSHA256`（注释：「Preserve the verified checksum in the immutable canonical Manifest」）。

四条路的共同点：**进 `Submissions.Accept` 之前，任何 `blob` 都已经带着已核验的 `BlobSHA256`，且 `Provenance["source_blob_ids"]` 已经记好了来源**。`manifest` 那条路的 `c.Content.Kind` 仍是 `"manifest"`（不降维），它靠 `c.Manifest` 承载全部 Part。这条不变量让下游的 Version 身份不必再关心「字节是从哪来的」。

### 第三步：CheckManifest 是结构规则的唯一权威

`CheckManifest` 是这套结构规则的**唯一权威**，代价是它被四处复用：`Service.validateManifest`（提交时）、`plugins/connector.go`（校验采集侧声明的 Manifest 加附件）、`plugins/output.go`（校验归一化插件返回的 Manifest）、`plugins/protocol.go`（`ValidateNormalizerResponse` 里只做结构校验，`part` 回调传 nil）。它在 content.go 的注释里写明了这个意图：「The Plugin Contract Runner reuses this function so "passes the runner" means "the engine accepts it"」。它检查的东西按顺序是：

1. `len(m.Parts) == 0` → `ErrInvalid`；
2. `len(m.Parts) > maxManifestParts`（256）→ `ErrUnsupported`；
3. 每个 Part 的 `Key` 与 `Role` 非空、`Key` 不重复；
4. `Content.Kind` 只允许 `text`（正文非空且 `ValidText`）或 `blob`；
5. 逐 Part 调 `part(i)` 回调（提交时用做 Blob 校验与 Extension 校验）；
6. 父链检查：不能自称父、父必须存在、沿链上溯不能成环（用 `seen` map 逐跳记录）；
7. 每个 Relation 的 `Type` 与 `Target` 三元组都非空；
8. `boundedManifestStructure` 把 Part 的 `Content.Text` 清空后序列化，整体必须 ≤ `maxGenericJSONBytes`（64KB）。

第 8 条是唯一一处「把正文摘出去再算大小」的地方，理由写在函数注释里：文本大小由 acceptance 与 processing 各自单独限制，结构大小要独立算。`Part` 的 `ParentKey` 让 Manifest 能表达层级（比如一篇文章底下挂若干个段落 Part），而父链检查用的是**逐跳上溯 + seen 集合**，不是递归——这样再深的链也只花 O(n) 栈。

### 第四步：ManifestFor 把三种输入折成同一个 Manifest 形状

```go
func ManifestFor(c Command) Manifest {
    if c.Content.Kind == "blob" {
        return Manifest{Kind: "manifest", Parts: append([]Part{{Key:"source", Role:"source", Content: c.Content}}, c.Companions...)}
    }
    if c.Manifest != nil { m := *c.Manifest; if m.Kind == "" { m.Kind = "manifest" }; return m }
    return Manifest{Kind: "manifest", Parts: []Part{{Key:"body", Role:"body", Content: Text{Kind:"text", Text: c.Content.Text}}}}
}
```

三条路产出三种 Part 布局，但都是 `Kind: "manifest"`：routed blob 是「一个 `source` Part 加若干 companion」，显式 manifest 原样透传，纯文本是「一个 `body` Part」。这个函数同时是 `Digest` 的输入和 `Materialize` 的输入——**同一个函数既算身份又算内容**，这是三层身份能收敛的关键：Version id 的哈希输入与最终发布的 Manifest 出自同一个函数，所以「同一个 id」与「同一份字节」不会漂移。

companion 进身份这件事有个明确的注释：「Companions are submitted input too: they belong to the identity」。所以给同一个 PDF 加一个 companion，Version id 就变了——哪怕 source blob 完全没动。

### 第五步：slot 决定 Version id，而 slot 有两种来源

```go
slot := "digest:" + digest
if c.Revision != "" { slot = "revision:" + c.Revision }
```

- 有 `source_revision` 时，slot 就是 `revision:<值>`。这意味着**来源自己声明的版本号优先于内容哈希**：来源说「这是第 7 版」，哪怕字节和第 6 版一模一样，也会得到一个新的 slot、新的 Version。这是给「版本号是权威、内容可能重排」的来源准备的。
- 没有 revision 时，slot 是 `digest:<sha256>`。同一份字节永远落到同一个 slot。

然后是那个最容易读错的 `resolveDigestSlot`：

```go
func resolveDigestSlot(base, latest string, desired bool, slotErr error, order int64, incoming, desiredPosition string) (string, error) {
    if errors.Is(slotErr, pgx.ErrNoRows) { return base, nil }
    if slotErr != nil { return "", slotErr }
    if desired || !content.NewerPosition(incoming, desiredPosition) { return latest, nil }
    return base + "@" + strconv.FormatInt(order, 10), nil
}
```

`latest` 是「这个 digest 最近一次预约用的 slot」，`desired` 表示那次预约**是否仍然是 Record 的 desired Version**。三种情况：

1. 从来没预约过（`ErrNoRows`）→ 用 `base`，即 `digest:<hash>`；
2. 已预约过，且那次预约仍是 desired，**或者**本次提交的 position 不比 desired 更新 → 复用 `latest`，收敛到已有 Version；
3. 已预约过，那次预约不再是 desired，且本次 position 更新（即这是一次「回退到更早的字节」）→ 用 `base + "@" + order`，**铸一个新 slot**。

第 3 条就是「回退也是新版本」的全部机制。`order` 是本次接受的 `acceptance_order`（Record 上单调递增的计数器），所以 `@` 后缀天然唯一。为什么必须这样？因为如果回退复用旧 slot，`record_versions` 里那条旧行已经存在，`ON CONFLICT DO NOTHING` 会让「回到 A」变成一次无操作——于是 `current_version_id` 指回 A，但订阅侧看不到任何新事件，`match.corrected` 也就发不出去。ADR 0003 记的正是这条推论。

### 第六步：acceptGeneral 在一个事务里写预约、Receipt 与 outbox

`acceptGeneral` 是这个机制里并发最密的地方。它的做法是「先把所有栅栏一次性拿齐，再写」：

```go
guard.Queue(`WITH mode AS MATERIALIZED (SELECT pg_advisory_xact_lock_shared($2))
 SELECT pg_advisory_xact_lock_shared($1) FROM mode`, projectionRoutingLock, journalModeLock)
queueJournalClaim(guard, scope.Organization, "ingestion", c.Key)
queueJournalClaim(guard, scope.Organization, "record", recordID)
```

三把栅栏的层次是固定的：先是两把事务级 advisory 锁（投影路由锁 `projectionRoutingLock` 与 journal 模式锁 `journalModeLock`，都是 `pg_advisory_xact_lock_shared`），再是两处行级 `FOR UPDATE`（`journal_request_claims` 上的幂等键 claim、Record claim）。注释里写明了为什么用两个语句而不是一条：「Separate statements preserve fresh READ COMMITTED snapshots after lock acquisition」——先拿锁再读，拿到的快照才是锁之后的。

拿锁之后是四个写：

1. **Record upsert**（仅在 `!recordKnown` 时）：`INSERT INTO records(…) SELECT … WHERE EXISTS(SELECT 1 FROM corpora …) AND NOT EXISTS(ingestion_receipts …)`。注意 `WHERE EXISTS corpora` —— **Corpus 不存在时这里不插入，后面靠 `row.corpusExists` 报 NotFound**，而不是靠外键报错。
2. **`acceptance_order` 递增**：`UPDATE records SET acceptance_order=acceptance_order+1 … RETURNING acceptance_order,desired_position,withdrawn,record_acl`。这里 `NOT EXISTS(ingestion_receipts … request_key=$3)` 是幂等闸：同一个 key 重放时这条 UPDATE 影响 0 行。
3. **`accepted_revisions` 插入**：`INSERT INTO accepted_revisions(…, version_id, …, predecessor_id, command, accepted_at, title, source_media_type, connector_instance_id) VALUES(…) ON CONFLICT DO NOTHING`。`predecessor_id` 是一个相关子查询，按 `source_position` 的**长度优先、再按 C 排序**挑出「上一条」，凑不成就 NULL。`content.Title(c)` 在这里落库——它取 `Manifest` 里第一个 `Role == "title"` 的文本 Part，截断到 200 个 rune。
4. **`ingestion_receipts` + outbox + 两条事件**：`receipt.pending` 与 `record.accepted` 与 Receipt 在同一个事务里，`MutationID` 是 receipt id。

最后 `reservation.RowsAffected() == 1` 变成 `NewRevision`。这个返回值只在「这次调用真的预约了一个 Record 之前没有的 revision」时为真，重放永远是假——它驱动 `Service.Received` 回调，而那个回调的注释明确要求「must not block: it runs on the request path」。

### 第七步：publishAttempt 用一个 guard 判定 created / duplicate / conflict

发布是本页下游，但三层身份在这里闭环，所以必须看清。`preparePublication` 一进来就先读一个 guard：

```go
guard := `SELECT rc.state,
 (SELECT a.digest FROM accepted_revisions a WHERE a.organization=$1 AND a.record_id=$3 AND a.slot=$4),
 coalesce((SELECT r.withdrawn FROM records WHERE r.organization=$1 AND r.id=$3),false),
 EXISTS(SELECT 1 FROM record_versions WHERE organization=$1 AND id=$5)
 FROM ingestion_receipts rc WHERE rc.organization=$1 AND rc.id=$2`
```

四个值：Receipt 状态、**预约时记下的 digest**、Record 是否已撤稿、这个 Version id 是否已存在。然后三种结果：

- `state == "resolved"` → 直接返回，什么都不写（「Resolved receipts are immutable」）；
- `*reserved != w.Digest || withdrawn` → `outcome = "conflict"`，`versionID = ""`，`processing = "blocked"`，`code = "source_revision_conflict"`；
- 否则 `exists` 为真 → `outcome = "duplicate"`，为假 → `outcome = "created"` 并追加 `record.materialized` 事件。

「预约时记下的 digest」与「本次要发布的 digest」不等，意味着这次发布的工作是针对一个**已经被更新的预约取代**的 revision，所以它只能变成 conflict。这条判定把「先提交 A、再提交 B、A 的 worker 后到」这个经典竞态收敛成了「A 的 Receipt 变 conflict 而不是覆盖 B」。

### 第八步：objects 写两个不可变对象，Part 靠 PackRange 指向共享文本

发布要落三个东西：Manifest、归一化文本、以及 Part 到文本的坐标。`objects` 的做法值得细看：

```go
text := normalizedBytes(manifest, func(part Part, offset, length int64) {
    publication.Parts = append(publication.Parts, PartBlob{Key: part.Key, Role: part.Role, Pack: PackRange{Offset: &offset, Length: &length}})
})
```

`normalizedBytes` 走 `writeNormalized`，把**所有 `Kind == "text"` 的 Part 按 Manifest 顺序用单个换行拼起来**，并在写每个 Part 之前回调一次，把「它在拼接文本里的字节偏移与长度」记成 `PackRange`。所以整个 Version 的正文只存**一份** blob，每个 Part 靠 `(offset, length)` 定位——`version_parts` 表里的 `pack_offset` / `pack_length` 两列就是这个坐标，注释也说了「NULL ranges retain the standalone Part object semantics of legacy rows」。

Manifest 与文本两个对象是**并发写**的：

```go
go func() { defer close(manifestStored); manifestBlob, manifestErr = s.Blobs.Put(ctx, org, manifestBytes) }()
normalized, err := s.Blobs.Put(ctx, org, text)
<-manifestStored
```

注释解释了错误顺序：「report a normalized text failure first」。两处失败都归一化成 `errors.New(...)` 而不是把底层错误透出去，因为上层只关心「对象存储不可用」。

### 第九步：insertPublicationVersion 一次写入 Version、Parts 与 blob 行

真正落库的是 `insertPublicationVersion`，一个 CTE：

```sql
WITH version AS (
 INSERT INTO record_versions(organization,id,record_id,slot,digest,acceptance_order,source_position,
   predecessor_id,text_blob_id,manifest_blob_id,provenance,extensions,quarantined,processing,error_code,
   quarantine,materialized_at,quarantined_at,quarantine_stage)
 VALUES(…) ON CONFLICT(organization,id) DO NOTHING RETURNING id
), parts AS (
 INSERT INTO version_parts(organization,version_id,part_key,role,blob_id,pack_offset,pack_length)
 SELECT … FROM version CROSS JOIN unnest($17::text[],$18::text[],$19::text[],$20::bigint[],$21::bigint[]) p(...)
) SELECT EXISTS(SELECT 1 FROM version)
```

三个细节：

- `ON CONFLICT DO NOTHING` 加 `RETURNING id`，再 `EXISTS(SELECT 1 FROM version)` 得到 `created`。所以「这个 Version 是不是这次新建的」由数据库回答，不靠先查后写。
- `version_parts` 的 blob 不是新对象，而是 `content.StableID("blob", org, part.Blob.SHA256)` ——**内容寻址**。两个 Version 的正文完全一样时，`content_blobs` 里只有一行，`text_blob_id` 指同一个 key。
- `normalized` 与 `manifest` 的两个 blob key 也是 `StableID("blob", org, p.Normalized.SHA256)` 这种形式，所以 object 层的去重与数据库层的去重是同一套哈希。

`insertPublicationBlobs` 在它之前跑，做的是 `INSERT INTO content_blobs VALUES(…) ON CONFLICT DO NOTHING`，并且**先按 SHA256 排序**再插——注释给了理由：「acquiring shared hash identities in the same order across publications to avoid avoidable cycles」。两个并发发布如果各自按自己的 Part 顺序去抢行锁，就可能互相等待。

### 第十步：current_version_id 只在 desired 对得上时才移动

这是三层身份里唯一会动的东西，所以每一处写它都带条件。三条路径的写法不同：

**批量流水线**（`ingestion_pipeline.go`）：

```go
writes.Queue(`UPDATE record_versions SET baseline_ready=true,processing='idle',error_code='',retrieval_ready_at=`+firstStep("retrieval_ready_at")+` WHERE organization=$1 AND id=$2`, group.organization, seg.VersionID)
if guard.desired == seg.VersionID {
    writes.Queue(`UPDATE records SET current_version_id=$3 WHERE organization=$1 AND id=$2`, group.organization, guard.record, seg.VersionID)
}
```

**`promoteCanonical`**（`searchable.go`）：

```go
writes.Queue(`UPDATE record_versions SET baseline_ready=true,processing='idle',error_code='',retrieval_ready_at=`+firstStep("retrieval_ready_at")+` WHERE organization=$1 AND id=$2`, org, seg.VersionID)
if desired == seg.VersionID {
    writes.Queue(`UPDATE records SET current_version_id=$3 WHERE organization=$1 AND id=$2`, org, recordID, seg.VersionID)
}
```

**服务投影**（`serving_projection.go`）：

```go
UPDATE records SET current_version_id=$3 WHERE organization=$1 AND id=$2 AND (desired_version_id=$3 OR current_version_id=$3)
```

三处的语义不同但方向一致：前两处要求「本次建好基线的 Version 就是 desired」，第三处把「已经等于 desired」与「已经是 current」都放行，所以对同一个 Version 重复投影是幂等的。共同点是**基线就绪与指针移动在同一个 batch 里**——`baseline_ready=true` 与 `current_version_id=` 要么一起提交，要么一起回滚。

所以 `desired_version_id` 与 `current_version_id` 是两个不同的进度标记：`desired` 在**接受**时前进（`if content.NewerPosition(c.Position, position)` 成立时那条 UPDATE），`current` 在**基线就绪**时追上去。中间这个窗口里，一条 Record 的 desired 指向新 Version、current 还指着旧 Version，而 `Availability.State` 与 `Searchable` 会把这件事报出来。

<figure class="wiki-viz" data-viz="quivr-correction-diff" data-kind="state-diff" data-title="更正前后：旧 Version 仍在、current_version_id 改指新 id，回退则再铸一个新 Version"></figure>

## 一次操作里数据怎么变

拿一条完整的更正走完：Corpus `news` 里已有 `RecordKey = "2026-0312-a"` 的 v1（正文 A），现在提交正文 B，然后提交正文 A 做回退。

起点：`records` 一行（`current_version_id = v_A`、`desired_version_id = v_A`），`record_versions` 一行（`id = v_A`、`slot = digest:hashA`），`accepted_revisions` 一行。

| 步 | 动作 | `accepted_revisions` | `record_versions` | `records.current_version_id` | Receipt outcome |
|---|---|---|---|---|---|
| 0 | 起点 | `digest:hashA` → `v_A` | `v_A` | `v_A` | — |
| 1 | 提交正文 B，`Key=k2` | — | — | `v_A` | 新建 `pending` |
| 2 | `StableID("record", …)` | 不变 | 不变 | `v_A` | — |
| 3 | `Digest(c)` 得 `hashB`，slot = `digest:hashB` | — | — | `v_A` | — |
| 4 | `acceptance_order` 从 1 变 2 | — | — | `v_A` | — |
| 5 | 插 `accepted_revisions`：slot `digest:hashB`，`version_id = v_B`，`predecessor_id = v_A` | +1 行 | — | `v_A` | `pending` |
| 6 | `NewerPosition` 成立 → 推 `desired_version_id` | 2 行 | — | `v_A`（desired 已是 `v_B`） | `pending` |
| 7 | worker `preparePublication`：guard 读 `reserved = hashB`，等于本次 digest | 2 行 | — | `v_A` | `running` |
| 8 | `insertPublicationVersion`：`ON CONFLICT DO NOTHING RETURNING` 得到 created | 2 行 | +1 行 `v_B` | `v_A` | — |
| 9 | `insertPublicationBlobs`：只插新的文本/manifest blob 行 | 2 行 | 2 行 | `v_A` | — |
| 10 | 基线就绪，`guard.desired == v_B` → 推 current | 2 行 | 2 行 | **`v_B`** | `resolved / created` |
| 11 | 提交正文 A 做回退，`Key=k3` | 2 行 | 2 行 | `v_B` | — |
| 12 | `Digest` 又算出 `hashA`，`resolveDigestSlot` 见 `latest = digest:hashA`、`desired = false`、position 更新 | — | — | `v_B` | — |
| 13 | slot 变 `digest:hashA@3`，新 Version id `v_C` | +1 行 | — | `v_B` | `pending` |
| 14 | 基线就绪 | 3 行 | +1 行 `v_C` | **`v_C`** | `resolved / created` |

四点值得留意。

**第一，第 8 步之后 `v_A` 和 `v_B` 都在。** 更正不是覆盖：`record_versions` 里两行都在，`v_A` 的 `current_version_id = v_A` 那个等式只是不再成立。所以「按 id 读历史版本」这条接口永远有效，只要它还满足 `eligibleVersionSQL`——`v.baseline_ready AND NOT v.quarantined AND NOT r.withdrawn AND NOT EXISTS(tombstones)`。注意这个谓词**不含 current 性**，注释也明说「callers that need currentness add `r.current_version_id = v.id` explicitly」。历史可读与当前性是两个正交的判断。

**第二，第 13 步的 `@3` 后缀是本页最重要的一行。** 如果 `resolveDigestSlot` 在第 3 种情况下返回 `base`（即 `digest:hashA`），那么第 14 步的 `INSERT … ON CONFLICT DO NOTHING` 会无声失败（`v_A` 已存在），`created = false`，guard 把 outcome 记成 `duplicate`，`current_version_id` 也**不会**移动——因为移动它的那行要求 `guard.desired == seg.VersionID`，而 desired 指的还是旧的那个。于是「回退」在系统里表现为一次无操作。`@order` 后缀把这个无操作变成一次真正的发布。

**第三，`predecessor_id` 与 `source_position` 是两件事。** `predecessor_id` 在 `accepted_revisions` 插入时算出来，判据是 `source_position` 的「长度优先、再按 C 排序」比较，它记的是「来源顺序上的前一条」。而 `desired_version_id` 的推进判据是 `content.NewerPosition(c.Position, position)`，`NewerPosition` 在任一侧为空时**返回 true**，否则按 `big.Int` 比较。两条判据不同源，所以 `predecessor_id` 可以指向一条已不是 desired 的 Version——它是审计线索，不是当前性依据。

**第四，第 5 步到第 6 步之间，`desired` 已经前进但 `current` 没有。** 这个窗口的宽度等于「从接受到基线就绪」的时长，里面包含归一化、切分、嵌入、投影这一整条流水线。窗口里 `Record.CurrentVersionID` 还是 `v_A`，`CurrentAcceptedAt` 也还是 A 的接受时间——目录分页读的是 `records` 单表，所以**目录不会因为一条还没就绪的更正而抖动**。这是把 `current_accepted_at` 物化在 `records` 上的直接收益。

### 为什么三层，而不是两层

两层（Record + 内容）不够：如果每次更正都改 Record 上的内容字段，「历史可读」就没了，订阅侧也无法判断「这条 Record 变过几次」。两层（内容 + Version，没有 Record）也不够：没有 Record 就没有一个稳定的锚去挂「当前是谁」，每次读都得靠 `Source` 三元组现算出一个 id 再去查——那等于把主键算在每次读上，且没有任何地方能存 `withdrawn`。

三层（Corpus + Record + Version）刚好覆盖三类变化速度：Corpus 几乎不变（名字、检索配置），Record 只变两个指针，Version 完全不变。变化速度分层是这套模型的骨架——**读多写少的部分放不可变对象里，读少写多的部分放可变行上**。

### 为什么 Version 身份不含 Key，也不含 Position

`Digest` 只看 `Manifest` 与 `Extensions`，这是一个有代价的选择：如果它把 `Key` 也算进去，那「不同幂等键提交同样内容」会产生两个 Version，而「同一个 Key 重放」会收敛——两种情况混在一个哈希里，`duplicate` 与 `conflict` 就分不开了。如果把 `Position` 算进去，那「按来源顺序重新排一次」就会造出一堆内容相同、id 不同的 Version。

代价是：**`Position` 变了但内容没变时，Version 身份不变，于是 `current_version_id` 也不会动**。要让一次纯位置更新触发重新发布，只能用 `source_revision`（走 `revision:` slot）。这是这套身份设计里一条真实的空档，靠来源侧「用 revision 表达顺序变化」来兜。

## 关键取舍

### 取舍一：Record 不跨 Corpus，而不是「一条内容多个 Corpus 归属」

代价是同一篇稿子要进两个 Corpus 就得提交两次，得到两个 Record id、两份 Version、两份 blob 存储。对「一篇稿子同时投给多个频道」的场景，这是纯浪费——而且两份副本的更正要各自提交，没办法一次改完。

换成「Record 与 Corpus 多对多」会怎样：`records` 变成 `record_corpora` 关联表，`current_version_id` 挂在哪张表上就要重新想——如果挂在 Record 上，那两个 Corpus 共享一个当前版本（一个 Corpus 的读者看到另一个 Corpus 的更正）；如果挂在关联上，那「当前版本」就成了 Corpus 级概念，`Record` 退化成一层没用的壳。**用「一份内容一个 Corpus」换掉「当前性到底属于谁」这个无法回答的问题**，这笔交易在内容引擎里是划算的。

### 取舍二：回退铸新 Version，而不是复用旧 Version

代价是存储。反复在 A 和 B 之间来回改十次，就有十个 Version、十份（内容寻址后其实是一两份）blob、十条 `accepted_revisions`、十次完整的切分与嵌入。`purge` 那套「dead version」判定（既不是 current 也不是 desired）能回收一部分，但回收有 grace period，短时间内存储会涨。

换成「回退复用旧 slot」会怎样：`current_version_id` 能正确指回去，但整个事件链断掉——没有 `record.materialized`，没有 `receipt.resolved` 之外的新事实，订阅侧收不到 `match.corrected`，`match.corrected` 的 `PreviousMatchID` 也无从指起。**用「每次回退多一份存储」换掉「事件流必须能表达回退」这个能力缺口**。测试里那条断言写得很清楚：`if v3 == v1 { t.Fatal("revert reused the earlier Version") }`。

### 取舍三：当前性是现算谓词，不是 Version 上的布尔字段

代价是每次读都要 join `records`。`versionManifest`、`VersionStatus`、`receipts`、`facets` 里出现的每一处 `coalesce(r.current_version_id=v.id,false)` 都是一次额外的行访问，而 `records` 与 `record_versions` 是两个表。

换成「Version 行上存一个 `is_current` 布尔」会怎样：每次移动 current 就要写两行（旧 Version 置假、新 Version 置真），两行必须在同一个事务里，且任何绕过这条路径的写入（重建、回填、投影切流）都得记得同步它——一致性从「一个等式」退化成「一次双写」。**用一个每次都要算的谓词换掉一个必须永远同步的冗余字段**，这条在并发写路径多的系统里几乎总是对的。

### 取舍四：Digest 只哈希 Manifest 与 Extensions，不哈希整条命令

代价是 `Provenance`、`ACL`、`Position`、`ConnectorInstanceID` 的差异**不产生新 Version**。其中 `ACL` 的差异被显式拦成 `ErrConflict`，`Position` 的差异被 `desired` 推进逻辑吸收，`ConnectorInstanceID` 故意不进 canonical（`json:"-"`）。但 `Provenance` 是真空档：同一个 Manifest、不同 `Provenance` 的两次提交会收敛到同一个 Version，后一次写的 `Provenance` 不会覆盖前一次——因为 `ON CONFLICT DO NOTHING`。

换成「哈希整条命令」会怎样：一次纯粹的重放（同一个 Key、同样的字节）也会算出同样的哈希，没问题；但一次「同一份内容、不同幂等键」的提交会造出新 Version，而那是 `duplicate` 该处理的情况，不该产生新版本。**用「Provenance 差异可能丢」换掉「幂等语义被哈希搅乱」**，方向是对的，但代价要写清楚。

## 边界与常见误解

**误解一：以为 `idempotency_key` 决定 Version 身份。** 它只决定 Receipt 身份（`StableID("receipt", org, "ingestion", key)`）。Version 身份来自 `slot`，默认是 `digest:` 加 `Digest(c)` 的 SHA-256，与 key 无关。所以两个不同的 key 提交同样的内容，会得到两条 Receipt、一个 Version，第二条 Receipt 的 outcome 是 `duplicate`。

**误解二：以为 `Revision` 是同义于「第几版」的提示字段。** 它一旦非空就**接管** slot：`slot = "revision:" + c.Revision`，`digest:` 整个不用了。这意味着两个字节不同但 `Revision` 相同的提交会算出同一个 Version id，`ON CONFLICT DO NOTHING` 让后者无声丢弃。`Revision` 是权威声明，不是注释。

**误解三：以为 `current_version_id` 总是等于「最新一次成功提交的 Version」。** 它等于「最新一次**基线就绪**且仍是 desired 的 Version」。接受与就绪之间隔着归一化、切分、嵌入、投影整条流水线，窗口里 current 还指着旧的。

**误解四：以为撤稿会删掉 Version。** `Withdraw` 只做三件事：`records.withdrawn = true`、`accepted_order` 递增、写一条 Tombstone。Version 行一条都不动。可见性由 `recordGoneSQL`（`r.withdrawn OR EXISTS(tombstones)`）在读取时现判。所以撤稿是不可逆的可见性翻转，不是数据删除——真正的对象回收由 `purge` 按 grace period 另走一条路。

**误解五：以为 `Manifest.Parts` 的父链能表达任意深的结构。** `CheckManifest` 的循环上溯、`Part.Key` 唯一、`maxManifestParts = 256`，以及 `boundedManifestStructure` 的 64KB 上限，三者加起来把结构压得很扁。256 个 Part、64KB 的非文本结构，对一篇文章够用，对一本书不够。

**误解六：以为 `BlobSHA256` 是客户端提供的。** 它只由引擎写：routed blob 路径里来自 `verifyPartBlob` 的返回值，manifest 的 Blob Part 同理，`verifyCompanions` 也一样。`Text.BlobSHA256` 的注释说它是「canonical internal provenance and is not part of the public transport shape」——传输层根本不给这个字段。

**误解七：以为 `AcceptedAt` 一定非空。** 它来自 Receipt，注释写「nil when no receipt records it」。所以拿 `AcceptedAt` 当排序键是不安全的，目录排序用的是 `records.current_accepted_at`（触发器维护，`-infinity` 兜底）。

**误解八：以为越界的 Record 会返回 `Forbidden`。** `scope.Contains` 失败时返回的是 `corpus.ErrNotFound`。单条读（`scopedRecord`、`scopedVersion`）、批量读（`Lookup`）、提交（`accept` 的第一个检查）全都一样。这是刻意的：越权与不存在对调用方必须是同一个答案，否则 id 本身就成了信息泄漏。

**误解九：以为「归档的 Corpus」在每条路径上都返回同一个错误。** 三条路各不相同：`Record` 与 `Version` 的读路径走 `visibleCorpus`，`c.Archived` 为真返回 **`ErrNotFound`**（注释：「Public content reads respect archive visibility. Trusted workers still read retained content」）；目录路径走 `authorizeCatalog`，返回的是 **`corpus.ErrArchived`**（`publicerr.CorpusArchived`）；而 `accept` 的候选查重只看 `EXISTS(SELECT 1 FROM corpora …)`，**根本不看 `archived`**。所以向一个已归档的 Corpus 提交是能成功的——归档挡的是读与目录，不是写。

**误解十：以为 `source_blob_ids` 是自由字段。** 内联正文路径**禁止**它非空（`ErrUnsupported`），manifest 路径要求每个 id 都经 `BlobSource.VerifiedBlob` 验过且 `verified.ID == id`，否则 `ErrUnverifiedBlob`。所以一个 manifest 不能凭空声称自己源自某个 Blob——那正是内联文本路径会拒绝的事，两条路必须一致。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/content/content.go` | `Source` | 三层里唯一进 Record 哈希的三元组 |
| `internal/content/content.go` | `Command` | 字段布局与 json 标签，哪些进 Digest |
| `internal/content/content.go` | `Record` | 两个可移动指针与 `withdrawn` 单向翻转 |
| `internal/content/content.go` | `Version` | 不可变事实与现算投影的分界 |
| `internal/content/content.go` | `ManifestFor` | 三种输入折成同一 Manifest 形状 |
| `internal/content/content.go` | `Digest` | 只哈希 Manifest 与 Extensions |
| `internal/content/content.go` | `StableID` | `prefix + "_" + sha256(json(values))` |
| `internal/content/content.go` | `CheckManifest` | Part 上限、唯一键、父链无环、结构体积 |
| `internal/content/content.go` | `objects` | Manifest 与归一化文本并发写、PackRange 记账 |
| `internal/content/steps.go` | `Title` | 取第一个 `role=title` 文本 Part，截 200 rune |
| `internal/corpus/corpus.go` | `Scope` | `Corpora` 列表加 `Actions` 列表 |
| `internal/corpus/corpus.go` | `Contains` | 越界返回 NotFound 的那一行 |
| `internal/adapters/postgres/submissions.go` | `acceptAttempt` | 派生 recordID / receiptID / slot，先查重放 |
| `internal/adapters/postgres/submissions.go` | `acceptGeneral` | 三把栅栏、四个写、`NewRevision` 返回值 |
| `internal/adapters/postgres/submissions.go` | `resolveDigestSlot` | 回退铸新 slot 的三种分支 |
| `internal/adapters/postgres/submissions.go` | `withdrawAttempt` | 只翻 `withdrawn` 与写 Tombstone |
| `internal/adapters/postgres/content.go` | `publishAttempt` | 发布事务入口 |
| `internal/adapters/postgres/content.go` | `preparePublication` | guard 四值判定 created/duplicate/conflict |
| `internal/adapters/postgres/content.go` | `Work` | 从 Receipt 与预约行重建发布上下文 |
| `internal/adapters/postgres/eligibility.go` | `recordGoneSQL` | 撤稿与 Tombstone 的合并谓词 |
| `internal/adapters/postgres/eligibility.go` | `eligibleVersionSQL` | 不含 current 性的可读性谓词 |

## 参考

- [quivr 官方仓库](https://github.com/QuivrHQ/quivr)：本页所有符号的出处，`internal/content/content.go` 与 `internal/adapters/postgres/` 覆盖了三层身份的完整定义与落库路径。
- [ADR 0003：revision slots 与回退](https://github.com/QuivrHQ/quivr/tree/main/docs)：`resolveDigestSlot` 里「回退到更早字节要铸新 slot」这条规则的决策记录，源码注释直接引用它。
- [PostgreSQL 文档：INSERT … ON CONFLICT](https://www.postgresql.org/docs/current/sql-insert.html)：`DO NOTHING` 与 `RETURNING` 组合在「判断这次是不是新建」上的语义，`insertPublicationVersion` 与 `insertPublicationBlobs` 都依赖它。
- [Go 标准库 crypto/sha256](https://pkg.go.dev/crypto/sha256)：`Hash` 与 `StableID` 的底层，解释了为什么「同一份字节同一个 id」在跨进程、跨重启之后仍然成立。

## 与主核 / AI 的关系

主核的存储层有「表 + 行 + 事务」这套结构，但没有把「来源身份 / 内容快照 / 权限边界」拆成三层——一条记录的身份与内容通常在同一行上。对照这一页，五条工程启示：

1. **把「不变量」和「会变的东西」放进不同的对象，并用哈希把不可变那个锁死。** quivr 的 Version id 是内容的哈希，所以「同一个 id 一定是同一份字节」这件事不需要任何运行时检查。给 agent 设计落盘结构时，凡是要「审计可回溯」的东西，都该让 id 由内容决定，而不是由插入顺序决定。
2. **「回退」必须是一次新事实，不能是一次指针回指。** 如果回退只是 `current_version_id` 指回旧 id，那所有下游（事件流、订阅、审计）都要额外判断「这次指针变化是回退还是前进」。铸一个新 Version 把「回退」降维成「又一次发布」，下游一行都不用改。这条对 agent 的变更管理同样成立：回滚一次部署应该是「一次新的部署」，不是「把上一次的部署记录改回去」。
3. **幂等键与内容指纹是两个不同的闸，不能合成一个。** Receipt 用 key 判「这个请求我处理过没有」，Version 用 digest 判「这份内容我存过没有」。合成一个哈希会让「不同 key 同样内容」和「同 key 重放」混成一件事，`duplicate` 与 `conflict` 就分不开了。
4. **越权与不存在必须返回同一个答案。** `scope.Contains` 失败返回 `ErrNotFound` 而不是 `Forbidden`，这一条在单条读、批量读、写路径三处完全一致。给 agent 设计工具时同理：不要用「资源不存在」和「你没权限」两种错误区分去泄漏 id 的存在性。
5. **当前性要能被现算，而不是被存下来。** `current_version_id` 只有一处真实来源，其他所有「是不是当前」的判断都是 `coalesce(r.current_version_id=v.id,false)` 这个等式。凡是有「最新/当前/激活」概念的系统，都应该追求这种「判据只有一个指针」的形态——否则同步逻辑本身会成为新的故障源。
