import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { createCaptureServer } from '../../receiver/src/app.js';
import {
  DEFAULT_SETTINGS,
  STORAGE_KEYS,
  addProjectToHistory,
  deriveHealthUrl,
  getProjectState,
  isCapturableUrl,
  normalizeProjectName,
  normalizeSettings,
  setActiveProject,
  validateEndpointUrl,
} from '../shared/config.js';
import { getRelevantMenuOptions } from '../shared/menu-registry.js';
import { serializePageDom } from '../shared/dom-serializer.js';
import { serializeActiveLinkedInConversation } from '../shared/linkedin-conversation-serializer.js';
import {
  classifyLinkedInUrl,
  serializeLinkedInNotificationsPage,
  serializeLinkedInPostPage,
} from '../shared/linkedin-notification-serializer.js';
import { probePageContext } from '../shared/page-probe.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const EXTENSION_DIR = path.resolve(__dirname, '..');

test('manifest.json is valid MV3 and references existing files', async () => {
  const raw = await fs.readFile(path.join(EXTENSION_DIR, 'manifest.json'), 'utf8');
  const manifest = JSON.parse(raw);

  assert.equal(manifest.manifest_version, 3);
  assert.ok(manifest.permissions.includes('tabs'));
  assert.ok(manifest.permissions.includes('scripting'));
  assert.ok(manifest.permissions.includes('storage'));
  assert.ok(manifest.permissions.includes('contextMenus'));
  assert.ok(manifest.permissions.includes('alarms'));
  assert.ok(manifest.permissions.includes('webNavigation'));

  const filesToCheck = [
    manifest.action.default_popup,
    manifest.background.service_worker,
    manifest.options_ui.page,
    ...Object.values(manifest.icons),
    ...Object.values(manifest.action.default_icon),
  ];

  for (const relPath of filesToCheck) {
    const stat = await fs.stat(path.join(EXTENSION_DIR, relPath));
    assert.ok(stat.isFile(), `Expected ${relPath} to exist`);
  }
});

test('config validation and normalization handle endpoint settings safely', () => {
  assert.equal(validateEndpointUrl('http://127.0.0.1:8787/capture').valid, true);
  assert.equal(validateEndpointUrl('ftp://127.0.0.1/capture').valid, false);
  assert.equal(validateEndpointUrl('not-a-url').valid, false);

  const normalized = normalizeSettings({
    endpointUrl: 'http://localhost:9000/ingest',
    httpMethod: 'PUT',
    timeoutMs: '5000',
    apiKey: '  abc123  ',
    tag: ' local-dev ',
  });

  assert.equal(normalized.endpointUrl, 'http://localhost:9000/ingest');
  assert.equal(normalized.httpMethod, 'PUT');
  assert.equal(normalized.timeoutMs, 5000);
  assert.equal(normalized.apiKey, 'abc123');
  assert.equal(normalized.tag, 'local-dev');

  const fallback = normalizeSettings({ endpointUrl: 'invalid', timeoutMs: -1 });
  assert.equal(fallback.endpointUrl, DEFAULT_SETTINGS.endpointUrl);
  assert.equal(fallback.timeoutMs, DEFAULT_SETTINGS.timeoutMs);

  assert.equal(deriveHealthUrl('http://127.0.0.1:8787/capture?x=1'), 'http://127.0.0.1:8787/health');
  assert.equal(isCapturableUrl('https://example.com/page'), true);
  assert.equal(isCapturableUrl('chrome://extensions'), false);

  assert.equal(normalizeProjectName('  Alpha  '), 'Alpha');
  assert.equal(normalizeProjectName('   '), '');
  let history = addProjectToHistory([], 'Alpha');
  history = addProjectToHistory(history, 'Beta');
  history = addProjectToHistory(history, '  Alpha ');
  assert.deepEqual(history, ['Alpha', 'Beta']);
});

