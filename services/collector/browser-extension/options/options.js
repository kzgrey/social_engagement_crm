import {
  DEFAULT_SETTINGS,
  getProjectState,
  getSettings,
  resetSettings,
  saveSettings,
  sendRuntimeMessage,
  setActiveProject,
  validateEndpointUrl,
} from '../shared/config.js';

const form = document.getElementById('settings-form');
const endpointUrlInput = document.getElementById('endpoint-url');
const timeoutMsInput = document.getElementById('timeout-ms');
const apiKeyHeaderInput = document.getElementById('api-key-header');
const apiKeyInput = document.getElementById('api-key');
const defaultProjectInput = document.getElementById('default-project');
const projectHistoryList = document.getElementById('options-project-history');
const captureTagInput = document.getElementById('capture-tag');
const toggleApiKeyBtn = document.getElementById('toggle-api-key');
const saveBtn = document.getElementById('save-btn');
const testBtn = document.getElementById('test-btn');
const resetBtn = document.getElementById('reset-btn');
const statusBanner = document.getElementById('status-banner');

function showStatus(kind, message) {
  statusBanner.hidden = false;
  statusBanner.className = `status-banner status-banner--${kind}`;
  statusBanner.textContent = message;
}

function linkError(el, shown) {
  const errorId = el.dataset.error;
  if (!errorId) return;
  const ids = (el.getAttribute('aria-describedby') || '')
    .split(/\s+/)
    .filter((id) => id && id !== errorId);
  if (shown) ids.push(errorId);
  if (ids.length) {
    el.setAttribute('aria-describedby', ids.join(' '));
  } else {
    el.removeAttribute('aria-describedby');
  }
}

function validateCustomField(el) {
  if (el === endpointUrlInput) {
    const check = validateEndpointUrl(el.value);
    el.setCustomValidity(check.valid ? '' : check.error);
  } else if (el === timeoutMsInput) {
    const num = Number.parseInt(el.value.trim(), 10);
    const valid = Number.isFinite(num) && num >= 500 && num <= 600000;
    el.setCustomValidity(valid ? '' : 'Enter a number between 500 and 600000.');
  }
}

function syncAria(el) {
  if (!el.matches?.('input')) return;
  validateCustomField(el);
  const isInvalid =
    el.matches(':user-invalid') || (!el.validity.valid && el.dataset.touched === 'true');
  el.classList.toggle('is-invalid', isInvalid);
  el.setAttribute('aria-invalid', isInvalid ? 'true' : 'false');
  linkError(el, isInvalid);
}

function applySettingsToForm(settings) {
  endpointUrlInput.value = settings.endpointUrl;
  const methodRadio = form.querySelector(`input[name="httpMethod"][value="${settings.httpMethod}"]`);
  if (methodRadio) methodRadio.checked = true;
  timeoutMsInput.value = String(settings.timeoutMs);
  apiKeyHeaderInput.value = settings.apiKeyHeader;
  apiKeyInput.value = settings.apiKey;
  captureTagInput.value = settings.tag;
}

function readFormSettings() {
  const selectedMethod = form.querySelector('input[name="httpMethod"]:checked')?.value || 'POST';
  return {
    endpointUrl: endpointUrlInput.value.trim(),
    httpMethod: selectedMethod,
    timeoutMs: Number.parseInt(timeoutMsInput.value.trim(), 10) || DEFAULT_SETTINGS.timeoutMs,
    apiKeyHeader: apiKeyHeaderInput.value.trim() || DEFAULT_SETTINGS.apiKeyHeader,
    apiKey: apiKeyInput.value.trim(),
    tag: captureTagInput.value.trim(),
  };
}

function setupValidationListeners() {
  const validatedFields = [endpointUrlInput, timeoutMsInput];
  for (const field of validatedFields) {
    field.setAttribute('aria-invalid', 'false');

    field.addEventListener('blur', () => {
      field.dataset.touched = 'true';
      syncAria(field);
    });

    field.addEventListener('input', () => {
      field.setCustomValidity('');
      if (field.dataset.touched === 'true') {
        syncAria(field);
      } else {
        field.setAttribute('aria-invalid', 'false');
        linkError(field, false);
      }
    });
  }
}

