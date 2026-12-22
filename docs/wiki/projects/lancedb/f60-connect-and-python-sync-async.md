---
project: lancedb
feature: connect-and-python-sync-async
title: connect 入口与 Python 连接双面
page_type: feature
schema_version: 2
refs:
  - path: python/python/lancedb/__init__.py
    symbols: [connect, connect_async, connect_namespace, sanitize_uri]
  - path: python/python/lancedb/db.py
    symbols: [DBConnection, LanceDBConnection, AsyncConnection, table_names, create_table, open_table, is_open, close, from_inner]
  - path: python/python/lancedb/background_loop.py
    symbols: [BackgroundEventLoop, _start, run, LOOP, _reset_after_fork]
  - path: python/src/connection.rs
    symbols: [Connection, get_inner, database, is_open, close, table_names]
  - path: python/python/lancedb/table.py
    symbols: [LanceTable, create, open]
  - path: python/python/tests/test_db.py
    symbols: [sync_db, test_sync_close, test_sync_context_manager, test_close, test_context_manager]
---

# connect 入口与 Python 连接双面

## 先讲个场景

数据脚本通常写成 `db = lancedb.connect("memory://")`，随后开始列表明表、建表、查数据。已有异步应用则会写 `db = await lancedb.connect_async("memory://")`，它的操作都等着被 `await`。两边都叫连接，同一库都返回记录，但不该把同步调用当作一套独立的执行引擎，也不该把异步对象套进一个直接调用的方法。

先厘清有两种获取方式，不只是同一异步对象的两张包装。同步入口直接返回可调用方法的门面；异步入口须等待连接建立后返回 `AsyncConnection`。二者各自持原生连接，在进入原生层之前仍可能转换参数、封装结果或检查状态。同步调用尤其不能绕过后台事件循环等待异步任务：桥提供交付结果的手段，不负责重写搜索或写入的实现。首次持有连接时就能发起方法，而连接建立本身可能是阻塞操作；关闭后旧对象保留不等于能够重新使用，重新连接是另一个动作。

## 一句话职责

`connect` 是同步客户端取得数据库连接的公开入口，验证与路由后半部分分别给出本地、远端或 namespace 型 `DBConnection`；`LanceDBConnection` 持有一个 `AsyncConnection`，用 `LOOP.run` 进入后台事件循环。`connect_async` 直接等待原生连接就绪，之后 `AsyncConnection` 的方法由协程调用。连接关闭从两侧门面到原生内部状态都由对象负责；注入操作的具体表事务仍靠下层，本文不把关闭说成删除数据或终止所有在途请求。

## 机制是什么

### 同一库、两套调用习惯

`connect` 通常返回 `LanceDBConnection`。其 `__init__` 在原生 Embedded 路线定义 `do_connect`，用 `LOOP.run` 运行原生 `lancedb_connect` 协程，把结果包装进 `AsyncConnection` 并放在 `_conn`。`connect_async` 则是 await 后返回直接 `AsyncConnection` 的公开函数；调用方的异步事件循环可以继续调度别的任务。同步包装虽然内部持异步实现，但调用方不会自动得到 await 语法，同步调用必须从后台循环取回结果。同步方法如 `open_table` 仍返回表对象，并非直接调用等待方法本身；后台桥能把异步结果转成该对象所需的可调用表句柄。

<figure class="wiki-viz" data-viz="lancedb-connection-sync-async-layers" data-kind="arch-layers" data-title="连接对象的委托层：同步门面如何到达原生连接"></figure>

### 借用一个已在工作的循环

`BackgroundEventLoop.run` 的桥不是新建一个线程跑完整查询后丢弃。第一次 run 时新建 asyncio 循环，以 daemon 线程运行它的 `run_forever`；提交协程用 `asyncio.run_coroutine_threadsafe`。调用线程在 `concurrent_future.result()` 等待相应任务完成或其异常出现。多个同步请求于是能安排在同一后台循环上，不必在各自线程各起一个事件循环。它与异步调用方自己拥有的循环不同，后者在该循环的调度下 await 原生异步操作。

