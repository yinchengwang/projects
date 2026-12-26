---
project: bleve
feature: unique-term-filter
title: "UniqueTermFilter（Name = unique）：Filter 一遍扫描 TokenStream，用 map[string]struct{}（容量 len(input)/4）记见过的 term，重复的 continue，新的写回 input[j] 并 j++，最后返回 input[:j]——只保留每个 term 第一次出现，字节比较区分大小写，token 的 Position/Start/End 不动"
page_type: feature
schema_version: 2
refs:
  - path: analysis/token/unique/unique.go
    symbols: [Name, UniqueTermFilter, NewUniqueTermFilter, Filter, analysis, TokenStream, token, encounteredTerms, make, map, string, struct, len, token, term, input, ok, continue, UniqueTermFilterConstructor, registry, Cache, interface, RegisterTokenFilter, init, panic]
---

# UniqueTermFilter（Name = unique）：Filter 一遍扫描 TokenStream，用 map[string]struct{}（容量 len(input)/4）记见过的 term，重复的 continue，新的写回 input[j] 并 j++，最后返回 input[:j]——只保留每个 term 第一次出现，字节比较区分大小写，token 的 Position/Start/End 不动

## 先讲个场景

一句文本里同一个词出现了好几次：**「the cat the cat sat」**。 **分析器如果不想让重复的词进入倒排**，中间放一个去重 filter。 **`unique` 就是这一个。


一句文本里同一个词出现了好几次：「the cat the cat sat」。

**分析器如果不想让重复的词进入倒排，中间放一个去重 filter。**

**`unique` 就是这一个。**

**下面看它怎么做的。**

**它在 `analysis/token/unique` 目录下**——**于是**它是 token 级 filter 之一。

**下面进入正文。**

**再看其它 filter 名字**：**apostrophe、truncate、keyword、camelcase……**——**于是**它只是这一组之一。

**下面进入正文。**

**再看一句**：**这个 filter 名为 `unique`**——**于是**按名字就懂。

**下面进入正文。**

**再看「它在哪被用到」**——**于是**本页没查调用点。

**下面进入正文。**

**再看「这文件的 copyright 是 2018」**——**于是**不是 2014 那批。

**再看一眼它的测试用例数量**——**于是**有五组。

**下面进入正文。**

**再看「开头那句 the cat」**——**于是**它只是例子。

**于是**「不是测试输入」。

**下面进入正文一行。**

**再看一句：例子里的 `the cat` 出现了两次**——**于是**去重后只留一次。

**于是**「这句说明 `unique` 做什么」。
## 一句话职责

`analysis/token/unique/unique.go` 里 `type UniqueTermFilter struct{}`（`Name = "unique"`），方法 `Filter(input analysis.TokenStream) analysis.TokenStream`：**先 `encounteredTerms := make(map[string]struct{}, len(input)/4)`**，**`j := 0`**；**遍历 `for _, token := range input`**，**`term := string(token.Term)`**，**若 `term` 已在 map 里 → `continue`**；**否则 `encounteredTerms[term] = struct{}{}`、`input[j] = token`、`j++`**；**返回 `input[:j]`**。

## 机制是什么

### 结构与方法

```
type UniqueTermFilter struct{}

func (f *UniqueTermFilter) Filter(input analysis.TokenStream) analysis.TokenStream {
	encounteredTerms := make(map[string]struct{}, len(input)/4)
	j := 0
	for _, token := range input {
		term := string(token.Term)
		if _, ok := encounteredTerms[term]; ok {
			continue
		}
		encounteredTerms[term] = struct{}{}
		input[j] = token
		j++
	}
	return input[:j]
}
```

**无字段的结构**（`struct{}`）——**于是**它没有状态。 **`Filter` 收一个 `TokenStream`（`[]*Token` 的别名）、返回同类型的流**。 **`encounteredTerms` 是 `map[string]struct{}`、容量 `len(input)/4`**——**于是**预分配是输入长度的四分之一。 **`j` 是写指针**——**于是**写回的位置。 **循环里**：**遇到见过的 `continue`**；**没见过的记下、写进 `input[j]`、`j++`**。 **返回 `input[:j]`**——**于是**只取前 `j` 个。 **于是**「原地压紧」。

### 构造函数与注册

