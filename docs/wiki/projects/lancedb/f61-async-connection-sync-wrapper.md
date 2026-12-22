---
project: lancedb
feature: async-connection-sync-wrapper
title: AsyncConnection 与同步包装
page_type: feature
schema_version: 2
refs:
  - path: python/python/lancedb/db.py
    symbols: [AsyncConnection, LanceDBConnection, get_read_consistency_interval, list_tables, create_namespace, create_table, open_table]
  - path: python/python/lancedb/background_loop.py
    symbols: [BackgroundEventLoop, run, _start, _reset_after_fork, LOOP]
  - path: python/src/connection.rs
    symbols: [create_table, create_empty_table, create_namespace, namespace_exists, table_exists, list_tables]
  - path: python/src/runtime.rs
    symbols: [LanceRuntime, spawn, future_into_py]
  - path: python/python/tests/test_db.py
    symbols: [test_sync_debugger_inspection_does_not_use_background_loop, test_read_consistency_interval_does_not_use_background_loop, test_create_table_from_iterator_async]
  - path: python/python/tests/test_remote_db.py
    symbols: [test_background_loop_cancellation]
---

# AsyncConnection 与同步包装

## 先讲个场景

一个服务在已有 `asyncio` 事件循环里准备写数据，另一个批处理脚本直接调 `db.create_table(...)`。它们都可能处理同样的 Arrow 批，但取得结果的时机不一样：前者写 `await db.create_table(...)`，拿到 `AsyncTable`；后者等调用结束才拿返回值和异常。迁移时漏掉一个 `await`，或者在同步脚本里等待本来已经返回的表对象，都会停在错误位置。

迁移代码之前，先问“这一段返回时，哪一步已经完成”。例如名单既可能已经取到一页，也可能是一个等用户继续迭代的分页对象；表既可能要等原生创建，也可能在检查参数时已失败。问题时点不同，处理异常的代码也经常要随之移动。

本页要分清的不是函数名是否带 async。`async def` 可以由当前任务等待，Rust 绑定也可能已经构造并返回了 Python 等待对象，而 Python 包装还要在交回用户前取数据、转换格式、执行校验。`AsyncConnection` 在循环里交出结果，`LanceDBConnection` 负责同步地收回结果。两者都指向原生连接，但这不意味着同步门面的每个方法都要经过同名协程，更不意味着原生任务只占用一个 Python 线程。

<figure class="wiki-viz" data-viz="lancedb-async-handle-layout" data-kind="struct-layout" data-title="异步连接的持有关系与后台循环的所有权"></figure>

## 一句话职责

`AsyncConnection` 把原生连接包成按 Python 等待协议消费的门面，并负责返回值的类型适配；需要显式阻塞的同步入口经 `LOOP.run` 把协程交给后台事件循环、等回结果。Rust 的 `future_into_py` 则桥接 Rust future 与 Python 等待对象，由 `LanceRuntime` 把工作交给共享的 Tokio 运行时。三层对象分别掌握数据库句柄、Python 调度与读取结果，不能把其中任何一层单独看成全部异步实现。

## 机制是什么

### 等待的结果不总是值本身

读 `create_namespace` 可以看到清楚的收边：`await self._inner.create_namespace(...)` 给出字典后，Python 才返回 `CreateNamespaceResponse(**result)`。`get_read_consistency_interval` 同样 await 原生秒数，再转为 `timedelta` 或 `None`。`create_table` 却先做准备，拿到工作线程上的 `sanitize_create_table` 结果，才构造读入器并调用 `create_table` 或 `create_empty_table`。因此等待不仅是原生 I/O，还包住前端准备、数据交接口与结果装箱。

`table_exists` 是另一条可验证的分支。Rust 先取出末段表名；没有名字就拒绝。之后 `open_table(name).namespace(table_id).execute().await`，只有 `TableNotFound` 转为 `False`。另一个方法的 `namespace_exists` 则识别 HTTP 404 和 Lance 的 `NamespaceNotFound`，将这两种情况转成 `False`。权限等其余错误继续传播，不把它们一律当不存在。

