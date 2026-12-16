import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { createCaptureServer } from '../src/app.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SERVER_ENTRY = path.resolve(__dirname, '../src/index.js');

async function withServer(options, fn) {
  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), 'kass-capture-test-'));
  const silentLogger = { log: () => {}, error: () => {} };
  const { server } = createCaptureServer({
    tmpDir,
    logger: silentLogger,
    ...options,
  });

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const address = server.address();
  const baseUrl = `http://127.0.0.1:${address.port}`;

  try {
    await fn({ baseUrl, tmpDir });
  } finally {
    await new Promise((resolve) => server.close(resolve));
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
}

test('GET /health returns service metadata and tmpDir', async () => {
  await withServer({}, async ({ baseUrl, tmpDir }) => {
    const response = await fetch(`${baseUrl}/health`);
    assert.equal(response.status, 200);
    const data = await response.json();
    assert.equal(data.ok, true);
    assert.equal(data.service, 'kass-dom-capture-server');
    assert.equal(data.tmpDir, tmpDir);
    assert.equal(data.authRequired, false);
  });
});

test('POST /capture writes serialized DOM JSON payload into Project/RawData/Source/YYYY-MM-DD_HHMM with sequential filenames', async () => {
  const fixedDate = new Date(2026, 11, 7, 11, 23, 0);
  await withServer({ now: () => fixedDate }, async ({ baseUrl, tmpDir }) => {
    const html = '<html><head><title>Profile</title></head><body><h1>Jane</h1></body></html>';
    const first = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        url: 'https://www.linkedin.com/in/jane-doe',
        title: 'Jane Doe | LinkedIn',
        doctype: '<!DOCTYPE html>',
        html,
        project: 'Client Audit',
      }),
    });

    assert.equal(first.status, 201);
    const result1 = await first.json();
    assert.equal(result1.ok, true);
    assert.equal(result1.project, 'Client Audit');
    assert.equal(result1.source, 'LinkedIn');
    assert.equal(result1.batchDir, '2026-12-07_1123');
    assert.equal(result1.filename, '0001.html');
    assert.equal(result1.sequenceNumber, 1);
    assert.equal(
      result1.filePath,
      path.join(tmpDir, 'Client Audit', 'RawData', 'LinkedIn', '2026-12-07_1123', '0001.html')
    );

    const written1 = await fs.readFile(result1.filePath, 'utf8');
    assert.equal(written1, `<!DOCTYPE html>\n${html}`);

    const second = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        url: 'https://www.linkedin.com/in/john-doe',
        title: 'John Doe | LinkedIn',
        doctype: '<!DOCTYPE html>',
        html,
        project: 'Client Audit',
      }),
    });

    assert.equal(second.status, 201);
    const result2 = await second.json();
    assert.equal(result2.filename, '0002.html');
    assert.equal(result2.sequenceNumber, 2);
    assert.equal(
      result2.filePath,
      path.join(tmpDir, 'Client Audit', 'RawData', 'LinkedIn', '2026-12-07_1123', '0002.html')
    );
  });
});

test('POST /capture sanitizes project and source segments and defaults missing ones', async () => {
  const fixedDate = new Date(2026, 11, 7, 9, 5, 0);
  await withServer({ now: () => fixedDate }, async ({ baseUrl, tmpDir }) => {
    const response = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        url: 'https://news.example.org/story',
        html: '<html><body>Story</body></html>',
        project: '../Escape Attempt/../../',
      }),
    });

    assert.equal(response.status, 201);
    const result = await response.json();
    assert.equal(result.source, 'news.example.org');
    assert.equal(result.batchDir, '2026-12-07_0905');
    assert.ok(result.filePath.startsWith(tmpDir));
    assert.ok(!result.filePath.includes('..'));
  });
});

test('POST /capture accepts raw text/html payload', async () => {
  await withServer({}, async ({ baseUrl }) => {
    const rawHtml = '<!DOCTYPE html><html><body><p>Raw</p></body></html>';
    const response = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: { 'Content-Type': 'text/html' },
      body: rawHtml,
    });

    assert.equal(response.status, 201);
    const result = await response.json();
    const written = await fs.readFile(result.filePath, 'utf8');
    assert.equal(written, rawHtml);
  });
});