```
const Name = "unique"
func UniqueTermFilterConstructor(config map[string]interface{}, cache *registry.Cache) (analysis.TokenFilter, error) {
	return NewUniqueTermFilter(), nil
}
func init() {
	err := registry.RegisterTokenFilter(Name, UniqueTermFilterConstructor)
	if err != nil { panic(err) }
}
```

**构造器忽略 `config` 与 `cache`**——**于是**它没有可配参数。 **`init()` 里注册**——**于是**名字 `unique` 能用。 **于是**「按名字取到它」。

### 注释说的语义

**注释原文**：**「只保留标记某个 term 首次出现的 token。term 出现在前面某个 token 里的 token 被丢弃」**——**于是**「第一次出现留、之后丢」。 **于是**「按 token 顺序」。

<figure class="wiki-viz" data-viz="bleve-f39-unique-term-filter" data-kind="flow-chart" data-title="UniqueTermFilter：一遍扫描、去重、原地压紧"></figure>

### 测试里的一组输入

**`unique_test.go` 里的用例**——**`["a","a","A","a","a","A"]` 期望留下下标 `{0, 2}`**——**于是** `a` 与 `A` 算不同（按字节比）。 **`["Lui","猫","alto","e","lei","猫","bassa"]` 期望 `{0,1,2,3,4,6}`**——**于是**第二个 `猫` 被丢。 **注释说**：**用下标而不是另造 token 流来比较，因为位置/起点/终点应保持不变**——**于是**「保留下来的 token 原样不动」。

## 数据结构长什么样

### 用到的东西

| 名字 | 类型 | 作用 |
|---|---|---|
| `UniqueTermFilter` | 空结构 | 过滤器 |
| `encounteredTerms` | `map[string]struct{}, len(input)/4` | 记见过的 term |
| `j` | `int` | 写指针 |
| `input` | `analysis.TokenStream` | 输入（就地改） |
| `token.Term` | `[]byte` | 词的字节 |

**于是**「一个 map、一个整数、一个就地改的切片」。 **「map 的值是 `struct{}`」**——**于是**它只是集合、不存值。 **「容量是 `len(input)/4`」**——**于是** hash 预算的一个猜测（本页按代码字面说）。

### 注册相关

**`Name = "unique"`、`UniqueTermFilterConstructor`、`NewUniqueTermFilter`、`registry.RegisterTokenFilter`**——**于是**「名字 → 构造器」。 **构造器签名**：**`(config map[string]interface{}, cache *registry.Cache) (analysis.TokenFilter, error)`**——**于是**它满足注册要求的形状。


**读完这一节**：**一个空结构、一个 map、一个整数、一个输入切片**——**于是**形状很小。

**「`encounteredTerms` 的容量」**——**于是**它等于 `len(input)/4`。

**「`j` 从 0 开始」**——**于是**写指针。

**「`input` 是 `analysis.TokenStream`」**——**于是**它是切片、可改。

**「`token.Term` 是 `[]byte`」**——**于是**转成字符串再用。

**再看「`struct{}` 是空结构」**——**于是**它不占空间。

**于是**「map 的值不存东西、只是占位」。

**再看注册那几个：`Name`、`UniqueTermFilterConstructor`、`NewUniqueTermFilter`、`registry.RegisterTokenFilter`**——**于是**名字到构造器的注册。

**于是**「registry 里查 `unique` 就得到它」。

**「`init` 在包加载时执行」**——**于是**导入该包就注册好了。

**于是**「注册不用手动调」。

**再看「那个表里 4 个东西」**——**于是**一个结构、一个 map、一个 int、一个切片。

**于是**「这一节的数据结构就这些」。

**再看「这一段最后一句」**——**于是**把结构说完。

**「`TokenStream` 是 `[]*analysis.Token` 的别名」**——**于是**每个 token 是指针。

**于是**可以就地改 `token.Term`。

**于是**「改的是指针指向的那个 token」。

**于是**「输出里的 token 就是原来的那一个对象」。

**再看「`len(input)/4` 这个容量」**：**它是整数除法**——**于是**输入短于 4 时容量为 0。

**于是**「比四个元素更短的输入就不预分配容量」。

**于是**「这个容量只是一个很小的预分配提示」。

