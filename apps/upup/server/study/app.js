"use strict"
/**
 * app.js —— 组合根：把 SQLite、题库 provider、API 装配到 HTTP 服务上
 *
 * 装配逻辑集中在这一个文件；server/main.js 只做命令行入口。
 */

const http = require("node:http")
const fs = require("node:fs")
const path = require("node:path")

const { createRouter, HttpError } = require("./router.js")

const ROOT = path.resolve(__dirname, "..", "..")
const WEB_DIR = path.join(ROOT, "client", "study")

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".ico": "image/x-icon",
}

/**
 * 回 JSON 响应。
 */
function sendJson(res, status, body, extraHeaders) {
  const text = JSON.stringify(body)
  const headers = {
    "content-type": "application/json; charset=utf-8",
    "content-length": Buffer.byteLength(text),
    "cache-control": "no-store",
  }
  if (extraHeaders) Object.assign(headers, extraHeaders)
  res.writeHead(status, headers)
  res.end(text)
}

/**
 * 一次 open + fstat + read 读取静态文件，避免 existsSync/statSync/readFileSync
 * 三次调用之间的 TOCTOU 窗口。
 *
 * 返回 Buffer；不是普通文件或不存在时返回 null（调用方回 404）。
 * 其它 IO 错误照常抛出，由调用方统一兜成 500。
 */
function readFileChecked(file) {
  let fd
  try {
    // "r" 而不是 "r+"：静态资源只读，不需要写权限（越小越好）
    fd = fs.openSync(file, "r")
  } catch (err) {
    if (err && (err.code === "ENOENT" || err.code === "ENOTDIR" || err.code === "EISDIR")) {
      return null
    }
    throw err
  }
  try {
    // fstat 作用于 fd 而不是路径 —— 即使文件此刻被改名/替换，
    // 这次统计与随后的 read 仍然针对同一个 inode
    const st = fs.fstatSync(fd)
    if (!st.isFile()) return null
    const buf = Buffer.allocUnsafe(st.size)
    let off = 0
    while (off < st.size) {
      const n = fs.readSync(fd, buf, off, st.size - off, off)
      if (n === 0) break            // 文件被截短：按实际读到的返回
      off += n
    }
    return off === buf.length ? buf : buf.subarray(0, off)
  } finally {
    fs.closeSync(fd)
  }
}

/**
 * API 请求前缀判定：/api 与 /api/... 都算 API 请求。
 * 统一成一个 helper，免得 /api 漏到静态分支去回 text/plain 的 404，
 * 跟 /api/nope 的 JSON 404 对不上。
 */
function isApiPath(urlPath) {
  return urlPath === "/api" || urlPath.indexOf("/api/") === 0
}

/**
 * 把 URL 路径映射到 web/ 内的文件；越界或编码非法一律拒绝（返回 null）。
 * 入参是已经切掉查询串的路径。
 *
 * webRoot 可覆盖（默认 WEB_DIR）：测试要一个空的静态目录，
 * 往源码树 web/ 里写文件会污染工作区。
 */
function resolveStatic(urlPath, webRoot) {
  const base = webRoot || WEB_DIR
  let clean
  try {
    clean = decodeURIComponent(urlPath)
  } catch (e) {
    return null
  }
  // /study/features/<x>/<core|browser>.js → apps/upup/shared/features/study/<x>/...
  // 例外：仅此映射让浏览器能加载功能类；其余静态与路由逻辑不变。
  // 用 ROOT（已是 apps/upup）拼，避免相对层级数错。
  if (clean.indexOf("/features/") === 0) {
    return path.resolve(ROOT, "shared", "features", "study", clean.slice("/features/".length))
  }
  const rel = clean === "/" ? "index.html" : clean.replace(/^\/+/, "")
  const abs = path.resolve(base, rel)
  if (abs !== base && abs.indexOf(base + path.sep) !== 0) return null
  return abs
}

/**
 * 创建 HTTP 服务。
 * @param {{routes?: Array}} opts
 */
