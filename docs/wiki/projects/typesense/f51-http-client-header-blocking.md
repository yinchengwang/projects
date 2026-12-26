---
project: typesense
feature: http-client-header-blocking
title: "Typesense 的 HttpClient 头：私有构造 + 删掉拷贝赋值、靠 get_instance() 取单例；两个静态字段 api_key 与 ca_cert_path；一组 curl 回调（同步写、异步写、异步完成、发送回调）；五个动作 get/delete/post/put/patch_response——参数是 url、body、response 与 res_headers，返回 long 状态码，默认超时 4000 毫秒（delete 是 120000 毫秒）；另有 post_response_async 与 init、perform_curl、extract_response_headers 等私有静态"
page_type: feature
schema_version: 2
refs:
  - path: include/http_client.h
    symbols: [HttpClient, api_key, ca_cert_path, curl_write, curl_write_async, curl_write_async_done, init_curl, init_curl_async, curl_req_send_callback, perform_curl, get_instance, init, get_response, delete_response, post_response, post_response_async, put_response, patch_response, extract_response_headers, CURL, curl_slist, deferred_req_res_t, HttpServer, http_req, http_res, std, string, map, timeout_ms]
---

# Typesense 的 HttpClient 头：私有构造 + 删掉拷贝赋值、靠 get_instance() 取单例；两个静态字段 api_key 与 ca_cert_path；一组 curl 回调（同步写、异步写、异步完成、发送回调）；五个动作 get/delete/post/put/patch_response——参数是 url、body、response 与 res_headers，返回 long 状态码，默认超时 4000 毫秒（delete 是 120000 毫秒）；另有 post_response_async 与 init、perform_curl、extract_response_headers 等私有静态

## 先讲个场景

Typesense 有时要以**客户端**身份发 HTTP 请求（调用另一个服务）。 **它只需要一个「够用就好」的阻塞客户端**——**于是有 `HttpClient` 这个类：大部分是静态方法、调用者拿不到它的实例。** 头文件的注释直白：「这是一个很原始的阻塞客户端，只为 Typesense 特定的用途」。


Typesense 有时要以客户端身份发 HTTP 请求，调用另一个服务。

**它只需要一个「够用就好」的阻塞客户端**——**于是有 `HttpClient` 这个类：大部分是静态方法、调用者拿不到它的实例。**

**头文件的注释说**：「这是一个很原始的阻塞客户端，只为 Typesense 特定的用途」。

**下面看这个头的四块：单例、静态字段、curl 回调、五个动作。**

**一句话**：**这是一个「用静态方法」而非「造对象」的 HTTP 客户端。**

**再补一点**：**这个头 `#include` 了三个头**——**curl/curl.h、http_data.h、http_server.h**。

**于是**它和「服务器」那边也是有关系的（`HttpServer*` 出现在异步签名里）。

**它为什么在这里**：**因为 Typesense 的某些流程要回调别的 HTTP 服务。**

**于是**需要一个客户端。
## 一句话职责

`HttpClient` 是一个**只有静态可用**的类：**构造私有**（`HttpClient() = default;` 在 `private` 段）、**拷贝构造与赋值被 `delete`**、**通过 `static HttpClient& get_instance()` 取一个函数内静态单例**。 **五个动作**（`get_response`、`delete_response`、`post_response`、`put_response`、`patch_response`）是 `static`，**参数**是 URL、body（除 get/delete 外）、`std::string& response`、`std::map<std::string,std::string>& res_headers` 与 `long timeout_ms`，**返回 `long`**。 **另有 `post_response_async`**（收 `http_req`、`http_res` 的共享指针与 `HttpServer*`）。 **剩下是私有的 curl 回调与辅助**。

## 机制是什么

### 私有构造与单例

```
private:
    HttpClient() = default;
    ~HttpClient() = default;
public:
    static HttpClient & get_instance() {
        static HttpClient instance;
        return instance;
    }
    HttpClient(HttpClient const&) = delete;
    void operator=(HttpClient const&) = delete;
```

**构造函数写在 `private` 段**——**于是**外面 `HttpClient x;` 编不过。 **`get_instance()` 里有一个 `static HttpClient instance;`**——**于是**它只在第一次调用时构造、之后返回同一个。 **拷贝构造与赋值都 `= delete`**——**于是**不能复制。 **于是**「单例」这件事由语言机制保证。

