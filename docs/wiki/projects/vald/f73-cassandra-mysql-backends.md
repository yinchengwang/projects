---
project: vald
feature: cassandra-mysql-backends
title: "Cassandra 与 MySQL 元数据后端：CQL 构造器与双表事务不是同一抽象"
page_type: feature
schema_version: 2
refs:
  - path: internal/db/nosql/cassandra/cassandra.go
    symbols: [Cassandra, ClusterConfig, client, New, Open, Close, Query, Select, Insert, Update, Delete, Batch]
  - path: internal/db/nosql/cassandra/option.go
    symbols: [defaultOptions, WithConnectTimeout, WithHostFilter, WithDCHostFilter, WithWhiteListHostFilter, WithTokenAwareHostPolicy]
  - path: internal/db/nosql/cassandra/conviction.go
    symbols: [NewConvictionPolicy, convictionPolicy, AddFailure]
  - path: internal/db/rdb/mysql/mysql.go
    symbols: [MySQL, mySQLClient, New, Open, Ping, Close, GetVector, GetIPs, SetVector, SetVectors, DeleteVector, SetIPs, RemoveIPs, insertPodIPs, validateVector]
  - path: internal/db/rdb/mysql/model.go
    symbols: [Vector, data, podIP, GetUUID, GetIPs]
---

# Cassandra 与 MySQL 元数据后端

## 先讲个场景

一种查询的后端是 Cassandra，另一类备份数据需要放进带自增关联 ID 的 MySQL 表。要替换旧元数据分支，开发者不只需要会写一条查询，还要知道本地包怎样选择 SDK 和会话、由谁校验连接、写入是否已经自动提交，以及返回的究竟是什么对象。把两边都画成“设置选项、Open、Set、Get、Close”，会把最有用的失败边界和事务区别抹掉。

Cassandra 包装提供 `Open`、`Close`、`Query` 以及若干 CQL 语句构造器；表名、列名和值来自调用者。MySQL 包装有更固定的业务模型：向量保存在 `backup_vector`，向量到 agent IP 的关联保存在 `pod_ip`，`SetVector` 将两处写入合在同一事务中。两条实现都有 SDK 连接的成分，但没有共同的 `DB` 接口约定，不应假定它们的查询、删除、表初始化或出错后的状态可以相互替代。读这两个后端，关键是先指明谁构造语句、谁实际调用、哪段值有版本状态；不必把它们合并成一套并不存在的统一存储协议。

## 一句话职责

Cassandra 客户端收集集群选项，在 `Open` 创建 gocql 会话，把 SQL 风格的 CQL 构造与 `Queryx` 执行能力交给上层；MySQL 客户端保存连接参数并用数据库驱动会话按固定表模型读写向量和 IP 关联，单条与若干条写入各有事务边界。

<figure class="wiki-viz" data-viz="vald-f73-matrix" data-kind="matrix-grid" data-title="两种存储包装实际暴露的能力：通用语句构造不是固定的 backup_vector 表事务"></figure>

## 机制是什么

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-f73-binding" data-kind="struct-layout" data-title="MySQL 的列、表与参数具有绑定关系；Cassandra 把字段和参数留在构造器到 Queryx 的一侧"></figure>

Cassandra `client` 既保存 `cluster ClusterConfig` 和 `session *gocql.Session`，也保存构建前者所需的 `hosts`、`port`、`keyspace`、认证、TLS 路径、CQL 版本与各超时等。`ClusterConfig` 与 `Session` 是驱动的类型，不是此包自造的表模型。`dialer`、`rawDialer` 与 `compressor`，`queryObserver`、`batchObserver`、`connectObserver`、`frameHeaderObserver` 则分别接向连接与观测机制；结构里有一个会话指针，用来执行上层真正构造出的查询。

MySQL 的 `mySQLClient` 有 `dbr dbr.DBR` 和 `session dbr.Session`，前者有 Open 等接口，后者有 Begin、Select、Close、PingContext 等。`connected` 是 `atomic.Value`，`New` 和这对 Open/Close 写入 true 或 false，它和 nil 的 `session` 是两个独立事实。用户、主机、端口、数据库名、TLS、dialer、池大小等围绕连接储存在此；这些字段存在于选项集合里，并不表示 Open 已经成功。方法检查连接标记后再调语句，对错误的处理直接体现在返回上。

