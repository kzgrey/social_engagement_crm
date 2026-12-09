/**
 * Self-contained DOM serializer executed in each loaded frame via chrome.scripting.executeScript.
 * Must not reference external module-level variables.
 */
export function serializePageDom() {
  const doctypeNode = document.doctype;
  let doctype = '';
  if (doctypeNode) {
    const publicPart = doctypeNode.publicId ? ` PUBLIC "${doctypeNode.publicId}"` : '';
    const systemPart = doctypeNode.systemId
      ? `${doctypeNode.publicId ? '' : ' SYSTEM'} "${doctypeNode.systemId}"`
      : '';
    doctype = `<!DOCTYPE ${doctypeNode.name}${publicPart}${systemPart}>`;
  }

  const rootElement = document.documentElement;
  const html = rootElement ? rootElement.outerHTML : '';

  let isTopFrame = true;
  try {
    isTopFrame = window === window.top;
  } catch {
    isTopFrame = false;
  }

  const iframeEls = Array.from(document.querySelectorAll('iframe') || []);
  const iframes = iframeEls.map((el, index) => ({
    index,
    id: el?.id || '',
    name: el?.name || '',
    title: el?.title || '',
    src: typeof el?.getAttribute === 'function' ? el.getAttribute('src') || '' : el?.src || '',
  }));

  return {
    url: window.location.href,
    title: document.title || '',
    capturedAt: new Date().toISOString(),
    doctype,
    html,
    characterSet: document.characterSet || 'UTF-8',
    contentType: document.contentType || 'text/html',
    referrer: document.referrer || '',
    isTopFrame,
    iframes,
    viewport: {
      width: window.innerWidth,
      height: window.innerHeight,
    },
    stats: {
      elementCount: document.querySelectorAll('*').length,
      textLength: document.body?.innerText?.length || 0,
      serializedChars: html.length,
    },
  };
}
