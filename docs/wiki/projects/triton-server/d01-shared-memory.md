---
project: triton-server
feature: shared-memory
title: 共享内存
page_type: feature
schema_version: 1
refs:
  - path: src/shared_memory_manager.h
    symbols: [SharedMemoryManager, SharedMemoryInfo, CUDASharedMemoryInfo]
  - path: src/shared_memory_manager.cc
    symbols: [SharedMemoryManager]
---
## 一句话职责

管理「客户端与服务器之间共享的内存区域」：注册、映射、按名字查找、注销。

## 机制是什么

**Triton 的共享内存机制解决的是一个具体的性能问题**：**当输入或输出很大时，走 HTTP body 传输会成为瓶颈**。

**典型场景**：「客户端有一张 200MB 的图像要送去做推理」——**如果走 HTTP，**这 200MB 要被序列化、传输、反序列化三遍**。**走共享内存则几乎零成本**。

**机制是这样运作的**：

1. **客户端在自己的进程里创建一块共享内存**（**POSIX `shm_open` 或 CUDA IPC**）；
2. **客户端把「名字 + 大小」告诉服务器**（**走 HTTP，只传元信息**）；
3. **服务器按名字把这块区域映射进自己的地址空间**；
4. **之后请求里带「共享内存名」，服务器直接在里面读写**。

**关键在于「映射」这个概念**——**「两个进程把同一块物理内存映射到各自的虚拟地址」**，**数据只有一份**。

**第二个要点是「GPU 也有对应的机制」**——**`CUDASharedMemoryInfo` 继承 `SharedMemoryInfo`，多了一个 `cudaIpcMemHandle_t`**。

**第三个要点是「注册与注销是显式的」**——**服务器维护一张「哪些共享区域已注册」的表**。

## 怎么实现的

**`SharedMemoryManager` 的构造只有一个布尔**：

```cpp
explicit SharedMemoryManager(bool allow_client_shm)
    : allow_client_shm_(allow_client_shm)
{
}
SharedMemoryManager() = default;
SharedMemoryManager(const SharedMemoryManager&) = delete;
```

**三个特殊的成员声明值得注意**：

1. **「默认构造被 delete」**——**「必须显式声明是否允许客户端共享内存」**；
2. **「拷贝构造被 delete」**——**「这个对象不能被复制」**。**它持有共享资源的句柄**，**复制会导致双重释放**。**这与 llama.cpp 的 `llama_memory_i`、PostgreSQL 的 `PGshared_memory` 是同一纪律**；
3. **「`explicit` 构造」**——**「单参数构造不加隐式转换」**。

**`SharedMemoryInfo` 是「一个已注册区域的记录」**：

```cpp
struct SharedMemoryInfo {
    SharedMemoryInfo(
        const std::string& name, const std::string& shm_key,
        const size_t offset, const size_t byte_size, int shm_fd,
        void* mapped_addr, const TRITONSERVER_MemoryType kind,
        const int64_t device_id)
        : name_(name), shm_key_(shm_key), offset_(offset),
          byte_size_(byte_size), mapped_addr_(mapped_addr), kind_(kind),
          device_id_(device_id), awaiting_unregister_(false)
    {
    }

    std::string name_;
    std::string shm_key_;
    size_t offset_;
    size_t byte_size_;
    void* mapped_addr_;
    TRITONSERVER_MemoryType kind_;
    int64_t device_id_;

    // TODO (DLIS-7620): avoid explicit flag and use smart pointers
    bool awaiting_unregister_;
};
```

**八个字段覆盖了「这块区域的一切」**：

- **`name_`**：**逻辑名字**（**客户端用它引用**）；
- **`shm_key_`**：**底层共享内存的键**（**POSIX 名字或文件描述符路径**）；
- **`offset_`**：**在共享内存里的偏移**；
- **`byte_size_`**：**大小**；
- **`mapped_addr_`**：**映射后的地址**；
- **`kind_`**：**内存类型**（**CPU / GPU_PINNED / GPU / CPU_PINNED…**）；
- **`device_id_`**：**哪个设备**；
- **`awaiting_unregister_`**：**等待注销中**。

**「`offset_` 的存在说明「一块共享内存可以被切分成多个逻辑区域」**——**多个请求可以共享同一块底层共享内存的不同部分**。

**「`awaiting_unregister_` 加一条 TODO」**：

> TODO (DLIS-7620): avoid explicit flag and use smart pointers

**「用一个显式标志代替智能指针」**——**这是共享资源生命周期的经典难题**。**为什么不用智能指针？** **因为「映射的地址」不是「拥有的对象」**——**共享内存的生命周期由创建它的进程控制，服务器只是借用**。**智能指针的语义（拥有并释放）在这里是错的**。

**这个 TODO 说明「正确的做法是某种『非拥有型』的 RAII 包装」**——**C++ 里对应的就是「自定义 deleter 的 `unique_ptr`」或专门的「非拥有句柄」类型**。