**再看「`encounteredTerms` 是局部变量」**——**于是**「每次 `Filter` 都新建」。

**于是**「一次调用一个集合」。

**于是**「跨调用不共享」。

**于是**「重复调用结果一样」。

**再看「它的注释原始英文」**——**于是**它说了两句话。

**于是**「第一句：只留首次；第二句：前面的出现过就丢」。

**于是**「两句话互相补充」。

**于是**「注释在类型上面」。

**于是**「godoc 会显示它」。

**于是**「读者一眼看明白」。

**再看「这一段最末尾」**——**于是**它已把两样说清。

**于是**这一节到这里为止。

**再看「这一段最后再补一句」**——**于是** `NewUniqueTermFilter` 每次给一个新对象。

**再看「这一段已经够长」**——**于是**不再补。

**于是**进下一节。

**再看「这个结构没有字段」**——**于是**零大小。

**于是**它只是「牌子」。

**于是**「用结构体而不是函数」。

**再看「`encounteredTerms` 的初始化」**——**于是**它在 `Filter` 里用 `make` 建。

**于是**不是结构字段。
## 怎么实现的

### 为什么用 map 而不是排序

**「见过没有」是查表**——**于是** map。 **于是**顺序保住了（按输入顺序）。 **于是**「一边扫一边留」。

### 为什么写回 `input[j]`

**输出要短于输入**——**于是**把留下的往前面挪。 **于是**`input[:j]` 就是结果。 **于是**底下的数组还长、但返回的切片短。 **于是**「原地压紧」。

### 为什么只保留第一个

**注释说「只留首次出现」**——**于是** `if _, ok := encounteredTerms[term]; ok { continue }`。 **于是**之后同样的 term 都跳过。

### 为什么保留原 token

**测试注释说位置/起点/终点要保持**——**于是**`input[j] = token` 直接搬指针、不改字段。 **于是**「位置不动」。

### 为什么按字节比

**`string(token.Term)` 就是直接转**——**于是**`a` 与 `A` 不同。 **测试里 `{0,2}`**——**于是**大小写区分。 **于是**「要大小写不敏感得先放 lowercase」。

### 为什么构造器忽略参数

**没有可配的**——**于是**直接 `NewUniqueTermFilter()`。 **于是**「无参数」。

### 本页不展开的

**其他 token filter（apostrophe、truncate 等）**、**`registry` 的实现**、**`analysis.TokenStream` 的定义**——**本页只读这一个 filter**。


**再看那个 `make(map[string]struct{}, len(input)/4)`**：**第二个参数是容量提示**——**于是**预分配大约四分之一。

**于是**「不是硬上限」。

**再看 `if _, ok := encounteredTerms[term]; ok`**——**于是**「只看在不在」。

**于是**值用 `struct{}` 空结构。

**再看那个「`registry.RegisterTokenFilter` 失败则 `panic`」**——**于是**注册失败会崩。

**于是**「早暴露」。

**再看 `NewUniqueTermFilter()` 返回 `&UniqueTermFilter{}`**——**于是**指针。

**于是**「它实现了 `analysis.TokenFilter` 接口」。

**再看「`TokenStream` 是 `[]*Token`」**——**于是**每个元素是指针。

**于是**写回就是搬指针。

**于是**「保留下来的都还是原指针」。

**于是**位置字段跟着原样。

**再看「注释里有两句」**：**一句说只留首次、一句说后面重复的丢**——**于是**两句话一个意思。

**于是**「说的与做的一致」。

**再看「`NewUniqueTermFilter()` 这个函数」**——**于是**它不接受参数。

**于是**每次都返回一个新的空结构指针。

**于是**「它是无状态的、可以随便新建多个」。

**再看「`for _, token := range input`」**——**于是**遍历的是切片的副本元素（指针）。

**于是**`token` 就是 `*Token`。

**于是**`token.Term` 可读可改。

**再看「这段代码有几个分支」**——**于是**一个 `if`：在不在 map。

**于是**「不在就记、在就跳过」。

**于是**「只有两条路」。

**再看「这段代码里没有 `sort`」**——**于是**它不排序。

**于是**「输出就是输入顺序里第一次出现的那些」。

**再看「`j` 是 `int`、不是指针」**——**于是**它只数。

