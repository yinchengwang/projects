---
project: quivr_main
feature: receipt-withdraw
title: Receipt 的幂等接受与 Withdraw 围栏
page_type: feature
schema_version: 2
refs:
  - path: internal/content/content.go
    symbols: [Accept, accept, Withdraw, withdraw, Receipt, Withdrawal]
  - path: internal/content/submission.go
    symbols: [Submitter, Submit, Batch]
  - path: internal/adapters/postgres/submissions.go
    symbols: [acceptAttempt, acceptGeneral, withdrawAttempt]
  - path: internal/adapters/postgres/receipts.go
    symbols: [buildAcceptLookupQuery, scanReplayReceiptRow, hydrateReceipt]
  - path: internal/adapters/postgres/first_revision.go
    symbols: [acceptFirstRevision]
  - path: internal/adapters/postgres/compact_storage.go
    symbols: [requestMatchesDigest, importRequestStorage]
---

# Receipt 的幂等接受与 Withdraw 围栏

## 先讲个场景

你的采集器从上游 RSS 拉一页十篇文章，逐条往 quivr 灌。网络抖动，客户端超时重试了一次——同一批命令带着同样的 `idempotency_key` 又发了一遍。你担心的是两件事：会不会多出十条记录？会不会多派出十个后台任务？

第二件事更吓人。运维误操作，把一条已经被抓取入库的文章撤了稿。你手忙脚乱地把同样的正文再提交一次，想「复活」它。结果既不是 200 也不是「已经存在」，而是一个 `409 idempotency_conflict`。你去看数据库，那条 Record 的 `withdrawn` 是 `true`，`current_version_id` 一个字节都没动，历史 Version 全都还在，也没有被删。

再往后，你换了个只带 `content:write`、没有 `content:read` 的 key 去提交，成功拿到了 202，可返回的 Receipt 里 `record_id` 和 `version_id` 都是空的。你以为这是 bug，其实这正是设计：**写入权限不自动带来「你刚写的东西叫什么名字」这条信息**。

这三件事对应本页的两个机制：`Receipt` 是「这条命令我处理过没有」的持久答案，它把一个请求身份（`idempotency_key` + route family）绑到一次不可改写的处理结论上；`Withdraw` 是一个**吸收态**命令（absorbing command），它不删任何东西，只给 Record 打一个单向翻真的围栏标记，于是此后一切「把这条身份重新发布出去」的路径都只能撞到同一个终态冲突。

先把边界说清楚：本页讲的是**命令的身份与结论**，不是**内容的身份**。Corpus/Record/Version 三层怎么派生、`current_version_id` 怎么移动、`CheckManifest` 怎么校验，都在相邻页面里；这一页只关心「同一条命令重复到达会发生什么」和「一条身份被围栏之后，谁还能动它」。

## 一句话职责

`content.Service.Accept` 把一次提交压成一个由 `StableID("receipt", org, "ingestion", key)` 定名的 `Receipt`，落库时先按 `(organization, route_family, request_key)` 查重放、比对 `request_digest`，只有真正新预约的 revision 才回调 `Received`；`content.Service.Withdraw` 用同一个 `Source` 三元组派生同一个 Record id，在一个事务里把它标成 `withdrawn`、写一条 Tombstone、发一条只发一次的 `record.withdrawn` 事件，并留下一个 `state='resolved'`、`outcome='withdrawal_applied'` 的 Receipt——两条路径共用一套身份词汇，但走各自的 route family，且 Withdraw **从不发布 Version**。

## 机制是什么

### 它解决什么

三个问题，对应三处硬约束。

**第一，「重复」必须有一个稳定的判定标准，且这个标准不能是「看起来一样」。** HTTP 层的重试、客户端的超时重发、消息队列的至少一次投递，都会让同一条命令到达多次。如果靠「内容相同就跳过」，那「同一份正文、不同的来源顺序」也会被误判成重复。quivr 的做法是把**请求身份**与**内容身份**拆开：Receipt 由 `idempotency_key` 定名，Version 由内容摘要定名。前者回答「这条命令我见过吗」，后者回答「这份字节我存过吗」。两条闸分开之后，「不同 key 提交同样内容」得到两条 Receipt、一个 Version（第二条 outcome 是 `duplicate`），「同 key 提交不同内容」得到一条 Receipt 与一个 `409`。这两种情形在合并成一条闸的系统里是分不开的。

**第二，「重放」不能只是「返回上次的响应」。** 幂等键最容易做错的地方是「命中缓存就返回 200」。quivr 的重放路径要重新水化 Receipt：它把 receipt 行 join 上 `records` 与 `record_versions`，现算 `availability`、`processing`、`current` 与 `withdrawn`，再把 `code` 折成 `Diagnostics`。所以同一个 key 在今天重放和在前天重放，**结论相同、视图不同**——Receipt 的状态是冻结的事实，它引用的 Version 的可用性是实时算的。这也解释了为什么 `hydrateReceipt` 里有一堆 `if row.baseline` / `if row.quarantined`：Receipt 的 `availability` 不是存下来的，是读出来的时候按 Version 当前状态拼的。

**第三，「撤稿」必须比「发布」强，而且强得不需要调度。** 一条命令被接受之后，后台 worker 可能还在排队、正在归一化、正在写对象存储。如果撤稿只是「删掉那条 Record」，一个晚到的 worker 会把刚删的东西又写回去。所以 quivr 选了另一条路：撤稿只写一个**永不撤销的标记**，然后让所有写入路径在提交前检查这个标记。`withdrawAttempt` 的注释把这句话写死了：「No projection work is dispatched; stale projection objects are hidden by canonical hydration」——撤稿**不派发任何补偿工作**，它只让旧的投影对象在规范化读取时被挡掉。这是一个「读时过滤」而非「写时清理」的取舍，代价后面会讲。

### 它不解决什么

四条边界，都是读代码时最容易高估它的地方。

- **Receipt 不是「请求日志」。** 默认配置下 `ingestion_receipts.canonical_request` 是**空的**，`command` 列是 `{}`。`importRequestStorage` 在 `RetainImportAuditDetail` 为假时，把请求体压成空字节、把命令压成 `{}`，并且从「执行输入」里删掉 `idempotency_key`、`source_revision`、`source_position` 三个只在传输层有意义的字段。这样做的理由是存储：一次导入十万条，每条都留一份完整 JSON 是不可接受的。所以想事后审计「这条命令的原始正文长什么样」，必须显式打开 `RetainImportAuditDetail`。默认路径下，重放判定靠的是 `request_digest` 那一列 32 字节的哈希。
- **Receipt 不记录「失败的尝试」。** 表上有 `CHECK((state='pending' AND outcome IS NULL) OR (state='resolved' AND outcome IS NOT NULL))`，也就是说 Receipt 只有两个状态、四个 outcome，且**没有 `failed`**。契约文本写得很直白：「Infrastructure retry never resolves a Receipt as failed」。原因：如果一次对象存储超时被记成 failed，那客户端就永远不能重试同一个 key 了。所以 Receipt 只会「还没结论」或「有结论」，基础设施抖动靠重试而不是靠状态表达。真正的失败落在别处——`quarantined` 是 Version 的属性，`error_code` 是处理诊断，不是 Receipt 结论。
- **Withdraw 不校验「这条 Record 存在过」。** `withdrawAttempt` 里那句 `INSERT INTO records(organization,id,corpus_id,namespace,record_key) VALUES(...) ON CONFLICT DO NOTHING` 意味着**可以先撤稿、后提交**：一条从未被接受过的来源三元组，撤稿会凭空造出一条 `withdrawn=true`、`acceptance_order=1` 的 Record 行。这不是漏洞，是刻意保留的能力（先围栏再让采集器慢慢跑，避免竞态窗口里漏掉一条）。代价是 `records` 表里会有「没有 Version、没有 Revision、只有 withdrawn」的行。
- **Withdraw 不检查 ACL 一致性。** `acceptGeneral` 里那条 `withdrawn || len(c.ACL) > 0 && !slices.Equal(c.ACL, acl)` 是提交路径的 ACL 校验；`withdrawAttempt` 完全没有对应的检查——它连 ACL 都不读。所以撤稿不会因为「你的 ACL 和存量的不一样」而失败，它只有一个前置：这个 Corpus 在不在你的 scope 里。

### 上下游是谁

- **上游（HTTP 层）**：`handleIngestRecord` 走 `Content.Submit(scope, ...)`，`handleIngestBatch` 走 `Content.Batch(scope, ...)`，`handleWithdrawRecord` 走 `Content.Withdraw(scope, content.Withdrawal{}, prepare)`。三条路都在**读 body 之前**做一次 `scope.Require`：`Submit` 与 `Batch` 分别是 `ActionContentAccept` 与 `ActionContentBatch`，`Withdraw` 是 `ActionContentWithdraw`。三者都要求 `content:write`；`ContentAccept` 与 `ContentWithdraw` 在动作表里额外标了 `allCorpora: false`（意思是「不要求组织级 scope，corpus 级 key 就能用」），`ActionContentBatch` 那一行只有 `permissions`、没写 `allCorpora`，所以它取零值 `false`——三个动作在这一点上表现一致。真正限制「只能写某个 Corpus」的不是这张表，而是 `accept`/`withdraw` 里的 `scope.Contains(c.Source.CorpusID)`。
- **下游（存储层）**：`SubmissionStore.Accept` / `SubmissionStore.Withdraw` 各自包一层 `retryJournalWriteWithLimit`，只对 PostgreSQL 的 `40P01`（死锁）重试，最多 8 次（1 次初始 + 7 次重试），退避是 1ms 到 250ms 的抖动指数。死锁是唯一安全的重试对象，因为 PostgreSQL 保证死锁的事务一定没提交；连接错误与「提交结果未知」必须冒泡给调用方。
- **邻居**：`TrustedAccept` / `TrustedWithdraw` 是同一个内部函数的另一组入口，区别只有两个——scope 是现造的（`corpora: [corpusID]`）、`reveal` 固定为真。它们存在的理由是采集连接器已经通过实例绑定拿过授权，不需要再走一次动作表。

