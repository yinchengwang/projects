"use strict"
/**
 * study/session/core.js —— 会话逻辑核（零 DOM）
 *
 * study 的数据都在后端，core 持有注入的 api 引用并维护本地状态，
 * 所有取数动作返回 Promise<视图模型>。api 形如：
 *   { getJson(path), postJson(path, body) }
 * 真实端点带 /study/api 前缀（外层 server 剥掉 /study 后转 study 子应用）。
 *
 * UMD：浏览器里挂 root.StudyHubFeatures.session.Core，Node 下照常 module.exports。
 */

;(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory()
  } else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    const slot = (bucket.session = bucket.session || {})
    slot.Core = factory()
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  /** 轨代码 → 中文标签（与 client/study/pages/session.js 同一份口径） */
  const TRACK_LABEL = { algorithm: "算法", database: "数据库", ai: "AI" }

  /** 队列状态 → 符号 / 中文 / 样式类 / 色调 */
  const STATE_TEXT = {
    done: { mark: "✓", label: "已完成", cls: "queue-done", tone: "ok" },
    current: { mark: "▶", label: "正在学", cls: "queue-current", tone: "warn" },
    pending: { mark: "○", label: "还没开始", cls: "queue-pending", tone: "" },
    skipped: { mark: "—", label: "已跳过", cls: "queue-skipped", tone: "" },
  }

  /** 库里存的是 JSON 字符串，接口也可能给数组，两种都收 */
  function parseTracks (value) {
    if (Array.isArray(value)) {
      return value.map(function (v) { return String(v) })
    }
    if (typeof value === "string" && value !== "") {
      try {
        const parsed = JSON.parse(value)
        if (Array.isArray(parsed)) {
          return parsed.map(function (v) { return String(v) })
        }
      } catch (err) {
        return value.split(",").map(function (v) { return v.trim() })
          .filter(function (v) { return v !== "" })
      }
    }
    return []
  }

  /** 一行队列 → 给界面看的描述（纯函数） */
  function describeQueueItem (item, index) {
    const it = item || {}
    const state = String(it.state || "pending")
    const conf = STATE_TEXT[state] || STATE_TEXT.pending
    const seq = Number(it.seq)
    return {
      seq: seq > 0 ? seq : Number(index) + 1,
      unit_id: String(it.unit_id || ""),
      title: String(it.title || it.unit_id || ""),
      track: String(it.track || ""),
      state: state,
      mark: conf.mark,
      label: conf.label,
      tone: conf.tone,
      cls: conf.cls,
    }
  }

  /** 队列概况：共几个、做完几个、正在学几个、还剩几个 */
  function queueSummary (rows) {
    const list = rows || []
    let done = 0
    let current = 0
    list.forEach(function (row) {
      if (row.state === "done") done += 1
      else if (row.state === "current") current += 1
    })
    return { total: list.length, done: done, current: current, left: list.length - done }
  }

  /** 每轨这次排了几个、该轨一共能学几个 */
  function trackSummary (tracks, rows) {
    const queue = rows || []
    return (tracks || []).map(function (track) {
      const t = track || {}
      const code = String(t.code || "")
      let planned = 0
      queue.forEach(function (row) {
        if (row.track === code) planned += 1
      })
      return {
        code: code,
        label: String(t.label || TRACK_LABEL[code] || code),
        planned: planned,
        unit_count: Number(t.unit_count || 0),
        enabled: t.enabled === false ? false : true,
      }
    })
  }

  /** 接口 warnings 摊平成可显示的句子 */
  function warningsText (payload) {
    const list = payload && Array.isArray(payload.warnings) ? payload.warnings : []
    return list.map(function (w) { return String(w || "").trim() })
      .filter(function (w) { return w !== "" })
  }

  /**
   * 页面状态：idle / empty-pool / done / active。
   * GET /api/session 返回最新一条会话（含 done 项），不能用 queue.length===0 判「学完」。
   */
  function pageState (payload, summary) {
    const p = payload || {}
    if (!p.session) return "idle"
    const total = summary ? Number(summary.total || 0) : 0
    const left = summary ? Number(summary.left || 0) : 0
    if (total === 0) return "empty-pool"
    if (left === 0) return "done"
    return "active"
  }

  /**
   * 创建会话逻辑核。
   * @param {{api: {getJson: Function, postJson: Function}}} opts
   * @returns {{load: Function, start: Function, submit: Function, pause: Function,
   *            view: Function, state: object}}
   */
  function create (opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/session 核心需要注入 api")
    const api = options.api
    const state = { payload: null, settings: null, loading: false, error: "", extraWarnings: [] }

    /** 纯数据 → 视图模型（每次返回全新对象） */
    function view () {
      const payload = state.payload || {}
      const rows = (payload.queue || []).map(describeQueueItem)
      const summary = queueSummary(rows)
      const session = payload.session || {}
      const cfg = state.settings || {}
      const sessionCfg = cfg.session || {}
      let totalUnits = 0
      ;((cfg.tracks) || []).forEach(function (track) {
        totalUnits += Number((track && track.unit_count) || 0)
      })
      return {
        // 浅拷贝：session / settings 直传内部引用时，调用方改 vm 就改到了 state.payload
        session: Object.assign({}, session, {
          tracks: Array.isArray(session.tracks) ? session.tracks.slice() : session.tracks,
        }),
        queue: rows,
        queueLength: rows.length,
        summary: summary,
        tracks: trackSummary(cfg.tracks, rows),
        settings: Object.assign({}, cfg, {
          session: Object.assign({}, cfg.session),
          tracks: Array.isArray(cfg.tracks)
            ? cfg.tracks.map(function (track) { return Object.assign({}, track) })
            : cfg.tracks,
        }),
        defaultCount: Number(sessionCfg.default_count || 3),
        totalUnits: totalUnits,
        totalTracks: parseTracks(session.tracks).map(function (code) {
          return TRACK_LABEL[code] || code
        }),
        notice: String(payload.notice || ""),
        warnings: warningsText(payload).concat(state.extraWarnings),
        status: pageState(payload, summary),
        loading: state.loading,
        error: state.error,
      }
    }

    /** 拉取会话与设置，并发请求；任一失败写入 error 并返回当前 view（不抛出） */
    function load () {
      state.loading = true
      state.error = ""
      return Promise.all([
        api.getJson("/study/api/session"),
        api.getJson("/study/api/settings"),
      ]).then(function (results) {
        state.payload = results[0] || {}
        state.settings = results[1] || {}
        state.loading = false
        return view()
      }).catch(function (err) {
        state.loading = false
        state.error = String((err && err.message) || err)
        return view()
      })
    }

    /** start 响应里的 warnings 要带到下一屏，否则用户只看到按了没反应 */
    function start (count) {
      return api.postJson("/study/api/session/start", { n: count }).then(function (started) {
        state.extraWarnings = started && Array.isArray(started.warnings) ? started.warnings.slice() : []
        return load()
      })
    }

    function submit (unitId) {
      return api.postJson("/study/api/session/submit", { unit_id: unitId }).then(load)
    }

    function pause () {
      return api.postJson("/study/api/session/pause", {}).then(load)
    }

    return {
      load: load, start: start, submit: submit, pause: pause,
      view: view, state: state,
      buildQueueRows: function (queue) { return (queue || []).map(describeQueueItem) },
      queueSummary: queueSummary, trackSummary: trackSummary,
      noticeText: function (payload, summary) {
        const given = String((payload && payload.notice) || "")
        if (given !== "") return given
        const left = summary ? Number(summary.left || 0) : 0
        return left > 0 ? "还有 " + left + " 个没做完" : ""
      },
      pageState: pageState, warningsText: warningsText, parseTracks: parseTracks,
    }
  }

  return { create: create }
})
