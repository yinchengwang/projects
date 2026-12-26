---
project: vald
feature: sidecar-usecase-dispatch-and-backup-hook
title: "sidecar 的 usecase 顶层 New 按 config.SidecarMode(cfg.AgentSidecar.Mode) 分派：INITCONTAINER 走 initcontainer.New(cfg)、其它（含 SIDECAR）都落到 sidecar.New(cfg)；另看 observer/hook.go 的 BackupInfo（StartTime、EndTime、内嵌 *storage.StorageInfo、Bytes）与 Hook 接口（BeforeProcess 可改 ctx、AfterProcess 只收 error）"
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/sidecar/usecase/sidecard.go
    symbols: [New, config, SidecarMode, INITCONTAINER, SIDECAR, initcontainer, sidecar, runner, Interface]
  - path: pkg/agent/sidecar/service/observer/hook.go
    symbols: [BackupInfo, StartTime, EndTime, storage, StorageInfo, Bytes, Hook, BeforeProcess, AfterProcess, time]
  - path: pkg/agent/sidecar/service/storage/info.go
    symbols: [StorageInfo, Type, BucketName, Filename]
---

# sidecar 的 usecase 顶层 New 按 config.SidecarMode(cfg.AgentSidecar.Mode) 分派：INITCONTAINER 走 initcontainer.New(cfg)、其它（含 SIDECAR）都落到 sidecar.New(cfg)；另看 observer/hook.go 的 BackupInfo（StartTime、EndTime、内嵌 *storage.StorageInfo、Bytes）与 Hook 接口（BeforeProcess 可改 ctx、AfterProcess 只收 error）

## 先讲个场景

Vald 的 `sidecar` 有两种跑法：**一个「初始化容器」（initcontainer）、一个长期跑的 sidecar**。 **于是上层只要给一个配置**——**由顶层 `New` 看配置里的 `Mode`、分到两条路。** **这一页看这个分派函数，外加它旁边的 `BackupInfo` 与 `Hook` 两个小东西。**


Vald 的 `sidecar` 有两种跑法：一个初始化容器（initcontainer）、一个长期跑的 sidecar。

**于是上层只要给一个配置**——**由顶层 `New` 看配置里的 `Mode`、分到两条路。**

**这一页看这个分派函数，外加它旁边的 `BackupInfo` 与 `Hook` 两个小东西。**

**下面先看分派、再看数据结构、最后看怎么用。**

**这两个主题为什么放一页**：**它们都在 sidecar 里、都很小**——**于是**一起说。

**分派决定跑哪一种、`Hook` 决定备份前后做什么。**

**一句话**：**一个 `New` 按 `Mode` 分派、一个 `Hook` 在备份前后被调。**

**再补一句**：**`sidecard.go` 只有 29 行**——**于是**它就是一个短小的工厂函数。

**下面进入正文。**

**补到一句**：**`sidecar` 这一支在 Vald 里负责备份相关的容器。**

**于是**它的入口叫 `sidecar`、与备份钩子配套。

**至此，正文要开始了。**

**再补一点**：**这两个主题表面上不相关**——**一个是「怎么启动」、一个是「备份前后做什么」。**

**但它们都在 `sidecar` 这个包里面，于是放在同一页来说。**
## 一句话职责

`pkg/agent/sidecar/usecase/sidecard.go` 的 `New(cfg *config.Data) (r runner.Interface, err error)` 用 `switch config.SidecarMode(cfg.AgentSidecar.Mode)` 分派：**`INITCONTAINER` → `initcontainer.New(cfg)`**；**`SIDECAR` 那个 case 是空的**；**`default` 也是空的**——**于是**除了 `INITCONTAINER`、别的都落到 `sidecar.New(cfg)`。 旁边 `observer/hook.go`：**`BackupInfo`** 四个字段（`StartTime`、`EndTime`、内嵌 `*storage.StorageInfo`、`Bytes int64`），**`Hook`** 两个方法（`BeforeProcess` 返回 `(context.Context, error)`、`AfterProcess` 返回 `error`）。 `storage/info.go`：**`StorageInfo`** 三个字符串字段（`Type`、`BucketName`、`Filename`）。

