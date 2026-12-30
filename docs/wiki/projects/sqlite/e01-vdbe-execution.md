---
project: sqlite
feature: vdbe-execution
page_type: feature
schema_version: 2
refs:
  - path: src/vdbe.c
    symbols: [sqlite3VdbeExec]
---

# 虚拟机主循环

<figure class="wiki-viz" data-viz="sqlite-e01-vdbe-execution" data-kind="flow-chart" data-title="SQLite VDBE 主循环：取指、跳转与寄存器"></figure>

## 一句话职责

`sqlite3VdbeExec` 是 SQLite 虚拟机的执行引擎：它把一条已经封箱好的 VDBE 程序按操作码逐条取指执行，用一个 `switch( pOp->opcode )` 分派到每条指令的处理分支，负责取指、跳转、寄存器读写与异常中断，并在错误时统一收束到一条 abort 路径。

## 先讲个场景

代码生成器产出的是线性操作码数组 p->aOp，每条指令是一个 Op（opcode 加 P1–P5 五个操作数）。sqlite3VdbeExec 负责「运行这条数组」：从 pc 处开始，逐条取指、分派到对应的 case 分支执行，再决定下一条是 pc+1 还是一个跳转目标。

它的循环写法是 for(pOp=&aOp[p->pc]; 1; pOp++) —— 没有退出条件：正常结束靠指令流走到 OP_Halt，异常靠 goto abort_due_to_error。退出时在 vdbe_return 标签累加步数计数、释放 btree 锁并返回 rc。

同一份 aOp 数组可以被反复执行：每次 sqlite3_step 从上次的 pc 继续，取到一行时停在 OP_ResultRow 之后，下一次再从这个位置往下跑；跑完一行行结果，最后一条 OP_Halt 结束整个程序。

这条链上「操作码语义」与「操作码生成」被严格切开：vdbe.c 的 case OP_ 行同时被工具扫成 opcode 编号表，指令集是源码即定义的。运行期还会读 SQLITE_LIMIT_LENGTH 之类的限额来判断 too_big。

为什么 python 里一个 sqlite3_exec 会自动得到每行结果？因为循环体执行到 OP_ResultRow 就把控制权交回给 step 的调用方，等它取完列值再进来继续跑。虚拟机因此是一个「可被挂起、从上次位置续跑」的状态机，而不是一次性跑完的函数。

## 数据结构长什么样

执行期有三样共享状态：

- **Op aOp[]**：指令数组，每项含 opcode 与 P1..P5；pOp 是指向当前指令的指针。
- **Mem aMem[]**：寄存器数组（1 起始），编译期由 sqlite3VdbeMakeReady 按 nMem 定长；循环里复制到局部指针 aMem。
- **Vdbe**：pc（当前指令下标）、nVmStep、aCounter[]（语句状态计数，其中有 SQLITE_STMTSTATUS_VM_STEP）、lockMask（要锁住的 btree 位图）、pFrame（子程序帧）。

另有两张表：sqlite3OpcodeProperty[]（由 tool/mkopcodeh.tcl 扫描 vdbe.c 的 case 注释生成，记录每条指令的 in1/in2/in3/out2/out3 属性）与 opcode 编号表。

### 两条「注水」的入口

进入前 sqlite3VdbeExec 断言 p->eVdbeState 是 VDBE_RUN_STATE（这是 sqlite3_step 在 READY 态把 pc 置 0 之后设的）；若 p->lockMask 非零就 sqlite3VdbeEnter 锁住相关的 btree；若有进度回调则 nProgressLimit = db->nProgressOps - (iPrior % db->nProgressOps)，没有就取 LARGEST_UINT64。

### 三个 goto 标签

jump_to_p2_and_check_for_interrupt（OP_Goto/OP_Gosub 用）、check_for_interrupt（循环底部的统一检查点）、jump_to_p2（OP_InitCoroutine 用，不作检查）。opcode 的编号与属性表由 mkopcodeh.tcl 生成。

### Mem 里有什么

每个寄存器是一个 Mem：flags 位标（MEM_Int、MEM_Str、MEM_Null 等）加联合值；指令的输入输出角色由 sqlite3OpcodeProperty[] 描述（in1/in2/in3/out2/out3）。

### break 值怎么用

sqlite3Step 的调用方看返回的 rc：SQLITE_ROW 表示取到一行，SQLITE_DONE 表示跑完，SQLITE_ERROR 表示出错。