### 两个静态字段

```
static std::string api_key;
static std::string ca_cert_path;
```

**`api_key` 是 API 密钥、`ca_cert_path` 是 CA 证书路径**——**于是**它们属于整个类、不属于实例。 **于是**「所有请求共用同一份凭证」。

### 一组 curl 回调

**同步**：`static size_t curl_write(char *contents, size_t size, size_t nmemb, std::string *s)`——**把 libcurl 给的数据写进一个 `std::string`**。 **异步**：`curl_write_async(..., void* context)` 与 `curl_write_async_done(void* context, curl_socket_t item)`。 **首包**：`curl_req_send_callback(..., void *userdata)`。

**于是**这些是私有的 `static size_t` 函数——**libcurl 的写回调签名**。

### 初始化与执行

```
static CURL* init_curl(const std::string& url, std::string& response);
static CURL* init_curl_async(const std::string& url, deferred_req_res_t* req_res, curl_slist*& chunk);
static long perform_curl(CURL *curl, std::map<std::string, std::string>& res_headers);
```

**`init_curl` 收 URL 与一个响应串**——**于是**它返回一个「配好的 CURL 句柄」。 **`perform_curl` 收句柄与结果头表、返回 `long`**——**于是**它执行并把状态码带回来。 **`extract_response_headers(CURL* curl, std::map<…> &res_headers)`**——**于是**把头部取出来。

### 五个动作的签名

**`get_response(url, response, res_headers, timeout_ms=4000)`**：**没有 body**。 **`delete_response(…, timeout_ms=120000)`**：**没有 body、默认超时是两分钟**。 **`post_response(url, body, response, res_headers, timeout_ms=4000)`**（也有 `put_response` 与 `patch_response` 同形）。 **`post_response_async(url, request, response, server)`**：**收三个共享指针与一个 `HttpServer*`**。 **于是**「同步的是五个体量小的静态函数、异步的有一个」。 **返回值一律 `long`**——**于是**它是「某个状态码」，**本页不展开具体编码。**

<figure class="wiki-viz" data-viz="typesense-f51-http-client" data-kind="flow-chart" data-title="HttpClient：一个私有构造、静态方法为主的阻塞客户端"></figure>

<figure class="wiki-viz" data-viz="typesense-f51-http-client-visibility" data-kind="matrix-grid" data-title="HttpClient 的可见性与调用约定"></figure>

## 数据结构长什么样

### 类本身没有实例字段

**只有两个 `static` 成员**——**于是**实例（那一个）是空的。 **于是**所有状态都在静态上。 **「两个静态字符串可能被 `init` 赋值」**——**于是**它们是「全局配置」。 **`init(const std::string & api_key)` 是 `public` 的非静态成员**——**于是**它被调在那个单例上。

### 头里用到的类型

**`CURL`、`curl_slist`、`curl_socket_t`**——**来自 `curl/curl.h`**。 **`http_req`、`http_res`、`deferred_req_res_t`**——**来自 `http_data.h` 或别处**。 **`HttpServer`**——**来自 `http_server.h`**。 **于是**这个头在 `#include` 了一个 curl 头与两个自家头。

### `std::map<std::string, std::string>& res_headers`

**一个「头部名 → 值」的有序映射**——**于是**响应头被收集成 map。 **于是**调用方能按名字查某个响应头。

### 宏与守卫

**开头 `#pragma once`**——**于是**头只包含一次。 **于是**没传统的 `#ifndef` 守卫。


**这个类没有实例字段**——**于是**它的那一个实例是空的。

**两个 `static std::string`**——**于是**它们是「类级」的配置。

**头里出现的 `CURL`、`curl_slist`、`curl_socket_t`**——**于是**它直接依赖 libcurl 的类型。

**黑色两个当事的 `std::map<std::string,std::string>`**——**于是**响应头按名字存。**

**还有 `timeout_ms` 那个默认值**——**它是参数默认值、不是字段。**

**还有两个宏头**：**`#pragma once` 与 `#include <curl/curl.h>` 等**。

**于是**这个头只有类型声明、没有内联的实现体（除了 `get_instance`）。

