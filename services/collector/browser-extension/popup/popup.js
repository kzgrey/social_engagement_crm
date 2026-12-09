import {
  getProjectState,
  getSettings,
  isCapturableUrl,
  normalizeProjectName,
  sendRuntimeMessage,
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

async function handleMenuAction(option, button) {
  if (option.action !== 'capture-dom' || activeTabId === null) return;

  const originalLabel = button.querySelector('.menu-item-label')?.textContent || option.label;
  button.disabled = true;
  const labelEl = button.querySelector('.menu-item-label');
  if (labelEl) labelEl.textContent = 'Capturing…';

  const project = normalizeProjectName(projectInputEl.value);

  try {
    const settings = await getSettings();
    const response = await sendRuntimeMessage(
      {
        type: 'CAPTURE_TAB',
        tabId: activeTabId,
        project,
      },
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
      const details = [bytesText, frameText].filter(Boolean).join(', ');
      const suffix = details ? ` (${details})` : '';
      renderStatus('success', `Captured DOM${suffix}`, result.filePath || result.endpointUrl);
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
  if (options.length === 0) {
    captureFieldsEl.hidden = true;
    emptyStateEl.hidden = false;
    return;
  }
  captureFieldsEl.hidden = false;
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

    if (option.isPrimary) {
      const tag = document.createElement('span');
      tag.className = 'menu-item-tag';
      tag.textContent = 'DOM';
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
    const results = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: probePageContext,
    });
    if (results?.[0]?.result) {
      return results[0].result;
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

  projectInputEl.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.isComposing) {
      event.preventDefault();
      const primaryButton = menuListEl.querySelector('.menu-item--primary:not(:disabled)');
      primaryButton?.click();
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
  pageTitleEl.textContent = pageContext.title || pageContext.hostname || 'Untitled page';
  pageUrlEl.textContent = pageContext.url || 'No URL available';

  const options = getRelevantMenuOptions(pageContext, settings);
  const captureOption = options.find((opt) => opt.id === 'capture');
  renderBadges(captureOption ? captureOption.badges : []);
  renderMenu(options);
}

document.addEventListener('DOMContentLoaded', () => {
  init().catch((err) => {
    renderStatus('error', 'Failed to initialize menu', err?.message || 'Unexpected error');
  });
});