<figure class="wiki-viz" data-viz="quivr-accept-step-machine" data-kind="step-machine" data-title="Accept 的推进：清引擎身份 → 查动作表 → 四段校验 → Submissions.Accept → 只为新 revision 回调 Received → reveal 裁剪返回体"></figure>

## 数据结构长什么样

### Receipt：十一个字段，只有一个不是事实

`Receipt` 是这套机制里唯一被外部看到的「结论对象」，它的字段分成三类：身份、结论、现算视图。

| 字段 | json 标签 | 类型 | 来源 |
|---|---|---|---|
| `ID` | `receipt_id` | `string` | `StableID("receipt", org, routeFamily, key)` |
| `State` | `state` | `string` | `pending` / `resolved`，落库后不变 |
| `Outcome` | `outcome` | `string` | `created` / `duplicate` / `withdrawal_applied` / `conflict` |
| `RecordID` | `record_id` | `string` | 身份派生结果；`reveal=false` 时被清空 |
| `VersionID` | `version_id` | `string` | 发布后才有；`reveal=false` 时被清空 |
| `Source` | `source` | `Source` | 回显提交的三元组 |
| `Processing` | `processing` | `Processing` | `state` + 可选 `phase`（`baseline` / `enrichment` / `materialization`） |
| `Availability` | `availability` | `*Availability` | **现算**；`reveal=false` 时为 nil |
| `Diagnostics` | `diagnostics` | `[]Diagnostic` | **现算**；从 `error_code` 或 isolation 原因折出来 |
| `NewRevision` | `-` | `bool` | 只在接受当次有意义，不出去 |

`NewRevision` 那个 `json:"-"` 值得单独说。它的注释写着「Reports, on the call that accepted the command, that it reserved a revision the Record did not have yet」。它的唯一消费者是 `Service.accept` 的最后一段：

```go
if err == nil && result.NewRevision && s.Received != nil {
    s.Received(scope.Organization, c.Source.Namespace)
}
```

而 `Received` 的注释又补了一句「It must not block: it runs on the request path」。所以这是一个**确认语义**的钩子：它只在「这条命令真的预约了一个 Record 之前没有的 revision」时触发，重放永远是假。`reservation.RowsAffected() == 1` 是它在存储层的唯一来源——`accepted_revisions` 的 `ON CONFLICT DO NOTHING` 影响了 1 行，才算新预约。

`Availability` 的三个字段也全是现算：`state` 有四个取值（`materialized` / `building_baseline` / `retrieval_ready` / `quarantined`），`is_current` 是 `coalesce(r.current_version_id=v.id,false)`，`searchable` 是 `row.baseline && a.Current`。注意 `a.Current = a.Current && !row.withdrawn && !row.quarantined` 这一行——**一条已被撤稿的 Record，它所有 Version 的 `is_current` 都是 false**，哪怕 `records.current_version_id` 还指着它。当前性在这里被「撤稿」二次否决。

### Withdrawal：三个字段，其中一个只是备注

```go
type Withdrawal struct {
    Key    string `json:"idempotency_key"`
    Source Source `json:"source"`
    Reason string `json:"reason,omitempty"`
}
```

三个字段里只有前两个进哈希。`Reason` 是自由的、可选的、**参与重放判定**的——注意这一点：`canonical, _ := json.Marshal(w)` 把 `Reason` 也序列化进去了，而 `requestDigest` 是 `canonical` 的 SHA-256。所以测试里那条断言是成立的：

```go
changed := withdrawal
changed.Reason = "different reason"
if _, err = service.Withdraw(ctx, scope, changed); !errors.Is(err, content.ErrConflict) {
```

**同一个 key、只改 `Reason`，会返回冲突而不是「幂等命中」。** 这是「重放」定义严格到字节级的直接后果：任何字段变了，就不是同一条命令。同一套逻辑也适用于 `Command`：`compact_receipts_test.go` 里那条 `changed.Position = "2"` 期望的正是 `ErrConflict`。

`Withdrawal` 的结构体注释里有一句话概括了它的全部性质：「an absorbing command that fences a Record identity. It shares the Source identity vocabulary with ingestion but uses its own receipt route family and never publishes a Version」。

### 表上的两个唯一约束，决定了两种幂等

存储侧有两个层次的唯一性，它们对应两种不同的幂等语义：

| 约束 | 位置 | 冲突时发生什么 |
|---|---|---|
| `UNIQUE(organization, route_family, request_key)` | `ingestion_receipts` | 同 key 同族 = 同一条 Receipt；查重放 |
| `UNIQUE(organization, record_id, acceptance_order)` | `ingestion_receipts` | 同 Record 同序号不可能出现两次 |
| `PRIMARY KEY(organization, record_id, slot)` | `accepted_revisions` | 同内容同位置 = 同一次预约，`DO NOTHING` 收敛 |
| `PRIMARY KEY(organization, id)` | `tombstones` | 同一条撤稿只留一个墓碑 |

`route_family` 这一列是后加的（`008_withdrawal_receipts.sql`），迁移里写了两句注释：先把 `(organization, request_key)` 的唯一约束拆掉，换成三元组，并加一条 `CHECK(route_family IN ('ingestion','withdrawal'))`。理由是「a client can safely reuse a key across the ingestion and withdrawal families without a false conflict」。这条设计很实在：客户端没必要为了「同一篇文章先提交再撤稿」维护两套 key 空间，同名 key 在两条 route family 里各自独立。

还有一列值得点出来：`acceptance_order`。它以 `UNIQUE(organization, record_id, acceptance_order)` 的形式把「第几次操作这条 Record」做成一个可用的序号。提交路径用 `acceptance_order=acceptance_order+1` 推进它，撤稿路径也用同一个表达式推进它，所以两条路径共享同一个计数器——**一次撤稿会占掉一个序号**。这就是为什么撤稿之后再用新 key 撤稿，`order` 会从 2 跳到 3 而不是停在 2：序号是按「对这条 Record 的写操作次数」发的，不是按「提交次数」发的。

## 怎么实现的

### 第一步：Accept 先摘掉引擎身份，再查动作表

`Service.Accept` 只有三行，但顺序不能换：

```go
func (s Service) Accept(ctx context.Context, scope corpus.Scope, c Command) (Receipt, error) {
    c.ConnectorInstanceID = ""
    if err := scope.Require(corpus.ActionContentAccept); err != nil {
        return Receipt{}, err
    }
    return s.accept(ctx, scope, c, scope.Allows("content:read"))
}
```

第一行是**信任边界**：`ConnectorInstanceID` 永远由引擎写，客户端不能自称是某个采集实例。批量的 `Submitter.Accept` 同样第一行清空它，`TrustedAccept` 则故意不清——那是采集连接器已经通过实例绑定拿过授权之后才走的路。

第二行是**授权先于一切**：`ActionContentAccept` 要求 `content:write`。注意这一步在 `accept` 之前，所以一个没有写权限的 key 连 `scope.Contains` 都不会跑，拿到的错误是 `corpus.ErrForbidden`。而 `Corpus` 越界是 `accept` 里第一行 `scope.Contains` 的事，返回 `corpus.ErrNotFound`。两个错误的**分界线是权限 vs 资源**：权限缺失一律 Forbidden，资源不可见一律 NotFound——这也是 `Require` 注释里的意思：「Resource visibility stays with the service so an inaccessible resource retains its not_found answer」。所以不要简单地记成「写路径返回 Forbidden」：**写路径上两种错误都会出现**，取决于你是没权限还是越了 Corpus 界。

第三行算 `reveal`，它是 `scope.Allows("content:read")` 的结果。这个值一路传到 `accept` 末尾，决定返回体里带不带内部 id。

### 第二步：prepare 回调把授权放在解码之前

`Service.Withdraw` 有一个值得停留的签名细节：`prepare ...func() (Withdrawal, error)`。这个「先鉴权、再让调用方回填命令」的形状在服务层不是孤例（`Records` 与 `Activities.Latest` 也用同一个惯用法），但撤稿是唯一一个把它用在**解码 HTTP body** 上的。

```go
func (s Service) Withdraw(ctx context.Context, scope corpus.Scope, w Withdrawal, prepare ...func() (Withdrawal, error)) (Receipt, error) {
    if err := scope.Require(corpus.ActionContentWithdraw); err != nil {
        return Receipt{}, err
    }
    for _, load := range prepare {
        var err error
        w, err = load()
        if err != nil {
            return Receipt{}, err
        }
    }
    return s.withdraw(ctx, scope, w, scope.Allows("content:read"))
}
```

