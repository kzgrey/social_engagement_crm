import {
  getProjectState,
  getSettings,
  isCapturableUrl,
  normalizeProjectName,
  sendRuntimeMessage,
  setActiveProject,
} from '../shared/config.js';
import { getRelevantMenuOptions } from '../shared/menu-registry.js';
import { probePageContext } from '../shared/page-probe.js';

const pageTitleEl = document.getElementById('page-title');
const pageUrlEl = document.getElementById('page-url');
const contextBadgesEl = document.getElementById('context-badges');
const captureFieldsEl = document.getElementById('capture-fields');
const projectInputEl = document.getElementById('project-input');
const projectHistoryEl = document.getElementById('project-history');
const menuListEl = document.getElementById('menu-list');
const emptyStateEl = document.getElementById('empty-state');
const statusRegionEl = document.getElementById('status-region');
const endpointDisplayEl = document.getElementById('endpoint-display');
const openSettingsBtn = document.getElementById('open-settings-btn');

let activeTabId = null;
let activePageContext = null;

function renderStatus(kind, title, detail) {
  statusRegionEl.hidden = false;
  statusRegionEl.className = `status-region status-region--${kind}`;
  statusRegionEl.replaceChildren();

  const titleEl = document.createElement('div');
  titleEl.className = 'status-title';
  titleEl.textContent = title;
  statusRegionEl.appendChild(titleEl);

  if (detail) {
    const detailEl = document.createElement('code');
    detailEl.className = 'status-path';
    detailEl.textContent = detail;
    statusRegionEl.appendChild(detailEl);
  }
}

function renderBadges(badges) {
  contextBadgesEl.replaceChildren();
  for (const label of badges) {
    const li = document.createElement('li');
    li.className = 'badge';
    li.textContent = label;
    contextBadgesEl.appendChild(li);
  }
}

function renderProjectHistory(history) {
  projectHistoryEl.replaceChildren();
  for (const name of history) {
    const opt = document.createElement('option');
    opt.value = name;
    projectHistoryEl.appendChild(opt);
  }
}

const CAPTURE_ACTION_MESSAGE_TYPES = {
  'capture-dom': { type: 'CAPTURE_TAB', prefix: 'Captured DOM' },
  'capture-linkedin-conversation': {
    type: 'CAPTURE_LINKEDIN_CONVERSATION',
    prefix: 'Captured Conversation',
  },
  'capture-linkedin-notifications': {
    type: 'CAPTURE_LINKEDIN_NOTIFICATIONS',
    prefix: 'Captured Notifications',
  },
  'capture-linkedin-post': {
    type: 'CAPTURE_LINKEDIN_POST',
    prefix: 'Captured Post',
  },
};

async function handleMenuAction(option, button) {
  const actionMeta = CAPTURE_ACTION_MESSAGE_TYPES[option.action];
  if (!actionMeta || activeTabId === null) {
    return;
  }

  const originalLabel = button.querySelector('.menu-item-label')?.textContent || option.label;
  button.disabled = true;
  const labelEl = button.querySelector('.menu-item-label');
  if (labelEl) labelEl.textContent = 'Capturing…';

  const project = normalizeProjectName(projectInputEl.value);

  try {
    const settings = await getSettings();
    const messagePayload =
      option.action === 'capture-linkedin-conversation'
        ? {
            type: actionMeta.type,
            tabId: activeTabId,
            frameId: activePageContext?.linkedInConversationFrameId,
            project,
          }
        : {
            type: actionMeta.type,
            tabId: activeTabId,
            project,
          };

    const response = await sendRuntimeMessage(
      messagePayload,
      Math.max(settings.timeoutMs + 5000, 15000)
    );

    if (response?.ok) {
      const { result } = response;
      if (project) {
        const { history } = await getProjectState();
        renderProjectHistory(history);
      }
      const bytesText =
        typeof result.bytesWritten === 'number'
          ? `${result.bytesWritten.toLocaleString()} bytes`
          : '';
      const frameText =
        typeof result.frameCount === 'number' && result.frameCount > 0
          ? `${result.frameCount} iframe${result.frameCount === 1 ? '' : 's'}`
          : '';
      const messageCountText =
        typeof result.messageCount === 'number' && result.messageCount > 0
          ? `${result.messageCount} message${result.messageCount === 1 ? '' : 's'}`
          : '';
      const details = [bytesText, messageCountText, frameText].filter(Boolean).join(', ');
      const suffix = details ? ` (${details})` : '';
      const prefix = actionMeta.prefix;
      renderStatus('success', `${prefix}${suffix}`, result.filePath || result.endpointUrl);
    } else {
      renderStatus('error', 'Capture failed', response?.error || 'Unknown error');
    }
  } catch (err) {
    renderStatus('error', 'Capture failed', err?.message || 'Could not communicate with background worker');
  } finally {
    button.disabled = false;
    if (labelEl) labelEl.textContent = originalLabel;
  }
}

function renderMenu(options) {
  menuListEl.replaceChildren();
  captureFieldsEl.hidden = false;
  if (options.length === 0) {
    emptyStateEl.hidden = false;
    return;
  }
  emptyStateEl.hidden = true;

  options.forEach((option, index) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.setAttribute('role', 'menuitem');
    button.tabIndex = index === 0 ? 0 : -1;
    button.className = option.isPrimary ? 'menu-item menu-item--primary' : 'menu-item';

    const header = document.createElement('div');
    header.className = 'menu-item-header';

    const label = document.createElement('span');
    label.className = 'menu-item-label';
    label.textContent = option.label;
    header.appendChild(label);

    if (option.isPrimary || option.tagLabel) {
      const tag = document.createElement('span');
      tag.className = 'menu-item-tag';
      tag.textContent = option.tagLabel || 'DOM';
      header.appendChild(tag);
    }

    const desc = document.createElement('span');
    desc.className = 'menu-item-desc';
    desc.textContent = option.description;

    button.append(header, desc);
    button.addEventListener('click', () => handleMenuAction(option, button));
    menuListEl.appendChild(button);
  });
}

