"use strict"
/**
 * app.js —— 组合根
 *
 * 只做三件事：路由分发、静态托管、错误兜底。
 * 各业务模块（study-hub、wiki-rag 反代、各前端模块）由后续计划挂进来。
 */

const http = require("node:http")
const fs = require("node:fs")
const path = require("node:path")

const { createRouter, HttpError } = require("./router.js")
const { createStaticHandler } = require("./static.js")
const { checkRuntime } = require("./health.js")
const { registerAiTimerRoutes } = require("./aitimer.js")
const { openDb, registerGamesRoutes } = require("./games-db.js")
const { registerDataRoutes } = require("./data-api.js")
const { registerUploadRoutes } = require("./uploads.js")

const ROOT = path.resolve(__dirname, "..")
const WEB_DIR = path.join(ROOT, "client")
const SHARED_DIR = path.join(ROOT, "shared")

/** workbench 模块的 HTML 外壳：所有 /workbench/pages/* 都返回它 */
const WORKBENCH_SHELL = path.join(WEB_DIR, "workbench", "shell.html")

/**
 * 默认的静态挂载点。
 *
 * /shared/* 必须单独挂 —— 共用层在 apps/web/shared/，与页面静态根
 * apps/web/web/ 不在同一个目录。浏览器要用 cjs-loader fetch 到
 * /shared/core/storage.js 这类文件，就得把 shared 目录也暴露出去。
 */
const DEFAULT_MOUNTS = [{ prefix: "/shared/", dir: SHARED_DIR }]

/** 发 JSON 响应 */
function sendJson (res, status, body, extraHeaders) {
  const text = JSON.stringify(body)
  const headers = {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(text)
  }
  if (extraHeaders) {
    Object.keys(extraHeaders).forEach(function (k) { headers[k] = extraHeaders[k] })
  }
  res.writeHead(status, headers)
  res.end(text)
}

/**
 * 关闭数据库句柄。
 *
 * 重复关闭要当成成功 —— 调用方（测试）可能自己先关过一次，
 * node:sqlite 对已关闭的库再 close() 会抛 ERR_INVALID_STATE。
 *
 * @param {object} db 数据库句柄
 */
function closeDbQuietly (db) {
  if (!db || typeof db.close !== "function") return
  try {
    db.close()
  } catch (e) {
    // 已关闭等情况忽略 —— close() 不该因为库的状态把整个关服流程打断
  }
}

/**
 * 创建 HTTP 服务。
 * @param {{routes?: Array, webRoot?: string, mounts?: Array<{prefix: string, dir: string}>,
 *          sharedDir?: string, gamesDb?: object, wikiState?: object}} opts
 * @returns {{server: object, listen: Function, close: Function}}
 */
