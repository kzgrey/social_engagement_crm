import http from 'node:http';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';

const DEFAULT_MAX_BODY_BYTES = 25 * 1024 * 1024; // 25 MiB

const KNOWN_SOURCE_NAMES = new Map([
  ['linkedin.com', 'LinkedIn'],
  ['github.com', 'GitHub'],
  ['youtube.com', 'YouTube'],
  ['twitter.com', 'X'],
  ['x.com', 'X'],
  ['reddit.com', 'Reddit'],
  ['cnn.com', 'CNN'],
  ['news.ycombinator.com', 'HackerNews'],
  ['medium.com', 'Medium'],
  ['substack.com', 'Substack'],
]);

/**
 * Sanitize a string for safe use as a single directory or filename segment.
 */
export function sanitizePathSegment(input, fallback = 'Default') {
  if (typeof input !== 'string') return fallback;
  const cleaned = input
    .replace(/[<>:"/\\|?*\x00-\x1f]/g, '-')
    .replace(/\s+/g, ' ')
    .trim()
    .replace(/^[.\s-]+|[.\s-]+$/g, '')
    .slice(0, 64);
  if (!cleaned || cleaned === '.' || cleaned === '..') {
    return fallback;
  }
  return cleaned;
}

/**
 * Derive a clean Source directory name (e.g., "LinkedIn") from an explicit source or URL.
 */
export function deriveSourceName(rawSource, rawUrl) {
  if (typeof rawSource === 'string' && rawSource.trim()) {
    return sanitizePathSegment(rawSource, 'UnknownSource');
  }
  if (typeof rawUrl !== 'string' || !rawUrl.trim()) {
    return 'UnknownSource';
  }
  try {
    const parsed = new URL(rawUrl);
    const host = parsed.hostname.toLowerCase().replace(/^www\./, '');
    for (const [domain, label] of KNOWN_SOURCE_NAMES.entries()) {
      if (host === domain || host.endsWith(`.${domain}`)) {
        return label;
      }
    }
    return sanitizePathSegment(host, 'UnknownSource');
  } catch {
    return sanitizePathSegment(rawUrl, 'UnknownSource');
  }
}

/**
 * Format a Date as YYYY-MM-DD_HHMM in local time.
 */
export function formatBatchDirName(date = new Date()) {
  const pad = (n) => String(n).padStart(2, '0');
  const year = date.getFullYear();
  const month = pad(date.getMonth() + 1);
  const day = pad(date.getDate());
  const hours = pad(date.getHours());
  const minutes = pad(date.getMinutes());
  return `${year}-${month}-${day}_${hours}${minutes}`;
}

/**
 * Write content to the next sequential .html file (0001.html, 0002.html, ...) in batchDir.
 */
async function writeSequentialCapture(batchDir, content) {
  await fs.mkdir(batchDir, { recursive: true });
  const entries = await fs.readdir(batchDir);

  let maxSeq = 0;
  for (const entry of entries) {
    const match = /^(\d+)\.html$/i.exec(entry);
    if (match) {
      const seq = Number.parseInt(match[1], 10);
      if (seq > maxSeq) maxSeq = seq;
    }
  }

  let nextSeq = maxSeq + 1;
  for (let attempt = 0; attempt < 100; attempt += 1) {
    const filename = `${String(nextSeq).padStart(4, '0')}.html`;
    const filePath = path.join(batchDir, filename);
    try {
      await fs.writeFile(filePath, content, { encoding: 'utf8', flag: 'wx' });
      return { filePath, filename, sequenceNumber: nextSeq };
    } catch (err) {
      if (err?.code === 'EEXIST') {
        nextSeq += 1;
        continue;
      }
      throw err;
    }
  }

  throw new Error('Could not allocate sequential capture filename');
}

/**
 * Build standard CORS and Private Network Access headers for local extension calls.
 */
function getCorsHeaders(req) {
  const origin = req.headers.origin || '*';
  return {
    'Access-Control-Allow-Origin': origin,
    'Vary': 'Origin',
    'Access-Control-Allow-Methods': 'GET, POST, PUT, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type, Authorization, X-API-Key, X-Requested-With',
    'Access-Control-Allow-Private-Network': 'true',
  };
}

function sendJson(req, res, statusCode, payload) {
  const body = JSON.stringify(payload, null, 2);
  res.writeHead(statusCode, {
    ...getCorsHeaders(req),
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(body, 'utf8'),
  });
  res.end(body);
}

/**
 * Read the full request body up to maxBytes, rejecting oversized payloads early.
 */
function readRequestBody(req, maxBytes) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let totalBytes = 0;
    let settled = false;

    req.on('data', (chunk) => {
      if (settled) return;
      totalBytes += chunk.length;
      if (totalBytes > maxBytes) {
        settled = true;
        const err = new Error(`Payload exceeds maximum allowed size of ${maxBytes} bytes`);
        err.statusCode = 413;
        reject(err);
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });

    req.on('end', () => {
      if (settled) return;
      settled = true;
      resolve(Buffer.concat(chunks).toString('utf8'));
    });

    req.on('error', (err) => {
      if (settled) return;
      settled = true;
      reject(err);
    });
  });
}

