# Kass Chrome Extension & DOM Capture Webservice

A two-project repository containing a Manifest V3 Chrome extension and a local POC webservice endpoint running on the same device.

## Projects

### 1. Chrome Extension ([extension/](extension/))
- **Contextual Page Menu ([popup/popup.html](extension/popup/popup.html))**: Inspects the active tab and exposes menu options relevant to the page being viewed. The initial menu option is **Capture**, which serializes the active page's live DOM (`doctype`, `document.documentElement.outerHTML`, URL, title, viewport, and node stats) and sends it to the configured endpoint.
- **Right-Click Context Menu ([background/service-worker.js](extension/background/service-worker.js))**: Also provides a page/selection **Capture** item that updates dynamically for the active tab and shows an on-page confirmation toast.
- **Endpoint Settings ([options/options.html](extension/options/options.html))**: Configure the endpoint URL (default `http://127.0.0.1:8787/capture`), HTTP method (`POST` or `PUT`), timeout, optional API key header/value, and optional filename tag, plus a **Test Connection** button.

### 2. Local DOM Capture Webservice ([server/](server/))
- Zero-dependency Node.js HTTP server listening on `127.0.0.1:8787` by default.
- `GET /health`: Health check returning service status and the temporary output directory.
- `POST /capture` (and `PUT /capture`): Accepts serialized DOM JSON (or raw `text/html`) and writes it to a timestamped `.html` file in the OS temporary directory (`<os.tmpdir()>/kass-dom-captures` by default, overrideable via `CAPTURE_DIR`).

## Quick Start

### 1. Start the local capture server

```bash
cd server
npm start
```

Optional environment variables:
- `HOST` (default: `127.0.0.1`)
- `PORT` (default: `8787`)
- `CAPTURE_DIR` (default: `<os.tmpdir()>/kass-dom-captures`)
- `CAPTURE_API_KEY` (optional shared secret checked against `X-API-Key` or `Authorization: Bearer`)

### 2. Load the Chrome extension

1. Open `chrome://extensions` in Chrome.
2. Enable **Developer mode** (top right).
3. Click **Load unpacked** and select the `extension/` directory in this repo.
4. Click the extension toolbar icon on any `http://` or `https://` page and choose **Capture** (or click **Settings** to customize the endpoint URL).

## Verification

Run the server integration tests:

```bash
npm --prefix server test
```

Run the extension module & manifest checks:

```bash
node --test extension/test/extension.test.js
```