HTTP 层用它做了一件很漂亮的事：**响应体解码被塞进了回调里**。

```go
receipt, err := a.Content.Withdraw(r.Context(), scope, content.Withdrawal{}, func() (content.Withdrawal, error) {
    raw, ok := decodeRequest(w, r, a.schemas["WithdrawalCommand"])
    ...
    if connectors.IsConnectorKey(wire.IdempotencyKey) {
        writeError(w, publicerr.ReservedIdempotencyKey, nil)
        return content.Withdrawal{}, errResponseWritten
    }
    return withdrawalFromTransport(wire), nil
})
```

于是没有 `content:write` 的调用方，**连 body 都不会被读**（`w` 是零值，`prepare` 不跑）。这是「授权在解码之前」这条纪律的具体形态：如果先解码再鉴权，一个没有权限的客户端仍然可以通过畸形 body 换到「你的 schema 解析报错」这类信息。

回调里还有一处防线：`connectors.IsConnectorKey(wire.IdempotencyKey)`。`KeyPrefix` 是 `"connector:"`，命中就返回 `publicerr.ReservedIdempotencyKey`。理由是连接器的幂等键是保留命名空间——否则外部可以抢先占住一个 key，让连接器那边真正的提交被当成重放。提交路径在 `ingestCommand` 里有同样的检查。

### 第三步：四段校验，顺序决定错误码

`accept` 的校验不是一次写完的，而是按「越便宜越靠前、越致命越靠前」排成四段，每段失败返回的错误码不同。这个顺序本身就是语义。

**第一段，scope 与 ACL。**

```go
if !scope.Contains(c.Source.CorpusID) {
    return Receipt{}, corpus.ErrNotFound
}
acl, ok := visibility.Normalize(c.ACL)
if !ok || c.ACL != nil && len(acl) == 0 {
    return Receipt{}, ErrInvalid
}
```

`scope.Contains` 失败是 `NotFound`（不是 `Forbidden`）；ACL 归一化失败是 `ErrInvalid`，但注意那个复合条件：`c.ACL != nil && len(acl) == 0` 表示「调用方显式传了一个非 nil 但归一化之后变空的 ACL」，这算非法；`c.ACL == nil`（没传）则合法，归一化结果是空列表也无所谓。这条区分很细，但它拦的是一个真问题：只有显式声明的空 ACL 才可疑。

**第二段，引擎专属字段。**

```go
if _, forged := c.Provenance["normalization"]; forged {
    return Receipt{}, ErrInvalid
}
c.SourceMediaType = "text/plain"
if c.Content.Kind == "blob" {
    c.SourceMediaType = c.Content.MediaType
}
```

`provenance["normalization"]` 是归一化器写的东西，只有发布会写它；客户端带上就是伪造，直接 `ErrInvalid`。`SourceMediaType` 是引擎自己的路由元数据，在这里按 `Content.Kind` 定初值——注意它是 `json:"-"`，所以不进 `canonical`、不参与重放判定。这一点在下游很关键：同一个 key 重放时，只要 `SourceMediaType` 变了，`requestDigest` 不会变，重放仍然命中。

**第三段，四条 Content.Kind 分支。** 这一段与相邻的 Manifest 页面有重叠，这里只讲它对 Receipt 的影响：`text` 分支禁止 companion、禁止 `source_blob_ids` 非空（`ErrUnsupported`）；`blob` 且命中路由时只校验不读取，Version 身份来自提交时那一份字节；`blob` 未命中路由时把字节读进来降维成 `text`；`manifest` 走 `validateManifest`。四条路的共同后果是：**进 `Submissions.Accept` 之前，`c.Content` 已经被改写成「引擎自己能认的形态」**，所以 Receipt 里回显的 `Source` 是原始三元组，但真正落库的 `command` 是改写之后的版本。

**第四段，字段完备性与位置规范化。**

```go
if c.Key == "" || c.Source.CorpusID == "" || c.Source.Namespace == "" || c.Source.RecordKey == "" {
    return Receipt{}, ErrInvalid
}
if c.Content.Kind == "text" && (c.Content.Text == "" || !ValidText(c.Content.Text)) {
    return Receipt{}, ErrInvalid
}
if err := s.validateExtensions(ctx, c.Extensions); err != nil {
    return Receipt{}, err
}
if c.Position != "" {
    n, ok := new(big.Int).SetString(c.Position, 10)
    if !ok || n.Sign() < 0 || len(c.Position) > 1000 {
        return Receipt{}, ErrInvalid
    }
    c.Position = n.String()
}
```

`Position` 那一段是**归一化而不是校验**：`SetString` 之后又 `n.String()` 写回，所以 `"007"` 与 `"7"` 会收敛成同一个字符串。这一步发生在 `canonical` 序列化之前，因此也影响重放判定——同一个 key 用 `"007"` 和 `"7"` 提交两次，第二次会命中重放（`requestDigest` 相同）而不是冲突。这是个容易被忽略的细节：**幂等的字节级比较，比较的是归一化之后的字节**。

`len(c.Position) > 1000` 那一条是反 DoS：`big.Int` 能表示的位数只受内存限制，一个几 MB 的数字串会让每次比较都变成大数运算。

四段校验全过之后才是 `s.Submissions.Accept`。注意前面所有失败路径都**没有写过任何行**——Receipt、预约、outbox 一个都没动。这是「校验不落库」的纪律：一次 `422` 不会在 `ingestion_receipts` 里留下垃圾。反过来说，一旦 `Submissions.Accept` 返回成功，Receipt 就已经提交了，之后的 `Received` 回调无论怎么慢都不会影响结论。

### 第四步：acceptAttempt 先派生四个 id，再走一次查重

`acceptAttempt` 的第一段是纯计算，没有 IO：

```go
canonical, err := json.Marshal(c)
requestDigest := sha256.Sum256(canonical)
recordID := content.StableID("record", scope.Organization, c.Source.CorpusID, c.Source.Namespace, c.Source.RecordKey)
receiptID := content.StableID("receipt", scope.Organization, "ingestion", c.Key)
digest := content.Digest(c)
slot := "digest:" + digest
if c.Revision != "" {
    slot = "revision:" + c.Revision
}
```

四个 id 里有两个会直接变成主键：`recordID` 与 `receiptID`。它们都没有任何随机成分——同一组输入在任何进程、任何重启之后都算出同一个值。这是「幂等」在存储层能成立的前提：不是靠 `INSERT ... ON CONFLICT` 去重，而是**两次调用本来就指向同一行**。

第二段是连接管理：

```go
db := database(ctx, s.Pool)
if db == s.Pool {
    conn, err := s.Pool.Acquire(ctx)
    if err != nil {
        return content.Receipt{}, err
    }
    defer conn.Release()
```

`database(ctx, s.Pool)` 在已有一个事务的上下文里返回那个事务，否则返回池。所以这段的意思是：**只有不在事务里的时候才自己钉一条连接**。钉连接的理由写在注释里——「so every accept path uses at most one connection」。后面的查重、可选的事务、以及重放时的水化全用这一条连接。这在只有 1 条连接的池上尤其重要：不钉连接就会出现「外层拿了连接，内层又去池里要一条」的自死锁。

第三段是查重。`buildAcceptLookupQuery` 一条 SQL 同时回答五个问题：

```sql
SELECT rc.id, rc.canonical_request, rc.request_digest,
  coalesce(rc.state,''), coalesce(rc.outcome,''), coalesce(rc.record_id,''), coalesce(rc.version_id,''),
  ... , coalesce(r.withdrawn,false) OR (r.id IS NOT NULL AND EXISTS(...tombstones...)),
  coalesce(r.current_version_id=v.id,false), ...
  EXISTS(SELECT 1 FROM records rec WHERE rec.organization=$1 AND rec.id=$4),
  EXISTS(SELECT 1 FROM corpora cp WHERE cp.organization=$1 AND cp.id=$5)
FROM (VALUES(1)) seed(n)
LEFT JOIN ingestion_receipts rc ON rc.organization=$1 AND rc.route_family=$2 AND rc.request_key=$3
LEFT JOIN records r ON (r.organization,r.id)=(rc.organization,rc.record_id)
LEFT JOIN record_versions v ON rc.version_id IS NOT NULL AND (v.organization,v.id)=(rc.organization,rc.version_id)
```

`FROM (VALUES(1)) seed(n)` 是关键：它保证**永远有一行返回**。如果直接 `FROM ingestion_receipts`，查不到时是零行，调用方就得区分「没查到」和「查出错」两种 err；而有了这个哑种子行，`replayID` 是 `*string`，nil 就表示没查到，一个 `scanReplayReceiptRow` 就能同时拿到「有没有重放」和「Corpus/Record 存不存在」三件事。这是一次网络往返换三个判断的典型写法。

第四段是三条分支：

```go
if row.replayID != nil {
    if !requestMatchesDigest(row.previous, row.previousDigest, canonical, requestDigest) {
        return content.Receipt{}, content.ErrConflict
    }
    if !row.visible {
        return content.Receipt{}, corpus.ErrNotFound
    }
    return (ReceiptStore{Pool: s.Pool}).hydrateReceipt(ctx, conn, scope.Organization, row)
}
if !row.corpusExists {
    return content.Receipt{}, corpus.ErrNotFound
}
if !row.recordExists {
    tx, err := conn.Begin(ctx)
    ...
    created, err := acceptFirstRevision(ctx, tx, ...)
    if created { commit; return pendingReceipt(receiptID, recordID, c.Source, true), nil }
    rollbackTx(ctx, tx)   // 并发写者先建了 Record 或 Receipt，放弃投机观察，收敛到通用路径
}
return s.acceptGeneral(ctx, conn, scope, c, canonical, requestDigest, recordID, receiptID, slot, digest, row.recordExists)
```

