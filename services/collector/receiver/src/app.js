import http from 'node:http';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';

const DEFAULT_MAX_BODY_BYTES = 500 * 1024 * 1024; // 500 MiB
const DEFAULT_REQUEST_TIMEOUT_MS = 10 * 60 * 1000; // 10 minutes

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

    const rawFrames = Array.isArray(parsed.frames) ? parsed.frames : [];
    const frames = rawFrames
      .filter((f) => f && typeof f === 'object' && typeof f.html === 'string')
      .map((f, index) => ({
        frameId: typeof f.frameId === 'number' && Number.isFinite(f.frameId) ? f.frameId : index + 1,
        parentFrameId:
          typeof f.parentFrameId === 'number' && Number.isFinite(f.parentFrameId)
            ? f.parentFrameId
            : 0,
        url: typeof f.url === 'string' ? f.url : '',
        title: typeof f.title === 'string' ? f.title : '',
        doctype: typeof f.doctype === 'string' ? f.doctype : '',
        html: f.html,
        stats: f.stats && typeof f.stats === 'object' ? f.stats : null,
      }));

    const captureScope =
      typeof parsed.captureScope === 'string' && parsed.captureScope.trim()
        ? parsed.captureScope.trim()
        : 'full-page';
    const resourceType =
      typeof parsed.resourceType === 'string' && parsed.resourceType.trim()
        ? parsed.resourceType.trim()
        : '';
    const conversation =
      parsed.conversation && typeof parsed.conversation === 'object' && !Array.isArray(parsed.conversation)
        ? parsed.conversation
        : null;
    const viewer =
      parsed.viewer && typeof parsed.viewer === 'object' && !Array.isArray(parsed.viewer)
        ? parsed.viewer
        : null;
    const notifications = Array.isArray(parsed.notifications) ? parsed.notifications : [];

    return {
      html,
      doctype: typeof parsed.doctype === 'string' ? parsed.doctype : '',
      url: typeof parsed.url === 'string' ? parsed.url : '',
      title: typeof parsed.title === 'string' ? parsed.title : '',
      capturedAt: typeof parsed.capturedAt === 'string' ? parsed.capturedAt : new Date().toISOString(),
      project: typeof parsed.project === 'string' ? parsed.project.trim() : '',
      source: typeof parsed.source === 'string' ? parsed.source.trim() : '',
      tag: typeof parsed.tag === 'string' ? parsed.tag : '',
      captureScope,
      resourceType,
      conversation,
      viewer,
      notifications,
      stats: parsed.stats && typeof parsed.stats === 'object' ? parsed.stats : null,
      frames,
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
    captureScope: 'full-page',
    resourceType: '',
    conversation: null,
    viewer: null,
    notifications: [],
    stats: null,
    frames: [],
  };
}