test('POST /capture rejects invalid JSON or missing html field', async () => {
  await withServer({}, async ({ baseUrl }) => {
    const badJson = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{not-valid',
    });
    assert.equal(badJson.status, 400);

    const missingHtml = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: 'https://example.com' }),
    });
    assert.equal(missingHtml.status, 400);
  });
});

test('POST /capture enforces optional API key when configured', async () => {
  await withServer({ apiKey: 'secret-token' }, async ({ baseUrl }) => {
    const unauth = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ html: '<html></html>' }),
    });
    assert.equal(unauth.status, 401);

    const auth = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-API-Key': 'secret-token',
      },
      body: JSON.stringify({ html: '<html><body>ok</body></html>' }),
    });
    assert.equal(auth.status, 201);
  });
});

test('OPTIONS /capture returns CORS and private network headers', async () => {
  await withServer({}, async ({ baseUrl }) => {
    const response = await fetch(`${baseUrl}/capture`, {
      method: 'OPTIONS',
      headers: { Origin: 'chrome-extension://abcdefghijklmnop' },
    });
    assert.equal(response.status, 204);
    assert.equal(
      response.headers.get('access-control-allow-origin'),
      'chrome-extension://abcdefghijklmnop'
    );
    assert.equal(response.headers.get('access-control-allow-private-network'), 'true');
  });
});

test('server CLI exits promptly on SIGINT even with open keep-alive connections', async () => {
  const probe = net.createServer();
  await new Promise((resolve) => probe.listen(0, '127.0.0.1', resolve));
  const { port } = probe.address();
  await new Promise((resolve) => probe.close(resolve));

  const child = spawn(process.execPath, [SERVER_ENTRY], {
    env: { ...process.env, HOST: '127.0.0.1', PORT: String(port) },
    stdio: ['ignore', 'pipe', 'pipe'],
  });

  let stdout = '';
  let stderr = '';
  child.stdout.on('data', (chunk) => {
    stdout += chunk.toString('utf8');
  });
  child.stderr.on('data', (chunk) => {
    stderr += chunk.toString('utf8');
  });

  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Server failed to start')), 3000);
    child.stdout.on('data', () => {
      if (stdout.includes('DOM Capture Webservice listening')) {
        clearTimeout(timer);
        resolve();
      }
    });
    child.on('exit', (code) => {
      clearTimeout(timer);
      reject(new Error(`Server exited early with code ${code}: ${stderr}`));
    });
  });

  // Open an HTTP/1.1 keep-alive connection and leave the socket idle
  const socket = net.connect(port, '127.0.0.1');
  await new Promise((resolve, reject) => {
    socket.on('connect', resolve);
    socket.on('error', reject);
  });
  socket.write(`GET /health HTTP/1.1\r\nHost: 127.0.0.1:${port}\r\nConnection: keep-alive\r\n\r\n`);
  await new Promise((resolve) => socket.once('data', resolve));

  child.kill('SIGINT');
  child.kill('SIGINT');

  const exitResult = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      child.kill('SIGKILL');
      reject(new Error('Server did not exit promptly after SIGINT'));
    }, 3000);
    child.on('exit', (code, signal) => {
      clearTimeout(timer);
      resolve({ code, signal });
    });
  });

  socket.destroy();
  assert.equal(exitResult.code, 0);
  assert.equal(stderr, '');
  assert.equal(stdout.match(/Received SIGINT/g)?.length, 1);
});