### aOp 从哪来

代码生成器（expr.c、select.c 等）逐条把操作码追加进 aOp，每条都有 opcode 与 P1..P5；P1 常是寄存器号、P2 是跳转目标或常量、P3 是另一寄存器或第二跳转、P4 是字符串或指针、P5 是标志位。sqlite3VdbeMakeReady 收尾时把这些数组封箱成可执行的程序。

### 两套状态名

Vdbe 的 eVdbeState 有 INIT/READY/RUN/HALT 四态，主循环只会在 RUN 态里被调用；语句级的步数与语句级计数（aCounter）不是一回事，前者是本轮 nVmStep。

### 计数器与限额

Vdbe 上有 p->nVmStep（本轮步数）与 p->aCounter[SQLITE_STMTSTATUS_VM_STEP]（累计），以及 p->rc、zErrMsg、pResultRow（结果行寄存器起点）、nChange（变更计数）。读长度时限用 db->aLimit[SQLITE_LIMIT_LENGTH]（首项 SQLITE_MAX_LENGTH），嵌套深度用 SQLITE_LIMIT_TRIGGER_DEPTH（硬上限默认 1000）。

### 结果行寄存器的起点

OP_ResultRow 会把 p->pResultRow 指向 aMem[p1]（结果行的第一个寄存器），之后上层 sqlite3_column_* 从那里按列号偏移取值；下一次 step 前它会被重置。

### 每个 Op 有五个操作数

P1..P5 的含义随 opcode 而变：P1 常是寄存器号（aMem 下标），P2 是跳转目标（存的是目标地址加一）或常量，P3 是另一寄存器或第二跳转目标，P4 是字符串或指针（如 OP_Program 的 SubProgram 指针、OP_String8 的文本），P5 是标志位。各指令的输入输出角色写在 case 行后的注释里，由 mkopcodeh.tcl 生成属性表。

### dba 上的 lockMask 与 frame

Vdbe.lockMask 是 64 位位图，标出这条语句执行期间要锁住的 btree（DbMaskTest 命中就 sqlite3BtreeEnter）；Vdbe.pFrame 指向当前触发器子程序的帧，nFrame 是嵌套层数。

### 一个循环里的结构化变量

循环体里还会用到 aMem（局部指针，指向 p->aMem）、pIn1/pIn2/pIn3/pOut（复用的临时 Mem 指针，省得重复声明）、pOp（当前指令）。这些局部变量都在函数栈上，不随 pc 变化而重建。

## 一次操作里数据怎么变

以一次循环迭代为例：① for 循环从 aOp[pc] 取到 pOp；② 循环体开头 nVmStep++，在 VDBE_PROFILE / SCANSTATUS 开关下统计 nExec，在 SQLITE_DEBUG 下按 sqlite3OpcodeProperty 检查操作数合法性；③ switch(pOp->opcode) 分派到 case：指令从 aMem[p1] 等读入寄存器、把结果写回 aMem[pout]；④ 若指令是 OP_Goto，则把 pOp = &aOp[p2 - 1]，循环末尾的 pOp++ 把它推进到目标指令（p2 存的是目标地址加一）；⑤ 若指令带循环语义（OP_Next 等）则跳到 check_for_interrupt，那里查中断标志与进度回调；⑥ 走到 OP_Halt 时算 p->rc 与 errorAction，调 sqlite3VdbeHalt 收尾，goto vdbe_return 累加步数并 return rc。

### 一条 OP_ResultRow 发生了什么

执行到 OP_ResultRow 时，p->pResultRow 指向 aMem[p1]，rc 设为 SQLITE_ROW，goto vdbe_return —— vdbe_return 处累加步数计数、必要时释放 btree 锁、return rc。此时 pc 已经指向该指令的下一条（pOp 指针加一后）。

### 出错时 go where

各指令发现错误就 goto abort_due_to_error：若 db->mallocFailed 置 SQLITE_NOMEM_BKPT；若 rc==SQLITE_IOERR_CORRUPTFS 改 SQLITE_CORRUPT_BKPT；再补错误消息、p->rc=rc，若仍处于 RUN 态则调 sqlite3VdbeHalt 收尾，最后把 rc 置为 SQLITE_ERROR。

### 循环前的几个复位

进入时把 p->rc 复位为 SQLITE_OK、db->busyHandler.nBusy 置 0、p->iCurrentTime 置 0；若 AtomicLoad(&db->u1.isInterrupted) 为真，先 goto abort_due_to_interrupt。