**还有四个私有静态辅助函数的返回类型**——**`curl_write` 与两个 async 回调返回 `size_t`**（libcurl 回调要求的）。

**于是**这些函数就是 libcurl 写回调的约定签名。

**读完这一节，要记住的是**：**这个头里没有「普通的对象结构」**——**只有静态字段与静态函数**。

**那两个静态字段都是 `std::string`**——**于是**它们存的是文本。

**那个 `deferred_req_res_t` 类型在 `init_curl_async` 的参数里**——**于是**异步初始化要一个「延迟的请求/响应」指针。

**那个 `curl_slist*& chunk` 是一个「指针的引用」**——**于是**它可能往外写一个列表。

**而 `http_req` 与 `http_res` 是两个共享指针**——**于是**它们被引用计数管着。

**还有一个词 `std::string` 反复出现**——**于是**这个头的参数与字段里字符串是最常见的类型。

**`timeout_ms` 的默认值 `4000` 与 `120000`**——**于是**数字也是类型的一部分。

**一个 `long` 返回值**——**于是**状态码用一个整数带回来。

**再看一眼 `private:` 那一节的成员**：**三个回调、两个 init、一个 perform、一个 extract、两个静态字段、一个私有构造与析构**。

**于是**它们全在 `private` 下、外面看不到。

**而 `public:` 下有 `get_instance`、两个 `= delete`、`init`、五个动作与一个异步动作。**

**这两节把成员的可见性都列了出来**——**于是**能看出哪些是内部用的。

**于是**「私有实现、公开接口」这个结构很清楚。
## 怎么实现的

### 为什么「构造函数私有 + 静态方法」

**只想要一组「无状态的静态入口」**——**于是**外面不造对象、直接调 `HttpClient::get_response(...)`。 **于是**单例只是给 `init(api_key)` 这种「要记住配置」的方法用的。

### 为什么 `delete` 拷贝

**单例不该被复制**——**于是**复制构造与赋值都删掉。 **于是**「唯一实例」不会被人 `auto b = a;` 弄出第二个。

### 为什么 `get_response` 没有 body

**GET 请求不带请求体**——**于是**签名里没有 `body` 参数。 **于是** DELETE 同理——**本页只按签名说。**

### 为什么默认超时 delete 更长

**删除可能要等更久**——**于是**它的默认 `timeout_ms` 是 120000 而不是 4000。 **于是**「删东西给两分钟」。

### 为什么有 `post_response_async`

**有些场景要异步**——**于是**多一个版本、收 `http_req`/`http_res` 的共享指针与一个 `HttpServer*`。 **于是**「同步与异步两个家族」。

### 本页不展开的

**`http_client.cpp` 里 263 行的实现**、**各 `long` 状态码的含义**——**本页都没读。**


**先说单例的三条约束**：**构造私有、拷贝删掉、`get_instance` 返回函数内静态的引用**——**于是**只有一份。

**再说为什么静态方法多**——**于是**调用方不必先拿实例。

**再说 `init`**：**它收一个 `api_key`**——**于是**该是给静态字段赋值。**

**下面补充一处**：**`get_instance` 是头里唯一有实现体的函数**——**于是**别的都是声明、实现落在 `http_client.cpp`。

**于是**要读它的行为得看那份 263 行的实现。

**其实这一节更该叫「为什么这样设计」**——**因为头文件里没有算法**。

**第一条**：**只做「静态入口」**——**于是**调用方不用管理对象生命周期。

**第二条**：**单例保证「只一份配置」**——**于是** `api_key` 只有一份。

**再看那个 `extract_response_headers`**：**它收 `CURL*` 与一个 map 引用**——**于是**它把头部**取出来放进 map。

**本页不展开它怎么取**。

**这一节到此**——**头文件里没有算法**。

**下面转入取舍**。

**那三个头被 include**：**curl/curl.h、http_data.h、http_server.h**——**于是**它们定义了本头需要的类型。
## 一次操作里数据怎么变

**调 `HttpClient::get_response(url, response, res_headers)`**：**url 是请求地址、`response` 是出参（响应体写进去）、`res_headers` 是出参（响应头写进去）** → **返回 `long`**（状态码）。 **`timeout_ms` 没传** → 用 `4000`。