<figure class="wiki-viz" data-viz="lancedb-sync-loop-sequence" data-kind="sequence-diagram" data-title="一次同步调用的线程转交与返回"></figure>

### 关闭是连接自身状态

公共同步基类 `DBConnection.close`、`is_open` 约定有助于理解上下文管理，但实现由各连接类型负责。原生 `Connection` 的内部是 `Option<LanceConnection>`；`close` 用 `take` 置空，`is_open` 看是否为 `Some`。方法是可重复的关闭，查询打开连接对象时则通过 `get_inner` 检查。门面内部为 AsyncConnection 时转调，因此 do_connect 后对象可观察地变为关闭状态，而不是靠一个不同名称的额外标记缓存判断。

<figure class="wiki-viz" data-viz="lancedb-connection-close-fork" data-kind="flow-chart" data-title="关闭连接的幂等与关闭后的拒绝"></figure>

## 数据结构长什么样

`DBConnection` 是同步接口基类，声明 `is_open`、`close`、`create_table`、`open_table` 等，另提供进入与退出上下文的方法。`__enter__` 返回自身；`__exit__` 调用 `close`，它不主动吞掉块内异常。`LanceDBConnection` 暴露具体本地连接；`RemoteDBConnection` 是另一后端，其行为和数据所有权不同。共用一个抽象方法不意味着 Python 层在每个输出列、网络或分片细节上共享实现；两者的后端线程与远端客户端路径在别处决定。

同步 LanceDBConnection 的常用核心字段是 `_conn: AsyncConnection`，再加上如 `_read_consistency_interval`、`_storage_options`、`_session` 等构造快照。存配置副本的程度不同：例如 `uri` 属性查 `_conn.uri`，不是固定缓存字符串；`session` 返回调用者传入的包装对象，而原生数据库连接由内部 Rust 对象掌管。它另有 `from_inner` 构造，接收已有原生连接与间隔，直接用 `_inner` 作为 `_conn`，因此可形成由原生取得的同步包装而不重新走初始网络建立。本例没有要求此类内部重构构造都等于原有对象的同一身份。

AsyncConnection 裹着原生 `LanceDbConnection`，保存在 `_inner`。其 `_inner` 可交出原生句柄，原生 `Connection` 若关闭，则内部 Option 变 None。Sync 门面与原生绑定各有自己的 `_conn` 或 `_inner`，并非一个方法体中两次出现同名就是同一对象。原生绑定关闭后内部持有状态变空；门的 `is_open` 通过该处读取。复调 close 是清理状态已空后的幂等，并不意味着把事务重放或重新打开。共享循环是执行手段，不为每条连接生成一个独立 Daemon 线程；一个连接关闭也不自动关闭同循环中的其他连接。

后台对象有 `loop: asyncio.AbstractEventLoop | None` 与 `thread: threading.Thread | None`、`_start_lock`。单例 `LOOP` 在对的方法调用中启动，不在构造 BackgroundEventLoop 或导入模块时启动线程。它的线程名是 `LanceDBBackgroundEventLoop`，是守护线程；fork 后的子进程不复用父事件循环，钩子把引用清零，并警告仍可能和其他状态在 fork 时的竞态有关。把活着的 asyncio 事件循环拿走跨进程续用，不是重连。`BackgroundEventLoop` 在子进程中重置自己，保留配置并不是保存父进程的事件循环。源码另有内存连接和携带 Session 对象时的序列化限制。这不等于其文档所说的长期连接总能被 pickle 搬运。`LanceDBConnection` 与直接异步门面共享逻辑的程度不一样，底层原生沿用现有创建和验证，包装器不能伪称承担原生实现。

## 怎么实现的

### 一、公开入口在分发前先做语义检查

