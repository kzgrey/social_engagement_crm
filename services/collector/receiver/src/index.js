import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createCaptureServer } from './app.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const rootEnvPath = path.resolve(__dirname, '../../../../.env');
const legacyEnvPath = path.resolve(__dirname, '../.env');

if (typeof process.loadEnvFile === 'function') {
  if (fs.existsSync(rootEnvPath)) {
    process.loadEnvFile(rootEnvPath);
  }
  if (fs.existsSync(legacyEnvPath)) {
    process.loadEnvFile(legacyEnvPath);
  }
}

const HOST = process.env.HOST || '127.0.0.1';
const PORT = Number.parseInt(process.env.PORT || '8787', 10);

const { server, repositoryPath } = createCaptureServer();

server.listen(PORT, HOST, () => {
  console.log(`DOM Capture Webservice listening on http://${HOST}:${PORT}`);
  console.log(`  Health check : GET  http://${HOST}:${PORT}/health`);
  console.log(`  Capture DOM  : POST http://${HOST}:${PORT}/capture`);
  console.log(`  Repository   : ${repositoryPath}`);
});

let isShuttingDown = false;

function shutdown(signal) {
  if (isShuttingDown) return;
  isShuttingDown = true;

  console.log(`\nReceived ${signal}, shutting down capture server...`);

  const forceTimer = setTimeout(() => {
    server.closeAllConnections();
    process.exit(0);
  }, 1500);
  forceTimer.unref();

  server.close(() => {
    clearTimeout(forceTimer);
    process.exit(0);
  });

  // Close idle browser keep-alive sockets so shutdown does not stall
  server.closeIdleConnections();
}

process.on('SIGINT', () => shutdown('SIGINT'));
process.on('SIGTERM', () => shutdown('SIGTERM'));
