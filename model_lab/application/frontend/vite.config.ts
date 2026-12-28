import { defineConfig, loadEnv, type ProxyOptions } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const proxyTarget = env.VITE_PROXY_TARGET || "http://127.0.0.1:8080";

  const gateway: ProxyOptions = {
    target: proxyTarget,
    changeOrigin: true,
    configure(proxy) {
      // http-proxy 默认强设 Connection: close，Drogon 在该模式下不会启动异步事件流。
      proxy.on("proxyReq", (request) => {
        if (request.path.endsWith("/chat/stream")) request.setHeader("Connection", "keep-alive");
      });
    },
  };
  return {
    plugins: [react()],
    server: {
      host: "127.0.0.1",
      port: 5173,
      proxy: {
        "/health": { target: proxyTarget, changeOrigin: true },
        "/v1": gateway,
      },
    },
  };
});