function createServer(opts) {
  const options = opts || {}
  const router = createRouter()
  const routes = options.routes || []
  const webRoot = options.webRoot || WEB_DIR
  /** P3b：当前请求的 userId（0 = 未登录单机模式）。ALS 避免并发串号。 */
  const { withUser } = require("./db.js")
  /** 常驻的 server 错误监听器只装一次，避免 listen 被调多次时重复挂 */
  let runtimeErrorHandled = false
  routes.forEach(function (route) {
    router.add(route.method, route.pattern, route.handler)
  })

  const handler = function (req, res) {
    const rawUrl = req.url || "/"
    const rawPath = rawUrl.split("?")[0]
    const query = new URLSearchParams(rawUrl.indexOf("?") === -1 ? "" : rawUrl.slice(rawUrl.indexOf("?") + 1))
    const found = router.find(req.method, rawPath)

    if (found && found.route) {
      Promise.resolve()
        .then(function () {
          return found.route.handler(req, res, found.params, query)
        })
        .catch(function (err) {
          // 响应已经开始发出、或连接已经断了：不能再改状态码，只能收尾。
          // 但异常不能就这么没了——下面那条 console.error 在这个分支里会被跳过，
          // handler「先 res.end() 再 throw」就会彻底静默。所以这里也要留一份日志。
          if (res.headersSent || res.writableEnded || res.destroyed) {
            console.error(
              "[study-hub] 接口 " + req.method + " " + rawPath + " 处理异常（响应已发出，无法再改状态码）：",
              err
            )
            if (!res.writableEnded && !res.destroyed) res.end()
            return
          }
          // 只有 HttpError 的文案是「我们自己写的中文」，可以直接透给浏览器；
          // 其它异常（TypeError 之类）是原生英文报错，透出去既看不懂也暴露实现细节
          const isHttpError = err instanceof HttpError
          // 只认 4xx/5xx：非法状态码会让 res.writeHead 抛错，反而把服务带崩
          const status = isHttpError && err.status >= 400 && err.status <= 599 ? err.status : 500
          if (!isHttpError) {
            // 服务端留一份完整堆栈，不然异常在终端里毫无痕迹
            console.error("[study-hub] 接口 " + req.method + " " + rawPath + " 处理异常：", err)
          }
          sendJson(res, status, {
            error: isHttpError ? err.message : "服务端出错",
          })
        })
      return
    }

    if (found && found.methodNotAllowed) {
      // RFC 7231 §6.5.5：405 必须带 Allow 头列出该资源支持的方法。
      // allowed 里可能有 HEAD —— 静态资源分支不支持 HEAD，但路由层是纯
      // "注册了什么就列什么"，不替调用方判断语义。
      const allow = (found.allowed && found.allowed.length)
        ? found.allowed.join(", ")
        : "GET"
      sendJson(res, 405, {
        error: "方法不允许",
        method: req.method,
        path: rawPath,
        allow: allow,
      }, { "allow": allow })
      return
    }

    if (isApiPath(rawPath)) {
      sendJson(res, 404, { error: "接口不存在", path: rawPath })
      return
    }

    const file = resolveStatic(rawPath, webRoot)
    if (!file) {
      res.writeHead(400, { "content-type": "text/plain; charset=utf-8" })
      res.end("400 非法路径")
      return
    }
    let body
    try {
      /*
       * 【为什么不再用 existsSync → statSync → readFileSync】
       *
       * 那是三次独立的系统调用，中间任何一刻文件都可能被换掉
       * （TOCTOU：检查时它在，读的时候已经被替换/删除）。
       * 已认证/已授权之后的路径检查尤其不能这么写。
       *
       * 改成**一次 open + fstat + read**：拿到 fd 之后，
       * fstat 与 read 针对的是同一个 inode，中间换名不影响这次读取。
       */
      body = readFileChecked(file)
      if (body === null) {
        res.writeHead(404, { "content-type": "text/plain; charset=utf-8" })
        res.end("404 找不到")
        return
      }
    } catch (err) {
      // Windows 上文件被独占锁定（EPERM/EBUSY）时 statSync/readFileSync 会抛错。
      // 不兜住的话异常会从请求回调逃出去，Node 没有 uncaughtException 处理，整个服务挂掉。
      const code = err && err.code ? err.code : "未知错误"
      console.error("[study-hub] 读取静态文件失败：" + file + "（" + code + "）")
      if (code === "ENOENT" || code === "ENOTDIR") {
        res.writeHead(404, { "content-type": "text/plain; charset=utf-8" })
        res.end("404 找不到")
        return
      }
      res.writeHead(500, { "content-type": "text/plain; charset=utf-8" })
      res.end("500 服务器内部错误")
      return
    }
    res.writeHead(200, {
      "content-type": MIME[path.extname(file)] || "application/octet-stream",
      "content-length": body.length,
      "cache-control": "no-store",
    })
    res.end(body)
  }

  const server = http.createServer(handler)

  return {
    server: server,
    listen: function (port) {
      return new Promise(function (resolve, reject) {
        function onListenError(err) {
          reject(err)
        }
        server.once("error", onListenError)
        server.listen(port, "127.0.0.1", function () {
          server.removeListener("error", onListenError)
          if (!runtimeErrorHandled) {
            runtimeErrorHandled = true
            server.on("error", function (err) {
              console.error(
                "[study-hub] 服务运行期错误：" + (err && err.code ? err.code : "未知错误"),
                err
              )
            })
          }
          resolve(server.address().port)
        })
      })
    },
    /**
     * 主服务用的请求入口：/study 前缀由外层剥掉，这里只认 /api/... 与静态资源。
     * 用只读视图覆盖 url，不改原始 req —— 避免异步 handler 里 readJsonBody(req)
     * 读到被 finally 还原掉的 /study 前缀 URL（try/finally 包异步是反模式）。
     * @param {object} req
     * @param {string} innerPath 剥掉 /study 后的路径（含查询串）
     * @param {object} res
     */
    _handler: function (req, innerPath, res) {
      // P3b：把主服务 middleware 解析出的 userId 带进 study 的 ALS 上下文，
      // 供 attempts/review_cards 的读写按用户隔离；未登录为 0（单机兼容）。
      return withUser(req.userId || 0, function () {
        const scopedReq = new Proxy(req, {
          get: function (target, prop) {
            if (prop === "url") return innerPath
            const value = target[prop]
            return typeof value === "function" ? value.bind(target) : value
          }
        })
        return handler(scopedReq, res)
      })
    },
    close: function () {
      return new Promise(function (resolve) {
        server.close(function () {
          resolve()
        })
      })
    },
  }
}