## 机制是什么

### 那个分派函数

```
func New(cfg *config.Data) (r runner.Interface, err error) {
	switch config.SidecarMode(cfg.AgentSidecar.Mode) {
	case config.INITCONTAINER:
		return initcontainer.New(cfg)
	case config.SIDECAR:
	default:
	}
	return sidecar.New(cfg)
}
```

**看 `cfg.AgentSidecar.Mode`、转成 `config.SidecarMode`**——**于是**进 `switch`。 **`case config.INITCONTAINER` → `return initcontainer.New(cfg)`**——**于是**这个模式走初始化容器那条路。 **`case config.SIDECAR:` 后面是空的**——**于是**它往下落到 `switch` 之后的 `return sidecar.New(cfg)`。 **`default:` 也是空**——**于是**任何不属于 `INITCONTAINER` 的值都走同一个兜底。 **「于是」**：**`sidecar.New` 是兜底、不是只有 `SIDECAR` 才进。**

### 为什么把 `SIDECAR` 那个 case 留着空

**它是一个「显式的空分支」**——**于是**读代码的人能看到「`SIDECAR` 在这里被考虑过」——**本页只按字面说、不推断意图。** **「`default` 也空」**——**于是**未知的 `Mode` 也走 sidecar 那条路、**不报错**。

### `BackupInfo`

```
type BackupInfo struct {
	StartTime time.Time
	EndTime   time.Time
	*storage.StorageInfo
	Bytes int64
}
```

**四个字段**：**起始时间、结束时间（都是 `time.Time`）、一个「内嵌指针」`*storage.StorageInfo`、字节数 `int64`**。 **「内嵌」**——**于是**`StorageInfo` 的那三个字段（`Type`、`BucketName`、`Filename`）**被提升到 `BackupInfo` 上**、可以直接 `info.BucketName` 访问。 **「指针内嵌」**——**于是**它共享那个 `StorageInfo`、而且可能为 `nil`。 **「`Bytes`」**——**于是**备份了多少字节。

### `Hook`

```
type Hook interface {
	BeforeProcess(ctx context.Context, info *BackupInfo) (context.Context, error)
	AfterProcess(ctx context.Context, info *BackupInfo) error
}
```

**两个方法**：**`BeforeProcess` 收 context 与 `*BackupInfo`、返回「新的 context + error」**——**于是**它能在备份前改上下文。 **`AfterProcess` 只返回 `error`**——**于是**备份后它不改上下文。 **于是**「前可改 ctx、后不可」。

### `StorageInfo`

```
type StorageInfo struct {
	Type       string
	BucketName string
	Filename   string
}
```

**三个字符串字段**——**于是**它描述「存到哪类存储、哪个桶、什么文件名」。 **于是**它被 `BackupInfo` 内嵌。

<figure class="wiki-viz" data-viz="vald-f113-sidecar-usecase-dispatch" data-kind="flow-chart" data-title="sidecar 的 usecase 顶层 New：一个 switch 分到两条路"></figure>

<figure class="wiki-viz" data-viz="vald-f113-backup-info-and-hook" data-kind="matrix-grid" data-title="BackupInfo 与 Hook：四个字段、两个钩子"></figure>

## 数据结构长什么样

### `BackupInfo` 的四个字段

**两个 `time.Time`、一个内嵌 `*storage.StorageInfo`、一个 `int64`**——**于是**「时间、位置、大小」三样。 **「内嵌的是指针、不是值」**——**于是**它有可能是 `nil`（本页不推断 `observer` 怎么保证）。

### `Hook` 没有别的成员