`connect` 的 type hint 是 `DBConnection`，其返回不固定是某个具体类。namespace 分支要求给 `namespace_client_properties`，不许混进多余关键字，再转 `connect_namespace`；如果设置 `namespace_client_pushdown_operations` 却无连接实现，则明确 `ValueError`。通常 URI 必填，在用户可能用目录或对象存储时留出原始 `uri` 和 `storage_options` 等。`db://` 分支在远端构造前验证 API 密钥、session 和 manifest 的限制，有的未知关键字也会被拒绝。因此同步入口并不只是单一一行包住全部协程，按后端也会做显式检查和构造适配。

`connect` 与 `connect_async` 参数集合不是严格逐项相等。同步文档明确 OAuth 配置只在异步函数支持，`db://` 同步路线要求 API key；异步可以给 `oauth_config`。同步还有 `namespace_client_impl` 到专用 namespace 的转接，异步用对应函数或其它已支持的路由。理解文档中的否定范围要回到入口函数与后端版本，别把所有参数集合都推定成双面。两边本地 Embedded 共用 `sanitize_uri` 与传递关键配置的思路，但原生连接建立返回值及外层包装方式不同。

`connect_async` 在进入 `lancedb_connect` 前会看字典形式的 `client_config` 转成对象，把 `read_consistency_interval` 转秒，验证 bucket 名称形似域名的异常；sanitize 后缀最终等到原生层。之后 await 原生协程才构造 AsyncConnection。因此异步函数调用本身并不马上建立连接；遗漏 await 通常只得到未执行的协程，异常也不能由错误吞并处理。一个没有返回的正规连接值不等于成功证据，须看 `await` 后得到的对象。

### 二、同步构造把 native 建立迁入循环

Embedded 分支在 `LanceDBConnection.__init__` 里根据 `Path` 或 `file` 判断本地，展开用户目录，化绝对路径并建立目录；`memory://` 等 URI 保留原方案，经原生判断如何实例化。构造使用局部异步函数 `do_connect`，里面 await `lancedb_connect(...)` 并返回 Rust 句柄；此处不直接由前端对象执行读写。`LOOP.run(do_connect())` 提交后取得 AsyncConnection，存入字段，还提前算好一致性间隔的属性值。读一致性设置本身是查询看到的更新检测间隔，不是把全部后续调用都绑定到同一静态快照。

`LanceDBConnection` 的 `create_table` 是直观的委托示例：它验名、规范化 namespace_path，再调用 `LanceTable.create(...)` 并返回表对象；后者构造时决定经 `_async` 使用已有异步表还是 `LOOP.run(connection._conn.open_table(...))`。`table_names` 同步方法走同名异步连接查询，再由 `LOOP.run` 接收。因此不能只按类名叫 LanceDBConnection 就说“每个方法全部一行直达同名原生方法”：转发一层 Layer/Builder 或同步表门面会把后端实际使用的方法放在下一段。

### 三、返回对象和异常怎样跨线程

`BackgroundEventLoop.run(future)` 若首次调用会通过 `_start` 起循环与线程，锁与双重检查使并发初始化得到同一个循环。`run_coroutine_threadsafe` 安排协程并返回并发 Future；`.result()` 成功的值被返回，后台的任务异常在等待处显现给调用者。`run` 包住 `result()` 的是 `except BaseException`：先调用 `concurrent_future.cancel()`，再原样 `raise`。这里的取消是尽力请求，显式取消并不保证服务、原生绑定或已经提交的写入端已经停止执行；不能把它当数据库事务回滚。

在交给 `run` 前发生的同步参数错误和任务在后台执行中抛出的原生错误，出现时机不同；发到线程之后没有通过常规 Future 的等待或返回，不是正常同步调用语义。`connect_async` 等待的既可能是协调服务，也可能是命名空间探测，这些是原生后端内部，不自动被派到同步 LOOP。使用异步入口者可 await 原生输出并自行拿回 AsyncTable；然后 Python 的 AsyncConnection 方法仍会做类型验证、包装 namespace 或作业等返回类型。纯桥接只处理 Python 协程到调用线程的交付，协程内部还可做别的 await，逻辑不在桥里。

### 四、异步方法并非都暴露相同的等待形状