/**
 * 装载三轨共用的单元索引。
 *
 * 契约 §3.4：loadUnits(opts) -> { units, warnings, byId }。
 * 完整 Unit（含 entry / asserts / statement）只活在内存里——
 * units 表只是摘要（契约 §4.2），判题接口必须查这份索引。
 *
 * 扫盘失败不抛异常：单元列表空着，总比服务起不来强。
 * @param {{root: string|null, ok: boolean}} learning
 * @param {object} env
 * @param {object} options
 * @returns {{units: object[], warnings: string[], byId: object}}
 */
function loadUnitsIndex(learning, env, options, store) {
  if (!learning || !learning.ok) {
    return { units: [], warnings: ["还没连上 learning 仓，单元列表是空的"], byId: {} }
  }
  try {
    const { loadUnits } = require("./core/unit/index.js")
    const { localBankDir, resolvePythonOverride } = require("./core/paths.js")
    return loadUnits({
      learningRoot: learning.root,
      localBank: options.localBank === null ? null : localBankDir(env, options.localBank),
      unitsDir: path.join(learning.root, "units"),
      grokkingDir: path.join(learning.root, "scaffold", "grokking"),
      // numpy 探测与判题用同一个解释器（settings 优先，其次 STUDY_HUB_PYTHON）。
      // 不传的话 loader 的 numpy 警告按自动探测算，跟判题结论矛盾。
      pythonOverride:
        (store && typeof store.getSetting === "function"
          ? store.getSetting("judge.python.cmd")
          : "") ||
        resolvePythonOverride(env) ||
        null,
    })
  } catch (err) {
    return {
      units: [],
      warnings: ["单元索引装载失败：" + String((err && err.message) || err)],
      byId: {},
    }
  }
}