**只有两个方法**——**于是**任何实现它的类型都得写这两个。 **于是**它是个「备份前后的回调接口」。

### `StorageInfo` 的三个字符串

**`Type`、`BucketName`、`Filename`**——**于是**「存储类型 / 桶名 / 文件名」。 **没有别的字段**。

### 那个 `runner.Interface`

**返回值是 `runner.Interface` 与 `error`**——**于是** `New` 造出来的是「能跑的东西」。 **于是**上层拿到它之后启动。


**`BackupInfo` 四个字段、`StorageInfo` 三个字段、`Hook` 两个方法**——**于是**这一节就这些。

**「`time.Time`」**——**于是**起止时间各一个。

**「内嵌 `*storage.StorageInfo`」**——**于是**它带一个指向存储信息的指针。

**「`Hook` 是 `interface`」**——**于是**它是一个回调接口。

**`StorageInfo` 三个字段都是字符串**——**于是**它只描述位置、不描述大小（大小在 `BackupInfo.Bytes`）。

**于是**「位置」与「大小」分在两个结构里。

**还有一点**：**`BackupInfo` 的两个时间字段是 `time.Time` 而不是时间戳整数**——**于是**它们是「时间点」对象。

**于是**「起止时间」直接拿来做比较。

**而 `Bytes` 是 `int64`**——**于是**它能表示很大的字节数。

**再看那个 `New` 的返回类型 `(r runner.Interface, err error)`**——**于是**它返回「一个能跑的对象加一个错误」。

**于是**如果两路都失败，`err` 非空。

**而 `initcontainer.New` 与 `sidecar.New` 都只收一个 `cfg`**——**于是**它们签名一致。

**`StorageInfo` 的 `Filename` 是一个字符串**——**于是**「文件名」就一个名字。

**而 bucket 文件名在 `BackupInfo` 里被提升**——**于是** `info.Filename` 能直接取。

**「`Bytes`」是 `int64` 而不是 `uint64`**——**于是**它是有符号的。

**这里还有两个东西**：**分派用的 `cfg` 与返回的 `runner`**——**它们不是「结构体的字段」、而是函数的输入输出**。

**于是**「数据结构」这一节分两块。

**现在回头看 `BackupInfo`**：**它的字段顺序是「起、止、存储信息、字节数」**——**于是**时间在前、大小在后。

**而 `StorageInfo` 的 `Type`、`BucketName`、`Filename` 三个字段都 `pub` 可访问（Go 里首字母大写）**——**于是**别包能读。

**于是**钩子能读这些字段。

**读完这一节**：**两个结构（`BackupInfo`、`StorageInfo`）与一个接口（`Hook`）**——**外加一个返回类型的说明。

**它们各自在 `observer` 与 `storage` 两个不同的包里**——**于是**跨包。

**`BackupInfo` 内嵌的是另一个包里的类型**——**于是**它跨越了包边界。

**那个 `runner.Interface` 也是一个接口**——**于是**两条路的返回都是它。

**于是**上层拿到的是接口、不是具体类型。
## 怎么实现的

### 为什么用 `switch` 而不是直接 if

**只有两个非空的 case**——**于是** `switch` 读起来直白、以后加模式也方便。 **于是**「加一个模式 = 加一个 case」。

### 为什么 `SIDECAR` 那个 case 空着

**它是「显式说明」**——**于是**读者知道 `SIDECAR` 不特殊处理。 **于是**它落到后面的 `return`。 **「于是」**：**空 case 不是 bug、是一个「故意不做什么」的分支。**

### 为什么 `default` 也空

**「未知的 `Mode` 也当 sidecar」**——**于是**不报错。 **本页不推断这是有意还是顺手**——**只说按代码字面它走兜底。**

### 为什么 `BeforeProcess` 返回 context、`AfterProcess` 不

**「之前」可能要往 ctx 里加超时、值之类**——**于是**它返回新 ctx。 **「之后」没有后续可影响**——**于是**只返 error。 **于是**两个签名不同。

