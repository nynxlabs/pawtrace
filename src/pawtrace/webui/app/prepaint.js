// A file of its own, loaded before anything is drawn: pawtrace serve's CSP allows no inline scripts.
// Before first paint: this device's class and the theme colours cached last time (densk-core's
// theme.ts writes pawtrace.theme), so a reload doesn't flash the built-in colours.
(function () {
  var root = document.documentElement;
  var ua = navigator.userAgent;
  var mobile = /Android|iPhone|iPad/.test(ua);
  var device = mobile ? (Math.min(screen.width, screen.height) >= 600 ? "tablet" : "phone") : /\b(?:Pawtrace|Nynx)DeviceClass\/laptop(?![a-z0-9-])/.test(ua) ? "laptop" : "desktop";
  root.dataset.ptDevice = device;
  root.dataset.nynxDevice = device; // densk-core's name (theme.ts keeps it current)
  var touch = device === "tablet" || device === "phone";
  // This device's own choice, else the one in the user config, which pawtrace serve writes on <html>.
  var newTab = null;
  try { newTab = localStorage.getItem("pawtrace.newTabButton"); } catch (e) {}
  newTab = newTab || root.dataset.ptNewTabButton;
  if (newTab === "always" || (newTab !== "never" && touch)) root.setAttribute("data-new-tab-button", "");
  if (!touch) root.setAttribute("data-tab-numbers", "");
  var dppx = String(window.devicePixelRatio || 1);
  root.style.setProperty("--pt-dppx", dppx);
  root.style.setProperty("--nynx-dppx", dppx); // densk-core's tab-bar line reads this one
  // True black before first paint (densk-core theme.ts resolveOled): this device's own setting, else the
  // theme's `oled` block from last time (a laptop without a value uses the desktop's), desktop and laptop only.
  try {
    var oledMode = localStorage.getItem("pawtrace.oled");
    var oledBlock = JSON.parse(localStorage.getItem("pawtrace.oledBlock") || "null");
    var oledOwn = !touch && !!oledBlock && typeof oledBlock === "object" &&
      (typeof oledBlock[device] === "boolean" ? oledBlock[device] : device === "laptop" && oledBlock.desktop === true);
    if (oledMode === "on" || (oledMode !== "off" && oledOwn)) {
      root.dataset.theme = "oled";
      document.querySelector('meta[name="theme-color"]').content = "#000000";
    }
  } catch (e) {}
  try {
    var cached = JSON.parse(localStorage.getItem("pawtrace.theme") || "null");
    if (cached && cached.vars && /^[a-z0-9][a-z0-9_-]{0,63}$/.test(cached.id)) {
      for (var name in cached.vars) {
        if (/^--theme-[a-z-]+$/.test(name) && /^#[0-9a-f]{6}$/i.test(cached.vars[name])) root.style.setProperty(name, cached.vars[name]);
      }
      root.dataset.palette = cached.id;
    }
  } catch (e) {}
})();
