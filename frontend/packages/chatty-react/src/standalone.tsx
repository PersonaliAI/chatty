"use client";

import { useState, useEffect, useRef, useCallback } from "react";
import { visitorIdentityClient } from "./visitor-identity";
import { createRoot, type Root } from "react-dom/client";
import ChatWidgetCore, { type ChatWidgetCoreProps } from "./ChatWidgetCore";
import { getOnColor, hexToRgb } from "./color-contrast";
import { normalizeWidgetStyle } from "./widget-style";
import "./standalone.css";
import "katex/dist/katex.min.css";
import {
  Bot,
  Headphones,
  Sparkles,
  MessageSquare,
  MessageCircle,
  User,
  X,
  type LucideIcon,
} from "lucide-react";

const DEFAULT_BACKEND_URL =
  (typeof process !== "undefined" ? process.env?.NEXT_PUBLIC_BACKEND_URL : undefined) ??
  "https://api.chatty.personaliai.com";

const LAUNCHER_ICONS: Record<string, LucideIcon> = {
  bot: Bot,
  headset: Headphones,
  headphones: Headphones,
  sparkles: Sparkles,
  message: MessageSquare,
  chat: MessageCircle,
  user: User,
};

const LAUNCHER_STYLES: Record<string, { bg: string; radius: string; shadow: string; dot: string }> = {
  minimal: { bg: "#1c1a15", radius: "50%", shadow: "0 6px 16px rgba(0,0,0,.18)", dot: "#f3f2ee" },
  playful: { bg: "#ff8a5c", radius: "50%", shadow: "0 8px 20px rgba(255,138,92,.45)", dot: "#ffffff" },
  corporate: { bg: "#1c2e4a", radius: "10px", shadow: "0 6px 16px rgba(28,46,74,.3)", dot: "#8fb0dc" },
  "dark-sleek": { bg: "#14141a", radius: "50%", shadow: "0 0 24px rgba(0,229,199,.35)", dot: "#00e5c7" },
  "gradient-glow": { bg: "linear-gradient(135deg,#a855f7,#ec4899)", radius: "50%", shadow: "0 10px 26px rgba(168,85,247,.4)", dot: "#ffffff" },
  glassmorphism: { bg: "rgba(255,255,255,.25)", radius: "50%", shadow: "0 8px 24px rgba(0,0,0,.2)", dot: "#ffffff" },
  ecommerce: { bg: "#0f9d8c", radius: "50%", shadow: "0 8px 20px rgba(15,157,140,.35)", dot: "#ffffff" },
  "healthcare-calm": { bg: "#6f9c7d", radius: "50%", shadow: "0 8px 20px rgba(111,156,125,.35)", dot: "#f4f7f3" },
  neubrutalism: { bg: "#111111", radius: "6px", shadow: "5px 5px 0 0 #111111", dot: "#ffde59" },
  "luxury-editorial": { bg: "#161412", radius: "50%", shadow: "0 8px 22px rgba(0,0,0,.3)", dot: "#b08a3e" },
  "agentic-craft": { bg: "#09090b", radius: "50%", shadow: "0 8px 24px rgba(0,0,0,.5), 0 0 16px rgba(0,128,235,.35)", dot: "#0080eb" },
};

// Named presets, not raw pixel props, so a bot owner's saved choice keeps
// working even if these numbers are retuned later.
const PANEL_SIZE_PRESETS: Record<string, { width: number; height: number }> = {
  compact: { width: 320, height: 460 },
  default: { width: 380, height: 560 },
  large: { width: 440, height: 660 },
};
const MIN_PANEL_WIDTH = 300;
const MIN_PANEL_HEIGHT = 380;
const MAX_PANEL_WIDTH = 720;
const MAX_PANEL_HEIGHT = 860;

const PANEL_RADIUS: Record<string, string> = {
  minimal: "18px", playful: "28px", corporate: "10px", "dark-sleek": "16px",
  "gradient-glow": "24px", glassmorphism: "20px", ecommerce: "14px",
  "healthcare-calm": "18px", neubrutalism: "4px", "luxury-editorial": "6px", "agentic-craft": "16px",
};