**`CUDASharedMemoryInfo` 继承 `SharedMemoryInfo`**，**只多一个 `cuda_ipc_handle`**——**「GPU 版本的注册记录」**。

**`TRITONJSON_STATUSTYPE` 与 `TRITONJSON_STATUSRETURN` 是「宏适配」**：

```cpp
#define TRITONJSON_STATUSTYPE TRITONSERVER_Error*
#define TRITONJSON_STATUSRETURN(M) \
  return TRITONSERVER_ErrorNew(TRITONSERVER_ERROR_INTERNAL, (M).c_str())
#define TRITONJSON_STATUSSUCCESS nullptr
```

**这三个宏把「通用 JSON 库的错误返回约定」适配到「Triton 的 C API 错误约定」**——**「错误返回是 `TRITONSERVER_Error*`，成功是 `nullptr`」**。

**这个宏适配模式在主核里也有对应**——**任何「要接入一个第三方库，而它的错误模型与自己的不同」的场景都需要它**。

## 关键取舍

**源码事实：** `src/shared_memory_manager.h` 定义 `class SharedMemoryManager`（`explicit SharedMemoryManager(bool allow_client_shm)`，默认构造与拷贝构造均 `= delete`，析构 `~SharedMemoryManager()`）、`struct SharedMemoryInfo`（字段 `name_` / `shm_key_` / `offset_` / `byte_size_` / `mapped_addr_` / `kind_` / `device_id_` / `awaiting_unregister_`，含注释「TODO (DLIS-7620): avoid explicit flag and use smart pointers」）、`struct CUDASharedMemoryInfo : SharedMemoryInfo`（多 `cuda_ipc_handle_t`）；文件含 `#define TRITONJSON_STATUSTYPE TRITONSERVER_Error*` / `#define TRITONJSON_STATUSRETURN(M)` / `#define TRITONJSON_STATUSSUCCESS nullptr`。

**架构推论：** 「映射而非拷贝」是**「跨进程大块数据传递」**的正解。**它与「序列化后传输」的差别不只是性能**——**还有「数据格式不被中间层改写」**。

**架构推论：** 「默认构造与拷贝构造被 delete」是**「持有共享资源的类型必须显式构造且不可复制」**的纪律。**这与主核的「`PGshared_memory` 不可拷贝」完全同构**。

**架构推论：** 「`awaiting_unregister_` 显式标志 + TODO 要用智能指针」揭示了**「非拥有型资源的 RAII 是 C++ 的一个真实痛点」**。**主核的多模态内核若要管理外部传入的缓冲区，会遇到完全相同的问题**——**「谁拥有这块内存」必须显式建模，而不能靠智能指针的默认语义**。

**架构推论：** 「`offset_` 支持一块共享内存切多个逻辑区域」是**「底层资源与逻辑对象分离」**。**这与主核的「一个表空间里的多个关系」是同一形态**。

**架构推论：** 「宏适配错误约定」是**「接入第三方库时的必要胶水」**。**比宏更好的做法是「泛型 + 策略」，但宏在这里更简单**——**代价是「错误类型写错时编译器不会报错」**。

**架构推论：** 「`allow_client_shm` 是构造参数」是**「『是否允许客户端共享内存』是一个部署期决定，不是一个运行期开关」**。**安全相关的策略要在启动时定死**。

**而有一处主核明显更成熟：「共享内存的生命周期要能自动回收」。** **PG 的 `dsm`（动态共享内存）在后端退出时由 `dsm_impl` 自动 unmap**；**Triton 的 `awaiting_unregister_` 说明「注销有状态、且可能悬着」**——**「客户端崩溃了，它创建的共享内存怎么办」是个真实的问题**。

