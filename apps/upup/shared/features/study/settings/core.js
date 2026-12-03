"use strict"
/**
 * study/settings/core.js —— 会话设置逻辑核（零 DOM）
 *
 * 数据来自 GET /study/api/settings；写动作 PUT /study/api/settings。
 * 纯函数 buildPayload / validatePayload 迁自 settings.js；env 自检两行（Python / NumPy）。
 * UMD：浏览器挂 root.StudyHubFeatures.settings.Core，Node 下 module.exports。
 */

;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    ;(bucket.settings = bucket.settings || {}).Core = factory()
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  const TRACK_LABEL = { algorithm: "算法", database: "数据库", ai: "AI" }

  function normalizeTracks (tracks) {
    return (tracks || []).map(function (track) {
      const t = track || {}
      const code = String(t.code || "")
      return {
        code: code,
        label: String(t.label || TRACK_LABEL[code] || code),
        weight: Number(t.weight || 0),
        enabled: t.enabled === false ? false : true,
        unit_count: Number(t.unit_count || 0),
      }
    })
  }

  function weightSum (tracks) {
    let sum = 0
    ;(tracks || []).forEach(function (track) { sum += Number((track && track.weight) || 0) })
    return Math.round(sum * 10000) / 10000
  }

  function buildPayload (fields) {
    const f = fields || {}
    const weights = {}
    const enabled = {}
    Object.keys(f.weights || {}).forEach(function (code) { weights[code] = Number(f.weights[code]) })
    Object.keys(f.enabled || {}).forEach(function (code) { enabled[code] = f.enabled[code] === true })
    const payload = {
      session_count: Number(f.session_count),
      count_trigger_k: Number(f.count_trigger_k),
      track_weights: weights,
      track_enabled: enabled,
    }
    const pythonCmd = f.python_cmd === undefined || f.python_cmd === null ? "" : String(f.python_cmd).trim()
    if (pythonCmd !== "") payload.python_cmd = pythonCmd
    return payload
  }

  function validatePayload (payload) {
    const errors = []
    const p = payload || {}
    const count = Number(p.session_count)
    if (!Number.isInteger(count) || count < 1 || count > 10) errors.push("会话长度必须是 1~10 的整数")
    const k = Number(p.count_trigger_k)
    if (!Number.isInteger(k) || k < 1) errors.push("次数阈值 K 必须是大于等于 1 的整数")
    Object.keys(p.track_weights || {}).forEach(function (code) {
      const w = Number(p.track_weights[code])
      if (!Number.isFinite(w) || w < 0) errors.push("轨权重必须是不小于 0 的数字")
    })
    Object.keys(p.track_enabled || {}).forEach(function (code) {
      if (typeof p.track_enabled[code] !== "boolean") errors.push("轨开关必须是布尔值")
    })
    const pythonCmd = p.python_cmd === undefined || p.python_cmd === null ? "" : String(p.python_cmd).trim()
    if (pythonCmd !== "" && !/^[A-Za-z0-9_:.\-\\/ ]+$/.test(pythonCmd)) {
      errors.push("判题解释器只能是解释器命令（如 python3 / python / py -3），不要带引号或管道")
    }
    return errors
  }

  function envRows (env) {
    const e = env || {}
    return [
      { key: "python", label: "Python 解释器" },
      { key: "numpy", label: "NumPy" },
    ].map(function (def) {
      const item = e[def.key] || {}
      return {
        key: def.key,
        label: def.label,
        ok: item.ok === true,
        detail: String(item.detail || "没检测到"),
      }
    })
  }

  /** env 是一层嵌套对象（python / numpy），逐键浅拷贝一层就够 */
  function copyEnv (env) {
    const out = {}
    Object.keys(env || {}).forEach(function (key) {
      const value = env[key]
      out[key] = value && typeof value === "object" ? Object.assign({}, value) : value
    })
    return out
  }

  function create (opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/settings 核心需要注入 api")
    const api = options.api
    const state = { settings: null, fields: null, saved: false, error: "", status: "" }

    function view () {
      const cfg = state.settings || {}
      const tracks = normalizeTracks(cfg.tracks)
      const sessionCfg = cfg.session || {}
      const reviewCfg = cfg.review || {}
      return {
        // 一律浅拷贝：browser 会把 vm.fields / vm.tracks 里的对象拿去绑输入框，
        // 直接给内部引用等于让「改 vm」变成「改内部状态」。
        // session / review / env 是被渲染读到的嵌套层，各再拷一层。
        settings: Object.assign({}, cfg, {
          session: Object.assign({}, cfg.session),
          review: Object.assign({}, cfg.review),
          env: copyEnv(cfg.env),
          tracks: Array.isArray(cfg.tracks)
            ? cfg.tracks.map(function (track) { return Object.assign({}, track) })
            : cfg.tracks,
        }),
        tracks: tracks,
        weightSum: weightSum(tracks),
        session: Object.assign({}, sessionCfg),
        review: Object.assign({}, reviewCfg),
        env: copyEnv(cfg.env),
        envRows: envRows(cfg.env),
        fields: state.fields ? Object.assign({}, state.fields) : state.fields,
        saved: state.saved,
        error: state.error,
        status: state.status,
      }
    }

    function load () {
      return api.getJson("/study/api/settings").then(function (settings) {
        state.settings = settings || {}
        const cfg = state.settings
        const tracks = normalizeTracks(cfg.tracks)
        const fields = {
          session_count: Number((cfg.session || {}).default_count || 3),
          count_trigger_k: Number((cfg.review || {}).count_trigger_k || 5),
          weights: {}, enabled: {},
          python_cmd: String(((cfg.env || {}).python || {}).cmd || ""),
        }
        tracks.forEach(function (track) {
          fields.weights[track.code] = track.weight
          fields.enabled[track.code] = track.enabled
        })
        state.fields = fields
        state.error = ""
        return view()
      }).catch(function (err) { state.error = String((err && err.message) || err); return view() })
    }

    function save (fields) {
      if (fields) state.fields = fields
      const payload = buildPayload(state.fields)
      const errors = validatePayload(payload)
      if (errors.length > 0) {
        state.status = errors.join("；")
        return Promise.resolve(view())
      }
      return api.putJson("/study/api/settings", payload).then(function () {
        state.saved = true
        state.status = "已保存，下一次会话按新设置排。"
        return view()
      }).catch(function (err) {
        state.status = String((err && err.message) || err)
        return view()
      })
    }

    return {
      view: view, load: load, save: save, state: state,
      normalizeTracks: normalizeTracks, weightSum: weightSum,
      buildPayload: buildPayload, validatePayload: validatePayload, envRows: envRows,
    }
  }

  return {
    create: create, normalizeTracks: normalizeTracks, weightSum: weightSum,
    buildPayload: buildPayload, validatePayload: validatePayload, envRows: envRows,
  }
})
