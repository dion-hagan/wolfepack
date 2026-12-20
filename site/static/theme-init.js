(function () {
  try {
    var t = window.localStorage.getItem("wolfepack-theme");
    if (t === "light" || t === "dark") {
      document.documentElement.setAttribute("data-theme", t);
    }
  } catch (_err) {
    /* ignore storage errors */
  }
})();
