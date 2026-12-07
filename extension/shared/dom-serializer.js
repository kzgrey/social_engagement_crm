/**
 * Self-contained DOM serializer executed in the target page via chrome.scripting.executeScript.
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

  return {
    url: window.location.href,
    title: document.title || '',
    capturedAt: new Date().toISOString(),
    doctype,
    html,
    characterSet: document.characterSet || 'UTF-8',
    contentType: document.contentType || 'text/html',
    referrer: document.referrer || '',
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