### 步数是累加的

nVmStep 每次循环加一，退出时累加到 p->aCounter[SQLITE_STMTSTATUS_VM_STEP]；进度回调的比较基线就是它。

### OP_Program 的一次调用

执行到 OP_Program 时，把父程序的 aOp、aMem、apCsr 等存进 VdbeFrame，把 pOp 切到子程序的操作码数组；子程序最后执行到 OP_Halt 且 pOp->p1==SQLITE_OK 时，pFrame=p->pFrame，p->pFrame 退到 pFrame->pParent，nFrame--，再 sqlite3VdbeFrameRestore 恢复父程序的各项，pOp 指回父程序继续跑。

### 那 OP_Gosub 与 OP_Return 呢

它们是协程风格的跳转：OP_Gosub 把当前地址写进寄存器 P1 后跳到 P2；OP_Return 从 P1 取回返回地址跳回去——与 VdbeFrame 的触发器子程序是两条不同的路。

### 一次 turn 的边界在哪里

跑到 OP_ResultRow 时，pc 已指向下一条指令，状态仍处于 RUN；sqlite3_step 返回 SQLITE_ROW 后调用方用 sqlite3_column_* 读 pResultRow 那一段寄存器。下次 step 进来，循环从 aOp[pc] 接着跑——中间的 nMem 寄存器值都还在。

### OP_Halt 的两条出口

p->pFrame 非空且 p1==SQLITE_OK 时是子程序返回：退帧、恢复父程序、pOp 指回父程序；否则是整条语句终止：p->rc=p1、errorAction=p2，调 sqlite3VdbeHalt 并 goto vdbe_return。

### 进度回调的那条 while

在 check_for_interrupt 处：while( nVmStep>=nProgressLimit && db->xProgress!=0 )，每次把 nProgressLimit += db->nProgressOps 并把当前进度交给回调；回调返回非零就设 rc = SQLITE_INTERRUPT 并 goto abort_due_to_error。因为阈值是累加的，回调只在跨过阈值的那一步被调用。

## 边界与常见误解

- **以为 pc 是普通自增的计数器**：跳转是改写 pOp 指针本身；pc 只在必要时被读，p2 存的是目标地址加一（取指时统一减一）。
- **以为中断是每条指令都检查**：检查放在循环底部（check_for_interrupt 标签），只有带循环语义的指令跳到这里；单条长耗时指令内部的中断要等它返回才被感知。
- **以为 vdbe 返回的是细分错误码**：abort_due_to_error 末尾把 rc 置为 SQLITE_ERROR，细分码在 p->rc 与 zErrMsg 里，由 step 侧的 sqlite3VdbeTransferError 取回。
- **以为寄存器可以运行时增长**：aMem 编译期定长，执行期用裸下标访问，不做边界检查。
- **以为子程序是 C 递归**：OP_Program 把父程序状态压进 VdbeFrame，OP_Halt 用 sqlite3VdbeFrameRestore 弹回；深度由 SQLITE_LIMIT_TRIGGER_DEPTH（默认 1000）限制。
- **以为 OP_Goto 与 OP_InitCoroutine 只在检查上不同**：后者走 jump_to_p2，不做中断与进度检查。

- 以为跳转目标是直接存下标：OP_Goto 是 pOp = &aOp[p2-1]，靠循环末尾 pOp++ 落到目标，所以 p2 要加一存。
- 以为 OP_Program 之后会回到 C 递归：VdbeFrame 压栈、OP_Halt 里 sqlite3VdbeFrameRestore 弹回。

- 以为 check_for_interrupt 每条指令都跳：只有 OP_Next/OP_Prev/OP_VNext/OP_SorterNext 这类「循环最后一次迭代」的指令跳到它。
- 以为 debug 下的操作数检查是运行时必做的：只在 SQLITE_DEBUG 构建里。

- 以为 vm 的调用栈能无限深：触发器嵌套受 SQLITE_LIMIT_TRIGGER_DEPTH 限制（默认 1000），超了报 triggers nested too deep。
- 以为 RETURN 的错误码与 p->rc 一致：合法返回码只有 OK/ROW/DONE/ERROR/BUSY/NOMEM 一小撮，细节在 p->rc。

## 机制是什么

SQLite 的执行模型是「SQL 文本编译成字节码，再由虚拟机跑字节码」。代码生成器（`expr.c`、`select.c` 等）产出的是一条**线性操作码数组** `p->aOp`，每条指令是一个 `Op`，含 `opcode` 与 P1–P5 五个操作数；本机制负责的是这条数组的**运行**。