function setupMenuKeyboardNavigation() {
  menuListEl.addEventListener('keydown', (event) => {
    const items = [...menuListEl.querySelectorAll('[role="menuitem"]:not(:disabled)')];
    if (items.length === 0) return;
    const currentIndex = items.indexOf(document.activeElement);

    let nextIndex = -1;
    if (event.key === 'ArrowDown') {
      nextIndex = currentIndex < 0 ? 0 : (currentIndex + 1) % items.length;
    } else if (event.key === 'ArrowUp') {
      nextIndex = currentIndex < 0 ? items.length - 1 : (currentIndex - 1 + items.length) % items.length;
    } else if (event.key === 'Home') {
      nextIndex = 0;
    } else if (event.key === 'End') {
      nextIndex = items.length - 1;
    }

    if (nextIndex >= 0) {
      event.preventDefault();
      items.forEach((el, idx) => {
        el.tabIndex = idx === nextIndex ? 0 : -1;
      });
      items[nextIndex].focus();
    }
  });
}

async function inspectActiveTab(tab) {
  if (!tab || !isCapturableUrl(tab.url)) {
    return {
      url: tab?.url || '',
      hostname: '',
      title: tab?.title || 'Unsupported browser page',
      isCapturable: false,
    };
  }

  try {
    let results;
    try {
      results = await chrome.scripting.executeScript({
        target: { tabId: tab.id, allFrames: true },
        func: probePageContext,
      });
    } catch {
      results = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: probePageContext,
      });
    }

    const validEntries = Array.isArray(results)
      ? results.filter((entry) => entry?.result)
      : [];
    const topEntry =
      validEntries.find((entry) => entry.frameId === 0) || validEntries[0];

    if (topEntry?.result) {
      const convEntry =
        validEntries.find(
          (entry) =>
            entry.result.hasLinkedInConversation && entry.result.linkedInMessageCount > 0
        ) || validEntries.find((entry) => entry.result.hasLinkedInConversation);

      return {
        ...topEntry.result,
        isLinkedIn: Boolean(
          topEntry.result.isLinkedIn || convEntry?.result?.isLinkedIn
        ),
        hasLinkedInConversation: Boolean(convEntry),
        linkedInConversationFrameId: convEntry ? convEntry.frameId : null,
        linkedInThreadId: convEntry?.result?.linkedInThreadId || '',
        linkedInConversationTitle: convEntry?.result?.linkedInConversationTitle || '',
        linkedInMessageCount: convEntry?.result?.linkedInMessageCount || 0,
      };
    }
  } catch {
    // Restricted pages (e.g. Chrome Web Store) block scripting; fall back gracefully
  }

  let hostname = '';
  try {
    hostname = new URL(tab.url).hostname;
  } catch {
    hostname = '';
  }

  return {
    url: tab.url,
    hostname,
    title: tab.title || hostname || 'Active page',
    isCapturable: false,
  };
}

async function init() {
  openSettingsBtn.addEventListener('click', async () => {
    await chrome.runtime.openOptionsPage();
  });

  setupMenuKeyboardNavigation();

  const commitProjectInput = async ({ showConfirmation = false } = {}) => {
    const state = await setActiveProject(projectInputEl.value, { addToHistory: true });
    renderProjectHistory(state.history);
    if (showConfirmation) {
      renderStatus(
        'success',
        state.lastProject
          ? `Active project set to "${state.lastProject}"`
          : 'Active project cleared (using Default)',
        'Applies to Ctrl+Shift+Y shortcuts and captures'
      );
    }
  };

  projectInputEl.addEventListener('input', () => {
    void setActiveProject(projectInputEl.value, { addToHistory: false });
  });
  projectInputEl.addEventListener('change', () => {
    void commitProjectInput();
  });
  projectInputEl.addEventListener('blur', () => {
    void commitProjectInput();
  });
  projectInputEl.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.isComposing) {
      event.preventDefault();
      void commitProjectInput({ showConfirmation: true });
    }
  });

  const [settings, projectState, tabs] = await Promise.all([
    getSettings(),
    getProjectState(),
    chrome.tabs.query({ active: true, currentWindow: true }),
  ]);

  renderProjectHistory(projectState.history);
  if (projectState.lastProject) {
    projectInputEl.value = projectState.lastProject;
  }

  endpointDisplayEl.textContent = settings.endpointUrl;
  endpointDisplayEl.title = settings.endpointUrl;

  const activeTab = tabs[0];
  activeTabId = activeTab?.id ?? null;

  const pageContext = await inspectActiveTab(activeTab);
  activePageContext = pageContext;
  pageTitleEl.textContent = pageContext.title || pageContext.hostname || 'Untitled page';
  pageUrlEl.textContent = pageContext.url || 'No URL available';

  const options = getRelevantMenuOptions(pageContext, settings);
  const badgeSet = new Set();
  for (const opt of options) {
    for (const badge of opt.badges || []) {
      badgeSet.add(badge);
    }
  }
  renderBadges(Array.from(badgeSet));
  renderMenu(options);
}

document.addEventListener('DOMContentLoaded', () => {
  init().catch((err) => {
    renderStatus('error', 'Failed to initialize menu', err?.message || 'Unexpected error');
  });
});
