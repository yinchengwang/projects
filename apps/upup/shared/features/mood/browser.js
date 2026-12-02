"use strict"
/**
 * mood/browser.js —— 心情打卡浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/dashboard/index.js 的心情段落，
 * class 名逐字保留（wb-moods / wb-mood / is-active）。
 */

const createCore = require("./core.js").create
const ui = require("../../ui.js")
const platform = require("../../platform.js")

/**
 * 清空容器。
 *
 * 不用 `container.innerHTML = ""`：测试桩（tests/web/dom-stub.js）的节点是普通对象，
 * innerHTML 赋值不会动 children，浏览器里又与「逐个摘除子节点」等价。
 * 这里按子节点逐个 removeChild，浏览器与桩两种环境都成立。
 * @param {object} node 容器节点
 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * 把心情功能挂到容器上。
 * @param {HTMLElement} container
 * @param {{store?: object, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store })
  let destroyed = false

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const buttons = vm.levels.map(function (item) {
      const button = ui.el("button", {
        class: "wb-mood" + (item.active ? " is-active" : ""),
        "data-level": String(item.level),
        text: item.label
      })
      button.addEventListener("click", function () {
        const next = core.set(item.level)
        platform.vibrateShort({ type: "light" })
        platform.showToast({ title: "已记录：" + vm.levels.filter(function (l) {
          return l.level === item.level
        })[0].label.replace(/^[^\s]+\s/, ""), icon: "none" })
        refresh()
        if (options.onChanged) options.onChanged(next)
      })
      return button
    })
    container.appendChild(ui.el("div", { class: "wb-moods" }, buttons))
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