### 同步面借循环，不是逐个方法手写两套

`LanceDBConnection` 的 `_conn` 是 `AsyncConnection`，其原生连接由后台循环中的 `do_connect` 取得。同步 `create_table` 检查并规范名称后转交给 `LanceTable.create`，后者根据参数选择使用已有异步表，或提交 `connection._conn.open_table(...)` 并等待结果。调用方拿到的是最终表对象。公开入口、表门面和底层连接实际调用的方法各不相同，页首只标出 `create_table` 与 `open_table` 的落点。

### 共享运行时并不等于单线程

Rust 绑定里的 `future_into_py` 泛型调用使用 `LanceRuntime`。其源码头注释指出，`pyo3_async_runtimes::tokio` 的全局运行时在 fork 后无法替换，于是本仓管理运行时的代际、未完成调用计数与退出过程。绑定的原生方法通常先处理参数，再返回 Python future；这不意味着它已经把全部 I/O 在 Python 调用线程上完成。把“不额外新开 Python 线程”用于描述 AsyncConnection 的直接等待，比用于声称数据库没有后台工作线程准确。

<figure class="wiki-viz" data-viz="lancedb-async-await-steps" data-kind="step-machine" data-title="一次等待调用如何跨过前端、绑定与结果转换"></figure>

### 两种面可以混用，但要分开线程责任

`create_table` 明确把可能推进用户迭代器的整理放到 `asyncio.to_thread`，注释说明这是为了不让用户迭代器又调用同步 LanceDB 接口时阻塞它所需要的后台循环。这直接证明所谓“异步创建表”并非所有工作都必须原地完成。把输入转换成批次可能消耗时间，准备好的由原生读入器消费；不能只说“事件循环线程从不等待”。另一方面，同步门面在 `LOOP.run` 中阻塞等待，若后台循环正等待的那个线程上的工作又被安排回同步门面，就可能形成相互等待，而不是自动增加一个工作线程解决问题。

## 数据结构长什么样

### 三个连接对象各自持有什么

`AsyncConnection._inner` 是原生绑定 `LanceDbConnection`。它不是缓存了已经完成的书面结果，而是持有可用于开表、列名和命名空间的连接后端。原生 `lancedb_connect` 完成后得到它；`connect_async` 把它交给 Python 门面。门面本身的普通属性与 async 方法并存，`is_open`、`close`、`uri` 等保持普通方法或属性，不能因为类是 AsyncConnection 就无条件加 `await`。

同步 `LanceDBConnection._conn` 同样是 `AsyncConnection`。它负责收回循环结果，并非另用一套 Python 查询构建器。该类可能持有可复用的 `_session`、`_storage_options` 与一致性间隔快照；从 `_inner` 重建的同步对象保留原生句柄，不必重做第一次网络连接。原生连接内部仍有自己的 `Option`，关连接会修改这一所有权状态，而不是给 Python 的包装类添加一个孤立的布尔值。连接对象是什么、打开多少表、持有多少查询资源分开管理。

`BackgroundEventLoop` 的成员是 `loop`、`thread`、`_start_lock`。`loop` 初始为 `None`，线程也为 `None`；`_start` 才创建 Python 事件循环并启动 `run_forever`。`LOOP` 是模块公开的实例，不是连接对象内部的私有循环，也不在导入时启动线程。Python 互斥锁保护首次启动的双重检查；源码在注释中说明发布顺序是先 `loop` 再 `thread`。fork 后 `_reset_after_fork` 换成新的锁与空引用，现有其他模块对同一 `LOOP` 的引用继续有效，下一次 run 重新创建。

### 原生任务与结果不是同一种结构

原生侧 `LanceRuntime` 实现 `spawn` 与 `spawn_blocking`。它们先检查当前是否已在 Tokio 运行时中：已有 handle 就 `spawn` 或 `spawn_blocking`；没有才取得本仓运行时并创建 `OutstandingGuard`。普通任务与标记 blocking 的任务并不是同一调度承诺；后者会被运行时另行安排。`outstanding` 计数用于当次运行时的回收协议，不是用户数量的连接池大小。