MySQL 的 `Vector` 接口为 `GetUUID() string`、`GetVector() []byte`、`GetIPs() []string`。具体 `vector` 包着 `data` 与 `podIP` 切片，`data` 有 `UUID`、`Vector` 和 `ID`，`podIP` 有 `IP` 和 `ID`。加载时表列赋给这些字段，GetIPs 按切片顺序取出各条 IP。这个向量是外部数据库使用的对象，与 NGT/Faiss 内存中的 []float32 向量并不因此自动相同；这里的源并不是一个固定编码实现，字节内容的语义需要另行判断。

此外，Cassandra 侧定义了 `Select`、`Delete`、`Insert`、`Update`、`Batch` 等语句构造器和 Cmp，输出语句或 driver builder；`Query` 接收这些字符串与 names，执行结果不是 MySQL 的 `Vector`。MySQL 的 Select 与 Begin 在同一个 tx 上，只有加上 `ExecContext` 或 `LoadContext` 才发起相应数据操作；其中一些操作返回的是 driver 的语句对象，不是已经补齐键值的数据。

### 从选项到配置对象，不是同一种生成器

Cassandra `New` 的关键错误会在选项循环中直接返回 nil，普通错误仅发警告且循环继续，最后把当前字段值组装为 `gocql.ClusterConfig`。MySQL 的 `New` 则把默认加传入选项应用在 `mySQLClient`，只要有回调返回错误就构造 `ErrOptionFailed` 并结束。在这种情况下，二者表面都返回客户端接口与 error，但回传给上层的是构造配置、依赖驱动的结构，尚未真的执行语句。SQL 打开之后，MySQL 又继续做验证检查；Cassandra 则直接尝试创建会话并释放获得的对象交给调用者。这不是两个协议在同一抽象类的同一方法。

### 把连接选项当作阶段，不当作已生效的证明

两个包装的 Option 函数都主要用于写入字段。Cassandra 对很多选项有类型和值条件，例如主机列表空、端口不在范围内会被拒绝；不同选项返回的错误按关键或普通分类，进入 New 的不同处理。MySQL `WithMaxIdleConns`、`WithMaxOpenConns` 的源码在传入零时不改原值，TLS 与 dialer 的非 nil 条件也写在回调中。保存下这些字段不代表所选的 SDK 工厂会使用同一份作用范围；特别地，Cassandra 的顶层 ClusterConfig 绑定一部分选项，而剩余算法和错误处理在具体公式里。

同一包中，`defaultOptions` 可能只设置超时周期而不设置主机或键空间。用户用这种默认配置创建一个包装，并不表示有默认数据库位置。只有进入 Open 并依赖外部 SDK 时，缺少相应配置才会以初始化或后续查询错误的方式显现。与本地文件键值中创建桶、引擎自己决定文件是否存在的思路相似，验证时都应沿着包装实际调用定位，而不是给所有配置补上未实现的猜测默认值。

## 怎么实现的

### Cassandra 创建集群并打开会话

<figure class="wiki-viz" data-viz="vald-f73-opening" data-kind="flow-chart" data-title="各自进入 Open：Cassandra 的 CreateSession、MySQL 的连接与 Ping 互相不是同一条初始化链"></figure>

`cassandra.New` 先应用默认与传入选项。关键错误约定来自 `ErrCriticalOption`：代码用 `errors.As` 判断原错误，若是关键错误就返回经过 ErrOptionFailed 包装的错误；一般错误只是警告并保留已收集的状态。因此不能只看 `New` 仍返回未报错的客户端就认为每一个配置值都被校验且有效。`New` 随后构造 `gocql.ClusterConfig`，设置主机、连接数、一致性、序列一致性与许多策略，将它存到包装中。

