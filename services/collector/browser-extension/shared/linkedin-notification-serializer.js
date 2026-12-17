/**
 * Self-contained LinkedIn notifications & highlighted-post serializers and URL/DOM classifier
 * executed via chrome.scripting.executeScript.
 * Exported serializer functions must remain completely self-contained (no outer module references).
 */

export function classifyLinkedInUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl) return 'dom';
  try {
    const parsed = new URL(rawUrl);
    const host = (parsed.hostname || '').toLowerCase();
    const isLinkedIn = host === 'linkedin.com' || host.endsWith('.linkedin.com');
    if (!isLinkedIn) return 'dom';
    const path = (parsed.pathname || '/').toLowerCase();
    if (path === '/messaging' || path.startsWith('/messaging/')) {
      return 'conversation';
    }
    if (path === '/notifications' || path.startsWith('/notifications/')) {
      return 'notifications';
    }
    if (
      parsed.searchParams.has('highlightedUpdateUrn') ||
      path.startsWith('/feed/update/') ||
      path.startsWith('/posts/') ||
      path.startsWith('/pulse/')
    ) {
      return 'post';
    }
    return 'linkedin-dom';
  } catch {
    return 'dom';
  }
}

export function serializeLinkedInNotificationsPage() {
  function getText(el) {
    if (!el) return '';
    return String(el.innerText ?? el.textContent ?? '').trim();
  }

  function escapeAttr(value) {
    return String(value || '')
      .replace(/&/g, '&amp;')
      .replace(/"/g, '&quot;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  function isNativeMemberId(segment) {
    return /^ACoAA[A-Za-z0-9_-]{10,}$/.test(String(segment || ''));
  }

  function cleanSlug(value) {
    return String(value || '')
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9._-]+/g, '-')
      .replace(/^-+|-+$/g, '')
      .slice(0, 64);
  }

  function extractActivityUrn(value) {
    if (!value) return null;
    let decoded = String(value);
    try {
      decoded = decodeURIComponent(decoded);
    } catch {
      // Keep raw string
    }
    const urnMatch = /(urn:li:(?:activity|ugcPost|share|fsd_update|groupPost|comment):(?:\([^)]+\)|\d+))/i.exec(
      decoded
    );
    if (urnMatch) {
      const urn = urnMatch[1];
      if (/^urn:li:activity:/i.test(urn)) {
        return `urn:li:activity:${urn.split(':')[3]}`;
      }
      return urn;
    }
    const slugMatch = /-(activity|ugcPost|share)-(\d+)(?:-[a-z0-9]+)?\/?(?:$|[?#])/i.exec(decoded);
    if (slugMatch) {
      const kind = slugMatch[1].toLowerCase() === 'ugcpost' ? 'ugcPost' : slugMatch[1].toLowerCase();
      return `urn:li:${kind}:${slugMatch[2]}`;
    }
    return null;
  }

  function extractThreadIdFromUrl(rawUrl) {
    if (!rawUrl) return null;
    const match = /\/messaging\/thread\/([^/?#]+)/i.exec(String(rawUrl));
    if (!match) return null;
    let raw = match[1];
    try {
      raw = decodeURIComponent(raw);
    } catch {
      // ignore
    }
    const uuidMatch = /^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i.exec(raw);
    if (uuidMatch) return uuidMatch[1].toLowerCase();
    if (raw.startsWith('2-') && typeof atob === 'function') {
      try {
        const b64 = raw.slice(2);
        const decoded = atob(b64 + '='.repeat((4 - (b64.length % 4)) % 4));
        const inner = /^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:_\d+)?$/i.exec(
          decoded.trim()
        );
        if (inner) return inner[1].toLowerCase();
      } catch {
        // ignore
      }
    }
    return raw;
  }

  function normalizeProfileHref(rawHref) {
    if (!rawHref) return null;
    let resolved = String(rawHref).trim();
    try {
      resolved = new URL(resolved, window.location.origin).href;
    } catch {
      return null;
    }
    const match = /(?:linkedin\.com)?\/(in|company)\/([^/?#]+)/i.exec(resolved);
    if (!match) return null;
    const kind = match[1].toLowerCase();
    let slug = match[2];
    try {
      slug = decodeURIComponent(slug);
    } catch {
      // ignore
    }
    slug = slug.replace(/^\/+|\/+$/g, '');
    if (!slug) return null;
    return {
      identityType: kind === 'company' ? 'organization' : 'person',
      slug,
      vanityName: isNativeMemberId(slug) ? null : slug,
      nativeProfileId: isNativeMemberId(slug) ? slug : null,
      profileUrl: `https://www.linkedin.com/${kind}/${slug}`,
    };
  }

  function resolveAbsHref(rawHref) {
    if (!rawHref) return '';
    try {
      const u = new URL(String(rawHref), window.location.origin);
      return u.href;
    } catch {
      return String(rawHref);
    }
  }

  function discoverViewerIdentity() {
    let viewerProfileId = null;
    let vanityName = null;
    let displayName = null;

    const codeNodes = document.querySelectorAll('code');
    for (let i = 0; i < codeNodes.length; i += 1) {
      const text = codeNodes[i].textContent || '';
      const urnMatch = /urn:li:fsd_profile:(ACoAA[A-Za-z0-9_-]{10,})/.exec(text);
      if (urnMatch) {
        viewerProfileId = urnMatch[1];
        break;
      }
    }

    const navMeImgs = document.querySelectorAll('img[alt*="Photo of"], button[aria-label*="Me"]');
    for (let i = 0; i < navMeImgs.length; i += 1) {
      const label = navMeImgs[i].getAttribute?.('aria-label') || navMeImgs[i].getAttribute?.('alt') || '';
      if (label && !displayName) {
        const cleaned = label.replace(/\s+Me$/i, '').replace(/^Photo of\s+/i, '').trim();
        if (cleaned) displayName = cleaned;
      }
    }

    const meLinks = document.querySelectorAll('a[href*="/in/"]');
    for (let i = 0; i < meLinks.length; i += 1) {
      const rect = meLinks[i].getBoundingClientRect ? meLinks[i].getBoundingClientRect() : null;
      if (rect && rect.top < 240) {
        const prof = normalizeProfileHref(meLinks[i].getAttribute('href'));
        if (prof && prof.identityType === 'person') {
          vanityName = prof.vanityName;
          if (!viewerProfileId && prof.nativeProfileId) viewerProfileId = prof.nativeProfileId;
          break;
        }
      }
    }

    return {
      externalId: viewerProfileId || vanityName || 'me',
      namespace: viewerProfileId ? 'linkedin:id' : 'linkedin:vanity',
      viewerProfileId: viewerProfileId || null,
      vanityName: vanityName || null,
      displayName: displayName || null,
    };
  }

  function classifyNotificationType(summaryLower, targetUrl) {
    if (/highlightedUpdateType=MENTIONED_YOU/i.test(targetUrl || '') || /\bmentioned you\b|\btagged you\b/.test(summaryLower)) {
      return 'mention';
    }
    if (/\bsent you a message\b|\/messaging\/thread\//i.test(`${summaryLower} ${targetUrl || ''}`)) {
      return 'message';
    }
    if (/\breplied to\b|\bcommented on\b/.test(summaryLower)) {
      return 'comment';
    }
    if (/\breposted\b|\bshared\b/.test(summaryLower)) {
      return 'repost';
    }
    if (/\breacted\b|\bliked\b|\bcelebrates\b|\bloves\b/.test(summaryLower)) {
      return 'reaction';
    }
    if (/\baccepted your invitation\b|\bconnection\b|\bcongratulate\b/.test(summaryLower)) {
      return 'connection';
    }
    return 'notification';
  }

  function extractRelativeTime(text) {
    const m = /(?:^|\s|•|·)(\d+\s*(?:m|min|mins|h|hr|hrs|d|w|mo|mos|y|yr|yrs)|just now)(?=\s|$|[•·])/i.exec(
      text || ''
    );
    return m ? m[1].replace(/\s+/g, '') : null;
  }

  function buildNotificationExternalId(nativeUrn, notificationType, relatedExtId, targetUrl, actorExtId, actorName, summary) {
    if (nativeUrn) {
      const m = /(urn:li:(?:fsd_)?notification:(?:\([^)]+\)|[A-Za-z0-9_:-]+))/i.exec(nativeUrn);
      if (m) return m[1];
    }
    const normType = cleanSlug(notificationType).replace(/-/g, '_') || 'notification';
    const objectKey = extractActivityUrn(relatedExtId) || extractActivityUrn(targetUrl);
    const threadId = !objectKey ? extractThreadIdFromUrl(targetUrl) : null;
    const finalObjKey = objectKey || (threadId ? `thread:${threadId}` : '');
    const actorSlug = cleanSlug(actorExtId || actorName) || 'unknown';
    if (finalObjKey) {
      return `notif:${normType}:${finalObjKey}:actor:${actorSlug}`;
    }
    if (targetUrl) {
      try {
        const u = new URL(targetUrl);
        return `notif:${normType}:path:${cleanSlug(u.pathname)}:${actorSlug}`;
      } catch {
        // ignore
      }
    }
    const core = cleanSlug(
      String(summary || '')
        .replace(/unread notification\.?/gi, '')
        .replace(/\b\d+\s+(?:reactions?|comments?|reposts?)\b/gi, '')
    );
    return `notif:${normType}:text:${core || 'empty'}`;
  }

  const root =
    document.querySelector('main, [role="main"]') ||
    document.querySelector('.nt-card-list') ||
    document.body;

  const anchorCandidates = root ? root.querySelectorAll('a[href]') : [];
  const cardSeen = new Set();
  const notifications = [];

  function buildNotificationRecord(card, linkHref) {
    const cardText = getText(card).replace(/\s+/g, ' ');
    if (!cardText || cardText.length < 10) return null;

    const rect = card.getBoundingClientRect ? card.getBoundingClientRect() : null;
    if (rect && (rect.height < 24 || rect.height > 650 || rect.top < 200)) return null;

    const href = resolveAbsHref(linkHref || card.querySelector?.('a[href]')?.getAttribute?.('href') || '');
    const attrUrn =
      extractActivityUrn(card.getAttribute?.('data-urn')) ||
      extractActivityUrn(card.getAttribute?.('data-id')) ||
      extractActivityUrn(card.getAttribute?.('componentkey')) ||
      extractActivityUrn(card.getAttribute?.('data-view-tracking-scope'));
    const activityUrn = extractActivityUrn(href) || attrUrn;
    const threadId = extractThreadIdFromUrl(href);

    let nativeUrn =
      card.getAttribute?.('data-urn') ||
      card.getAttribute?.('data-notification-id') ||
      null;
    if (nativeUrn && !/notification/i.test(nativeUrn)) {
      nativeUrn = null;
    }

    let actorInfo = null;
    const profileLinks = card.querySelectorAll ? card.querySelectorAll('a[href*="/in/"], a[href*="/company/"]') : [];
    for (let j = 0; j < profileLinks.length; j += 1) {
      const parsedProf = normalizeProfileHref(profileLinks[j].getAttribute('href'));
      if (parsedProf) {
        const ariaLabel = String(profileLinks[j].getAttribute?.('aria-label') || '')
          .replace(/^view\s+company:\s*/i, '')
          .replace(/^view\s+/i, '')
          .replace(/['’]s\s+profile$/i, '')
          .trim();
        actorInfo = {
          ...parsedProf,
          displayName: getText(profileLinks[j]) || ariaLabel || parsedProf.vanityName || null,
        };
        break;
      }
    }

    if (!actorInfo) {
      const actorMatch = /^(?:Unread notification\.?\s*)?(?:More options\s*)?([A-ZÀ-ÖØ-Þ][^\n•·]{1,65}?)\s+(?:mentioned you|tagged you|sent you a message|replied to|commented on|reposted|shared|reacted|liked|accepted)/i.exec(
        cardText
      );
      if (actorMatch) {
        const actorName = actorMatch[1].trim();
        actorInfo = {
          identityType: 'person',
          slug: cleanSlug(actorName),
          vanityName: null,
          nativeProfileId: null,
          profileUrl: null,
          displayName: actorName,
        };
      }
    }

    if (!actorInfo && card.querySelectorAll) {
      const imgOrLabel = card.querySelectorAll('img[alt], [aria-label]');
      for (let j = 0; j < imgOrLabel.length; j += 1) {
        const raw = String(
          imgOrLabel[j].getAttribute?.('alt') || imgOrLabel[j].getAttribute?.('aria-label') || ''
        ).trim();
        if (!raw || /more options|mark as read|notification|unread/i.test(raw)) continue;
        const cleanedActor = raw
          .replace(/^photo\s+of\s+/i, '')
          .replace(/^view\s+/i, '')
          .replace(/['’]s\s+(?:profile|photo).*$/i, '')
          .trim();
        if (cleanedActor && cleanedActor.length >= 2 && cleanedActor.length <= 70) {
          actorInfo = {
            identityType: 'person',
            slug: cleanSlug(cleanedActor),
            vanityName: null,
            nativeProfileId: null,
            profileUrl: null,
            displayName: cleanedActor,
          };
          break;
        }
      }
    }

    const notifType = classifyNotificationType(cardText.toLowerCase(), href);
    const isUnread =
      /\bunread notification\b/i.test(cardText) ||
      Boolean(card.className && /unread/i.test(String(card.className))) ||
      Boolean(card.querySelector?.('.nt-card__unread-indicator, [aria-label*="Unread" i]'));
    const relatedObjectExternalId = activityUrn || threadId || null;
    const externalId = buildNotificationExternalId(
      nativeUrn,
      notifType,
      relatedObjectExternalId,
      href,
      actorInfo?.slug || actorInfo?.nativeProfileId || null,
      actorInfo?.displayName || null,
      cardText
    );

    return {
      externalId,
      namespace: 'linkedin:notification',
      nativeUrn,
      notificationType: notifType,
      summary: cardText,
      targetUrl: href || null,
      relatedObjectType: relatedObjectExternalId ? 'Conversation' : null,
      relatedObjectExternalId,
      isRead: !isUnread,
      relativeTimestamp: extractRelativeTime(cardText),
      actor: actorInfo
        ? {
            externalId: actorInfo.nativeProfileId || actorInfo.slug || actorInfo.displayName,
            namespace: actorInfo.nativeProfileId ? 'linkedin:id' : 'linkedin:vanity',
            identityType: actorInfo.identityType || 'person',
            nativeProfileId: actorInfo.nativeProfileId,
            vanityName: actorInfo.vanityName,
            profileUrl: actorInfo.profileUrl,
            displayName: actorInfo.displayName,
          }
        : null,
    };
  }

  for (let i = 0; i < anchorCandidates.length; i += 1) {
    const link = anchorCandidates[i];
    const href = resolveAbsHref(link.getAttribute('href'));
    if (!href) continue;
    const activityUrn = extractActivityUrn(href);
    const threadId = extractThreadIdFromUrl(href);
    const isNotifTarget =
      Boolean(activityUrn) ||
      Boolean(threadId) ||
      /highlightedUpdateUrn=|\/feed\/update\/|\/posts\/|\/pulse\//i.test(href);
    if (!isNotifTarget) continue;

    const card =
      (typeof link.closest === 'function' &&
        (link.closest('article, [data-urn], [data-notification-id], .nt-card, section > div, li, [role="listitem"]') ||
          link.parentElement?.parentElement)) ||
      link;

    if (!card || cardSeen.has(card)) continue;
    const rec = buildNotificationRecord(card, href);
    if (rec) {
      cardSeen.add(card);
      notifications.push(rec);
    }
  }

  if (notifications.length === 0 && root && typeof root.querySelectorAll === 'function') {
    const sduiCards = root.querySelectorAll(
      '[data-view-name*="notification"], [role="listitem"], article, .nt-card'
    );
    const notifPhraseRe =
      /\b(?:mentioned you|tagged you|sent you a message|replied to|commented on|reposted|shared|reacted|liked|accepted your invitation|congratulate)\b/i;
    for (let i = 0; i < sduiCards.length; i += 1) {
      const card = sduiCards[i];
      if (!card || cardSeen.has(card)) continue;
      const text = getText(card);
      if (!notifPhraseRe.test(text)) continue;
      const rec = buildNotificationRecord(card, '');
      if (rec) {
        cardSeen.add(card);
        notifications.push(rec);
      }
    }
  }

  const viewer = discoverViewerIdentity();
  const rootHtml = root ? root.outerHTML : document.body ? document.body.innerHTML : '';
  const html = `<!DOCTYPE html><html lang="en" data-kass-capture-scope="linkedin-notifications" data-kass-url="${escapeAttr(window.location.href)}"><head><meta charset="utf-8"><title>${escapeAttr(document.title || 'Notifications | LinkedIn')}</title></head><body>${rootHtml}</body></html>`;

  return {
    found: true,
    captureScope: 'linkedin-notifications',
    resourceType: 'notifications',
    url: window.location.href,
    title: document.title || 'Notifications | LinkedIn',
    capturedAt: new Date().toISOString(),
    doctype: '<!DOCTYPE html>',
    html,
    characterSet: document.characterSet || 'UTF-8',
    contentType: document.contentType || 'text/html',
    referrer: document.referrer || '',
    viewer,
    notifications,
    stats: {
      serializedChars: html.length,
      notificationCount: notifications.length,
      elementCount: document.querySelectorAll('*').length,
    },
  };
}

export function serializeLinkedInPostPage() {
  function getText(el) {
    if (!el) return '';
    return String(el.innerText ?? el.textContent ?? '').trim();
  }

  function escapeAttr(value) {
    return String(value || '')
      .replace(/&/g, '&amp;')
      .replace(/"/g, '&quot;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  function isNativeMemberId(segment) {
    return /^ACoAA[A-Za-z0-9_-]{10,}$/.test(String(segment || ''));
  }

  function extractActivityUrn(value) {
    if (!value) return null;
    let decoded = String(value);
    try {
      decoded = decodeURIComponent(decoded);
    } catch {
      // ignore
    }
    const urnMatch = /(urn:li:(?:activity|ugcPost|share|fsd_update|groupPost):(?:\([^)]+\)|\d+))/i.exec(
      decoded
    );
    if (urnMatch) {
      const urn = urnMatch[1];
      if (/^urn:li:activity:/i.test(urn)) {
        return `urn:li:activity:${urn.split(':')[3]}`;
      }
      return urn;
    }
    const slugMatch = /-(activity|ugcPost|share)-(\d+)(?:-[a-z0-9]+)?\/?(?:$|[?#])/i.exec(decoded);
    if (slugMatch) {
      const kind = slugMatch[1].toLowerCase() === 'ugcpost' ? 'ugcPost' : slugMatch[1].toLowerCase();
      return `urn:li:${kind}:${slugMatch[2]}`;
    }
    return null;
  }

  function normalizeProfileHref(rawHref) {
    if (!rawHref) return null;
    let resolved = String(rawHref).trim();
    try {
      resolved = new URL(resolved, window.location.origin).href;
    } catch {
      return null;
    }
    const match = /(?:linkedin\.com)?\/(in|company)\/([^/?#]+)/i.exec(resolved);
    if (!match) return null;
    const kind = match[1].toLowerCase();
    let slug = match[2];
    try {
      slug = decodeURIComponent(slug);
    } catch {
      // ignore
    }
    slug = slug.replace(/^\/+|\/+$/g, '');
    if (!slug) return null;
    return {
      externalId: slug,
      namespace: isNativeMemberId(slug) ? 'linkedin:id' : 'linkedin:vanity',
      identityType: kind === 'company' ? 'organization' : 'person',
      nativeProfileId: isNativeMemberId(slug) ? slug : null,
      vanityName: isNativeMemberId(slug) ? null : slug,
      profileUrl: `https://www.linkedin.com/${kind}/${slug}`,
    };
  }

  function extractRelativeTime(text) {
    const m = /\b(\d+\s*(?:m|min|mins|h|hr|hrs|d|w|mo|mos|y|yr|yrs)|just now)\b/i.exec(text || '');
    return m ? m[1].replace(/\s+/g, '') : null;
  }

  const COMMENT_CONTAINER_SELECTOR =
    '.comments-comments-list, .comments-comment-item, [data-view-name*="comment-item"], [data-view-name*="comment-list"], article[data-id*="comment"]';
  const COMMENTARY_BODY_SELECTOR =
    '.update-components-text, .feed-shared-update-v2__description, .feed-shared-text, [data-test-id="main-feed-activity-card__commentary"], [data-view-name="feed-commentary"], [data-testid="expandable-text-box"]';
  const ACTOR_HEADER_SELECTOR =
    '[data-view-name="feed-actor"], .update-components-actor, .feed-shared-actor, header';

  function cleanDisplayName(rawName, ariaLabel, imgAlt, fallbackSlug) {
    let candidate = String(rawName || '')
      .split('\n')
      .map((s) => s.trim())
      .find(Boolean) || '';
    candidate = candidate
      .replace(/\s*[•·]\s*(?:\d+(?:st|nd|rd|th)\+?|following|follow)\b.*$/i, '')
      .replace(/\s+(?:Verified|Author)\s*$/i, '')
      .trim();
    if (/^view\b/i.test(candidate) || /^[•·\d]+(?:st|nd|rd|th)\+?$/i.test(candidate)) {
      candidate = '';
    }
    if (!candidate && ariaLabel) {
      candidate = String(ariaLabel)
        .replace(/^view\s+company:\s*/i, '')
        .replace(/^view\s+/i, '')
        .replace(/['’]s\s+(?:profile|graphic\s+link|photo)\b.*$/i, '')
        .trim();
    }
    if (!candidate && imgAlt) {
      candidate = String(imgAlt)
        .replace(/^view\s+/i, '')
        .replace(/^photo\s+of\s+/i, '')
        .replace(/['’]s\s+(?:profile|photo)\b.*$/i, '')
        .trim();
    }
    return candidate || fallbackSlug || null;
  }

  function extractMentionsFromContainer(container, authorProfileUrl, allowAuthorSelfMention = false) {
    const mentions = [];
    const seen = new Set();
    if (!container || typeof container.querySelectorAll !== 'function') return mentions;
    const links = container.querySelectorAll('a[href*="/in/"], a[href*="/company/"]');
    for (let i = 0; i < links.length; i += 1) {
      const a = links[i];
      const prof = normalizeProfileHref(a.getAttribute('href'));
      if (!prof) continue;
      if (a.closest?.(`${ACTOR_HEADER_SELECTOR}, .comments-comment-meta`)) {
        continue;
      }
      // Do not treat post/comment header author link as an @mention
      if (authorProfileUrl && prof.profileUrl === authorProfileUrl) {
        const textVal = getText(a);
        const inCommentary = Boolean(a.closest?.(`${COMMENTARY_BODY_SELECTOR}, p`));
        if (!textVal || !allowAuthorSelfMention || !inCommentary) {
          continue;
        }
      }
      const rawText = getText(a).replace(/\s+/g, ' ').trim();
      const ariaClean = String(a.getAttribute?.('aria-label') || '')
        .replace(/^view\s+company:\s*/i, '')
        .replace(/^view\s+/i, '')
        .replace(/['’]s\s+profile$/i, '')
        .trim();
      const mentionText = rawText || ariaClean;
      if (!mentionText) continue;
      const dedupeKey = `${prof.profileUrl}|${mentionText}`;
      if (seen.has(dedupeKey)) continue;
      seen.add(dedupeKey);
      mentions.push({
        mentionText,
        targetUrl: prof.profileUrl,
        targetExternalId: prof.externalId,
        targetNamespace: prof.namespace,
        identityType: prof.identityType,
        vanityName: prof.vanityName,
        nativeProfileId: prof.nativeProfileId,
        displayName: mentionText.replace(/^@/, ''),
        isExplicitLink: true,
      });
    }
    return mentions;
  }

  const targetActivityUrn = extractActivityUrn(window.location.href);
  const mainRoot = document.querySelector('main, [role="main"]') || document.body;
  const CARD_SELECTOR =
    '[data-view-name="feed-full-update"], [role="listitem"], article, .feed-shared-update-v2, .occludable-update';

  function matchesTargetId(el, numericId, fullUrn) {
    if (!el) return false;
    for (const attr of ['data-urn', 'data-id', 'componentkey', 'data-view-tracking-scope']) {
      const val = el.getAttribute?.(attr);
      if (val && ((fullUrn && val.includes(fullUrn)) || (numericId && val.includes(numericId)))) {
        return true;
      }
    }
    return Boolean(numericId && typeof el.querySelector === 'function' && el.querySelector(`[href*="${numericId}"]`));
  }

  function isInnermostCard(el) {
    if (!el || typeof el.querySelectorAll !== 'function') return true;
    const nested = el.querySelectorAll(CARD_SELECTOR);
    for (let i = 0; i < nested.length; i += 1) {
      if (nested[i] !== el && !nested[i].closest?.(COMMENT_CONTAINER_SELECTOR)) {
        return false;
      }
    }
    return true;
  }

  // Pick ONLY the target/highlighted post container so unrelated feed items below are ignored
  let postEl = null;
  if (targetActivityUrn && mainRoot) {
    postEl =
      mainRoot.querySelector(`[data-urn="${targetActivityUrn}"], [data-id="${targetActivityUrn}"]`) ||
      mainRoot.querySelector(`[data-urn*="${targetActivityUrn}"]`);
    if (!postEl) {
      const sduiCandidates = mainRoot.querySelectorAll(CARD_SELECTOR);
      const numericId = targetActivityUrn.split(':').pop();
      for (let i = 0; i < sduiCandidates.length; i += 1) {
        const el = sduiCandidates[i];
        if (el.closest?.(COMMENT_CONTAINER_SELECTOR)) continue;
        if (!isInnermostCard(el)) continue;
        if (matchesTargetId(el, numericId, targetActivityUrn)) {
          postEl = el;
          break;
        }
      }
    }
  }
  if (!postEl && mainRoot) {
    const candidates = mainRoot.querySelectorAll(CARD_SELECTOR);
    let best = null;
    let bestTop = Infinity;
    for (let i = 0; i < candidates.length; i += 1) {
      const el = candidates[i];
      if (el.closest?.(COMMENT_CONTAINER_SELECTOR)) continue;
      if (!isInnermostCard(el)) continue;
      const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
      if (rect && (rect.height < 60 || rect.width < 250 || rect.bottom < 100)) continue;
      const hasProfileOrBody =
        Boolean(el.querySelector?.('a[href*="/in/"], a[href*="/company/"]')) ||
        getText(el).length >= 25;
      if (!hasProfileOrBody) continue;
      const top = rect ? rect.top : i;
      if (top >= -120 && top < bestTop) {
        bestTop = top;
        best = el;
      }
    }
    postEl = best || mainRoot;
  }

  if (!postEl) {
    return { found: false, reason: 'No LinkedIn post container found in the current view.' };
  }

  const resolvedActivityUrn =
    targetActivityUrn ||
    extractActivityUrn(postEl.getAttribute?.('data-urn')) ||
    extractActivityUrn(postEl.getAttribute?.('data-id')) ||
    `post:${window.location.pathname.replace(/[^a-zA-Z0-9_-]+/g, '-').replace(/^-+|-+$/g, '')}`;

  // Identify post author from header / actor links (outside comments & commentary body, NOT skipping <p>!)
  const actorContainer = postEl.querySelector?.(ACTOR_HEADER_SELECTOR) || null;
  const authorSearchRoot = actorContainer || postEl;
  const authorLinks = authorSearchRoot.querySelectorAll
    ? authorSearchRoot.querySelectorAll('a[href*="/in/"], a[href*="/company/"]')
    : [];
  const headerCandidates = [];
  for (let i = 0; i < authorLinks.length; i += 1) {
    const a = authorLinks[i];
    if (a.closest?.(`${COMMENT_CONTAINER_SELECTOR}, ${COMMENTARY_BODY_SELECTOR}`)) {
      continue;
    }
    const prof = normalizeProfileHref(a.getAttribute('href'));
    if (!prof) continue;
    const rawName = getText(a);
    const aria = a.getAttribute?.('aria-label') || '';
    const imgAlt = a.querySelector?.('img')?.getAttribute?.('alt') || '';
    const parentText = getText(a.parentElement || null);
    const isSocialActivityLine =
      !actorContainer &&
      headerCandidates.length === 0 &&
      /\b(?:likes?|loves?|celebrates?|supports?|reposted|commented on)\s+(?:this|that)\b/i.test(parentText);
    const name = cleanDisplayName(rawName, aria, imgAlt, prof.vanityName || prof.externalId);
    const hasHumanName = Boolean(cleanDisplayName(rawName, aria, imgAlt, ''));
    headerCandidates.push({ prof, name, hasHumanName, isSocialActivityLine });
  }
  const primaryPool = headerCandidates.filter((c) => !c.isSocialActivityLine);
  const chosenList = primaryPool.length > 0 ? primaryPool : headerCandidates;
  let postAuthor = null;
  if (chosenList.length > 0) {
    const first = chosenList[0];
    const matchingWithText = chosenList.find(
      (c) => c.prof.profileUrl === first.prof.profileUrl && c.hasHumanName
    );
    const chosen = matchingWithText || first;
    postAuthor = {
      ...chosen.prof,
      displayName: chosen.name,
    };
  }

  // Extract main post body (cloning and stripping comment subtree + actor header so mentions/body stay clean)
  const cloneForBody = typeof postEl.cloneNode === 'function' ? postEl.cloneNode(true) : postEl;
  const commentContainersInClone = cloneForBody.querySelectorAll
    ? cloneForBody.querySelectorAll('.comments-comments-list, .comments-comment-item, [data-view-name*="comment"]')
    : [];
  for (let i = 0; i < commentContainersInClone.length; i += 1) {
    commentContainersInClone[i].remove?.();
  }

  const explicitBodyEl = cloneForBody.querySelector?.(COMMENTARY_BODY_SELECTOR) || null;
  let bodyEl = explicitBodyEl;
  if (!bodyEl) {
    // Fallback for SDUI posts without explicit commentary selector: strip actor header & action bar in clone
    const noiseEls = cloneForBody.querySelectorAll
      ? cloneForBody.querySelectorAll(
          `${ACTOR_HEADER_SELECTOR}, .social-details-social-counts, .feed-shared-social-action-bar, [data-view-name*="social"]`
        )
      : [];
    for (let i = 0; i < noiseEls.length; i += 1) {
      noiseEls[i].remove?.();
    }
    bodyEl = cloneForBody;
  }
  const postText = getText(bodyEl);
  const postRelTime = extractRelativeTime(
    getText(postEl.querySelector?.(`${ACTOR_HEADER_SELECTOR}, time`) || postEl)
  );
  const postMentions = extractMentionsFromContainer(
    bodyEl,
    postAuthor?.profileUrl || null,
    Boolean(explicitBodyEl)
  );

  // Extract comments separately; ONLY post author + comment authors become participants
  const participantsByExtId = new Map();
  if (postAuthor) {
    participantsByExtId.set(postAuthor.externalId, postAuthor);
  }

  const messages = [
    {
      externalId: `${resolvedActivityUrn}:post`,
      namespace: 'linkedin:post',
      type: 'feed_post',
      content: postText,
      authorExternalId: postAuthor?.externalId || null,
      authorNamespace: postAuthor?.namespace || 'linkedin:vanity',
      authorDisplayName: postAuthor?.displayName || null,
      authorProfileUrl: postAuthor?.profileUrl || null,
      authorIdentityType: postAuthor?.identityType || 'person',
      activityUrn: resolvedActivityUrn,
      postSlugUrl: window.location.href,
      relativeTimestamp: postRelTime,
      mentions: postMentions,
    },
  ];

  const commentEls = postEl.querySelectorAll
    ? postEl.querySelectorAll(
        '.comments-comment-item, article[data-id*="comment"], [data-urn*="urn:li:comment:"], [data-view-name*="comment-item"], [data-test-id*="comment"]'
      )
    : [];
  for (let i = 0; i < commentEls.length; i += 1) {
    const cEl = commentEls[i];
    const commentUrn =
      cEl.getAttribute?.('data-urn') ||
      cEl.getAttribute?.('data-id') ||
      `${resolvedActivityUrn}:comment:${i + 1}`;
    let cAuthor = null;
    const cLinks = cEl.querySelectorAll ? cEl.querySelectorAll('a[href*="/in/"], a[href*="/company/"]') : [];
    for (let j = 0; j < cLinks.length; j += 1) {
      if (cLinks[j].closest?.(`.comments-comment-item__main-content, ${COMMENTARY_BODY_SELECTOR}`)) continue;
      const prof = normalizeProfileHref(cLinks[j].getAttribute('href'));
      if (prof) {
        cAuthor = {
          ...prof,
          displayName: cleanDisplayName(
            getText(cLinks[j]),
            cLinks[j].getAttribute?.('aria-label') || '',
            cLinks[j].querySelector?.('img')?.getAttribute?.('alt') || '',
            prof.vanityName || prof.externalId
          ),
        };
        break;
      }
    }
    if (cAuthor && !participantsByExtId.has(cAuthor.externalId)) {
      participantsByExtId.set(cAuthor.externalId, cAuthor);
    }
    const cBodyEl =
      cEl.querySelector?.('.comments-comment-item__main-content, .update-components-text, [data-testid="expandable-text-box"], p') || cEl;
    const cContent = getText(cBodyEl);
    if (!cContent) continue;
    const cMentions = extractMentionsFromContainer(cBodyEl, cAuthor?.profileUrl || null, true);
    messages.push({
      externalId: commentUrn,
      namespace: 'linkedin:comment',
      type: 'comment',
      parentExternalId: `${resolvedActivityUrn}:post`,
      content: cContent,
      authorExternalId: cAuthor?.externalId || null,
      authorNamespace: cAuthor?.namespace || 'linkedin:vanity',
      authorDisplayName: cAuthor?.displayName || null,
      authorProfileUrl: cAuthor?.profileUrl || null,
      authorIdentityType: cAuthor?.identityType || 'person',
      activityUrn: resolvedActivityUrn,
      relativeTimestamp: extractRelativeTime(getText(cEl)),
      mentions: cMentions,
    });
  }

  const scopedHtml = `<!DOCTYPE html><html lang="en" data-kass-capture-scope="linkedin-post" data-activity-urn="${escapeAttr(resolvedActivityUrn)}"><head><meta charset="utf-8"><title>${escapeAttr(document.title || 'LinkedIn Post')}</title></head><body><main data-activity-urn="${escapeAttr(resolvedActivityUrn)}">${postEl.outerHTML || ''}</main></body></html>`;

  const subjectPrefix = postAuthor?.displayName ? `${postAuthor.displayName}: ` : '';
  const subjectText = postText ? `${subjectPrefix}${postText.slice(0, 90)}` : document.title || resolvedActivityUrn;

  return {
    found: true,
    captureScope: 'linkedin-post',
    resourceType: 'post',
    url: window.location.href,
    title: document.title || 'LinkedIn Post',
    capturedAt: new Date().toISOString(),
    doctype: '<!DOCTYPE html>',
    html: scopedHtml,
    characterSet: document.characterSet || 'UTF-8',
    contentType: document.contentType || 'text/html',
    referrer: document.referrer || '',
    conversation: {
      externalId: resolvedActivityUrn,
      namespace: 'linkedin:post',
      conversationType: 'feed_post',
      subject: subjectText,
      sourceUrl: window.location.href,
      activityUrn: resolvedActivityUrn,
      hasNativeId: Boolean(targetActivityUrn || /^urn:li:/i.test(resolvedActivityUrn)),
      participants: Array.from(participantsByExtId.values()),
      messages,
    },
    stats: {
      serializedChars: scopedHtml.length,
      messageCount: messages.length,
      participantCount: participantsByExtId.size,
      mentionCount: messages.reduce((sum, m) => sum + (m.mentions?.length || 0), 0),
      elementCount: postEl.querySelectorAll ? postEl.querySelectorAll('*').length : 0,
    },
  };
}
