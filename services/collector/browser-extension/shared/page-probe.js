/**
 * Self-contained page probe executed in each loaded frame via chrome.scripting.executeScript
 * to determine which menu options are relevant to the page being viewed.
 * Must not reference external module-level variables.
 */
export function probePageContext() {
  function collectRoots() {
    const roots = [document];
    const queue = [document.documentElement];
    const seen = new Set();
    while (queue.length > 0) {
      const node = queue.shift();
      if (!node || seen.has(node)) continue;
      seen.add(node);
      if (node.shadowRoot) {
        roots.push(node.shadowRoot);
        queue.push(node.shadowRoot);
      }
      const children = node.children || [];
      for (let i = 0; i < children.length; i += 1) {
        queue.push(children[i]);
      }
    }
    return roots;
  }

  function queryAllDeep(roots, selector) {
    const results = [];
    for (const root of roots) {
      if (typeof root?.querySelectorAll !== 'function') continue;
      const found = root.querySelectorAll(selector);
      for (let i = 0; i < found.length; i += 1) {
        results.push(found[i]);
      }
    }
    return results;
  }

  function isElementVisible(el) {
    if (!el || typeof el.getBoundingClientRect !== 'function') return true;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function detectVisibleCaptcha(roots) {
    const captchaUrlOrTitleRe =
      /(recaptcha|hcaptcha|arkose|funcaptcha|turnstile|challenges\.cloudflare\.com|checkpoint\/challenge|captcha)/i;
    const captchaPhraseRe =
      /(i(?:'m| am) not a robot|verify you are human|let'?s do a quick security check|complete the security check|select all (?:squares|images) with)/i;

    const visibleCaptchaIframes = [];
    const iframeEls = queryAllDeep(roots, 'iframe');
    for (const el of iframeEls) {
      if (!el || typeof el.getBoundingClientRect !== 'function') continue;
      const rect = el.getBoundingClientRect();
      if (!rect || rect.width < 100 || rect.height < 80) continue;

      if (typeof window.getComputedStyle === 'function') {
        try {
          const style = window.getComputedStyle(el);
          if (
            style.display === 'none' ||
            style.visibility === 'hidden' ||
            Number.parseFloat(style.opacity || '1') === 0
          ) {
            continue;
          }
        } catch {
          // Ignore getComputedStyle errors
        }
      }

      const meta = [
        typeof el.getAttribute === 'function' ? el.getAttribute('src') : el.src,
        typeof el.getAttribute === 'function' ? el.getAttribute('title') : el.title,
        typeof el.getAttribute === 'function' ? el.getAttribute('name') : el.name,
      ]
        .filter(Boolean)
        .join(' ');
      if (meta && captchaUrlOrTitleRe.test(meta)) {
        visibleCaptchaIframes.push({
          src: typeof el.getAttribute === 'function' ? el.getAttribute('src') || '' : el.src || '',
          title:
            typeof el.getAttribute === 'function' ? el.getAttribute('title') || '' : el.title || '',
          width: Math.round(rect.width),
          height: Math.round(rect.height),
        });
      }
    }

    let isSubframe = false;
    try {
      isSubframe = window.self !== window.top;
    } catch {
      isSubframe = true;
    }

    let isVisibleCaptchaFrame = false;
    if (isSubframe && (window.innerWidth || 0) >= 100 && (window.innerHeight || 0) >= 80) {
      const frameMeta = `${window.location?.href || ''} ${document.title || ''}`;
      if (captchaUrlOrTitleRe.test(frameMeta)) {
        isVisibleCaptchaFrame = true;
      } else {
        const bodyText = String(document.body?.innerText || document.body?.textContent || '').slice(
          0,
          1500
        );
        if (captchaPhraseRe.test(bodyText)) {
          isVisibleCaptchaFrame = true;
        }
      }
    }

    return {
      hasVisibleCaptcha: Boolean(isVisibleCaptchaFrame || visibleCaptchaIframes.length > 0),
      visibleCaptchaIframes,
    };
  }

  function detectLinkedInConversation(roots) {
    const hostname = (window.location.hostname || '').toLowerCase();
    const isLinkedIn = hostname === 'linkedin.com' || hostname.endsWith('.linkedin.com');
    if (!isLinkedIn) {
      return {
        isLinkedIn: false,
        hasLinkedInConversation: false,
        linkedInThreadId: '',
        linkedInConversationTitle: '',
        linkedInMessageCount: 0,
      };
    }

    const threadSelectors = [
      '.msg-thread',
      '.msg-s-message-list-container',
      '[data-view-name="messaging-thread"]',
      '.msg-overlay-conversation-bubble--is-active',
      '.msg-overlay-conversation-bubble:not(.msg-overlay-conversation-bubble--is-minimized)',
    ].join(', ');

    const candidates = queryAllDeep(roots, threadSelectors);
    let activeThread = null;
    for (const el of candidates) {
      if (!el || (typeof el.closest === 'function' && el.closest('.msg-conversations-container__conversations-list'))) {
        continue;
      }
      if (!isElementVisible(el)) continue;
      const hasMessages =
        typeof el.querySelector === 'function' &&
        Boolean(
          el.querySelector(
            '.msg-s-message-list, .msg-s-message-list__event, .msg-s-event-listitem, [data-event-urn]'
          )
        );
      if (hasMessages) {
        activeThread = el;
        break;
      }
      if (!activeThread) {
        activeThread = el;
      }
    }

    const urlThreadMatch = /\/messaging\/thread\/([^/?#]+)/i.exec(window.location.pathname || '');
    const urlThreadId = urlThreadMatch ? urlThreadMatch[1] : '';

    if (!activeThread && !urlThreadId) {
      return {
        isLinkedIn: true,
        hasLinkedInConversation: false,
        linkedInThreadId: '',
        linkedInConversationTitle: '',
        linkedInMessageCount: 0,
      };
    }

    const messageNodes = activeThread && typeof activeThread.querySelectorAll === 'function'
      ? activeThread.querySelectorAll('.msg-s-message-list__event, .msg-s-event-listitem, [data-event-urn]')
      : [];

    let conversationTitle = '';
    if (activeThread && typeof activeThread.querySelector === 'function') {
      const titleEl = activeThread.querySelector(
        '.msg-entity-lockup__entity-title, .msg-overlay-bubble-header__title, h2, h1'
      );
      conversationTitle = (titleEl?.innerText || titleEl?.textContent || '').trim();
    }

    const attrThreadUrn =
      activeThread && typeof activeThread.getAttribute === 'function'
        ? activeThread.getAttribute('data-urn') || activeThread.getAttribute('data-thread-urn') || ''
        : '';

    return {
      isLinkedIn: true,
      hasLinkedInConversation: true,
      linkedInThreadId: attrThreadUrn || urlThreadId,
      linkedInConversationTitle: conversationTitle,
      linkedInMessageCount: messageNodes.length || 0,
    };
  }

  function detectLinkedInPageFeatures() {
    const hostname = (window.location.hostname || '').toLowerCase();
    const isLinkedIn = hostname === 'linkedin.com' || hostname.endsWith('.linkedin.com');
    if (!isLinkedIn) {
      return {
        hasLinkedInNotifications: false,
        hasLinkedInPost: false,
      };
    }
    const path = (window.location.pathname || '/').toLowerCase();
    const search = window.location.search || '';
    const hasLinkedInNotifications =
      path === '/notifications' || path.startsWith('/notifications/');
    const hasLinkedInPost =
      /highlightedUpdateUrn=/i.test(search) ||
      path.startsWith('/feed/update/') ||
      path.startsWith('/posts/') ||
      path.startsWith('/pulse/');
    return {
      hasLinkedInNotifications,
      hasLinkedInPost,
    };
  }

  const roots = collectRoots();
  const selectionText = window.getSelection ? String(window.getSelection()).trim() : '';
  const hasArticle = Boolean(document.querySelector('article, main, [role="main"]'));
  const formCount = document.forms ? document.forms.length : document.querySelectorAll('form').length;
  const tableCount = document.querySelectorAll('table').length;
  const mediaCount = document.querySelectorAll('img, video, audio, svg').length;
  const elementCount = document.querySelectorAll('*').length;
  const linkedInInfo = detectLinkedInConversation(roots);
  const linkedInFeatures = detectLinkedInPageFeatures();
  const captchaInfo = detectVisibleCaptcha(roots);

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
    ...linkedInInfo,
    ...linkedInFeatures,
    ...captchaInfo,
  };
}