`future_into_py` 给用户的是可供 Python 等待的绑定结果，而非把原始 Rust future 原样交出去。`create_namespace` 返回的是原生字典，再由 Python 构造响应对象；此外 `AsyncTableListing`、`AsyncNamespaceListing` 另有分页对象与取页逻辑。`AsyncConnection.table_names` 返回可迭代的名单值；`list_tables` 不标 `async def`，而是返回一个可继续异步迭代的对象。把这些看成数据容器持有“页、续页手段与适配层”，能避免对每种对象都重复同一个 `await` 规则。

### 同步等待处记录的是工作，不是事务

`run` 中的 `concurrent_future` 对应交给工作的句柄，`.result()` 阻塞的是调用者。调用线程醒来后可以重抛任务异常。这个等待记录既不会自动登记到数据库事务，也不证明回滚范围。调度器只是将工作安排到循环上，Python 数据转换、原生构建器执行和响应对象构造有各自的异常发生点。看懂这些边界，在调试时就不必把所有失败都归罪到 ASGI 或后台线程。

## 怎么实现的

### 一、把请求交给共享运行时，再给 Python 一个等待对象

在 `python/src/connection.rs` 中，`create_table` 不是 async Rust 函数本身。它同步提取原生连接、解析 mode 与初始 bases，将 Python 数据变成 `ArrowArrayStreamReader::from_pyarrow_bound(&data)?`，构造 `CreateTableBuilder` 并补上命名空间、存储选项和位置。最后进入 `future_into_py(self_.py(), async move { ... })`，等待 `builder.execute()` 才构造 `Table::new(table)`。参数错误与数据库操作错误所处的位置不同，同一次 Python 调用也不是所有阶段共享一个等待点。

`create_empty_table` 走同风格但不读取数据批次，先构造 Arrow schema，再带相应模式异步创建。这解释了为什么异步 `AsyncConnection.create_table` 能在进入绑定前按 `data is None` 分流：两条原生路径没有宣称产生同样的输入检查。原生解析模式的错误可以在构造等待对象之前返回；执行中的错误则通过后面的结果交付。

`future_into_py` 的泛型参数采用 `LanceRuntime`，并非把本仓的 Tokio 代码伪装成 Python 线程上可以直接运行的协程。`LanceRuntime.spawn` 用 `Handle::try_current` 判断当前 worker，外层才决定取哪个运行时、何时登记 outstanding；随后 `OutstandingGuard` 陪伴任务直到完成。该 guard 是回收依据的计时令牌，不是复制一份 `Arc<Runtime>` 到任务中。否则最后一条任务结束时的所有权释放入口可能落在 worker 线程自身。

### 二、Python 等待对象从哪里开始消耗工作

异步用户写 `await conn.create_namespace([...], mode="...")`，先进入 Python 协程，在 `await self._inner.create_namespace(...)` 才把原生等待对象交给 Python 等待协议。创建等待对象的前置阶段可产生参数错误；原生 future 真正被驱动后，它的完成才带来结果。用户不等待时不能把返回对象当响应消息体，也不应指望已经观察到了内部创建成功。

`AsyncConnection` 的 `create_namespace` 会归一化 mode，然后才 await 原生；响应字典看起来简单，但仍经过 `CreateNamespaceResponse(**result)`。`describe_namespace` 也是一样。`namespace_exists` 则把“不存在”的特定错误收束为布尔：HTTP 404 或特定的 `NamespaceNotFound` 才映射 `False`；其它错误仍返回给调用者。不能从这几个方法推导所有调用都只返回一个整块数据对象。

### 三、创建表前的 CPU 与 Python 工作可以主动离开调用循环

`AsyncConnection.create_table` 先检查企业版的初始 bases、外部 blob 选项和是否带初始数据。这些约束可能抛出 `NotImplementedError` 或 `ValueError`，发生在用户已开始协程之后，若未 await 就不会被当前调度驱动。随后显式指定 embedding functions 时从注册表生成元数据；未指定时的默认值在前端补足，以 `"error"` 处理坏向量、`0.0` 填写默认及 `exist_ok` 修改 mode 的逻辑都是处理参数。

