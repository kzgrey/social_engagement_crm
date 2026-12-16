/**
 * Registry of page-contextual menu options.
 * Each option declares when it is relevant to the currently viewed page
 * and how it describes itself for that page context.
 */
function formatEndpointHost(settings) {
  let endpointHost = settings?.endpointUrl || 'configured endpoint';
  try {
    const parsed = new URL(settings.endpointUrl);
    endpointHost = parsed.host + parsed.pathname;
  } catch {
    // Keep raw string fallback
  }
  return endpointHost;
}

export const MENU_OPTIONS = [
  {
    id: 'capture',
    label: 'Capture',
    action: 'capture-dom',
    contextMenuTitle: 'Capture DOM to Endpoint',
    isPrimary: true,
    isRelevant(pageContext) {
      return Boolean(pageContext && pageContext.isCapturable);
    },
    getDescription(pageContext, settings) {
      const host = pageContext.hostname || 'current page';
      const nodes =
        typeof pageContext.elementCount === 'number'
          ? `${pageContext.elementCount.toLocaleString()} nodes`
          : 'full DOM';
      return `Serialize ${nodes} from ${host} and send to ${formatEndpointHost(settings)}`;
    },
    getBadges(pageContext) {
      const badges = ['DOM'];
      if (pageContext.hasArticle) badges.push('Article');
      if (pageContext.formCount > 0) {
        badges.push(`${pageContext.formCount} ${pageContext.formCount === 1 ? 'Form' : 'Forms'}`);
      }
      if (pageContext.tableCount > 0) {
        badges.push(`${pageContext.tableCount} ${pageContext.tableCount === 1 ? 'Table' : 'Tables'}`);
      }
      if (pageContext.hasSelection) badges.push('Selection');
      return badges;
    },
  },
  {
    id: 'capture-linkedin-conversation',
    label: 'Capture LinkedIn Conversation',
    action: 'capture-linkedin-conversation',
    contextMenuTitle: 'Capture LinkedIn Conversation',
    isPrimary: false,
    tagLabel: 'Thread',
    isRelevant(pageContext) {
      return Boolean(
        pageContext &&
          pageContext.isCapturable &&
          pageContext.isLinkedIn &&
          pageContext.hasLinkedInConversation
      );
    },
    getDescription(pageContext, settings) {
      const target = pageContext.linkedInConversationTitle
        ? `"${pageContext.linkedInConversationTitle}"`
        : 'active conversation';
      const countText =
        typeof pageContext.linkedInMessageCount === 'number' && pageContext.linkedInMessageCount > 0
          ? ` (${pageContext.linkedInMessageCount} visible message${pageContext.linkedInMessageCount === 1 ? '' : 's'})`
          : '';
      return `Capture only ${target}${countText} and send to ${formatEndpointHost(settings)}`;
    },
    getBadges(pageContext) {
      const badges = ['LinkedIn', 'Conversation'];
      if (
        typeof pageContext.linkedInMessageCount === 'number' &&
        pageContext.linkedInMessageCount > 0
      ) {
        badges.push(
          `${pageContext.linkedInMessageCount} ${pageContext.linkedInMessageCount === 1 ? 'Message' : 'Messages'}`
        );
      }
      return badges;
    },
  },
  {
    id: 'capture-linkedin-notifications',
    label: 'Capture LinkedIn Notifications',
    action: 'capture-linkedin-notifications',
    contextMenuTitle: 'Capture LinkedIn Notifications',
    isPrimary: false,
    tagLabel: 'Notifications',
    isRelevant(pageContext) {
      return Boolean(
        pageContext &&
          pageContext.isCapturable &&
          pageContext.isLinkedIn &&
          pageContext.hasLinkedInNotifications
      );
    },
    getDescription(_pageContext, settings) {
      return `Extract visible notifications & targets and send to ${formatEndpointHost(settings)}`;
    },
    getBadges() {
      return ['LinkedIn', 'Notifications'];
    },
  },
  {
    id: 'capture-linkedin-post',
    label: 'Capture LinkedIn Post & Mentions',
    action: 'capture-linkedin-post',
    contextMenuTitle: 'Capture LinkedIn Post',
    isPrimary: false,
    tagLabel: 'Post',
    isRelevant(pageContext) {
      return Boolean(
        pageContext &&
          pageContext.isCapturable &&
          pageContext.isLinkedIn &&
          pageContext.hasLinkedInPost
      );
    },
    getDescription(_pageContext, settings) {
      return `Capture highlighted post, comments, and @mentions and send to ${formatEndpointHost(settings)}`;
    },
    getBadges() {
      return ['LinkedIn', 'Post', 'Mentions'];
    },
  },
];

export function getRelevantMenuOptions(pageContext, settings) {
  return MENU_OPTIONS.filter((option) => option.isRelevant(pageContext)).map((option) => ({
    id: option.id,
    label: option.label,
    action: option.action,
    isPrimary: Boolean(option.isPrimary),
    tagLabel: option.tagLabel || (option.isPrimary ? 'DOM' : ''),
    description: option.getDescription(pageContext, settings),
    badges: option.getBadges(pageContext),
  }));
}
