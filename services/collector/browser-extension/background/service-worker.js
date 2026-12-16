import {
  DEFAULT_SETTINGS,
  STORAGE_KEYS,
  deriveHealthUrl,
  getProjectState,
  getSettings,
  isCapturableUrl,
  normalizeProjectName,
  normalizeSettings,
  recordSubmittedProject,
} from '../shared/config.js';
import { serializePageDom } from '../shared/dom-serializer.js';
import { serializeActiveLinkedInConversation } from '../shared/linkedin-conversation-serializer.js';
import {
  classifyLinkedInUrl,
  serializeLinkedInNotificationsPage,
  serializeLinkedInPostPage,
} from '../shared/linkedin-notification-serializer.js';
import { probePageContext } from '../shared/page-probe.js';

function isLinkedInMessagingTabUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl) return false;
  try {
    const parsed = new URL(rawUrl);
    const host = (parsed.hostname || '').toLowerCase();
    const isLinkedIn = host === 'linkedin.com' || host.endsWith('.linkedin.com');
    const path = parsed.pathname || '/';
    return isLinkedIn && (path === '/messaging' || path.startsWith('/messaging/'));
  } catch {
    return false;
  }
}

const CONTEXT_MENU_IDS = {
  CAPTURE: 'kass-capture-dom',
  CAPTURE_LINKEDIN_CONVERSATION: 'kass-capture-linkedin-conversation',
  SEPARATOR: 'kass-separator',
  SETTINGS: 'kass-open-settings',
};

const BADGE_CLEAR_ALARM = 'kass-clear-badge';

async function ensureDefaultSettings() {
  const existing = await chrome.storage.local.get(STORAGE_KEYS.SETTINGS);
  if (!existing[STORAGE_KEYS.SETTINGS]) {
    await chrome.storage.local.set({
      [STORAGE_KEYS.SETTINGS]: { ...DEFAULT_SETTINGS },
    });
  }
}

async function rebuildContextMenus() {
  await chrome.contextMenus.removeAll();
  chrome.contextMenus.create({
    id: CONTEXT_MENU_IDS.CAPTURE,
    title: 'Capture',
    contexts: ['page', 'selection'],
  });
  chrome.contextMenus.create({
    id: CONTEXT_MENU_IDS.CAPTURE_LINKEDIN_CONVERSATION,
    title: 'Capture LinkedIn Conversation',
    contexts: ['page', 'selection'],
    documentUrlPatterns: ['https://*.linkedin.com/*', 'http://*.linkedin.com/*'],
  });
  chrome.contextMenus.create({
    id: CONTEXT_MENU_IDS.SEPARATOR,
    type: 'separator',
    contexts: ['page', 'selection'],
  });
  chrome.contextMenus.create({
    id: CONTEXT_MENU_IDS.SETTINGS,
    title: 'Endpoint Settings…',
    contexts: ['page', 'selection', 'action'],
  });
}

async function updateContextMenuForTab(tab) {
  if (!tab) return;
  const capturable = isCapturableUrl(tab.url);
  let title = 'Capture';
  let isLinkedIn = false;
  if (capturable) {
    try {
      const host = new URL(tab.url).hostname.toLowerCase();
      title = host ? `Capture (${host})` : 'Capture';
      isLinkedIn = host === 'linkedin.com' || host.endsWith('.linkedin.com');
    } catch {
      title = 'Capture';
    }
  } else {
    title = 'Capture (unavailable on this page)';
  }

  try {
    await chrome.contextMenus.update(CONTEXT_MENU_IDS.CAPTURE, {
      title,
      enabled: capturable,
    });
    await chrome.contextMenus.update(CONTEXT_MENU_IDS.CAPTURE_LINKEDIN_CONVERSATION, {
      visible: isLinkedIn,
      enabled: capturable && isLinkedIn,
    });
  } catch {
    // Menu may not exist yet before onInstalled finishes
  }
}

