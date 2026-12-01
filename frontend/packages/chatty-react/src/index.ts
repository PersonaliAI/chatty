"use client";

import { useEffect, useCallback, useRef } from "react";

export type ChattyVoiceDisplayMode = "drawer" | "modal";

export interface ChattyWidgetProps {
  /**
   * Your bot's unique UUID from the Chatty dashboard.
   */
  botId: string;
  /**
   * Host URL for widget.js (defaults to "https://chatty.personaliai.com/widget.js").
   */
  widgetUrl?: string;
  /**
   * Optional Chatty backend API origin override for self-hosted deployments
   * (forwarded via `data-api-url`).
   */
  apiUrl?: string;
  /**
   * Corner anchor for the launcher button ("right" | "left" | "bottom-right" | "bottom-left").
   * Defaults to "right".
   */
  position?: "right" | "left" | "bottom-right" | "bottom-left";
  /**
   * Hex color override for launcher button (e.g. "#4F46E5").
   */
  color?: string;
  /**
   * Widget visual style preset ("minimal", "playful", "corporate", etc.).
   */
  style?: string;
  /**
   * Whether to expand full-screen on mobile viewports (defaults to true).
   */
  mobileFullscreen?: boolean;
  /**
   * Whether to display the proactive greeting teaser bubble (defaults to true).
   */
  teaser?: boolean;
  /**
   * Whether to play notification audio chimes on new AI replies (defaults to true).
   */
  sound?: boolean;
  /**
   * Launch mode: "chat" (default chat widget) or "voice" (voice assistant).
   */
  mode?: "chat" | "voice";
  /**
   * Voice/panel display mode: "drawer" or "modal".
   */
  display?: ChattyVoiceDisplayMode;
  /**
   * Launcher button display: "visible" | "default" | "none"
   * (set to "none" to hide the corner button and drive via `useChatty()`).
   */
  launcher?: "visible" | "default" | "none";
  /**
   * When true, defers loading widget assets until `window.Chatty.grantConsent()`
   * or `useChatty().grantConsent()` is invoked (GDPR consent gate).
   */
  consentRequired?: boolean;
  /**
   * Optional CSP nonce forwarded onto injected widget `<script>` and `<link>` tags.
   */
  nonce?: string;
  /**
   * Called when the widget finishes mounting and the imperative API is ready.
   */
  onReady?: (api: ChattyAPI) => void;
  /**
   * Called whenever the visitor or host app opens the chat/voice panel.
   */
  onOpen?: () => void;
  /**
   * Called whenever the visitor or host app closes the chat/voice panel.
   */
  onClose?: () => void;
}

export interface ChattyAPI {
  identify: (serverSignedToken: string) => Promise<void>;
  logout: () => Promise<void>;
  open: () => void;
  close: () => void;
  toggle: () => void;
  openVoice?: (display?: ChattyVoiceDisplayMode) => void;
  closeVoice?: () => void;
  grantConsent?: () => Promise<unknown>;
  updateConfig?: (config: Record<string, unknown>) => void;
  destroy?: () => void;
}

declare global {
  interface Window {
    Chatty?: ChattyAPI;
    __chatty_loaded?: boolean;
    __chattyWidgetLoaded?: boolean;
    CHATTY_BOT_ID?: string;
  }
}

function applyScriptAttributes(script: HTMLScriptElement, props: ChattyWidgetProps): void {
  script.setAttribute("data-id", props.botId);
  script.setAttribute("data-chatty-script", props.botId);
  script.setAttribute("data-position", props.position ?? "right");
  if (props.color) script.setAttribute("data-color", props.color);
  else script.removeAttribute("data-color");
  if (props.style) script.setAttribute("data-style", props.style);
  else script.removeAttribute("data-style");
  script.setAttribute("data-mobile-fullscreen", String(props.mobileFullscreen ?? true));
  script.setAttribute("data-teaser", String(props.teaser ?? true));
  script.setAttribute("data-sound", String(props.sound ?? true));
  if (props.mode) script.setAttribute("data-mode", props.mode);
  else script.removeAttribute("data-mode");
  if (props.display) script.setAttribute("data-display", props.display);
  else script.removeAttribute("data-display");
  if (props.launcher) script.setAttribute("data-launcher", props.launcher);
  else script.removeAttribute("data-launcher");
  if (props.apiUrl) script.setAttribute("data-api-url", props.apiUrl);
  else script.removeAttribute("data-api-url");
  if (props.consentRequired) script.setAttribute("data-consent-required", "true");
  else script.removeAttribute("data-consent-required");
  if (props.nonce) {
    script.setAttribute("data-nonce", props.nonce);
    script.setAttribute("nonce", props.nonce);
  } else {
    script.removeAttribute("data-nonce");
  }
}