### 为什么 `BackupInfo` 内嵌 `*StorageInfo`

**「一次备份」要报告「存到哪」**——**于是**把它内嵌、字段被提升。 **于是** `info.Type` 也能直接取。 **于是**少写一层 `info.StorageInfo.Type`。

### 本页不展开的

**`initcontainer.New` 与 `sidecar.New` 的实现**、**`observer` 在哪调 `Hook`**——**本页都没读。**


**这一节再说「数据结构那一节其实已经说了 `Hook` 的用途」**——**不过本页未读到调用点、所以只按签名说**。

**先把三条事实摆清楚**：**`BeforeProcess` 能改 ctx、`AfterProcess` 不能、两者都收 `*BackupInfo`**。

**于是**备份前后的处理不一样。

**再补充一下「`Hook` 是给谁实现的」**——**本页看到 `Hook` 接口在 `observer` 包里**——**于是**它是「observer 用得到的回调」。

**于是**`observer` 可能是调它们的那一方（本页未验证）。

**再看那个 `switch` 的写法**：**它把 `Mode` 先 `config.SidecarMode(...)` 转一下**——**于是**再和 `config.INITCONTAINER`、`config.SIDECAR` 比。

**于是**「`Mode` 是字符串、`SidecarMode` 是它的类型化版本」。

**本页不展开这两个常量的取值。**

**这两块代码（分派与 Hook）都没有「算法」**——**于是**这一节更像「按签名读语义」。

**分派是 `switch`**、**Hook 是 interface**——**它们都很直白。

**还有一个观察**：**`sidecard.go` 的 `New` 没做 `nil` 检查就用了 `cfg`**——**于是**传 `nil` 会崩（本页按字面，不推断调用方是否保证非空）。

**再说一遍那个 `default` 空分支**——**于是**「模式配错不会报错」是这一页最值得记住的一点。

**这一节再补一句**：**`sidecard.go` 里的 `import` 有四个**——**于是**它依赖 `runner`、`config`、`initcontainer`、`sidecar` 四样。
## 一次操作里数据怎么变

**`New(cfg)` 且 `Mode` 是 `INITCONTAINER`**：**→ `initcontainer.New(cfg)`** → 返回它的 runner 与 error。

**`New(cfg)` 且 `Mode` 是 `SIDECAR`**：**case 空 → 落到 `sidecar.New(cfg)`** → 返回它的 runner 与 error。

**`New(cfg)` 且 `Mode` 是别的值**：**default 空 → 同样落到 `sidecar.New(cfg)`** → 于是不报错、走 sidecar。

**Observer 走一次备份**：**先调 `BeforeProcess(ctx, info)`**——**它返回新的 `ctx` 和一个 `error`**（出错就中止）→ **做备份** → **再调 `AfterProcess(ctx, info)`**——**它只返回 `error`**。 **于是**「前处理可改上下文、后处理不行」。


**下面把分派与一次备份回调各走一遍。**

**先看分派**：**`New(cfg)` 看 `Mode`**——**是 `INITCONTAINER` 就 `initcontainer.New(cfg)`**；**否则（包括 `SIDECAR`）兜底到 `sidecar.New(cfg)`**。

**于是**「两条路都返回 `(runner.Interface, error)`」。

**再看 `observer` 那边的回调顺序**：**先 `BeforeProcess`（可改 ctx）→ 备份 → `AfterProcess`（只报错）**。

**于是**「前处理能注入上下文、后处理只收尾」。

**这是本页从两个签名读出来的**——**至于 `observer` 里具体怎么调的，本页没读。**

**再看一次「未知的 `Mode`」**：**它进 `default`（空）→ 落到 `sidecar.New`**——**于是**未知值也当 sidecar。

**于是**「就算配置写错了也能跑起来」——**本页只按代码字面这么说。**