test('menu-registry surfaces Capture for capturable pages and hides it otherwise', () => {
  const capturableOptions = getRelevantMenuOptions(
    {
      isCapturable: true,
      hostname: 'example.com',
      elementCount: 42,
      hasArticle: true,
      formCount: 1,
      tableCount: 2,
      hasSelection: true,
    },
    DEFAULT_SETTINGS
  );

  assert.equal(capturableOptions.length, 1);
  assert.equal(capturableOptions[0].id, 'capture');
  assert.equal(capturableOptions[0].label, 'Capture');
  assert.match(capturableOptions[0].description, /42 nodes.*example\.com/);
  assert.deepEqual(capturableOptions[0].badges, ['DOM', 'Article', '1 Form', '2 Tables', 'Selection']);

  const nonCapturableOptions = getRelevantMenuOptions(
    { isCapturable: false, hostname: '' },
    DEFAULT_SETTINGS
  );
  assert.equal(nonCapturableOptions.length, 0);

  const linkedInConvOptions = getRelevantMenuOptions(
    {
      isCapturable: true,
      hostname: 'www.linkedin.com',
      elementCount: 120,
      isLinkedIn: true,
      hasLinkedInConversation: true,
      linkedInConversationTitle: 'Jane Doe',
      linkedInMessageCount: 4,
    },
    DEFAULT_SETTINGS
  );
  assert.equal(linkedInConvOptions.length, 2);
  assert.equal(linkedInConvOptions[1].id, 'capture-linkedin-conversation');
  assert.equal(linkedInConvOptions[1].label, 'Capture LinkedIn Conversation');
  assert.match(linkedInConvOptions[1].description, /Jane Doe.*4 visible messages/);
  assert.deepEqual(linkedInConvOptions[1].badges, ['LinkedIn', 'Conversation', '4 Messages']);

  const linkedInNotifOptions = getRelevantMenuOptions(
    {
      isCapturable: true,
      hostname: 'www.linkedin.com',
      elementCount: 80,
      isLinkedIn: true,
      hasLinkedInNotifications: true,
    },
    DEFAULT_SETTINGS
  );
  assert.equal(linkedInNotifOptions.length, 2);
  assert.equal(linkedInNotifOptions[1].id, 'capture-linkedin-notifications');

  const linkedInPostOptions = getRelevantMenuOptions(
    {
      isCapturable: true,
      hostname: 'www.linkedin.com',
      elementCount: 95,
      isLinkedIn: true,
      hasLinkedInPost: true,
    },
    DEFAULT_SETTINGS
  );
  assert.equal(linkedInPostOptions.length, 2);
  assert.equal(linkedInPostOptions[1].id, 'capture-linkedin-post');

  assert.equal(classifyLinkedInUrl('https://www.linkedin.com/messaging/thread/123/'), 'conversation');
  assert.equal(classifyLinkedInUrl('https://www.linkedin.com/notifications/?filter=mentions'), 'notifications');
  assert.equal(
    classifyLinkedInUrl('https://www.linkedin.com/feed/foryou/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7538981316499906560'),
    'post'
  );
  assert.equal(classifyLinkedInUrl('https://example.com/blog'), 'dom');
});

test('serializePageDom and probePageContext extract expected DOM structure', () => {
  const origWindow = globalThis.window;
  const origDocument = globalThis.document;

  try {
    globalThis.window = {
      location: { href: 'https://example.com/test', hostname: 'example.com', pathname: '/test' },
      innerWidth: 1280,
      innerHeight: 800,
      getSelection: () => 'selected text',
    };
    globalThis.document = {
      title: 'Test Page',
      characterSet: 'UTF-8',
      contentType: 'text/html',
      referrer: '',
      doctype: { name: 'html', publicId: '', systemId: '' },
      documentElement: { outerHTML: '<html><body><main>Hello</main></body></html>' },
      body: { innerText: 'Hello' },
      forms: [{ id: 'f1' }],
      querySelector: (sel) => (sel.includes('article') ? {} : null),
      querySelectorAll: (sel) => {
        if (sel === '*') return new Array(5);
        if (sel === 'table') return new Array(1);
        return [];
      },
    };

    const serialized = serializePageDom();
    assert.equal(serialized.doctype, '<!DOCTYPE html>');
    assert.equal(serialized.html, '<html><body><main>Hello</main></body></html>');
    assert.equal(serialized.url, 'https://example.com/test');
    assert.equal(serialized.stats.elementCount, 5);

    const probed = probePageContext();
    assert.equal(probed.isCapturable, true);
    assert.equal(probed.hasArticle, true);
    assert.equal(probed.formCount, 1);
    assert.equal(probed.tableCount, 1);
    assert.equal(probed.hasSelection, true);
    assert.equal(probed.hasVisibleCaptcha, false);

    // Hidden 0x0 reCAPTCHA Enterprise anchor iframe must be ignored; visible 320x480 challenge triggers
    let fakeIframes = [
      {
        getBoundingClientRect: () => ({ width: 0, height: 0 }),
        getAttribute: (k) => (k === 'src' ? 'https://www.google.com/recaptcha/enterprise/anchor' : ''),
      },
    ];
    globalThis.document.querySelectorAll = (sel) => {
      if (sel === '*') return new Array(5);
      if (sel === 'table') return new Array(1);
      if (sel === 'iframe') return fakeIframes;
      return [];
    };
    assert.equal(probePageContext().hasVisibleCaptcha, false);

    fakeIframes.push({
      getBoundingClientRect: () => ({ width: 320, height: 480 }),
      getAttribute: (k) =>
        k === 'src'
          ? 'https://www.google.com/recaptcha/enterprise/bframe'
          : k === 'title'
            ? 'recaptcha challenge expires in two minutes'
            : '',
    });
    const captchaProbe = probePageContext();
    assert.equal(captchaProbe.hasVisibleCaptcha, true);
    assert.equal(captchaProbe.visibleCaptchaIframes.length, 1);
  } finally {
    globalThis.window = origWindow;
    globalThis.document = origDocument;
  }
});