对 agent 工程最直接的价值有五条。其一，**「映射而非拷贝」**：agent 的大对象跨进程传递要走共享内存。其二，**「持有共享资源的类型不可拷贝」**：agent 的资源句柄类型要 delete 拷贝构造。其三，**「非拥有型资源要用显式建模」**：agent 的外部缓冲区不能靠智能指针默认语义。其四，**「安全策略在启动时定死」**：agent 的「是否允许外部共享内存」该是部署期决定。其五，**「客户端崩溃后的资源回收」**：agent 要处理对端消失的情形。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/shared_memory_manager.h` | `SharedMemoryManager` | 共享内存区域的管理者（不可拷贝） |
| `src/shared_memory_manager.h` | `SharedMemoryManager::SharedMemoryInfo` | 一个已注册区域的记录（八个字段） |
| `src/shared_memory_manager.h` | `SharedMemoryManager::CUDASharedMemoryInfo` | GPU 版区域记录（多 CUDA IPC 句柄） |
| `src/shared_memory_manager.h` | `awaiting_unregister_` | 等待注销标志（TODO: 改用智能指针） |
| `src/shared_memory_manager.h` | `TRITONJSON_STATUSTYPE` / `TRITONJSON_STATUSRETURN` | 错误约定适配宏 |
| `src/shared_memory_manager.cc` | `SharedMemoryManager` | 实现 |

## 参考

- [Triton Inference Server 源码仓库](https://github.com/triton-inference-server/server)
- [Triton 源码：src/shared_memory_manager.h](https://github.com/triton-inference-server/server/blob/main/src/shared_memory_manager.h)
- [Triton 文档：共享内存](https://github.com/triton-inference-server/server/blob/main/docs/protocol/extension_memory.md)
- [POSIX 共享内存（shm_open）](https://man7.org/linux/man-pages/man3/shm_open.3.html)

## 与主核 / AI 的关系

Triton 的共享内存层与主核（多模态数据库内核）的**共享内存与缓冲区管理**在「**多个进程要访问同一块数据，而且这块数据很大」**这个问题上几乎完全同构——**主核的 `engine/db/` 里就有一整套共享内存管理**。

**「映射而非拷贝」在主核里有最直接的对应：PostgreSQL 的 `shared_buffers` 与 `mmap`。** **PG 的共享内存段在 `postmaster` 里创建，所有 backend 通过 `shm_open` + `mmap` 映射同一块物理内存**——**「多个进程映射同一块内存」**。**Triton 的 `SharedMemoryManager` 是同一机制**，**只是「创建者是客户端而不是服务器」**。

**「默认构造与拷贝构造被 delete」在主核里有精确对应：PostgreSQL 的 `PGshared_memory`。** **PG 的 `PGshared_memory` 类型**：

```c
typedef struct PGSharedMemory
{
    PGShmemHeader *shmem_hdr;
    void        *handle;
    Size        size;
    int         owner;
} PGSharedMemory;
```

**它也是不可拷贝的**（**是结构体但按值传递是错的**），**且 `owner` 字段明确记录「谁负责 unlink」**——**这与 Triton 的 `awaiting_unregister_` 是同一类「共享资源的所有权要显式」**。

**「`awaiting_unregister_` 显式标志 + TODO 要用智能指针」在主核里有极其精确的对应：主核的 `engine/db/` 里对「外部传入缓冲区」的处理。** **主核的多模态接口要接受用户传进来的数据缓冲区**，**这块内存归用户所有、主核只是借用**——**「非拥有型资源」的问题一模一样**。**主核的做法是用 `db_<模态>_<动作>` 系列 API 加明确的「不释放」文档契约**，**而 Triton 想用类型系统来强制**。

**这个对照点出一个重要事实：C 里没有 RAII，所以「不拥有」只能靠约定；C++ 里可以靠类型。** **Triton 选了后者但还没做完**（TODO 挂着）；**主核在 C 里只能靠约定**——**这正是主核的 `docs/MODALITIES.md` 里要专门记录「M<层>-<序号>」坑的原因**。

**「一块共享内存切多个逻辑区域（`offset_`）」在主核里有精确对应：PostgreSQL 的表空间里的多个关系。** **一个表空间文件里可以有多个表，**每个表有自己的 `relfilenode` 与块范围**。**Triton 的 `name_` + `offset_` + `byte_size_` 三元组是同一形态**。

**「`allow_client_shm` 是构造参数」在主核里有非常有意思的对照：PostgreSQL 的 `dynamic_shared_memory_type`。** **PG 有三种 DSM 实现**（**`posix` / `sysv` / `mmap` / `windows`）**，**由启动参数决定**，**运行时不能改**。**「共享内存的实现方式与安全策略在启动时定死」**。

**「宏适配错误约定」在主核里有精确对应：主核的 `DB_E_*` 错误码与内部 `E_*` 的映射。** **主核的纪律是「内部用 `E_*`，公开层映射成 `DB_E_*`」**——**这正是「适配第三方错误模型到自己的」的同一手法**，**只是主核用了显式的映射函数而不是宏**。

**而有一处主核明显更强：「共享内存的生命周期与崩溃恢复」。** **PG 的共享内存段在 postmaster 崩溃重启后会被重建，**而 **Triton 的客户端创建的共享内存**，**如果客户端崩了，**那块区域就悬在那里**——**`awaiting_unregister_` 这个标志的存在就说明了这个问题没解决**。

**这对 agent 有直接的启示**：**agent 的多进程协作如果用共享内存传大对象（图像、文档、模型权重），**「对端崩溃后资源怎么回收」必须提前设计**——**主核的多模态存储若要支持外部缓冲区直传，也会遇到同一问题**。

对 agent 工程最直接的价值有五条。其一，**「映射而非拷贝」**：agent 的大对象跨进程传递要走共享内存。其二，**「持有共享资源的类型不可拷贝」**：agent 的资源句柄类型要 delete 拷贝构造。其三，**「非拥有型资源要用显式建模」**：agent 的外部缓冲区不能靠智能指针默认语义。其四，**「安全策略在启动时定死」**：agent 的「是否允许外部共享内存」该是部署期决定。其五，**「对端崩溃后的资源回收」**：agent 要处理伙伴进程消失的情形。