function getLauncherRadius(shape: string | undefined, presetRadius: string | undefined, side: "left" | "right"): string {
  if (shape === "circle") return "50%";
  if (shape === "square") return "0px";
  if (shape === "rounded") return "12px";
  if (shape === "bubble") return side === "left" ? "24px 24px 24px 4px" : "24px 24px 4px 24px";
  return presetRadius || "50%";
}

function parsePositionSide(position: string | null | undefined): "left" | "right" {
  const normalized = String(position || "right").trim().toLowerCase();
  return normalized === "left" || normalized === "bottom-left" ? "left" : "right";
}

interface TriggerRule {
  type: string;
  value?: string | number;
  message?: string;
}

export interface ChattyWidgetApi {
  identify: (token: string) => Promise<void>;
  logout: () => Promise<void>;
  open: () => void;
  openVoice: (displayMode?: "drawer" | "modal") => void;
  close: () => void;
  toggle: () => void;
}

export interface StandaloneMountOptions {
  botId: string;
  color?: string | null;
  style?: string | null;
  position?: "left" | "right" | "bottom-left" | "bottom-right" | string;
  mobileFullscreen?: boolean;
  teaserEnabled?: boolean;
  soundEnabled?: boolean;
  mode?: "chat" | "voice";
  display?: "drawer" | "modal";
  launcher?: "visible" | "default" | "none";
  apiUrl?: string | null;
  onOpen?: () => void;
  onClose?: () => void;
  onApiReady?: (api: ChattyWidgetApi) => void;
}