三条分支的顺序有讲究。**重放先判**：哪怕 Corpus 后来没了，重放仍然先比对 digest（`requestMatchesDigest` 在前），只有 digest 对得上才继续判可见性。这样「同一个 key 换内容」在任何情况下都是冲突，不会因为 Corpus 状态变化而变成 NotFound。

**`row.visible` 是第二次授权**。`buildAcceptLookupQuery` 在 `visibility.Principals(ctx)` 生效时会拼上一段 `recordVisibilitySQL`。所以一个 key 重放时，如果当前 principal 看不到这条 Record，返回的是 `NotFound` 而不是「我不能告诉你」。这与 `reveal` 是两个正交的机制：`reveal` 管「写成功之后给不给你内部 id」，`visible` 管「重放时你能不能看到这条既有结论」。

**`!row.recordExists` 那条快路径值得单独说**。它走 `acceptFirstRevision`，一个 CTE 把「Record 插入 + Revision 插入 + Receipt 插入 + outbox 插入 + 两条事件追加」全部串起来，一次往返。返回的 `created` 是 `EXISTS(SELECT 1 FROM receipt)` —— 也就是**由数据库回答「这次是不是我建的」**，不靠先查后写。如果 `created` 为假，说明并发写者在这两步之间抢先建好了 Record 或 Receipt，此时 `rollbackTx` 丢掉这次投机写，然后**用同一条连接**落到 `acceptGeneral` 重新走一遍带栅栏的路径。

### 第五步：acceptGeneral 的栅栏顺序与幂等闸

`acceptGeneral` 是本页并发最密的地方。它先把所有栅栏一次性拿齐，再读，再写。

```go
guard := &pgx.Batch{}
guard.Queue(`WITH mode AS MATERIALIZED (SELECT pg_advisory_xact_lock_shared($2))
 SELECT pg_advisory_xact_lock_shared($1) FROM mode`, projectionRoutingLock, journalModeLock)
queueJournalClaim(guard, scope.Organization, "ingestion", c.Key)
queueJournalClaim(guard, scope.Organization, "record", recordID)
guard.Queue(`INSERT INTO organization_journals(organization) SELECT $1 WHERE NOT `+parallelJournalSQL+` ON CONFLICT DO NOTHING`, scope.Organization)
guard.Queue(`SELECT last_sequence FROM organization_journals WHERE organization=$1 AND NOT `+parallelJournalSQL+` FOR UPDATE`, scope.Organization)
lookupIndex := guard.Len()
query, args := buildAcceptLookupQuery(...)
guard.Queue(query, args...)
```

三类栅栏、七条语句，层次固定：

1. **两把共享 advisory 锁**（`projectionRoutingLock` 与 `journalModeLock`），用 `WITH mode AS MATERIALIZED` 把「先拿第二把再拿第一把」压进一个语句——七条栅栏语句都在同一个 `pgx.Batch` 里，一次往返发出。为什么是 `shared` 而不是 `exclusive`：这两个锁保护的是「模式读一致性」——提交路径要确认当前的投影路由与 journal 模式没有正在被切换，它不改它们；真正需要独占的是切流与发布侧那几处 `pg_advisory_xact_lock`。
2. **两处行级 claim**（`journal_request_claims` 上的 `(family='ingestion', key)` 与 `(family='record', recordID)`，各占 insert + select 两条语句）。`queueJournalClaim` 的实现是「先 `INSERT ... ON CONFLICT DO NOTHING`，再 `SELECT ... FOR UPDATE`」。注释解释了为什么不是直接 `INSERT` 抢占：「Using ON CONFLICT DO NOTHING followed by SELECT FOR UPDATE serializes concurrent writers without rewriting heap tuples (avoiding dead-tuple bloat)」。幂等键重放极频繁，每次 `INSERT` 成功都会产生一个新元组版本，用这个写法把它变成纯读。
3. **journal 行锁**（legacy 模式下 `organization_journals` 的 insert + `FOR UPDATE` 两条）。`parallelJournalSQL` 为真时这两条语句是空操作——并行 journal 用 `pg_current_xact_id()` 定位，不需要这个全局自增。
4. **查重读**。它放在栅栏之后，所以读到的是锁之后的新快照。注释专门强调这一点：「Separate statements preserve fresh READ COMMITTED snapshots after lock acquisition」。这也是为什么这一段用 `pgx.Batch` 分语句发而不是拼成一条大 SQL：拼成一条的话，锁与读共享同一个快照，读到的可能还是加锁前的状态。

栅栏之后是那条**幂等闸**：

```sql
UPDATE records SET acceptance_order=acceptance_order+1
WHERE organization=$1 AND id=$2
AND NOT EXISTS(SELECT 1 FROM ingestion_receipts WHERE organization=$1 AND route_family='ingestion' AND request_key=$3)
RETURNING acceptance_order,desired_position,withdrawn,record_acl
```

`NOT EXISTS` 子句是闸门：同一个 key 重放时，Receipt 已经存在，这条 `UPDATE` 影响 0 行。0 行在 `pgx` 里表现为 `Scan` 返回 `pgx.ErrNoRows`，被 `updateErr` 接住。注意它**不是**被折成 `409`：后续代码是 `if updateErr != nil { return content.Receipt{}, updateErr }`，原样返回。所以这条闸的作用不是「优雅地返回幂等结果」，而是「绝不在同一条 key 上写出第二行」——真撞上这个窗口的请求会拿到一个内部错误，而不是一条 Receipt。

不过实际路径上重放**很难走到这里**——前面的 `if row.replayID != nil` 已经返回了。真正让这条闸生效的是并发场景：两个同 key 请求同时越过查重读。两个模式各有自己的串行化点：并行 journal 模式下 `queueJournalClaim` 的 claim 把同 key 的写者排成一队；legacy 模式下 claim 的两条 SQL 都被 `parallelJournalSQL` 短路成空操作，串行化由 `organization_journals ... FOR UPDATE` 那一条承担。所以 `NOT EXISTS` 不是唯一的闸，而是**最后一道冗余校验**——它在两种模式下都存在，且与「谁先拿到栅栏」无关。这个设计里有一个诚实的粗糙处：同一个 race 在两种 journal 模式下由不同的锁兜住，失败时返回的错误码也不同（一条内部错误 vs 一个 `409`），运维在日志里看到这两种表现时不要以为是两个 bug。

`RETURNING` 的四个值解释了下一步的所有判断：`acceptance_order`（新序号，用于 `@order` 后缀）、`desired_position`（当前 desired 的来源顺序）、`withdrawn`（围栏标志）、`record_acl`（存量 ACL）。

然后是三处拒绝：

```go
if withdrawn || len(c.ACL) > 0 && !slices.Equal(c.ACL, acl) {
    return content.Receipt{}, content.ErrConflict
}
```

`withdrawn` 就是 Withdraw 围栏在提交路径上的落点。一条被撤稿的 Record，**任何后续普通提交都是终态冲突**，不管内容是什么、不管 position 多新。第二项 `len(c.ACL) > 0 && !slices.Equal(c.ACL, acl)` 的意思是「提交带了 ACL 且与存量不同」——也是冲突，不是新版本。注意这个条件只在 `len(c.ACL) > 0` 时生效，所以**不传 ACL 的提交不受存量 ACL 影响**：这是刻意的，否则一个不知道 ACL 的客户端就永远改不了内容。

### 第六步：requestDigest 与 canonical 的重放判定

`requestMatchesDigest` 只有五行，但它是整个幂等语义的判决器：

```go
func requestMatchesDigest(previous, digest, canonical []byte, sum [32]byte) bool {
    if len(digest) > 0 {
        return bytes.Equal(digest, sum[:])
    }
    return bytes.Equal(previous, canonical)
}
```

两条路：`request_digest` 列非空时比哈希（32 字节），为空时比 `canonical_request` 原文。后一条是给**没做过 compact 迁移的历史行**用的——那些行的 `request_digest` 是 NULL，只剩完整请求体。所以这是一个**向前兼容**的判定器：新行走哈希（省空间），旧行走字节比较（能读）。

`canonical` 的构成决定了「什么算同一条命令」。它是 `json.Marshal(c)`，而 `Command` 上有两个 `json:"-"` 字段：`ConnectorInstanceID` 与 `SourceMediaType`。这两个字段的差异**不产生冲突**。`ConnectorInstanceID` 的理由是：`accept` 第一行就把它清空了，所以它本来就恒为空。`SourceMediaType` 的理由更微妙——它在 `accept` 里被赋了初值，但因为它 `json:"-"`，所以赋值发生在 `json.Marshal` 之前也不影响 `canonical`。这条设计的意图写在 v1 页面讨论过的地方：「把引擎元数据放进 canonical，会让一次同一命令、不同路由的重放被判成冲突」。

`importRequestStorage` 是配套的另一半：

