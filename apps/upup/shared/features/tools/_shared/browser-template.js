"use strict"
/**
 * tools/_shared/browser-template.js —— 离线工具的通用渲染模板
 *
 * 渲染形状遵循源页面 client/workbench/pages/tools/index.js 的面板：
 * 输入在上、输出在下；class 逐字沿用源页面真实存在的 wb-input / wb-textarea /
 * wb-output / wb-actions / wb-tool-panel / btn；动作按钮只用 btn + data-action。
 *
 * spec 字段：
 *   label / placeholder / noInput / secondaryPlaceholder / runAction / runLabel
 *   modes: [{key,label}]        单选项，data-action="mode-<key>"
 *   flags: ["g","i"]            多选项，data-action="flag-<flag>"
 *   extraActions: [{action,label,onClick(ctx)}]
 *   readArgs(ctx) → 传给 core.run 的参数数组
 *   ctx: {primary, secondary, mode, flags, container}
 */

const ui = require("../../../ui.js")

/** 兼容 DOM 桩：逐节点摘除，不用 innerHTML 清空 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * 构造一个工具的挂载函数。
 * @param {Function} createCore core.js 的 create
 * @param {object} spec 渲染与取参配置
 */
function createMount (createCore, spec) {
  return function mount (container, opts) {
    const options = opts || {}
    const core = createCore(options)
    let destroyed = false
    let output = ""
    let error = ""
    let mode = spec.modes && spec.modes.length ? spec.modes[0].key : ""
    const flags = spec.defaultFlags ? spec.defaultFlags.slice() : []

    function renderOutput () {
      const pre = findByClass(container, "wb-output")
      if (pre) pre.textContent = error || output
    }

    function refresh () {
      if (destroyed) return
      clearChildren(container)

      const children = []
      let primary = null
      let secondary = null
      if (!spec.noInput) {
        primary = ui.el("textarea", {
          class: "wb-textarea",
          "data-role": "primary-input",
          placeholder: spec.placeholder || "输入待处理内容…"
        })
        if (options.initialInput !== undefined) primary.value = String(options.initialInput)
        children.push(primary)
      }
      if (spec.secondaryPlaceholder) {
        secondary = ui.el("textarea", {
          class: "wb-textarea",
          "data-role": "secondary-input",
          placeholder: spec.secondaryPlaceholder
        })
        children.push(secondary)
      }
      if (spec.extraActions && spec.extraActions.length) {
        children.push(ui.el("div", { class: "wb-actions" }, spec.extraActions.map(function (a) {
          const btn = ui.el("button", {
            class: "btn", "data-action": a.action, text: a.label
          })
          btn.addEventListener("click", function () {
            if (a.onClick) a.onClick({ primary: primary, secondary: secondary, container: container })
          })
          return btn
        })))
      }
      if (spec.modes && spec.modes.length) {
        const modeRow = ui.el("div", { class: "wb-actions" }, spec.modes.map(function (m) {
          const btn = ui.el("button", {
            class: "btn" + (m.key === mode ? " primary" : ""),
            "data-action": "mode-" + m.key,
            text: m.label
          })
          btn.addEventListener("click", function () {
            mode = m.key
            // children 在真实浏览器里是 HTMLCollection —— 没有 forEach / pop 之类数组方法，
            // 只能按下标循环（测试桩把它实现成数组，才让这类写法一直没暴露）。
            if (modeRow) {
              for (let i = 0; i < modeRow.children.length; i++) modeRow.children[i].className = "btn"
            }
            btn.className = "btn primary"
          })
          return btn
        }))
        children.push(modeRow)
      }
      if (spec.flags && spec.flags.length) {
        children.push(ui.el("div", { class: "wb-actions" }, spec.flags.map(function (f) {
          const btn = ui.el("button", {
            class: "btn" + (flags.indexOf(f) >= 0 ? " primary" : ""),
            "data-action": "flag-" + f,
            text: f
          })
          btn.addEventListener("click", function () {
            const i = flags.indexOf(f)
            if (i >= 0) flags.splice(i, 1)
            else flags.push(f)
            btn.className = "btn" + (i < 0 ? " primary" : "")
          })
          return btn
        })))
      }
      children.push(ui.el("pre", { class: "wb-output", text: error || output }))

      const runButton = ui.el("button", {
        class: "btn primary",
        "data-action": spec.runAction || "run",
        text: spec.runLabel || "运行",
        onclick: function () {
          const ctx = {
            primary: primary ? primary.value : "",
            secondary: secondary ? secondary.value : "",
            mode: mode,
            flags: flags.slice(),
            container: container
          }
          const args = spec.readArgs ? spec.readArgs(ctx) : []
          const result = core.run.apply(core, args)
          if (result && result.ok) {
            output = String(result.output === undefined ? "" : result.output)
            error = ""
          } else {
            output = ""
            error = (result && result.error) || "运行失败"
          }
          renderOutput()
          if (options.onChanged) options.onChanged(result)
        }
      })
      children.push(runButton)

      container.appendChild(ui.el("div", { class: "wb-tools" }, [
        ui.pageHead({ title: spec.label, sub: "离线运行，数据不离开本机。" }),
        ui.panel({ title: spec.label, className: "wb-tool-panel", children: children })
      ]))
    }

    refresh()
    return {
      refresh: refresh,
      unmount: function () { destroyed = true; clearChildren(container) },
      core: core
    }
  }
}

/** 按精确 class token 查找第一个节点 */
function findByClass (node, cls) {
  function walk (n) {
    if (String(n.className || "").split(/\s+/).indexOf(cls) >= 0) return n
    for (const child of (n.children || [])) {
      const found = walk(child)
      if (found) return found
    }
    return null
  }
  return walk(node)
}

module.exports = { createMount: createMount, findByClass: findByClass }