export function ChattyStandaloneApp({
  botId,
  color: colorAttr,
  style: styleAttr,
  position = "right",
  mobileFullscreen = true,
  teaserEnabled = true,
  soundEnabled = true,
  mode = "chat",
  display = "drawer",
  launcher = "visible",
  apiUrl,
  onOpen,
  onClose,
  onApiReady,
}: StandaloneMountOptions) {
  const trimmedApiUrl = (apiUrl || "").trim();
  let apiUrlEnd = trimmedApiUrl.length;
  while (apiUrlEnd > 0 && trimmedApiUrl.charCodeAt(apiUrlEnd - 1) === 47) {
    apiUrlEnd -= 1;
  }
  const backendUrl = (apiUrlEnd === trimmedApiUrl.length ? trimmedApiUrl : trimmedApiUrl.slice(0, apiUrlEnd)) || DEFAULT_BACKEND_URL;
  const side = parsePositionSide(position);
  const hideLauncher = launcher === "none";

  const [open, setOpen] = useState(false);
  const [activeDisplay, setActiveDisplay] = useState<"drawer" | "modal">(display);
  const [voiceOpenRequest, setVoiceOpenRequest] = useState(0);
  const [unread, setUnread] = useState(0);
  const [coreReady, setCoreReady] = useState(false);
  const [themeLoaded, setThemeLoaded] = useState(false);
  const [isMobile, setIsMobile] = useState(() =>
    typeof window !== "undefined" ? window.innerWidth <= 480 : false
  );

  useEffect(() => {
    setActiveDisplay(display);
  }, [display]);

  const [panelSize, setPanelSize] = useState("default");
  const [customSize, setCustomSize] = useState<{ width: number; height: number } | null>(null);
  const resizeDragRef = useRef<{ startX: number; startY: number; startW: number; startH: number } | null>(null);
  const resizeCleanupRef = useRef<(() => void) | null>(null);

  // Clean up any active window pointer listeners if the widget unmounts mid-drag.
  useEffect(() => {
    return () => {
      resizeCleanupRef.current?.();
      resizeCleanupRef.current = null;
    };
  }, []);

  // Cached theme for instant zero-flash initial render
  const cachedTheme = (() => {
    if (typeof window === "undefined") return null;
    try {
      const raw = localStorage.getItem(`chatty_theme_cache_${botId}`);
      return raw ? JSON.parse(raw) : null;
    } catch { return null; }
  })();

  const [currentDesign, setCurrentDesign] = useState(() => cachedTheme?.widgetStyle || normalizeWidgetStyle(styleAttr));
  const [launcherBg, setLauncherBg] = useState(() => cachedTheme?.launcherBg || colorAttr || LAUNCHER_STYLES[normalizeWidgetStyle(styleAttr)]?.bg || "#f97316");
  const [launcherRadius, setLauncherRadius] = useState(() => cachedTheme?.launcherRadius || LAUNCHER_STYLES[normalizeWidgetStyle(styleAttr)]?.radius || "50%");
  const [launcherShadow, setLauncherShadow] = useState(() => cachedTheme?.launcherShadow || LAUNCHER_STYLES[normalizeWidgetStyle(styleAttr)]?.shadow || "0 6px 24px rgba(0,0,0,.25)");
  const [launcherIconOverride, setLauncherIconOverride] = useState<string | null>(() => cachedTheme?.launcherIconOverride || null);
  const [avatarIconType, setAvatarIconType] = useState(() => cachedTheme?.avatarIconType || "logo");
  const [customIconUrl, setCustomIconUrl] = useState<string | null>(() => cachedTheme?.customIconUrl || null);
  const [customLogoBgColor, setCustomLogoBgColor] = useState(() => cachedTheme?.customLogoBgColor || "");

  // Launcher stays strictly hidden until all customized assets, styles, and widget core settle
  const [revealed, setRevealed] = useState(false);
  const [teaserVisible, setTeaserVisible] = useState(false);
  const [teaserText, setTeaserText] = useState(() => mode === "voice" ? "🎙️ Talk with our AI voice assistant" : "👋 Need help? Chat with us.");
  const triggerRulesRef = useRef<TriggerRule[]>([]);

  const openRef = useRef(open);
  openRef.current = open;

  useEffect(() => {
    if (typeof document === "undefined") return;
    const host = document.getElementById("chatty-widget-host");
    if (!host) return;
    if (open && activeDisplay === "modal") {
      host.style.cssText = "position:fixed;inset:0;width:100%;height:100%;z-index:2147483646;pointer-events:auto;";
    } else {
      host.style.cssText = "position:fixed;bottom:0;right:0;width:auto;height:auto;z-index:2147483646;pointer-events:none;";
    }
  }, [open, activeDisplay]);

  const [notificationGranted, setNotificationGranted] = useState(() =>
    typeof window !== "undefined" && "Notification" in window && Notification.permission === "granted"
  );

  const audioCtxRef = useRef<AudioContext | null>(null);

  useEffect(() => {
    const handleResize = () => {
      setIsMobile(window.innerWidth <= 480);
    };
    window.addEventListener("resize", handleResize);
    return () => window.removeEventListener("resize", handleResize);
  }, []);

  const playChime = () => {
    if (!soundEnabled || typeof window === "undefined") return;
    try {
      const AC = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      if (!audioCtxRef.current) audioCtxRef.current = new AC();
      const ctx = audioCtxRef.current;
      if (ctx.state === "suspended") ctx.resume();
      const now = ctx.currentTime;
      [880, 1320].forEach((freq, i) => {
        const o = ctx.createOscillator();
        const g = ctx.createGain();
        o.type = "sine";
        o.frequency.value = freq;
        o.connect(g);
        g.connect(ctx.destination);
        const t = now + i * 0.12;
        g.gain.setValueAtTime(0.0001, t);
        g.gain.exponentialRampToValueAtTime(0.12, t + 0.02);
        g.gain.exponentialRampToValueAtTime(0.0001, t + 0.18);
        o.start(t);
        o.stop(t + 0.2);
      });
    } catch {}
  };

  const applyThemeData = useCallback((d: any) => {
    if (!d) return;

    let activeDesign = normalizeWidgetStyle(styleAttr);
    let shapeVal: string | undefined = undefined;
    let activeLogoBg = "";

    if (d.widget_style) {
      const parts = String(d.widget_style).split(":");
      activeDesign = normalizeWidgetStyle(parts[0]);
      if (parts[1]) activeLogoBg = parts[1];
      if (parts[2]) shapeVal = parts[2];
    }

    setCurrentDesign(activeDesign);
    const preset = LAUNCHER_STYLES[activeDesign];

    const activeRadius = getLauncherRadius(shapeVal, preset?.radius || "50%", side);
    const activeShadow = preset?.shadow || "0 6px 24px rgba(0,0,0,.25)";
    if (activeLogoBg) setCustomLogoBgColor(activeLogoBg);

    const isLogoAvatar = (!d.avatar_icon || d.avatar_icon === "logo");
    const defaultBg = (isLogoAvatar && activeLogoBg)
      ? activeLogoBg
      : (d.primary_color || preset?.bg || "#f97316");

    const activeBg = colorAttr || d.color_scheme?.launcher?.bg || defaultBg;
    let activeIconOverride: string | null = null;

    setLauncherBg(activeBg);
    setLauncherRadius(activeRadius);
    setLauncherShadow(activeShadow);

    if (d.color_scheme?.launcher?.text) {
      activeIconOverride = d.color_scheme.launcher.text;
      setLauncherIconOverride(d.color_scheme.launcher.text);
    }

    let activeAvatarIcon = "logo";
    if (d.avatar_icon) {
      activeAvatarIcon = d.avatar_icon;
      setAvatarIconType(d.avatar_icon);
    }
    const logo = (d.avatar_icon === "custom" && d.avatar_url) ? d.avatar_url : d.logo_url;
    if (logo) setCustomIconUrl(logo);

    if (d.panel_size && PANEL_SIZE_PRESETS[d.panel_size]) setPanelSize(d.panel_size);

    if (d.teaser_message || d.welcome_message) {
      setTeaserText(d.teaser_message || d.welcome_message);
    }

    if (d.trigger_rules) {
      try {
        const rules = typeof d.trigger_rules === "string" ? JSON.parse(d.trigger_rules) : d.trigger_rules;
        if (Array.isArray(rules)) triggerRulesRef.current = rules;
      } catch {}
    }

    // Cache for subsequent visits
    try {
      localStorage.setItem(`chatty_theme_cache_${botId}`, JSON.stringify({
        widgetStyle: activeDesign,
        launcherBg: activeBg,
        launcherRadius: activeRadius,
        launcherShadow: activeShadow,
        launcherIconOverride: activeIconOverride,
        avatarIconType: activeAvatarIcon,
        customIconUrl: logo,
        customLogoBgColor: activeLogoBg,
      }));
    } catch {}

    setThemeLoaded(true);
  }, [botId, colorAttr, styleAttr, side]);

  useEffect(() => {
    let cancelled = false;
    let teaserTimer: ReturnType<typeof setTimeout> | null = null;

    // Safety fallback: if network hangs or is blocked (e.g. adblocker), reveal after 4 seconds
    const safetyTimer = setTimeout(() => {
      if (!cancelled) setRevealed(true);
    }, 4000);

    fetch(`${backendUrl}/api/widget/theme?bot_id=${encodeURIComponent(botId)}&t=${Date.now()}`)
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (cancelled || !d) return;
        applyThemeData(d);

        // Schedule proactive teaser bubble once per load (cleaned up on unmount)
        if (teaserEnabled && !hideLauncher) {
          teaserTimer = setTimeout(() => {
            if (!cancelled && !openRef.current) setTeaserVisible(true);
          }, 6000);
        }
      })
      .catch(() => {
        if (!cancelled) setThemeLoaded(true);
      })
      .finally(() => {
        clearTimeout(safetyTimer);
      });

    return () => {
      cancelled = true;
      clearTimeout(safetyTimer);
      if (teaserTimer) clearTimeout(teaserTimer);
    };
  }, [botId, backendUrl, applyThemeData, teaserEnabled, hideLauncher]);

  // Reveal strictly after both launcher customizations and ChatWidgetCore have settled
  useEffect(() => {
    if (themeLoaded && coreReady) {
      const raf = requestAnimationFrame(() => {
        setRevealed(true);
      });
      return () => cancelAnimationFrame(raf);
    }
  }, [themeLoaded, coreReady]);

  const handleOpen = useCallback((next: boolean) => {
    setOpen(next);
    if (next) {
      setUnread(0);
      setTeaserVisible(false);
      if (mode === "voice") {
        setVoiceOpenRequest((v) => v + 1);
      }
      onOpen?.();
    } else {
      onClose?.();
    }
  }, [mode, onOpen, onClose]);

  useEffect(() => {
    if (!onApiReady || !revealed) return;
    onApiReady({
      identify: (token) => visitorIdentityClient(botId, backendUrl).identify(token),
      logout: () => visitorIdentityClient(botId, backendUrl).logout(),
      open: () => handleOpen(true),
      openVoice: (displayOverride?: "drawer" | "modal") => {
        if (displayOverride === "modal" || displayOverride === "drawer") {
          setActiveDisplay(displayOverride);
        }
        handleOpen(true);
        setVoiceOpenRequest((value) => value + 1);
      },
      close: () => handleOpen(false),
      toggle: () => handleOpen(!openRef.current),
    });
  }, [onApiReady, revealed, botId, backendUrl, handleOpen]);

  const iconColor = (() => {
    if (launcherIconOverride && launcherBg && launcherBg.startsWith("#") && launcherIconOverride.startsWith("#")) {
      const [r1, g1, b1] = hexToRgb(launcherBg);
      const [r2, g2, b2] = hexToRgb(launcherIconOverride);
      if (Math.abs(r1 - r2) + Math.abs(g1 - g2) + Math.abs(b1 - b2) < 50) {
        return getOnColor(launcherBg);
      }
      return launcherIconOverride;
    }
    return launcherIconOverride || getOnColor(launcherBg);
  })();
  const panelRadius = (colorAttr ? null : PANEL_RADIUS[currentDesign]) || "16px";

  const activePreset = PANEL_SIZE_PRESETS[panelSize] || PANEL_SIZE_PRESETS.default;
  const panelWidth = customSize?.width ?? activePreset.width;
  const panelHeight = customSize?.height ?? activePreset.height;

  const handleResizePointerDown = (e: React.PointerEvent) => {
    e.preventDefault();
    resizeCleanupRef.current?.();
    resizeDragRef.current = { startX: e.clientX, startY: e.clientY, startW: panelWidth, startH: panelHeight };
    const widthSign = side === "right" ? -1 : 1;
    const onMove = (ev: PointerEvent) => {
      const drag = resizeDragRef.current;
      if (!drag) return;
      const nextWidth = drag.startW + (ev.clientX - drag.startX) * widthSign;
      const nextHeight = drag.startH - (ev.clientY - drag.startY);
      setCustomSize({
        width: Math.min(MAX_PANEL_WIDTH, Math.max(MIN_PANEL_WIDTH, nextWidth)),
        height: Math.min(MAX_PANEL_HEIGHT, Math.max(MIN_PANEL_HEIGHT, nextHeight)),
      });
    };
    const cleanup = () => {
      resizeDragRef.current = null;
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", cleanup);
      window.removeEventListener("pointercancel", cleanup);
      if (resizeCleanupRef.current === cleanup) {
        resizeCleanupRef.current = null;
      }
    };
    resizeCleanupRef.current = cleanup;
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", cleanup);
    window.addEventListener("pointercancel", cleanup);
  };

  const renderIcon = () => {
    if (open) {
      return <X style={{ width: 28, height: 28, stroke: iconColor }} />;
    }
    if (avatarIconType && LAUNCHER_ICONS[avatarIconType]) {
      const Icon = LAUNCHER_ICONS[avatarIconType];
      return <Icon style={{ width: 28, height: 28, stroke: iconColor }} />;
    }
    if (customIconUrl) {
      const needsInnerBg = customLogoBgColor && launcherBg !== customLogoBgColor;
      return (
        <img
          src={customIconUrl}
          alt=""
          style={{ width: 36, height: 36, borderRadius: "50%", objectFit: "contain", backgroundColor: needsInnerBg ? customLogoBgColor : "transparent" }}
        />
      );
    }
    return <MessageCircle style={{ width: 28, height: 28, stroke: iconColor }} />;
  };

  return (
    <div className="chatty-standalone-root font-sans antialiased text-foreground text-sm" style={{ colorScheme: "normal" }}>
      {/* Teaser Bubble */}
      {!hideLauncher && teaserVisible && !open && teaserEnabled && (
        <div
          onClick={() => handleOpen(true)}
          style={{
            position: "fixed",
            bottom: "92px",
            [side]: "20px",
            maxWidth: "280px",
            background: "#ffffff",
            color: "#111827",
            borderRadius: "14px",
            padding: "12px 32px 12px 14px",
            boxShadow: "0 8px 30px rgba(0,0,0,.18)",
            cursor: "pointer",
            zIndex: 2147483646,
            fontFamily: "system-ui, -apple-system, sans-serif",
            fontSize: "14px",
            lineHeight: 1.45,
            transition: "all 0.25s ease",
            pointerEvents: "auto",
          }}
        >
          <button
            type="button"
            aria-label="Dismiss"
            onClick={(e) => {
              e.stopPropagation();
              setTeaserVisible(false);
            }}
            style={{
              position: "absolute",
              top: 0,
              right: 0,
              width: "28px",
              height: "28px",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              fontSize: "18px",
              lineHeight: 1,
              color: "#9ca3af",
              cursor: "pointer",
              background: "transparent",
              border: "none",
              padding: 0,
            }}
          >
            &times;
          </button>
          <span>{teaserText}</span>
        </div>
      )}

      {/* Chat Panel (Native Vector DOM - Zero Iframe Blur!) */}
      <div
        className="chatty-panel-container"
        style={{
          position: "fixed",
          zIndex: 2147483646,
          display: "flex",
          flexDirection: "column",
          overflow: "hidden",
          backgroundColor: "#ffffff",
          boxShadow: "0 12px 48px rgba(0,0,0,.28)",
          transition: "opacity 0.2s ease, transform 0.2s ease",
          opacity: open ? 1 : 0,
          transform: open ? "none" : "translateY(12px)",
          pointerEvents: open ? "auto" : "none",
          ...(isMobile && mobileFullscreen
            ? {
                bottom: "0px",
                [side]: "0px",
                width: "100vw",
                height: "100dvh",
                maxWidth: "100vw",
                maxHeight: "100dvh",
                borderRadius: "0px",
              }
            : activeDisplay === "modal"
              ? {
                  top: "50%",
                  left: "50%",
                  transform: open ? "translate(-50%, -50%)" : "translate(-50%, calc(-50% + 12px))",
                  width: `${Math.max(panelWidth, 420)}px`,
                  height: `${Math.max(panelHeight, 580)}px`,
                  maxWidth: "calc(100vw - 32px)",
                  maxHeight: "calc(100vh - 48px)",
                  borderRadius: panelRadius,
                }
              : {
                  bottom: hideLauncher ? "20px" : "92px",
                  [side]: "20px",
                  width: `${panelWidth}px`,
                  height: `${panelHeight}px`,
                  maxWidth: "calc(100vw - 40px)",
                  maxHeight: "calc(100vh - 120px)",
                  borderRadius: panelRadius,
                }),
        }}
      >
        {!(isMobile && mobileFullscreen) && activeDisplay !== "modal" && (
          <div
            onPointerDown={handleResizePointerDown}
            title="Drag to resize"
            style={{
              position: "absolute",
              top: 0,
              [side]: 0,
              width: "18px",
              height: "18px",
              cursor: side === "right" ? "nesw-resize" : "nwse-resize",
              zIndex: 1,
              touchAction: "none",
            }}
          >
            <svg
              width="10"
              height="10"
              viewBox="0 0 10 10"
              style={{
                position: "absolute",
                top: "4px",
                [side]: "4px",
                opacity: 0.35,
                transform: side === "left" ? "scaleX(-1)" : undefined,
              }}
            >
              <path d="M9 1L1 9M9 5L5 9" stroke="#9ca3af" strokeWidth="1.4" strokeLinecap="round" />
            </svg>
          </div>
        )}
        <ChatWidgetCore
          botId={botId}
          apiUrl={backendUrl}
          forceFullscreen={isMobile && mobileFullscreen}
          notificationGranted={notificationGranted}
          onThemeLoaded={(themeData) => applyThemeData(themeData)}
          onWidgetReady={() => setCoreReady(true)}
          onWidgetClose={() => handleOpen(false)}
          voiceOpenRequest={voiceOpenRequest}
          onAssistantMessage={() => {
            if (!openRef.current) {
              setUnread((u) => u + 1);
              playChime();
              if (typeof window !== "undefined" && "Notification" in window && Notification.permission === "granted") {
                try {
                  const notification = new Notification("New reply from Chatty", {
                    body: "You have a new message waiting.",
                  });
                  notification.onclick = () => { window.focus(); handleOpen(true); };
                } catch {}
              }
            }
          }}
          onRequestNotificationPermission={() => {
            if (typeof window === "undefined" || !("Notification" in window)) return;
            Notification.requestPermission().then((permission) => {
              setNotificationGranted(permission === "granted");
            });
          }}
          onTriggerNotification={(botName, bodyText, avatarUrl) => {
            if (
              typeof window === "undefined" ||
              !("Notification" in window) ||
              Notification.permission !== "granted" ||
              openRef.current
            )
              return;
            try {
              const notification = new Notification(botName, {
                body: bodyText,
                icon: avatarUrl || undefined,
              });
              notification.onclick = () => {
                window.focus();
                handleOpen(true);
              };
            } catch {}
          }}
        />
      </div>

      {/* Floating Launcher Button (omitted when launcher="none") */}
      {!hideLauncher && (!open || !(isMobile && mobileFullscreen)) && (
        <button
          type="button"
          onClick={(e) => {
            e.preventDefault();
            e.stopPropagation();
            handleOpen(!open);
          }}
          aria-label={open ? "Close chat" : "Open chat"}
          title={open ? "Close Chat Assistant" : "Chat Assistant"}
          style={{
            position: "fixed",
            bottom: "20px",
            [side]: "20px",
            width: "60px",
            height: "60px",
            border: "none",
            borderRadius: launcherRadius,
            background: launcherBg,
            boxShadow: launcherShadow,
            color: iconColor,
            cursor: "pointer",
            zIndex: 2147483647,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            padding: 0,
            transform: revealed ? "scale(1)" : "scale(0.85)",
            transition: "transform 0.3s cubic-bezier(0.16, 1, 0.3, 1), opacity 0.25s ease",
            touchAction: "manipulation",
            opacity: revealed ? 1 : 0,
            pointerEvents: revealed ? "auto" : "none",
          }}
        >
          {renderIcon()}
          {!open && unread > 0 && (
            <span
              style={{
                position: "absolute",
                top: "-4px",
                right: "-4px",
                minWidth: "20px",
                height: "20px",
                borderRadius: "10px",
                background: "#ef4444",
                color: "#ffffff",
                fontSize: "11px",
                fontWeight: "bold",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                padding: "0 6px",
                boxShadow: "0 1px 4px rgba(0,0,0,.3)",
              }}
            >
              {unread > 9 ? "9+" : unread}
            </span>
          )}
        </button>
      )}
    </div>
  );
}

