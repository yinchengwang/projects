"use strict"
/**
 * capture/core.js —— 快速捕获逻辑核（零 DOM）
 *
 * 数据写入由注入的 dispatcher 按 type 分发到对应 store 的 add；
 * core 不直接引用任何写操作模块，测试里可传 fake store 映射。
 * 选项与文案来自 components/capture-sheet/index.js:23-24、57-61。
 */

const stores = require("../../workbench/stores.js")
const dateUtil = require("../../core/date.js")

/** 源页面三个选项的逐字文案（type / label / hint / symbol） */
const OPTIONS = [
  { type: "todo", label: "待办", hint: "记下要完成的事情", symbol: "✓" },
  { type: "insight", label: "闪念", hint: "记录灵感与念头", symbol: "✦" },
  { type: "note", label: "笔记", hint: "打开完整笔记编辑器", symbol: "文" }
]

/** 真实存储分发：type → 该域的 add（note 不创建数据，由页面打开编辑器） */
function defaultDispatcher () {
  return {
    todo: function (text) {
      stores.todos.add({
        title: text, done: false, priority: "med",
        category: "work", dueDate: dateUtil.todayStr()
      })
    },
    insight: function (text) {
      stores.insights.add({ content: text, tags: [], pinned: false, archived: false })
    },
    snippet: function (text) {
      stores.snippets.add({ title: text, code: text, description: "" })
    },
    note: null
  }
}

/**
 * 创建快速捕获逻辑核。
 * @param {{dispatcher?: object}} [opts] dispatcher 为 type → function(text) 的映射
 */
function create (opts) {
  const options = opts || {}
  const dispatcher = options.dispatcher || defaultDispatcher()
  const counts = { todo: 0, insight: 0, snippet: 0, note: 0 }
  let lastType = null

  function view () {
    return {
      title: "快速捕获",
      sub: "先记下来，稍后再整理。",
      options: OPTIONS.map(function (o) { return Object.assign({}, o) }),
      counts: Object.assign({}, counts),
      lastType: lastType
    }
  }

  /** 收集文本与分发都在这里；空内容、note、未知类型不写任何 store */
  function submit (type, text) {
    const content = String(text || "").trim()
    if (!content) return view()
    const handler = dispatcher[type]
    if (typeof handler !== "function") return view()
    handler(content)
    if (Object.prototype.hasOwnProperty.call(counts, type)) counts[type] += 1
    lastType = type
    return view()
  }

  return { view: view, submit: submit }
}

module.exports = { create: create }
