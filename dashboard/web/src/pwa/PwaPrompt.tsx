import { useEffect, useState } from "react";
import { Download, RefreshCw, Share, X } from "lucide-react";
import { SW_UPDATE_EVENT } from "./register";
import { api } from "../lib/api";
import "./pwa.css";

// Subtle PWA affordances, rendered from main.tsx alongside <App/> so
// no page/sidebar component has to know about them:
//  - Install button, only when the browser fires beforeinstallprompt.
//  - iOS hint (Share -> Add to Home Screen), only on iOS Safari
//    outside standalone mode; dismissible, remembered.
//  - "Update ready" reload offer when a new service worker lands.
// Critic swarm: the install card used to appear immediately (login
// included), cover the phone bottom nav / composer Send, eat the
// first tap, and return after dismissal. Now install offers wait
// until after the first successful chat send AND an authenticated
// session, dismissal persists, and the card sits top-right below the
// top bar — never over nav or composer. Nothing renders in the
// common case (desktop, already installed).

interface BeforeInstallPromptEvent extends Event {
  prompt: () => Promise<void>;
  userChoice: Promise<{ outcome: "accepted" | "dismissed" }>;
}

const IOS_HINT_KEY = "atlas-ios-install-hint-dismissed";
const INSTALL_DISMISSED_KEY = "atlas-install-prompt-dismissed";
export const FIRST_CHAT_SENT_KEY = "atlas-first-chat-sent";
export const FIRST_CHAT_SENT_EVENT = "atlas-first-chat-sent";

function isStandalone(): boolean {
  return (
    window.matchMedia("(display-mode: standalone)").matches ||
    (navigator as { standalone?: boolean }).standalone === true
  );
}

function isIosSafari(): boolean {
  const ua = navigator.userAgent;
  const ios = /iPad|iPhone|iPod/.test(ua) ||
    // iPadOS 13+ reports as MacIntel with touch points.
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  // Chrome/Firefox on iOS cannot add PWAs the same way; Safari only.
  return ios && /Safari/.test(ua) && !/CriOS|FxiOS|EdgiOS/.test(ua);
}

function stored(key: string): boolean {
  try {
    return !!localStorage.getItem(key);
  } catch {
    return false;
  }
}

export default function PwaPrompt() {
  const [installEvent, setInstallEvent] = useState<BeforeInstallPromptEvent | null>(null);
  const [updateReady, setUpdateReady] = useState(false);
  const [iosHint, setIosHint] = useState(false);
  const [eligible, setEligible] = useState(() => stored(FIRST_CHAT_SENT_KEY));
  const [authed, setAuthed] = useState(false);

  useEffect(() => {
    // Update notices MUST register in the installed PWA too: gating
    // this whole effect on standalone meant the PWA never heard about
    // a new service worker and sat on a stale shell (old fullscreen
    // button, old tool-box indent, old footer) until force-closed.
    // Only the install offers below are browser-tab-only.
    const standalone = isStandalone();
    const onPrompt = (e: Event) => {
      e.preventDefault();
      if (!stored(INSTALL_DISMISSED_KEY)) {
        setInstallEvent(e as BeforeInstallPromptEvent);
      }
    };
    const onInstalled = () => setInstallEvent(null);
    const onUpdate = () => setUpdateReady(true);
    const onFirstChat = () => setEligible(true);
    if (!standalone) {
      window.addEventListener("beforeinstallprompt", onPrompt);
      window.addEventListener("appinstalled", onInstalled);
    }
    window.addEventListener(SW_UPDATE_EVENT, onUpdate);
    window.addEventListener(FIRST_CHAT_SENT_EVENT, onFirstChat);
    if (!standalone && isIosSafari() && !stored(IOS_HINT_KEY)) {
      setIosHint(true);
    }
    return () => {
      window.removeEventListener("beforeinstallprompt", onPrompt);
      window.removeEventListener("appinstalled", onInstalled);
      window.removeEventListener(SW_UPDATE_EVENT, onUpdate);
      window.removeEventListener(FIRST_CHAT_SENT_EVENT, onFirstChat);
    };
  }, []);

  // Install offers only inside an authenticated session (never on the
  // login/setup screens). Re-check while an offer is pending so the
  // login -> app transition is picked up without a reload.
  const installPending = eligible && (!!installEvent || iosHint);
  useEffect(() => {
    if (!installPending || authed) return;
    let live = true;
    const check = () =>
      api
        .status()
        .then((s) => live && setAuthed(!!s.authenticated))
        .catch(() => {});
    void check();
    const t = setInterval(check, 3000);
    return () => {
      live = false;
      clearInterval(t);
    };
  }, [installPending, authed]);

  const install = async () => {
    if (!installEvent) return;
    await installEvent.prompt();
    const { outcome } = await installEvent.userChoice;
    if (outcome === "accepted") {
      setInstallEvent(null);
    } else {
      dismissInstall();
    }
  };

  const dismissInstall = () => {
    try {
      localStorage.setItem(INSTALL_DISMISSED_KEY, "1");
    } catch {
      /* private mode: dismissal lasts this session via state */
    }
    setInstallEvent(null);
  };

  const dismissIos = () => {
    try {
      localStorage.setItem(IOS_HINT_KEY, "1");
    } catch {
      /* as above */
    }
    setIosHint(false);
  };

  const showInstall = installPending && authed && !!installEvent;
  const showIos = installPending && authed && iosHint && !installEvent;
  if (!showInstall && !updateReady && !showIos) return null;

  return (
    <div className="pwa-prompts" aria-live="polite">
      {updateReady && (
        <div className="pwa-card">
          <span className="pwa-card-text">A new version of Atlas is ready.</span>
          <button type="button" className="pwa-action" onClick={() => location.reload()}>
            <RefreshCw size={14} strokeWidth={1.75} aria-hidden="true" />
            Reload
          </button>
          <button
            type="button"
            className="pwa-dismiss"
            aria-label="Dismiss update notice"
            onClick={() => setUpdateReady(false)}
          >
            <X size={16} strokeWidth={1.75} aria-hidden="true" />
          </button>
        </div>
      )}
      {showInstall && (
        <div className="pwa-card">
          <span className="pwa-card-text">Install Atlas on this device.</span>
          <button type="button" className="pwa-action" onClick={install}>
            <Download size={14} strokeWidth={1.75} aria-hidden="true" />
            Install
          </button>
          <button
            type="button"
            className="pwa-dismiss"
            aria-label="Dismiss install prompt"
            onClick={dismissInstall}
          >
            <X size={16} strokeWidth={1.75} aria-hidden="true" />
          </button>
        </div>
      )}
      {showIos && (
        <div className="pwa-card">
          <span className="pwa-card-text">
            Install Atlas: tap <Share size={13} strokeWidth={1.75} aria-hidden="true" /> Share,
            then “Add to Home Screen”.
          </span>
          <button
            type="button"
            className="pwa-dismiss"
            aria-label="Dismiss install hint"
            onClick={dismissIos}
          >
            <X size={16} strokeWidth={1.75} aria-hidden="true" />
          </button>
        </div>
      )}
    </div>
  );
}