`WithHosts` 没传任何主机时返回错误，主机集合已有则会追加，不是用新列表替换。`WithConnectTimeout` 遇到非空但不可解析的值返回关键错误；`WithTimeout` 在当前实现解析失败会用一分钟，这显示了两种选项对错误处理并非一致。`WithTokenAwareHostPolicy` 设置布尔位，但还要结合池选择代码：只要开启 `ShuffleReplicas` 或非本地副本 fallback，就会先返回带装饰的 TokenAware 策略，不依赖这个布尔位；两个都关闭时再用该位决定是否包上基本 TokenAware。非 DC 路由与无数据中心名组合会退回普通轮询基础，不能把所有控制字段独立相加。

TLS、过滤器等也有明确的组合。HostFilter 在未启用时给 nil；启用后，若有 DC 出现就构建 DC 过滤，也有白名单就构建白名单过滤；两个都有则构造 `HostFilterFunc`，接受其中任意一个认可的主机，而不是在代码先写一个必须同时满足的条件。`WithDCHostFilter` 与 `WithWhiteListHostFilter` 设置对应内容并会打开 filter 开关；`WithHostFilter(false)` 若在其后执行则能关闭它，看选项最终顺序。Auth 字段同时被装进 `gocql.PasswordAuthenticator`，所配置的 AuthProvider、重试、重连、socket keepalive 等仍分别交给驱动，不能从字段名字统称应用重试。

`Open` 调 `CreateSession()`，失败时记录集群名和错误，并用 `ErrCassandraFailedToCreateSession` 包装。成功后，只有当 `rawDialer != nil` 才启动缓存。会话关闭用 `session != nil` 判断后调用 `session.Close()`，外层返回 nil，不把 SDK 内可能送出的关闭状态重新作为另一条应用错误返回；和 MySQL Close 返回驱动错误是两个包内实际逻辑。`Query` 调 `c.session.Query(stmt)` 以取得驱动查询，再交 `gocqlx.Query` 与 names，若 session 未建立或此前未返回成功仍是调用方需要核对的生命周期，不为它补出一个隐藏的成功通道。

### 一条 CQL 在哪里声明、空白处绑定

`Select(table, columns, cmps...)` 从 `qb.Select` 开始，按列设置 `Columns`，每个 Cmp 用 `Where` 加入，最后返回 builder 的 `ToCql` 拆出的 stmt 与 names。`Delete(table, cmps...)` 直接返回带 Where 的 DeleteBuilder；`Insert` 返回按列设置的 InsertBuilder；`Update(table)` 返回 UpdateBuilder；`Batch()` 返回 BatchBuilder。若表面上只看到 `Eq`、`In`、`Contains`，这只是把条件表达交给构建器，列表所含的值与执行语义仍由调用和驱动负责。它们是方便的构造函数，不是服务器执行以上的静态安全审计或自动事务。

`Query` 的结果是 `*Queryx`，它是外部类型的别名。此包不截取 ResultSet 逐步转换为领域数据；调用者要在需要的语句上按驱动接口绑定并读取。MySQL 则把主要的向量关联读写已经封装，因而不能只用 CQL 的 `Select` 展示表模型而忽略 MySQL `SetVectors`、`DeleteVector` 的真正有副作用路径。构造 Builder 的方法只返回语句，不应描述成在此包已经读取或修改数据库。

### MySQL 的固定表与连接群

<figure class="wiki-viz" data-viz="vald-f73-plan" data-kind="step-machine" data-title="MySQL 的 connected 与 session 各管一半：初始化置 true 后 Ping 仍可失败，Close 另查标志与错误"></figure>

MySQL 选项默认字集 `utf8mb4`、时区 `Local`、初始 Ping 周期三十毫秒、初始总期限五分钟。网络、socketPath、host、port、user/pass 等在选项函数中写入字段；连接池默认块最后三条上限选项被注释，因此不能镜像没有来自实际默认值的池大小。New 将 connected 写 false，给 dbr 分配代理对象，任何真实传回的选项 error 都会立即阻断并包装。这与 Cassandra 的普通错误记录、关键错误退出的方式不同。