```go
func importRequestStorage(canonical []byte, retainDetail bool) (copy, receipt, execution []byte) {
    if retainDetail {
        return canonical, canonical, canonical
    }
    var fields map[string]json.RawMessage
    _ = json.Unmarshal(canonical, &fields)
    delete(fields, "idempotency_key")
    delete(fields, "source_revision")
    delete(fields, "source_position")
    execution, _ = json.Marshal(fields)
    return []byte{}, []byte("{}"), execution
}
```

三个返回值分别是「审计副本」「Receipt 上的 command 列」「`accepted_revisions.command` 列」。默认路径下前两个是空/`{}`，第三个是**删掉三个传输层字段之后的执行输入**。为什么删这三个：`idempotency_key` 只对 Receipt 有意义（它是 Receipt 的名字，不需要在 Work 里再存一遍），`source_revision` 与 `source_position` 是「这次提交的传输参数」，而真正驱动发布的 `slot` 与 `acceptance_order` 已经各自单独落库了。留着它们只会让 Work 的 JSON 变大，且带来「Work 里的 key 和 Receipt 上的 key 不一致」的困惑。

注意 `retainDetail` 是**整体短路**而不是逐字段开关：为真时三个返回值都是完整的 `canonical`，为假时三者全部处理（前两个置空、第三个删字段）。`compact_receipts_test.go` 对两边都做了断言——`if !detail && len(execution["idempotency_key"]) > 0` 这条失败信息是「`execution input retained audit request key`」，反过来 `requestCopy != detail` 则验证打开开关时 `canonical_request` 与 `command` 都留有原文。

还有一个容易漏掉的细节：`digest` 与 `requestDigest` 是**两个不同的哈希**。`content.Digest(c)` 是对 `ManifestFor(c)` 与 `Extensions` 求的（内容是身份），`requestDigest` 是对整条 `canonical` 求的（命令是身份）。它们在 `ingestion_receipts` 里各占一列（`digest` 与 `request_digest`），语义完全不同：`digest` 会被 `preparePublication` 的 guard 读出来做「预约时记下的 digest vs 本次要发布的 digest」比较，`request_digest` 只服务重放判定。

### 第七步：withdrawAttempt 一个事务里五件事

`withdrawAttempt` 是 Withdraw 的全部。它一进来就开事务，然后按固定顺序拿锁：

```go
if err = lockProjectionRouting(ctx, tx); err != nil { return ... }
if err = lockJournalRequest(ctx, tx, scope.Organization, "withdrawal", w.Key); err != nil { return ... }
recordID := content.StableID("record", scope.Organization, w.Source.CorpusID, w.Source.Namespace, w.Source.RecordKey)
if err = lockJournalRecord(ctx, tx, scope.Organization, recordID); err != nil { return ... }
requestDigest := sha256.Sum256(canonical)
if err = lockJournal(ctx, tx, scope.Organization); err != nil { return ... }
```

四步里前两步是**先锁 key 再派生 recordID**——因为 `recordID` 的派生不需要数据库，它可以在锁住 key 之后再算。这个顺序与 `acceptGeneral` 不同：那里 key claim 与 record claim 在同一个 batch 里并发发出（因为 recordID 也是纯计算，可以提前算），而这里为了复用 `lockJournalRequest` / `lockJournalRecord` 两个辅助函数，拆成了顺序调用。两者都能保证「先 key 后 record」这个层次，只是往返次数不同。

`lockJournalRecord` 的实现值得看一眼，因为它做了两件事：

```go
batch := &pgx.Batch{}
queueJournalClaim(batch, org, "record", record)
batch.Queue(`SELECT id FROM records WHERE organization=$1 AND id=$2 AND `+parallelJournalSQL+` FOR UPDATE`, org, record)
return tx.SendBatch(ctx, batch).Close()
```

第一句是 claim（并行模式下有效），第二句是 `record` 行的 `FOR UPDATE` 排他锁——但它在 `parallelJournalSQL` 为假时是空操作。`parallelJournalSQL` 是模式谓词（`COALESCE((SELECT parallel FROM change_journal_publication WHERE singleton),false)`），为真表示「并行 journal 模式开启」。所以第二句只在并行模式下多锁一次 record 行，legacy 模式下的串行化点由 `lockJournal` 里那句 `organization_journals ... FOR UPDATE` 承担。这是两套模式各自的串行化点，不是漏了一层。紧接着那句 `SELECT withdrawn FROM records ... FOR UPDATE` 是**无条件的行锁**，所以无论哪种模式，读 `withdrawn` 之前都已经拿到了这一行的排他锁。

拿到锁之后是查重放。这里有一处与提交路径不同的地方：

```go
query, args := buildAcceptLookupQuery(ctx, scope.Organization, "withdrawal", w.Key, recordID, w.Source.CorpusID)
```

route family 传的是 `"withdrawal"`。同一个 `buildAcceptLookupQuery` 被两条路径共用，唯一区别是这个参数——所以重放判定、可见性、Corpus/Record 存在性三件事的代码是完全同一份。

重放命中时：digest 不匹配 → `ErrConflict`；不可见 → `NotFound`；否则水化并提交。**注意这里在重放路径上也 `tx.Commit`**——因为前面已经拿了锁，提交是为了释放它们。空事务提交比回滚便宜，且不会在日志里留下 aborted 记录。

然后是五件事，全在同一个事务里：

```go
// 1. 只为不存在身份的撤稿造行
tx.Exec(ctx, `INSERT INTO records(organization,id,corpus_id,namespace,record_key) VALUES($1,$2,$3,$4,$5) ON CONFLICT DO NOTHING`, ...)
// 2. 读旧的 withdrawn，为「事件只发一次」做准备
tx.QueryRow(ctx, "SELECT withdrawn FROM records WHERE organization=$1 AND id=$2 FOR UPDATE", ...).Scan(&priorWithdrawn)
// 3. 翻标记 + 推进序号
tx.QueryRow(ctx, "UPDATE records SET acceptance_order=acceptance_order+1,withdrawn=true,withdrawn_at=CASE WHEN withdrawn THEN withdrawn_at ELSE clock_timestamp() END WHERE organization=$1 AND id=$2 RETURNING acceptance_order", ...).Scan(&order)
// 4. 写墓碑
tx.Exec(ctx, "INSERT INTO tombstones(organization,record_id) VALUES($1,$2) ON CONFLICT DO NOTHING", ...)
// 5. 写 resolved Receipt
tx.Exec(ctx, `INSERT INTO ingestion_receipts(..., route_family, ..., state, outcome, processing, error_code, request_digest) VALUES(..., 'withdrawal', ..., 'resolved', 'withdrawal_applied', 'idle', '', $11)`, ...)
```

第 3 步那个 `CASE WHEN withdrawn THEN withdrawn_at ELSE clock_timestamp() END` 很有意思：`CASE` 的两个分支读的都是**这一行被 UPDATE 之前的值**，所以如果这条 Record 已经被撤过，`withdrawn_at` 保持原值；如果是第一次，就取当前时间。这保证 `withdrawn_at` 记的是「第一次撤稿的时刻」，重复撤稿不会把它刷成新的。这也是为什么它不写成 `coalesce(withdrawn_at, now())`——`coalesce` 在 `UPDATE` 的 `SET` 表达式里读到的是旧值，两种写法等价，但 `CASE` 更直白地表达了「无条件重写成本行旧值」这个意图。

第 5 步的 `slot` 是 `"withdrawal:"+w.Key`，`digest` 是 `content.Hash(canonical)`（注意是 `Hash` 返回的 hex 字符串，不是 `Digest(c)`）。用一个不可能与 `digest:` / `revision:` 撞的前缀，是为了让「撤稿 Receipt 的 slot」与「提交 Receipt 的 slot」在同一个列里也不会互相误读。虽然 `accepted_revisions` 才是真正按 slot 索引的表，`ingestion_receipts.slot` 只是留痕。

### 第八步：write-once 的 record.withdrawn 事件

五件事之后是唯一一个条件写：

```go
if !priorWithdrawn {
    if err = appendEvent(ctx, tx, eventInput{
        Organization: scope.Organization, CorpusID: w.Source.CorpusID,
        Kind: "record.withdrawn", Resource: "record", ResourceID: recordID,
        MutationID: content.StableID("withdrawal", recordID),
    }); err != nil {
        return content.Receipt{}, err
    }
}
```

`MutationID` 是 `StableID("withdrawal", recordID)`——只含 recordID，**不含 key**。配合 `eventID` 的派生方式（`StableID("event", org, kind, resource, identity)`），同一个 Record 的 `record.withdrawn` 事件在任何次撤稿里都算出同一个 `event_id`。而 `change_events.event_id` 在 DDL 里是 `NOT NULL UNIQUE`——所以「只发一次」有两层保护：`if !priorWithdrawn` 的条件（同一事务内已串行化），以及这条唯一约束（即使条件被绕过，第二次插入会撞约束而不是写进第二条）。前一层省掉一次无谓的写，后一层保证绝不重复；两层都用同一个 `MutationID` 的稳定性做支点。

测试里那条断言很硬：「`SELECT count(*) FROM change_events ... event_type='record.withdrawn'` 必须等于 1」，而在此之前用了**两个不同的 key** 撤了两次稿。所以「重复撤稿」并不幂等地返回同一个 Receipt（第二次是新 key，新 Receipt），但**事件只发一条**。这个区分很重要：Receipt 的幂等粒度是「一个 key」，事件的事实粒度是「一条身份的一次状态翻转」。