function isAuthorized(req, expectedApiKey) {
  if (!expectedApiKey) return true;
  const headerKey = req.headers['x-api-key'];
  if (typeof headerKey === 'string' && headerKey === expectedApiKey) {
    return true;
  }
  const authHeader = req.headers.authorization;
  if (typeof authHeader === 'string' && authHeader.startsWith('Bearer ')) {
    const token = authHeader.slice('Bearer '.length).trim();
    return token === expectedApiKey;
  }
  return false;
}

/**
 * Parse either JSON capture payloads or raw HTML bodies into a normalized capture object.
 */
function parseCapturePayload(rawBody, contentTypeHeader) {
  const contentType = (contentTypeHeader || '').toLowerCase();

  if (contentType.includes('application/json') || rawBody.trimStart().startsWith('{')) {
    let parsed;
    try {
      parsed = JSON.parse(rawBody);
    } catch {
      const err = new Error('Invalid JSON payload');
      err.statusCode = 400;
      throw err;
    }

    if (!parsed || typeof parsed !== 'object') {
      const err = new Error('JSON body must be an object');
      err.statusCode = 400;
      throw err;
    }

    const html = typeof parsed.html === 'string' ? parsed.html : parsed.dom;
    if (typeof html !== 'string' || !html.trim()) {
      const err = new Error('Missing non-empty "html" string in JSON payload');
      err.statusCode = 400;
      throw err;
    }

    return {
      html,
      doctype: typeof parsed.doctype === 'string' ? parsed.doctype : '',
      url: typeof parsed.url === 'string' ? parsed.url : '',
      title: typeof parsed.title === 'string' ? parsed.title : '',
      capturedAt: typeof parsed.capturedAt === 'string' ? parsed.capturedAt : new Date().toISOString(),
      project: typeof parsed.project === 'string' ? parsed.project.trim() : '',
      source: typeof parsed.source === 'string' ? parsed.source.trim() : '',
      tag: typeof parsed.tag === 'string' ? parsed.tag : '',
      stats: parsed.stats && typeof parsed.stats === 'object' ? parsed.stats : null,
    };
  }

  if (!rawBody.trim()) {
    const err = new Error('Request body is empty');
    err.statusCode = 400;
    throw err;
  }

  return {
    html: rawBody,
    doctype: '',
    url: '',
    title: '',
    capturedAt: new Date().toISOString(),
    project: '',
    source: '',
    tag: '',
    stats: null,
  };
}

/**
 * Build the HTML content to persist to the capture file.
 */