`Open` 先取自定义 dialer 的拨号函数，并可按配置给 mysql 驱动注册 dialer 和 TLS。DNS 记录仍是各驱动自己的连接逻辑，不等于 vald 给了新域名。对于连接形式，有 socketPath 且网络类型识别为 UNIX、UNIXGRAM、UNIXPACKET 才用 UNIX 地址，否则取 TCP 拼接 host 与 port。它据此拼 DSN，其中字集、解析时间、loc 与 TLS 参数出现在 DSN 文本中，然后 `dbr.Open` 返回 conn。随后设置最大连接生存期、最大空闲连接和最大打开连接，并由当前会话生成和保存（若原本 session 为空）。这一处对池参数的设置发生在打开后，和连接初始选项的读取不能混同。

接着 `connected.Store(true)` 再返回 `Ping(ctx)`。这会让 Open 返回失败但 fenced 内存状态已改：失败不会自动回到 false。后续操作主要靠连接或查询实际错误来判定，不能只看此 `connected` 判断所有资源可用性。`Ping` 自身会限制长期尝试：没有 session 返回 `ErrMySQLSessionNil`；有 session 则按 ticker 调 `PingContext`，成功返回 nil，失败继续等待或到期限合并不含状态归零的操作。它不仅是调用一次。`Close` 对 nil session 报错并写 false；connected 为 false 时不会调用 session.Close 且返回 nil；真正调用时，仅关闭返回 nil 才置 false，失败时保留状态并返回错误。这能区分已失败却不能由 Open 单独决定的资源状态，但调用方不能把“一次 Close 没有报错”在每种路径都称为刚关闭了数据库。

### 读取与更新要把 ID 串起来

`GetVector(ctx, uuid)` 检查 connected 与 session，在 `backup_vector` 按 `uuidColumnName` 查出首条并加载到 `data`。无数据得到 `ErrRequiredElementNotFoundByUUID(uuid)`，然后按这条数据的 ID 查 `pod_ip`，返回 `vector` 集合。`GetIPs` 只先取向量表的 id，再查关联并提取 `IP` 字段。两处查询之间有另一个库查询，并非一次 JOIN；也没有在该函数把两次 read 套进一个显式只读事务。

<figure class="wiki-viz" data-viz="vald-f73-sequence" data-kind="sequence-diagram" data-title="SetVector 在一个事务里写向量、按 uuid 取 id、删除旧 pod_ip 关系并插入新关系"></figure>

`SetVector` 的 `validateVector` 只检查 `len(vec.GetVector()) == 0`，缺值返回 `ErrRequiredMemberNotFilled`。它不校验维度与某个 schema 对齐，不验证 UUID 非空，更不把外部字节当作某个特定 float 编码转换。每条写的 SQL 是 `INSERT INTO backup_vector(uuid, vector) VALUES (?, ?) ON DUPLICATE KEY UPDATE vector = ?`，两次参数来源分别是 UUID 与 runtime 向量，第三个占位符同样由 GetVector 填充。进入事务后写原向量，再按 UUID 读取 id，id==0 返回找不到错误；接着删除此 id 的 pod_ip 关系，插入新的 Vec.GetIPs()，只有所有调用返回 nil 时最后 Commit。空 IP 列表在 insertPodIPs 直接返回 nil，不会生成空列表 INSERT，这样旧关系可能被清掉且不产生新关联行。此行为只能按调用情况讨论，不要用它代替语义规则的保证。

`SetVectors(ctx, vecs...)` 在一个事务里先遍历所有 vec 做校验和 INSERT，再遍历所有 vec 按新 id 清掉旧 IP 关联并插入关联，最后 Commit。它不将同样的 foreach 包在 SetVector 内逐个提交；若中途失败，延时回滚被调用，不能把前面写入当作已提交给调用方的成功数据。函数没有单独返回每个 vector 的部分成功数组。`DeleteVector` 先在事务内查 id，没有即NotFound样式的错误，再删除两表并 Commit；`DeleteVectors` 循环调用它，所以跨侧的多个删除调用各自有自己的事务。`SetIPs` 增加关联，`RemoveIPs` 按 IPs 删除关联；它们不重新验证对应向量是否落在相同事务外层的应用状态，需要调用者保持逻辑一致。

交给调用者读取。原语按驱动规则处理。包装不把 `names` 翻译成类型安全的 Go 对象，也没有保存按字段名映射到某张 MySQL 表的相同结构。