/**
 * 装配整个应用。
 * @param {{dbPath?: string, learningRoot?: string, env?: object, localBank?: string|null, llmClient?: object|null, envProbe?: Function}} opts
 *   dbPath：SQLite 文件路径，默认 data/app.db；传 ":memory:" 用内存库
 *   learningRoot：learning 仓根目录；不传则读环境变量
 *   localBank：显式传 null 表示「不加载工程仓内置题库」（测试隔离用）
 *   llmClient：注入固定 LLM 客户端（测试用假客户端，不联网）
 *   envProbe：注入环境探针，返回 {python, numpy}；不传则进程内探一次并缓存
 */
function createApp(opts) {
  const options = opts || {}

  // 延迟 require：core/ 与 db/api 在后续 Task 才落地，createServer 不依赖它们
  const { resolveLearningRoot, localBankDir, resolvePythonOverride } = require("./core/paths.js")
  const { FileProvider } = require("./core/bank/provider.js")
  const { openDb, createStore } = require("./db.js")
  // M6：LLM 客户端、服务层与配额上限。与 M1–M5 完全解耦，缺了也能起得来。
  const { createLlmClient } = require("./core/llm/client.js")
  const { createLlmService, readLlmSettings } = require("./core/llm/service.js")
  const { seedLimits } = require("./core/llm/guard.js")
  // P4：供给页 / 供给接口依赖的单元列表与「自己写过」清单
  const { stateFilePath } = require("./core/supply/unit-file.js")
  const stateFile = options.stateFile || stateFilePath(ROOT)

  const db = openDb(options.dbPath || path.join(ROOT, "data", "app.db"))
  const store = createStore(db)

  const env = options.env || process.env
  const learning = resolveLearningRoot(env, options.learningRoot)
  // 两套题库：人审的 learning/bank 在前（写回也写这里），机器抓的工程仓 bank/ 在后。
  // 同 id 以先出现的为准，人改过的版本不会被机器版本盖掉。
  // localBank 显式传 null 表示「不加载工程仓内置题库」（测试隔离用）。
  const bankRoots = []
  if (learning.ok) bankRoots.push(path.join(learning.root, "bank"))
  if (options.localBank !== null) {
    bankRoots.push(localBankDir(env, options.localBank))
  }
  const provider = new FileProvider(bankRoots)

  // P0：单元索引。启动时扫一遍三个 loader，把结果灌进 units 表；
  // 详情接口用同一份快照（含全字段的 Unit 与 statement）。
  // 纯本地模式（没连上 learning 仓）也能跑：只有工程仓内置题库那部分单元。
  const { unitsDir, grokkingDir } = require("./core/paths.js")
  const { loadUnits, refreshUnitIndex } = require("./core/unit/index.js")
  const unitOpts = {
    learningRoot: learning.ok ? learning.root : null,
    localBank: options.localBank !== null ? localBankDir(env, options.localBank) : null,
    unitsDir: learning.ok ? unitsDir(learning.root) : null,
    grokkingDir: learning.ok ? grokkingDir(learning.root) : null,
    // numpy 探测与判题用同一个解释器（settings 里没有就走 STUDY_HUB_PYTHON）
    pythonOverride: store.getSetting("judge.python.cmd") || resolvePythonOverride(env) || null,
  }
  const unitSnapshot = loadUnits(unitOpts)
  refreshUnitIndex(store, unitOpts, unitSnapshot)

  // P4：供给接口要看到「单元现在长什么样」。复用上面那份启动快照——
  // 契约 §3.4 允许，也不再重复扫一遍盘（P3 的教训：多扫一次就是多一处不一致）。
  const supplyUnits = unitSnapshot.units || []
  const supplyUnitsById = unitSnapshot.byId || {}
  const supplyUnitsDir = learning.ok ? unitsDir(learning.root) : null

  // M6：配额上限。环境变量只在 settings 表里没有这一项时才写入，不覆盖已有设置。
  seedLimits(store, env)

  // M6：LLM 服务层。没有注入固定客户端时，每次请求按当前设置重建客户端——
  // 设置页改完 provider / 模型名 / 开关之后立即生效，不用重启服务。
  const fixedClient = options.llmClient || null
  const llm = createLlmService({
    client: fixedClient,
    getClient: fixedClient
      ? undefined
      : function () {
          const s = readLlmSettings(store)
          return createLlmClient({
            provider: s.provider || undefined,
            model: s.model || undefined,
            baseUrl: s.baseUrl || undefined,
            enabled: s.enabled,
            env: env,
          })
        },
    store: store,
    provider: provider,
    env: env,
  })

  const routes = require("./api.js").buildRoutes({
    store: store,
    provider: provider,
    learning: learning,
    sendJson: sendJson,
  })

  // P2：三轨共用的单元索引（含 entry / asserts / statement）。
  // P0 的 refreshUnitIndex 只把**摘要**灌进 units 表，完整 Unit 只在内存里，
  // 判题接口要的就是那份。options.units 可注入（测试用）。
  const units = options.units || unitSnapshot.units || []

  /**
   * 解释器改了之后重扫单元索引。
   *
   * 为什么必须重扫：loader B 的 numpy 警告是**按解释器**算出来的结论。
   * 设置页把 python 换成带 numpy 的 py -3 之后，如果不重扫，
   * 自检说「有 numpy」而单元列表还挂着「这张卡需要 numpy，本机没装」——
   * 又是两套口径，正是设计 §5.1 要消灭的那种不一致。
   *
   * 注意：**原地改数组**（length = 0 + push），不重新赋值——
   * units / supplyUnits 被多个路由模块持有引用，换引用它们就看不到新数据了。
   */
  function reloadUnits() {
    const fresh = loadUnitsIndex(learning, env, options, store)
    const freshUnits = fresh.units || []
    const freshById = fresh.byId || {}
    // units 表整体覆盖（与启动时同一个函数）
    const freshOpts = Object.assign({}, unitOpts, {
      pythonOverride:
        store.getSetting("judge.python.cmd") || resolvePythonOverride(env) || null,
    })
    refreshUnitIndex(store, freshOpts, fresh)
    Object.keys(supplyUnitsById).forEach(function (key) {
      delete supplyUnitsById[key]
    })
    Object.assign(supplyUnitsById, freshById)
    supplyUnits.length = 0
    freshUnits.forEach(function (u) {
      supplyUnits.push(u)
    })
    if (units !== supplyUnits) {
      units.length = 0
      freshUnits.forEach(function (u) {
        units.push(u)
      })
    }
  }

  // P0：单元查询接口。独立文件（server/api-units.js），与其它里程碑零冲突。
  require("./api-units.js")
    .buildUnitRoutes({
      store: store,
      unitSnapshot: unitSnapshot,
      sendJson: sendJson,
    })
    .forEach(function (route) {
      routes.push(route)
    })

  // M5：诊断接口。路由在独立文件里（server/api-insights.js），这里合并进同一张路由表。
  // 只做加法——M1/M3/M4 的接口一个都不动。
  require("./api-insights.js")
    .buildInsightRoutes({
      store: store,
      provider: provider,
      sendJson: sendJson,
    })
    .forEach(function (route) {
      routes.push(route)
    })

  // P3：诊断接口。一个接口三个视图（view=mastery|radar|heatmap）。
  //
  // 单元清单要给完整 Unit——六轴的 c / python 两轴要看 entry.language，
  // 而 units 表只存摘要字段（契约 §4.2），entry 不入库。
  //
  // 契约 §3.4：app.js 启动时 loadUnits 一次、refreshUnitIndex 复用同一份结果，
  // 所以这里**不再扫盘**，直接用上面那份 units（即启动时 loadUnits 的产物）。
  require("./api-diagnose.js")
    .buildDiagnoseRoutes({
      store: store,
      provider: provider,
      sendJson: sendJson,
      units: units,
    })
    .forEach(function (route) {
      routes.push(route)
    })

  // M6：LLM 接口。同样单独一个文件（server/api-llm.js），与其它里程碑零冲突。
  routes.push.apply(
    routes,
    require("./api-llm.js").buildLlmRoutes({
      store: store,
      provider: provider,
      llm: llm,
      sendJson: sendJson,
      env: env,
    })
  )

  // P4：供给接口（status / review），独立路由文件。
  routes.push.apply(
    routes,
    require("./api-supply.js").buildSupplyRoutes({
      store: store,
      provider: provider,
      learning: learning,
      units: supplyUnits,
      unitsById: supplyUnitsById,
      unitsDir: supplyUnitsDir,
      stateFile: stateFile,
      contentRoots: bankRoots,
      env: env,
      sendJson: sendJson,
    })
  )

  // P1：会话与设置接口（server/api-session.js）。
  // 只做加法——旧路由一条都不删，/api/next 保留但标 deprecated。
  const sessionRoutes = require("./api-session.js").buildRoutes({
    store: store,
    provider: provider,
    learning: learning,
    sendJson: sendJson,
    envProbe: options.envProbe,
    // 会话提交带代码时要判题，判题要拿完整 Unit（含 entry 与 asserts）。
    // pickUnitForJudge 与 api-unit-run 共用映射口径；数组会导致判不到任何单元。
    units: { byId: supplyUnitsById },
    envPython: resolvePythonOverride(env),
    // 解释器改了就重扫一次单元索引：loader 的 numpy 警告跟着解释器走。
    reloadUnits: reloadUnits,
  })
  routes.push.apply(routes, sessionRoutes)

  // P2：单元运行接口（判题 / 完成 / 问 LLM / 环境自检）。
  // 路由在独立文件里（server/api-unit-run.js），这里合并进同一张路由表——
  // 与 M5/M6 同一个套路，不去改 P0/P1 写的 server/api-units.js。
  routes.push.apply(
    routes,
    require("./api-unit-run.js").buildUnitRunRoutes({
      store: store,
      // api-unit-run.pickUnit 读的是 { byId: UnitMap }；传数组会让所有单元都 404。
      // supplyUnitsById 与 reloadUnits 共用同一个对象，解释器切换后原地刷新内容。
      units: { byId: supplyUnitsById },
      llm: llm,
      learning: learning,
      sendJson: sendJson,
      // 判题解释器：settings 里没有就用环境变量 STUDY_HUB_PYTHON（空串 = 自动探测）
      envPython: resolvePythonOverride(env),
    })
  )

  const server = createServer({ routes: routes, webRoot: options.webRoot })

  return {
    server: server.server,
    _handler: server._handler,
    listen: server.listen,
    close: function () {
      return server.close().then(function () {
        db.close()
      })
    },
    db: db,
    store: store,
    provider: provider,
    learning: learning,
    // P0：新增字段，纯粹是加法——M1 冻结的字段一个都没动。
    unitSnapshot: unitSnapshot,
    // M6：新增字段，纯粹是加法——M1 冻结的字段一个都没动。
    llm: llm,
    // P2：单元索引。新增字段，纯粹是加法。
    units: units,
    // P1：新增字段，纯粹是加法——会话与设置这两组路由的装配结果。
    sessionRoutes: sessionRoutes,
  }
}

module.exports = {
  createServer: createServer,
  createApp: createApp,
  resolveStatic: resolveStatic,
  readFileChecked: readFileChecked,
  sendJson: sendJson,
  ROOT: ROOT,
  WEB_DIR: WEB_DIR
}