/**
 * Official lightweight React component for Chatty.
 *
 * Mounts the Chatty AI chat assistant into an isolated Shadow DOM container via
 * `widget.js`, supports reactive prop updates, lifecycle callbacks, GDPR consent
 * gating, and clean unmount teardown — with zero LiveKit or heavy UI dependencies
 * in the root bundle.
 *
 * For native inline chat or headless state, import from `@personaliai/react-widget/chat`.
 * For the native WebRTC voice surface, import from `@personaliai/react-widget/voice`.
 * For commerce/media cards, import from `@personaliai/react-widget/cards`.
 */
export function ChattyWidget(props: ChattyWidgetProps): null {
  const {
    botId,
    widgetUrl = "https://chatty.personaliai.com/widget.js",
    apiUrl,
    position = "right",
    color,
    style,
    mobileFullscreen = true,
    teaser = true,
    sound = true,
    mode,
    display,
    launcher,
    consentRequired = false,
    nonce,
    onReady,
    onOpen,
    onClose,
  } = props;

  const onReadyRef = useRef(onReady);
  const onOpenRef = useRef(onOpen);
  const onCloseRef = useRef(onClose);
  const scriptElRef = useRef<HTMLScriptElement | null>(null);
  const ownedScriptRef = useRef(false);

  onReadyRef.current = onReady;
  onOpenRef.current = onOpen;
  onCloseRef.current = onClose;

  // Bind lifecycle event listeners (`chatty:ready`, `chatty:open`, `chatty:close`)
  useEffect(() => {
    if (typeof window === "undefined") return;

    const handleReady = () => {
      if (window.Chatty) {
        onReadyRef.current?.(window.Chatty);
      }
    };
    const handleOpen = () => onOpenRef.current?.();
    const handleClose = () => onCloseRef.current?.();

    window.addEventListener("chatty:ready", handleReady);
    window.addEventListener("chatty:open", handleOpen);
    window.addEventListener("chatty:close", handleClose);

    return () => {
      window.removeEventListener("chatty:ready", handleReady);
      window.removeEventListener("chatty:open", handleOpen);
      window.removeEventListener("chatty:close", handleClose);
    };
  }, []);

  // Mount & tear down loader script when botId, widgetUrl, consentRequired, or nonce changes
  useEffect(() => {
    if (typeof window === "undefined" || !botId) return;

    const existing = document.querySelector<HTMLScriptElement>(
      `script[data-chatty-script="${botId}"]`
    );

    if (existing) {
      scriptElRef.current = existing;
      ownedScriptRef.current = false;
      applyScriptAttributes(existing, {
        botId,
        widgetUrl,
        apiUrl,
        position,
        color,
        style,
        mobileFullscreen,
        teaser,
        sound,
        mode,
        display,
        launcher,
        consentRequired,
        nonce,
      });
      window.Chatty?.updateConfig?.({
        botId,
        apiUrl: apiUrl ?? null,
        position,
        color: color ?? null,
        style: style ?? null,
        mobileFullscreen,
        teaserEnabled: teaser,
        soundEnabled: sound,
        mode: mode ?? "chat",
        display: display ?? "drawer",
        launcher: launcher ?? "visible",
      });
      return;
    }

    // If a different bot was previously mounted by Chatty, cleanly destroy it first
    if (window.__chatty_loaded || window.__chattyWidgetLoaded) {
      window.Chatty?.destroy?.();
    }

    const script = document.createElement("script");
    script.src = widgetUrl;
    script.defer = true;
    applyScriptAttributes(script, {
      botId,
      widgetUrl,
      apiUrl,
      position,
      color,
      style,
      mobileFullscreen,
      teaser,
      sound,
      mode,
      display,
      launcher,
      consentRequired,
      nonce,
    });

    document.body.appendChild(script);
    scriptElRef.current = script;
    ownedScriptRef.current = true;

    return () => {
      if (typeof window !== "undefined") {
        window.Chatty?.close?.();
        if (ownedScriptRef.current) {
          window.Chatty?.destroy?.();
          if (scriptElRef.current?.parentNode) {
            scriptElRef.current.parentNode.removeChild(scriptElRef.current);
          }
          scriptElRef.current = null;
          ownedScriptRef.current = false;
        }
      }
    };
    // Config-only props are applied reactively in the effect below without reloading widget.js
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [botId, widgetUrl, consentRequired, nonce]);

  // Reactively sync config props without reloading widget.js
  useEffect(() => {
    if (typeof window === "undefined" || !botId) return;
    if (scriptElRef.current) {
      applyScriptAttributes(scriptElRef.current, {
        botId,
        widgetUrl,
        apiUrl,
        position,
        color,
        style,
        mobileFullscreen,
        teaser,
        sound,
        mode,
        display,
        launcher,
        consentRequired,
        nonce,
      });
    }
    window.Chatty?.updateConfig?.({
      botId,
      apiUrl: apiUrl ?? null,
      position,
      color: color ?? null,
      style: style ?? null,
      mobileFullscreen,
      teaserEnabled: teaser,
      soundEnabled: sound,
      mode: mode ?? "chat",
      display: display ?? "drawer",
      launcher: launcher ?? "visible",
    });
  }, [
    botId,
    widgetUrl,
    apiUrl,
    position,
    color,
    style,
    mobileFullscreen,
    teaser,
    sound,
    mode,
    display,
    launcher,
    consentRequired,
    nonce,
  ]);

  return null;
}

// Named alias for flexibility
export const ChatWidget = ChattyWidget;
export type ChatWidgetProps = ChattyWidgetProps;

/**
 * SSR-safe hook to programmatically control the mounted Chatty widget.
 */
export function useChatty() {
  const open = useCallback(() => {
    if (typeof window !== "undefined" && window.Chatty) {
      window.Chatty.open();
    }
  }, []);

  const close = useCallback(() => {
    if (typeof window !== "undefined" && window.Chatty) {
      window.Chatty.close();
    }
  }, []);

  const toggle = useCallback(() => {
    if (typeof window !== "undefined" && window.Chatty) {
      window.Chatty.toggle();
    }
  }, []);

  const openVoice = useCallback((display?: ChattyVoiceDisplayMode) => {
    if (typeof window !== "undefined" && window.Chatty?.openVoice) {
      window.Chatty.openVoice(display);
    }
  }, []);

  const closeVoice = useCallback(() => {
    if (typeof window !== "undefined" && window.Chatty?.closeVoice) {
      window.Chatty.closeVoice();
    } else if (typeof window !== "undefined" && window.Chatty) {
      window.Chatty.close();
    }
  }, []);

  const identify = useCallback((token: string): Promise<void> => {
    if (typeof window === "undefined" || !window.Chatty) {
      return Promise.reject(new Error("Chatty is not ready"));
    }
    return window.Chatty.identify(token);
  }, []);

  const logout = useCallback((): Promise<void> => {
    if (typeof window === "undefined" || !window.Chatty) {
      return Promise.reject(new Error("Chatty is not ready"));
    }
    return window.Chatty.logout();
  }, []);

  const grantConsent = useCallback((): Promise<unknown> => {
    if (typeof window === "undefined" || !window.Chatty?.grantConsent) {
      return Promise.resolve();
    }
    return window.Chatty.grantConsent();
  }, []);

  return {
    open,
    close,
    toggle,
    openVoice,
    closeVoice,
    identify,
    logout,
    grantConsent,
  };
}

export default ChattyWidget;
