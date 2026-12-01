import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath, pathToFileURL } from "node:url";

const scriptsDir = path.dirname(fileURLToPath(import.meta.url));
const frontendDir = path.resolve(scriptsDir, "..");

const {
  safeRelativePath,
  isSafeHttpUrl,
  getSafeHref,
  isSafeOAuthRedirectUrl,
  getVerifiedPaymentProvider,
  sanitizeAllowedDomainForCsp,
  buildFrameAncestors,
} = await import(pathToFileURL(path.join(frontendDir, "src/lib/safe-url.ts")).href);

const {
  sanitizeHtmlClassName,
  isSafeUrlValue,
  renderSafeArticleHtml,
} = await import(pathToFileURL(path.join(frontendDir, "src/lib/sanitize-html.ts")).href);

test("safeRelativePath blocks open redirects and preserves safe in-app routes", () => {
  assert.equal(safeRelativePath("/dashboard"), "/dashboard");
  assert.equal(safeRelativePath("/oauth/consent?client_id=abc&scope=read"), "/oauth/consent?client_id=abc&scope=read");
  assert.equal(safeRelativePath("/dashboard#billing"), "/dashboard#billing");

  assert.equal(safeRelativePath("//evil.com/phish"), "/dashboard");
  assert.equal(safeRelativePath("/\\evil.com/phish"), "/dashboard");
  assert.equal(safeRelativePath("https://evil.com/phish"), "/dashboard");
  assert.equal(safeRelativePath("javascript:alert(1)"), "/dashboard");
  assert.equal(safeRelativePath("/dashboard\r\nSet-Cookie: a=1"), "/dashboard");
  assert.equal(safeRelativePath("", "/fallback"), "/fallback");
  assert.equal(safeRelativePath(null, "/fallback"), "/fallback");
});

test("isSafeHttpUrl, isSafeOAuthRedirectUrl, and getVerifiedPaymentProvider validate strictly", () => {
  assert.equal(isSafeHttpUrl("https://example.com/docs"), true);
  assert.equal(isSafeHttpUrl("http://localhost:3000/test"), true);
  assert.equal(isSafeHttpUrl("javascript:alert(1)"), false);
  assert.equal(isSafeHttpUrl("data:text/html;base64,PHNjcmlwdD4="), false);
  assert.equal(isSafeHttpUrl("//evil.com"), false);
  assert.equal(isSafeHttpUrl("https://example.com/\u0000evil"), false);
  assert.equal(getSafeHref("  https://example.com/ok  "), "https://example.com/ok");

  assert.equal(isSafeOAuthRedirectUrl("https://app.example.com/oauth/cb"), true);
  assert.equal(isSafeOAuthRedirectUrl("http://localhost:5173/callback"), true);
  assert.equal(isSafeOAuthRedirectUrl("http://127.0.0.1:8765/callback"), true);
  assert.equal(isSafeOAuthRedirectUrl("http://[::1]:8765/callback"), true);
  assert.equal(isSafeOAuthRedirectUrl("http://example.com/insecure"), false);
  assert.equal(isSafeOAuthRedirectUrl("javascript:alert(1)"), false);

  assert.equal(getVerifiedPaymentProvider("https://checkout.stripe.com/c/pay/cs_1"), "stripe");
  assert.equal(getVerifiedPaymentProvider("https://checkout.polar.sh/p_1"), "polar");
  assert.equal(getVerifiedPaymentProvider("https://shop.lemonsqueezy.com/checkout/buy/1"), "lemonsqueezy");
  assert.equal(getVerifiedPaymentProvider("https://www.paypal.com/checkoutnow"), "paypal");
  assert.equal(getVerifiedPaymentProvider("https://evil-stripe.com/pay"), null);
});

