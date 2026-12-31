import {defineConfig} from "vite";
import react from "@vitejs/plugin-react";
import {resolve} from "node:path";

// Preserve the browser's Host so FastAPI can compare it with Origin on writes.
const api = {target: "http://127.0.0.1:8000", changeOrigin: false};

export default defineConfig({
  root: resolve(import.meta.dirname, "client"),
  publicDir: resolve(import.meta.dirname, "public"),
  plugins: [react()],
  build: {outDir: resolve(import.meta.dirname, "client-dist"), emptyOutDir: true},
  server: {
    host: "127.0.0.1", port: 5173, strictPort: true, cors: false,
    proxy: {"/api": api, "/docs": api, "/openapi.json": api},
  },
});
