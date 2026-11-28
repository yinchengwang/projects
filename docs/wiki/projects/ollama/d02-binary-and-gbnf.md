---
project: ollama
feature: binary-and-gbnf
title: 二进制定位与 GBNF
page_type: feature
schema_version: 1
refs:
  - path: llm/llama_binary.go
    symbols: [llamaCppBinarySearch]
  - path: llm/gbnf.go
    symbols: [closingAutomaton]
---
## 一句话职责

两件看起来不相干但同属「基础设施」的事：找到 llama.cpp 的可执行文件在哪，以及把 JSON schema 翻译成 GBNF 语法约束。

## 机制是什么

**第一件事是「llama-server 在哪」。**

**ollama 要启动 llama-server 这个外部进程**，**所以得先找到它的可执行文件**。**而「在哪」这个问题在不同平台、不同安装方式下都不一样**：

- **macOS 的 tarball**：**辅助二进制与 ollama 主程序放在一起**；
- **macOS 的 .app 包**：**放在 `lib/ollama` 下**；
- **标准 CMake 安装**：**ollama 在 `bin/`，辅助程序在 `../lib/ollama/`**；
- **Linux 包**：**同样是 `bin/` 与 `../lib/ollama/`**；
- **Windows**：**exe 在 `lib/ollama/` 下**；
- **开发时**：**就在当前工作目录旁边**。

**「同名的辅助程序在六种布局里位置都不同」是打包分发系统的经典麻烦**。

**第二件事是「GBNF 语法」。**

**GBNF 是 llama.cpp 的语法约束格式**——**用它可以强制模型输出符合某个语法**（JSON、SQL 等）。

**但用户通常写的是 JSON Schema**，**不是 GBNF**。**所以需要一层翻译**。

**而这个翻译不是平凡的**——**JSON Schema 与 GBNF 的表达能力不同**：

- **JSON Schema 能表达「枚举值」「数值范围」「正则模式」「字段依赖」**；
- **GBNF 只能表达「语法结构」**——**枚举可以映射成多个分支，范围要近似，正则要转成文法**。

**这个「近似」是本组最值得讨论的技术点**。

## 怎么实现的

**`llamaCppBinarySearch` 是「搜索上下文」**：

```go
type llamaCppBinarySearch struct {
    libOllamaPath string
    executable    string
    workingDir    string
    goos          string
    goarch        string
}
```

**五个字段各自的作用**：

- **`libOllamaPath`**：**ollama 自己的安装目录**——**辅助程序通常与它同级**；
- **`executable`**：**当前 ollama 可执行文件的位置**；
- **`workingDir`**：**当前工作目录**——**开发时二进制就在旁边**；
- **`goos` / `goarch`**：**平台与架构**——**决定文件名后缀与候选目录**。

**「`goos` / `goarch` 是结构体字段而不是直接用 `runtime.GOOS`」是一个关键设计**——**因为这让搜索逻辑可以被测试**：**测试时可以传入假的平台值，验证不同平台的路径布局**。**「把运行时常量变成可注入的参数」是让平台相关代码可测的标准手法**。

**`defaultLlamaCppBinarySearch()` 从运行时填充这些字段**：

```go
func defaultLlamaCppBinarySearch() llamaCppBinarySearch {
    executable, _ := os.Executable()
    if executable != "" {
        if eval, err := filepath.EvalSymlinks(executable); err == nil {
            executable = eval
        }
    }
    workingDir, _ := os.Getwd()
    return llamaCppBinarySearch{...}
}
```

**「`filepath.EvalSymlinks` 解析符号链接」**——**这解决的是「ollama 是个软链到真正的二进制」的情况**。**不解析的话，找到的路径是软链所在目录，而辅助程序在真正二进制的旁边**。

**「`llamaCppBinaryCandidates` 生成候选路径列表」**——**它是一个「按平台布局枚举目录」的函数**：

```go
addPackagedLayoutDirs := func(base string) {
    switch goos {
    case "darwin":
        // macOS tarballs and apps colocate llama.cpp helpers with ollama.
        add(base)
        // Per-architecture local dist output keeps helpers under lib/ollama.
        add(filepath.Join(base, "lib", "ollama"))
        // Standard CMake installs put ollama in bin/ and helpers in ../lib/ollama/.
        add(filepath.Join(base, "..", "lib", "ollama"))
    case "linux":
        ...
```

**注释写得很清楚**——**每种布局都有注释说明「为什么是这样」**。

**「候选列表 + 去重」的做法值得注意**：

```go
seen := map[string]bool{}
var candidates []string
add := func(dir string) {
    if dir == "" { return }
    path := filepath.Clean(filepath.Join(dir, suffix))
    if !seen[path] {
        seen[path] = true
        candidates = append(candidates, path)
    }
}
```