**而 `INITCONTAINER` 之外的任何值**都走同一条路。

**下面再走一遍「`BackupInfo` 怎么被填」**——**不过 `observer` 怎么填它本页没读**。

**本页能确认的只有字段**：**起止时间、存储信息、字节数**。

**于是**「一次备份的结果」就记在这四样里。

**再看 `Hook` 的两个方法里「参数 `info`」**：**都是 `*BackupInfo`（指针）**——**于是**传给钩子的是一份引用。

**于是**钩子能读到起止时间与字节数。

**再看 `AfterProcess` 的返回**：**只有 `error`**——**于是**调用方看它判断成功失败。

**如果返回非 nil**——**于是**备份流程可能中止。

**本页不推断调用方怎么处理**。

**再看「`initcontainer` 那条路」**：**它直接返回 `initcontainer.New(cfg)`**——**于是**后面的 `sidecar.New(cfg)` 不会被执行。

**而走兜底时**——**于是**只执行那一句。

**于是**两条路互斥。

**再看 `BackupInfo` 里内嵌 `*StorageInfo` 的访问**：**直接 `info.BucketName` 就行**——**不用 `info.StorageInfo.BucketName`**。

**于是**字段被提升。

**但若那个指针为 nil**——**于是**访问会崩（Go 的指针语义）。

**再看那个钩子的调用里 `ctx` 的传递**：**`BeforeProcess` 返回的新 ctx 应当被后续用**——**于是**「前处理加的上下文生效」。

**本页不推断调用方是否真的会把返回值接住。**
## 关键取舍

- **顶层 `New` 只分派。** 不作别的；代价是「要看两个子包才知道细节」。
- **`switch` 只给 `INITCONTAINER` 一个非空 case。** 简单；代价是「未知值静默走兜底」。
- **`default` 不报错。** 宽容；代价是「配错模式也跑得起来」。
- **`BackupInfo` 内嵌 `*StorageInfo`。** 字段被提升；代价是「可能是 nil」。
- **`Bytes` 是 `int64`。** 能装大数；代价是「形状只按字面」。
- **`BeforeProcess` 返回 context。** 能改上下文；代价是「调用方要接住返回值」。
- **`AfterProcess` 只返回 error。** 简单；代价是「不能改上下文、也没什么要带回」。
- **`Hook` 是接口。** 能换实现；代价是「多一层抽象、也许多写点」


**让顶层 `New` 只做分派**——**于是**它短小清楚；**代价是**要看两个子包才知道细节。

**让 `BackupInfo` 内嵌 `*StorageInfo`**——**于是**字段被提升；**代价是**那一层指针可能是 nil。

**这一节的取舍是从签名反推的**——**本页没读实现、所以只按字面说**。

**`switch` 的两个空 case**——**于是**「默认」的分支集中在一个 `return` 上。

**把 `BeforeProcess` 与 `AfterProcess` 分开**——**于是**前后能做不同的事。

**把 `Mode` 转成 `SidecarMode` 再 `switch`**——**于是**类型安全。

**代价是**多一次转换。

**这里把 `Hook` 做成接口**——**于是**备份前后可以插不同实现。

**把分派与实现分开**——**于是**顶层只开关、子包各自实现。

**最后一个取舍**：**`sidecard.go` 不把两个子包的类型往上传**——**于是**对外只暴露 `runner.Interface`。

**于是**调用方不用知道内部是 initcontainer 还是 sidecar。
## 边界与常见误解

- **`SIDECAR` 那个 case 是空的。** 于是落兜底。
- **`default` 也是空的。** 未知的模式也同样走 `sidecar.New`。
- **`BackupInfo` 内嵌的是指针 `*storage.StorageInfo`。** 不是值。
- **`BeforeProcess` 返回新的 context。** `AfterProcess` 只返回 error。
- **`StorageInfo` 有三个字符串字段。** 就是 Type、BucketName 与 Filename 这三个。

