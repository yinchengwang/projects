"use strict"
/**
 * login.js —— 登录页脚本
 *
 * 提交表单 → POST /api/login；成功后统一走 session.js 启用服务端权威存储
 * （hydrate 后再跳首页）；hydrate 失败只提示、不阻断。
 * 已登录时显示「退出登录」：登出请求失败也会销毁远端实例并跳首页，
 * 避免旧实例的卸载监听把上一账号的数据写进共享镜像。
 */
;(function () {
  "use strict"

  const form = document.querySelector("#login-form")
  const errBox = document.querySelector("#err")
  const hint = document.querySelector("#hint")
  const submit = document.querySelector("#submit")

  function showError (msg) {
    if (errBox) errBox.textContent = msg || ""
  }

  function showHint (msg) {
    if (hint) hint.textContent = msg
  }

  /** 登录成功后启用远端存储：统一走 session.js 的入口，避免两处 hydrate。 */
  function enableRemoteStorage () {
    if (window.UPUP_SESSION) return window.UPUP_SESSION.enableRemoteStorage()
    return Promise.reject(new Error("会话模块未加载，无法启用云端存储"))
  }

  /** 退出登录：销毁远端实例（含镜像清理），回到 localStorage。 */
  function disableRemoteStorage () {
    if (window.UPUP_SESSION) window.UPUP_SESSION.disableRemoteStorage()
    else window.UPUP_REMOTE_STORAGE = undefined
  }

  if (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault()
      showError("")
      if (submit) submit.disabled = true
      // 关键：先在旧 cookie（账号 A）下冲刷旧实例并销毁，再发 /api/login 换 B 的 cookie。
      // 否则旧实例的脏数据会带着 B 的 cookie 写进 B 的桶。
      const retire = window.UPUP_SESSION && typeof window.UPUP_SESSION.retireRemoteStorage === "function"
        ? window.UPUP_SESSION.retireRemoteStorage()
        : Promise.resolve()
      retire.then(function () {
        return fetch("/api/login", {
          method: "POST",
          credentials: "same-origin",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            email: document.querySelector("#email").value,
            password: document.querySelector("#password").value
          })
        })
      }).then(function (res) {
        return res.json().then(function (body) { return { ok: res.ok, body: body } })
      }).then(function (result) {
        if (!result.ok) {
          showError((result.body && result.body.error) || "登录失败")
          if (submit) submit.disabled = false
          return
        }
        return enableRemoteStorage().then(function () {
          location.href = "/"
        }, function (err) {
          // 能登录但数据没拉下来：提示后照样回首页（首页走本机存储模式）。
          showHint("登录成功，但云端数据加载失败：" + ((err && err.message) || err) + "；已回到本机存储模式")
          try {
            sessionStorage.setItem("upup:login-hint", hint.textContent)
          } catch (e) {}
          location.href = "/"
        })
      }).catch(function (err) {
        showError("登录请求失败：" + ((err && err.message) || err))
        if (submit) submit.disabled = false
      })
    })
  }

  // 已登录时给出「退出登录」按钮；会话探测由 session.js 统一负责（带超时兜底）。
  if (window.UPUP_SESSION) {
    window.UPUP_SESSION.ready.then(function (loggedIn) {
      if (!loggedIn || !form) return
      document.body.classList.add("logged-in")
      showHint("当前已登录，可直接返回首页；如要切换账号请先退出。")
      const logout = document.createElement("button")
      logout.type = "button"
      logout.className = "login-submit login-logout"
      logout.textContent = "退出登录"
      logout.addEventListener("click", function () {
        fetch("/api/logout", { method: "POST", credentials: "same-origin" }).then(function () {
          disableRemoteStorage()
          location.href = "/"
        }, function (err) {
          // 登出请求失败也要清本地会话状态，避免旧实例继续写共享镜像。
          disableRemoteStorage()
          showError("退出登录请求失败：" + ((err && err.message) || err))
          location.href = "/"
        })
      })
      form.appendChild(logout)
    })
  }
})()
