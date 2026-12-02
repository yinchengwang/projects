"use strict"
/**
 * tools/timestamp/core.js —— 时间戳转换工具逻辑核（零 DOM）
 *
 * 组合 codetools.js 的 tsToDate / fmtDate / dateToTs：
 * 数字输入（秒或毫秒）按源页面 tsToDate 规则解析，日期字符串按本地时间解析。
 * 对外输出三行：可读日期 / 毫秒 / 秒。
 */

const codetools = require("../../../workbench/codetools.js")

/**
 * @returns {{run: Function}}
 */
function create () {
  /**
   * @param {string} input 时间戳或日期字符串
   * @returns {{ok: boolean, output: string, error: string}}
   */
  function run (input) {
    const src = String(input === undefined || input === null ? "" : input).trim()
    if (!src) return { ok: false, output: "", error: "请输入时间戳或日期" }

    let date = null
    try {
      if (/^\d+$/.test(src)) {
        date = codetools.tsToDate(Number(src))
      } else {
        const parsed = new Date(src.replace(/-/g, "/"))
        if (!isNaN(parsed.getTime())) date = parsed
      }
      if (!date || isNaN(date.getTime())) {
        return { ok: false, output: "", error: "无法识别，请输入时间戳或 2026-10-22 09:00:00" }
      }
      const ms = date.getTime()
      const formatted = codetools.fmtDate(date)
      const seconds = codetools.dateToTs(date, "s")
      return {
        ok: true,
        output: formatted + "\n毫秒：" + ms + "\n秒：" + seconds,
        error: ""
      }
    } catch (e) {
      return { ok: false, output: "", error: "时间戳转换失败：" + (e && e.message ? e.message : e) }
    }
  }
  return { run: run }
}

module.exports = { create: create }
