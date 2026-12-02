"use strict"
/**
 * capture/browser.js —— 快速捕获浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/components/capture-sheet/index.js:18-92，
 * class 名逐字沿用源页面：wb-capture-backdrop / wb-capture-panel /
 * wb-capture-handle / wb-capture-title / wb-capture-option /
 * wb-capture-symbol / wb-capture-option-copy / wb-capture-cancel。
 * 简报的 cs-* 在源页面不存在，不新造。
 *
 * browser 只负责收集文本与调用 core.submit；按 type 分发的映射在 core。
 * note 类型不写数据（core 的 dispatcher 对 note 为 null），由页面打开编辑器。
 * 页面接入由 Task 10 负责。
 */

const createCore = require("./core.js").create
const ui = require("../../ui.js")
const platform = require("../../platform.js")

/** 兼容测试桩：逐节点摘除 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * 把快速捕获浮层挂到容器上。
 * @param {HTMLElement} container
 * @param {{dispatcher?: object, onChanged?: Function, onClose?: Function}} [opts]
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ dispatcher: options.dispatcher })
  let destroyed = false

  function close () {
    if (options.onClose) options.onClose()
    clearChildren(container)
    destroyed = true
  }

  function pick (type) {
    if (type === "note") {
      close()
      return Promise.resolve()
    }
    const isTodo = type === "todo"
    return platform.showModal({
      title: isTodo ? "记一条待办" : "记一条闪念",
      editable: true,
      placeholderText: isTodo ? "要做什么？" : "此刻的想法…"
    }).then(function (result) {
      if (!result || !result.confirm) return
      const text = String(result.content || "").trim()
      if (!text) return
      core.submit(type, text)
      if (options.onChanged) options.onChanged(core.view())
      platform.showToast({ title: "已记下", icon: "success" })
      close()
    })
  }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const panel = ui.el("section", { class: "wb-capture-panel" }, [
      ui.el("div", { class: "wb-capture-handle" }),
      ui.el("h2", { class: "wb-capture-title", text: vm.title }),
      ui.el("p", { class: "wb-muted", text: vm.sub })
    ])
    vm.options.forEach(function (option) {
      const button = ui.el("button", { class: "wb-capture-option", "data-type": option.type }, [
        ui.el("span", { class: "wb-capture-symbol", text: option.symbol }),
        ui.el("span", { class: "wb-capture-option-copy" }, [
          ui.el("strong", { text: option.label }),
          ui.el("small", { text: option.hint })
        ])
      ])
      button.addEventListener("click", function () { pick(option.type) })
      panel.appendChild(button)
    })
    const cancel = ui.el("button", { class: "btn wb-capture-cancel", text: "取消" })
    cancel.addEventListener("click", close)
    panel.appendChild(cancel)
    container.appendChild(ui.el("div", { class: "wb-capture-backdrop" }, [panel]))
  }

  /** 供页面直接调用（弹层外的快捷入口） */
  function submit (type, text) {
    const vm = core.submit(type, text)
    if (options.onChanged) options.onChanged(vm)
    return vm
  }

  refresh()
  return {
    refresh: refresh,
    submit: submit,
    pick: pick,
    close: close,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