## 一次操作里数据怎么变

Cassandra 的 `Select` 调用从输入表名、列名和条件生成 stmt 与 names。这是一个只构造字符串与名字的步骤，未建立新会话。之后可以以 stmt 给 Query，names 提供参数名序列，调用方再沿 Queryx 处理真正的读写。DB 里的主键、行状态与 API 函数不同，不能把 builder 的内存值当作 Cassandra 已经持久保存的记录。只有以该会话真正执行、且上层观察无错误时，才能继续判断业务数据操作；本页未增加自动重试或自动把 CQL 结果转换成 IP 关系。

假设 `SetVector` 收到 UUID u、已有某字节向量和空 IP 列表。开始执行时 connected 必须为 true、session 非 nil，在这之前没有任何修改。Begin 成功后临时 tx 接管这轮写；校验通过后，向量表通过 upsert 得到该 UUID 的字节值，若该 UUID 已有记录，这条 INSERT 更新原向量而保留底层生成的 id。查询 id 得到 k，于是按 k 清理原有关联，插入空列表不写任何行；最终提交返回 nil，变化才成为此事务认的成功。若第二步返回执行错，最后返回 error，由 defer 尝试 RollbackUnlessCommitted；本页不声称回滚的成功状态总由返回值呈现，也不把未提交的临时写入当成回退后的最终表内容。

换成非空 IP，原关联被删掉后，每个 IP 作为新一行有关联，共用 k。这个写过程不等价于只改 IP 的用户集合，也不证明跨调用外部读到的一致快照。SetVectors 的数组变化更宽：先逐项 upsert，成功后获取各 ID，再批量执行替换关联；一组业务值中途失败就阻断该循环而交回一次错误，不能由后端自己声明日志已永久落盘，对单独写入调用者还要看 Commit 的返回。

Cassandra 的 `Open` 成功后只剩 session 与已配置的 Connection 能力。对已构造出的 Select/Delete/Insert，名称与 columns 决定何时向 qb 构造器传入；真正的数据和绑定由 `Query` 返回的 Queryx 生命周期操作。其驱动和查询操作会受 ClusterConfig 的共识级别等影响；本库没有把这些结果整理成 MySQL 的 IP 表字段或 SetVector 的原子循环。查原文如要判断是否一个 multi-row INSERT、执行几次、是否在单次事务中生效，需要看调用者的 dataset、CQL 与执行操作，而不能由本包装的包名推断。

## 关键取舍

- **Cassandra 以构造器而非固定业务封装提供灵活查询。** 表结构、列和复合条件仍由业务表达，便于多种元数据共用驱动；代价是绑定取出 IP 字段。MySQL 把主要方法由包装自身完成，但固定模型的灵活性较少。
- **两实现用不同方式处理选项和连接校验。** Cassandra 用关键/非关键选项错区分立即退出或警告；MySQL New 遇到错误直接失败，而 Open 以重复 Probe 处理可用时延。二者带来不同失败时机，也解释不能用初始 New 相似外形断言同样的连通性。
- **MySQL 同一条向量的两表更新放在一个数据库事务。** 对单条与 SetVectors 内部有 Begin/Commit 和自动回退，维护较大数据一致性。但这不代表每个接口组合或每次调用就是同一个事务，尤其 DeleteVectors、SetIPs、RemoveIPs 分别起边界；跨副本 replicas 与内存索引还各有自己的协议。
- **用单独标志加快检查，仍需返回错误。** connected 为 false 时可拒绝业务，但 Open 更新 true 与 Ping 失败不会自动统一，Close 必须把服务器错误返回。用单一布尔将状态理解为“一切成功就绪”会漏掉真正的调用结果。

## 边界与常见误解