这组接口有些名称以 `_async` 结尾，它们不全都表现为等待后返回一个值。例如异步类有 `async def create_namespace`，一节说明直接 await 才得到描述；也有 `def list_namespaces` 不标 await 却返回 `AsyncNamespaceListing`；作业接口 `create_function_async` 会先 await 检查或提交，返回的是可进一步等待或管理的工作对象。异步客户端的“返回一个可等待对象”和“仅运行时 await”不是同一层：先有构造器验证，再有 Job 的任务完成不是一次 await 就能认定的那类结果。不要把本例的名单等待方式推广到所有方法：有的直接返回异步迭代器或作业对象，与单个结果值的消费方式不同。

Python 的同步兼容方法如 `create_table_async` 可能返回 Job，表示提交并等待相应阶段后拿到的任务句柄；而同步 `create_table` 是整条建表操作完成后返回 LanceTable。名字中的 Async 明确区别于不带该前缀的同步方法；Job 的存在也不证明就地同时持有一个待运行的 Python协程，更可能会自行持有 Loop 或提交状态。开发者安排资源回收时要把返回的表、任务句柄与本连接区分，它们都可引用资源，未必自动随关闭连接而释放。

### 五、上下文与幂等关闭

同步 DBConnection 的公共上下文协议不另造返回值：`with db as current` 中 `current is db`；正常退出与抛异常都调用 `close`，原异常继续向上传播。测试 `test_sync_close` 覆盖 memory、local、namespace、from_inner 四种参数；调用 `close()` 两次都返回 None，然后 `is_open()` 为假，旧名单和开表方法抛 `RuntimeError`。`test_sync_context_manager` 确认提前样例内抛 `ValueError` 时块后仍关闭，并在块外校验关闭错误。这些读取是 Python 包装到原生状态的证据，不代表数值存储自动删除。

测试用几种同步构造样本，其中包括经 `connect_namespace` 的后端和已有内部 AsyncConnection 的 `from_inner`；遇到类继承而自定义入口有别的检查时，要读那个实现，不是用测试四例证明本地和远端每类对象都同路径。`DBConnection` 的抽象不做闭后网络状态管理；测试在原生 binding 的 `Connection.close` 用 `Option.take` 置空，`is_open` 检查对象仍持有内部连接。复调关闭观测的是该状态已空，不等于删除已经开放的 dataset 版本或在飞请求的撤销。从既有表副本继续操作可见资源所有权并不只由一个布尔开关决定。

### 六、同步、异步协作与后台清理

BackgroundEventLoop 的 `run` 是阻塞等待的桥，不是可在任意状态线程中充当上下文调度的通用即时通信；调用线程在等结果期间不做其他事，后台可以安排多个任务。一次同步 `await` 不是自动的：如果调用者把异步方法在 Python 内调用而没获取其协程结果，等待逻辑会错位。同理 `connect` 的同步返回不可放 await，`connect_async` 的结果必须正确等待。完成以后，两者原生持有的实际资源与状态在后续 CREATE 等操作中由相应代理委托，不能从各自的包装类型推断两个完全分离的数据库实例。连接对象被文档建议可长驻、多线程共享，不代表用协程或同步包装的共享对象自带跨另一个事件循环的安全执行保证。

背景循环的生命周期属于全局桥，不是每个执行动作新建。`_reset_after_fork` 中在子进程把对象重置为未启动，并且不主动重启线程；父进程的事件循环对象不能变成可用的子进程循环，下一次 run 自己启动。对孤儿化 native 运行时另发警告，承认仍可能因其它线程或锁在 fork 时被占用而带来复杂行为；优先 spawn / forkserver 是此源码在警告里的建议。关闭一个连接不会顺着共享 BackgroundEventLoop 去调用 stop_all_tasks；不能将生命周期断开想象成给它强行加一个进程级停机。

### 七、查询结果和后端封装不能离开桥泛化