**「`filepath.Clean` 先规范化再去重」**——**因为 `base/lib/ollama` 与 `base/./lib/ollama` 规范化后相同**。**「先规范化再比较」是路径去重的必要步骤**。

**「`findLlamaCppBinary` 返回 `(路径, 全部候选, 错误)`」**——**返回候选列表而不只是错误**，**是为了在失败时能告诉用户「我在这些地方都找过了」**。**这是很好的错误信息设计**。

**`llamaCppBinaryName(name, goos)` 生成带平台后缀的文件名**——**Windows 是 `.exe`，其他平台没有后缀**。

**`llm/gbnf.go` 只有 180 行**，**核心是 `closingAutomaton`**——**「闭合自动机」**。

**「闭合自动机」是编译原理里的概念**：**一个状态机，如果从某个状态出发、沿着任意符号序列走，最终都能到达一个「接受状态」，那它就是「闭合的」**。

**在 GBNF 里的用途**：**「一个规则引用了另一个规则，那个规则必须能终结」**——**如果规则 A 引用规则 B，而 B 可以无限递归下去，那生成的文法就可能永远匹配不完**（**比如 `expr ::= "(" expr ")" | "x"` 这种是合法的，而 `expr ::= expr` 就不合法**）。

**「检查闭合性」是为了保证「生成的语法不会导致模型无限生成」**——**这是一个正确性检查，不只是优化**。

## 关键取舍

**源码事实：** `llm/llama_binary.go` 共 162 行；`llamaCppBinarySearch` 含 `libOllamaPath` / `executable` / `workingDir` / `goos` / `goarch`；`defaultLlamaCppBinarySearch()` 用 `os.Executable()` + `filepath.EvalSymlinks` 与 `os.Getwd()` 填充；`findLlamaCppBinary(name, search)` 返回 `(string, []string, error)`；`llamaCppBinaryCandidates` 按 `darwin` / `linux` 等分支枚举布局目录，用 `seen map[string]bool` 去重并先 `filepath.Clean`。

**源码事实：** `llm/gbnf.go` 共 180 行，含 `closingAutomaton`。

**架构推论：** 「把运行时常量变成可注入字段」是**「让平台相关代码可测」**的关键。**如果 `goos` 直接调 `runtime.GOOS`，那么「在 macOS 上的布局逻辑」只能在 macOS 上测**。**ollama 的做法让它能在任何平台上测所有布局**。

**架构推论：** 「返回候选列表而不只是错误」是**「失败时的诊断价值」**。**「找不到二进制」这类错误如果没有候选列表，用户完全不知道该往哪放文件**。**这与主核的「配置错误要报出『当前值与期望范围』」是同一纪律**。

**架构推论：** 「先规范化再去重」是**「比较前要统一表示」**的通则。**这与主核的「路径要规范化后再比较」一致**——**PG 的 `canonicalize_path` 就是为此存在的**。

**架构推论：** 「闭合性检查保证生成会终止」是**「生成的产物要满足『不会无限』这个性质」**。**这与编译器的「生成代码要能终止」是同一类要求**。**主核若要生成查询计划或代码，同样要保证终止性**。

**架构推论：** 「JSON Schema → GBNF 是近似转换」揭示了**「两种表达能力的差距要用降级处理」**。**JSON Schema 的「数值范围」「正则」在 GBNF 里只能近似**——**这是所有「把强类型约束翻译成弱类型约束」的必然损失**。**主核从 SQL 翻译到执行计划时也有同类问题**（**比如 `LIKE` 的模式匹配无法用索引，只能退化到顺序扫描**）。

对 agent 工程最直接的价值有五条。其一，**「把运行时常量变成可注入字段」**：agent 的平台相关逻辑要能测试。其二，**「失败时返回候选列表」**：agent 的「找不到某文件」类错误要给出可操作的信息。其三，**「路径先规范化再比较」**：agent 的路径去重与比较要先规范化。其四，**「生成的产物要保证终止」**：agent 生成提示词或代码时要检查终止性。其五，**「强约束到弱约束的翻译必然降级」**：agent 的 JSON Schema 到语法约束要接受近似并说明。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `llm/llama_binary.go` | `llamaCppBinarySearch` | 搜索上下文（可注入的平台与路径） |
| `llm/llama_binary.go` | `defaultLlamaCppBinarySearch` | 从运行时填充搜索上下文 |
| `llm/llama_binary.go` | `findLlamaCppBinary` | 按候选列表查找，返回路径与全部候选 |
| `llm/llama_binary.go` | `llamaCppBinaryCandidates` | 按平台布局枚举候选目录并去重 |
| `llm/gbnf.go` | `closingAutomaton` | GBNF 文法的闭合性检查（保证生成终止） |

