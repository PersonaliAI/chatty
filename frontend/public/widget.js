// Chatty AI - Embeddable Chat Widget Loader
// Loads the widget in an isolated Shadow DOM container to prevent any CSS bleed
(function () {
  "use strict";

  if (window.__chatty_loaded || window.__chattyWidgetLoaded) return;

  // Suppress indexing crawlers, but do not block headless browsers
  var ua = (navigator.userAgent || "").toLowerCase();
  var isBot = /jina|crawler|spider|scraper|lighthouse/i.test(ua);
  if (isBot) return;

  // Find the loader script tag first so we can resolve Chatty's own host and data attributes
  var script =
    document.currentScript ||
    (function () {
      var scripts = document.getElementsByTagName("script");
      for (var i = scripts.length - 1; i >= 0; i--) {
        var s = scripts[i];
        if (
          s.src &&
          (s.src.indexOf("/widget.js") !== -1 ||
            s.getAttribute("data-id") ||
            s.getAttribute("data-bot-id") ||
            (s.dataset && (s.dataset.id || s.dataset.botId)))
        ) {
          return s;
        }
      }
      return null;
    })();

  var origin = "https://chatty.personaliai.com";
  var scriptHost = "chatty.personaliai.com";
  if (script && script.src) {
    try {
      var parsedScriptUrl = new URL(script.src, location.href);
      origin = parsedScriptUrl.origin;
      scriptHost = (parsedScriptUrl.hostname || "").toLowerCase();
    } catch (e) {}
  }

  // Only suppress the floating widget on Chatty's own dashboard editor, embed preview,
  // or KB routes — never suppress customer websites that happen to have /dashboard or /kb/ paths.
  var currentHost = (window.location.hostname || "").toLowerCase();
  var isChattyOwnHost =
    currentHost === "chatty.personaliai.com" ||
    currentHost === "www.chatty.personaliai.com" ||
    (Boolean(scriptHost) && currentHost === scriptHost);
  var path = (window.location.pathname || "").toLowerCase();
  if (
    isChattyOwnHost &&
    (path.indexOf("/dashboard") === 0 ||
      path.indexOf("/embed/") === 0 ||
      path.indexOf("/kb/") === 0)
  ) {
    return;
  }

  // Prioritize configured bot ID on script tag, then URL param, then window global
  var botId =
    (script &&
      (script.getAttribute("data-id") ||
        script.getAttribute("data-bot-id") ||
        (script.dataset && (script.dataset.id || script.dataset.botId)))) ||
    (function () {
      if (!script || !script.src) return "";
      try {
        var url = new URL(script.src, location.href);
        return (
          url.searchParams.get("bot_id") ||
          url.searchParams.get("id") ||
          url.searchParams.get("botId") ||
          ""
        );
      } catch (e) {
        return "";
      }
    })() ||
    window.CHATTY_BOT_ID ||
    "";

  if (!botId) {
    console.warn(
      "[Chatty] No bot ID provided. Add data-id or data-bot-id to your script tag."
    );
    return;
  }

  window.__chatty_loaded = true;
  window.__chattyWidgetLoaded = true;

  function readAttr(attrName, datasetKey) {
    if (!script) return null;
    var val = script.getAttribute(attrName);
    if (val !== null) return val;
    if (script.dataset && datasetKey && script.dataset[datasetKey] !== undefined) {
      return script.dataset[datasetKey];
    }
    return null;
  }

  // Support for optional widget configuration attributes
  var colorAttr = readAttr("data-color", "color");
  var styleAttr = readAttr("data-style", "style");
  var position = readAttr("data-position", "position") || "bottom-right";
  var mobileFull = (readAttr("data-mobile-fullscreen", "mobileFullscreen") || "true") !== "false";
  var teaserEnabled = (readAttr("data-teaser", "teaser") || "true") !== "false";
  var soundEnabled = (readAttr("data-sound", "sound") || "true") !== "false";
  var mode = readAttr("data-mode", "mode") || "chat"; // chat | voice
  var display = readAttr("data-display", "display") || "drawer"; // drawer | modal
  var launcher = readAttr("data-launcher", "launcher") || "visible"; // visible | default | none
  var apiUrl = readAttr("data-api-url", "apiUrl");
  var cspNonce = readAttr("data-nonce", "nonce") || (script && script.nonce) || null;
  var rawConsent = readAttr("data-consent-required", "consentRequired");
  var consentRequired = rawConsent === "true" || rawConsent === "1" || rawConsent === "";
  var consentGranted = !consentRequired;

  // Cache-buster for chatty-app.js/.css so customer sites pick up new widget releases promptly.
  var ASSET_VERSION = "2026-11-29.v6-enterprise-hardened";

  var chattyApi = null;
  var pendingCalls = [];
  var initialized = false;
  var destroyed = false;
  var mountedHandle = null;
  var hostEl = null;
  var mountNode = null;
  var resolveReady = null;
  var readyPromise = new Promise(function (resolve) {
    resolveReady = resolve;
  });

  var currentConfig = {
    botId: botId,
    color: colorAttr,
    style: styleAttr,
    position: position,
    mobileFullscreen: mobileFull,
    teaserEnabled: teaserEnabled,
    soundEnabled: soundEnabled,
    mode: mode,
    display: display,
    launcher: launcher,
    apiUrl: apiUrl,
    onOpen: function () {
      try {
        window.dispatchEvent(new CustomEvent("chatty:open", { detail: { botId: currentConfig.botId } }));
      } catch (e) {}
    },
    onClose: function () {
      try {
        window.dispatchEvent(new CustomEvent("chatty:close", { detail: { botId: currentConfig.botId } }));
      } catch (e) {}
    },
    onApiReady: onApiReady,
  };

  function queueOrCall(name) {
    return function () {
      var args = Array.prototype.slice.call(arguments);
      if (chattyApi && typeof chattyApi[name] === "function") {
        return chattyApi[name].apply(chattyApi, args);
      }
      pendingCalls.push({ name: name, args: args });
    };
  }

  function queueAsyncCall(name) {
    return function () {
      var args = Array.prototype.slice.call(arguments);
      if (chattyApi && typeof chattyApi[name] === "function") {
        try {
          return Promise.resolve(chattyApi[name].apply(chattyApi, args));
        } catch (err) {
          return Promise.reject(err);
        }
      }
      return new Promise(function (resolve, reject) {
        pendingCalls.push({
          name: name,
          args: args,
          resolve: resolve,
          reject: reject,
        });
      });
    };
  }

  var ChattyProxy = function () {
    if (chattyApi && arguments.length > 0) {
      var method = arguments[0];
      if (typeof chattyApi[method] === "function") {
        return chattyApi[method].apply(chattyApi, Array.prototype.slice.call(arguments, 1));
      }
    }
    (ChattyProxy.q = ChattyProxy.q || []).push(arguments);
  };
  ChattyProxy.q = (window.Chatty && window.Chatty.q) || [];
  ChattyProxy.identify = queueAsyncCall("identify");
  ChattyProxy.logout = queueAsyncCall("logout");
  ChattyProxy.open = queueOrCall("open");
  ChattyProxy.openVoice = queueOrCall("openVoice");
  ChattyProxy.close = queueOrCall("close");
  ChattyProxy.closeVoice = queueOrCall("close");
  ChattyProxy.toggle = queueOrCall("toggle");
  ChattyProxy.grantConsent = function () {
    if (destroyed) return Promise.resolve();
    consentGranted = true;
    scheduleInit();
    return readyPromise;
  };
  ChattyProxy.updateConfig = function (partial) {
    if (destroyed || !partial || typeof partial !== "object") return;
    var keys = [
      "botId",
      "color",
      "style",
      "position",
      "mobileFullscreen",
      "teaserEnabled",
      "soundEnabled",
      "mode",
      "display",
      "launcher",
      "apiUrl",
    ];
    for (var i = 0; i < keys.length; i++) {
      var k = keys[i];
      if (Object.prototype.hasOwnProperty.call(partial, k) && partial[k] !== undefined) {
        currentConfig[k] = partial[k];
      }
    }
    if (mountNode && window.ChattyDOM && window.ChattyDOM.mount) {
      mountedHandle = window.ChattyDOM.mount(mountNode, currentConfig);
    }
  };
  ChattyProxy.destroy = function () {
    destroyed = true;
    chattyApi = null;
    if (mountedHandle && typeof mountedHandle.unmount === "function") {
      try {
        mountedHandle.unmount();
      } catch (e) {}
      mountedHandle = null;
    }
    if (hostEl && hostEl.parentNode) {
      hostEl.parentNode.removeChild(hostEl);
    }
    hostEl = null;
    mountNode = null;
    window.__chatty_loaded = false;
    window.__chattyWidgetLoaded = false;
  };
  window.Chatty = ChattyProxy;

  function init() {
    if (initialized || destroyed || !consentGranted) return;
    initialized = true;

    // Preconnect to origin for fast asset loading (deferred until consent is granted)
    try {
      var pc = document.createElement("link");
      pc.rel = "preconnect";
      pc.href = origin;
      if (cspNonce) pc.setAttribute("nonce", cspNonce);
      document.head.appendChild(pc);
    } catch (e) {}

    // Isolated custom element to host Shadow DOM
    var host = document.createElement("div");
    host.id = "chatty-widget-host";
    host.style.cssText =
      "position:fixed;bottom:0;right:0;width:auto;height:auto;z-index:2147483646;pointer-events:none;";
    document.body.appendChild(host);
    hostEl = host;

    var shadow =
      typeof host.attachShadow === "function"
        ? host.attachShadow({ mode: "open" })
        : host;

    // Inject encapsulated widget stylesheet into Shadow DOM
    var link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = origin + "/chatty-app.css?v=" + ASSET_VERSION;
    if (cspNonce) link.setAttribute("nonce", cspNonce);
    shadow.appendChild(link);

    // Dedicated mounting node so React createRoot doesn't interfere with the link tag
    mountNode = document.createElement("div");
    mountNode.id = "chatty-app-root";
    shadow.appendChild(mountNode);

    function doMount() {
      if (destroyed || !mountNode) return;
      if (window.ChattyDOM && window.ChattyDOM.mount) {
        mountedHandle = window.ChattyDOM.mount(mountNode, currentConfig);
      }
    }

    if (window.ChattyDOM && window.ChattyDOM.mount) {
      doMount();
    } else {
      var appScript = document.createElement("script");
      appScript.src = origin + "/chatty-app.js?v=" + ASSET_VERSION;
      appScript.async = true;
      if (cspNonce) appScript.setAttribute("nonce", cspNonce);
      appScript.onload = doMount;
      document.head.appendChild(appScript);
    }
  }

  function scheduleInit() {
    if (initialized || destroyed || !consentGranted) return;
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", init, { once: true });
    } else {
      init();
    }
  }

  if (consentGranted) {
    scheduleInit();
  }

  function onApiReady(api) {
    if (destroyed) return;
    chattyApi = api;
    var queued = pendingCalls.slice();
    pendingCalls = [];
    for (var i = 0; i < queued.length; i++) {
      var c = queued[i];
      if (typeof api[c.name] === "function") {
        try {
          var res = api[c.name].apply(api, c.args);
          if (c.resolve) {
            Promise.resolve(res).then(c.resolve, c.reject);
          }
        } catch (err) {
          if (c.reject) c.reject(err);
        }
      } else if (c.reject) {
        c.reject(new Error("[Chatty] Method not available: " + c.name));
      }
    }
    if (window.Chatty && window.Chatty.q) {
      var q = window.Chatty.q;
      for (var j = 0; j < q.length; j++) {
        var args = Array.prototype.slice.call(q[j]);
        var method = args[0];
        if (typeof api[method] === "function") {
          api[method].apply(api, args.slice(1));
        }
      }
      window.Chatty.q = [];
    }
    if (resolveReady) {
      resolveReady(api);
      resolveReady = null;
    }
    try {
      window.dispatchEvent(new CustomEvent("chatty:ready", { detail: { botId: currentConfig.botId } }));
    } catch (e) {}
  }
})();
