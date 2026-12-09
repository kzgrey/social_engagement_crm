/**
 * Self-contained page probe executed in the target page via chrome.scripting.executeScript
 * to determine which menu options are relevant to the page being viewed.
 */
export function probePageContext() {
  const selectionText = window.getSelection ? String(window.getSelection()).trim() : '';
  const hasArticle = Boolean(document.querySelector('article, main, [role="main"]'));
  const formCount = document.forms ? document.forms.length : document.querySelectorAll('form').length;
  const tableCount = document.querySelectorAll('table').length;
  const mediaCount = document.querySelectorAll('img, video, audio, svg').length;
  const elementCount = document.querySelectorAll('*').length;

  return {
    url: window.location.href,
    hostname: window.location.hostname || window.location.host || 'page',
    pathname: window.location.pathname || '/',
    title: document.title || '',
    isCapturable: true,
    hasArticle,
    formCount,
    tableCount,
    mediaCount,
    elementCount,
    hasSelection: selectionText.length > 0,
    selectionLength: selectionText.length,
  };
}