## 参考

- [ollama 源码仓库](https://github.com/ollama/ollama)
- [ollama 源码：llm/llama_binary.go](https://github.com/ollama/ollama/blob/main/llm/llama_binary.go)
- [ollama 源码：llm/gbnf.go](https://github.com/ollama/ollama/blob/main/llm/gbnf.go)
- [llama.cpp 的 GBNF 语法说明](https://github.com/ggml-org/llama.cpp/tree/master/grammars)

## 与主核 / AI 的关系

ollama 的二进制定位与 GBNF 层和主核（多模态数据库内核）在两个问题上分别同构：**「程序怎么找到它需要的资源」**与**「强约束翻译成弱约束时的降级」**。

**「按平台布局枚举候选目录」在主核里有精确对应：PostgreSQL 的扩展与共享库搜索路径。** **PG 的 `dynamic_library_path` 与 `extension_control` 让扩展从多个目录被找到**——**而每个平台的默认路径不同**（**Windows 用 `dll`、Unix 用 `so`**）。**ollama 的 `llamaCppBinaryCandidates` 是同一形态**——**「同一个东西在不同平台装在不同位置」**。

**「把运行时常量变成可注入字段」在主核里有精确对应：`pg_config` 的编译期常量。** **PG 的 `configure` 把大量路径与开关写进 `pg_config.h`**，**但同时提供 `--configure` 的输出让构建系统能查到**。**ollama 的 `llamaCppBinarySearch` 是「把『运行才知道』的东西结构化以便注入」**。

**「先规范化再去重」在主核里有教科书级对应：`canonicalize_path`。** **PostgreSQL 的 `canonicalize_path()` 专门处理「路径里有 `.`、`..`、重复斜杠」的情况**，**然后才能正确比较两个路径是否指向同一文件**。**ollama 的 `filepath.Clean` 是同一函数的 Go 版本**。

**「失败时返回候选列表」在主核里对应 `pg_config` 的报错风格与 `find_my_exec`。** **PG 的 `find_my_exec` 找不到自己的可执行文件时，会把「我试了哪些路径」都列出来**——**这在源码安装场景下极有价值**。

**「GBNF 闭合性检查保证生成终止」在主核里有一个非常有趣的对应：PostgreSQL 的递归查询终止保证。** **PG 的 `WITH RECURSIVE` 允许无限递归**（理论上），**但实际会因资源耗尽而终止**——**而 PG 有 `statement_timeout` 来兜底**。**ollama 的闭合性检查是「在语法层面就排除不终止的可能」**——**这比「运行时超时兜底」更根本**。

**「JSON Schema → GBNF 是近似转换」在主核里对应 SQL 语义降级到执行计划的全过程**——**而且有三个精确的同类**：

1. **`LIKE 'abc%'` 能用索引，`LIKE '%abc'` 不能**——**约束从「可索引」降级为「只能顺序扫描」**；
2. **`IS NOT DISTINCT FROM` 能用部分索引，普通 `=` 不能**——**约束从「通用」降级为「特定形态」**；
3. **JSON Schema 的「数值范围」在 GBNF 里只能近似**——**约束从「精确」降级为「近似」**。

**这三种降级在主核里的处理方式完全一致**：**「优化器在代价估算里反映出这个降级」**。**PostgreSQL 的估算成本会因为用不上索引而变高**，**于是优化器可能宁可走别的路**。

**而有一处主核明显更严谨：「降级的幅度要被报告出来」。** **`EXPLAIN` 会明确显示「用了 Seq Scan 而不是 Index Scan」**——**用户能看到「我的约束没被用上」**。**ollama 的 JSON Schema → GBNF 转换则可能静默地丢掉某些约束**（**比如正则只转成近似**）。

**「生成产物要保证终止性」在主核里还有另一个对应：表达式深度限制。** **PostgreSQL 有 `max_stack_depth` 防止深层递归表达式导致栈溢出**——**「递归要有上限」是所有解释器与编译器的共同纪律**。

对 agent 工程最直接的价值有五条。其一，**「同一资源在不同平台位置不同」**：agent 的依赖查找要枚举多种布局。其二，**「运行时常量要可注入才能测」**：agent 的平台分支逻辑要能测试。其三，**「失败时列出试过的路径」**：agent 的「找不到文件」错误要可操作。其四，**「强约束到弱约束的降级要被报告」**：agent 的 JSON Schema 转语法约束时，被近似的部分要说清楚。其五，**「生成产物要保证终止」**：agent 生成提示词或代码时要检查终止性，并对无限递归设上限。