### 第九步：围栏对下游的三处影响

Withdraw 本身不派发任何工作，它的影响全部体现为「下游读到了 `withdrawn` 之后行为不同」。三处最典型：

**其一，晚到的发布会变成 conflict。** `preparePublication` 的 guard 读四个值，其中 `withdrawn` 来自 `coalesce((SELECT r.withdrawn FROM records r WHERE r.organization=$1 AND r.id=$3),false)`。然后：

```go
if *reserved != w.Digest || withdrawn {
    outcome = "conflict"
    versionID = ""
    code = "source_revision_conflict"
    processing = "blocked"
}
```

所以一个已经被接受、正在排队的提交，在 Record 被撤稿之后到达发布阶段，它的 Receipt 会被改写成 `resolved / conflict`，`version_id` 置空，`processing='blocked'`，且**不追加 `record.materialized` 事件**。测试里那条 `published.Outcome != "conflict"` 与 `store.Version(...)` 必须报错，验证的正是这一条：被围栏的身份**一个 Version 都不会产出**。

**其二，历史 Version 仍然读得到，但 `is_current` 全为假。** `hydrateReceipt` 里 `a.Current = a.Current && !row.withdrawn && !row.quarantined` 是读取侧的二次否决。注意这是 Receipt 的水化路径；Version 的读路径用的是另一套谓词（`recordGoneSQL` / `eligibleVersionSQL`），相邻页面讲过。两处的共同点是：撤稿**不删行**，只改变谓词的结果。

**其三，同一条身份的普通提交变成终态冲突。** `acceptGeneral` 里那个 `withdrawn ||` 判断。测试的写法是：

```go
if _, err = service.Accept(ctx, scope, content.Command{Key: "after-withdrawal", Source: source, Content: ...}); !errors.Is(err, content.ErrConflict) {
    t.Fatalf("withdrawn identity accepted a new submission: %v", err)
}
```

注意这个错误**发生在写入之前**，所以不会产生第二条 Receipt——客户端拿到 `409` 之后，用同一个 key 重试仍然会拿到 `409`（因为重放路径的 digest 比对会先命中同一条命令，返回同一个冲突？不，重放路径比对的是 `requestMatchesDigest`，第一次提交根本没写 Receipt，所以重试仍然走完整路径、仍然 `409`）。**«被围栏的身份没有幂等 Receipt»** 这一点很值得记住：`409` 不是一条 Receipt，所以它不可重放，也永远不会变成成功。

### 第十步：reveal 把返回体当作权限面

`reveal` 在两个地方生效，写法一模一样：

```go
if !reveal {
    result.RecordID = ""
    result.VersionID = ""
    result.Availability = nil
}
```

提交路径与撤稿路径各一处。它的语义是：**「能写」不等于「能读」**。一个只有 `content:write` 的 key 提交成功之后，拿到的是一个 `receipt_id`、一个 `state`、`processing` 与空的 `diagnostics`，`record_id` 与 `version_id` 都是空字符串，`availability` 是 nil。它不能拿这个 id 去读记录（读路径还要 `content:read`），也不能靠返回体推断「系统里现在有几条 Record」。

`json` 标签的选择配合了这个语义：`RecordID` 与 `VersionID` 都是 `omitempty`，所以清空之后**字段直接消失**，而不是出现一个空字符串。`Availability` 是 `*Availability` 加 `omitempty`，nil 时也不出现。契约里 `Receipt` 的 `required` 列表是 `[receipt_id, state, diagnostics, source, processing]`——`record_id`、`version_id`、`availability`、`outcome` 都不在其中。所以「最小披露」不是靠视图伪造，而是靠契约本身允许这些字段缺席。

有一处不对称值得注意：**撤稿路径也受 `reveal` 管**，但撤稿的 Receipt 已经是 `resolved` 且有 `outcome`，因为 `outcome` 不在清空列表里。所以只有写权限的调用方撤稿之后能确认「撤稿生效了」，但拿不到 Record id。这个选择是对的：`outcome` 描述的是「你的命令被怎么处理了」，`record_id` 描述的是「系统里有什么东西」。

<figure class="wiki-viz" data-viz="quivr-receipt-outcome-matrix" data-kind="matrix-grid" data-title="四种 outcome 的对照格：created / duplicate / withdrawal_applied / conflict 各自对应什么输入与什么写入"></figure>

## 一次操作里数据怎么变

拿一条完整的「提交 → 重放 → 撤稿 → 再提交 → 重复撤稿」走完。起点是空的：Corpus `news` 存在，`records` 里没有 `wire/2026-0312-a`。

| 步 | 动作 | `ingestion_receipts` | `accepted_revisions` | `records` | `tombstones` | 返回 |
|---|---|---|---|---|---|---|
| 0 | 起点 | 空 | 空 | 无此 id | 空 | — |
| 1 | `Accept(Key=k1, 正文A)` | — | — | — | — | — |
| 2 | `canonical` + `requestDigest` 算出；`recordID` / `receiptID` 派生 | — | — | — | — | — |
| 3 | 查重：`replayID=nil`、`corpusExists=true`、`recordExists=false` | — | — | — | — | — |
| 4 | `acceptFirstRevision`：CTE 一次写 Record + Revision + Receipt + outbox + 两条事件 | +1 `pending` | +1 行 | +1 行 | — | `202`，`NewRevision=true` |
| 5 | `Received` 回调（因为 `NewRevision`） | 1 行 | 1 行 | 1 行 | — | — |
| 6 | 用**同一条命令**再发一次（`k1`） | 不变 | 不变 | 不变 | — | — |
| 7 | 查重命中 `replayID`，`requestMatchesDigest` 为真 | 1 行 | 1 行 | 1 行 | — | 水化后的同一 Receipt |
| 8 | 把 `Position` 改成 `"2"`，仍用 `k1` | 1 行 | 1 行 | 1 行 | — | **`409`**，不写任何行 |
| 9 | `Withdraw(Key=w1, 同一 Source)` | — | — | — | — | — |
| 10 | 拿锁 → 查重 `replayID=nil` → `corpusExists=true` | — | — | — | — | — |
| 11 | 五件事：无 row 插入（已存在）/ 读 `priorWithdrawn=false` / 翻 `withdrawn` / 写墓碑 / 写 resolved Receipt | +1 `resolved` | 1 行 | `withdrawn=true`、`order=2`、`withdrawn_at=now` | +1 行 | `202`，`withdrawal_applied` |
| 12 | `if !priorWithdrawn` → 追加 `record.withdrawn` 事件 | 2 行 | 1 行 | 同上 | 1 行 | — |
| 13 | 晚到的 worker `preparePublication`：guard 读到 `withdrawn=true` | 2 行 | 1 行 | 同上 | 1 行 | — |
| 14 | outcome 改 `conflict`，`version_id` 置空，`processing='blocked'` | 提交 Receipt 变 `resolved/conflict` | 1 行 | 同上 | 1 行 | — |
| 15 | `Accept(Key=k2, 同一 Source, 正文B)` | 2 行 | 1 行 | 同上 | 1 行 | **`409`**，`withdrawn` 判断拦下 |
| 16 | `Withdraw(Key=w2, 同一 Source)` | — | — | — | — | — |
| 17 | 查重 `replayID=nil`（不同 key）→ 读 `priorWithdrawn=true` | — | — | — | — | — |
| 18 | 翻标记（`withdrawn_at` 保持原值）、写墓碑 `DO NOTHING`、写第二条 resolved Receipt | +1 `resolved` | 1 行 | `order=3` | 仍 1 行 | `202`，`withdrawal_applied` |
| 19 | `if !priorWithdrawn` 为假 → **不发事件** | 3 行 | 1 行 | 同上 | 1 行 | — |

四点值得留意。

**第一，第 8 步与第 15 步是两个不同的 `409`，但错误码相同。** 第 8 步是「同一个 key、不同命令」，来自 `requestMatchesDigest` 的字节比较；第 15 步是「不同 key、同一条被围栏的身份」，来自 `acceptGeneral` 里的 `withdrawn ||`。两者都映射成 `publicerr.IdempotencyConflict`（409，`retryable=false`），但语义相反：前者意思是「你搞混了 key」，后者意思是「这条身份不接受写入了」。客户端如果只看状态码，会把它们混成一件事；区分它们只能靠上下文（是不是同一个 key）。

**第二，第 11 步的 `withdrawn_at` 与第 18 步的不一样。** 第 11 步是第一次撤稿，`CASE` 走 `ELSE clock_timestamp()`；第 18 步是第二次，`CASE` 走 `THEN withdrawn_at`，保持原值。所以一条被撤了五次的 Record，`withdrawn_at` 仍然是最早那次的时间。

**第三，第 14 步把提交 Receipt 改写成 `conflict`，但那个 Receipt 的 `version_id` 是空的。** 这意味着「这条 Receipt 永远不会有 Version」。同时 `processing='blocked'` 与 `error_code='source_revision_conflict'` 会被 `hydrateReceipt` 折成一条 `Diagnostic`：

```go
if code != "" {
    r.Diagnostics = append(r.Diagnostics, content.Diagnostic{Code: code, Message: "Processing requires attention or retry", Retryable: r.Processing.State == "retrying"})
}
```