function escapeHtmlAttr(value) {
  return String(value)
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function decodeHtmlAttr(value) {
  return String(value)
    .replace(/&amp;/gi, '&')
    .replace(/&quot;/gi, '"')
    .replace(/&#39;/gi, "'")
    .replace(/&lt;/gi, '<')
    .replace(/&gt;/gi, '>');
}

function resolveMaybeRelativeUrl(rawSrc, baseUrl) {
  if (!rawSrc) return '';
  const decoded = decodeHtmlAttr(rawSrc).trim();
  if (!decoded) return '';
  if (!baseUrl) return decoded;
  try {
    return new URL(decoded, baseUrl).href;
  } catch {
    return decoded;
  }
}

function ensureDoctype(html, doctype) {
  const trimmedHtml = html.trimStart();
  const hasDoctype = /^<!doctype\s/i.test(trimmedHtml);
  if (!hasDoctype && doctype) {
    return `${doctype}\n${html}`;
  }
  return html;
}

/**
 * Recursively inline captured child frame documents into parent <iframe> tags via srcdoc
 * (plus <template> fallback for dynamically injected or unmatched frames).
 */
function inlineFramesIntoHtml(topHtml, topUrl, frames) {
  if (!Array.isArray(frames) || frames.length === 0) {
    return topHtml;
  }

  const framesByParentId = new Map();
  for (const frame of frames) {
    const parentId = typeof frame.parentFrameId === 'number' ? frame.parentFrameId : 0;
    const list = framesByParentId.get(parentId) || [];
    list.push(frame);
    framesByParentId.set(parentId, list);
  }

  function renderFrameTree(html, baseUrl, currentFrameId, visited) {
    if (visited.has(currentFrameId)) {
      return html;
    }
    const nextVisited = new Set(visited);
    nextVisited.add(currentFrameId);

    const children = framesByParentId.get(currentFrameId) || [];
    if (children.length === 0) {
      return html;
    }

    const renderedChildren = children.map((child) => ({
      child,
      fullHtml: ensureDoctype(
        renderFrameTree(child.html, child.url, child.frameId, nextVisited),
        child.doctype
      ),
    }));

    const consumed = new Set();
    const updatedHtml = html.replace(/<iframe\b([^>]*)>/gi, (fullTag, attrs) => {
      const srcMatch = /\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))/i.exec(attrs);
      const rawSrc = srcMatch ? (srcMatch[1] ?? srcMatch[2] ?? srcMatch[3] ?? '') : '';
      const resolvedSrc = resolveMaybeRelativeUrl(rawSrc, baseUrl);
      const decodedSrc = decodeHtmlAttr(rawSrc).trim();

      let matchedIndex = renderedChildren.findIndex(
        ({ child }, idx) =>
          !consumed.has(idx) &&
          child.url &&
          (child.url === resolvedSrc || child.url === decodedSrc)
      );

      if (matchedIndex === -1 && (!decodedSrc || decodedSrc === 'about:blank')) {
        matchedIndex = renderedChildren.findIndex(
          ({ child }, idx) =>
            !consumed.has(idx) && (!child.url || child.url === 'about:blank')
        );
      }

      if (matchedIndex === -1) {
        return fullTag;
      }

      consumed.add(matchedIndex);
      const { child, fullHtml } = renderedChildren[matchedIndex];
      const cleanedAttrs = attrs
        .replace(/\s+srcdoc\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, '')
        .replace(/\s+data-kass-(?:captured-frame-id|frame-url)\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, '');

      const injectedAttrs =
        ` srcdoc="${escapeHtmlAttr(fullHtml)}"` +
        ` data-kass-captured-frame-id="${child.frameId}"` +
        ` data-kass-frame-url="${escapeHtmlAttr(child.url)}"`;

      return `<iframe${cleanedAttrs}${injectedAttrs}>`;
    });

    const unconsumedTemplates = renderedChildren
      .filter((_, idx) => !consumed.has(idx))
      .map(
        ({ child, fullHtml }) =>
          `<template data-kass-frame-id="${child.frameId}"` +
          ` data-kass-parent-frame-id="${child.parentFrameId}"` +
          ` data-kass-frame-url="${escapeHtmlAttr(child.url)}"` +
          ` data-kass-frame-title="${escapeHtmlAttr(child.title)}">${fullHtml}</template>`
      );

    if (unconsumedTemplates.length === 0) {
      return updatedHtml;
    }

    const block = `\n${unconsumedTemplates.join('\n')}\n`;
    if (/<\/body>/i.test(updatedHtml)) {
      return updatedHtml.replace(/<\/body>/i, `${block}</body>`);
    }
    return `${updatedHtml}${block}`;
  }

  return renderFrameTree(topHtml, topUrl, 0, new Set());
}

/**
 * Build the self-contained HTML content to persist to the main capture file.
 */
function buildDocumentOutput(capture) {
  const inlinedHtml = inlineFramesIntoHtml(capture.html, capture.url, capture.frames);
  return ensureDoctype(inlinedHtml, capture.doctype);
}

/**
 * Persist sidecar HTML files for each captured iframe plus a .frames.json manifest.
 */
async function writeFrameSidecars(batchDir, mainFilename, capture, captureId) {
  if (!Array.isArray(capture.frames) || capture.frames.length === 0) {
    return [];
  }

  const baseName = mainFilename.replace(/\.html$/i, '');
  const sidecarFiles = [];
  const manifestFrames = [];
  const usedNames = new Set();

  for (let i = 0; i < capture.frames.length; i += 1) {
    const frame = capture.frames[i];
    const safeId = sanitizePathSegment(String(frame.frameId), String(i + 1));
    let frameFilename = `${baseName}_frame-${safeId}.html`;
    if (usedNames.has(frameFilename)) {
      frameFilename = `${baseName}_frame-${safeId}_${i + 1}.html`;
    }
    usedNames.add(frameFilename);

    const frameContent = ensureDoctype(frame.html, frame.doctype);
    const framePath = path.join(batchDir, frameFilename);
    await fs.writeFile(framePath, frameContent, 'utf8');
    const frameBytes = Buffer.byteLength(frameContent, 'utf8');

    sidecarFiles.push(frameFilename);
    manifestFrames.push({
      frameId: frame.frameId,
      parentFrameId: frame.parentFrameId,
      url: frame.url,
      title: frame.title,
      filename: frameFilename,
      bytesWritten: frameBytes,
      stats: frame.stats,
    });
  }

  const manifestFilename = `${baseName}.frames.json`;
  const manifestPath = path.join(batchDir, manifestFilename);
  await fs.writeFile(
    manifestPath,
    JSON.stringify(
      {
        id: captureId,
        mainFile: mainFilename,
        url: capture.url,
        title: capture.title,
        capturedAt: capture.capturedAt,
        project: sanitizePathSegment(capture.project, 'Default'),
        source: deriveSourceName(capture.source, capture.url),
        frames: manifestFrames,
      },
      null,
      2
    ),
    'utf8'
  );
  sidecarFiles.push(manifestFilename);

  return sidecarFiles;
}

