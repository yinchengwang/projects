"use strict"
/**
 * settings/browser.js —— 设置浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/profile/index.js:34-72 的资料/外观段，
 * class 名逐字沿用源页面：wb-profile-avatar / wb-profile-name / wb-label /
 * wb-choice-row / wb-choice / wb-color / wb-toggle / wb-input / wb-field / panel。
 * 简报的 wb-settings-* 在源页面不存在，不新造。
 *
 * 主题字段只交给 core 存数据；实际换肤由页面 withTheme 处理。
 * 页面接入由 Task 10 负责，这里不做数据导出/清空等页面级操作。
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
 * 把设置功能挂到容器上。
 * @param {HTMLElement} container
 * @param {{store?: object, onChanged?: Function}} [opts]
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store })
  let destroyed = false
  let editing = false

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit () { refresh(); notify(core.view()) }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()

    const profileChildren = [
      ui.el("div", { class: "wb-profile-avatar", text: vm.initial }),
      ui.el("div", { class: "wb-profile-name", text: vm.profile.nickname || "DevBencHer" }),
      ui.el("p", { class: "wb-muted", text: vm.profile.role || "个人资料与偏好设置" })
    ]
    if (!editing) {
      profileChildren.push(ui.el("button", {
        class: "btn", text: "编辑资料",
        onclick: function () { editing = true; refresh() }
      }))
    } else {
      const inputs = []
      const fields = [
        ["昵称", "nickname", vm.profile.nickname],
        ["角色", "role", vm.profile.role],
        ["座右铭", "motto", vm.profile.motto],
        ["简介", "bio", vm.profile.bio]
      ].map(function (f) {
        const input = ui.el("input", { class: "wb-input", value: f[2] || "", placeholder: f[0] })
        input.setAttribute("data-field", f[1])
        inputs.push(input)
        return ui.el("label", { class: "wb-field" }, [ui.el("span", { text: f[0] }), input])
      })
      fields.push(ui.el("button", {
        class: "btn primary", text: "保存",
        onclick: function () {
          const patch = {}
          inputs.forEach(function (input) {
            patch[input.getAttribute("data-field")] = String(input.value || "").trim()
          })
          const next = core.updateProfile(patch)
          if (next.profile.nickname !== vm.profile.nickname || patch.nickname === String(vm.profile.nickname || "").trim()) {
            editing = false
            commit()
          } else {
            platform.showToast({ title: "昵称不能为空", icon: "none" })
          }
        }
      }))
      fields.push(ui.el("button", {
        class: "btn", text: "取消",
        onclick: function () { editing = false; refresh() }
      }))
      profileChildren.push(ui.el("div", {}, fields))
    }

    const themeButtons = vm.themes.map(function (t) {
      const button = ui.el("button", {
        class: "wb-choice" + (t.active ? " is-active" : ""),
        text: t.label,
        "data-theme": t.key
      })
      button.addEventListener("click", function () {
        core.updateTheme(t.key)
        platform.showToast({ title: "主题：" + t.label, icon: "none" })
        commit()
      })
      return button
    })
    const colorButtons = vm.colors.map(function (c) {
      const button = ui.el("button", {
        class: "wb-color" + (c.active ? " is-active" : ""),
        text: c.label,
        "data-color": c.key
      })
      button.addEventListener("click", function () {
        core.updateTheme(undefined, c.key)
        platform.showToast({ title: "主题色：" + c.label, icon: "none" })
        commit()
      })
      return button
    })
    const appearance = [
      ui.el("p", { class: "wb-label", text: "主题模式" }),
      ui.el("div", { class: "wb-choice-row" }, themeButtons),
      ui.el("p", { class: "wb-label", text: "主题色" }),
      ui.el("div", { class: "wb-choice-row" }, colorButtons),
      ui.el("label", { class: "wb-toggle" }, [
        ui.el("span", { text: "触感反馈" }),
        ui.el("input", { type: "checkbox", checked: vm.haptics ? "checked" : "" })
      ])
    ]

    container.appendChild(ui.pageHead({ title: vm.title, sub: "资料、外观与偏好设置" }))
    container.appendChild(ui.panel({ title: "个人资料", children: profileChildren }))
    container.appendChild(ui.panel({ title: "外观偏好", children: appearance }))
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
