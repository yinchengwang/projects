"use strict"
/**
 * tools/json-format/core.js —— JSON 格式化工具逻辑核（零 DOM）
 *
 * 算法来自 shared/workbench/codetools.js，这里只包一层「输入 → {ok,output,error}」。
 */

/**
 * @returns {{run: Function}}
 */
function create () {
  /**
   * @param {string} input 原始文本
   * @returns {{ok: boolean, output: string, error: string}}
   */
  function run (input) {
    try {
      const value = JSON.parse(String(input || ""))
      return { ok: true, output: JSON.stringify(value, null, 2), error: "" }
    } catch (e) {
      return { ok: false, output: "", error: "JSON 解析失败：" + (e && e.message ? e.message : e) }
    }
  }
  return { run: run }
}

module.exports = { create: create }