- **`SIDECAR` 与 `default` 两个 case 都是空的。** 它们都落到兜底。
- **两条路都返回同样的类型。** runner.Interface 与 error。
- **`BackupInfo` 内嵌的是指针。** 所以它可能是 nil。
- **两个时间字段是 `time.Time`。** 不是整数。
- **回调顺序是先前处理后后处理。** 按签名说。
- **具体调用点在 observer，本页没读。** 所以只按签名说。
- **未知 Mode 走 sidecar。** 不报错。
- **`initcontainer.New` 与 `sidecar.New` 签名一致。** 都只收 cfg。
- **两边返回 `(runner, error)`。** 同一个形状。
- **`Filename` 是一个字符串。** 就一个名字。
- **`Bytes` 是有符号的 int64。** 不是无符号。
- **`BackupInfo` 怎么被填本页没读。** 只看字段。
- **两个钩子方法收的都是 `*BackupInfo`。** 是指针。
- **`cfg` 与 `runner` 是输入输出。** 不是字段。
- **`AfterProcess` 只返回 error。** 调用方看它成败。
- **钩子返回非 nil 时怎么办本页不推断。** 只看签名。
- **两条路是互斥的。** 先 return 的那条就不走后面。
- **`BackupInfo` 跨了包边界。** 内嵌的是 storage 包里的类型。**
- **`runner.Interface` 是一个接口。** 两条路都返回它。
- **指针为 nil 时访问会崩。** 这是 Go 的指针语义。
- **于是钩子里要先判断非 nil。** 按语言说。
- **前处理返回的新 ctx 要接住。** 才生效。
- **`BackupInfo` 的 `Bytes` 是有符号的。** 是 `int64` 而不是无符号类型。
## 源码落点

- [`New` 的分派与兜底](/D:/opensource-repos/vector/vald/pkg/agent/sidecar/usecase/sidecard.go#L22-L32)：`switch config.SidecarMode(cfg.AgentSidecar.Mode) { case config.INITCONTAINER: return initcontainer.New(cfg) case config.SIDECAR: default: } return sidecar.New(cfg)`。
- [`BackupInfo` 四字段](/D:/opensource-repos/vector/vald/pkg/agent/sidecar/service/observer/hook.go#L27-L32)：`StartTime time.Time`、`EndTime time.Time`、`*storage.StorageInfo`、`Bytes int64`。
- [`Hook` 接口的两个方法](/D:/opensource-repos/vector/vald/pkg/agent/sidecar/service/observer/hook.go#L34-L37)：`BeforeProcess(ctx context.Context, info *BackupInfo) (context.Context, error)`、`AfterProcess(ctx context.Context, info *BackupInfo) error`。
- [`StorageInfo` 三个字符串](/D:/opensource-repos/vector/vald/pkg/agent/sidecar/service/storage/info.go#L17-L21)：`Type`、`BucketName`、`Filename`。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)：`pkg/agent/sidecar/usecase/sidecard.go`、`service/observer/hook.go`、`service/storage/info.go`，本页所有符号的出处。
- [Go 语言规范：嵌入字段](https://go.dev/ref/spec#Struct_types)：本页只用它确认「嵌入字段的字段被提升」这条语义。

## 与主核 / AI 的关系

这一页是 Vald 的 sidecar 顶层入口：一个 `New` 按 `Mode` 分派到 `initcontainer` 或兜底到 `sidecar`（`SIDECAR` 与 `default` 两个 case 都空）；外加 `observer/hook.go` 的 `BackupInfo`（四个字段、内嵌一个指针）与 `Hook` 接口（前处理可改 ctx、后处理只报错），以及 `StorageInfo` 的三个字符串字段。需要记住三条边界——`default` 不报错而是走 sidecar、`BackupInfo` 内嵌的是指针、以及 `BeforeProcess` 与 `AfterProcess` 的返回值不同。
