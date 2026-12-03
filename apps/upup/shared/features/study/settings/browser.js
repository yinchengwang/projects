"use strict"
/**
 * study/settings/browser.js —— 设置页浏览器渲染层（ui/api 注入）
 * 浏览器从 UMD 全局取 Core；Node 下 module.exports。
 */
;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    const slot = (bucket.settings = bucket.settings || {})
    slot.Browser = factory()
    slot.mount = slot.Browser.mount
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  function resolveCore (opts) {
    if (opts && opts.Core) return opts.Core
    if (typeof module === "object" && module.exports) return require("./core.js")
    const root = typeof globalThis !== "undefined" ? globalThis : this
    const slot = root.StudyHubFeatures && root.StudyHubFeatures.settings
    if (!slot || !slot.Core) throw new Error("study/settings 缺少 Core：core.js 要先加载")
    return slot.Core
  }

  function mount (container, opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/settings 渲染层需要注入 api")
    if (!options.ui) throw new Error("study/settings 渲染层需要注入 ui")
    const el = options.ui.el
    const UI = options.ui
    const core = resolveCore(options).create({ api: options.api })
    let destroyed = false

    /**
     * 清空容器。
     *
     * study 的 UI 是注入的（options.ui），契约里没有 clear；注入方（client/study/ui.js）
     * 若有 clear 就用它，否则退到本地实现 —— 这样测试里的 fake ui 不必被迫实现 clear。
     * 不用 innerHTML=""：测试桩的节点是普通对象，赋值不会清空 children。
     */
    function clearContainer (container) {
      if (options.ui && typeof options.ui.clear === "function") return options.ui.clear(container)
      if (!container || !container.children) return
      if (typeof container.removeChild === "function") {
        while (container.children.length) container.removeChild(container.children[0])
      } else {
        container.children.length = 0
      }
    }

    function notify (vm) { if (options.onChanged) options.onChanged(vm) }
    function commit (vm) { refresh(); notify(vm) }

    function refresh () {
      if (destroyed) return
      clearContainer(container)
      const vm = core.view()
      container.appendChild(UI.pageHead({
        eyebrow: "学习中枢", title: "设置",
        sub: "会话长度、跨轨权重、复习次数阈值——改完保存，下一次会话按新设置排。",
      }))
      if (vm.error && !vm.fields) {
        container.appendChild(el("section", { class: "panel" }, [
          el("h2", { text: "加载失败" }), el("p", { class: "error", text: vm.error }),
        ]))
        return
      }
      const fields = vm.fields || {}
      const sessionCfg = vm.session || {}
      const countInput = el("input", {
        type: "number", min: String(sessionCfg.min_count || 1), max: String(sessionCfg.max_count || 10),
        "data-field": "session_count", class: "setting-input",
      })
      countInput.value = String(fields.session_count || 3)
      countInput.addEventListener("change", function () { fields.session_count = Number(countInput.value) })
      const statusNode = el("p", { class: vm.status ? (vm.saved ? "ok-text" : "error") : "muted", text: vm.status || "" })
      container.appendChild(UI.hero({
        title: "每次学几个",
        sub: "会话长度按单元数计，不按天数。",
        children: [
          UI.statGrid([
            { label: "当前", value: (fields.session_count || 3) + " 个单元", tone: "accent" },
            { label: "可选范围", value: (sessionCfg.min_count || 1) + "~" + (sessionCfg.max_count || 10) + " 个" },
            { label: "生效时机", value: "下一次会话" },
          ]),
          el("div", { class: "setting-row" }, [
            el("span", { class: "setting-name", text: "每次学几个" }), countInput,
          ]),
          el("div", { class: "row" }, [
            el("button", {
              class: "primary", text: "保存设置",
              onclick: function () { core.save(fields).then(commit) },
            }),
          ]),
          statusNode,
        ],
      }))

      const trackChildren = vm.tracks.map(function (track) {
        const weightInput = el("input", {
          type: "number", step: "0.05", min: "0", max: "1",
          "data-field": "weight:" + track.code, class: "setting-input",
        })
        weightInput.value = String(track.weight)
        weightInput.addEventListener("change", function () { fields.weights[track.code] = Number(weightInput.value) })
        const toggle = el("input", { type: "checkbox", "data-field": "enabled:" + track.code, class: "setting-input" })
        toggle.checked = track.enabled
        toggle.addEventListener("change", function () { fields.enabled[track.code] = toggle.checked === true })
        return el("div", { class: "setting-row" }, [
          el("span", { class: "setting-name", text: track.label }), weightInput, toggle,
        ])
      })
      trackChildren.push(el("p", {
        class: "faint", text: "权重合计 " + vm.weightSum + "。权重是相对值，不用凑成 1。",
      }))
      container.appendChild(UI.panel({ title: "跨轨权重", children: trackChildren }))

      const kInput = el("input", { type: "number", min: "1", step: "1", "data-field": "count_trigger_k", class: "setting-input" })
      kInput.value = String(fields.count_trigger_k || 5)
      kInput.addEventListener("change", function () { fields.count_trigger_k = Number(kInput.value) })
      container.appendChild(UI.panel({
        title: "复习次数阈值",
        children: [el("div", { class: "setting-row" }, [
          el("span", { class: "setting-name", text: "学几个就复习" }), kInput,
        ])],
      }))

      const pythonInput = el("input", {
        type: "text", id: "setting-python-cmd", "data-field": "python_cmd", class: "setting-input",
        placeholder: "留空 = 自动探测（python3 / python / py -3）",
      })
      pythonInput.value = String(fields.python_cmd || "")
      pythonInput.addEventListener("change", function () { fields.python_cmd = String(pythonInput.value).trim() })
      const envChildren = [el("div", { class: "setting-row" }, [
        el("span", { class: "setting-name", text: "判题解释器" }), pythonInput,
      ])].concat(vm.envRows.map(function (row) {
        return el("div", { class: "setting-row" }, [
          el("span", { class: "setting-name", text: row.label }),
          UI.pill(row.ok ? "已就绪" : "缺失", row.ok ? "ok" : "bad"),
          el("span", { class: "setting-hint", text: row.detail }),
        ])
      }))
      container.appendChild(UI.panel({ title: "环境自检", className: "quiet", children: envChildren }))
    }

    refresh()
    return {
      refresh: refresh,
      unmount: function () { destroyed = true; clearContainer(container) },
      core: core,
      load: function () { return core.load().then(commit) },
    }
  }

  return { mount: mount }
})