test('service-worker loads with manifest-gated chrome APIs and handles TEST_ENDPOINT and CAPTURE_TAB', async () => {
  const manifest = JSON.parse(
    await fs.readFile(path.join(EXTENSION_DIR, 'manifest.json'), 'utf8')
  );
  const perms = new Set(manifest.permissions || []);

  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), 'kass-sw-test-'));
  const { server } = createCaptureServer({
    tmpDir,
    logger: { log: () => {}, error: () => {} },
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  const baseUrl = `http://127.0.0.1:${port}`;

  const storageData = {};
  const listeners = {
    onInstalled: [],
    onMessage: [],
    onAlarm: [],
    onCommand: [],
  };

  const origChrome = globalThis.chrome;
  try {
    const mockChrome = {
      runtime: {
        onInstalled: { addListener: (fn) => listeners.onInstalled.push(fn) },
        onMessage: { addListener: (fn) => listeners.onMessage.push(fn) },
        openOptionsPage: async () => {},
      },
      commands: manifest.commands
        ? {
            onCommand: { addListener: (fn) => listeners.onCommand.push(fn) },
          }
        : undefined,
      action: manifest.action
        ? {
            setBadgeText: async () => {},
            setBadgeBackgroundColor: async () => {},
          }
        : undefined,
    };

    if (perms.has('storage')) {
      mockChrome.storage = {
        local: {
          get: async (keys) => {
            if (typeof keys === 'string') return { [keys]: storageData[keys] };
            if (Array.isArray(keys)) {
              return Object.fromEntries(keys.map((k) => [k, storageData[k]]));
            }
            return { ...storageData };
          },
          set: async (obj) => {
            Object.assign(storageData, obj);
          },
        },
      };
    }

    if (perms.has('alarms')) {
      mockChrome.alarms = {
        clear: async () => true,
        create: () => {},
        onAlarm: { addListener: (fn) => listeners.onAlarm.push(fn) },
      };
    }

    if (perms.has('contextMenus')) {
      mockChrome.contextMenus = {
        removeAll: async () => {},
        create: () => {},
        update: async () => {},
        onClicked: { addListener: () => {} },
      };
    }

    if (perms.has('tabs')) {
      mockChrome.tabs = {
        query: async () => [{ id: 1, url: 'https://example.com/', active: true }],
        get: async (tabId) => ({ id: tabId, url: 'https://example.com/', active: true }),
        onActivated: { addListener: () => {} },
        onUpdated: { addListener: () => {} },
      };
    }

    if (perms.has('scripting')) {
      mockChrome.scripting = {
        executeScript: async (injection) => {
          assert.equal(injection?.target?.allFrames, true);
          return [
            {
              frameId: 0,
              result: {
                url: 'https://example.com/',
                title: 'Example Domain',
                capturedAt: '2026-12-01T19:00:00.000Z',
                doctype: '<!DOCTYPE html>',
                html: '<html><head><title>Example Domain</title></head><body><h1>Example</h1><iframe src="https://frames.example.com/widget"></iframe></body></html>',
                characterSet: 'UTF-8',
                contentType: 'text/html',
                referrer: '',
                isTopFrame: true,
                iframes: [{ index: 0, id: '', name: '', title: '', src: 'https://frames.example.com/widget' }],
                viewport: { width: 1280, height: 800 },
                stats: { elementCount: 5, textLength: 7, serializedChars: 145 },
              },
            },
            {
              frameId: 42,
              result: {
                url: 'https://frames.example.com/widget',
                title: 'Widget Frame',
                capturedAt: '2026-12-01T19:00:00.000Z',
                doctype: '<!DOCTYPE html>',
                html: '<html><body><p>Lazy-loaded frame body</p></body></html>',
                characterSet: 'UTF-8',
                contentType: 'text/html',
                referrer: 'https://example.com/',
                isTopFrame: false,
                iframes: [],
                viewport: { width: 400, height: 300 },
                stats: { elementCount: 3, textLength: 22, serializedChars: 53 },
              },
            },
          ];
        },
      };
    }

    if (perms.has('webNavigation')) {
      mockChrome.webNavigation = {
        getAllFrames: async () => [
          { frameId: 0, parentFrameId: -1, url: 'https://example.com/' },
          { frameId: 42, parentFrameId: 0, url: 'https://frames.example.com/widget' },
        ],
      };
    }

    globalThis.chrome = mockChrome;

    await import(`../background/service-worker.js?test=${Date.now()}`);
    assert.equal(listeners.onMessage.length, 1);

    await listeners.onInstalled[0]();
    assert.ok(storageData[STORAGE_KEYS.SETTINGS]);

    storageData[STORAGE_KEYS.SETTINGS] = {
      ...DEFAULT_SETTINGS,
      endpointUrl: `${baseUrl}/capture`,
    };

    const dispatch = (msg) =>
      new Promise((resolve) => {
        const keepOpen = listeners.onMessage[0](msg, {}, resolve);
        assert.equal(keepOpen, true);
      });

    const healthRes = await dispatch({
      type: 'TEST_ENDPOINT',
      settings: { endpointUrl: `${baseUrl}/capture`, timeoutMs: 3000 },
    });
    assert.equal(healthRes.ok, true);
    assert.equal(healthRes.healthUrl, `${baseUrl}/health`);
    assert.equal(healthRes.data.tmpDir, tmpDir);

    const captureRes = await dispatch({
      type: 'CAPTURE_TAB',
      tabId: 1,
      project: 'Alpha Research',
    });
    assert.equal(captureRes.ok, true);
    assert.equal(captureRes.result.project, 'Alpha Research');
    assert.ok(
      captureRes.result.filePath.startsWith(
        path.join(tmpDir, 'Alpha Research', 'RawData', 'example.com')
      )
    );
    assert.equal(captureRes.result.filename, '0001.html');
    assert.equal(captureRes.result.frameCount, 1);
    assert.deepEqual(captureRes.result.sidecarFiles, ['0001_frame-42.html', '0001.frames.json']);
    assert.deepEqual(storageData[STORAGE_KEYS.PROJECT_HISTORY], ['Alpha Research']);
    assert.equal(storageData[STORAGE_KEYS.LAST_PROJECT], 'Alpha Research');

    const savedHtml = await fs.readFile(captureRes.result.filePath, 'utf8');
    assert.match(savedHtml, /^<!DOCTYPE html>\n<html>/);
    assert.match(savedHtml, /srcdoc="[\s\S]*Lazy-loaded frame body[\s\S]*"/);

    const batchDir = path.dirname(captureRes.result.filePath);
    const frameHtml = await fs.readFile(path.join(batchDir, '0001_frame-42.html'), 'utf8');
    assert.match(frameHtml, /Lazy-loaded frame body/);
    const framesManifest = JSON.parse(
      await fs.readFile(path.join(batchDir, '0001.frames.json'), 'utf8')
    );
    assert.equal(framesManifest.frames.length, 1);
    assert.equal(framesManifest.frames[0].frameId, 42);

    // Verify CAPTURE_LINKEDIN_CONVERSATION persists scoped single-thread capture
    const origWindow = globalThis.window;
    const origDocument = globalThis.document;
    try {
      const makeThreadDom = () => {
        const mentionAnchor = {
          href: 'https://www.linkedin.com/company/acme-corp',
          innerText: 'Acme Corp',
          getAttribute: (name) => (name === 'href' ? '/company/acme-corp' : ''),
          closest: () => null,
        };
        const msg1 = {
          innerText: 'Jane Doe\nHi Zack, inviting you to keynote at Acme Corp!',
          getAttribute: (name) =>
            name === 'data-event-urn'
              ? 'urn:li:msg_message:(urn:li:fsd_profile:ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY,2-MTc3OTM5MjMzMDMxNmIzMjExNi0xMDAmNGRlNDEyMjQtMDMzZi00N2RiLWI4MWMtNzkyYThkNmMyYTA1XzEwMA==)'
              : '',
          contains: () => false,
          querySelector: (sel) => {
            if (sel.includes('msg-s-message-list__time-heading')) {
              return { innerText: 'MAY 21' };
            }
            if (sel.includes('msg-s-message-group__name')) return { innerText: 'Jane Doe' };
            if (sel.includes('msg-s-message-group__meta')) {
              return {
                href: 'https://www.linkedin.com/in/ACoAAAB_QRwBRT8IOfW1_jnfee2RX-bjFZoslh0',
                innerText: 'Jane Doe',
                getAttribute: (n) =>
                  n === 'href' ? 'https://www.linkedin.com/in/ACoAAAB_QRwBRT8IOfW1_jnfee2RX-bjFZoslh0' : '',
              };
            }
            if (sel.includes('msg-s-event-listitem__body')) {
              return {
                innerText: 'Hi Zack, inviting you to keynote at Acme Corp!',
                querySelectorAll: () => [mentionAnchor],
              };
            }
            if (sel === 'time.msg-s-message-group__timestamp') {
              return {
                innerText: '12:38 PM',
                getAttribute: () => '',
              };
            }
            return null;
          },
        };
        const titleEl = { innerText: 'Jane Doe' };
        const headerAnchor = {
          href: 'https://www.linkedin.com/in/ACoAAAB_QRwBRT8IOfW1_jnfee2RX-bjFZoslh0',
          innerText: 'Jane Doe',
          getAttribute: (n) =>
            n === 'href' ? 'https://www.linkedin.com/in/ACoAAAB_QRwBRT8IOfW1_jnfee2RX-bjFZoslh0' : '',
          closest: (sel) => (sel.includes('msg-thread__topcard') ? {} : null),
        };
        const activeThreadEl = {
          outerHTML: '<div class="msg-thread"><h2>Jane Doe</h2><div class="msg-s-event-listitem">Hi Zack, inviting you to keynote at Acme Corp!</div></div>',
          innerText: 'Jane Doe\nHi Zack, inviting you to keynote at Acme Corp!',
          closest: () => null,
          getBoundingClientRect: () => ({ width: 600, height: 800 }),
          getAttribute: () => '',
          querySelector: (sel) => {
            if (sel.includes('msg-s-message-list')) return {};
            if (sel.includes('msg-entity-lockup__entity-title')) return titleEl;
            return null;
          },
          querySelectorAll: (sel) => {
            if (sel === 'a[href]') return [headerAnchor];
            if (sel.includes('msg-s-message-list__event')) return [msg1];
            if (sel === '*') return new Array(8);
            return [];
          },
        };
        return { activeThreadEl };
      };

      const { activeThreadEl } = makeThreadDom();
      globalThis.window = {
        location: {
          href: 'https://www.linkedin.com/preload/?_bprMode=vanilla',
          origin: 'https://www.linkedin.com',
          hostname: 'www.linkedin.com',
          pathname: '/preload/',
        },
        innerWidth: 1280,
        innerHeight: 800,
      };
      globalThis.document = {
        title: '(1) Messaging | LinkedIn',
        characterSet: 'UTF-8',
        contentType: 'text/html',
        referrer: '',
        documentElement: {
          children: [],
          querySelectorAll: (sel) => (sel.includes('.msg-thread') ? [activeThreadEl] : []),
        },
        querySelectorAll: (sel) => (sel.includes('.msg-thread') ? [activeThreadEl] : []),
      };

      let currentTabUrl = 'https://www.linkedin.com/messaging/thread/4de41224-033f-47db-b81c-792a8d6c2a05/';
      let simulateVisibleCaptcha = false;
      mockChrome.tabs.query = async () => [{ id: 1, url: currentTabUrl, active: true }];
      mockChrome.tabs.get = async (tabId) => ({ id: tabId, url: currentTabUrl, active: true });

      const prevExec = mockChrome.scripting.executeScript;
      mockChrome.scripting.executeScript = async (injection) => {
        if (injection.func === serializeActiveLinkedInConversation) {
          return [{ frameId: 42, result: serializeActiveLinkedInConversation() }];
        }
        if (injection.func === serializeLinkedInNotificationsPage) {
          return [{ frameId: 0, result: serializeLinkedInNotificationsPage() }];
        }
        if (injection.func === serializeLinkedInPostPage) {
          return [{ frameId: 0, result: serializeLinkedInPostPage() }];
        }
        const base = await prevExec(injection);
        if (simulateVisibleCaptcha && Array.isArray(base) && base[0]?.result) {
          base[0].result.hasVisibleCaptcha = true;
        }
        return base;
      };

      const convRes = await dispatch({
        type: 'CAPTURE_LINKEDIN_CONVERSATION',
        tabId: 1,
        frameId: 42,
        project: 'Alpha Research',
      });
      assert.equal(convRes.ok, true);
      assert.ok(
        convRes.result.filePath.startsWith(
          path.join(tmpDir, 'Alpha Research', 'RawData', 'LinkedIn')
        )
      );
      assert.equal(convRes.result.filename, '0001.html');
      assert.equal(convRes.result.captureScope, 'linkedin-conversation');
      assert.equal(convRes.result.messageCount, 1);
      assert.deepEqual(convRes.result.sidecarFiles, ['0001.capture.json']);

      const convHtml = await fs.readFile(convRes.result.filePath, 'utf8');
      assert.match(convHtml, /data-kass-capture-scope="linkedin-conversation"/);
      assert.doesNotMatch(convHtml, /Other Thread/);

      const convMeta = JSON.parse(
        await fs.readFile(path.join(path.dirname(convRes.result.filePath), '0001.capture.json'), 'utf8')
      );
      assert.equal(convMeta.captureScope, 'linkedin-conversation');
      assert.equal(convMeta.conversation.externalId, '4de41224-033f-47db-b81c-792a8d6c2a05');
      assert.equal(convMeta.conversation.hasNativeId, true);
      assert.equal(
        convMeta.conversation.viewerProfileId,
        'ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY'
      );
      assert.equal(convMeta.conversation.participants[0].namespace, 'linkedin:id');
      assert.equal(convMeta.conversation.participants[0].vanityName, null);
      assert.equal(convMeta.conversation.messages.length, 1);
      assert.equal(convMeta.conversation.messages[0].relativeTimestamp, 'MAY 21 12:38 PM');
      assert.equal(
        convMeta.conversation.messages[0].createdAt,
        '2026-05-21T19:38:50.316Z'
      );
      assert.equal(convMeta.conversation.messages[0].mentions.length, 1);

      // Verify `2-<base64>` URL thread tokens canonicalize directly to the UUID thread ID
      const prevLocation = globalThis.window.location;
      try {
        globalThis.window.location = {
          href: 'https://www.linkedin.com/messaging/thread/2-MDI4MTliODUtZTZjMi00MDJkLTg3NDItOWVlOWVmNWZhNmVkXzIwMA==/',
          origin: 'https://www.linkedin.com',
          hostname: 'www.linkedin.com',
          pathname: '/messaging/thread/2-MDI4MTliODUtZTZjMi00MDJkLTg3NDItOWVlOWVmNWZhNmVkXzIwMA==/',
        };
        const tokenSerialized = serializeActiveLinkedInConversation();
        assert.equal(tokenSerialized.conversation.externalId, '02819b85-e6c2-402d-8742-9ee9ef5fa6ed');
        assert.equal(tokenSerialized.conversation.namespace, 'linkedin:thread');
      } finally {
        globalThis.window.location = prevLocation;
      }

      assert.ok(manifest.commands?.['capture-linkedin-conversation']);
      assert.equal(listeners.onCommand.length, 1);

      const updatedProj = await setActiveProject('  Kevin  ', { addToHistory: true });
      assert.equal(updatedProj.lastProject, 'Kevin');
      assert.ok(updatedProj.history.includes('Kevin'));
      const reloadedProj = await getProjectState();
      assert.equal(reloadedProj.lastProject, 'Kevin');

      await listeners.onCommand[0]('capture-linkedin-conversation');
      const lastCap = storageData[STORAGE_KEYS.LAST_CAPTURE];
      assert.equal(lastCap.ok, true);
      assert.equal(lastCap.project, 'Kevin');
      assert.match(lastCap.filePath, /[/\\]Kevin[/\\]RawData[/\\]/);
      const cmdConvMeta = JSON.parse(
        await fs.readFile(path.join(path.dirname(lastCap.filePath), '0001.capture.json'), 'utf8')
      );
      assert.equal(cmdConvMeta.captureScope, 'linkedin-conversation');
      assert.equal(cmdConvMeta.conversation.externalId, '4de41224-033f-47db-b81c-792a8d6c2a05');

      const clearedProj = await setActiveProject('', { addToHistory: false });
      assert.equal(clearedProj.lastProject, '');

      // Single shortcut dynamically dispatches to notifications, highlighted post (keeping mentions != participants),
      // and non-LinkedIn fallback DOM
      currentTabUrl = 'https://www.linkedin.com/notifications/';
      globalThis.window.location = {
        href: 'https://www.linkedin.com/notifications/',
        origin: 'https://www.linkedin.com',
        hostname: 'www.linkedin.com',
        pathname: '/notifications/',
        search: '',
      };
      const notifActorAnchor = {
        getAttribute: (k) =>
          k === 'href'
            ? '/in/ryan-kelly/'
            : k === 'aria-label'
              ? "View Ryan Kelly's profile"
              : '',
        innerText: 'Ryan Kelly',
      };
      const notifTargetAnchor = {
        getAttribute: (k) =>
          k === 'href'
            ? 'https://www.linkedin.com/feed/foryou/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7538981316499906560&highlightedUpdateType=MENTIONED_YOU_IN_THIS&origin=inapp'
            : '',
        innerText: 'Apparently, if you post every day on LinkedIn...',
        closest: () => notifCardEl,
      };
      const notifCardEl = {
        className: 'nt-card--unread',
        innerText:
          'Unread notification. Ryan Kelly mentioned you in a post. 14 reactions • 29 comments • 1h Apparently, if you post every day on LinkedIn...',
        getBoundingClientRect: () => ({ left: 2400, top: 400, width: 600, height: 140 }),
        getAttribute: (k) => (k === 'data-urn' ? null : ''),
        querySelector: () => ({}),
        querySelectorAll: (sel) => (sel.includes('/in/') ? [notifActorAnchor] : []),
      };
      globalThis.document.title = 'Notifications | LinkedIn';
      globalThis.document.querySelector = (sel) =>
        sel.includes('main')
          ? {
              outerHTML: '<main><div>Ryan Kelly mentioned you in a post.</div></main>',
              querySelectorAll: (innerSel) => (innerSel === 'a[href]' ? [notifTargetAnchor] : []),
            }
          : null;
      globalThis.document.querySelectorAll = (sel) => {
        if (sel === 'code') {
          return [{ textContent: 'urn:li:fsd_profile:ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY' }];
        }
        if (sel === 'a[href*="/in/"]') {
          return [
            {
              getAttribute: (k) => (k === 'href' ? '/in/zackkass/' : ''),
              getBoundingClientRect: () => ({ top: 150, height: 40 }),
            },
          ];
        }
        if (sel === '*') return new Array(12);
        return [];
      };

      await listeners.onCommand[0]('capture-linkedin-conversation');
      const notifCap = storageData[STORAGE_KEYS.LAST_CAPTURE];
      assert.equal(notifCap.ok, true);
      assert.equal(notifCap.captureScope, 'linkedin-notifications');
      assert.equal(notifCap.notificationCount, 1);
      const notifMeta = JSON.parse(
        await fs.readFile(path.join(path.dirname(notifCap.filePath), notifCap.sidecarFiles[0]), 'utf8')
      );
      assert.equal(notifMeta.notifications[0].notificationType, 'mention');
      assert.equal(notifMeta.notifications[0].relatedObjectExternalId, 'urn:li:activity:7538981316499906560');
      assert.equal(notifMeta.notifications[0].isRead, false);
      assert.equal(
        notifMeta.notifications[0].externalId,
        'notif:mention:urn:li:activity:7538981316499906560:actor:ryan-kelly'
      );

      // SDUI notifications card without static highlightedUpdateUrn <a href> still extracts actor & notification
      const sduiNotifCard = {
        className: 'unread',
        innerText: 'mentioned you in a post. 34 reactions • 1 comment Lucas de Medeiros Henrique 4h',
        getBoundingClientRect: () => ({ left: 1400, top: 450, width: 650, height: 140 }),
        getAttribute: () => '',
        querySelector: () => null,
        querySelectorAll: (sel) =>
          sel.includes('img[alt]')
            ? [{ getAttribute: (k) => (k === 'alt' ? 'Photo of Lucas de Medeiros Henrique' : '') }]
            : [],
      };
      globalThis.document.querySelector = (sel) =>
        sel.includes('main')
          ? {
              outerHTML: '<main><div role="listitem">mentioned you in a post</div></main>',
              querySelectorAll: (innerSel) =>
                innerSel === 'a[href]' ? [] : innerSel.includes('role="listitem"') ? [sduiNotifCard] : [],
            }
          : null;
      const sduiNotifRes = serializeLinkedInNotificationsPage();
      assert.equal(sduiNotifRes.notifications.length, 1);
      assert.equal(sduiNotifRes.notifications[0].notificationType, 'mention');
      assert.equal(sduiNotifRes.notifications[0].actor.displayName, 'Lucas de Medeiros Henrique');

      // Highlighted post capture: scoped to target post ONLY and separates @mentions from participants
      currentTabUrl =
        'https://www.linkedin.com/feed/foryou/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7538981316499906560&highlightedUpdateType=MENTIONED_YOU_IN_THIS';
      globalThis.window.location = {
        href: currentTabUrl,
        origin: 'https://www.linkedin.com',
        hostname: 'www.linkedin.com',
        pathname: '/feed/foryou/',
        search: '?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7538981316499906560&highlightedUpdateType=MENTIONED_YOU_IN_THIS',
      };
      const authorLink = {
        getAttribute: (k) => (k === 'href' ? 'https://www.linkedin.com/in/ryan-kelly/' : ''),
        innerText: 'Ryan Kelly',
        closest: () => null,
      };
      const zackMentionLink = {
        getAttribute: (k) => (k === 'href' ? 'https://www.linkedin.com/in/zackkass/' : ''),
        innerText: 'Zack Kass',
        closest: () => null,
      };
      const wsjMentionLink = {
        getAttribute: (k) => (k === 'href' ? 'https://www.linkedin.com/company/wall-street-journal/' : ''),
        innerText: 'The Wall Street Journal',
        closest: () => null,
      };
      const bodyCloneEl = {
        innerText: 'Thanks @Zack Kass and @The Wall Street Journal for the great insight!',
        querySelector: () => bodyCloneEl,
        querySelectorAll: (sel) => {
          if (sel.includes('/in/')) return [zackMentionLink, wsjMentionLink];
          return [];
        },
      };
      const postEl = {
        outerHTML: '<article data-urn="urn:li:activity:7538981316499906560">Post content</article>',
        innerText: 'Ryan Kelly 1h Thanks @Zack Kass and @The Wall Street Journal!',
        getAttribute: (k) => (k === 'data-urn' ? 'urn:li:activity:7538981316499906560' : ''),
        cloneNode: () => ({
          innerText: bodyCloneEl.innerText,
          querySelector: () => bodyCloneEl,
          querySelectorAll: (sel) => (sel.includes('/in/') ? [zackMentionLink, wsjMentionLink] : []),
        }),
        querySelector: () => null,
        querySelectorAll: (sel) => {
          if (sel.includes('/in/')) return [authorLink];
          if (sel === '*') return new Array(15);
          return [];
        },
      };
      globalThis.document.title = 'Feed | LinkedIn';
      globalThis.document.querySelector = (sel) =>
        sel.includes('main')
          ? {
              querySelector: (innerSel) =>
                innerSel.includes('7538981316499906560') ? postEl : null,
              querySelectorAll: () => [],
            }
          : null;

      await listeners.onCommand[0]('capture-linkedin-conversation');
      const postCap = storageData[STORAGE_KEYS.LAST_CAPTURE];
      assert.equal(postCap.ok, true);
      assert.equal(postCap.captureScope, 'linkedin-post');
      const postMeta = JSON.parse(
        await fs.readFile(path.join(path.dirname(postCap.filePath), postCap.sidecarFiles[0]), 'utf8')
      );
      assert.equal(postMeta.conversation.externalId, 'urn:li:activity:7538981316499906560');
      assert.equal(postMeta.conversation.conversationType, 'feed_post');
      assert.deepEqual(
        postMeta.conversation.participants.map((p) => p.externalId),
        ['ryan-kelly']
      );
      assert.deepEqual(
        postMeta.conversation.messages[0].mentions.map((m) => [m.targetExternalId, m.identityType]),
        [
          ['zackkass', 'person'],
          ['wall-street-journal', 'organization'],
        ]
      );

      // Single shortcut falls back to full-page DOM capture on non-LinkedIn pages
      currentTabUrl = 'https://example.com/';
      globalThis.window.location = {
        href: 'https://example.com/',
        origin: 'https://example.com',
        hostname: 'example.com',
        pathname: '/',
        search: '',
      };
      await listeners.onCommand[0]('capture-linkedin-conversation');
      assert.equal(storageData[STORAGE_KEYS.LAST_CAPTURE].ok, true);
      assert.equal(storageData[STORAGE_KEYS.LAST_CAPTURE].captureScope, 'full-page');

      // Safety stop when visible CAPTCHA iframe is detected on /messaging/
      currentTabUrl = 'https://www.linkedin.com/messaging/thread/4de41224-033f-47db-b81c-792a8d6c2a05/';
      simulateVisibleCaptcha = true;
      await listeners.onCommand[0]('capture-linkedin-conversation');
      assert.equal(storageData[STORAGE_KEYS.LAST_CAPTURE].ok, false);
      assert.match(storageData[STORAGE_KEYS.LAST_CAPTURE].error, /CAPTCHA/i);

      // SDUI feed post without data-urn where author header links sit inside <p> tags
      simulateVisibleCaptcha = false;
      currentTabUrl =
        'https://www.linkedin.com/feed/foryou/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7539000000000000001&highlightedUpdateType=MENTIONED_YOU_IN_THIS';
      globalThis.window.location = {
        href: currentTabUrl,
        origin: 'https://www.linkedin.com',
        hostname: 'www.linkedin.com',
        pathname: '/feed/foryou/',
        search:
          '?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7539000000000000001&highlightedUpdateType=MENTIONED_YOU_IN_THIS',
      };
      const sduiAvatarLink = {
        getAttribute: (k) => (k === 'href' ? '/in/lucas-medeiros/' : ''),
        innerText: '',
        closest: (sel) => (sel.includes('feed-commentary') ? null : sel.includes('p') ? {} : null),
        querySelector: () => ({ getAttribute: () => "Lucas de Medeiros Henrique's profile" }),
      };
      const sduiNameLink = {
        getAttribute: (k) => (k === 'href' ? '/in/lucas-medeiros/' : ''),
        innerText: 'Lucas de Medeiros Henrique • 3rd+',
        closest: (sel) => (sel.includes('feed-commentary') ? null : sel.includes('p') ? {} : null),
      };
      const sduiCristina = {
        getAttribute: (k) => (k === 'href' ? '/in/cristina-junqueira/' : ''),
        innerText: 'Cristina Junqueira',
        closest: () => null,
      };
      const sduiZack = {
        getAttribute: (k) => (k === 'href' ? '/in/zackkass/' : ''),
        innerText: 'Zack Kass',
        closest: () => null,
      };
      const sduiBodyEl = {
        innerText: 'A Cristina Junqueira disse algo. O Zack Kass deixou uma pergunta.',
        querySelectorAll: (sel) => (sel.includes('/in/') ? [sduiCristina, sduiZack] : []),
      };
      const sduiCardEl = {
        outerHTML: '<div role="listitem">72% dos brasileiros...</div>',
        innerText: 'Lucas de Medeiros Henrique 4h 72% dos brasileiros...',
        getAttribute: () => '',
        getBoundingClientRect: () => ({ left: 2383, top: 300, width: 820, height: 900, bottom: 1200 }),
        cloneNode: () => ({
          innerText: sduiBodyEl.innerText,
          querySelector: (sel) => (sel.includes('feed-commentary') ? sduiBodyEl : null),
          querySelectorAll: () => [],
        }),
        querySelector: () => null,
        querySelectorAll: (sel) => {
          if (sel === '[data-view-name="feed-full-update"], [role="listitem"], article, .feed-shared-update-v2, .occludable-update') {
            return [];
          }
          if (sel.includes('/in/')) return [sduiAvatarLink, sduiNameLink];
          if (sel === '*') return new Array(20);
          return [];
        },
        closest: () => null,
      };
      globalThis.document.querySelector = (sel) =>
        sel.includes('main')
          ? {
              querySelector: () => null,
              querySelectorAll: (innerSel) => (innerSel.includes('role="listitem"') ? [sduiCardEl] : []),
            }
          : null;

      await listeners.onCommand[0]('capture-linkedin-conversation');
      const sduiPostCap = storageData[STORAGE_KEYS.LAST_CAPTURE];
      assert.equal(sduiPostCap.ok, true);
      const sduiMeta = JSON.parse(
        await fs.readFile(path.join(path.dirname(sduiPostCap.filePath), sduiPostCap.sidecarFiles[0]), 'utf8')
      );
      assert.equal(sduiMeta.conversation.participants.length, 1);
      assert.equal(sduiMeta.conversation.participants[0].externalId, 'lucas-medeiros');
      assert.equal(sduiMeta.conversation.participants[0].displayName, 'Lucas de Medeiros Henrique');
      assert.equal(sduiMeta.conversation.messages[0].authorExternalId, 'lucas-medeiros');
      assert.equal(sduiMeta.conversation.messages[0].authorDisplayName, 'Lucas de Medeiros Henrique');
      assert.deepEqual(
        sduiMeta.conversation.messages[0].mentions.map((m) => m.targetExternalId),
        ['cristina-junqueira', 'zackkass']
      );
    } finally {
      globalThis.window = origWindow;
      globalThis.document = origDocument;
    }
  } finally {
    globalThis.chrome = origChrome;
    await new Promise((resolve) => server.close(resolve));
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
});
