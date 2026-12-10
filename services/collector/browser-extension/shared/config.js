export const STORAGE_KEYS = {
  SETTINGS: 'endpointSettings',
  LAST_CAPTURE: 'lastCapture',
  PROJECT_HISTORY: 'projectHistory',
  LAST_PROJECT: 'lastProject',
};

const MAX_PROJECT_HISTORY = 20;

export const DEFAULT_SETTINGS = {
  endpointUrl: 'http://127.0.0.1:8787/capture',
  httpMethod: 'POST',
  timeoutMs: 120000,
  apiKeyHeader: 'X-API-Key',
  apiKey: '',
  tag: '',
};

export function validateEndpointUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl.trim()) {
    return { valid: false, error: 'Enter an endpoint URL.' };
  }
  try {
    const parsed = new URL(rawUrl.trim());
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      return { valid: false, error: 'Endpoint URL must start with http:// or https://.' };
    }
    return { valid: true, url: parsed.toString() };
  } catch {
    return { valid: false, error: 'Enter a valid URL such as http://127.0.0.1:8787/capture.' };
  }
}

export function normalizeSettings(input = {}) {
  const endpointCheck = validateEndpointUrl(input.endpointUrl);
  const endpointUrl = endpointCheck.valid ? endpointCheck.url : DEFAULT_SETTINGS.endpointUrl;
  const httpMethod = input.httpMethod === 'PUT' ? 'PUT' : 'POST';
  const parsedTimeout = Number.parseInt(String(input.timeoutMs ?? DEFAULT_SETTINGS.timeoutMs), 10);
  const timeoutMs =
    Number.isFinite(parsedTimeout) && parsedTimeout >= 500 && parsedTimeout <= 600000
      ? parsedTimeout
      : DEFAULT_SETTINGS.timeoutMs;
  const apiKeyHeader =
    typeof input.apiKeyHeader === 'string' && input.apiKeyHeader.trim()
      ? input.apiKeyHeader.trim()
      : DEFAULT_SETTINGS.apiKeyHeader;
  const apiKey = typeof input.apiKey === 'string' ? input.apiKey.trim() : '';
  const tag = typeof input.tag === 'string' ? input.tag.trim() : '';

  return {
    endpointUrl,
    httpMethod,
    timeoutMs,
    apiKeyHeader,
    apiKey,
    tag,
  };
}

export async function getSettings() {
  const stored = await chrome.storage.local.get(STORAGE_KEYS.SETTINGS);
  return normalizeSettings(stored[STORAGE_KEYS.SETTINGS]);
}

export async function saveSettings(partial) {
  const current = await getSettings();
  const next = normalizeSettings({ ...current, ...partial });
  await chrome.storage.local.set({ [STORAGE_KEYS.SETTINGS]: next });
  return next;
}

export async function resetSettings() {
  const defaults = { ...DEFAULT_SETTINGS };
  await chrome.storage.local.set({ [STORAGE_KEYS.SETTINGS]: defaults });
  return defaults;
}

export function deriveHealthUrl(endpointUrl) {
  const parsed = new URL(endpointUrl);
  parsed.pathname = '/health';
  parsed.search = '';
  parsed.hash = '';
  return parsed.toString();
}

export function isCapturableUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl) return false;
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
}

export async function sendRuntimeMessage(message, timeoutMs = 15000) {
  let timerId;
  const timeoutPromise = new Promise((_, reject) => {
    timerId = setTimeout(() => {
      reject(new Error('Background service worker did not respond in time. Try reloading the extension.'));
    }, timeoutMs);
  });

  try {
    return await Promise.race([chrome.runtime.sendMessage(message), timeoutPromise]);
  } finally {
    clearTimeout(timerId);
  }
}

export function normalizeProjectName(rawProject) {
  if (typeof rawProject !== 'string') return '';
  return rawProject.trim();
}

export function addProjectToHistory(history, projectName, maxItems = MAX_PROJECT_HISTORY) {
  const normalized = normalizeProjectName(projectName);
  const existing = Array.isArray(history)
    ? history.map(normalizeProjectName).filter(Boolean)
    : [];
  if (!normalized) return existing;
  return [normalized, ...existing.filter((item) => item !== normalized)].slice(0, maxItems);
}

export async function getProjectState() {
  const stored = await chrome.storage.local.get([
    STORAGE_KEYS.PROJECT_HISTORY,
    STORAGE_KEYS.LAST_PROJECT,
  ]);
  const history = Array.isArray(stored[STORAGE_KEYS.PROJECT_HISTORY])
    ? stored[STORAGE_KEYS.PROJECT_HISTORY].map(normalizeProjectName).filter(Boolean)
    : [];
  const lastProject = normalizeProjectName(stored[STORAGE_KEYS.LAST_PROJECT]);
  return { history, lastProject };
}

export async function setActiveProject(rawProject, { addToHistory = true } = {}) {
  const normalized = normalizeProjectName(rawProject);
  const { history } = await getProjectState();
  const nextHistory =
    addToHistory && normalized ? addProjectToHistory(history, normalized) : history;

  await chrome.storage.local.set({
    [STORAGE_KEYS.LAST_PROJECT]: normalized,
    ...(addToHistory && normalized ? { [STORAGE_KEYS.PROJECT_HISTORY]: nextHistory } : {}),
  });

  return { history: nextHistory, lastProject: normalized };
}

export async function recordSubmittedProject(rawProject) {
  const normalized = normalizeProjectName(rawProject);
  if (!normalized) {
    return getProjectState();
  }
  return setActiveProject(normalized, { addToHistory: true });
}