test('POST /capture inlines matched and nested iframes and writes sidecar files without breaking numbering', async () => {
  const fixedDate = new Date(2026, 11, 9, 13, 45, 0);
  await withServer({ now: () => fixedDate }, async ({ baseUrl, tmpDir }) => {
    const response = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        url: 'https://www.linkedin.com/messaging/thread/1',
        title: 'Messages | LinkedIn',
        doctype: '<!DOCTYPE html>',
        html: '<html><body><iframe src="/embed/thread?a=1&amp;b=2"></iframe></body></html>',
        project: 'Frame Test',
        frames: [
          {
            frameId: 10,
            parentFrameId: 0,
            url: 'https://www.linkedin.com/embed/thread?a=1&b=2',
            title: 'Thread Frame',
            doctype: '<!DOCTYPE html>',
            html: '<html><body><div>Outer Frame</div><iframe src="https://cdn.example.com/nested"></iframe></body></html>',
          },
          {
            frameId: 11,
            parentFrameId: 10,
            url: 'https://cdn.example.com/nested',
            title: 'Nested Frame',
            doctype: '<!DOCTYPE html>',
            html: '<html><body><span>Nested Content</span></body></html>',
          },
          {
            frameId: 12,
            parentFrameId: 0,
            url: 'https://dynamic.example.com/injected',
            title: 'Dynamic Frame',
            doctype: '<!DOCTYPE html>',
            html: '<html><body><span>Dynamic Unmatched</span></body></html>',
          },
        ],
      }),
    });

    assert.equal(response.status, 201);
    const result = await response.json();
    assert.equal(result.filename, '0001.html');
    assert.equal(result.frameCount, 3);
    assert.deepEqual(result.sidecarFiles, [
      '0001_frame-10.html',
      '0001_frame-11.html',
      '0001_frame-12.html',
      '0001.frames.json',
    ]);

    const mainHtml = await fs.readFile(result.filePath, 'utf8');
    assert.match(mainHtml, /data-kass-captured-frame-id="10"/);
    assert.match(mainHtml, /Outer Frame/);
    assert.match(mainHtml, /Nested Content/);
    assert.match(mainHtml, /<template data-kass-frame-id="12"[\s\S]*Dynamic Unmatched[\s\S]*<\/template>/);

    const batchDir = path.dirname(result.filePath);
    const frame11Html = await fs.readFile(path.join(batchDir, '0001_frame-11.html'), 'utf8');
    assert.match(frame11Html, /Nested Content/);

    const manifest = JSON.parse(await fs.readFile(path.join(batchDir, '0001.frames.json'), 'utf8'));
    assert.equal(manifest.mainFile, '0001.html');
    assert.equal(manifest.frames.length, 3);
    assert.equal(manifest.frames[1].parentFrameId, 10);

    // Ensure sequential numbering still advances cleanly to 0002.html
    const second = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        url: 'https://www.linkedin.com/feed/',
        html: '<html><body>Feed</body></html>',
        project: 'Frame Test',
      }),
    });
    assert.equal(second.status, 201);
    const secondResult = await second.json();
    assert.equal(secondResult.filename, '0002.html');
  });
});

test('POST /capture persists scoped LinkedIn conversation and .capture.json sidecar', async () => {
  const fixedDate = new Date(2026, 11, 9, 18, 20, 0);
  await withServer({ now: () => fixedDate }, async ({ baseUrl }) => {
    const response = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        url: 'https://www.linkedin.com/messaging/thread/thread-99/',
        title: 'Jane Doe',
        doctype: '<!DOCTYPE html>',
        html: '<html data-kass-capture-scope="linkedin-conversation" data-thread-id="thread-99"><body><div class="msg-thread">Hi!</div></body></html>',
        captureScope: 'linkedin-conversation',
        resourceType: 'conversation',
        source: 'LinkedIn',
        project: 'Scoped Conv',
        conversation: {
          externalId: 'thread-99',
          namespace: 'linkedin:thread',
          subject: 'Jane Doe',
          messages: [
            {
              externalId: 'msg-1',
              namespace: 'linkedin:urn',
              type: 'direct_message',
              content: 'Hi!',
            },
          ],
        },
      }),
    });

    assert.equal(response.status, 201);
    const result = await response.json();
    assert.equal(result.filename, '0001.html');
    assert.equal(result.captureScope, 'linkedin-conversation');
    assert.deepEqual(result.sidecarFiles, ['0001.capture.json']);

    const metaPath = path.join(path.dirname(result.filePath), '0001.capture.json');
    const meta = JSON.parse(await fs.readFile(metaPath, 'utf8'));
    assert.equal(meta.captureScope, 'linkedin-conversation');
    assert.equal(meta.conversation.externalId, 'thread-99');
  });
});