主循环的结构由 `sqlite3VdbeExec` 的三段组成：

1. **进入前的一次性准备**：断言语句处于 `VDBE_RUN_STATE`；若 `p->lockMask` 非零则调 `sqlite3VdbeEnter(p)` 锁住本语句会用到的 btree；按 `db->nProgressOps` 算出本次的进度回调触发阈值 `nProgressLimit`；把 `p->rc` 复位为 `SQLITE_OK`；检查中断标志。
2. **取指—执行循环**：`for(pOp=&aOp[p->pc]; 1; pOp++)` 是一个**没有退出条件**的无限循环，每轮 `nVmStep++` 递增虚拟机的步数计数，然后用 `switch( pOp->opcode )` 分派。正常结束靠指令流自己走到 `OP_Halt`，异常结束靠 `goto abort_due_to_error`。
3. **收束与归还**：`vdbe_return:` 标签处累加 `p->aCounter[SQLITE_STMTSTATUS_VM_STEP]`，若 `p->lockMask` 非零则调 `sqlite3VdbeLeave(p)` 释放 btree 锁，最后 `return rc`。

指令跳转不是靠 `pc` 变量自增，而是靠**改写 `pOp` 指针本身**：`OP_Goto` 把 `pOp = &aOp[pOp->p2 - 1]`，循环末尾的 `pOp++` 再把它推进到目标指令。由于「跳转后要落到下一条」的约定，`p2` 存的是**目标地址 + 1**，取指令时统一 `- 1`。

页面边界：本机制只负责**执行**已生成的操作码，不负责操作码的生成（那是 `c06-virtual-machine-program-build` 讲的 `sqlite3VdbeMakeReady`），也不负责语句对外的 `step`/`finalize` 生命周期（那是 `e02-step-and-finalize`）。不过本机制内部确实调用了 `sqlite3_step` 路径上的公共设施（如 `sqlite3VdbeHalt`），因为退出虚拟机必须做提交或回滚。

## 怎么实现的

### 进入前的准备

`sqlite3VdbeExec` 开头做了一串一次性动作，每一项都有明确来源：

- `assert( p->eVdbeState==VDBE_RUN_STATE )`：调用方（`src/vdbeapi.c` 的 `sqlite3_step`）在 `p->eVdbeState==VDBE_READY_STATE` 时置 `p->pc = 0; p->eVdbeState = VDBE_RUN_STATE;` 后才调用本函数。
- `if( DbMaskNonZero(p->lockMask) ) sqlite3VdbeEnter(p);`：`sqlite3VdbeEnter`（`src/vdbeaux.c`）遍历 `db->aDb`，对 `DbMaskTest(p->lockMask,i)` 命中的 btree 调 `sqlite3BtreeEnter`。共享缓存下这一层锁保证语句执行期间相关 btree 不被换出。
- 进度回调阈值：`if( db->xProgress )` 时 `nProgressLimit = db->nProgressOps - (iPrior % db->nProgressOps);`，其中 `iPrior = p->aCounter[SQLITE_STMTSTATUS_VM_STEP]`、`db->nProgressOps` 由 `sqlite3_progress_handler`（`src/main.c`）在 `nOps>0` 时写入；没有进度回调时 `nProgressLimit = LARGEST_UINT64`。
- `if( p->rc==SQLITE_NOMEM ) goto no_mem;`：上一次执行遗留的 OOM 状态在这里直接转成 OOM 错误。
- `db->busyHandler.nBusy = 0;` 复位忙处理器计数；`p->iCurrentTime = 0;` 复位当前时间缓存。
- `if( AtomicLoad(&db->u1.isInterrupted) ) goto abort_due_to_interrupt;`：进入前先查一次中断。

### 取指循环

循环体开头是每次迭代都要做的事：

- `nVmStep++;`：虚拟机步数计数器加一。
- `pOp->nExec++;` 与 `pnCycle` 统计：仅在 `VDBE_PROFILE` 或 `SQLITE_ENABLE_STMT_SCANSTATUS` 编译开关下生效，用于逐指令的性能剖析。
- **调试期不变量检查**：在 `SQLITE_DEBUG` 下，按 `sqlite3OpcodeProperty[pOp->opcode]` 的标志位检查操作数合法性——`OPFLG_IN1`/`OPFLG_IN2`/`OPFLG_IN3` 要求对应寄存器号落在 `1 .. (p->nMem+1 - p->nCursor)` 之间且 `memIsValid(&aMem[...])` 成立；`OPFLG_OUT2`/`OPFLG_OUT3` 要求先调 `memAboutToChange(p, &aMem[...])`。
- `sqlite3_interrupt_count` 递减（仅 `SQLITE_TEST` 下）：模拟中断以测试中断路径。