function buildDocumentOutput(capture) {
  const trimmedHtml = capture.html.trimStart();
  const hasDoctype = /^<!doctype\s/i.test(trimmedHtml);
  if (!hasDoctype && capture.doctype) {
    return `${capture.doctype}\n${capture.html}`;
  }
  return capture.html;
}

/**
 * Create the HTTP server for the DOM capture webservice POC.
 */
export function createCaptureServer(options = {}) {
  const repositoryPath =
    options.repositoryPath ||
    options.tmpDir ||
    process.env.PROJECT_REPOSITORY_PATH ||
    process.env.CAPTURE_DIR ||
    path.join(os.tmpdir(), 'kass-dom-captures');
  const maxBodyBytes = options.maxBodyBytes || DEFAULT_MAX_BODY_BYTES;
  const apiKey = options.apiKey ?? process.env.CAPTURE_API_KEY ?? '';
  const logger = options.logger ?? console;
  const now = options.now ?? (() => new Date());

  const server = http.createServer(async (req, res) => {
    const requestUrl = new URL(req.url || '/', `http://${req.headers.host || '127.0.0.1'}`);
    const pathname = requestUrl.pathname;

    if (req.method === 'OPTIONS') {
      res.writeHead(204, getCorsHeaders(req));
      res.end();
      return;
    }

    if (pathname === '/health') {
      if (req.method !== 'GET') {
        sendJson(req, res, 405, { ok: false, error: 'Method not allowed. Use GET.' });
        return;
      }
      sendJson(req, res, 200, {
        ok: true,
        service: 'kass-dom-capture-server',
        repositoryPath,
        tmpDir: repositoryPath,
        authRequired: Boolean(apiKey),
        timestamp: new Date().toISOString(),
      });
      return;
    }

    if (pathname === '/capture') {
      if (req.method !== 'POST' && req.method !== 'PUT') {
        sendJson(req, res, 405, { ok: false, error: 'Method not allowed. Use POST or PUT.' });
        return;
      }

      if (!isAuthorized(req, apiKey)) {
        sendJson(req, res, 401, { ok: false, error: 'Unauthorized: invalid or missing API key.' });
        return;
      }

      try {
        const rawBody = await readRequestBody(req, maxBodyBytes);
        const capture = parseCapturePayload(rawBody, req.headers['content-type']);
        const documentContent = buildDocumentOutput(capture);

        const projectSegment = sanitizePathSegment(capture.project, 'Default');
        const sourceSegment = deriveSourceName(capture.source, capture.url);
        const batchSegment = formatBatchDirName(now());
        const batchDir = path.join(
          repositoryPath,
          projectSegment,
          'RawData',
          sourceSegment,
          batchSegment
        );

        const { filePath, filename, sequenceNumber } = await writeSequentialCapture(
          batchDir,
          documentContent
        );
        const bytesWritten = Buffer.byteLength(documentContent, 'utf8');
        const id = crypto.randomUUID().slice(0, 8);

        logger.log(
          `[capture] Saved ${bytesWritten} bytes [project: ${projectSegment}] [source: ${sourceSegment}] -> ${filePath}`
        );

        sendJson(req, res, 201, {
          ok: true,
          id,
          filePath,
          filename,
          sequenceNumber,
          batchDir: batchSegment,
          bytesWritten,
          capturedAt: capture.capturedAt,
          url: capture.url,
          title: capture.title,
          project: projectSegment,
          source: sourceSegment,
        });
      } catch (err) {
        const statusCode = err.statusCode || 500;
        if (statusCode >= 500) {
          logger.error('[capture] Internal error:', err);
        }
        sendJson(req, res, statusCode, {
          ok: false,
          error: err.message || 'Failed to process capture request',
        });
      }
      return;
    }

    sendJson(req, res, 404, {
      ok: false,
      error: `Route not found: ${req.method} ${pathname}`,
      availableEndpoints: ['GET /health', 'POST /capture'],
    });
  });

  return { server, repositoryPath, tmpDir: repositoryPath };
}
