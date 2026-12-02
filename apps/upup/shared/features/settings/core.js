"use strict"
/**
 * settings/core.js —— 设置逻辑核（零 DOM）
 *
 * 数据来自 shared/workbench/stores.js 的 settings 域（对象存储，不是列表），
 * 可注入测试替身。主题字段只存数据，实际换肤由页面 withTheme 处理。
 * 字段来源：shared/workbench/stores.js:28-45 与 profile/index.js:83-105。
 */

const stores = require("../../workbench/stores.js")
const constants = require("../../core/constants.js")

/** 纯数据 → 视图模型；每次造新对象，对象存储 get() 的快照也不外泄 */
function toVm (data) {
  const theme = data.theme || "auto"
  const primaryColor = data.primaryColor || "sky"
  const profile = data.profile || {}
  return {
    title: "我的",
    theme: theme,
    primaryColor: primaryColor,
    profile: Object.assign({}, profile),
    initial: String(profile.nickname || "DevBencHer").charAt(0).toUpperCase(),
    haptics: data.enableHaptics !== false,
    reminderTime: data.reminderTime || "09:00",
    themes: constants.THEME_MODES.map(function (t) {
      return { key: t.key, label: t.label, active: t.key === theme }
    }),
    colors: constants.PRIMARY_COLORS.map(function (c) {
      return {
        key: c.key,
        label: c.label,
        swatch: theme === "dark" ? c.dark : c.light,
        active: c.key === primaryColor
      }
    })
  }
}

/**
 * 创建设置逻辑核。
 * @param {{store?: object}} [opts]
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.settings

  /** 真实对象存储的方法是 patch；测试替身 createFakeObjectStore 的方法是 update */
  function write (patch) {
    if (typeof store.patch === "function") return store.patch(patch)
    return store.update(patch)
  }

  function view () { return toVm(store.get()) }

  /** 只改数据；页面拿 vm.theme / vm.primaryColor 调 withTheme 换肤 */
  function updateTheme (theme, color) {
    const patch = {}
    if (theme !== undefined && theme !== null) patch.theme = String(theme)
    if (color !== undefined && color !== null) patch.primaryColor = String(color)
    if (Object.keys(patch).length) write(patch)
    return toVm(store.get())
  }

  function updateProfile (patch) {
    const input = patch || {}
    const current = store.get()
    const merged = Object.assign({}, current.profile || {}, input)
    const nickname = String(merged.nickname || "").trim()
    if (nickname) {
      write({ profile: Object.assign({}, merged, { nickname: nickname }) })
    }
    return toVm(store.get())
  }

  return {
    view: view, updateTheme: updateTheme, updateProfile: updateProfile
  }
}

module.exports = { create: create }