async function flashBadge(text, color) {
  try {
    await chrome.action.setBadgeText({ text });
    await chrome.action.setBadgeBackgroundColor({ color });
    if (chrome.alarms) {
      await chrome.alarms.clear(BADGE_CLEAR_ALARM);
      chrome.alarms.create(BADGE_CLEAR_ALARM, { delayInMinutes: 0.5 });
    }
  } catch {
    // Non-critical UI feedback should never fail capture
  }
}

function showPageToast(message, isError) {
  const HOST_ID = 'kass-capture-toast-host';
  const existing = document.getElementById(HOST_ID);
  if (existing) existing.remove();

  const host = document.createElement('div');
  host.id = HOST_ID;
  const shadow = host.attachShadow({ mode: 'closed' });

  const style = document.createElement('style');
  style.textContent = `
    .toast {
      position: fixed;
      right: 16px;
      bottom: 16px;
      z-index: 2147483647;
      max-width: 380px;
      padding: 12px 14px;
      border-radius: 10px;
      font: 500 13px/1.4 system-ui, -apple-system, sans-serif;
      color: #ffffff;
      background: ${isError ? '#b91c1c' : '#111827'};
      border: 1px solid ${isError ? '#f87171' : '#374151'};
      box-shadow: 0 10px 25px rgba(0, 0, 0, 0.25);
      word-break: break-word;
    }
  `;

  const box = document.createElement('div');
  box.className = 'toast';
  box.setAttribute('role', 'status');
  box.textContent = message;

  shadow.append(style, box);
  document.documentElement.appendChild(host);

  window.setTimeout(() => {
    host.remove();
  }, 4500);
}

async function showToastInTab(tabId, message, isError) {
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      func: showPageToast,
      args: [message, isError],
    });
  } catch {
    // Ignore if page cannot be scripted
  }
}

async function executeDomCapture(tabId, options = {}) {
  const tab = await chrome.tabs.get(tabId);
  if (!tab || !isCapturableUrl(tab.url)) {
    throw new Error('This page cannot be captured. Open an http:// or https:// page.');
  }

  let results;
  try {
    results = await chrome.scripting.executeScript({
      target: { tabId, allFrames: true },
      func: serializePageDom,
    });
  } catch {
    results = await chrome.scripting.executeScript({
      target: { tabId },
      func: serializePageDom,
    });
  }

  const validResults = Array.isArray(results)
    ? results.filter((entry) => entry?.result && typeof entry.result.html === 'string')
    : [];

  const mainEntry =
    validResults.find((entry) => entry.frameId === 0) ||
    validResults.find((entry) => entry.result.isTopFrame !== false) ||
    validResults[0];

  const serialized = mainEntry?.result;
  if (!serialized || typeof serialized.html !== 'string') {
    throw new Error('Failed to serialize DOM from the active tab.');
  }

  let frameMetaById = new Map();
  if (chrome.webNavigation?.getAllFrames) {
    try {
      const navFrames = await chrome.webNavigation.getAllFrames({ tabId });
      frameMetaById = new Map(
        (navFrames || []).map((frame) => [frame.frameId, frame])
      );
    } catch {
      // webNavigation metadata is optional; continue with executeScript results
    }
  }

  const frames = validResults
    .filter((entry) => entry !== mainEntry)
    .map((entry, idx) => {
      const frameId = typeof entry.frameId === 'number' ? entry.frameId : idx + 1;
      const navMeta = frameMetaById.get(frameId);
      const frameData = entry.result;
      return {
        frameId,
        parentFrameId:
          typeof navMeta?.parentFrameId === 'number' ? navMeta.parentFrameId : 0,
        url: frameData.url || navMeta?.url || '',
        title: frameData.title || '',
        doctype: frameData.doctype || '',
        html: frameData.html,
        characterSet: frameData.characterSet || 'UTF-8',
        contentType: frameData.contentType || 'text/html',
        referrer: frameData.referrer || '',
        iframes: Array.isArray(frameData.iframes) ? frameData.iframes : [],
        stats: frameData.stats || null,
      };
    });

  const project =
    options.project !== undefined
      ? normalizeProjectName(options.project)
      : (await getProjectState()).lastProject;

  const settings = await getSettings();
  const payload = {
    ...serialized,
    frames: frames.length > 0 ? frames : undefined,
    project: project || undefined,
    tag: settings.tag || undefined,
  };

  return submitCapturePayload(payload, project, settings, {
    url: serialized.url,
    title: serialized.title,
    capturedAt: serialized.capturedAt,
    serializedChars: serialized.stats?.serializedChars,
    elementCount: serialized.stats?.elementCount,
    frameCount: frames.length,
    messageCount: 0,
  });
}