function createApp (opts) {
  const options = opts || {}
  // 游戏数据库：外部传入优先（测试用临时库）。
  // 没传时不立刻开库 —— 懒加载：第一次真正用到游戏接口时才 openDb()。
  // 否则每次 createApp() 都会建目录、开 WAL、连库，
  // 而绝大多数调用方（其它模块的测试）根本不碰游戏接口。
  const externalDb = options.gamesDb || null
  let lazyDb = null
  let lazyFailed = false

  /**
   * 懒加载数据库句柄。
   * 开库失败（文件被锁、目录不可写等）时抛错 → 接口层转成 500，
   * 而不是让整个服务起不来。
   * @returns {object}
   */
  const getGamesDb = function () {
    if (externalDb) return externalDb
    if (lazyDb) return lazyDb
    if (lazyFailed) throw new Error("游戏数据库不可用")
    try {
      lazyDb = openDb()
    } catch (e) {
      lazyFailed = true
      throw e
    }
    return lazyDb
  }
  /**
   * 传给路由层的 db 来源。
   * 外部传了句柄就直接用句柄；否则传 provider（懒加载）。
   */
  const gamesDbSource = externalDb || getGamesDb

  const router = createRouter()
  const webRoot = options.webRoot || WEB_DIR
  const routes = options.routes || []
  routes.forEach(function (route) {
    router.add(route.method, route.pattern, route.handler)
  })

  // 运行时健康检查：版本、数据目录可写性、wiki / study 状态
  router.add("GET", "/api/health", function (req, res) {
    const config = options.config || require("./config.js").loadConfig()
    checkRuntime(config, options.wikiState).then(function (result) {
      sendJson(res, 200, Object.assign({ ok: true }, result))
    }).catch(function (err) {
      sendJson(res, 200, { ok: false, error: (err && err.message) || "健康检查失败" })
    })
  })

  // 服务端权威数据接口：身份只认 auth.middleware 解析出的 req.userId。
  // 不传 auth（例如下游模块的单元测试）就不注册数据路由，/api/data/* 返回 404。
  const auth = options.auth || null
  const runtimeConfig = options.config || require("./config.js").loadConfig()
  registerUploadRoutes(router, sendJson, runtimeConfig, { auth: auth })
  if (auth && auth.db) {
    registerDataRoutes(router, sendJson, auth.db, function (res) {
      sendJson(res, 401, { error: "请先登录" })
    })
  }

  // 登录 / 登出：Set-Cookie 用 HttpOnly + SameSite=Lax；HTTPS 场景补 Secure。
  const SESSION_COOKIE_ATTRS = "HttpOnly; SameSite=Lax; Path=/"
  const SESSION_MAX_AGE = 30 * 86400

  function isSecureRequest (req) {
    if (req && req.socket && req.socket.encrypted) return true
    const config = options.config || {}
    if (config.trustProxy) {
      const proto = String((req.headers && req.headers["x-forwarded-proto"]) || "").split(",")[0].trim()
      if (proto === "https") return true
    }
    return false
  }

  // 当前会话身份：前端据此给镜像键加 userId，避免跨账号串数据。
  router.add("GET", "/api/session", function (req, res) {
    sendJson(res, 200, { userId: req.userId || null })
  })

  // 登录失败限速：按 IP + 邮箱计数，5 次失败锁 60 秒（内存即可，零依赖）。
  // 注意：多实例部署时不共享，需在反代层补充限速（deploy/README 已注明）。
  const loginFailures = new Map()
  const LOGIN_MAX_FAILURES = 5
  const LOGIN_LOCK_MS = 60000
  function clientIp (req) {
    // X-Forwarded-For 可伪造：只有 trustProxy（可信反代）时才采信，否则用 socket 地址。
    const config = options.config || {}
    if (config.trustProxy) {
      const fwd = String((req.headers && req.headers["x-forwarded-for"]) || "").split(",")[0].trim()
      if (fwd) return fwd
    }
    return (req.socket && req.socket.remoteAddress) || "unknown"
  }
  function checkLoginThrottle (key) {
    const rec = loginFailures.get(key)
    if (!rec) return { locked: false, record: { count: 0, lockedUntil: 0 } }
    if (rec.lockedUntil > Date.now()) {
      return { locked: true, record: rec, waitMs: rec.lockedUntil - Date.now() }
    }
    if (rec.lockedUntil && rec.lockedUntil <= Date.now()) {
      const fresh = { count: 0, lockedUntil: 0 }
      loginFailures.set(key, fresh)
      return { locked: false, record: fresh }
    }
    return { locked: false, record: rec }
  }
  function noteLoginFailure (key, record) {
    const next = { count: record.count + 1, lockedUntil: 0 }
    if (next.count >= LOGIN_MAX_FAILURES) {
      next.lockedUntil = Date.now() + LOGIN_LOCK_MS
      next.count = 0
    }
    loginFailures.set(key, next)
    return next
  }

  if (auth && typeof auth.login === "function") {
    router.add("POST", "/api/login", function (req, res) {
      const { readJsonBody } = require("./body.js")
      readJsonBody(req).then(function (body) {
        const email = String(body.email || "")
        const throttleKey = clientIp(req) + "|" + email
        const throttle = checkLoginThrottle(throttleKey)
        if (throttle.locked) {
          sendJson(res, 429, {
            error: "登录失败次数过多，请 " + Math.ceil((throttle.waitMs || 0) / 1000) + " 秒后再试"
          })
          return
        }
        const token = auth.login(email, String(body.password || ""))
        if (!token) {
          const next = noteLoginFailure(throttleKey, throttle.record)
          if (next.lockedUntil > Date.now()) {
            sendJson(res, 429, { error: "登录失败次数过多，请 60 秒后再试" })
          } else {
            sendJson(res, 401, { error: "邮箱或密码不正确" })
          }
          return
        }
        loginFailures.delete(throttleKey)
        const secure = isSecureRequest(req) ? "; Secure" : ""
        res.setHeader("Set-Cookie",
          "upup_session=" + token + "; " + SESSION_COOKIE_ATTRS + secure + "; Max-Age=" + SESSION_MAX_AGE)
        sendJson(res, 200, { ok: true })
      }).catch(function (err) {
        sendJson(res, 400, { error: (err && err.message) || "请求体解析失败" })
      })
    })

    router.add("POST", "/api/logout", function (req, res) {
      // 服务端注销 session，只清客户端 cookie 的话旧 token 仍能复用。
      if (typeof auth.logout === "function") auth.logout(auth.tokenFromRequest(req))
      const secure = isSecureRequest(req) ? "; Secure" : ""
      res.setHeader("Set-Cookie",
        "upup_session=; " + SESSION_COOKIE_ATTRS + secure + "; Max-Age=0")
      sendJson(res, 200, { ok: true })
    })
  }

  // workbench 模块：所有 /workbench/pages/* 都返回同一个 HTML 壳，
  // 实际页面由前端的 cjs-loader 按路径加载。
  // 带扩展名的请求（页面模块 .js、样式 .css）必须落到静态托管，否则壳会盖住源码。
  const shellPath = options.workbenchShell || WORKBENCH_SHELL
  const workbenchShell = function (req, res) {
    const reqPath = (req.url || "/").split("?")[0]
    if (/\.[a-z0-9]+$/i.test(reqPath)) {
      if (serveStatic(req, res)) return
      sendJson(res, 404, { error: "未找到该路径：" + reqPath })
      return
    }
    let html
    try {
      html = fs.readFileSync(shellPath, "utf8")
    } catch (e) {
      sendJson(res, 500, { error: "workbench 页面壳读取失败" })
      return
    }
    res.writeHead(200, {
      "Content-Type": "text/html; charset=utf-8",
      "Content-Length": Buffer.byteLength(html)
    })
    res.end(html)
  }
  // 静态挂载点：调用方显式传 mounts 就用它，否则用默认（含 /shared/）。
  // 显式传 webRoot 但没传 mounts 时，仍带上 /shared/ —— 那是共用层，永远需要。
  const mounts = options.mounts !== undefined
    ? options.mounts
    : [{ prefix: "/shared/", dir: options.sharedDir || SHARED_DIR }]
  const serveStatic = createStaticHandler({ webRoot: webRoot, mounts: mounts })

  router.add("GET", "/workbench/pages/:a/:b/:c", workbenchShell)
  router.add("GET", "/workbench/pages/:a/:b", workbenchShell)
  // 模块入口：/workbench/ 与 /workbench 直接进今日页，避免落到目录列表。
  const workbenchEntry = function (req, res) {
    res.writeHead(302, { Location: "/workbench/pages/dashboard/index" })
    res.end()
  }
  router.add("GET", "/workbench", workbenchEntry)
  router.add("GET", "/workbench/", workbenchEntry)

  /* ------------------------------------------------------------
   * trip 与 games 模块：模式与 workbench 一致 —— /模块/pages/* 一律返回
   * 该模块的 HTML 壳，实际页面由前端 cjs-loader 按路径加载。
   * 带扩展名的请求（页面模块 .js、样式 .css）落到静态托管。
   * ---------------------------------------------------------- */

  /**
   * 造一个「返回模块 HTML 壳」的 handler。
   * @param {string} file 壳文件绝对路径
   * @param {string} errMsg 读不到壳时的中文错误
   * @returns {Function} (req, res) => void
   */
  const makeModuleShell = function (file, errMsg) {
    return function (req, res) {
      const reqPath = (req.url || "/").split("?")[0]
      if (/\.[a-z0-9]+$/i.test(reqPath)) {
        if (serveStatic(req, res)) return
        sendJson(res, 404, { error: "未找到该路径：" + reqPath })
        return
      }
      let html
      try {
        html = fs.readFileSync(file, "utf8")
      } catch (e) {
        sendJson(res, 500, { error: errMsg })
        return
      }
      res.writeHead(200, {
        "Content-Type": "text/html; charset=utf-8",
        "Content-Length": Buffer.byteLength(html)
      })
      res.end(html)
    }
  }

  const tripShell = makeModuleShell(
    path.join(WEB_DIR, "trip", "shell.html"),
    "trip 模块页面壳读取失败"
  )
  const gamesShell = makeModuleShell(
    path.join(WEB_DIR, "games", "shell.html"),
    "games 模块页面壳读取失败"
  )

  router.add("GET", "/trip/pages/:a", tripShell)
  // 兼容「页面路径本身以 index 结尾」的写法（如 /trip/pages/index/index）：
  // 与 workbench 一样，多一段的路径也返回同一个壳，前端再做归一。
  router.add("GET", "/trip/pages/:a/:b", tripShell)
  router.add("GET", "/games/pages/:a", gamesShell)
  router.add("GET", "/games/pages/:a/:b", gamesShell)

  /** 造一个「模块入口跳到首页」的 handler */
  const makeModuleEntry = function (target) {
    return function (req, res) {
      res.writeHead(302, { Location: target })
      res.end()
    }
  }
  const tripEntry = makeModuleEntry("/trip/pages/index")
  const gamesEntry = makeModuleEntry("/games/pages/index")
  router.add("GET", "/trip", tripEntry)
  router.add("GET", "/trip/", tripEntry)
  router.add("GET", "/games", gamesEntry)
  router.add("GET", "/games/", gamesEntry)

  /* ------------------------------------------------------------
   * knowledge-hub 模块：同样模式。页面路径有两级（/pages/learn/index）
   * 与三级（/pages/knowledge/graph/index）两种，两个段数都要登记。
   * ---------------------------------------------------------- */
  const knowledgeShell = makeModuleShell(
    path.join(WEB_DIR, "knowledge", "shell.html"),
    "knowledge 模块页面壳读取失败"
  )
  router.add("GET", "/knowledge/pages/:a/:b", knowledgeShell)
  router.add("GET", "/knowledge/pages/:a/:b/:c", knowledgeShell)
  const knowledgeEntry = makeModuleEntry("/knowledge/pages/dashboard/index")
  router.add("GET", "/knowledge", knowledgeEntry)
  router.add("GET", "/knowledge/", knowledgeEntry)
  // 段数不对的 /knowledge/pages/xxx 也返回壳，由前端提示「页面不存在」。
  router.add("GET", "/knowledge/pages/:a", knowledgeShell)

  /* ------------------------------------------------------------
   * aitimer 模块：AI 定时任务产物（AI 简报 / 代码仓巡检 / 每日一特性）。
   * 页面模式与其它模块一致 —— /aitimer/pages/* 返回模块 HTML 壳，
   * 实际页面由前端 cjs-loader 按路径加载。
   * ---------------------------------------------------------- */
  const aitimerShell = makeModuleShell(
    path.join(WEB_DIR, "aitimer", "shell.html"),
    "aitimer 模块页面壳读取失败"
  )
  router.add("GET", "/aitimer/pages/:a", aitimerShell)
  const aitimerEntry = makeModuleEntry("/aitimer/pages/index")
  router.add("GET", "/aitimer", aitimerEntry)
  router.add("GET", "/aitimer/", aitimerEntry)

  // AI 定时任务产物的三个接口（索引 / 单篇 / 原文）。
  registerAiTimerRoutes(router, sendJson)

  // 游戏模块的 9 个接口（成绩 / 统计 / 历史 / 进度 / 成就 / 汇总）。
  // 传 provider 时是懒加载 —— 只有真被访问到才开库。
  registerGamesRoutes(router, sendJson, gamesDbSource)

  // study 前缀分发：剥掉 /study 后交给 study app（路由 + 静态资源，业务 handler 零改动）
  // 数据落到 <dataDir>/study/app.db（默认 apps/upup/data/study，可用 UPUP_DATA_DIR 覆盖）。
  // dataDir 优先取 options.config.dataDir，未传 config 才回退到 env / 默认路径，避免双真相源。
  const { createApp: createStudyApp } = require("./study/app.js")
  const dataDir = options.config && options.config.dataDir
    ? options.config.dataDir
    : (process.env.UPUP_DATA_DIR ? path.resolve(process.env.UPUP_DATA_DIR) : path.join(ROOT, "data"))
  const studyDataDir = path.join(dataDir, "study")
  const studyDbPath = options.studyDbPath || path.join(studyDataDir, "app.db")
  const studyApp = createStudyApp({ dbPath: studyDbPath })
  const studyHandler = studyApp._handler || null
  let studyClosed = false

  // wiki 反代：测试可传 wikiState 注入假状态；默认惰性占位（未就绪 → 503）
  // 默认端口优先取 config.wikiPort，未传 config 时才回退 18000。
  const defaultWikiPort = options.config && options.config.wikiPort ? options.config.wikiPort : 18000
  const wikiState = options.wikiState || { port: defaultWikiPort, ready: false, error: null }
  const { createWikiProxy } = require("./wiki-proxy.js")
  const wikiProxy = createWikiProxy(() => wikiState)

  const server = http.createServer(function (req, res) {
    // 身份解析在最前面：study/wiki 分发之前就把 req.userId 挂上。
    // middleware 是同步的，失败不应影响后续路由（未登录只会导致数据接口 401）。
    if (auth && typeof auth.middleware === "function") {
      try { auth.middleware(req, res, function () {}) } catch (err) {
        console.error("[upup] 身份解析失败：" + (err && err.message || err))
      }
      if (req.userId === undefined) req.userId = null
    } else {
      req.userId = null
    }
    const rawUrl = req.url || "/"
    const rawPath = rawUrl.split("?")[0]

    // /study 无尾斜杠跳到 /study/；/study/ 本身直接交给 study 静态根，
    // 否则按简报原文会把 /study/ 重定向到自己，形成死循环。
    if (rawPath === "/study") {
      const queryIndex = rawUrl.indexOf("?")
      const location = "/study/" + (queryIndex === -1 ? "" : rawUrl.slice(queryIndex))
      res.writeHead(302, { Location: location })
      res.end()
      return
    }
    if (rawPath.indexOf("/study/") === 0) {
      const inner = rawUrl.slice("/study".length) || "/"
      if (studyHandler) {
        studyHandler(req, inner, res)
        return
      }
    }

    // /wiki 无尾斜杠跳到 /wiki/（保留 query）；/wiki/ 本身交给反代到 Python 服务
    if (rawPath === "/wiki") {
      const queryIndex = rawUrl.indexOf("?")
      res.writeHead(302, { Location: "/wiki/" + (queryIndex === -1 ? "" : rawUrl.slice(queryIndex)) })
      res.end()
      return
    }
    if (rawPath.indexOf("/wiki/") === 0) {
      const inner = rawUrl.slice("/wiki".length) || "/"
      wikiProxy(req, inner, res)
      return
    }

    const query = new URLSearchParams(rawUrl.indexOf("?") === -1 ? "" : rawUrl.slice(rawUrl.indexOf("?") + 1))
    const found = router.find(req.method, rawPath)

    if (found && found.route) {
      Promise.resolve()
        .then(function () {
          return found.route.handler(req, res, found.params, query)
        })
        .catch(function (err) {
          if (res.headersSent || res.writableEnded || res.destroyed) {
            console.error("[upup] 接口 " + req.method + " " + rawPath + " 处理异常（响应已发出）：", err)
            if (!res.writableEnded && !res.destroyed) res.end()
            return
          }
          const isHttpError = err instanceof HttpError
          const status = isHttpError && err.status >= 400 && err.status <= 599 ? err.status : 500
          if (!isHttpError) {
            console.error("[upup] 接口 " + req.method + " " + rawPath + " 处理异常：", err)
          }
          sendJson(res, status, { error: isHttpError ? err.message : "服务端出错" })
        })
      return
    }

    if (found && found.methodNotAllowed) {
      const allow = (found.allowed && found.allowed.length) ? found.allowed.join(", ") : "GET"
      sendJson(res, 405, { error: "方法不允许", method: req.method }, { Allow: allow })
      return
    }

    if (serveStatic(req, res)) return

    sendJson(res, 404, { error: "未找到该路径：" + rawPath })
  })

  return {
    server: server,
    /** 游戏数据库句柄。懒加载模式下是 getter —— 访问它才会真正开库。 */
    get gamesDb () {
      if (externalDb) return externalDb
      return lazyDb
    },
    /** 拿到游戏数据库句柄（懒加载；没开过库时返回 null） */
    getGamesDb: function () {
      if (externalDb) return externalDb
      return lazyDb
    },
    /** @param {number} port @param {string} [host] 监听地址，默认 127.0.0.1 */
    listen: function (port, host) {
      return new Promise(function (resolve, reject) {
        server.listen(port, host || "127.0.0.1", function () { resolve(server.address().port) })
        server.on("error", reject)
      })
    },
    close: function () {
      return new Promise(function (resolve) {
        server.close(function () { resolve() })
      }).then(function () {
        // 关掉游戏数据库 —— 不关的话 WAL 没 checkpoint，
        // 进程退出后会留下 -wal / -shm 残留文件。
        // 外部传入的句柄也一并关掉：调用方可能自己已经关过，
        // closeDbQuietly 会吞掉「已关闭」的异常。
        closeDbQuietly(externalDb)
        closeDbQuietly(lazyDb)
        lazyDb = null
        // study 子应用持有独立的 SQLite 连接，一并关闭，避免句柄泄漏。
        // 重复 close 要幂等：测试会调两次 app.close()。
        if (studyApp && typeof studyApp.close === "function" && !studyClosed) {
          studyClosed = true
          return studyApp.close().then(function () {
            if (wikiState && typeof wikiState.stop === "function") return wikiState.stop()
          })
        }
        if (wikiState && typeof wikiState.stop === "function") return wikiState.stop()
      })
    }
  }
}

module.exports = {
  ROOT: ROOT,
  WEB_DIR: WEB_DIR,
  SHARED_DIR: SHARED_DIR,
  DEFAULT_MOUNTS: DEFAULT_MOUNTS,
  createApp: createApp,
  sendJson: sendJson
}
