"use strict"
/**
 * login.js —— 登录页脚本
 *
 * 提交表单 → POST /api/login；成功后启用服务端权威存储（远端模式）再跳回首页，
 * hydrate 失败只提示、不阻断（仍可用 localStorage 模式继续）。
 * 已登录时显示「退出登录」。
 */
(function () {
  "use strict"

  const form = document.querySelector("#login-form")
  const errBox = document.querySelector("#err")
  const hint = document.querySelector("#hint")
  const submit = document.querySelector("#submit")

  function showError (msg) {
    errBox.textContent = msg || ""
  }

  function showHint (msg) {
    if (hint) hint.textContent = msg
  }

  /** 登录成功后启用远端存储：拉到快照才切到远端模式。 */
  function enableRemoteStorage () {
    if (window.UPUP_SESSION) return window.UPUP_SESSION.enableRemoteStorage()
    return window.CJS.load("/shared/core/remote-storage.js").then(function (mod) {
      const remote = mod.createRemoteStorage(function (url, opts) { return fetch(url, opts) }, "db")
      return remote.hydrate().then(function () {
        window.UPUP_REMOTE_STORAGE = remote
      })
    })
  }

  if (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault()
      showError("")
      if (submit) submit.disabled = true
      fetch("/api/login", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          email: document.querySelector("#email").value,
          password: document.querySelector("#password").value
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
          // 能登录但数据没拉下来：提示后仍回首页（走 localStorage 模式）。
          showHint("登录成功，但云端数据加载失败：" + ((err && err.message) || err) + "；已回到本机存储模式")
          if (submit) submit.disabled = false
        })
      }).catch(function (err) {
        showError("登录请求失败：" + ((err && err.message) || err))
        if (submit) submit.disabled = false
      })
    })
  }

  // 已登录？用一次匿名探测判断（GET /api/data/db 返回 200 即已登录）。
  fetch("/api/data/db", { method: "GET" }).then(function (res) {
    if (!res.ok) return
    document.body.classList.add("logged-in")
    showHint("当前已登录，可直接返回首页；如要切换账号请先退出。")
    if (!form) return
    const logout = document.createElement("button")
    logout.type = "button"
    logout.className = "login-submit login-logout"
    logout.textContent = "退出登录"
    logout.addEventListener("click", function () {
      fetch("/api/logout", { method: "POST" }).then(function () {
        if (window.UPUP_SESSION) window.UPUP_SESSION.disableRemoteStorage()
        else window.UPUP_REMOTE_STORAGE = undefined
        location.href = "/"
      })
    })
    form.appendChild(logout)
  }).catch(function () {})
})()