真正消费输入前，`sanitize_create_table` 被放在 `await asyncio.to_thread(...)` 中。源注释提到的危险情形是用户迭代器推进期间重新进入同步 LanceDB；把整理工作换到别的线程，使旧后台循环仍可运行同步门面需要的任务。`to_thread` 是 Python 标准库的线程重排，并不变更原生数据库实现。整理后仍校验 schema；存在数据就构建 `data_to_reader` 交给 `create_table`，否则等待 `create_empty_table`，再封装 `AsyncTable`。这个过程说明了异步等待可能覆盖 CPU 整理、输入消费、原生执行与在外层装箱，而不是只覆盖网络等待。

### 四、同步门面需要一个别被打扰的事件循环

`BackgroundEventLoop.run` 第一次调用才运行 `_start`，生成 loop 后启动名为 `LanceDBBackgroundEventLoop` 的守护线程。锁保证并发初始化只有一个线程拿同一个 python loop；先获锁的线程发布后再释放。`run_coroutine_threadsafe(future, loop)` 返回并发 Future，随后 `concurrent_future.result()` 同步阻塞。调用者线程没有执行 `loop.run_forever()`，后台线程才是那个入口。守护线程管理进程退出时机，不是保证关闭前排干任意应用的机制。

异常路径以 `BaseException` 捕获，先 `cancel()` 再原样 `raise`。测试 `test_background_loop_cancellation` 用 `KeyboardInterrupt`、`SystemExit`、`GeneratorExit` 模拟 result 抛出，验证调用一次 cancel 并重新抛异常。这里没有被捕获模板偷偷转化为成功，取消是尽力请求，不等同于已经回滚一个在途写入。原生工作量由具体操作接管，桥只执行提交、等待与信号。

### 五、同步门面的接口边界不是“每个方法都长一样”

同步 `LanceDBConnection.create_table` 会检查名字、调 `LanceTable.create`，而建表对象本身可能拥有异步表或借用同一同步连接。别把 `_conn` 的类型直接当用户对象最终返回的类型。另一方面，调试器检查 `db.uri`、`read_consistency_interval`、`session` 与 `repr`，并不应为了这些描述进入后台循环。`test_sync_debugger_inspection_does_not_use_background_loop` 用 monkeypatch 令 `LOOP.run` 抛断言错误后，仍验证这些读取成功。其缘由在测试注释：断点正巧挂起后台线程时，调试器展开变量仍须安全。

这就解释了为什么说“同步包装”不等于“所有入口必须走 run”。已经从构造准备好的字段可直接读，建表、开表涉及后端时才提交协程。测试对 `from_inner` 的实例也检查一致性间隔读取不回后台；不能只验证直接 `connect` 得到的对象。异步表及其查询也各有实现，同步查询未必都回后台桥，因此这里确认的是连接及建表链的分工，不外推成全 API 固定执行图。

### 六、当原生接应对象已经存在时，等待规则仍写在 Python 边

`open_table` 先 await 原生取得 `table`，再封装 `AsyncTable`。只有指定分支或版本时才再执行 checkout；`main` 不作为额外分支 checkout，但指定版本仍可 checkout，这与远端拒绝通用分支 checkout 的注释相符。这些校验顺序和结果门面属于本页的 `open_table` 覆盖范围。异步用户要把完成后的表作为下一步输入；同步 `open_table` 则拿到结束后的表引用，不能把原生构建器里还有的部分工作想成拷贝给调用线程完成。

原生 `list_tables` 则返回下一次拉页的手段，而非所有名字。Python `AsyncConnection.list_tables` 先校验 page limit、构造 listing，且 `limit == 0` 时返回带 `empty=True` 的容器；不是发一次原生请求后简单切片。对空返回值不假定有 continuation token。只有调用异步迭代器继续取页、或取 `AsyncTableListing.tables` 时才以相应方法得到页，从而须区分“对象已取得”和“所有页已取得”。

### 七、不是每个等待都把主机线程或数据库带进无关任务

