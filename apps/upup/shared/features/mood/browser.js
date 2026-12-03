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
    ui.clear(container)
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
    unmount: function () { destroyed = true; ui.clear(container) },
    core: core
  }
}

module.exports = { mount: mount }