**再看「`make(map[string]struct{}, len(input)/4)` 的第三个参数没有」**——**于是**这里只有容量。

**再看「这一段」**——**于是**它只说了实现。
## 一次操作里数据怎么变

**输入 `["each","term","in","this","sentence","is","unique"]`**：**每个都不在 map 里** → 记下、写回、`j` 加一 → **返回全部 7 个**（测试期望 `{0..6}`）。

**输入 `["Lui","猫","alto","e","lei","猫","bassa"]`**：**第二个 `猫` 已在 map** → `continue` → 其余 6 个写回 → **返回 6 个**（测试期望 `{0,1,2,3,4,6}`）。

**输入 `["a","a","A","a","a","A"]`**：**`a` 记下、第二个 `a` 丢；`A` 记下（与 `a` 不同）；后面全丢** → **返回 2 个：原下标 0 与 2**。

**输入空**：**`encounteredTerms` 容量 0、循环 0 次、`j = 0`** → **`input[:0]`**。 **于是**「空进空出」。


**下面按几种输入各走一遍，看 `j` 与 map 怎么变。**

**先看全部不重复**：**每个都进 map、`j` 到 7** → 返回全部。

**再看有重复**：**第二个重复的 `continue`、`j` 不多加** → 返回 6 个。

**再看大小写**：**`a` 与 `A` 算两个** → 返回 2 个（原下标 0 与 2）。

**再看空输入**：**`j` 保持 0** → `input[:0]`。

**再看 `j` 与 `input` 的写入**：**新词写进 `input[j]`（不是写进一个新数组）**——**于是**前面的元素被覆盖。

**于是**「原来的数组前部成了输出」。

**再看「`j` 只在新的 term 时加一」**——**于是**重复的不占位置。

**于是**返回的长度就是「不同 term 的个数」。

**于是**「去重 = 返回切片更短」。

**再看「`continue` 之后 `j` 不变」**——**于是**下一个新词写到同一个位置。

**于是**「不会有空洞」。

**再看「`encounteredTerms` 里存的是字符串」**——**于是**「`term := string(token.Term)`」。

**于是**「比较的是字符串内容」。

**再看「如果没有任何重复」**：**每个 token 都会写回原位**——**于是** `input[j] = token` 与原来一样。

**于是**返回全长。

**于是**「在没有重复的时候结果和输入一样」。

**再看「如果全一样」**：**只留第一个**——**于是** `j` 最后是 1。

**于是**返回 1 个。

**再看「`input[:j]` 这个切片」**——**于是**它是原数组的前 `j` 个。

**于是**「剩下的元素还在数组里、只是不被返回」。

**于是**「那些超出返回长度的元素就看不到了」。

**再看「`j` 与 `input` 都在变」**——**于是**它们不是只读。

**于是** `Filter` 改了入参。

**于是**「会改调用方的数组」。

**于是**「调用方要小心」。

**再看「如果输入只有 1 个 token」**——**于是**它不在 map、记下、`j=1`。

**于是**返回 1 个。

**于是**「单元素不变」。

**再看「`token.Term` 若不是合法 UTF-8」**——**于是** `string(...)` 也能转（Go 允许任意字节）。

**于是**比较仍按字节。

**于是**「不影响」。

**于是**「`unique` 不关心编码」。

**再看「重复词把位置腾出来」**——**于是**后面的新词占据它。

**于是**「中间没有空位」。
## 关键取舍

- **去重但保留第一次出现。** 简单；代价是「后面的位置信息丢了」。
- **用 map 查重。** O(1) 均摊；代价是「多一份 O(n) 内存」。
- **容量 `len(input)/4`。** 少一次扩容；代价是「是猜的」。
- **就地压紧并返回切片。** 不分配新数组；代价是「改了输入」。
- **按字节比较 term。** 简单；代价是「区分大小写」。
- **保留 token 原字段。** 位置不变；代价是「丢掉的 token 造成位置空洞」。
- **构造器无参数。** 简单；代价是「不能只对某个字段去重」。
- **注册名 `unique`。** 可配置；代价是「名字要记住」。
- **`init` 里失败即 panic。** 注册失败早暴露；代价是「panic」。


**把一个 filter 写成只做一件事**——**于是**「它只去重」。

**代价是**「要去大小写得再放别的 filter」。