**调 `delete_response(url, response, res_headers)`** → 同上、**超时默认 `120000`**。

**调 `post_response(url, body, response, res_headers)`** → **多了 `body`**；**`put_response`、`patch_response` 同形**。

**调 `get_instance()`** → 第一次构造那个静态实例、之后返回同一引用。 **调 `instance.init(key)`** → 给静态 `api_key` 赋值（本页不推断 `init` 里还做什么）。

**调 `post_response_async(url, request, response, server)`** → 走异步路径、收两个共享指针与 `HttpServer*` → 返回 `long`。


**下面把几种调用各走一遍，看哪些是输入、哪些是输出。**

**先看 `get_response`**：**`url` 进、`response` 与 `res_headers` 是出参、返回 `long`**——**于是**「调用方先准备两个变量、函数往里填」。

**再看 `delete_response`**：**一样、只是默认超时 120000**。

**再看 `post_response`**：**多了 `body`**——**于是**要传请求体。

**一遍一遍看**：**get 与 delete 只给 url**、**post/put/patch 多一个 body**——**于是**「有没有请求体」是它们的主要差别。

**然后**：**五个动作都往 `response` 与 `res_headers` 里写**——**于是**它们是「出参」。

**最后**：**返回值 `long`**——**于是**调用方看它判断成功与否。

**再看 `get_instance()` 那一行**：**它首次调用把 `static HttpClient instance` 构造出来**——**于是**之后都是同一个。

**再看 `init(api_key)`**：**它是唯一一个非静态的 `public` 方法**——**于是**要在那个单例上调。

**下面再补一个「异步 post」**：**它收 `url`、`request` 与 `response` 两个共享指针、还有一个 `HttpServer*`**——**于是**它和同步版本不同。

**于是**「同步与异步的入口分得很清楚」。

**而 `init_curl_async` 要一个 `deferred_req_res_t*` 与 `curl_slist*&`**——**于是**异步初始化与同步那个签名也不同。

**下面再看 `extract_response_headers`**：**它收句柄与 map、往 map 里写**——**于是**它也是「填出参」。

**再看 `perform_curl`**：**它收句柄与 map、返回 long**——**于是**它「执行一次」并把结果码带出。

**注意那五个动作都返回 `long`**——**于是**它们不发异常、只给状态码。

**而 `post_response_async` 也返回 `long`**——**于是**它「先返回、后完成」。

**于是**调用方可以同步或异步。

**再补一句**：**`get_instance` 返回的是引用**、**于是**用 `.` 调 `init` 而不是 `->`。

**而且**它是 `HttpClient` 的引用**——**于是**不能复制出去（拷贝被删）。**

**再看那个「五个动作」的共同部分**——**它们都要 URL 与两个出参**。

**于是**「请求。然后取结果」这件事交给函数。
## 关键取舍

- **只做静态入口。** 不必 new 对象；代价是「全局状态」。
- **构造私有 + 删拷贝。** 单例成立；代价是「不能测两个独立实例」。
- **两个静态字符串。** 配置共享；代价是「所有请求同一份凭证」。
- **同步为主。** 调用点简单；代价是「阻塞」。
- **异步版本单独一个函数。** 按需选；代价是「签名更复杂（共享指针 + HttpServer*）」。
- **`response` 与 `res_headers` 是出参引用。** 不用返回结构体；代价是「调用方要先准备变量」。
- **返回 `long`。** 一个数字；代价是「错误码含义要看实现」。
- **delete 默认超时更长。** 给足时间；代价是「等两分钟很慢」。
- **`#pragma once`。** 简单；代价是「不是标准（但广泛支持）」。
- **注释自认「原始」。** 不追求通用；代价是「用它要小心」。


**到这里，主要的取舍是「全局状态 vs 局部对象」**——**它选了全局的静态字段。**

**于是**多个请求都看到同一份 `api_key`。

**静态方法的好处是「用起来短」**——**于是**调用点写 `HttpClient::get_response(...)`。

**代价是不能「替一个客户端实例换配置」**——**于是**要改 `api_key` 只能改静态的。

**还有一个取舍**：**把 `delete` 的默认超时设成两分钟**——**于是**删操作不会因超时过早失败。