test("sanitize-html blocks overlay/clickjacking classes, DOM clobbering, and script injection", () => {
  // Overlay / clickjacking / arbitrary Tailwind values stripped
  assert.equal(
    sanitizeHtmlClassName("fixed inset-0 z-50 bg-black hover:fixed bg-[url(https://evil.com)] prose text-center language-ts"),
    "prose text-center language-ts"
  );

  // URL validator rejects protocol-relative and script schemes
  assert.equal(isSafeUrlValue("https://docs.example.com/page"), true);
  assert.equal(isSafeUrlValue("/guides/quickstart"), true);
  assert.equal(isSafeUrlValue("//evil.com/phish"), false);
  assert.equal(isSafeUrlValue("/\\evil.com/phish"), false);
  assert.equal(isSafeUrlValue("javascript:alert(1)"), false);
  assert.equal(isSafeUrlValue("  j a v a s c r i p t : alert(1)"), false);

  // DOM clobbering (id/name), inline style, onclick, script/iframe subtrees blocked
  const rendered = renderSafeArticleHtml(
    '<div id="location" name="cookie" class="fixed inset-0 z-50 prose" style="position:fixed" onclick="alert(1)">' +
      '<script>window.pwned = true;</script>' +
      '<iframe src="https://evil.com"></iframe>' +
      '<a href="javascript:alert(1)">Bad</a>' +
      '<a href="https://docs.example.com">Good</a>' +
      "</div>"
  );

  assert.ok(Array.isArray(rendered) && rendered.length === 1);
  const divEl = rendered[0];
  assert.equal(divEl.type, "div");
  assert.equal(divEl.props.className, "prose");
  assert.equal(divEl.props.id, undefined);
  assert.equal(divEl.props.name, undefined);
  assert.equal(divEl.props.style, undefined);
  assert.equal(divEl.props.onclick, undefined);

  const children = Array.isArray(divEl.props.children) ? divEl.props.children : [divEl.props.children];
  // Script and iframe subtrees were dropped; only the two <a> elements remain
  assert.equal(children.length, 2);
  assert.equal(children[0].props.href, undefined);
  assert.equal(children[1].props.href, "https://docs.example.com");
  assert.equal(children[1].props.rel, "noopener noreferrer");
  assert.equal(children[1].props.target, "_blank");
});

test("CSP allowed_domains sanitization prevents header directive injection", () => {
  assert.equal(sanitizeAllowedDomainForCsp("https://App.Acme.com/page"), "app.acme.com");
  assert.equal(sanitizeAllowedDomainForCsp("*.acme.com"), "acme.com");
  assert.equal(sanitizeAllowedDomainForCsp("localhost:3000"), "localhost:3000");

  assert.equal(sanitizeAllowedDomainForCsp("acme.com; script-src 'unsafe-inline'"), null);
  assert.equal(sanitizeAllowedDomainForCsp("acme.com 'self'"), null);
  assert.equal(sanitizeAllowedDomainForCsp("user:pass@acme.com"), null);
  assert.equal(sanitizeAllowedDomainForCsp("a*b.acme.com"), null);
  assert.equal(sanitizeAllowedDomainForCsp("acme.com\r\nX-Evil: 1"), null);

  assert.equal(buildFrameAncestors([]), "*");
  assert.equal(
    buildFrameAncestors(["acme.com", "evil.com; object-src 'self'", "localhost:3000"]),
    "'self' https://acme.com https://*.acme.com http://localhost:3000 https://localhost:3000"
  );
});

function runWidgetJsInSandbox({
  pageUrl,
  scriptSrc = "https://chatty.personaliai.com/widget.js",
  scriptAttrs = {},
}) {
  const widgetSource = fs.readFileSync(path.join(frontendDir, "public/widget.js"), "utf8");
  const parsedPage = new URL(pageUrl);

  function createElement(tag) {
    const attrs = new Map();
    const children = [];
    const el = {
      tagName: tag.toUpperCase(),
      id: "",
      src: "",
      href: "",
      rel: "",
      async: false,
      nonce: "",
      style: { cssText: "" },
      dataset: {},
      children,
      parentNode: null,
      getAttribute(k) {
        return attrs.has(k) ? attrs.get(k) : null;
      },
      setAttribute(k, v) {
        attrs.set(k, String(v));
        if (k === "nonce") el.nonce = String(v);
      },
      removeAttribute(k) {
        attrs.delete(k);
      },
      appendChild(child) {
        child.parentNode = el;
        children.push(child);
        return child;
      },
      removeChild(child) {
        const idx = children.indexOf(child);
        if (idx >= 0) children.splice(idx, 1);
        child.parentNode = null;
        return child;
      },
      attachShadow() {
        const shadowChildren = [];
        el.shadowRoot = {
          children: shadowChildren,
          appendChild(child) {
            shadowChildren.push(child);
            return child;
          },
        };
        return el.shadowRoot;
      },
    };
    return el;
  }

  const scriptEl = createElement("script");
  scriptEl.src = scriptSrc;
  for (const [k, v] of Object.entries(scriptAttrs)) {
    scriptEl.setAttribute(k, v);
  }

  const head = createElement("head");
  const body = createElement("body");
  const dispatchedEvents = [];

  const documentObj = {
    readyState: "complete",
    currentScript: scriptEl,
    head,
    body,
    createElement,
    getElementsByTagName: (tag) => (tag === "script" ? [scriptEl] : []),
    addEventListener: () => {},
  };

  const windowObj = {
    location: {
      href: parsedPage.href,
      origin: parsedPage.origin,
      hostname: parsedPage.hostname,
      pathname: parsedPage.pathname,
    },
    navigator: { userAgent: "Mozilla/5.0 Chrome/130.0.0.0" },
    document: documentObj,
    dispatchEvent: (ev) => dispatchedEvents.push(ev),
    CustomEvent: class CustomEvent {
      constructor(type, init) {
        this.type = type;
        this.detail = init?.detail;
      }
    },
    URL,
    Promise,
    console,
  };
  windowObj.window = windowObj;
  windowObj.location = windowObj.location;

  const context = vm.createContext({
    ...windowObj,
    location: windowObj.location,
    navigator: windowObj.navigator,
    document: documentObj,
    window: windowObj,
  });

  vm.runInContext(widgetSource, context);

  return { window: windowObj, head, body, dispatchedEvents };
}

