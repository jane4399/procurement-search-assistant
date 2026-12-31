// Start both loopback services. A failed bind or missing dependency must stop the pair.
import { spawn } from "node:child_process";

const servers = [
  spawn("backend/.venv/bin/python", [
    "-m", "uvicorn", "app.main:app", "--app-dir", "backend", "--host", "127.0.0.1",
    "--port", "8000", "--no-proxy-headers", "--reload", "--reload-dir", "backend/app",
  ], { stdio: "inherit" }),
  spawn("vite", ["--config", "vite.client.config.ts"], { stdio: "inherit" }),
];

let stopping = false;
function stop(code) {
  if (stopping) return;
  stopping = true;
  process.exitCode = code;
  for (const server of servers) {
    if (server.exitCode === null && server.signalCode === null && server.pid) server.kill("SIGTERM");
  }
}

for (const server of servers) {
  server.once("error", error => {
    console.error(error.message);
    stop(1);
  });
  server.once("exit", (code, signal) => stop(signal === "SIGINT" ? 0 : (code ?? 1)));
}
process.on("SIGINT", () => stop(0));
process.on("SIGTERM", () => stop(0));