`AsyncConnection.create_table` 的 `to_thread` 用例把 Python 准备和同步回调风险隔开。这个选择只保证整理步骤在独立执行上下文中被等待，不代表共享状态的用户迭代器只要没有阻塞调用就自动安全；它仍可能要锁或读网络，调用者得遵守自己的资源规则。如果用户迭代器在被整理的线程里通过同步门面等候，后台循环还须能继续推进，避免“整理线程等桥、桥等整理”的嵌套死锁。注释给出的安全目标是让这种进入保持前进条件，不是替你取消所有锁。

对已有的异步任务，等待只是暂停该协程，让调用方的循环可以运行其它协程；同步门面的 `result` 却让这个调用线程停住。二者有不同的响应时延与计数器含义。应用若在同步函数里构造一个专用 asyncio loop 再调用异步门面，仍需保证驱动它的人正常运转；单独拿到一个等待对象没有启动调度。在库内直接 await Rust 绑定又与该后台 Python loop 的等待是两条步骤，不要把两种“异步”处理成同一个取消点。

### 八、任务取消、运行时空闲与连接关闭各有归属

`LanceRuntime` 的注释强调 top-level outstanding 计数而非 `Arc` 强引用数，适用于运行时回收：任务完成不一定意味着可立即从自己的 worker 上丢掉 Runtime。`spawn` 试图用当前 handle 保持嵌套任务归属；这是一层 Rust 任务上下文，没有把 Python 连接设置复制进任意 OS 线程。关闭连接、丢弃等待对象和取消 Future 是不同的动作。对远端或后端副作用，要由该操作的取消契约决定究竟已提交哪一步，不能把本地句柄释放当作远端补偿。

fork 钩子重置 Python 的 `LOOP`、替换 embedding executor，并在首次警告 `RuntimeWarning`：内部异步运行时已重置，但 fork 时其它线程或状态正操作中仍可能留下死锁风险，注释建议 `forkserver` 或 `spawn`。Rust 同样有自己的重置逻辑，相互重置不能使已发请求重播，也不能使已经构造的父进程内存快照变成可靠业务事务。这比“就是线程池异步”更贴近实际边界。

<figure class="wiki-viz" data-viz="lancedb-async-return-diff" data-kind="state-diff" data-title="同一等待接口的边缘状态：对象已取得与工作已提交"></figure>

## 一次操作里数据怎么变

以连接已有磁盘库的异步服务为例。`await connect_async(directory)` 后得到打开的 `AsyncConnection`。一次 `await conn.create_table("notes", rows)` 进入 Python 前端：模式等前置约束先被检查，schema 与数据在等待 `to_thread(sanitize_create_table, ...)` 后成为已整理内容。数据整理不是原生表写入成功；此阶段若失败，不能从返回变量推测存在已创建的库表。

如果调用者提前结束这段协程，等待的取消发生在 Python 层。整理输入的执行上下文与原生未来的驱动路径各有归属，停止等待也不意味着下游工作已经停下。调用者能可靠据以判断的是本阶段是否圆满拿到 `AsyncTable`，而不是后台一切副作用都不再发生。导入任务、等待连接与等待新表之后，还要在退出时关闭哪些对象，由持有关系决定；一个已经交回的表不会随父级协程暂停自动暂停。

之后，原生 `create_table` 构造 Arrow reader 并包上 builder，调用 `future_into_py`。表名、批量和模式等信息继续进入原生创建请求，任务等待 `builder.execute()`。Python 调用方暂停自己的协程，同一循环可以安排其他常规异步任务；Rust 运行时内部可以运行多个并发工作。持久化何时提交、表可见性由原生操作和现有一致性策略决定，不由 `to_thread` 调用次数或事件循环切换决定。成功值回到 Python 后转为 `AsyncTable`，业务数据有一条可查询表记录。

