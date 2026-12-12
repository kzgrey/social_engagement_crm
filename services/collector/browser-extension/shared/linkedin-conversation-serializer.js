/**
 * Self-contained LinkedIn active-conversation serializer executed via chrome.scripting.executeScript.
 * Must not reference external module-level variables.
 */
export function serializeActiveLinkedInConversation() {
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

  function escapeAttr(value) {
    return String(value || '')
      .replace(/&/g, '&amp;')
      .replace(/"/g, '&quot;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  function escapeText(value) {
    return String(value || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  function getText(el) {
    if (!el) return '';
    return String(el.innerText ?? el.textContent ?? '').trim();
  }

  function isNativeMemberId(segment) {
    return /^ACoAA[A-Za-z0-9_-]{10,}$/.test(String(segment || ''));
  }

  function decodeLinkedInMessageUrn(urn) {
    if (typeof urn !== 'string' || !urn) return null;
    const match = /urn:li:msg_message:\(urn:li:fsd_profile:([^,)]+),2-([^)]+)\)/.exec(urn);
    if (!match) return null;
    const viewerProfileId = match[1];
    const token = match[2];
    let decoded = '';
    try {
      const padded = token + '='.repeat((4 - (token.length % 4)) % 4);
      decoded = typeof atob === 'function' ? atob(padded) : '';
    } catch {
      decoded = '';
    }
    let createdAt = null;
    let threadId = '';
    if (decoded) {
      const epochMatch = /^(\d{13})/.exec(decoded);
      if (epochMatch) {
        const ms = Number(epochMatch[1]);
        if (Number.isFinite(ms) && ms > 1e12 && ms < 1e13) {
          createdAt = new Date(ms).toISOString();
        }
      }
      const threadMatch = /&([^_]+)/.exec(decoded);
      if (threadMatch) {
        threadId = threadMatch[1];
      }
    }
    return { viewerProfileId, createdAt, threadId };
  }

  function canonicalizeThreadId(rawId) {
    if (typeof rawId !== 'string' || !rawId.trim()) return '';
    let cleaned = rawId.trim();
    try {
      cleaned = decodeURIComponent(cleaned);
    } catch {
      // ignore malformed URI sequence
    }
    cleaned = cleaned.replace(/^\/+|\/+$/g, '').trim();
    const uuidMatch = /^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i.exec(
      cleaned
    );
    if (uuidMatch) return uuidMatch[1].toLowerCase();

    let token = '';
    const urnMatch = /^urn:li:msg_conversation:\([^,]+,2-([^)]+)\)$/i.exec(cleaned);
    if (urnMatch) {
      token = urnMatch[1].trim();
    } else if (cleaned.startsWith('2-')) {
      token = cleaned.slice(2).trim();
    }
    if (token) {
      try {
        const b64 = token.replace(/-/g, '+').replace(/_/g, '/');
        const padded = b64 + '='.repeat((4 - (b64.length % 4)) % 4);
        const decoded = typeof atob === 'function' ? atob(padded).replace(/\0+$/g, '').trim() : '';
        const decodedUuid =
          /^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:_\d+)?$/i.exec(
            decoded
          );
        if (decodedUuid) return decodedUuid[1].toLowerCase();
      } catch {
        // ignore invalid base64
      }
    }
    return cleaned;
  }

  function extractLinkedInProfileInfo(anchorEl) {
    if (!anchorEl) return null;
    const href =
      (typeof anchorEl.getAttribute === 'function' ? anchorEl.getAttribute('href') : '') ||
      anchorEl.href ||
      '';
    const inMatch = /\/in\/([^/?#]+)/i.exec(href);
    const companyMatch = /\/company\/([^/?#]+)/i.exec(href);
    if (!inMatch && !companyMatch) return null;

    const profileUrl = (() => {
      try {
        return new URL(href, window.location.origin).href;
      } catch {
        return href;
      }
    })();

    const urnAttr =
      typeof anchorEl.getAttribute === 'function'
        ? anchorEl.getAttribute('data-entity-urn') || anchorEl.getAttribute('data-urn') || ''
        : '';

    const rawSlug = companyMatch ? companyMatch[1] : inMatch[1];
    const isNativeId = !companyMatch && isNativeMemberId(rawSlug);

    return {
      identityType: companyMatch ? 'organization' : 'person',
      nativeProfileId: isNativeId ? rawSlug : null,
      vanityName: isNativeId ? null : rawSlug,
      externalId: urnAttr || rawSlug,
      namespace: urnAttr
        ? 'linkedin:urn'
        : companyMatch
          ? 'linkedin:company'
          : isNativeId
            ? 'linkedin:id'
            : 'linkedin:vanity',
      entityUrn: urnAttr || null,
      displayName: getText(anchorEl) || null,
      profileUrl,
    };
  }

  const roots = collectRoots();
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
    if (
      !el ||
      (typeof el.closest === 'function' && el.closest('.msg-conversations-container__conversations-list'))
    ) {
      continue;
    }
    if (!isElementVisible(el)) continue;

    const hasMessageList =
      typeof el.querySelector === 'function' &&
      Boolean(
        el.querySelector(
          '.msg-s-message-list, .msg-s-message-list__event, .msg-s-event-listitem, [data-event-urn]'
        )
      );
    if (hasMessageList) {
      activeThread = el;
      break;
    }
    if (!activeThread) {
      activeThread = el;
    }
  }

  if (!activeThread) {
    return { found: false };
  }

  const urlThreadMatch = /\/messaging\/thread\/([^/?#]+)/i.exec(window.location.pathname || '');
  const urlThreadId = urlThreadMatch ? urlThreadMatch[1] : '';
  const containerUrn =
    typeof activeThread.getAttribute === 'function'
      ? activeThread.getAttribute('data-urn') ||
        activeThread.getAttribute('data-thread-urn') ||
        activeThread.getAttribute('data-entity-urn') ||
        ''
      : '';
  let rawThreadId = containerUrn || urlThreadId || 'active-thread';
  let threadId = canonicalizeThreadId(rawThreadId) || rawThreadId;
  let threadNamespace = threadId.startsWith('urn:') ? 'linkedin:urn' : 'linkedin:thread';
  let viewerProfileId = null;

  const headerTitleEl =
    typeof activeThread.querySelector === 'function'
      ? activeThread.querySelector(
          '.msg-entity-lockup__entity-title, .msg-overlay-bubble-header__title, h2, h1'
        )
      : null;
  const conversationTitle = getText(headerTitleEl) || document.title || '';

  const participantMap = new Map();
  const threadAnchors =
    typeof activeThread.querySelectorAll === 'function'
      ? Array.from(activeThread.querySelectorAll('a[href]'))
      : [];

  for (const anchor of threadAnchors) {
    // Only extract participant identities from thread header or message sender attribution
    const inHeaderOrSender =
      typeof anchor.closest !== 'function' ||
      Boolean(
        anchor.closest(
          '.msg-thread__topcard, .msg-overlay-bubble-header, .msg-s-message-group__meta, .msg-s-message-group__profile-link, .msg-entity-lockup'
        )
      );
    if (!inHeaderOrSender) continue;
    const info = extractLinkedInProfileInfo(anchor);
    if (info) {
      const key = `${info.namespace}:${info.externalId}`;
      const existing = participantMap.get(key);
      if (!existing || (!existing.displayName && info.displayName)) {
        participantMap.set(key, info);
      }
    }
  }

  const eventNodes =
    typeof activeThread.querySelectorAll === 'function'
      ? Array.from(
          activeThread.querySelectorAll(
            '.msg-s-message-list__event, .msg-s-event-listitem, [data-event-urn], [data-urn*="msg_event"], [data-urn*="msg_message"]'
          )
        )
      : [];

  // Deduplicate nested matches (e.g. .msg-s-event-listitem inside .msg-s-message-list__event)
  const topEventNodes = eventNodes.filter(
    (node) => !eventNodes.some((other) => other !== node && other.contains(node))
  );

  let currentSender = null;
  let currentDateHeading = '';
  const messages = [];

  for (let idx = 0; idx < topEventNodes.length; idx += 1) {
    const item = topEventNodes[idx];

    const headingEl =
      typeof item.querySelector === 'function'
        ? item.querySelector('.msg-s-message-list__time-heading, time.msg-s-message-list__time-heading')
        : null;
    if (headingEl && getText(headingEl)) {
      currentDateHeading = getText(headingEl);
    }

    const senderLink =
      typeof item.querySelector === 'function'
        ? item.querySelector(
            '.msg-s-message-group__meta a[href*="/in/"], a.msg-s-message-group__profile-link[href*="/in/"], .msg-s-message-group__name'
          )
        : null;
    if (senderLink) {
      const senderProfile = extractLinkedInProfileInfo(senderLink);
      const senderName =
        getText(
          typeof item.querySelector === 'function'
            ? item.querySelector('.msg-s-message-group__name')
            : null
        ) || getText(senderLink);
      if (senderProfile) {
        currentSender = {
          ...senderProfile,
          displayName: senderName || senderProfile.displayName,
        };
        participantMap.set(
          `${currentSender.namespace}:${currentSender.externalId}`,
          currentSender
        );
      } else if (senderName) {
        currentSender = {
          identityType: 'person',
          vanityName: null,
          externalId: senderName,
          namespace: 'linkedin:display_name',
          entityUrn: null,
          displayName: senderName,
          profileUrl: null,
        };
      }
    }

    const bodyEl =
      typeof item.querySelector === 'function'
        ? item.querySelector('.msg-s-event-listitem__body, .msg-s-event__content, p')
        : null;
    const bodyText = getText(bodyEl) || getText(item);
    if (!bodyText) continue;

    const msgUrn =
      typeof item.getAttribute === 'function'
        ? item.getAttribute('data-event-urn') ||
          item.getAttribute('data-urn') ||
          item.querySelector?.('[data-event-urn], [data-urn]')?.getAttribute('data-event-urn') ||
          item.querySelector?.('[data-urn]')?.getAttribute('data-urn') ||
          ''
        : '';
    const decodedUrn = decodeLinkedInMessageUrn(msgUrn);
    if (decodedUrn) {
      if (!viewerProfileId && decodedUrn.viewerProfileId) {
        viewerProfileId = decodedUrn.viewerProfileId;
      }
      if (threadId === 'active-thread' && decodedUrn.threadId) {
        threadId = canonicalizeThreadId(decodedUrn.threadId) || decodedUrn.threadId;
        threadNamespace = threadId.startsWith('urn:') ? 'linkedin:urn' : 'linkedin:thread';
      }
    }
    const msgExternalId = msgUrn || `${threadId}#msg-${idx + 1}`;
    const msgNamespace = msgUrn ? 'linkedin:urn' : `linkedin:thread-dom:${threadId}`;

    const timeEl =
      typeof item.querySelector === 'function'
        ? item.querySelector('time.msg-s-message-group__timestamp') ||
          item.querySelector('time:not(.msg-s-message-list__time-heading)')
        : null;
    const isoAttr =
      timeEl && typeof timeEl.getAttribute === 'function' ? timeEl.getAttribute('datetime') || '' : '';
    const timeLabel = timeEl ? getText(timeEl) : '';
    const timeParts = [];
    if (currentDateHeading) timeParts.push(currentDateHeading);
    if (timeLabel && timeLabel.toLowerCase() !== currentDateHeading.toLowerCase()) {
      timeParts.push(timeLabel);
    }
    const relativeTimestamp = timeParts.join(' ').trim() || null;

    const bodyAnchors =
      bodyEl && typeof bodyEl.querySelectorAll === 'function'
        ? Array.from(bodyEl.querySelectorAll('a[href]'))
        : [];
    const mentions = [];
    for (const anchor of bodyAnchors) {
      const target = extractLinkedInProfileInfo(anchor);
      if (!target) continue;
      const mentionText = getText(anchor) || target.vanityName || '';
      if (!mentionText) continue;
      mentions.push({
        externalId: `${msgExternalId}:${target.externalId}`,
        namespace: 'linkedin:mention',
        mentionText,
        isExplicitLink: true,
        targetIdentityExternalId: target.externalId,
        targetIdentityNamespace: target.namespace,
        targetUrl: target.profileUrl,
        targetIdentity: target,
      });
    }

    messages.push({
      externalId: msgExternalId,
      namespace: msgNamespace,
      hasNativeId: Boolean(msgUrn),
      type: 'direct_message',
      content: bodyText,
      authorExternalId: currentSender ? currentSender.externalId : null,
      authorNamespace: currentSender ? currentSender.namespace : 'linkedin:id',
      authorDisplayName: currentSender ? currentSender.displayName : null,
      createdAt: isoAttr || decodedUrn?.createdAt || null,
      relativeTimestamp,
      mentions,
    });
  }

  let scopedBodyHtml = activeThread.outerHTML || '';
  if (typeof activeThread.cloneNode === 'function') {
    const clone = activeThread.cloneNode(true);
    if (typeof clone.querySelectorAll === 'function') {
      const forms = clone.querySelectorAll('form.msg-form');
      for (let i = 0; i < forms.length; i += 1) {
        forms[i].remove();
      }
    }
    scopedBodyHtml = clone.outerHTML || scopedBodyHtml;
  }
  const scopedHtml = [
    '<!DOCTYPE html>',
    `<html data-kass-capture-scope="linkedin-conversation" data-thread-id="${escapeAttr(threadId)}" data-source-url="${escapeAttr(window.location.href)}">`,
    '<head>',
    '<meta charset="utf-8">',
    `<title>${escapeText(conversationTitle || 'LinkedIn Conversation')}</title>`,
    '</head>',
    '<body>',
    scopedBodyHtml,
    '</body>',
    '</html>',
  ].join('\n');

  const elementCount =
    typeof activeThread.querySelectorAll === 'function'
      ? activeThread.querySelectorAll('*').length
      : 1;

  return {
    found: true,
    url: window.location.href,
    title: conversationTitle || document.title || 'LinkedIn Conversation',
    capturedAt: new Date().toISOString(),
    doctype: '<!DOCTYPE html>',
    html: scopedHtml,
    characterSet: document.characterSet || 'UTF-8',
    contentType: 'text/html',
    referrer: document.referrer || '',
    captureScope: 'linkedin-conversation',
    conversation: {
      externalId: threadId,
      namespace: threadNamespace,
      hasNativeId: Boolean(containerUrn || urlThreadId || threadId !== 'active-thread'),
      subject: conversationTitle || null,
      threadUrn: containerUrn || null,
      viewerProfileId,
      participants: Array.from(participantMap.values()),
      messages,
    },
    viewport: {
      width: window.innerWidth,
      height: window.innerHeight,
    },
    stats: {
      elementCount,
      textLength: getText(activeThread).length,
      serializedChars: scopedHtml.length,
      messageCount: messages.length,
    },
  };
}
