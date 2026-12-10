import { defineConfig, type ProxyOptions } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "path";

// In dev, the backend gates /api with a session token. We pin it via
// DACLAW_WEB_DEV_TOKEN (also read by web_server.py) and attach it to every
// proxied /api request so `npm run dev` hot-reload can talk to the backend.
const DEV_TOKEN = process.env.DACLAW_WEB_DEV_TOKEN || "dev-daclaw-token";

const reportUnavailable: NonNullable<ProxyOptions["configure"]> = (proxy) => {
  proxy.on("error", (_error, _request, response) => {
    if (!("writeHead" in response) || response.headersSent || response.writableEnded) return;
    response.writeHead(503, {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    }).end(JSON.stringify({ message: "暂时无法连接服务。请稍后重试。" }));
  });
};

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  build: {
    outDir: "../daclaw_cli/web_dist",
    emptyOutDir: true,
  },
  server: {
    proxy: {
      "^/api/harness(?:/|\\?|$)": {
        target: process.env.DARA_HARNESS_API_TARGET || "http://127.0.0.1:8090",
        rewrite: (url) => {
          const target = url.slice("/api/harness".length);
          return target.startsWith("/") ? target : "/" + target;
        },
        configure: reportUnavailable,
      },
      "^/api(?:/|\\?|$)": {
        target: "http://127.0.0.1:9119",
        changeOrigin: true,
        configure: (proxy, options) => {
          reportUnavailable(proxy, options);
          proxy.on("proxyReq", (proxyReq) => {
            if (!proxyReq.getHeader("authorization")) {
              proxyReq.setHeader("authorization", `Bearer ${DEV_TOKEN}`);
            }
          });
        },
      },
    },
  },
});