`AsyncConnection.table_names` 是异步方法，从内部选项构造参数后 await 给出一页名称。`AsyncConnection.list_tables` 却只是普通方法，立即返回 `AsyncTableListing`，可用异步迭代逐页取得结果；每次跨页等待期间可能工作在未来任务里，不能假定创建这个列表对象就取得所有表名。同步门面对应包装 `self._conn.list_tables(...)` 后返回 `TableListing`。两种门面都有各自的分页对象，其中 ``tables`` 仅是一页。因而说“同步包内部异步”应延伸到这些结果容器，而非把所有读操作粗略视为一次无条件等待的列表。读者在流消费/迭代阶段遇到任何错误时仍有资源生命周期要管；一次正常关闭调用也不会替流调用方继续循环。

`LOOP.run` 中 Future 以 `run_coroutine_threadsafe` 安排，若在其调用后取消仍可能由其他处理程序接手，文档对象层面不应保证物理资源已停止。同一个后台 loop 不只可能执行某次连接初始化，其他门面的任务也能同时在等。`BackgroundEventLoop._start()` 发布新 loop 与线程的顺序是减少多线程可见半初始化状态；这不是整个代码库对全部操作的单锁排序。若需要资源配额或连接生命周期隔离，应在各表结构、连接或原生作业的显式作用域里管理，不能凭后台是 daemon 推断退出前会提交所有持久化工作，也不能凭共享实例推断整个库操作都无锁。

### 八、入口日志该看哪一层

原生 `get_inner` 不成立时返回 `RuntimeError`，消息文本是 `Connection is closed`；AsyncConnection、LanceDBConnection 各自通过对内指针委托或经 LOOP 调原生方法，报错沿用到调用者。在另一路径有 Python 的 `table_names` 兼容方法可能先给弃用警告，再失败 `RuntimeError`；这表示其确已进入同步调用，先明确它有几个阶段：输入类型、缺少必要参数或未知关键字可能在调用前校验时立即报错，`async def` 中的 Python 校验要到 await 返回时才显现；原生 `RuntimeError` 及任务中的错误则由 Future 等待重抛或异步 await 交付。还应看 `list_tables` 的迭代器：对象创建并不等价于立即等待完毕的列表，继续取页可能再次遇错。测试例只证明已覆盖的连接调用报出关闭错误，不应将任意入参或版本行为都概括进去。只有确为连接不可用，才按关闭处理；原始异常误归成关闭会掩盖真正的输入问题。

## 一次操作里数据怎么变

先以同步调用为具体对象。调用者 `connect("memory://")` 正常返回 db 时，已有一个开放原生连接和一个由它装进 `_conn` 的 AsyncConnection。数据表为空，对象状态尚未建立任何新的业务行。来到 `db.create_table("notes", [{"id":1}])`，同步门面确认名称、构造 `LanceTable.create` 并产生表引用；如果这条路走 `LOOP.run`，协程任务在后台事件循环上运行，建表成功后回到调用线程并返回表对象。数据库有表、连接仍开放，返回引用另背负表身份。实际写入、元数据提交和是否进入内存保护在原生表实现，后台桥的 `run` 方法并不重新计算或执行这些结构。

随后通常执行 `with db:`，进入时返回还是同一对象；正常执行或遇到业务异常，退出时 close 调用。同步门的 `_conn` 仍可由变量访问，但其中原生对象的内部值被清空，`db.is_open()` 变假；`table_names`、`list_tables` 和 `open_table` 等后续请求在原生门检查处报错，`close()` 再次调用仍 None。已额外持有的表句柄需按其自身状态与资源规则单独判断，不等同于尝试从关闭连接开表。关闭的连接对象若仍由变量保留，错误会提示不可再用。显式重新连接会取得新的对象，原引用不会自动改变，重新使用旧变量也不能被当作隐式重开。

异步形态中，调用 `connect_async` 先得到协程，await 完成后才有开放 AsyncConnection；关闭由 await 等待原生完成之后，门面不另起同步的装饰性后台 loop。对 AsyncConnection 的某些方法如 list_namespaces，可以把结果挂起稍后等待某种元数据或收尾；区别它的返回封装与前一个 await 的行为。这些代码路径不要求每次都手动构造 with，内存表最后由引用线程所存对象决定。这不是对每个随意提前关闭的调度都给出可重复结论，而是指出必须把关闭的控制面与已持有资源的容器分开。

