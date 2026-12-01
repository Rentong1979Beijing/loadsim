/* loadsim 前端兼容性检测（ES5，无依赖）
 *
 * 目的：当浏览器内核过旧（IE、360/QQ 兼容模式等）导致 app.js 无法运行时，
 * 把“正在加载”的兜底提示改成明确的说明，而不是停在整页白屏。
 */
(function () {
  var missing = [];
  try {
    if (typeof window.fetch !== "function") missing.push("fetch");
    if (typeof window.Promise !== "function") missing.push("Promise");
    if (!Object.prototype.hasOwnProperty.call(window, "Object") || !Object.assign) missing.push("Object.assign");
    if (!window.Element || !Element.prototype || !Element.prototype.closest) missing.push("Element.closest");
  } catch (e) {
    missing.push("基础 JS 能力");
  }
  if (!missing.length) return;
  window.__loadsimUnsupported = missing;

  function render() {
    var box = document.getElementById("boot-fallback");
    if (!box) return;
    box.className = "boot-fallback boot-error";
    box.innerHTML =
      '<div class="boot-card">' +
      "<h2>浏览器版本过旧，无法运行控制台</h2>" +
      "<p>检测到当前浏览器缺少页面运行所需的特性：<b>" + missing.join("、") + "</b>。</p>" +
      "<p>请使用 Chrome 80+ / Edge 80+ / Firefox 78+；若使用 360、QQ、搜狗等浏览器，请切换到“极速模式”后重试。</p>" +
      '<p class="boot-tip">注意：这属于客户端浏览器问题，服务本身正常——在终端执行 ' +
      "<code>curl -I " + location.origin + "/</code> 返回 200 即说明服务与网络可用。</p>" +
      "</div>";
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", render);
  } else {
    render();
  }
})();