把同样任务放到同步门面时，调用线程在 `LOOP.run` 的 Future 上等待，而后台才运行 Python 异步工作；后台先把迭代器整理交到 `to_thread` 或安排原生请求，再返回创建后的表引用。对调用者来说表只在完成时出现。取消信号落到桥上的等待过程时只是请求 cancel；已提交的数据不保证随即消失。之后以异步对象执行 `close`，原生连接内部被清空，旧包装的 `is_open` 改变。这不是数据删除，也不改变已经单独持有的表对象的全部状态。

## 关键取舍

- **直接等待保留调度自由，但要守住前端阻塞点。** 把可能在调用线程消耗很久的处理移到线程，是代码显式做的选择；每多一个跨层 Future 就有更多可能报错、取消的阶段。
- **共享后台循环便利同步调用，牺牲阻塞程度和隔离。** 调用方在 `result()` 等结果，后台并不为每条连接重启循环。bridge 是生命周期上下文的一部分，尤其不能把它的线程当作随时可阻塞的私人线程。
- **原生运行时提供并行，不代表取消后能撤销全部写入。** Python asyncio 循环、后台守护线程、Tokio worker 是不同工具。实现给它们分配不同状态与异常路径，资源语义仍取决于所调原生操作。

## 边界与常见误解

- **不是 AsyncConnection 的每个方法都慢、都发网络，或都能直接 await。** `list_tables` 先返回列表容器；`close` 是同步调用。表单准备也有本地检查、耗时迭代器整理，不能从方法名字推测所有阶段。
- **不是每个同步入口都必须进入后台桥。** 测试明确让 `LOOP.run` 失败，仍要求读取属性和 repr 成功。反过来，不要因异步门面有一个内部 Rust future 就假定 `asyncio.to_thread` 是多余装饰。
- **不是无额外线程的绝对承诺。** Python 代码不重复运行后端工作，不代表每个 CPU 任务都只在事件循环线程；`to_thread` 与原生运行时都有独立执行手段。避免把 Python 的循环线程和 Rust worker 混成一个调度器。
- **不是取消即可回滚。** 等待处的 cancel 与异常传播能被测试验证，不等价于所有副作用已停止。读写可见性、版本、回收规则需要结合原生表或对应索引操作判断。
- **题目所称“直接持原生对象”须看层。** `AsyncConnection._inner` 是 PyO3 包装的原生绑定，不是 Python 中裸的 Rust struct；同步面的后台循环在共享实例 `LOOP`，不在每份连接里私有。原生实际还有共享运行时，不能据图把一条调用简化成只有某一线程。

## 源码落点

- [AsyncConnection 与同步包装](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/db.py)：结果的等待与封装、整理数据的线程、表入口。
- [后台事件循环](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/background_loop.py)：`BackgroundEventLoop._start` 与 run 的异常、fork 重置。
- [PyO3 连接绑定](https://github.com/lancedb/lancedb/blob/main/python/src/connection.rs)：create_table、create_empty_table、namespace_exists 的握手。
- [Rust 运行时适配](https://github.com/lancedb/lancedb/blob/main/python/src/runtime.rs)：LanceRuntime、future_into_py 与任务登记。
- [调试属性与异步迭代器测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_db.py)、[背景取消测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_remote_db.py)。

## 参考

- [Python asyncio 调度文档](https://docs.python.org/3/library/asyncio.html)：事件循环、任务与线程转交的背景。
- [Python 并发执行文档](https://docs.python.org/3/library/concurrency.html)：线程池与 `asyncio.to_thread` 的语义背景。
- [连接入口双面](f60-connect-and-python-sync-async.md)、[ConnectBuilder 选项合并](f02-connect-options-merge.md)、[Python 查询构建器](f62-python-query-builders.md)。

## 与主核 / AI 的关系

模型服务常见“先做嵌入，再选文档，再写上下文”的事件循环。把创建表、列名或打开表作为可等待请求，服务可以在等待数据库时处理别的访问；同步脚本则能共享同一原生连接而无需自己写后台循环。生产编排要分清取消、连接关闭和实际写入状态，尤其别因为一处超时取消就认为新数据没落盘。模型嵌入调用和数据库等待不在同一执行器上，不代表它们彼此没有资源竞争，应该分别设定超时与限额，用明确的句柄归属避免在回调中重入等待。
