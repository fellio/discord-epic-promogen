"""Browser-side detection probes and a pass/fail analyser.

The probe is read-only and runs in the page's *main* world, i.e. it sees
exactly what a site's fingerprinting script sees:

* ``navigator.webdriver`` (page, iframe and worker) and automation globals
* headless markers (``HeadlessChrome``, missing window chrome, 800x600 screens)
* software WebGL (SwiftShader / llvmpipe)
* UA vs ``navigator.platform`` vs client hints, page vs worker
* languages / timezone / Intl locale coherence
* the old headless ``Notification.permission`` contradiction

It cannot prove that a browser is "undetectable".  Use it as a regression
test, not as a guarantee.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from .identity import Identity

JS_PROBE = r"""
async () => {
  const nav = navigator;
  const ua = nav.userAgent || "";
  const uaData = nav.userAgentData || null;
  const hashString = (value) => {
    let hash = 2166136261;
    for (let i = 0; i < value.length; i += 1) { hash ^= value.charCodeAt(i); hash = Math.imul(hash, 16777619); }
    return (hash >>> 0).toString(16);
  };
  const webgl = (() => {
    try {
      const canvas = document.createElement("canvas");
      const gl = canvas.getContext("webgl") || canvas.getContext("experimental-webgl");
      if (!gl) return { available: false };
      const debug = gl.getExtension("WEBGL_debug_renderer_info");
      return {
        available: true,
        vendor: debug ? gl.getParameter(debug.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR),
        renderer: debug ? gl.getParameter(debug.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER),
        version: gl.getParameter(gl.VERSION),
      };
    } catch (error) { return { available: false, error: String(error) }; }
  })();
  const canvasHash = (() => {
    try {
      const canvas = document.createElement("canvas");
      canvas.width = 220; canvas.height = 30;
      const ctx = canvas.getContext("2d");
      ctx.textBaseline = "top"; ctx.font = "14px Arial"; ctx.fillStyle = "#f60"; ctx.fillRect(0, 0, 220, 30);
      ctx.fillStyle = "#069"; ctx.fillText("browser", 2, 2);
      return hashString(canvas.toDataURL());
    } catch (error) { return null; }
  })();
  const automationNames = ["__playwright__binding__", "__pw_manual", "__PW_inspect", "__playwright__",
    "__puppeteer_evaluation_script__", "cdc_adoQpoasnfa76pfcZLmcfl_", "$cdc_asdjflasutopfhvcZLmcfl_", "__browser", "domAutomation", "domAutomationController"];
  const automationGlobals = automationNames.filter((name) => { try { return name in window || name in document; } catch (e) { return false; } });
  const documentKeys = Object.keys(document).filter((k) => k.startsWith("$cdc_") || k.startsWith("__pw") || k.startsWith("__playwright")).slice(0, 20);
  let iframeWebdriver = null;
  try {
    const frame = document.createElement("iframe");
    frame.style.display = "none";
    document.documentElement.appendChild(frame);
    iframeWebdriver = frame.contentWindow.navigator.webdriver;
    frame.remove();
  } catch (error) { iframeWebdriver = "error:" + String(error); }
  const worker = await new Promise((resolve) => {
    try {
      const src = "postMessage({userAgent: navigator.userAgent, languages: navigator.languages, webdriver: navigator.webdriver," +
        " timezone: Intl.DateTimeFormat().resolvedOptions().timeZone, locale: Intl.DateTimeFormat().resolvedOptions().locale," +
        " platform: navigator.platform, hardwareConcurrency: navigator.hardwareConcurrency})";
      const w = new Worker(URL.createObjectURL(new Blob([src], { type: "text/javascript" })));
      const timer = setTimeout(() => resolve(null), 3000);
      w.onmessage = (e) => { clearTimeout(timer); resolve(e.data); w.terminate(); };
      w.onerror = () => { clearTimeout(timer); resolve(null); };
    } catch (error) { resolve(null); }
  });
  let notificationQuery = null;
  try { notificationQuery = (await navigator.permissions.query({ name: "notifications" })).state; } catch (e) {}
  return {
    userAgent: ua,
    webdriver: nav.webdriver,
    secureContext: window.isSecureContext,
    platform: nav.platform,
    language: nav.language,
    languages: Array.from(nav.languages || []),
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    locale: Intl.DateTimeFormat().resolvedOptions().locale,
    hardwareConcurrency: nav.hardwareConcurrency,
    deviceMemory: nav.deviceMemory === undefined ? null : nav.deviceMemory,
    maxTouchPoints: nav.maxTouchPoints,
    plugins: nav.plugins ? nav.plugins.length : 0,
    mimeTypes: nav.mimeTypes ? nav.mimeTypes.length : 0,
    pdfViewerEnabled: nav.pdfViewerEnabled === undefined ? null : nav.pdfViewerEnabled,
    chromeObject: typeof window.chrome !== "undefined",
    userAgentData: uaData ? { brands: uaData.brands, mobile: uaData.mobile, platform: uaData.platform } : null,
    webgl,
    canvasHash,
    screen: { width: screen.width, height: screen.height, availWidth: screen.availWidth, availHeight: screen.availHeight,
              colorDepth: screen.colorDepth, pixelDepth: screen.pixelDepth },
    window: { innerWidth: window.innerWidth, innerHeight: window.innerHeight, outerWidth: window.outerWidth,
              outerHeight: window.outerHeight, devicePixelRatio: window.devicePixelRatio, screenX: window.screenX, screenY: window.screenY },
    notificationPermission: typeof Notification === "undefined" ? null : Notification.permission,
    notificationQuery,
    automationGlobals,
    documentKeys,
    iframeWebdriver,
    worker,
  };
}
"""


def probe(page: Any) -> dict[str, Any]:
    """Run :data:`JS_PROBE` in the main world of a (sync) browser page."""

    return page.evaluate(JS_PROBE, world="main")


async def aprobe(page: Any) -> dict[str, Any]:
    return await page.evaluate(JS_PROBE, world="main")


def _check(checks: list[dict[str, Any]], name: str, ok: bool, severity: str, detail: str) -> None:
    checks.append({"name": name, "ok": bool(ok), "severity": severity, "detail": detail})


def analyze(
    data: dict[str, Any],
    *,
    engine: str = "chromium",
    expected: Optional[Identity] = None,
    expect_headless: bool = False,
    identity: Any = None,
) -> dict[str, Any]:
    """Turn raw probe data into a list of checks and an overall verdict.

    ``identity`` (a :class:`~browser.resolve.ResolvedIdentity`) adds checks
    that the spoofed timezone/languages really took effect.
    """

    checks: list[dict[str, Any]] = []
    ua = str(data.get("userAgent") or "")
    platform = str(data.get("platform") or "")
    languages = [str(x) for x in (data.get("languages") or [])]
    timezone = str(data.get("timezone") or "")
    ua_data = data.get("userAgentData") or {}
    webgl = data.get("webgl") or {}
    window = data.get("window") or {}
    screen = data.get("screen") or {}
    worker = data.get("worker")

    _check(checks, "navigator.webdriver", data.get("webdriver") is not True, "critical", f"navigator.webdriver={data.get('webdriver')!r}")
    _check(checks, "iframe.webdriver", data.get("iframeWebdriver") is not True, "critical", f"iframe navigator.webdriver={data.get('iframeWebdriver')!r}")
    headless_ua = "HeadlessChrome" in ua or "Headless" in ua
    _check(checks, "headless.user_agent", not headless_ua, "warn" if expect_headless and engine != "chromium" else "critical",
           "HeadlessChrome is present in the UA" if headless_ua else "no headless marker in UA")
    _check(checks, "automation.globals", not data.get("automationGlobals"), "critical", f"automation globals={data.get('automationGlobals')!r}")
    _check(checks, "automation.document_keys", not data.get("documentKeys"), "critical", f"automation document keys={data.get('documentKeys')!r}")
    if engine == "chromium" or "Chrome/" in ua:
        _check(checks, "plugins", int(data.get("plugins") or 0) > 0, "critical", f"navigator.plugins.length={data.get('plugins')!r}")
    _check(checks, "window.outer", int(window.get("outerWidth") or 0) > 0 and int(window.get("outerHeight") or 0) > 0, "critical",
           f"outer={window.get('outerWidth')!r}x{window.get('outerHeight')!r}")
    _check(checks, "screen.available", int(screen.get("availWidth") or 0) > 0 and int(screen.get("availHeight") or 0) > 0, "critical",
           f"avail={screen.get('availWidth')!r}x{screen.get('availHeight')!r}")
    default_screen = (screen.get("width"), screen.get("height")) in ((800, 600), (1366, 768)) and engine == "chromium"
    _check(checks, "screen.not_headless_default", not default_screen, "warn", f"screen={screen.get('width')}x{screen.get('height')}")
    fits = int(window.get("outerWidth") or 0) <= int(screen.get("width") or 0) + 16
    _check(checks, "screen.window_fit", fits, "warn", f"outerWidth={window.get('outerWidth')} screen.width={screen.get('width')}")
    chrome_ui = int(window.get("outerHeight") or 0) - int(window.get("innerHeight") or 0)
    _check(checks, "window.browser_ui", chrome_ui > 0, "warn", f"outerHeight-innerHeight={chrome_ui}px (0 means no toolbar)")

    renderer = str(webgl.get("renderer") or "")
    software = any(token in renderer.lower() for token in ("swiftshader", "llvmpipe", "software"))
    _check(checks, "webgl.renderer", bool(webgl.get("available")) and not software, "critical", f"renderer={renderer!r}")
    expected_os = expected.os if expected is not None else (getattr(identity, "os", None) or _ua_platform(ua) or "")
    renderer_lower = renderer.lower()
    if expected_os == "windows":
        mismatch = "apple" in renderer_lower or "metal" in renderer_lower
    elif expected_os == "macos":
        mismatch = any(token in renderer_lower for token in ("direct3d", "d3d11", "windows"))
    elif expected_os == "linux":
        mismatch = "apple" in renderer_lower or "direct3d" in renderer_lower
    else:
        mismatch = False
    _check(checks, "webgl.os_consistency", not mismatch, "critical",
           f"renderer={renderer!r} {'does not match' if mismatch else 'is consistent with'} OS={expected_os!r}")

    _check(checks, "languages", bool(languages), "critical", f"languages={languages!r}")
    _check(checks, "timezone", bool(timezone), "critical", f"timezone={timezone!r}")
    locale = str(data.get("locale") or "")
    if locale and languages:
        same = locale.split("-")[0].lower() == languages[0].split("-")[0].lower()
        _check(checks, "intl.locale_language", same, "warn", f"Intl locale={locale!r}, navigator.languages[0]={languages[0]!r}")

    ua_platform = _ua_platform(ua)
    _check(checks, "ua.platform", ua_platform is None or _platform_matches(ua_platform, platform), "critical",
           f"UA platform={ua_platform!r}, navigator.platform={platform!r}")

    if data.get("notificationPermission") == "denied" and data.get("notificationQuery") == "prompt":
        _check(checks, "notifications.consistency", False, "critical", "Notification.permission=denied but permissions.query=prompt (headless tell)")

    if isinstance(worker, dict):
        diffs = [key for key in ("userAgent", "languages", "timezone", "locale", "platform") if worker.get(key) != data.get(key)]
        if worker.get("webdriver") is True:
            diffs.append("webdriver")
        _check(checks, "worker.consistency", not diffs, "critical", "worker matches page" if not diffs else f"worker differs in {diffs}: {worker}")
    elif "worker" in data:
        _check(checks, "worker.consistency", True, "info", "worker probe unavailable (CSP?)")

    is_chrome = "Chrome/" in ua and "Firefox/" not in ua
    if is_chrome:
        if data.get("secureContext") is False:
            _check(checks, "client_hints.present", True, "info", "insecure context; client hints are not exposed (expected)")
        else:
            _check(checks, "client_hints.present", bool(ua_data), "critical", f"navigator.userAgentData={ua_data!r}")
            chrome_major, hint_major = _chrome_major(ua), _hint_major(ua_data)
            _check(checks, "client_hints.version", bool(chrome_major) and chrome_major == hint_major, "critical",
                   f"UA Chrome/{chrome_major!r}, client hint Chrome/{hint_major!r}")
            hint_platform = str(ua_data.get("platform") or "")
            expected_platform = _platform_name(ua_platform or platform)
            _check(checks, "client_hints.platform", bool(hint_platform) and hint_platform == expected_platform, "critical",
                   f"client hint platform={hint_platform!r}, expected={expected_platform!r}")
            headless_brand = any("Headless" in str(b.get("brand")) for b in ua_data.get("brands") or [])
            _check(checks, "client_hints.brand", not headless_brand, "critical", f"brands={ua_data.get('brands')!r}")
    else:
        _check(checks, "firefox.client_hints", not ua_data, "info", "Firefox does not send User-Agent Client Hints")

    _check(checks, "canvas.readable", data.get("canvasHash") is not None, "warn", f"canvasHash={data.get('canvasHash')!r}")

    if expected is not None:
        _check(checks, "expected.user_agent", ua == expected.user_agent, "critical", f"UA={ua!r}, expected={expected.user_agent!r}")
        _check(checks, "expected.platform", platform == expected.platform, "critical", f"platform={platform!r}, expected={expected.platform!r}")
        _check(checks, "expected.timezone", timezone == expected.timezone, "critical", f"timezone={timezone!r}, expected={expected.timezone!r}")
        _check(checks, "expected.languages", tuple(languages) == expected.resolved_languages, "warn",
               f"languages={languages!r}, expected={list(expected.resolved_languages)!r}")
    if identity is not None:
        _check(checks, "identity.os", ua_platform is None or ua_platform == identity.os, "critical",
               f"UA platform={ua_platform!r}, requested OS={identity.os!r}")
        if getattr(identity, "timezone_overridden", False):
            _check(checks, "identity.timezone", timezone == identity.timezone, "critical", f"timezone={timezone!r}, expected={identity.timezone!r}")
        if getattr(identity, "locale_overridden", False):
            primary = identity.locale.split("-")[0].lower()
            _check(checks, "identity.languages", bool(languages) and languages[0].split("-")[0].lower() == primary, "critical",
                   f"languages={languages!r}, expected primary language {primary!r}")

    failed = [item for item in checks if item["severity"] == "critical" and not item["ok"]]
    return {"ok": not failed, "engine": engine, "checks": checks, "failed": failed, "raw": data}


def _ua_platform(ua: str) -> Optional[str]:
    if "Windows NT" in ua:
        return "windows"
    if "Macintosh" in ua:
        return "macos"
    if "Linux" in ua or "X11" in ua:
        return "linux"
    return None


def _platform_matches(ua_platform: str, navigator_platform: str) -> bool:
    value = navigator_platform.lower()
    return {"windows": "win", "macos": "mac", "linux": "linux"}.get(ua_platform, "") in value


def _platform_name(value: str) -> str:
    lowered = value.lower()
    if "win" in lowered:
        return "Windows"
    if "mac" in lowered:
        return "macOS"
    return "Linux"


def _chrome_major(ua: str) -> str:
    match = re.search(r"Chrome/(\d+)", ua)
    return match.group(1) if match else ""


def _hint_major(ua_data: dict[str, Any]) -> str:
    for brand in ua_data.get("brands") or []:
        if brand.get("brand") in ("Google Chrome", "Chromium", "Microsoft Edge"):
            return str(brand.get("version") or "")
    return ""


def dumps(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2, default=str)