const mountedRoots = new Map<HTMLElement | ShadowRoot, Root>();

export function mountChatty(
  target: HTMLElement | ShadowRoot,
  options: StandaloneMountOptions
) {
  let root = mountedRoots.get(target);
  if (!root) {
    root = createRoot(target as HTMLElement);
    mountedRoots.set(target, root);
  }
  root.render(<ChattyStandaloneApp {...options} />);
  return {
    unmount: () => {
      root?.unmount();
      mountedRoots.delete(target);
    },
  };
}

export function mountChattyPanel(
  target: HTMLElement | ShadowRoot,
  options: ChatWidgetCoreProps
) {
  let root = mountedRoots.get(target);
  if (!root) {
    root = createRoot(target as HTMLElement);
    mountedRoots.set(target, root);
  }
  root.render(
    <div style={{ width: "100%", height: "100%" }}>
      <ChatWidgetCore {...options} />
    </div>
  );
  return {
    unmount: () => {
      root?.unmount();
      mountedRoots.delete(target);
    },
  };
}

// Attach to window for direct browser usage
if (typeof window !== "undefined") {
  (window as unknown as {
    ChattyDOM: { mount: typeof mountChatty; mountPanel: typeof mountChattyPanel };
  }).ChattyDOM = {
    mount: mountChatty,
    mountPanel: mountChattyPanel,
  };
}