之后进入 `switch( pOp->opcode )`。整个 switch 是一个巨大的 case 集合，每条指令一个 case。

### 跳转的三种写法

跳转指令共用几个标签，构成控制流的骨架：

- **`jump_to_p2_and_check_for_interrupt`**（`OP_Goto` / `OP_Gosub` 走这里）：`pOp = &aOp[pOp->p2 - 1];` 然后落到 `check_for_interrupt`。
- **`check_for_interrupt`**：这是**循环底部**的统一检查点。`OP_Next`、`OP_Prev`、`OP_VNext`、`OP_SorterNext` 等「循环最后一次迭代」的指令都在完成后跳到这里。检查内容有两项：中断标志（`AtomicLoad(&db->u1.isInterrupted)`），以及进度回调——`while( nVmStep>=nProgressLimit && db->xProgress!=0 )` 每次把 `nProgressLimit += db->nProgressOps`，回调返回非零则置 `rc = SQLITE_INTERRUPT` 并 `goto abort_due_to_error`。
- **`jump_to_p2`**（`OP_InitCoroutine` 走这里）：`pOp = &aOp[pOp->p2 - 1];` 但**不**做中断/进度检查。

源码注释明确写了这个「用非结构化 goto 写检查点」的取舍动机：这样写是为了性能，避免在每个 opcode 上都跑一遍中断与进度检查，注释给出的量化结论是「helps sqlite3_step() to run about 1.5% faster according to \"valgrind --tool=cachegrind\"」。

### 寄存器与内存单元

寄存器就是 `Mem` 数组 `p->aMem[]`，循环开始时被复制到局部变量 `aMem`，因此每条指令读写寄存器走的是 `aMem[pOp->p1]` 这样的直接下标。三个输入/输出指针 `pIn1`/`pIn2`/`pIn3`/`pOut` 是复用的临时变量，避免反复声明。

指令的输入输出角色由 `sqlite3OpcodeProperty[]` 表描述，该表由 `tool/mkopcodeh.tcl` 扫描 `src/vdbe.c` 里 `case OP_` 行后的注释生成（注释里的 `in1`、`in2`、`in3`、`out2`、`out3` 关键字构成 `OPFLG_INITIALIZER`）。同一条注释里的「`/# same as ... #/`」用来决定 opcode 的具体编号。

### 结束路径：`OP_Halt`

`OP_Halt` 是正常终止的出口，语义分两种：

1. **子程序返回**：当 `p->pFrame` 非空且 `pOp->p1==SQLITE_OK` 时，这是一条子程序（典型是触发器）自己的 halt。处理是：取 `pFrame = p->pFrame`，把 `p->pFrame` 退到 `pFrame->pParent`，`p->nFrame--`，调 `sqlite3VdbeSetChanges(db, p->nChange)` 上报变更计数，调 `sqlite3VdbeFrameRestore(pFrame)` 恢复父程序的 `aOp`/`nOp`/`aMem`/`nMem`/`apCsr`/`nCursor`/`lastRowid`/`nChange`，然后把 `pOp` 指回父程序继续跑。若 `pOp->p2==OE_Ignore`（子程序抛出 IGNORE 异常），额外跳到调用方 `OP_Program` 的 `p2` 指定地址。
2. **整条语句终止**：`p->rc = pOp->p1; p->errorAction = (u8)pOp->p2;`。若 `p->rc` 非零则按 `p3`/`p4`/`p5` 组织错误消息——`p5` 取值 1–4 分别对应 `"NOT NULL"`、`"UNIQUE"`、`"CHECK"`、`"FOREIGN KEY"` 四类约束，取自 `azType[]` 数组。随后调 `rc = sqlite3VdbeHalt(p)`。