## 关键取舍

- **复用后台循环有代价。** 同步入口无需自己建事件循环，多个操作可复用同一个后台线程；代价是调用线程阻塞等待结果，线程也只在本次进程内有效。调试、fork 或共享实例时，要分别考虑谁持有循环和任务，不能靠共享实例排除竞态。
- **两侧保留独立门面，按等待形状使用。** 异步函数让调用方自己的循环调度，同步返回对象时需要后台桥取得结果。类型与签名服务不同习惯，不用完全同形的名称掩盖等待规则和返回类型的差别。
- **关闭是连接自身的协议，不是删除。** 原生把 Option 清空，安全复调而不重新打开；下一步旧入口取内部句柄会报错。代码用它判定生命周期，但表引用、内存、已提交写入和在途后台任务仍需区分管理，不应从退出上下文推出它们已停止。

## 边界与常见误解

- **不是两套同名方法全部手写再并排维护。** 本页展示委托与后台循环，同步 `LanceTable.create` 及异步方法仍可能有自己的校验、转换、作业返回类型。不是所有同步方法都可以用“内部 AsyncConnection 有同名方法”证明相同。
- **await 是入口契约的一部分。** `connect` 直接返回对象；`connect_async` 返回可等待函数的调用结果。`async def` 函数即使抛参数错，也可能要等任务实际运行才传到 await，不能在没 await 前保证连接已建好。
- **关闭是连接状态，不删除文件。** 原生 Option 置空，方法幂等而不重开。内存表的保留与连接、表、派生句柄引用有关；取消异步请求也不保证撤销已经提交的写入。同一连接支持并发使用，不意味着一个 Python 自身为循环外同步调用服务的事件循环可以为任意协程提供运行环境；少用明确句柄所有权比猜驱动行为更可靠。
- **不要把连接对象的生命周期当数据生命周期的全称。** 关闭后异步任务、既有表还是独立引用，查询内的删除、压实和写入也不会因关闭而重演。上下文块退出能观测的是一次释放信号，不扩大为对服务端未完成请求的回滚或对磁盘文件的清理保证。

## 源码落点

- [公开 connect 与 connect_async](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/__init__.py)：签名差异、路由及等待原生建立。
- [同步和异步连接入口](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/db.py)：`DBConnection`、`LanceDBConnection`、`AsyncConnection`。
- [背景事件循环桥](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/background_loop.py)：延迟启动、`run`。
- [原生连接状态](https://github.com/lancedb/lancedb/blob/main/python/src/connection.rs)：`Connection.get_inner`、`close`。
- [连接关闭测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_db.py)：`test_sync_close`、`test_sync_context_manager`。

## 参考

- [LanceDB Python 仓库](https://github.com/lancedb/lancedb/tree/main/python)：Python 包、PyO3 绑定和测试同源。
- [Python asyncio 调度文档](https://docs.python.org/3/library/asyncio.html)：异步任务、事件循环和线程桥的上游语义背景。
- [连接入口与 URI](f01-connect-uri.md)：端点识别及公开连接参数。
- [ConnectBuilder 的选项合并](f02-connect-options-merge.md)：URI 分发后的构建器约束与来源。

## 与主核 / AI 的关系

AI 服务常要一边调用模型/HTTP，一边构建上下文数据。异步连接适合将模型等待与检索操作放在同一事件循环里；同步门面给 notebooks、批处理脚本和简单请求处理一个直接使用时件。把冲突的异步 await 和后台 loop 区分，可以避免误以为它们共享同一个事务而计入并发保证。连续等待 Future 的异常、上下文关闭和引用清理，比告诉模型“数据库已连接”更重要：服务应显式地界定哪一层拥有真实写入和取消语义。后台桥的可复用线程也让人留意长任务是否拖着它工作，不要靠无界提交或在 fork 后的旧状态上假寄托原生能继续正常运行。