async function assertCapturableAndNoCaptcha(tabId, options = {}) {
  const tab = await chrome.tabs.get(tabId);
  if (!tab || !isCapturableUrl(tab.url)) {
    throw new Error('This page cannot be captured. Open an http:// or https:// page.');
  }

  if (options.requireMessagingPath && !isLinkedInMessagingTabUrl(tab.url)) {
    throw new Error(
      `Safety stop: active tab navigated away from LinkedIn /messaging/ (${tab.url || 'unknown URL'}).`
    );
  }

  let probeResults = [];
  if (!options.skipCaptchaCheck) {
    try {
      probeResults = await chrome.scripting.executeScript({
        target: { tabId, allFrames: true },
        func: probePageContext,
      });
      if (
        Array.isArray(probeResults) &&
        probeResults.some((entry) => entry?.result?.hasVisibleCaptcha)
      ) {
        throw new Error('Safety stop: a visible CAPTCHA iframe was detected on the page.');
      }
    } catch (err) {
      if (err?.message?.startsWith('Safety stop:')) {
        throw err;
      }
    }
  }
  return { tab, probeResults };
}

async function resolveProjectAndSettings(options = {}) {
  const project =
    options.project !== undefined
      ? normalizeProjectName(options.project)
      : (await getProjectState()).lastProject;
  const settings = await getSettings();
  return { project, settings };
}

async function executeLinkedInConversationCapture(tabId, options = {}) {
  await assertCapturableAndNoCaptcha(tabId, options);

  const target =
    typeof options.frameId === 'number'
      ? { tabId, frameIds: [options.frameId] }
      : { tabId, allFrames: true };

  let results;
  try {
    results = await chrome.scripting.executeScript({
      target,
      func: serializeActiveLinkedInConversation,
    });
  } catch {
    results = await chrome.scripting.executeScript({
      target: { tabId, allFrames: true },
      func: serializeActiveLinkedInConversation,
    });
  }

  const valid = Array.isArray(results)
    ? results
        .map((entry) => entry?.result)
        .filter((res) => res && res.found && typeof res.html === 'string')
    : [];

  const captured =
    valid.find((res) => (res.conversation?.messages?.length || 0) > 0) || valid[0];

  if (!captured) {
    throw new Error('No active LinkedIn conversation was found in the current view.');
  }

  const { project, settings } = await resolveProjectAndSettings(options);
  const payload = {
    url: captured.url,
    title: captured.title,
    capturedAt: captured.capturedAt,
    doctype: captured.doctype,
    html: captured.html,
    characterSet: captured.characterSet,
    contentType: captured.contentType,
    referrer: captured.referrer,
    captureScope: 'linkedin-conversation',
    resourceType: 'conversation',
    source: 'LinkedIn',
    conversation: captured.conversation,
    stats: captured.stats,
    project: project || undefined,
    tag: settings.tag || undefined,
  };

  return submitCapturePayload(payload, project, settings, {
    url: captured.url,
    title: captured.title,
    capturedAt: captured.capturedAt,
    serializedChars: captured.stats?.serializedChars,
    elementCount: captured.stats?.elementCount,
    frameCount: 0,
    messageCount: captured.conversation?.messages?.length || 0,
  });
}