`sqlite3VdbeHalt`（`src/vdbeaux.c`）是「把 VM 从 RUN 状态迁到 HALT 状态」的唯一途径：它先 `closeAllCursors(p)`，再根据 `p->bIsReader` 与错误类型决定提交还是回滚——`SQLITE_NOMEM`、`SQLITE_IOERR`、`SQLITE_INTERRUPT`、`SQLITE_FULL` 四类「特殊错误」会触发回滚（`sqlite3RollbackAll(db, SQLITE_ABORT_ROLLBACK)` 或 `SAVEPOINT_ROLLBACK`），最后 `sqlite3VdbeEnter`/`sqlite3VdbeLeave` 成对释放 btree 锁。

回到 `OP_Halt`：若 `rc==SQLITE_BUSY` 则 `p->rc = SQLITE_BUSY`；否则 `rc = p->rc ? SQLITE_ERROR : SQLITE_DONE;`——**语句结束时返回 `SQLITE_DONE`，出错时返回 `SQLITE_ERROR`**，然后 `goto vdbe_return`。

### 异常路径

四条异常路径最终都汇到 `abort_due_to_error`：

- **`abort_due_to_interrupt`**：`rc = SQLITE_INTERRUPT; goto abort_due_to_error;`。由 `sqlite3_interrupt()` 设置的 `db->u1.isInterrupted` 标志触发。
- **`no_mem`**：`sqlite3OomFault(db); sqlite3VdbeError(p, "out of memory"); rc = SQLITE_NOMEM_BKPT;`。
- **`too_big`**：`sqlite3VdbeError(p, "string or blob too big"); rc = SQLITE_TOOBIG;`。触发点是长度检查，例如 `if( len>db->aLimit[SQLITE_LIMIT_LENGTH] ) goto too_big;`，而 `SQLITE_LIMIT_LENGTH` 的运行时默认值来自 `src/main.c` 的 `aHardLimit[]`，其首项是 `SQLITE_MAX_LENGTH`，编译期默认值定义在 `src/sqliteLimit.h`。
- **`abort_due_to_error`**：错误汇聚点。处理顺序是——若 `db->mallocFailed` 则 `rc = SQLITE_NOMEM_BKPT`；若 `rc==SQLITE_IOERR_CORRUPTFS` 则 `rc = SQLITE_CORRUPT_BKPT`；若尚无错误消息则 `sqlite3VdbeError(p, "%s", sqlite3ErrStr(rc))` 补上；`p->rc = rc`；`sqlite3SystemError(db, rc)`；`sqlite3VdbeLogAbort(p, rc, pOp, aOp)` 记日志；`if( p->eVdbeState==VDBE_RUN_STATE ) sqlite3VdbeHalt(p);` 做提交/回滚收尾；若 `rc==SQLITE_IOERR_NOMEM` 则 `sqlite3OomFault(db)`；若 `rc==SQLITE_CORRUPT && db->autoCommit==0` 则置 `db->flags |= SQLITE_CorruptRdOnly`。最后 `rc = SQLITE_ERROR;`。

注意 `abort_due_to_error` 里 `rc = SQLITE_ERROR;` 这一句：它把具体错误码收进 `p->rc` 与 `p->zErrMsg`，而**返回给调用方的统一是 `SQLITE_ERROR`**；真正的细分错误码由 `sqlite3_step` 侧的 `sqlite3VdbeTransferError(p)` 取回。

### 触发器子程序：`OP_Program`

`OP_Program` 用于执行触发器子程序：它把父程序的 `aOp`/`aMem`/`apCsr` 存进一个 `VdbeFrame`，再把 `pOp` 切到子程序的操作码数组。嵌套深度受 `db->aLimit[SQLITE_LIMIT_TRIGGER_DEPTH]` 限制，超过则 `rc = SQLITE_ERROR; sqlite3VdbeError(p, "triggers nested too deep"); goto abort_due_to_error;`。该 limit 的编译期硬上限是 `src/sqliteLimit.h` 里的 `SQLITE_MAX_TRIGGER_DEPTH`（默认 1000）。

## 关键取舍