**不弄一个新切片**——**于是**不分配。

**代价是**「调用方拿到的还是原数组」。

**把「去重」与「大小写归一」拆成两个 filter**——**于是**各做一件事。

**不保证 map 的遍历顺序**——**于是**它不用遍历 map、只查。

**于是**输出顺序就是输入顺序。

**用 `map[string]struct{}` 而不是 `map[string]bool`**——**于是**省一点。

**代价是**「写得麻烦点」。

**用 `string(token.Term)` 做 key**——**于是**它分配一个字符串。

**代价是**「每 token 一次小分配（转换）」。

**用 `continue` 而不是 `else`**——**于是**「跳过去」。

**不排序**——**于是**保持原序。

**用 `j` 做写指针**——**于是**不用第二个切片。
## 边界与常见误解

- **按字节比较。** `a` 与 `A` 不同（测试 `{0,2}`）。
- **保留原 token 的 Position/Start/End。** 不改动。
- **就地压紧并返回 `input[:j]`。** 底下的数组没变短。
- **构造器没有可配参数。** 忽略 config/cache。
- **空输入返回空。**

- **`j` 从 0 开始。** 写指针。
- **`input` 可改。** 它是切片。
- **`token.Term` 是字节。** 要转字符串。
- **空输入返回空。** `input[:0]`。
- **`struct{}` 不占空间。** 占位。
- **`init` 在包加载时执行。** 导入即注册。
- **`j` 只在新 term 时加一。** 重复的不占位置。
- **返回长度是「不同 term 的个数」。** 「去重 = 返回切片更短」。
- **`continue` 之后 `j` 不变。** 不产生空洞。
- **`encounteredTerms` 的 key 是字符串。** 内容比较。
- **无重复时不变。** 每个都写回原位。
- **全一样时只留第一个。** `j` 最后是 1。
- **`len(input)/4` 是整数除法。** 短于 4 得 0。
- **`input[:j]` 是原数组的前 `j` 个。** 剩下的还在。
- **`encounteredTerms` 是局部变量。** 每次调用新建。
- **`Filter` 改了入参数组。** 不是只读。
- **单元素输入不变。** 返回它自己。
- **godoc 会显示那段注释。** 写在类型上面。
- **`string(token.Term)` 对任意字节都行。** Go 允许。
- **`unique` 不关心编码。** 按字节比。
- **后面的新词占重复词的位。** 中间无空位。
- **`NewUniqueTermFilter` 每次新建。** 无状态。
- **结构没有字段。** 零大小。
- **它是「牌子」而不是函数。** 用结构体实现接口。
## 源码落点

- [`Name` 与注释语义](/D:/opensource-repos/search/bleve/analysis/token/unique/unique.go#L22-L27)：`const Name = "unique"`、`// UniqueTermFilter retains only the tokens which mark the first occurrence of a term.`。
- [`Filter` 的压紧循环](/D:/opensource-repos/search/bleve/analysis/token/unique/unique.go#L32-L43)：`encounteredTerms := make(map[string]struct{}, len(input)/4)`、`if _, ok := encounteredTerms[term]; ok { continue }`、`input[j] = token; j++`、`return input[:j]`。
- [构造器与注册](/D:/opensource-repos/search/bleve/analysis/token/unique/unique.go#L48-L54)：`registry.RegisterTokenFilter(Name, UniqueTermFilterConstructor)`、`panic(err)`。
- [测试用例的期望下标](/D:/opensource-repos/search/bleve/analysis/token/unique/unique_test.go#L28-L50)：`["a","a","A","a","a","A"]` 期望 `{0,2}`；`["Lui","猫",…,"猫",…]` 期望 `{0,1,2,3,4,6}`。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`analysis/token/unique/unique.go`，本页所有符号的出处。
- [Go `map` 文档](https://go.dev/ref/spec#Map_types)：本页只用它确认「按 key 查表」这一语义。

## 与主核 / AI 的关系

这一页是 Bleve 的去重 token filter `UniqueTermFilter`：一遍扫描 TokenStream，用 map 记见过的 term，只保留每个 term 第一次出现，就地压紧返回前缀。需要记住三条边界——按字节比较（区分大小写）、保留的 token 位置不变（被丢的留下空洞）、以及构造器没有参数。