/**
 * Registry of page-contextual menu options.
 * Each option declares when it is relevant to the currently viewed page
 * and how it describes itself for that page context.
 *
 * Initial option: "capture" (serialize DOM and send to configured webservice endpoint).
 * Additional page-relevant options can be appended to MENU_OPTIONS.
 */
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
      let endpointHost = settings?.endpointUrl || 'configured endpoint';
      try {
        endpointHost = new URL(settings.endpointUrl).host + new URL(settings.endpointUrl).pathname;
      } catch {
        // Keep raw string fallback
      }
      return `Serialize ${nodes} from ${host} and send to ${endpointHost}`;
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
];

export function getRelevantMenuOptions(pageContext, settings) {
  return MENU_OPTIONS.filter((option) => option.isRelevant(pageContext)).map((option) => ({
    id: option.id,
    label: option.label,
    action: option.action,
    isPrimary: Boolean(option.isPrimary),
    description: option.getDescription(pageContext, settings),
    badges: option.getBadges(pageContext),
  }));
}