test("widget.js mounts on customer /dashboard and /kb/ paths, but suppresses on Chatty's own host", () => {
  // Customer site with /dashboard path -> MUST mount
  const customerDash = runWidgetJsInSandbox({
    pageUrl: "https://app.customer-saas.com/dashboard",
    scriptAttrs: { "data-id": "bot-customer-1" },
  });
  assert.equal(customerDash.body.children.length, 1);
  assert.equal(customerDash.body.children[0].id, "chatty-widget-host");

  // Customer site with /kb/ path -> MUST mount
  const customerKb = runWidgetJsInSandbox({
    pageUrl: "https://help.customer-saas.com/kb/billing",
    scriptAttrs: { "data-id": "bot-customer-2" },
  });
  assert.equal(customerKb.body.children.length, 1);

  // Chatty's own host /dashboard -> MUST suppress
  const chattyDash = runWidgetJsInSandbox({
    pageUrl: "https://chatty.personaliai.com/dashboard",
    scriptAttrs: { "data-id": "bot-internal" },
  });
  assert.equal(chattyDash.body.children.length, 0);
  assert.equal(chattyDash.window.__chatty_loaded, undefined);

  // Self-hosted Chatty's own scriptHost /embed/ -> MUST suppress
  const selfHostedEmbed = runWidgetJsInSandbox({
    pageUrl: "https://chatty.internal.corp/embed/bot-123",
    scriptSrc: "https://chatty.internal.corp/widget.js",
    scriptAttrs: { "data-id": "bot-123" },
  });
  assert.equal(selfHostedEmbed.body.children.length, 0);
});

test("widget.js enforces GDPR data-consent-required gate, forwards nonce/apiUrl, and returns real Promises", async () => {
  const env = runWidgetJsInSandbox({
    pageUrl: "https://shop.customer.com/checkout",
    scriptAttrs: {
      "data-id": "bot-gdpr-1",
      "data-consent-required": "true",
      "data-nonce": "csp-nonce-xyz",
      "data-api-url": "https://api.selfhosted.customer.com",
    },
  });

  // Before consent: NO DOM host, NO preconnect, NO chatty-app.js script loaded
  assert.equal(env.body.children.length, 0);
  assert.equal(env.head.children.length, 0);

  // Queue identify() and logout() BEFORE consent / mount — must return real Promises!
  const identifyPromise = env.window.Chatty.identify("signed-visitor-jwt");
  const logoutPromise = env.window.Chatty.logout();
  assert.equal(typeof identifyPromise?.then, "function");
  assert.equal(typeof logoutPromise?.then, "function");

  let mountConfig = null;
  env.window.ChattyDOM = {
    mount: (_node, cfg) => {
      mountConfig = cfg;
      return { unmount: () => {} };
    },
  };

  // Grant consent -> mounts host DOM, forwards CSP nonce & apiUrl
  const consentPromise = env.window.Chatty.grantConsent();
  assert.equal(env.body.children.length, 1);
  const host = env.body.children[0];
  const shadowLink = host.shadowRoot.children.find((c) => c.tagName === "LINK");
  assert.equal(shadowLink.getAttribute("nonce"), "csp-nonce-xyz");
  assert.equal(mountConfig.apiUrl, "https://api.selfhosted.customer.com");
  assert.equal(mountConfig.botId, "bot-gdpr-1");

  // Trigger onApiReady and verify queued Promises resolve with real values
  const invoked = [];
  mountConfig.onApiReady({
    identify: async (tok) => {
      invoked.push(["identify", tok]);
      return "identified-ok";
    },
    logout: async () => {
      invoked.push(["logout"]);
      return "logged-out-ok";
    },
    open: () => {},
    close: () => {},
    toggle: () => {},
    openVoice: () => {},
  });

  assert.equal(await identifyPromise, "identified-ok");
  assert.equal(await logoutPromise, "logged-out-ok");
  await consentPromise;
  assert.deepEqual(invoked, [["identify", "signed-visitor-jwt"], ["logout"]]);
});
