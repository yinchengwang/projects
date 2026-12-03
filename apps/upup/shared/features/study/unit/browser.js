"use strict"
/**
 * study/unit/browser.js —— 单元页浏览器渲染层（ui/api 注入，题面节点描述由 core 产出）
 * 浏览器从 UMD 全局取 Core；Node 下 module.exports。
 */
;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    const slot = (bucket.unit = bucket.unit || {})
    slot.Browser = factory()
    slot.mount = slot.Browser.mount
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  function resolveCore (opts) {
    if (opts && opts.Core) return opts.Core
    if (typeof module === "object" && module.exports) return require("./core.js")
    const root = typeof globalThis !== "undefined" ? globalThis : this
    const slot = root.StudyHubFeatures && root.StudyHubFeatures.unit
    if (!slot || !slot.Core) throw new Error("study/unit 缺少 Core：core.js 要先加载")
    return slot.Core
  }

  function renderNodes (el, nodes) {
    const out = []
    ;(nodes || []).forEach(function (node) {
      if (!node) return
      if (node.tag === "#text") {
        out.push(document.createTextNode(node.text || ""))
        return
      }
      const attrs = {}
      Object.keys(node.attrs || {}).forEach(function (key) { attrs[key] = node.attrs[key] })
      out.push(el(node.tag, attrs, renderNodes(el, node.children)))
    })
    return out
  }

  function mount (container, opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/unit 渲染层需要注入 api")
    if (!options.ui) throw new Error("study/unit 渲染层需要注入 ui")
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

    function paintResult (vm, box) {
      if (!box) return
      clearContainer(box)
      if (vm.doneText) box.appendChild(el("p", { class: "muted", text: vm.doneText }))
      if (vm.llmText) box.appendChild(el("div", { class: "llm-out", text: vm.llmText }))
      const res = vm.result
      if (!res) {
        box.appendChild(UI.empty("还没跑过", "点上面的按钮跑一次，这里会显示 verdict 与 demo 的输出。"))
        return
      }
      box.appendChild(el("div", { class: "row" }, [
        UI.pill(vm.verdictLabel, vm.verdictTone),
        el("span", {
          class: "muted",
          text: String(res.passed) + "/" + String(res.total) + " 条通过 · " + String(res.durationMs) + " 毫秒",
        }),
      ]))
      box.appendChild(el("p", { class: "verdict-message " + vm.verdictTone, text: String(res.message || "") }))
      const split = Core.splitDemoOutput(res.stdout)
      if (split.hasMarkers) {
        box.appendChild(UI.block({ title: "demo 输出", children: [el("pre", { class: "unit-output", text: split.demoOutput })] }))
      }
      if (split.rest) {
        box.appendChild(UI.block({ title: "脚本输出", children: [el("pre", { class: "unit-output", text: split.rest })] }))
      }
      if (res.failed) {
        box.appendChild(UI.block({
          title: "没过的断言",
          children: [el("p", {
            class: "muted",
            text: "第 " + String(Number(res.failed.index) + 1) + " 条（" + String(res.failed.type) + "）：" + String(res.failed.reason),
          })],
        }))
      }
      if (res.stderr) {
        box.appendChild(UI.block({ title: "错误输出", children: [el("pre", { class: "unit-output", text: String(res.stderr) })] }))
      }
    }

    function refresh () {
      if (destroyed) return
      clearContainer(container)
      const vm = core.view()
      container.appendChild(UI.pageHead({
        eyebrow: "单元 · " + String(vm.trackLabel || "未知轨道"),
        title: String(vm.title || "未命名单元"),
        sub: String(vm.kindLabel || "单元") + " · " + String(vm.statusLabel || "待学") + " · " + String(vm.assertCount || 0) + " 条断言",
      }))
      if (vm.error && !vm.id) {
        container.appendChild(UI.empty("地址不完整", "从单元库里点一个单元进来。"))
        return
      }
      if (vm.error) {
        container.appendChild(el("section", { class: "panel" }, [
          el("h2", { text: "加载失败" }), el("p", { class: "error", text: vm.error }),
        ]))
        return
      }

      const readKids = vm.hasStatement ? renderNodes(el, vm.statementNodes) : [
        UI.empty("这个单元还没有正文", "去 learning 仓的单元文件里补一份讲解，页面会自己显示出来。"),
      ]
      readKids.push(el("div", { class: "row" }, [
        el("button", { class: "btn", id: "unit-ask", text: "问 LLM", onclick: function () { core.ask().then(commit) } }),
        el("button", {
          class: "btn", id: "unit-deepen", text: "深挖一层",
          onclick: function () {
            const question = typeof window !== "undefined" && window.prompt ? window.prompt("想深挖哪个点？留空就再挖一层") : ""
            if (question === null) return
            core.deepen(question).then(commit)
          },
        }),
      ]))
      const readCol = el("div", { class: "unit-col unit-col-read" }, [
        UI.panel({ title: "讲解", children: readKids }),
        UI.panel({
          title: "元信息", className: "quiet",
          children: [UI.kv([
            ["单元 ID", String(vm.id || "")], ["轨道", String(vm.trackLabel || "")],
            ["形态", String(vm.kindLabel || "")], ["状态", String(vm.statusLabel || "")],
            ["难度", String(vm.difficulty || "未标")], ["知识点", (vm.topics || []).join("、") || "无"],
            ["子轨", (vm.subtracks || []).join("、") || "无"],
            ["demo 路径", String(vm.demoPath || "无")], ["断言脚本", String(vm.scriptPath || "无")],
          ])],
        }),
      ])

      const doKids = [UI.statGrid([
        { label: "断言条数", value: String(vm.assertCount || 0) },
        { label: "知识点", value: String((vm.topics || []).length) },
        { label: "状态", value: String(vm.statusLabel || "待学"), tone: String(vm.statusTone || "") },
      ])]
      if (vm.isProblem) {
        const editor = el("textarea", { id: "unit-code", class: "code-editor" })
        editor.value = core.state.code
        editor.addEventListener("input", function () { core.state.code = editor.value })
        doKids.push(el("div", { class: "unit-code-wrap" }, [editor]))
        const picker = el("select", { id: "unit-language" }, [
          el("option", { value: "cpp", text: "C++" }), el("option", { value: "python", text: "Python" }),
        ])
        picker.value = core.state.language
        picker.addEventListener("change", function () { core.state.language = picker.value })
        doKids.push(el("div", { class: "row" }, [
          picker,
          el("button", { class: "btn", id: "unit-judge", text: "提交判题", onclick: function () { core.judge().then(commit) } }),
        ]))
      } else {
        doKids.push(el("div", { class: "row" }, [
          el("button", { class: "btn", id: "unit-run", text: "运行断言", onclick: function () { core.judge().then(commit) } }),
          el("button", { class: "btn", id: "unit-rerun", text: "重新运行", onclick: function () { core.judge().then(commit) } }),
        ]))
      }
      doKids.push(el("div", { class: "row" }, [
        el("button", { class: "btn", id: "unit-complete", text: "完成本单元", onclick: function () { core.complete().then(commit) } }),
      ]))
      const resultBox = el("div", { class: "unit-result", id: "unit-result" })
      paintResult(vm, resultBox)
      doKids.push(resultBox)

      const heroSub = vm.isProblem
        ? "写完代码点「提交判题」，右栏会显示 verdict 与没过的用例。"
        : "点「运行断言」跑一遍 demo，右栏会显示 verdict、demo 的输出与没过的断言。"
      const doCol = el("div", { class: "unit-col unit-col-do" }, [
        UI.hero({ title: "动手做", sub: heroSub, children: doKids }),
      ])
      container.appendChild(el("div", { class: "unit-layout" }, [readCol, doCol]))
    }

    refresh()
    return {
      refresh: refresh,
      unmount: function () { destroyed = true; clearContainer(container) },
      core: core,
      load: function (id) { return core.load(id).then(commit) },
    }
  }

  return { mount: mount }
})
