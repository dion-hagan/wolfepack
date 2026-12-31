/* WolfeDen Chat Chrome Auto-Hide Companion (wp-06a.96)
 *
 * UMD module holding the scroll-threshold constants and the 2.0s idle-restore
 * timer used by the auto-hide controller in index.html. The state machine and
 * controller stay in index.html (extracted verbatim for Node tests); this
 * module loads before the app script so the controller can install the idle
 * timer at load time.
 *
 * Exports (module.exports / window.WolfeDenChatChromeAutoHide):
 *   HIDE_SCROLL_PX  - deliberate scroll distance (px, either direction) that
 *                     collapses the chat header + composer.
 *   IDLE_RESTORE_MS - scroll-idle time (ms) after which hidden chrome fades
 *                     back in on its own.
 *   createIdleRestoreTimer(opts) - re-armable idle timer factory:
 *       opts.delayMs    countdown length (default IDLE_RESTORE_MS)
 *       opts.onFire     callback fired once when the countdown elapses
 *       opts.setTimeout / opts.clearTimeout  injectable clock (for tests)
 *     Returns { delayMs, schedule(), clear(), isActive() }. Every schedule()
 *     call cancels a pending fire and restarts the countdown; clear() cancels
 *     it; onFire fires exactly once per schedule.
 *   attachIdleActivityListeners(target, opts) - attaches passive mouse/pointer/
 *     touch listeners on `target` so hidden chrome stays hidden while the user
 *     is still moving the mouse or touching/scrolling (brg_72eb3fd44d).
 *       opts.isHidden    () => boolean
 *       opts.onActivity  () => void  (re-arms idle timer; never reveals)
 *     Ignores synthetic mousemove/pointermove events whose numeric
 *     clientX/clientY match the last seen coordinates. Clears last coords when
 *     !isHidden(). Returns { detach() }.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenChatChromeAutoHide = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  // A deliberate scroll in either direction (px) collapses the chrome.
  const HIDE_SCROLL_PX = 20;
  // Hidden chrome fades back after this much scroll-idle time (ms).
  const IDLE_RESTORE_MS = 2000;

  function createIdleRestoreTimer(options) {
    const opts = options && typeof options === "object" ? options : {};
    const delayMs = (typeof opts.delayMs === "number" && isFinite(opts.delayMs) && opts.delayMs > 0)
      ? opts.delayMs
      : IDLE_RESTORE_MS;
    const onFire = typeof opts.onFire === "function" ? opts.onFire : null;
    const setTimer = typeof opts.setTimeout === "function"
      ? opts.setTimeout
      : (typeof setTimeout === "function" ? setTimeout : null);
    const clearTimer = typeof opts.clearTimeout === "function"
      ? opts.clearTimeout
      : (typeof clearTimeout === "function" ? clearTimeout : null);
    let timerId = null;

    function cancel() {
      if (timerId !== null && clearTimer) clearTimer(timerId);
      timerId = null;
    }

    return {
      delayMs: delayMs,
      schedule: function () {
        cancel();
        if (!onFire || !setTimer) return;
        timerId = setTimer(function () {
          timerId = null;
          onFire();
        }, delayMs);
      },
      clear: cancel,
      isActive: function () { return timerId !== null; },
    };
  }

  function attachIdleActivityListeners(target, options) {
    const noop = { detach: function () {} };
    if (!target || typeof target.addEventListener !== "function") return noop;
    const opts = options && typeof options === "object" ? options : {};
    const isHidden = typeof opts.isHidden === "function" ? opts.isHidden : function () { return false; };
    const onActivity = typeof opts.onActivity === "function" ? opts.onActivity : null;
    if (!onActivity) return noop;

    let lastX = null;
    let lastY = null;

    function handlePointer(ev) {
      if (!isHidden()) {
        lastX = null;
        lastY = null;
        return;
      }
      const hasCoords = Boolean(
        ev &&
        typeof ev.clientX === "number" && isFinite(ev.clientX) &&
        typeof ev.clientY === "number" && isFinite(ev.clientY)
      );
      if (hasCoords) {
        if (lastX === ev.clientX && lastY === ev.clientY) return;
        lastX = ev.clientX;
        lastY = ev.clientY;
      }
      onActivity();
    }

    function handleTouch() {
      if (!isHidden()) {
        lastX = null;
        lastY = null;
        return;
      }
      onActivity();
    }

    const bindings = [
      ["mousemove", handlePointer],
      ["pointermove", handlePointer],
      ["touchmove", handleTouch],
      ["touchend", handleTouch],
    ];
    bindings.forEach(function (pair) {
      try {
        target.addEventListener(pair[0], pair[1], { passive: true });
      } catch (_) {
        target.addEventListener(pair[0], pair[1], false);
      }
    });

    return {
      detach: function () {
        lastX = null;
        lastY = null;
        if (typeof target.removeEventListener !== "function") return;
        bindings.forEach(function (pair) {
          try {
            target.removeEventListener(pair[0], pair[1], false);
          } catch (_) {}
        });
      },
    };
  }

  return {
    HIDE_SCROLL_PX: HIDE_SCROLL_PX,
    IDLE_RESTORE_MS: IDLE_RESTORE_MS,
    createIdleRestoreTimer: createIdleRestoreTimer,
    attachIdleActivityListeners: attachIdleActivityListeners,
  };
});