`Retryable` 是 `state == "retrying"`，而这里 `state` 是 `blocked`，所以 `Retryable=false`。客户端应该把它当成终态读，不该重试。

**第四，第 19 步之后 `change_events` 里只有一条 `record.withdrawn`，但 `ingestion_receipts` 里有两条 `withdrawal_applied`。** 这不是矛盾，是两个不同粒度的事实在同一个系统里各管一段：Receipt 回答「这个 key 处理得怎么样」，事件回答「这条身份什么时候被围栏的」。一条身份被围栏五次，事实只有一个。

<figure class="wiki-viz" data-viz="quivr-withdraw-diff" data-kind="state-diff" data-title="Withdraw 前后：withdrawn 单向翻真、序号推进、墓碑新增，而 current_version_id 与 record_versions 一个字节没动"></figure>

### 为什么先锁再读，而不是先读再锁

这两个顺序在低并发下结果一样，在并发下完全不同。假如先读后锁：一次提交读到 `withdrawn=false`，然后去拿锁；与此同时撤稿拿到了锁、把 `withdrawn` 改成真、提交了；提交路径拿到锁之后**不会重读** `withdrawn`，于是它写入了本该被围栏的 revision。

quivr 的做法是「锁全部拿齐，再读一切」。`acceptGeneral` 的 guard batch 在 `lookupIndex` 之前发了七条语句，全是栅栏（一把 advisory、两组 claim 各自的 insert+select、journal 行的 insert 与 `FOR UPDATE`），**之后**才是查重读；`withdrawAttempt` 的四层锁之后才是 `buildAcceptLookupQuery`。代价是每次提交都要多一次往返（锁与读不能合并成一条 SQL，否则快照就旧了），换来的是「锁之后读到的一定是最新已提交状态」这个不变量。

这也是为什么 `readJournal` 里有一句 `tx.SendBatch(ctx, batch)` 然后逐条 `Exec` 再 `QueryRow`：**分语句发**，每条都是新的 membership snapshot。把它们拼成一条 CTE 会丢掉这个性质。

### 为什么没有「撤销撤稿」

`withdrawAttempt` 里没有任何一条写路径能把 `withdrawn` 改回 `false`。`tombstones` 也只增不减（除了 purge 按宽限期回收，那是另一条路径，且回收的是对象不是可见性）。所以撤稿是**不可逆**的。

这个选择的理由与「回退也是新版本」同源：如果撤稿可以撤销，那「一条 Record 现在的可见性」就取决于一串可逆操作的当前状态，所有下游（事件流、订阅、审计）都得区分「这次翻转是撤销撤稿还是重新发布」。把撤稿做成吸收态之后，「复活」这个动作在系统里根本不存在，客户端唯一能做的是**用一个新的 `record_key` 重新提交**——那在语义上是「另一篇文章」，不是「这篇又活了」。

代价是真的有恢复不了的数据。一条误撤的稿子，Version 还在（读路径挡掉了，但行还在），可没有任何 API 能把它重新变成可搜的。运维唯一的办法是走 `purge` + 重新采集，而新采集会得到一个新的 Record id（如果换了 `record_key`）。

## 关键取舍

### 取舍一：重放判定用字节级比较，而不是「语义等价」

代价是**幂等的容错率很低**。同一个 key 只要有一个字段变了（哪怕只是 `Reason` 换了个措辞，或者 `Position` 从 `"7"` 写成 `"07"`——虽然后者会先被归一化），就算不同命令，返回 `409`。客户端因此必须保证「用同一个 key 重试时，请求体逐字节相同」，这在某些 RPC 框架里并不自然（比如 map 序列化的字段顺序不稳定）。`Command.Provenance` 是 `map[string]any`，Go 的 `json.Marshal` 对 map 的键排序是确定的，所以这条在 Go 侧安全；换语言实现客户端时要自己保证。

换成「语义等价」会怎样：得先定义什么叫等价——忽略 `Provenance` 的键顺序？忽略 `Reason`？忽略 `Position`？每一条忽略都是一个潜在的误判，而且判据会随着字段增加而膨胀。**用「严格到字节」换掉「等价判定的定义与维护成本」**，在写路径上这笔交易几乎总是对的：宁可让一个客户端的重试拿到 `409`（它会去看日志），也不要让两条不同的命令被静默合并成一条。

### 取舍二：撤稿靠读时过滤，而不是写时清理

代价是**每次读都要带一个 `withdrawn` 谓词**。`recordGoneSQL`、`eligibleVersionSQL`、`a.Current && !row.withdrawn`、`hydrateReceipt` 里的四五个 `if`——所有这些地方都得记得判。漏一处就有一条路径会漏出已撤稿的内容。这不是理论风险：`withdrawal_disabled_test.go` 那个 200 多行的测试就是在守这件事。

换成「撤稿时把投影对象删掉、把 Version 标废」会怎样：撤稿要变成一次跨存储的事务（Postgres 行 + Weaviate 对象 + 对象存储 blob），中间任何一步失败都要补偿；而晚到的 worker 仍然可能在你删完之后重新写一遍。**用「每次读多一个谓词」换掉「跨存储的分布式清理」**，方向是对的，但代价要写清楚：这是用**每个读路径的正确性**去换**写路径的简单性**，一旦某个新读路径忘了带谓词，就是一次内容泄漏，而不是一次性能问题。

### 取舍三：Receipt 只有一个键空间，靠 route family 分区

代价是 `ingestion_receipts` 表里混着两种完全不同的东西：提交的 Receipt 有 `accepted_revisions` 对应行，撤稿的 Receipt 没有（它的 `slot` 是 `withdrawal:<key>`，在 `accepted_revisions` 里找不到）。所以任何按 `slot` join 的查询都得注意 route family，否则撤稿 Receipt 会被 join 成「找不到预约」。`MaterializationStore.Work` 那条 SQL 就是例子：

```sql
SELECT ... FROM ingestion_receipts r JOIN accepted_revisions a
  ON (a.organization,a.record_id,a.slot)=(r.organization,r.record_id,r.slot)
WHERE r.organization=$1 AND r.id=$2
```

它对撤稿 Receipt 返回 `pgx.ErrNoRows`——这是正确的（撤稿没有 Work），但它不是靠 `route_family` 显式排除的，而是靠 `JOIN` 天然落空。

换成两张表（`ingestion_receipts` + `withdrawal_receipts`）会怎样：`receipt_id` 的读接口就得先猜表；`HasReceipt` 这类「按 key 查有没有」的调用也要查两次；而 `StableID("receipt", org, family, key)` 已经把 family 编进 id 了，两张表反而让「一个 id 只能落在一张表」这个事实变得隐式。**用「一张表两种语义」换掉「两套几乎相同的读写代码」**，代价是每次 join 都要想一下 route family。

### 取舍四：`Received` 回调失败会丢

代价是**观测性数据的可靠性弱于业务数据**。`Received` 是 `func(organization, sourceNamespace string)`，没有返回值、没有错误通道，注释只要求「must not block」。所以如果那个回调内部（比如指标上报）失败或 panic，一次真实的新 revision 就少了一次观测；而 Receipt 仍然是 `pending`、工作照常派发。

换成「回调必须在同一事务里成功」会怎样：那它就不能做任何网络 IO，只能写库；而它本来就是为了「按组织与来源命名空间记一笔」这种外部观测存在的。**用「观测可能丢」换掉「请求路径不能有外部依赖」**，这条边界划得很清楚：业务事实（Receipt / Revision / outbox / 事件）在数据库事务里，观测事实在事务外，两者不共享失败域。

## 边界与常见误解

**误解一：以为同一个 `idempotency_key` 重试永远返回同一个 Receipt。** 只有在「请求体逐字节相同」时才成立。改了任何一个参与 `canonical` 的字段（包括 `Reason`、`Position`、`Content.Text`），重放判定就失败，返回 `409 idempotency_conflict`，而**不会**产生第二条 Receipt。所以「重试」和「改写后重提」必须用不同的 key。

**误解二：以为 `409` 是一条 Receipt。** 冲突不落库。`acceptAttempt` 在写任何行之前就返回了，`acceptGeneral` 的 `withdrawn` 判断也在写之前。所以用同一个 key 重试一次被围栏的提交，会**再算一遍**、**再返回一次 `409`**，永远不会变成成功。幂等只覆盖「成功过的那次」，不覆盖「被拒绝的那次」。

**误解三：以为 Withdraw 会删掉 Version 或记录。** 它只做五件事：可选地造一条 Record 行、翻 `withdrawn` 与推进 `acceptance_order`、写一条 Tombstone、写一条 resolved Receipt、条件性地发一条事件。`record_versions` 一行不动，`accepted_revisions` 一行不动，对象存储一个字节不动。可见性由读取时的谓词现判。真正的物理回收是 `purge` 的另一条路径。

**误解四：以为撤稿前必须先提交过。** `withdrawAttempt` 里那句 `INSERT INTO records ... ON CONFLICT DO NOTHING` 意味着撤稿可以**先于**任何提交发生。你会得到一条 `withdrawn=true`、`acceptance_order=1`、没有 Version 的 Record 行。这是刻意保留的能力（先围栏再采集，避免竞态窗口），代价是 `records` 表里存在「只有围栏、没有内容」的行。