- **“两份包对选项错误都会返回或都会忽略”不成立。** Cassandra 看 `ErrCriticalOption`，普通错误记录后可能继续；MySQL New 对返回 error 的 Option 一律报错。对 Cassandra 仍返回客户端也不证明所有选项已生效。
- **“Open 和 CreateSession 相同，只是内部调用层数不同”不成立。** Cassandra 失败包在 `ErrCassandraFailedToCreateSession` 并记录连接参数；MySQL 先 dbr.Open 并继续 Ping，Ping 未成功时 Open 已经将 connected 置 true，未见统一撤销。
- **“connected 是 true 就一定可以执行查询”不成立。** Ping 可能失败，数据库或连接可能中断，查询仍会返回错误；Open 返回 error 时本函数不把 Open 写入的 true 改回 false。Close 也只在 connected 为 true 时调用会话 Close，不能只凭它没报错断言曾经调用过。
- **“Cassandra 的 Filter 是同时接受 DC 和白名单过滤条件的 ∩”不成立。** 同时设置 DC 与白名单时代码用 OR 组合两个 Accept；只接受任意一个认可的主机。不能按选项名把两者默认解释为交集。
- **“Cassandra 的 Delete/Insert 本身就是已经完整执行业务写入”不成立。** 这些是返回 builder 的构造器，真正发送语句要经过 Queryx 等执行操作。MySQL 的 `SetVector` 在函数里有事务和真正 Exec，不能把二者都叫“返回 SQL 就完成写入”。
- **“SetVector 的向量值会检验为某个固定维度或类型”不成立。** 它只检查字节长度是否零；外部数据库列类型及上层序列化不属于这段函数。另一个名字相邻的 GetIPs 取的是 IP 关系，并不会重新轮询 Pod IP。
- **“所有批量删除都在一个共享事务里”不成立。** DeleteVectors 多次调用 DeleteVector；SetVectors 则一个 Begin 一次 Commit，两者的批量语义不同。处理错误时不能只看循环已处理到哪里就断言其他写入已经提交。
- **“Insert not found 或空 IP 是同一个失败域”不成立。** 找不到匹配 id 会返回 ErrRequiredElementNotFoundByUUID；空 IP 在 insertPodIPs 中是正常不插入，旧关系所以可能变空。业务是否允许这种清空不是验证函数替你决定的。

## 源码落点

| 源码与符号 | 关注点 |
| --- | --- |
| `internal/db/nosql/cassandra/cassandra.go` 的 `New`、`Open`、`Close`、`Query`、`Select` | SDK 集群与会话，CQL 构造及绑定 |
| `internal/db/nosql/cassandra/option.go` 的 `WithConnectTimeout`、`WithHostFilter`、`WithTokenAwareHostPolicy` | 不同选项的错误处理与策略组合 |
| `internal/db/rdb/mysql/mysql.go` 的 `Open`、`Ping`、`Close` | connected 标记、驱动连接及重试条件 |
| 同文件 `GetVector`、`GetIPs`、`SetVector`、`SetVectors`、`DeleteVector` | 真实业务读写和事务处理 |
| `internal/db/rdb/mysql/model.go` 的 `Vector`、`data`、`podIP` | UUID、字节向量、ID 和 IP 关联的存储形态 |
| `internal/db/rdb/mysql/dbr/tx.go` 的 `Tx` | 构造器、执行语境、Commit 与 RollbackUnlessCommitted |

## 参考

- [Cassandra 后端封装](https://github.com/vdaas/vald/blob/master/internal/db/nosql/cassandra/cassandra.go)
- [Cassandra 选项](https://github.com/vdaas/vald/blob/master/internal/db/nosql/cassandra/option.go)
- [MySQL 后端封装](https://github.com/vdaas/vald/blob/master/internal/db/rdb/mysql/mysql.go)
- [MySQL 向量与关联模型](https://github.com/vdaas/vald/blob/master/internal/db/rdb/mysql/model.go)

## 与主核 / AI 的关系

向量系统并不只有图索引或 ANN 算法。把向量与位置、复制元数据存到外部数据库时，表间关系、事务和真正执行的命令同样决定系统行为。vald 的两个后端给出一组对照：一个尽量保留 CQL 的通用构造和执行入口，另一个围绕固定表定义实际事务逻辑。用于 AI 服务或主核数据管理时，应把序列化后的原值、归属记录与资源状态分开；不能用一个后端的同名字段就假定实现相同，也必须保留数据库自身对可见性、恢复和重复执行的约束。