function extractLinkedInActivityUrn(value) {
  if (typeof value !== 'string' || !value) return null;
  let decoded = value;
  try {
    decoded = decodeURIComponent(value);
  } catch {
    // ignore
  }
  const m = /(urn:li:(?:activity|ugcPost|share|fsd_update|groupPost):(?:\([^)]+\)|\d+))/i.exec(decoded);
  if (m) {
    return /^urn:li:activity:/i.test(m[1]) ? `urn:li:activity:${m[1].split(':')[3]}` : m[1];
  }
  const slugM = /-(activity|ugcPost|share)-(\d+)(?:-[a-z0-9]+)?\/?(?:$|[?#])/i.exec(decoded);
  if (slugM) {
    const kind = slugM[1].toLowerCase() === 'ugcpost' ? 'ugcPost' : slugM[1].toLowerCase();
    return `urn:li:${kind}:${slugM[2]}`;
  }
  return null;
}

/**
 * Persist a .capture.json metadata sidecar when captureScope or structured metadata is provided.
 */
async function writeCaptureMetadataSidecar(batchDir, mainFilename, capture, captureId) {
  const hasNotifications = Array.isArray(capture.notifications) && capture.notifications.length > 0;
  if (capture.captureScope === 'full-page' && !capture.conversation && !hasNotifications) {
    return null;
  }
  const baseName = mainFilename.replace(/\.html$/i, '');
  const metaFilename = `${baseName}.capture.json`;
  const metaPath = path.join(batchDir, metaFilename);
  await fs.writeFile(
    metaPath,
    JSON.stringify(
      {
        id: captureId,
        mainFile: mainFilename,
        captureScope: capture.captureScope,
        resourceType: capture.resourceType || null,
        url: capture.url,
        title: capture.title,
        capturedAt: capture.capturedAt,
        project: sanitizePathSegment(capture.project, 'Default'),
        source: deriveSourceName(capture.source, capture.url),
        viewer: capture.viewer || null,
        conversation: capture.conversation,
        notifications: hasNotifications ? capture.notifications : undefined,
        stats: capture.stats,
      },
      null,
      2
    ),
    'utf8'
  );
  return metaFilename;
}

/**
 * Scan persisted *.capture.json sidecars under repositoryPath for already-captured thread IDs,
 * activity URNs, and notification keys.
 */
async function collectKnownCaptures(repositoryPath, projectFilter = '') {
  const entries = [];
  const threadIds = new Set();
  const activityUrns = new Set();
  const notificationKeys = new Set();

  async function walk(dir, depth) {
    if (depth > 6) return;
    let dirEntries;
    try {
      dirEntries = await fs.readdir(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const d of dirEntries) {
      const fullPath = path.join(dir, d.name);
      if (d.isDirectory()) {
        await walk(fullPath, depth + 1);
      } else if (d.isFile() && d.name.endsWith('.capture.json')) {
        try {
          const parsed = JSON.parse(await fs.readFile(fullPath, 'utf8'));
          const proj = typeof parsed?.project === 'string' ? parsed.project : '';
          if (projectFilter && proj !== projectFilter) continue;
          const scope = parsed?.captureScope || '';
          const convExtId = parsed?.conversation?.externalId ? String(parsed.conversation.externalId) : null;
          const isPostCapture =
            scope === 'linkedin-post' || parsed?.conversation?.conversationType === 'feed_post';
          const threadId = !isPostCapture ? convExtId : null;
          if (threadId) threadIds.add(threadId);
          const convMessages = Array.isArray(parsed?.conversation?.messages)
            ? parsed.conversation.messages
            : [];
          const postHasContent =
            !isPostCapture || convMessages.some((m) => Boolean(String(m?.content || '').trim()));
          const activityUrn = postHasContent
            ? (isPostCapture && convExtId ? extractLinkedInActivityUrn(convExtId) || convExtId : null) ||
              extractLinkedInActivityUrn(parsed?.conversation?.activityUrn) ||
              (isPostCapture ? extractLinkedInActivityUrn(parsed?.url) : null)
            : null;
          if (activityUrn) activityUrns.add(activityUrn);

          const notifList = Array.isArray(parsed?.notifications) ? parsed.notifications : [];
          for (const item of notifList) {
            if (item?.externalId) notificationKeys.add(String(item.externalId));
          }

          entries.push({
            threadId,
            activityUrn,
            captureScope: scope || null,
            project: proj || null,
            title: parsed?.title || null,
            messageCount: Array.isArray(parsed?.conversation?.messages)
              ? parsed.conversation.messages.length
              : 0,
            notificationCount: notifList.length,
            capturedAt: parsed?.capturedAt || null,
          });
        } catch {
          // ignore malformed sidecar
        }
      }
    }
  }

  await walk(repositoryPath, 0);
  return {
    count: threadIds.size,
    threadIds: Array.from(threadIds),
    activityUrns: Array.from(activityUrns),
    notificationKeys: Array.from(notificationKeys),
    entries,
  };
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
  const envMaxBodyBytes = Number.parseInt(process.env.MAX_CAPTURE_BODY_BYTES || '', 10);
  const maxBodyBytes =
    options.maxBodyBytes ||
    (Number.isFinite(envMaxBodyBytes) && envMaxBodyBytes > 0
      ? envMaxBodyBytes
      : DEFAULT_MAX_BODY_BYTES);
  const apiKey = options.apiKey ?? process.env.CAPTURE_API_KEY ?? '';
  const logger = options.logger ?? console;
  const now = options.now ?? (() => new Date());
  let latestCapture = null;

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

    if (pathname === '/captures/latest') {
      if (req.method !== 'GET') {
        sendJson(req, res, 405, { ok: false, error: 'Method not allowed. Use GET.' });
        return;
      }
      if (!isAuthorized(req, apiKey)) {
        sendJson(req, res, 401, { ok: false, error: 'Unauthorized: invalid or missing API key.' });
        return;
      }
      sendJson(req, res, 200, {
        ok: true,
        capture: latestCapture,
      });
      return;
    }

    if (pathname === '/captures/known') {
      if (req.method !== 'GET') {
        sendJson(req, res, 405, { ok: false, error: 'Method not allowed. Use GET.' });
        return;
      }
      if (!isAuthorized(req, apiKey)) {
        sendJson(req, res, 401, { ok: false, error: 'Unauthorized: invalid or missing API key.' });
        return;
      }
      const projectFilter = requestUrl.searchParams.get('project') || '';
      const known = await collectKnownCaptures(repositoryPath, projectFilter);
      sendJson(req, res, 200, {
        ok: true,
        ...known,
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
        const sidecarFiles = await writeFrameSidecars(batchDir, filename, capture, id);
        const captureMetaFile = await writeCaptureMetadataSidecar(batchDir, filename, capture, id);
        if (captureMetaFile) {
          sidecarFiles.push(captureMetaFile);
        }

        logger.log(
          `[capture] Saved ${bytesWritten} bytes [project: ${projectSegment}] [source: ${sourceSegment}]${capture.captureScope !== 'full-page' ? ` [scope: ${capture.captureScope}]` : ''}${capture.frames.length > 0 ? ` (${capture.frames.length} frames)` : ''} -> ${filePath}`
        );

        const isPostScope =
          capture.captureScope === 'linkedin-post' ||
          capture.conversation?.conversationType === 'feed_post';
        const activityUrn =
          (isPostScope ? capture.conversation?.activityUrn || capture.conversation?.externalId : null) ||
          extractLinkedInActivityUrn(capture.url) ||
          null;
        const responsePayload = {
          ok: true,
          id,
          filePath,
          filename,
          sequenceNumber,
          batchDir: batchSegment,
          bytesWritten,
          captureScope: capture.captureScope,
          resourceType: capture.resourceType || null,
          frameCount: capture.frames.length,
          sidecarFiles,
          capturedAt: capture.capturedAt,
          url: capture.url,
          title: capture.title,
          project: projectSegment,
          source: sourceSegment,
          threadId: !isPostScope ? capture.conversation?.externalId || null : null,
          activityUrn,
          messageCount: Array.isArray(capture.conversation?.messages)
            ? capture.conversation.messages.length
            : 0,
          notificationCount: Array.isArray(capture.notifications)
            ? capture.notifications.length
            : 0,
        };
        latestCapture = responsePayload;

        sendJson(req, res, 201, responsePayload);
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
      availableEndpoints: ['GET /health', 'GET /captures/latest', 'GET /captures/known', 'POST /capture'],
    });
  });

  server.requestTimeout = options.requestTimeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS;

  return { server, repositoryPath, tmpDir: repositoryPath };
}