async function executeLinkedInNotificationsCapture(tabId, options = {}) {
  await assertCapturableAndNoCaptcha(tabId, options);
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    func: serializeLinkedInNotificationsPage,
  });
  const captured = Array.isArray(results) ? results[0]?.result : null;
  if (!captured || !captured.found || typeof captured.html !== 'string') {
    throw new Error('Could not extract LinkedIn notifications from the current page.');
  }

  const { project, settings } = await resolveProjectAndSettings(options);
  const payload = {
    url: captured.url,
    title: captured.title,
    capturedAt: captured.capturedAt,
    doctype: captured.doctype,
    html: captured.html,
    characterSet: captured.characterSet,
    contentType: captured.contentType,
    referrer: captured.referrer,
    captureScope: 'linkedin-notifications',
    resourceType: 'notifications',
    source: 'LinkedIn',
    viewer: captured.viewer,
    notifications: captured.notifications || [],
    stats: captured.stats,
    project: project || undefined,
    tag: settings.tag || undefined,
  };

  return submitCapturePayload(payload, project, settings, {
    url: captured.url,
    title: captured.title,
    capturedAt: captured.capturedAt,
    serializedChars: captured.stats?.serializedChars,
    elementCount: captured.stats?.elementCount,
    frameCount: 0,
    messageCount: 0,
    notificationCount: captured.notifications?.length || 0,
  });
}

async function executeLinkedInPostCapture(tabId, options = {}) {
  await assertCapturableAndNoCaptcha(tabId, options);
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    func: serializeLinkedInPostPage,
  });
  const captured = Array.isArray(results) ? results[0]?.result : null;
  if (!captured || !captured.found || typeof captured.html !== 'string') {
    throw new Error(captured?.reason || 'No LinkedIn post was found in the current view.');
  }

  const { project, settings } = await resolveProjectAndSettings(options);
  const payload = {
    url: captured.url,
    title: captured.title,
    capturedAt: captured.capturedAt,
    doctype: captured.doctype,
    html: captured.html,
    characterSet: captured.characterSet,
    contentType: captured.contentType,
    referrer: captured.referrer,
    captureScope: 'linkedin-post',
    resourceType: 'post',
    source: 'LinkedIn',
    conversation: captured.conversation,
    stats: captured.stats,
    project: project || undefined,
    tag: settings.tag || undefined,
  };

  return submitCapturePayload(payload, project, settings, {
    url: captured.url,
    title: captured.title,
    capturedAt: captured.capturedAt,
    serializedChars: captured.stats?.serializedChars,
    elementCount: captured.stats?.elementCount,
    frameCount: 0,
    messageCount: captured.conversation?.messages?.length || 0,
  });
}

async function executeSmartCapture(tabId, options = {}) {
  const { tab, probeResults } = await assertCapturableAndNoCaptcha(tabId, options);
  const probes = Array.isArray(probeResults)
    ? probeResults.map((entry) => entry?.result).filter(Boolean)
    : [];

  let kind = classifyLinkedInUrl(tab.url);
  if (kind === 'linkedin-dom' || kind === 'dom') {
    if (probes.some((p) => p.hasLinkedInNotifications)) {
      kind = 'notifications';
    } else if (probes.some((p) => p.hasLinkedInPost)) {
      kind = 'post';
    } else if (probes.some((p) => p.isLinkedIn && p.hasLinkedInConversation)) {
      kind = 'conversation';
    }
  }

  const forwardedOptions = { ...options, skipCaptchaCheck: true };
  if (kind === 'conversation') {
    return executeLinkedInConversationCapture(tabId, forwardedOptions);
  }
  if (kind === 'notifications') {
    return executeLinkedInNotificationsCapture(tabId, forwardedOptions);
  }
  if (kind === 'post') {
    return executeLinkedInPostCapture(tabId, forwardedOptions);
  }
  return executeDomCapture(tabId, forwardedOptions);
}