- **指令指针而非程序计数器**：跳转通过改写 `pOp` 指针实现，循环靠 `pOp++` 推进。这让「跳到任意指令」与「顺序执行」共用同一套代码路径，代价是每条指令末尾都要能被 `pOp++` 正确接续——所以 `p2` 存的是目标地址加一，取指时统一 `- 1`。
- **错误靠 goto 汇聚而非返回值**：每条指令内部发现错误时直接 `goto abort_due_to_error`，而不是层层返回错误码。源码注释在循环开头写明了这个约定：「Errors are detected by individual opcodes, with an immediate jumps to abort_due_to_error.」
- **中断与进度检查放在循环底部**：不逐指令检查，而是让「循环最后一次迭代」的指令统一跳到 `check_for_interrupt`。源码注释给出了动机——为了性能，避免每条 opcode 都跑检查，量化结果是按 `valgrind --tool=cachegrind` 测得 `sqlite3_step()` 快约 1.5%。代价是**单条长耗时指令内部的中断不会被及时响应**，只能在指令返回后才被感知。
- **返回码坍缩为 `SQLITE_ERROR`**：虚拟机对外只返回 `SQLITE_OK`/`SQLITE_ROW`/`SQLITE_DONE`/`SQLITE_ERROR`/`SQLITE_BUSY`/`SQLITE_NOMEM` 这一小撮，细分码保存在 `p->rc` 里。`abort_due_to_error` 末尾那行 `rc = SQLITE_ERROR;` 就是这条规则的落点。
- **寄存器数组在编译期定长**：`aMem` 的大小由 `sqlite3VdbeMakeReady` 按 `pParse->nMem` 一次性确定，运行时不再增长。这让执行循环可以用裸下标 `aMem[pOp->p1]` 而不必查边界——代价是寄存器数在生成期就必须算准，执行期无法临时申请新寄存器。
- **子程序用帧（frame）而非递归**：`OP_Program` 把父程序状态压进 `VdbeFrame`，`OP_Halt` 通过 `sqlite3VdbeFrameRestore` 弹回，避免了 C 栈递归带来的深度与栈空间问题；深度改由 `SQLITE_LIMIT_TRIGGER_DEPTH` 这个**计数上限**来管，而不是靠栈溢出自然终止。
- **调试期不变量检查走查表**：`sqlite3OpcodeProperty[]` 由工具从源码注释自动生成，而不是手工维护的表，避免了两份事实来源不一致。

## 与主核 / AI 的关系

本机制是 SQLite 执行链的**最底一层运行时**：上游是 `sqlite3VdbeMakeReady`（`src/vdbeaux.c`）交付的封箱程序，由 `src/vdbeapi.c` 的 `sqlite3_step` 调入；下游是 `sqlite3VdbeHalt`（`src/vdbeaux.c`）负责的提交/回滚收尾，再往下是 B-Tree（`btree.c`）与 Pager（`pager.c`）。这条链上「操作码语义」与「操作码生成」被严格切在 `src/vdbe.c` 与代码生成器之间——`src/vdbe.c` 的 `case OP_` 行同时被 `tool/mkopcodeh.tcl` 扫描成 opcode 编号表，说明指令集本身是**源码即定义**。

