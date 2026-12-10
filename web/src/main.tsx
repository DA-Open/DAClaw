import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import "./index.css";
import App from "./App";
import { I18nProvider } from "./i18n";
import { messageAnchor } from "./workspace/historyAnchor";

const navigation = performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined;
const atHomepage = window.location.pathname === "/" && !window.location.search && !window.location.hash;
const explicitAnchor = messageAnchor(window.location.pathname, window.location.search);
if (import.meta.env.VITE_DARA_HARNESS !== "0" && navigation?.type === "reload" && !atHomepage && !explicitAnchor) {
  // Resolve the homepage before the router mounts so the previous route never renders on reload.
  window.history.replaceState(window.history.state, "", "/");
}

createRoot(document.getElementById("root")!).render(
  <BrowserRouter>
    <I18nProvider>
      <App />
    </I18nProvider>
  </BrowserRouter>,
);