async function submitCapturePayload(payload, project, settings, meta) {
  const headers = {
    'Content-Type': 'application/json',
  };
  if (settings.apiKey) {
    headers[settings.apiKeyHeader || 'X-API-Key'] = settings.apiKey;
  }

  const controller = new AbortController();
  const timeoutHandle = setTimeout(() => controller.abort(), settings.timeoutMs);

  let response;
  try {
    response = await fetch(settings.endpointUrl, {
      method: settings.httpMethod,
      headers,
      body: JSON.stringify(payload),
      signal: controller.signal,
    });
  } catch (err) {
    if (err?.name === 'AbortError') {
      throw new Error(`Endpoint request timed out after ${settings.timeoutMs} ms.`);
    }
    throw new Error(
      `Could not reach ${settings.endpointUrl}. Ensure the capture server is running.`
    );
  } finally {
    clearTimeout(timeoutHandle);
  }

  let bodyJson = null;
  try {
    bodyJson = await response.json();
  } catch {
    // Non-JSON response fallback
  }

  if (!response.ok) {
    const serverMessage = bodyJson?.error || `${response.status} ${response.statusText}`;
    throw new Error(`Endpoint returned ${serverMessage}`);
  }

  if (project) {
    await recordSubmittedProject(project);
  }

  const record = {
    ok: true,
    url: meta.url,
    title: meta.title,
    project,
    capturedAt: meta.capturedAt,
    filePath: bodyJson?.filePath || '',
    filename: bodyJson?.filename || '',
    bytesWritten: bodyJson?.bytesWritten ?? meta.serializedChars,
    elementCount: meta.elementCount,
    frameCount: bodyJson?.frameCount ?? meta.frameCount,
    messageCount: meta.messageCount || 0,
    notificationCount: bodyJson?.notificationCount ?? meta.notificationCount ?? 0,
    captureScope: bodyJson?.captureScope || payload.captureScope || 'full-page',
    sidecarFiles: Array.isArray(bodyJson?.sidecarFiles) ? bodyJson.sidecarFiles : [],
    endpointUrl: settings.endpointUrl,
  };

  await chrome.storage.local.set({ [STORAGE_KEYS.LAST_CAPTURE]: record });
  await flashBadge('OK', '#16a34a');
  return record;
}

async function testEndpointConnection(rawSettings) {
  const settings = normalizeSettings(rawSettings);
  const healthUrl = deriveHealthUrl(settings.endpointUrl);

  const headers = {};
  if (settings.apiKey) {
    headers[settings.apiKeyHeader || 'X-API-Key'] = settings.apiKey;
  }

  const controller = new AbortController();
  const timeoutHandle = setTimeout(() => controller.abort(), settings.timeoutMs);

  try {
    const response = await fetch(healthUrl, {
      method: 'GET',
      headers,
      signal: controller.signal,
    });

    let data = null;
    try {
      data = await response.json();
    } catch {
      // Optional JSON
    }

    if (!response.ok) {
      return {
        ok: false,
        healthUrl,
        error: data?.error || `HTTP ${response.status} ${response.statusText}`,
      };
    }

    return {
      ok: true,
      healthUrl,
      data,
    };
  } catch (err) {
    return {
      ok: false,
      healthUrl,
      error:
        err?.name === 'AbortError'
          ? `Timed out after ${settings.timeoutMs} ms`
          : `Unreachable (${err?.message || 'network error'})`,
    };
  } finally {
    clearTimeout(timeoutHandle);
  }
}

// Synchronous top-level listener registration

chrome.runtime.onInstalled.addListener(async () => {
  await ensureDefaultSettings();
  await rebuildContextMenus();
  const [activeTab] = await chrome.tabs.query({ active: true, currentWindow: true });
  await updateContextMenuForTab(activeTab);
});

chrome.tabs.onActivated.addListener(async (activeInfo) => {
  try {
    const tab = await chrome.tabs.get(activeInfo.tabId);
    await updateContextMenuForTab(tab);
  } catch {
    // Tab may have closed
  }
});

chrome.tabs.onUpdated.addListener(async (tabId, changeInfo, tab) => {
  if (changeInfo.status === 'complete' && tab.active) {
    await updateContextMenuForTab(tab);
  }
});