**架构推论：** 主数据库内核（`engine/db/`）在 `engine/db/` 内自持实现，没有采用字节码虚拟机的路子，而是直接在查询层走 AST 求值；本页给出的三条可迁移经验是——(1) 「执行期错误统一汇聚到一处」比逐层返回错误码更容易保证一致性，主核若保留逐层返回，需要额外的一致性审计；(2) 「中断检查放在循环底部而非每条指令」是一个显式的延迟取舍，主核的向量化算子若有长耗时阶段，需要同样明确「中断在算子边界才被响应」；(3) 「寄存器/内存单元数量在编译期定长」与主核的算子内存模型直接相关，迁移时需要把「执行期临时申请」的代价算清楚。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| src/vdbe.c | `sqlite3VdbeExec` | 虚拟机主循环：进入前准备（`sqlite3VdbeEnter`、进度阈值、中断初查），`for(pOp=&aOp[p->pc]; 1; pOp++)` 取指执行循环，`switch( pOp->opcode )` 分派，收束于 `vdbe_return` |
| src/vdbe.c | `OP_Goto` | 无条件跳转：`pOp = &aOp[pOp->p2 - 1];`，落到 `check_for_interrupt` |
| src/vdbe.c | `OP_Gosub` | 把当前地址写入寄存器 P1 后跳转到 P2，末尾 `goto jump_to_p2_and_check_for_interrupt` |
| src/vdbe.c | `OP_Return` | 从寄存器 P1 取出返回地址跳转；P3 非零时若 P1 不是整数则退化为空操作 |
| src/vdbe.c | `OP_Halt` | 正常终止出口：子程序返回走 `sqlite3VdbeFrameRestore`，语句终止走 `sqlite3VdbeHalt`，末尾 `rc = p->rc ? SQLITE_ERROR : SQLITE_DONE` |
| src/vdbe.c | `OP_Next` | 游标前进：`sqlite3BtreeNext` 成功后跳 `jump_to_p2_and_check_for_interrupt`，返回 `SQLITE_DONE` 时跳 `check_for_interrupt` |
| src/vdbe.c | `OP_Program` | 执行触发器子程序：压入 `VdbeFrame`、切换操作码数组，嵌套过深时报 "triggers nested too deep" |
| src/vdbe.c | `OP_InitCoroutine` | 协程初始化，末尾走 `jump_to_p2` 标签（跳转但不做中断/进度检查） |
| src/vdbe.c | `OP_Yield` | 与寄存器 P1 交换程序计数器，实现协程让出 |
| src/vdbeaux.c | `sqlite3VdbeEnter` | 按 `p->lockMask` 对涉及的 btree 调 `sqlite3BtreeEnter` 加锁 |
| src/vdbeaux.c | `sqlite3VdbeLeave` | 与 `sqlite3VdbeEnter` 成对，按 `p->lockMask` 调 `sqlite3BtreeLeave` 解锁 |
| src/vdbeaux.c | `sqlite3VdbeHalt` | VM 从 RUN 到 HALT 的唯一途径：`closeAllCursors`、按错误类型决定提交或回滚、释放 btree 锁 |
| src/vdbeaux.c | `sqlite3VdbeFrameRestore` | 从 `VdbeFrame` 恢复父程序的 `aOp`/`nOp`/`aMem`/`nMem`/`apCsr`/`nCursor`/`lastRowid`/`nChange`，返回父程序地址 |
| src/vdbeaux.c | `sqlite3VdbeSetChanges` | 把变更计数写入 `db->nChange` 并累加 `db->nTotalChange` |
| src/vdbeaux.c | `sqlite3VdbeList` | `EXPLAIN` 路径：按 `p->explain` 取值输出操作码清单，不进入 `sqlite3VdbeExec` 的主循环 |
| src/vdbeapi.c | `sqlite3_step` | 主循环的唯一调用方：置 `p->pc = 0` 与 `p->eVdbeState = VDBE_RUN_STATE` 后调 `sqlite3VdbeExec(p)`，把 `SQLITE_ROW` 直返，其余路径经 `sqlite3VdbeTransferError` 取回细分错误码 |
| src/main.c | `sqlite3_progress_handler` | 进度回调注册入口：`nOps>0` 时写 `db->xProgress`、`db->nProgressOps`、`db->pProgressArg`，决定主循环的检查频率 |
| src/main.c | `aHardLimit` | 各运行时 limit 的默认值数组，首项 `SQLITE_MAX_LENGTH`、含 `SQLITE_MAX_TRIGGER_DEPTH`，是主循环里长度与嵌套深度检查的阈值来源 |
| src/sqliteLimit.h | `SQLITE_MAX_LENGTH` | 字符串/Blob 长度上限的编译期默认值，运行时经 `SQLITE_LIMIT_LENGTH` 暴露 |
| src/sqliteLimit.h | `SQLITE_MAX_TRIGGER_DEPTH` | 触发器嵌套深度的编译期硬上限，默认 1000 |
| src/sqlite.h.in | `SQLITE_STMTSTATUS_VM_STEP` | 语句状态计数器槽位，主循环每步 `nVmStep++`、退出时累加到 `p->aCounter[SQLITE_STMTSTATUS_VM_STEP]` |
| src/sqliteInt.h | `sqlite3` 的 `nProgressOps` 字段 | 进度回调的触发步数间隔，主循环用它算出 `nProgressLimit` |

## 参考

- [The SQLite Bytecode Engine（VDBE 官方文档，含全部 opcode 语义）](https://sqlite.org/opcode.html)
- [Architecture of SQLite（SQLite 官方架构文档）](https://sqlite.org/arch.html)
- [SQLite 源码浏览：src/vdbe.c（官方 Fossil 仓库）](https://sqlite.org/src/file/src/vdbe.c)
- [sqlite/sqlite 仓库中的 src/vdbe.c（GitHub 镜像）](https://github.com/sqlite/sqlite/blob/master/src/vdbe.c)
- [sqlite/sqlite 仓库中的 src/vdbeaux.c（GitHub 镜像）](https://github.com/sqlite/sqlite/blob/master/src/vdbeaux.c)
- [SQLite VDBE 编程接口（sqlite3_step 官方文档）](https://sqlite.org/c3ref/step.html)
