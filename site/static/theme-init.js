(function () {
  try {
    var t = window.localStorage.getItem("wolfepack-theme");
    if (t === "light" || t === "dark") {
      document.documentElement.setAttribute("data-theme", t);
    }
    var a = window.localStorage.getItem("wolfepack-founder-accent");
    if (a === "copper" || a === "cobalt" || a === "violet") {
      document.documentElement.setAttribute("data-accent", a);
    }
  } catch (_err) {
    /* ignore storage errors */
  }
})();