**误解五：以为重复撤稿会发第二条 `record.withdrawn` 事件。** 事件只发一次。判据是 `if !priorWithdrawn`，而 `priorWithdrawn` 是同一事务内 `SELECT ... FOR UPDATE` 读出来的旧值；同时 `MutationID` 被固定成 `StableID("withdrawal", recordID)`，不含 key，所以即使条件失效，事件身份也是同一个。注意「一条事件」不等于「一条 Receipt」——用不同 key 撤五次会得到五条 Receipt、一条事件。

**误解六：以为 `withdrawn_at` 会被重复撤稿刷新。** 那句 `CASE WHEN withdrawn THEN withdrawn_at ELSE clock_timestamp() END` 保证只有第一次写入时间，后续都保持旧值。所以它可以当「首次撤稿时刻」用，不能当「最近一次撤稿时刻」用。

**误解七：以为 `reveal=false` 时返回的 `outcome` 也被清空。** 清空的只有 `RecordID`、`VersionID`、`Availability` 三个。`State`、`Outcome`、`Processing`、`Diagnostics` 都保留。这是刻意的：没有读权限的调用方应该知道「我的命令被怎么处理了」，但不该知道「系统里那条东西叫什么」。

**误解八：以为只带 `content:write` 的 key 撤稿之后拿不到任何有用的东西。** 它拿得到 `receipt_id`、`state='resolved'`、`outcome='withdrawal_applied'`、回显的 `source`，以及 `processing: {state: "idle"}`。这足够确认「撤稿生效了」。缺的只是内部 id 与可用性视图。

**误解九：以为 `request_digest` 和 `digest` 是同一个哈希的两种存法。** 完全不同的输入：`request_digest` 是整条 `canonical`（含 `idempotency_key`、`source_position`、`source_revision`）的 SHA-256，服务重放判定；`digest` 是 `content.Digest(c)`（只含 Manifest 与 Extensions），服务内容身份与发布 guard。两者在 `ingestion_receipts` 里各占一列，绝不能混用。

**误解十：以为 `importRequestStorage` 删掉字段是「为了让重放比较更宽松」。** 恰恰相反：删字段只影响**存储**（`canonical_request`、`command`、`accepted_revisions.command`），不影响**比较**。判定用的 `requestDigest` 是在删字段**之前**对完整 `canonical` 算的。所以「执行输入」比「判定输入」少三个字段，这是刻意的：判定要最严格，存储要最省。

**误解十一：以为 `Position` 的 `"07"` 与 `"7"` 会被判成不同命令。** `accept` 在算 `canonical` 之前就把它归一化成 `n.String()`，所以两者收敛。但归一化只处理十进制整数、去前导零，它不改大小写（`Position` 只有数字）也不做进制转换。`len(c.Position) > 1000` 的上限是按**原始字符串**长度算的，不是按归一化之后的。

**误解十二：以为 `Received` 抛出异常会让提交失败。** 它没有返回值，`accept` 也不检查任何东西。它跑在 `Submissions.Accept` 返回之后、`reveal` 裁剪之前。所以它 panic 会中断这次请求（HTTP 层的 `lookup`/`search` 那几处有 `recover()`，提交路径没有专门的恢复点，走的是 Go 默认行为），但**Receipt 已经提交**——客户端重试同一个 key 会命中重放，得到同一个 `pending` Receipt。业务数据不会丢，观测会丢一次。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/content/content.go` | `Accept` | 清 `ConnectorInstanceID`、查动作表、算 `reveal` |
| `internal/content/content.go` | `accept` | 四段校验、`Received` 回调、`reveal` 裁剪 |
| `internal/content/content.go` | `Withdraw` | 动作表前置、`prepare` 回调、`reveal` |
| `internal/content/content.go` | `withdraw` | 三元组与 `Reason` 校验、`audit.RecordTarget` |
| `internal/content/content.go` | `Receipt` | 三身份、四 outcome、`NewRevision` 的 `json:"-"` |
| `internal/content/content.go` | `Withdrawal` | 三字段与「吸收态命令」的注释 |
| `internal/content/submission.go` | `Submitter` | 批量路径共享的 scope 绑定 |
| `internal/content/submission.go` | `Submit` | `ActionContentAccept` 前置授权 |
| `internal/content/submission.go` | `Batch` | `ActionContentBatch` 前置授权 |
| `internal/adapters/postgres/submissions.go` | `acceptAttempt` | 四 id 派生、钉连接、重放三岔、首版快路径 |
| `internal/adapters/postgres/submissions.go` | `acceptGeneral` | 四层栅栏、幂等闸、`withdrawn`/ACL 拒绝、五个写 |
| `internal/adapters/postgres/submissions.go` | `withdrawAttempt` | 四锁、五件事、`write-once` 事件 |
| `internal/adapters/postgres/receipts.go` | `buildAcceptLookupQuery` | 一次往返回答重放/可见/存在三个问题 |
| `internal/adapters/postgres/receipts.go` | `scanReplayReceiptRow` | `replayID` 指针与 25 个扫描目标 |
| `internal/adapters/postgres/receipts.go` | `hydrateReceipt` | `availability` 现算与 `withdrawn` 二次否决 |
| `internal/adapters/postgres/first_revision.go` | `acceptFirstRevision` | 首版 CTE，`created` 由数据库回答 |
| `internal/adapters/postgres/compact_storage.go` | `requestMatchesDigest` | `request_digest` 与原文双路比较 |
| `internal/adapters/postgres/compact_storage.go` | `importRequestStorage` | 删三个传输层字段、审计副本的可选性 |

## 参考

- [PostgreSQL 文档：INSERT … ON CONFLICT](https://www.postgresql.org/docs/current/sql-insert.html)：`DO NOTHING` 与 `RETURNING` 的组合在「判断这次是不是我插入的」上的语义，`acceptFirstRevision` 的 CTE 与 `journal_request_claims` 的 claim 写法都依赖它。
- [PostgreSQL 文档：Advisory Locks](https://www.postgresql.org/docs/current/functions-admin.html#FUNCTIONS-ADVISORY-LOCKS)：`pg_advisory_xact_lock_shared` 与「锁按 key 而不是按行」的取舍，`projectionRoutingLock` 与 `journalModeLock` 两把共享锁的用法直接来自这一节。
- [RFC 9110 §15.5.10：409 Conflict](https://datatracker.ietf.org/doc/html/rfc9110#name-409-conflict)：`content.ErrConflict` 最终映射成的状态码，以及「请求与资源当前状态冲突」这个语义如何区分于「格式错误」。
- [Stripe：Idempotent requests](https://docs.stripe.com/api/idempotent_requests)：幂等键的工业界通用做法与「同 key 不同参数应报错而不是静默返回旧结果」这条约定，是 `requestMatchesDigest` 行为的对照物。
- [pgx v5 文档](https://pkg.go.dev/github.com/jackc/pgx/v5)：`SendBatch` 的分语句语义与「每条查询拿独立快照」这一性质，是 `acceptGeneral` 把锁与读拆成多条语句的原因。

## 与主核 / AI 的关系

主核的存储层有表、行、事务，也有 `INSERT ... ON CONFLICT` 这类语法，但没有把「一条命令的身份」做成一个可查询、可水化、有显式结论的对象。对照这一页，五条工程启示：

1. **幂等键的判定必须在「归一化之后」而不是「到达时」。** `Position` 的 `SetString` + `String()` 归一化发生在 `canonical` 序列化之前，所以 `"07"` 与 `"7"` 收敛。如果反过来（先算哈希再校验），同一个 key 的两次等价重试就会互判冲突。给 agent 设计工具调用幂等时同理：先把参数归一化（默认值补齐、数值规范化、可选字段清理），再算请求指纹。

2. **「被拒绝」不应该产生幂等记录。** 一次 `409` 不是 Receipt，所以它不可重放、也不会变成成功。这条规则让「拒绝」变成纯函数：同一输入永远同一输出，系统状态一个字节不变。如果拒绝也落库，你就得处理「这条被拒记录要不要过期」「重试要不要复用」这些额外问题。

3. **吸收态比补偿动作可靠。** 撤稿只翻一个标记，让所有写入路径在提交前检查它；而不是「发一条消息去删投影」。前者是 O(1) 的本地写，后者是 O(n) 的分布式补偿且必然有窗口。这条对 agent 的变更管理同样成立：撤回一次操作应该是「打一个不可逆的作废标记」，而不是「反向执行一遍」——反向执行要考虑的边界比作废多一个数量级。

4. **「确认」必须发生在持久化之后，且只对真实新增触发。** `Received` 只看 `NewRevision`，而 `NewRevision` 来自 `RowsAffected() == 1`。所以重放不会触发确认，确认也不会在事务提交之前发生。给 agent 设计「任务已入队」这类回调时，这个顺序是对的：先落库、再通知，且通知要能识别「这是不是真的新的」。

5. **最小披露要贯彻到响应体，而不只是路由。** `reveal=false` 把 `record_id`、`version_id`、`availability` 一起抹掉，且契约本来就允许它们缺席。所以「没有读权限的调用方拿不到内部 id」这件事，既不是靠一个脱敏视图，也不是靠中间件过滤，而是靠**授权结果直接参与响应构造**。这条对 agent 工具设计尤其重要：工具返回的每个字段都该问一句「这个调用方有权限知道它吗」，而不是「它属于这个资源所以一并返回」。
