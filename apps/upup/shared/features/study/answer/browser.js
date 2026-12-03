"use strict"
/**
 * study/answer/browser.js —— 作答页浏览器渲染层（ui/api 注入；页面已退役，功能类保留可测）
 */
;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    const slot = (bucket.answer = bucket.answer || {})
    slot.Browser = factory()
    slot.mount = slot.Browser.mount
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  function resolveCore (opts) {
    if (opts && opts.Core) return opts.Core
    if (typeof module === "object" && module.exports) return require("./core.js")
    const root = typeof globalThis !== "undefined" ? globalThis : this
    const slot = root.StudyHubFeatures && root.StudyHubFeatures.answer
    if (!slot || !slot.Core) throw new Error("study/answer 缺少 Core：core.js 要先加载")
    return slot.Core
  }

  function mount (container, opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/answer 渲染层需要注入 api")
    if (!options.ui) throw new Error("study/answer 渲染层需要注入 ui")
    const el = options.ui.el
    const UI = options.ui
    const Core = resolveCore(options)
    const core = Core.create({ api: options.api })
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
        eyebrow: "作答", title: vm.problem.title || "作答",
        sub: "读题 → 写代码 → 提交判题；没通过就把错因写进订正。",
      }))
      const statementKids = [
        UI.kv([
          ["ID", vm.problem.id || ""], ["难度", vm.problem.difficulty || ""],
          ["知识点", (vm.problem.topics || []).join("、")], ["用例数", String(vm.totalCases)],
        ]),
        el("pre", { class: "statement", text: vm.statement || "（题面为空）" }),
      ]
      container.appendChild(UI.panel({ title: "题目", children: statementKids }))

      const code = el("textarea", { id: "judge-code", class: "code", rows: "18" })
      code.value = options.code || ""
      code.addEventListener("input", function () { core.state.codeDraft = code.value })
      const result = el("div", { class: "result", id: "judge-result" })
      container.appendChild(UI.hero({
        title: "我的代码",
        children: [
          el("p", { class: "muted", text: "判题契约：提交完整的 stdin→stdout 程序，必须自己写 main()。" }),
          code,
          el("div", { class: "row" }, [
            el("button", {
              id: "judge-submit", class: "primary", text: "提交判题",
              onclick: function () {
                core.attempt({ code: code.value, language: options.language || "cpp", mode: "solve" }).then(commit)
              },
            }),
          ]),
          result,
        ],
      }))
      if (vm.verdictPanel.verdict) {
        result.appendChild(UI.block({
          title: "判题结果",
          children: [
            UI.pill(vm.verdictPanel.verdict, vm.verdictPanel.tone),
            UI.statGrid(vm.verdictPanel.rows.map(function (row) { return { label: row.label, value: row.value } })),
          ],
        }))
      }
      if (vm.error) {
        container.appendChild(el("section", { class: "panel" }, [
          el("h2", { text: "加载失败" }), el("p", { class: "error", text: vm.error }),
        ]))
      }
    }

    refresh()
    return {
      refresh: refresh,
      unmount: function () { destroyed = true; clearContainer(container) },
      core: core,
      load: function (id) { return core.load(id).then(commit) },
      loadBank: function () { return core.loadBank().then(commit) },
    }
  }

  return { mount: mount }
})
