import { useEffect, useState } from "react";
import { Download, RefreshCw, Share, X } from "lucide-react";
import { SW_UPDATE_EVENT } from "./register";
import "./pwa.css";

// Subtle PWA affordances, rendered from main.tsx alongside <App/> so
// no page/sidebar component has to know about them:
//  - Install button, only when the browser fires beforeinstallprompt.
//  - iOS hint (Share -> Add to Home Screen), only on iOS Safari
//    outside standalone mode; dismissible, remembered.
//  - "Update ready" reload offer when a new service worker lands.
// Nothing renders in the common case (desktop, already installed).

interface BeforeInstallPromptEvent extends Event {
  prompt: () => Promise<void>;
  userChoice: Promise<{ outcome: "accepted" | "dismissed" }>;
}

const IOS_HINT_KEY = "atlas-ios-install-hint-dismissed";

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

export default function PwaPrompt() {
  const [installEvent, setInstallEvent] = useState<BeforeInstallPromptEvent | null>(null);
  const [updateReady, setUpdateReady] = useState(false);
  const [iosHint, setIosHint] = useState(false);

  useEffect(() => {
    if (isStandalone()) return;
    const onPrompt = (e: Event) => {
      e.preventDefault();
      setInstallEvent(e as BeforeInstallPromptEvent);
    };
    const onInstalled = () => setInstallEvent(null);
    const onUpdate = () => setUpdateReady(true);
    window.addEventListener("beforeinstallprompt", onPrompt);
    window.addEventListener("appinstalled", onInstalled);
    window.addEventListener(SW_UPDATE_EVENT, onUpdate);
    if (isIosSafari() && !localStorage.getItem(IOS_HINT_KEY)) {
      setIosHint(true);
    }
    return () => {
      window.removeEventListener("beforeinstallprompt", onPrompt);
      window.removeEventListener("appinstalled", onInstalled);
      window.removeEventListener(SW_UPDATE_EVENT, onUpdate);
    };
  }, []);

  const install = async () => {
    if (!installEvent) return;
    await installEvent.prompt();
    const { outcome } = await installEvent.userChoice;
    if (outcome === "accepted") setInstallEvent(null);
  };

  const dismissIos = () => {
    localStorage.setItem(IOS_HINT_KEY, "1");
    setIosHint(false);
  };

  if (!installEvent && !updateReady && !iosHint) return null;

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
            <X size={14} strokeWidth={1.75} aria-hidden="true" />
          </button>
        </div>
      )}
      {installEvent && (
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
            onClick={() => setInstallEvent(null)}
          >
            <X size={14} strokeWidth={1.75} aria-hidden="true" />
          </button>
        </div>
      )}
      {iosHint && !installEvent && (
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
            <X size={14} strokeWidth={1.75} aria-hidden="true" />
          </button>
        </div>
      )}
    </div>
  );
}
