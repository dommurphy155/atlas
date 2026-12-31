import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
// Self-hosted type (bundled woff2, no runtime font CDN):
// Geist + Geist Mono for UI/code, Newsreader for the display greeting.
import "@fontsource-variable/geist";
import "@fontsource-variable/geist-mono";
import "@fontsource-variable/newsreader";
import "./styles/tokens.css";
import "./styles/shell.css";
import "./styles/chat.css";
import "./styles/chat-responsive.css";
import "./styles/room.css";
import "./styles/phone.css";
import "./styles/atlas-operator.css";
import PwaPrompt from "./pwa/PwaPrompt";
import { trackVisualViewport } from "./lib/viewport";
import { installChunkReloadHandlers } from "./lib/chunkReload";
import { registerServiceWorker } from "./pwa/register";
import {
  applyAppearance,
  fetchAppearance,
  loadAppearance,
} from "./lib/appearance";

/* Saved appearance before first paint (no theme flash), then reconcile
   with the backend copy async — it applies + re-saves locally if the
   server has one, and silently keeps the local copy otherwise. */
applyAppearance(loadAppearance());
void fetchAppearance();

installChunkReloadHandlers();
registerServiceWorker();
trackVisualViewport();

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <App />
    <PwaPrompt />
  </React.StrictMode>,
);
