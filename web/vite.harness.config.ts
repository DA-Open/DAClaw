import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "node:path";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: { alias: { "@": path.resolve(__dirname, "src") } },
  appType: "mpa",
  build: { outDir: "dist/harness", rollupOptions: { input: path.resolve(__dirname, "harness.html") } },
  server: {
    host: "127.0.0.1",
    proxy: {
      "^/api/harness(?:/|$)": {
        target: "http://127.0.0.1:8090",
        rewrite: (url) => url.replace(/^\/api\/harness/, "") || "/",
      },
    },
  },
});
