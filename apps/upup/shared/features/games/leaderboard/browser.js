"use strict"
/**
 * games/leaderboard/browser.js —— 排行榜浏览器渲染层
 *
 * 渲染代码迁自 client/games/pages/leaderboard.js，class 逐字沿用
 * （games-page / game-select / game-toolbar / game-rank-list / game-rank-row /
 * is-top / game-rank-no / game-rank-score / game-rank-meta / game-rank-foot /
 * game-rank-foot-wrap）。名次由 core 算（同分并列、跳号）。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")

function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{api?: object, seed?: Array, games?: Array, onChanged?: Function}} opts
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ api: options.api, seed: options.seed, game: options.game })
  const games = options.games || [
    { key: "snake", label: "贪吃蛇" }, { key: "sudoku", label: "数独" },
    { key: "match3", label: "消消乐" }, { key: "game2048", label: "2048" }
  ]
  let destroyed = false

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const picker = ui.el("select", { class: "game-select" })
    games.forEach(function (g) {
      const opt = ui.el("option", { value: g.key, text: g.label })
      if (g.key === vm.game) opt.setAttribute("selected", "selected")
      picker.appendChild(opt)
    })
    picker.addEventListener("change", function (e) {
      core.pick(e.currentTarget.value).then(function () { refresh() })
    })

    const rows = vm.rows.map(function (s) {
      return ui.el("div", { class: "game-rank-row" + (s.rank === 1 ? " is-top" : "") }, [
        ui.el("span", { class: "game-rank-no", text: String(s.rank) }),
        ui.el("span", { class: "game-rank-score", text: String(s.score) }),
        ui.el("span", { class: "game-rank-meta", text: s.user || "" })
      ])
    })
    const label = games.filter(function (g) { return g.key === vm.game })
      .map(function (g) { return g.label })[0] || "成绩"
    const stats = vm.stats || {}
    const footer = ui.el("div", { class: "game-rank-foot" }, [
      ui.el("span", { text: "最高 " + (stats.best || 0) + " 分" }),
      ui.el("span", { text: "第 " + (stats.rank || 1) + " 名" }),
      ui.el("span", { text: "共 " + (stats.plays || 0) + " 局" }),
      ui.el("span", { text: "平均 " + (stats.avg || 0) + " 分" })
    ])
    // 读榜失败不能渲染成「还没有成绩」——那是「你还没玩」的暗示，
    // 会把接口故障伪装成空数据，用户永远不会想到重试。
    const body = vm.error
      ? ui.empty("榜单读取失败", String(vm.error))
      : (rows.length
        ? ui.el("div", { class: "game-rank-list" }, rows)
        : ui.empty("还没有成绩", "去玩一局，这里就有记录了"))
    container.appendChild(ui.el("div", { class: "games-page" }, [
      ui.pageHead({ eyebrow: "排行榜", title: vm.title, sub: "每一局都记着" }),
      ui.el("div", { class: "game-toolbar" }, [picker]),
      ui.panel({ title: label, children: [body] }),
      ui.el("div", { class: "game-rank-foot-wrap" }, [footer])
    ]))
    if (options.onChanged) options.onChanged(vm)
  }

  function load () {
    return core.refresh().then(function () { refresh(); return core.view() })
  }

  refresh()
  if (options.api) load()
  return { refresh: refresh, load: load, unmount: function () { destroyed = true; clearChildren(container) }, core: core }
}

module.exports = { mount: mount }