test('GET /captures/latest returns latest capture metadata and enforces API key when configured', async () => {
  await withServer({ apiKey: 'secret-token' }, async ({ baseUrl }) => {
    const unauthorized = await fetch(`${baseUrl}/captures/latest`);
    assert.equal(unauthorized.status, 401);

    const initial = await fetch(`${baseUrl}/captures/latest`, {
      headers: { 'X-API-Key': 'secret-token' },
    });
    assert.equal(initial.status, 200);
    const initialBody = await initial.json();
    assert.equal(initialBody.ok, true);
    assert.equal(initialBody.capture, null);

    const postRes = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-API-Key': 'secret-token',
      },
      body: JSON.stringify({
        url: 'https://www.linkedin.com/messaging/thread/thread-latest/',
        title: 'Latest Thread',
        html: '<html><body>Latest</body></html>',
        captureScope: 'linkedin-conversation',
        conversation: {
          externalId: 'thread-latest',
          messages: [{ externalId: 'm1', content: 'Hello' }, { externalId: 'm2', content: 'World' }],
        },
      }),
    });
    assert.equal(postRes.status, 201);

    const latestRes = await fetch(`${baseUrl}/captures/latest`, {
      headers: { 'X-API-Key': 'secret-token' },
    });
    assert.equal(latestRes.status, 200);
    const latestBody = await latestRes.json();
    assert.equal(latestBody.ok, true);
    assert.equal(latestBody.capture.filename, '0001.html');
    assert.equal(latestBody.capture.threadId, 'thread-latest');
    assert.equal(latestBody.capture.messageCount, 2);

    const knownRes = await fetch(`${baseUrl}/captures/known`, {
      headers: { 'X-API-Key': 'secret-token' },
    });
    assert.equal(knownRes.status, 200);
    const knownBody = await knownRes.json();
    assert.equal(knownBody.ok, true);
    assert.equal(knownBody.count, 1);
    assert.deepEqual(knownBody.threadIds, ['thread-latest']);
    assert.deepEqual(knownBody.activityUrns, []);
    assert.deepEqual(knownBody.notificationKeys, []);
    assert.equal(knownBody.entries[0].messageCount, 2);

    // Post + notifications captures expose activityUrns and notificationKeys without polluting threadIds
    const notifRes = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-API-Key': 'secret-token',
      },
      body: JSON.stringify({
        url: 'https://www.linkedin.com/notifications/',
        title: 'Notifications | LinkedIn',
        html: '<html><body>Notifications</body></html>',
        captureScope: 'linkedin-notifications',
        resourceType: 'notifications',
        notifications: [
          {
            externalId: 'notif:mention:urn:li:activity:7538981316499906560:actor:ryan-kelly',
            notificationType: 'mention',
            relatedObjectExternalId: 'urn:li:activity:7538981316499906560',
          },
        ],
      }),
    });
    assert.equal(notifRes.status, 201);
    const notifBody = await notifRes.json();
    assert.equal(notifBody.notificationCount, 1);
    assert.equal(notifBody.captureScope, 'linkedin-notifications');

    const feedPostRes = await fetch(`${baseUrl}/capture`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-API-Key': 'secret-token',
      },
      body: JSON.stringify({
        url: 'https://www.linkedin.com/feed/foryou/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7538981316499906560',
        title: 'Feed | LinkedIn',
        html: '<html><body>Post</body></html>',
        captureScope: 'linkedin-post',
        resourceType: 'post',
        conversation: {
          externalId: 'urn:li:activity:7538981316499906560',
          conversationType: 'feed_post',
          messages: [{ externalId: 'p1', type: 'feed_post', content: 'Post body' }],
        },
      }),
    });
    assert.equal(feedPostRes.status, 201);
    const postBody = await feedPostRes.json();
    assert.equal(postBody.activityUrn, 'urn:li:activity:7538981316499906560');
    assert.equal(postBody.threadId, null);

    const knownAfterRes = await fetch(`${baseUrl}/captures/known`, {
      headers: { 'X-API-Key': 'secret-token' },
    });
    assert.equal(knownAfterRes.status, 200);
    const knownAfter = await knownAfterRes.json();
    assert.deepEqual(knownAfter.threadIds, ['thread-latest']);
    assert.deepEqual(knownAfter.activityUrns, ['urn:li:activity:7538981316499906560']);
    assert.deepEqual(knownAfter.notificationKeys, [
      'notif:mention:urn:li:activity:7538981316499906560:actor:ryan-kelly',
    ]);
  });
});