if (chrome.alarms) {
  chrome.alarms.onAlarm.addListener(async (alarm) => {
    if (alarm.name === BADGE_CLEAR_ALARM) {
      await chrome.action.setBadgeText({ text: '' });
    }
  });
}

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId === CONTEXT_MENU_IDS.SETTINGS) {
    await chrome.runtime.openOptionsPage();
    return;
  }

  if (
    (info.menuItemId === CONTEXT_MENU_IDS.CAPTURE ||
      info.menuItemId === CONTEXT_MENU_IDS.CAPTURE_LINKEDIN_CONVERSATION) &&
    tab?.id
  ) {
    try {
      const isConversation =
        info.menuItemId === CONTEXT_MENU_IDS.CAPTURE_LINKEDIN_CONVERSATION;
      const record = isConversation
        ? await executeLinkedInConversationCapture(tab.id)
        : await executeDomCapture(tab.id);
      const label = isConversation ? 'Captured Conversation' : 'Captured DOM';
      const summary = record.filePath
        ? `${label} -> ${record.filePath}`
        : `${label} successfully`;
      await showToastInTab(tab.id, summary, false);
    } catch (err) {
      const message = err?.message || 'Capture failed';
      await flashBadge('ERR', '#dc2626');
      await chrome.storage.local.set({
        [STORAGE_KEYS.LAST_CAPTURE]: {
          ok: false,
          error: message,
          capturedAt: new Date().toISOString(),
        },
      });
      await showToastInTab(tab.id, `Capture failed: ${message}`, true);
    }
  }
});

async function handleCaptureMessage(executor, sendResponse) {
  try {
    const result = await executor();
    sendResponse({ ok: true, result });
  } catch (err) {
    const error = err?.message || 'Capture failed';
    await flashBadge('ERR', '#dc2626');
    await chrome.storage.local.set({
      [STORAGE_KEYS.LAST_CAPTURE]: {
        ok: false,
        error,
        capturedAt: new Date().toISOString(),
      },
    });
    sendResponse({ ok: false, error });
  }
}

if (chrome.commands?.onCommand) {
  chrome.commands.onCommand.addListener(async (command) => {
    if (command !== 'capture-linkedin-conversation') return;
    try {
      const [activeTab] = await chrome.tabs.query({ active: true, currentWindow: true });
      if (!activeTab?.id) return;
      await executeSmartCapture(activeTab.id);
    } catch (err) {
      const error = err?.message || 'Capture failed';
      await flashBadge('ERR', '#dc2626');
      await chrome.storage.local.set({
        [STORAGE_KEYS.LAST_CAPTURE]: {
          ok: false,
          error,
          capturedAt: new Date().toISOString(),
        },
      });
    }
  });
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (message?.type === 'CAPTURE_TAB') {
    handleCaptureMessage(
      () => executeDomCapture(message.tabId, { project: message.project }),
      sendResponse
    );
    return true;
  }

  if (message?.type === 'CAPTURE_LINKEDIN_CONVERSATION') {
    handleCaptureMessage(
      () =>
        executeLinkedInConversationCapture(message.tabId, {
          project: message.project,
          frameId: message.frameId,
        }),
      sendResponse
    );
    return true;
  }

  if (message?.type === 'CAPTURE_LINKEDIN_NOTIFICATIONS') {
    handleCaptureMessage(
      () => executeLinkedInNotificationsCapture(message.tabId, { project: message.project }),
      sendResponse
    );
    return true;
  }

  if (message?.type === 'CAPTURE_LINKEDIN_POST') {
    handleCaptureMessage(
      () => executeLinkedInPostCapture(message.tabId, { project: message.project }),
      sendResponse
    );
    return true;
  }

  if (message?.type === 'CAPTURE_SMART') {
    handleCaptureMessage(
      () => executeSmartCapture(message.tabId, { project: message.project }),
      sendResponse
    );
    return true;
  }

  if (message?.type === 'TEST_ENDPOINT') {
    (async () => {
      try {
        const result = await testEndpointConnection(message.settings);
        sendResponse(result);
      } catch (err) {
        sendResponse({
          ok: false,
          error: err?.message || 'Unexpected error while testing endpoint',
        });
      }
    })();
    return true;
  }
});