**还有一个**：**这个类没有虚函数、没有继承**——**于是**不能被多态使用。

**它是一个「工具类」式的写法**。

**把 `response` 与 `res_headers` 做成出参**——**于是**调用方不接收一个返回结构体。

**代价是参数表变长。**
## 边界与常见误解

- **构造是私有的。** 外面不能 `HttpClient h;`。
- **拷贝构造与赋值被删。** 不能复制。
- **`delete_response` 默认超时 120000。** 不是 4000。
- **`get_response` 与 `delete_response` 没有 body 参数。** POST/PUT/PATCH 有。
- **`get_instance()` 返回引用。** 不是指针。
- **有 `post_response_async`。** 不是只有同步。

- **`response` 是出参。** 调用方先准备它。
- **`res_headers` 是出参。** 函数往里填响应头。
- **`body` 只有三个动作有。** post、put、patch。
- **`curl_write` 返回 size_t。** 不是 long。
- **`response` 与 `res_headers` 是引用。** 不是按值。
- **`init` 是非静态的。** 要先拿到那个单例。
- **`get_instance` 是头里唯一有实现的函数。** 别的在 cpp 里。**
- **异步版本多了共享指针与服务器指针。** 与同步版不同。
- **`init_curl_async` 与 `init_curl` 签名不同。** 后者只要 url 与 response。
- **`perform_curl` 返回 long。** 就是那个 long 状态码值。
- **`extract_response_headers` 往 map 里写。** 它也是出参式的写法。
- **五个动作都返回 long。** 包括异步那个。
- **`post_response_async` 也返回 long。** 先返回、后完成。
- **`get_instance` 返回的是引用。** 所以用点不用箭头。
- **返回的引用不能复制。** 拷贝被删。
- **五个动作共有 URL 与两个出参。** 差别主要在于有没有 body。
- **有没有 body 是关键区别。** post、put 与 patch 三个都有。
- **异步那一个还要共享指针。** 两个：request 与 response。
- **`get_instance` 是 static 的。** 不需要已有对象就能调用它。
- **`init` 不是 static 的。** 要在那个单例实例上调。
- **五个动作都是 static 的。** 可直接用类名调用、无需实例。
## 源码落点

- [私有构造与两个静态字段](/D:/opensource-repos/search/typesense/include/http_client.h#L11-L16)：`static std::string api_key; static std::string ca_cert_path; HttpClient() = default;`。
- [三个 curl 写回调](/D:/opensource-repos/search/typesense/include/http_client.h#L17-L23)：`curl_write`、`curl_write_async`、`curl_write_async_done`。
- [初始化与执行](/D:/opensource-repos/search/typesense/include/http_client.h#L25-L33)：`init_curl`、`init_curl_async`、`perform_curl`。
- [`get_instance` 与删除拷贝](/D:/opensource-repos/search/typesense/include/http_client.h#L36-L42)：`static HttpClient & get_instance() { static HttpClient instance; return instance; }`、`HttpClient(HttpClient const&) = delete;`。
- [五个动作与默认超时](/D:/opensource-repos/search/typesense/include/http_client.h#L44-L59)：`get_response(..., long timeout_ms=4000)`、`delete_response(..., long timeout_ms=120000)`、`post_response(…, timeout_ms=4000)`。
- [`post_response_async` 与 `extract_response_headers`](/D:/opensource-repos/search/typesense/include/http_client.h#L61-L70)：`post_response_async(… shared_ptr inner …)`、`static void extract_response_headers(CURL* curl, std::map… &res_headers);`。

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`include/http_client.h`，本页所有符号的出处。
- [libcurl 文档：`curl_slist`](https://curl.se/libcurl/c/slist.html)：本头文件里 `curl_slist` 这个类型的来源。

## 与主核 / AI 的关系

这一页是 Typesense 的 `HttpClient` 头：构造私有、删掉拷贝赋值、靠 `get_instance()` 取单例；两个静态字段（api_key、ca_cert_path）；一组 curl 回调与 init/perform 辅助；五个同步动作（get/delete/post/put/patch）加一个异步 post。需要记住三条边界——delete 默认超时是 120000 毫秒而非 4000、get/delete 没有 body 参数、以及头文件里的注释自认「很原始」。