function renderProjectHistory(history) {
  if (!projectHistoryList) return;
  projectHistoryList.replaceChildren();
  for (const name of history) {
    const opt = document.createElement('option');
    opt.value = name;
    projectHistoryList.appendChild(opt);
  }
}

async function init() {
  setupValidationListeners();

  const [currentSettings, projectState] = await Promise.all([
    getSettings(),
    getProjectState(),
  ]);
  applySettingsToForm(currentSettings);
  defaultProjectInput.value = projectState.lastProject || '';
  renderProjectHistory(projectState.history);

  toggleApiKeyBtn.addEventListener('click', () => {
    const revealing = apiKeyInput.type === 'password';
    apiKeyInput.type = revealing ? 'text' : 'password';
    toggleApiKeyBtn.setAttribute('aria-pressed', String(revealing));
    toggleApiKeyBtn.setAttribute('aria-label', revealing ? 'Hide API key' : 'Show API key');
    toggleApiKeyBtn.textContent = revealing ? 'Hide' : 'Show';
  });

  form.addEventListener('submit', async (event) => {
    event.preventDefault();

    validateCustomField(endpointUrlInput);
    validateCustomField(timeoutMsInput);
    endpointUrlInput.dataset.touched = 'true';
    timeoutMsInput.dataset.touched = 'true';
    syncAria(endpointUrlInput);
    syncAria(timeoutMsInput);

    if (!form.checkValidity()) {
      const firstInvalid = form.querySelector(':invalid');
      firstInvalid?.focus();
      showStatus('error', 'Please fix the highlighted fields before saving.');
      return;
    }

    saveBtn.disabled = true;
    try {
      const [saved, projectState] = await Promise.all([
        saveSettings(readFormSettings()),
        setActiveProject(defaultProjectInput.value, { addToHistory: true }),
      ]);
      applySettingsToForm(saved);
      defaultProjectInput.value = projectState.lastProject;
      renderProjectHistory(projectState.history);
      const projLabel = projectState.lastProject || 'Default';
      showStatus(
        'success',
        `Saved settings (Project: ${projLabel}). Captures will POST to ${saved.endpointUrl}`
      );
    } catch (err) {
      showStatus('error', `Failed to save settings: ${err?.message || 'Unknown error'}`);
    } finally {
      saveBtn.disabled = false;
    }
  });

  testBtn.addEventListener('click', async () => {
    validateCustomField(endpointUrlInput);
    if (!endpointUrlInput.validity.valid) {
      endpointUrlInput.dataset.touched = 'true';
      syncAria(endpointUrlInput);
      endpointUrlInput.focus();
      showStatus('error', 'Enter a valid endpoint URL before testing.');
      return;
    }

    testBtn.disabled = true;
    showStatus('success', 'Testing endpoint connection…');
    try {
      const settings = readFormSettings();
      const result = await sendRuntimeMessage(
        {
          type: 'TEST_ENDPOINT',
          settings,
        },
        Math.max(settings.timeoutMs + 5000, 15000)
      );
      if (result?.ok) {
        const dir = result.data?.tmpDir ? ` (tmpDir: ${result.data.tmpDir})` : '';
        showStatus('success', `Connected to ${result.healthUrl}${dir}`);
      } else {
        showStatus('error', `Connection failed for ${result?.healthUrl || 'endpoint'}: ${result?.error || 'Unknown error'}`);
      }
    } catch (err) {
      showStatus('error', `Connection test failed: ${err?.message || 'Unknown error'}`);
    } finally {
      testBtn.disabled = false;
    }
  });

  resetBtn.addEventListener('click', async () => {
    const [defaults] = await Promise.all([
      resetSettings(),
      setActiveProject('', { addToHistory: false }),
    ]);
    applySettingsToForm(defaults);
    defaultProjectInput.value = '';
    endpointUrlInput.dataset.touched = 'false';
    timeoutMsInput.dataset.touched = 'false';
    endpointUrlInput.setCustomValidity('');
    timeoutMsInput.setCustomValidity('');
    syncAria(endpointUrlInput);
    syncAria(timeoutMsInput);
    showStatus('success', `Restored defaults (${defaults.endpointUrl}).`);
  });
}

document.addEventListener('DOMContentLoaded', () => {
  init().catch((err) => {
    showStatus('error', `Failed to load settings: ${err?.message || 'Unexpected error'}`);
  });
});
