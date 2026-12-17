const state = {
  projectId: '',
  search: '',
  activeView: 'overview',
  overview: null,
  limit: 200,
  offsets: {},
  intentFilter: '',
};

const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
const schemaColors = {
  canonical: { fill: '#1e3354', stroke: '#60a5fa' },
  enrichment: { fill: '#133a2c', stroke: '#34d399' },
  ingestor: { fill: '#3d2c12', stroke: '#fbbf24' },
};

const el = (tag, attrs = {}, children = []) => {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null) continue;
    if (k === 'className') node.className = v;
    else if (k === 'textContent') node.textContent = String(v);
    else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2).toLowerCase(), v);
    else node.setAttribute(k, String(v));
  }
  for (const child of Array.isArray(children) ? children : [children]) {
    if (child === null || child === undefined || child === false) continue;
    node.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
};

const svgEl = (tag, attrs = {}, children = []) => {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null) node.setAttribute(k, String(v));
  }
  for (const child of Array.isArray(children) ? children : [children]) {
    if (child === null || child === undefined || child === false) continue;
    node.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
};

function showError(message) {
  const banner = document.getElementById('error-banner');
  const text = document.getElementById('error-banner-text');
  if (banner && text) {
    text.textContent = message;
    banner.hidden = false;
  }
}

function clearError() {
  const banner = document.getElementById('error-banner');
  const text = document.getElementById('error-banner-text');
  if (text) text.textContent = '';
  if (banner) banner.hidden = true;
}

document.getElementById('error-banner-close').addEventListener('click', clearError);

async function apiGet(path, params = {}) {
  const url = new URL(path, window.location.origin);
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== '') url.searchParams.set(k, String(v));
  }
  const resp = await fetch(url);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}

function fmtDate(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

function makeBadge(text, cls = '') {
  return el('span', { className: `badge ${cls}`.trim(), textContent: text });
}

function buildSortableTable({ id, caption, columns, rows, onRowClick }) {
  const wrapper = el('div', {
    className: 'table-wrapper',
    role: 'region',
    tabindex: '0',
    'aria-labelledby': `${id}-caption`,
  });
  const table = el('table', { id });
  table.appendChild(el('caption', { id: `${id}-caption`, textContent: `${caption} (showing ${rows.length})` }));

  const thead = el('thead');
  const headRow = el('tr');
  for (const col of columns) {
    const th = el('th', { scope: 'col', 'data-type': col.type || 'text' });
    if (col.sortable === false) {
      th.textContent = col.label;
    } else {
      const btn = el('button', {
        type: 'button',
        commandfor: id,
        command: '--sort',
        'aria-description': 'Sortable',
        textContent: col.label,
      });
      th.appendChild(btn);
    }
    headRow.appendChild(th);
  }
  thead.appendChild(headRow);
  table.appendChild(thead);

  const tbody = el('tbody');
  for (const row of rows) {
    const tr = el('tr', onRowClick ? { className: 'clickable-row', tabindex: '0' } : {});
    if (onRowClick) {
      tr.addEventListener('click', (e) => {
        if (e.target.closest('a, button')) return;
        onRowClick(row);
      });
      tr.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onRowClick(row);
        }
      });
    }
    for (const col of columns) {
      const rawVal = col.sortValue ? col.sortValue(row) : row[col.key];
      const td = el('td', {
        'data-label': col.label,
        'data-value': rawVal ?? '',
      });
      const rendered = col.render ? col.render(row) : (row[col.key] ?? '—');
      if (Array.isArray(rendered)) {
        rendered.forEach((item) => {
          if (item === null || item === undefined || item === false) return;
          td.appendChild(item instanceof Node ? item : document.createTextNode(String(item)));
        });
      } else if (rendered instanceof Node) {
        td.appendChild(rendered);
      } else {
        td.textContent = rendered === null || rendered === undefined ? '—' : String(rendered);
      }
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);

  const sortBy = (button) => {
    const th = button.closest('th');
    const dir = th.getAttribute('aria-sort') === 'ascending' ? 'descending' : 'ascending';
    for (const h of table.tHead.rows[0].cells) h.removeAttribute('aria-sort');
    th.setAttribute('aria-sort', dir);
    const factor = dir === 'ascending' ? 1 : -1;
    const type = th.dataset.type || 'text';
    const colIndex = th.cellIndex;
    const sorted = [...tbody.rows].sort((a, b) => {
      const va = a.cells[colIndex].dataset.value ?? a.cells[colIndex].textContent.trim();
      const vb = b.cells[colIndex].dataset.value ?? b.cells[colIndex].textContent.trim();
      if (type === 'number') return factor * ((Number(va) || 0) - (Number(vb) || 0));
      return factor * collator.compare(va, vb);
    });
    const moveRows = () => {
      for (const r of sorted) {
        if (typeof tbody.moveBefore === 'function') tbody.moveBefore(r, null);
        else tbody.appendChild(r);
      }
    };
    if (typeof table.startViewTransition === 'function') table.startViewTransition(moveRows);
    else moveRows();
    const status = document.getElementById('table-status');
    if (status) status.textContent = `Sorted by ${button.textContent.trim()}, ${dir}, ${sorted.length} rows`;
  };

  table.addEventListener('command', (event) => {
    if (event.command === '--sort' && event.source) sortBy(event.source);
  });
  if (!('commandForElement' in HTMLButtonElement.prototype)) {
    for (const btn of table.tHead.querySelectorAll('button[command="--sort"]')) {
      btn.addEventListener('click', () => sortBy(btn));
    }
  }

  wrapper.appendChild(table);
  return wrapper;
}

function renderSchemaGraph(graph) {
  const svg = document.getElementById('schema-graph');
  svg.replaceChildren();
  const byId = new Map(graph.nodes.map((n) => [n.id, n]));
  const W = 195;
  const H = 56;

  const defs = svgEl('defs', {}, [
    svgEl('marker', { id: 'arrow', viewBox: '0 0 10 10', refX: 8, refY: 5, markerWidth: 6, markerHeight: 6, orient: 'auto-start-reverse' }, [
      svgEl('path', { d: 'M 0 1 L 10 5 L 0 9 z', fill: '#7a8ca6' }),
    ]),
  ]);
  svg.appendChild(defs);

  for (const edge of graph.edges) {
    const a = byId.get(edge.from);
    const b = byId.get(edge.to);
    if (!a || !b) continue;
    const x1 = a.x + W / 2;
    const y1 = a.y + H / 2;
    const x2 = b.x + W / 2;
    const y2 = b.y + H / 2;
    svg.appendChild(svgEl('line', {
      x1, y1, x2, y2,
      stroke: '#7a8ca6',
      'stroke-width': 1.4,
      'stroke-opacity': 0.55,
      'marker-end': 'url(#arrow)',
    }));
  }

  const targetTabMap = {
    'canonical.projects': 'overview',
    'canonical.people': 'people',
    'canonical.platform_identities': 'identities',
    'canonical.platform_connections': 'identities',
    'canonical.conversations': 'conversations',
    'canonical.conversation_participants': 'conversations',
    'canonical.messages': 'conversations',
    'canonical.mentions': 'mentions',
    'canonical.notifications': 'notifications',
    'enrichment.intents': 'conversations',
    'enrichment.conversation_intents': 'conversations',
    'enrichment.conversation_assessments': 'conversations',
    'enrichment.notification_intents': 'notifications',
    'enrichment.events': 'events',
    'ingestor.capture_files': 'events',
  };

  for (const node of graph.nodes) {
    const palette = schemaColors[node.schema] || schemaColors.canonical;
    const g = svgEl('g', { class: 'schema-node', transform: `translate(${node.x},${node.y})` });
    g.appendChild(svgEl('rect', {
      width: W, height: H, rx: 8,
      fill: palette.fill, stroke: palette.stroke, 'stroke-width': 1.5,
    }));
    g.appendChild(svgEl('text', { x: 10, y: 20, fill: '#f3f6fb', 'font-size': 12, 'font-weight': 700 }, node.label));
    g.appendChild(svgEl('text', { x: 10, y: 36, fill: '#b4c2d6', 'font-size': 10 }, node.id));
    g.appendChild(svgEl('text', { x: W - 10, y: 22, 'text-anchor': 'end', fill: palette.stroke, 'font-size': 13, 'font-weight': 700 }, String(node.rowCount)));
    const targetTab = targetTabMap[node.id];
    if (targetTab) {
      g.addEventListener('click', () => activateTab(targetTab));
    }
    svg.appendChild(g);
  }
}

function renderEgoGraph(graph) {
  if (!graph || !graph.nodes || graph.nodes.length === 0) return null;
  const nodes = graph.nodes;
  const width = 880;
  const center = nodes[0];
  const others = nodes.slice(1);
  const height = Math.max(240, Math.min(460, 110 + Math.ceil(others.length / 2) * 58));

  const positions = new Map([[center.id, { x: width / 2, y: height / 2 }]]);
  const rx = 310;
  const ry = Math.max(85, height / 2 - 40);
  others.forEach((n, i) => {
    const angle = (2 * Math.PI * i) / Math.max(1, others.length) - Math.PI / 2;
    positions.set(n.id, {
      x: width / 2 + rx * Math.cos(angle),
      y: height / 2 + ry * Math.sin(angle),
    });
  });

  const kindColor = {
    person: '#2563eb',
    identity: '#0891b2',
    conversation: '#7c3aed',
    notification: '#d97706',
    intent: '#059669',
  };

  const svg = svgEl('svg', { class: 'ego-svg', viewBox: `0 0 ${width} ${height}` });
  for (const edge of graph.edges || []) {
    const p1 = positions.get(edge.from);
    const p2 = positions.get(edge.to);
    if (!p1 || !p2) continue;
    svg.appendChild(svgEl('line', {
      x1: p1.x, y1: p1.y, x2: p2.x, y2: p2.y,
      stroke: '#8a99ad', 'stroke-width': 1.4, 'stroke-opacity': 0.65,
    }));
    svg.appendChild(svgEl('text', {
      x: (p1.x + p2.x) / 2, y: (p1.y + p2.y) / 2 - 4,
      'text-anchor': 'middle', fill: '#94a3b8', 'font-size': 10,
    }, edge.label));
  }

  for (const node of nodes) {
    const pos = positions.get(node.id);
    const g = svgEl('g', { class: 'ego-node', transform: `translate(${pos.x - 95},${pos.y - 20})` });
    g.appendChild(svgEl('rect', {
      width: 190, height: 40, rx: 7,
      fill: '#182232', stroke: kindColor[node.kind] || '#64748b', 'stroke-width': 1.8,
    }));
    const label = (node.label || '').slice(0, 26);
    g.appendChild(svgEl('text', { x: 95, y: 17, 'text-anchor': 'middle', fill: '#f8fafc', 'font-size': 11, 'font-weight': 600 }, label));
    g.appendChild(svgEl('text', { x: 95, y: 31, 'text-anchor': 'middle', fill: '#cbd5e1', 'font-size': 9.5 }, node.sublabel || node.kind));
    g.addEventListener('click', () => {
      if (node.kind === 'person') openPersonInspector(node.entityId);
      else if (node.kind === 'identity') openIdentityInspector(node.entityId);
      else if (node.kind === 'conversation') openConversationInspector(node.entityId);
      else if (node.kind === 'notification') openNotificationInspector(node.entityId);
    });
    svg.appendChild(g);
  }
  return svg;
}

const dialog = document.getElementById('inspector-dialog');
document.getElementById('inspector-close').addEventListener('click', () => dialog.close());
if (!('closedBy' in HTMLDialogElement.prototype)) {
  dialog.addEventListener('click', (event) => {
    if (event.target !== dialog) return;
    const rect = dialog.getBoundingClientRect();
    const inside = rect.top <= event.clientY && event.clientY <= rect.top + rect.height &&
      rect.left <= event.clientX && event.clientX <= rect.left + rect.width;
    if (!inside) dialog.close();
  });
}

function showInspector(kind, title, sections) {
  document.getElementById('inspector-kind').textContent = kind;
  document.getElementById('inspector-title').textContent = title;
  const body = document.getElementById('inspector-body');
  body.replaceChildren(...sections.filter(Boolean));
  if (!dialog.open) dialog.showModal();
}

async function openPersonInspector(personId) {
  const data = await apiGet(`/api/people/${encodeURIComponent(personId)}`);
  const { person, identities, conversations, mentions, notifications, graph } = data;
  const graphSec = el('div', { className: 'detail-section' }, [
    el('h3', { textContent: 'Entity Relationship Graph (click any node to pivot)' }),
    renderEgoGraph(graph),
  ]);
  const idSec = el('div', { className: 'detail-section' }, [
    el('h3', { textContent: `Platform Identities (${identities.length})` }),
    ...identities.map((i) => el('div', {}, [
      makeBadge(i.identity_type),
      document.createTextNode(`${i.display_name || i.vanity_name || i.id} `),
      i.profile_url ? el('a', { href: i.profile_url, target: '_blank', rel: 'noopener noreferrer', textContent: i.profile_url }) : null,
    ])),
  ]);
  const convSec = el('div', { className: 'detail-section' }, [
    el('h3', { textContent: `Participated Conversations (${conversations.length})` }),
    ...(conversations.length === 0
      ? [el('p', { className: 'muted', textContent: 'None' })]
      : conversations.map((c) => el('div', {}, [
          makeBadge(c.conversation_type, 'badge-canonical'),
          el('button', {
            type: 'button',
            className: 'link-btn',
            textContent: c.subject || c.id,
            onClick: () => openConversationInspector(c.id),
          }),
        ]))),
  ]);
  const mentionSec = el('div', { className: 'detail-section' }, [
    el('h3', { textContent: `@Mentions (${mentions.length})` }),
    ...(mentions.length === 0
      ? [el('p', { className: 'muted', textContent: 'None' })]
      : mentions.map((m) => el('div', { className: 'message-card' }, [
          el('div', {}, [
            makeBadge(m.conversation_type || 'message'),
            el('button', {
              type: 'button',
              className: 'link-btn',
              textContent: m.conversation_subject || m.conversation_id || m.message_id,
              onClick: () => m.conversation_id && openConversationInspector(m.conversation_id),
            }),
          ]),
          el('p', { className: 'muted', textContent: m.content_preview || m.mention_text }),
        ]))),
  ]);
  const notifSec = el('div', { className: 'detail-section' }, [
    el('h3', { textContent: `Notifications (${notifications.length})` }),
    ...(notifications.length === 0
      ? [el('p', { className: 'muted', textContent: 'None' })]
      : notifications.map((n) => el('div', {}, [
          makeBadge(n.role),
          makeBadge(n.type, 'badge-ingestor'),
          el('button', {
            type: 'button',
            className: 'link-btn',
            textContent: n.summary || n.id,
            onClick: () => openNotificationInspector(n.id),
          }),
        ]))),
  ]);
  showInspector('Person', `${person.name} (${person.project_id})`, [graphSec, idSec, convSec, mentionSec, notifSec]);
}

async function openIdentityInspector(identityId) {
  const data = await apiGet(`/api/identities/${encodeURIComponent(identityId)}`);
  const { identity, mentions } = data;
  if (identity.person_id) {
    return openPersonInspector(identity.person_id);
  }
  const infoSec = el('div', { className: 'detail-section' }, [
    el('h3', { textContent: 'Identity Metadata' }),
    el('div', {}, [makeBadge(identity.identity_type), document.createTextNode(identity.display_name || identity.vanity_name || identity.id)]),
    identity.profile_url ? el('p', {}, [el('a', { href: identity.profile_url, target: '_blank', rel: 'noopener noreferrer', textContent: identity.profile_url })]) : null,
  ]);
  const mSec = el('div', { className: 'detail-section' }, [
    el('h3', { textContent: `Referenced in @Mentions (${mentions.length})` }),
    ...mentions.map((m) => el('div', {}, [
      el('button', {
        type: 'button',
        className: 'link-btn',
        textContent: m.conversation_subject || m.content_preview || m.id,
        onClick: () => m.conversation_id && openConversationInspector(m.conversation_id),
      }),
    ])),
  ]);
  showInspector('PlatformIdentity', identity.display_name || identity.vanity_name || identity.id, [infoSec, mSec]);
}

async function openConversationInspector(convId) {
  const data = await apiGet(`/api/conversations/${encodeURIComponent(convId)}`);
  const { conversation, participants, messages, mentions, notifications, intents, assessment, events, replySuggestions, graph } = data;
  const mentionsByMsg = new Map();
  for (const mn of mentions) {
    const arr = mentionsByMsg.get(mn.message_id) || [];
    arr.push(mn);
    mentionsByMsg.set(mn.message_id, arr);
  }

  const graphSec = el('div', { className: 'detail-section' }, [
    el('h3', { textContent: 'Conversation Relationship Graph' }),
    renderEgoGraph(graph),
  ]);
  const partSec = el('div', { className: 'detail-section' }, [
    el('h3', { textContent: `Participants (Contributors Only: ${participants.length})` }),
    ...participants.map((p) => el('span', { style: 'margin-inline-end: 0.75rem;' }, [
      el('button', {
        type: 'button',
        className: 'link-btn',
        textContent: p.person_name || p.display_name || p.vanity_name || p.identity_id,
        onClick: () => p.person_id ? openPersonInspector(p.person_id) : openIdentityInspector(p.identity_id),
      }),
      p.is_account_owner ? makeBadge('owner', 'badge-canonical') : null,
    ])),
  ]);
  const enrichSec = el('div', { className: 'detail-section' }, [
    el('h3', { textContent: 'Enrichment (Intents, Spam & Action State)' }),
    el('div', {}, intents.length
      ? intents.map((ci) => el('div', {}, [
          makeBadge(ci.intent_id, 'badge-enrichment'),
          makeBadge(ci.assignment_source),
          ci.llm_description ? el('span', { className: 'muted', textContent: ` — ${ci.llm_description}` }) : null,
        ]))
      : [el('span', { className: 'muted', textContent: 'No intents assigned yet.' })]),
    assessment ? el('p', {
      className: 'muted',
      textContent: `Spam: ${assessment.is_spam ? 'YES' : 'No'} | Action: ${assessment.action_owner} / ${assessment.action_status}${assessment.action_summary ? ` — ${assessment.action_summary}` : ''}`,
    }) : null,
    events.length ? el('div', {}, [
      el('strong', { textContent: 'Events: ' }),
      ...events.map((ev) => makeBadge(ev.name, 'badge-ingestor')),
    ]) : null,
    replySuggestions.length ? el('div', { className: 'message-card' }, [
      el('strong', { textContent: 'Suggested Reply Draft: ' }),
      el('p', { textContent: replySuggestions[0].draft_text }),
    ]) : null,
  ]);
  const msgSec = el('div', { className: 'detail-section' }, [
    el('h3', { textContent: `Messages & Comments (${messages.length})` }),
    ...messages.map((m) => {
      const mMentions = mentionsByMsg.get(m.id) || [];
      return el('div', { className: `message-card${m.parent_message_id ? ' message-reply' : ''}` }, [
        el('div', {}, [
          makeBadge(m.type),
          el('strong', { textContent: m.author_name || 'Unknown' }),
          el('span', { className: 'muted', textContent: ` • ${m.relative_timestamp || fmtDate(m.created_at)}` }),
        ]),
        el('p', { textContent: m.content }),
        mMentions.length ? el('div', {}, [
          el('span', { className: 'muted', textContent: '@Mentions: ' }),
          ...mMentions.map((mn) => el('button', {
            type: 'button',
            className: 'link-btn',
            style: 'margin-inline-end: 0.6rem;',
            textContent: `@${mn.mentioned_name || mn.mention_text} (${mn.mentioned_identity_type || 'unknown'})`,
            onClick: () => mn.mentioned_person_id ? openPersonInspector(mn.mentioned_person_id) : (mn.mentioned_identity_id && openIdentityInspector(mn.mentioned_identity_id)),
          })),
        ]) : null,
      ]);
    }),
  ]);
  const notifSec = notifications.length ? el('div', { className: 'detail-section' }, [
    el('h3', { textContent: `Linked Notifications (${notifications.length})` }),
    ...notifications.map((n) => el('div', {}, [
      makeBadge(n.type, 'badge-ingestor'),
      el('button', {
        type: 'button',
        className: 'link-btn',
        textContent: n.summary || n.id,
        onClick: () => openNotificationInspector(n.id),
      }),
    ])),
  ]) : null;
  showInspector(conversation.conversation_type, conversation.subject || conversation.id, [graphSec, partSec, enrichSec, msgSec, notifSec]);
}

async function openNotificationInspector(notifId) {
  const data = await apiGet(`/api/notifications/${encodeURIComponent(notifId)}`);
  const { notification, intents, assessment, linkedConversation, graph } = data;
  const graphSec = el('div', { className: 'detail-section' }, [
    el('h3', { textContent: 'Notification & Target Relationship Graph' }),
    renderEgoGraph(graph),
  ]);
  const metaSec = el('div', { className: 'detail-section' }, [
    el('h3', { textContent: 'Notification Details' }),
    el('div', {}, [
      makeBadge(notification.type, 'badge-ingestor'),
      makeBadge(notification.read_at ? 'Read' : 'Unread', notification.read_at ? '' : 'badge-canonical'),
      notification.actor_name ? el('button', {
        type: 'button',
        className: 'link-btn',
        textContent: `Actor: ${notification.actor_name}`,
        onClick: () => notification.actor_person_id ? openPersonInspector(notification.actor_person_id) : openIdentityInspector(notification.actor_identity_id),
      }) : null,
    ]),
    el('p', { textContent: notification.summary || '(no summary)' }),
    notification.target_url ? el('p', {}, [el('a', { href: notification.target_url, target: '_blank', rel: 'noopener noreferrer', textContent: notification.target_url })]) : null,
    el('div', {}, intents.length
      ? intents.map((ni) => el('div', {}, [
          makeBadge(ni.intent_id, 'badge-enrichment'),
          makeBadge(ni.assignment_source),
          ni.llm_description ? el('span', { className: 'muted', textContent: ` — ${ni.llm_description}` }) : null,
        ]))
      : [el('span', { className: 'muted', textContent: 'No notification intents assigned yet.' })]),
    assessment ? el('p', {
      className: 'muted',
      textContent: `Spam: ${assessment.is_spam ? 'YES' : 'No'} | Action: ${assessment.action_owner} / ${assessment.action_status}${assessment.action_summary ? ` — ${assessment.action_summary}` : ''}`,
    }) : null,
  ]);
  const linkedSec = linkedConversation ? el('div', { className: 'detail-section' }, [
    el('h3', { textContent: 'Linked Target Post / Thread' }),
    el('button', {
      type: 'button',
      className: 'link-btn',
      textContent: `Open full conversation: ${linkedConversation.conversation.subject || linkedConversation.conversation.id}`,
      onClick: () => openConversationInspector(linkedConversation.conversation.id),
    }),
    ...(linkedConversation.messages || []).slice(0, 3).map((m) => el('div', { className: 'message-card' }, [
      el('strong', { textContent: `${m.author_name || 'Author'}: ` }),
      document.createTextNode(m.content),
    ])),
  ]) : null;
  showInspector('Notification', `${notification.type} — ${notification.actor_name || notification.id}`, [graphSec, metaSec, linkedSec]);
}

async function loadOverview() {
  clearError();
  const data = await apiGet('/api/overview', { project_id: state.projectId });
  state.overview = data;

  const projectSel = document.getElementById('project-select');
  const prevProj = projectSel.value;
  projectSel.replaceChildren(el('option', { value: '', textContent: 'All Projects' }));
  for (const p of data.projects || []) {
    projectSel.appendChild(el('option', { value: p.id, textContent: p.name || p.id }));
  }
  projectSel.value = prevProj;

  const c = data.counts || {};
  const kpis = [
    ['People', c.people],
    ['Identities', c.identities],
    ['DMs', c.directMessages],
    ['Feed Posts', c.feedPosts],
    ['Messages', c.messages],
    ['Mentions', c.mentions],
    ['Notifications', c.notifications],
    ['Open Owner Actions', c.openOwnerActions],
    ['Spam Flagged', c.spamFlagged],
  ];
  document.getElementById('kpi-strip').replaceChildren(
    ...kpis.map(([label, val]) => el('div', { className: 'kpi-card' }, [
      el('div', { className: 'kpi-value', textContent: Number(val || 0).toLocaleString() }),
      el('div', { className: 'kpi-label', textContent: label }),
    ]))
  );

  renderSchemaGraph(data.schemaGraph);

  const intentHost = document.getElementById('top-intents-list');
  const top = data.topIntents || [];
  const maxTotal = Math.max(1, ...top.map((t) => (t.conversation_count || 0) + (t.notification_count || 0)));
  intentHost.replaceChildren(
    ...(top.length === 0
      ? [el('p', { className: 'muted', textContent: 'No classified intents yet.' })]
      : top.map((t) => {
          const total = (t.conversation_count || 0) + (t.notification_count || 0);
          return el('button', {
            type: 'button',
            className: 'intent-bar-btn',
            onClick: () => {
              state.intentFilter = t.intent_id;
              state.offsets.conversations = 0;
              activateTab('conversations');
            },
          }, [
            el('div', { className: 'intent-bar-row' }, [
              el('div', { className: 'intent-bar-meta' }, [
                el('span', { textContent: t.intent_id }),
                el('span', { className: 'muted', textContent: `${t.conversation_count} conv / ${t.notification_count} notif` }),
              ]),
              el('div', { className: 'intent-bar-track' }, [
                el('div', { className: 'intent-bar-fill', style: `width: ${Math.round((total / maxTotal) * 100)}%` }),
              ]),
            ]),
          ]);
        }))
  );
}

function buildPaginationBar({ view, total, limit, offset, count }) {
  const start = count === 0 ? 0 : offset + 1;
  const end = offset + count;
  const hasPrev = offset > 0;
  const hasNext = offset + count < total;
  return el('div', { className: 'pagination-bar' }, [
    el('span', { textContent: `Showing ${start.toLocaleString()}–${end.toLocaleString()} of ${Number(total || 0).toLocaleString()}` }),
    el('div', { className: 'pagination-actions' }, [
      el('button', {
        type: 'button',
        className: 'btn-secondary',
        textContent: 'Previous',
        ...(hasPrev ? {} : { disabled: 'true' }),
        onClick: () => {
          state.offsets[view] = Math.max(0, offset - limit);
          runLoadActiveTab();
        },
      }),
      el('button', {
        type: 'button',
        className: 'btn-secondary',
        textContent: 'Next',
        ...(hasNext ? {} : { disabled: 'true' }),
        onClick: () => {
          state.offsets[view] = offset + limit;
          runLoadActiveTab();
        },
      }),
    ]),
  ]);
}

async function loadActiveTab() {
  clearError();
  const view = state.activeView;
  if (view === 'overview') return loadOverview();
  const limit = state.limit;
  const offset = state.offsets[view] || 0;

  if (view === 'people') {
    const res = await apiGet('/api/people', { project_id: state.projectId, q: state.search, limit, offset });
    document.getElementById('people-table-host').replaceChildren(
      buildSortableTable({
        id: 'people-table',
        caption: `Resolved People (${res.total ?? res.items.length} total)`,
        rows: res.items,
        onRowClick: (r) => openPersonInspector(r.id).catch((e) => showError(`Failed to load person: ${e.message}`)),
        columns: [
          { key: 'name', label: 'Name', render: (r) => [el('strong', { textContent: r.name }), r.is_account_owner ? makeBadge('owner', 'badge-canonical') : null] },
          { key: 'project_id', label: 'Project' },
          { key: 'identity_count', label: 'Identities', type: 'number' },
          { key: 'conversation_count', label: 'Conversations', type: 'number' },
          { key: 'mention_count', label: 'Mentions', type: 'number' },
          { key: 'notification_actor_count', label: 'Notifications', type: 'number' },
          { key: 'primary_profile_url', label: 'Profile URL', render: (r) => r.primary_profile_url ? el('a', { href: r.primary_profile_url, target: '_blank', rel: 'noopener noreferrer', textContent: r.primary_vanity_name || r.primary_profile_url }) : '—' },
        ],
      }),
      buildPaginationBar({ view, total: res.total ?? res.items.length, limit, offset, count: res.items.length })
    );
  } else if (view === 'identities') {
    const res = await apiGet('/api/identities', {
      project_id: state.projectId,
      identity_type: document.getElementById('identity-type-filter').value,
      q: state.search,
      limit,
      offset,
    });
    document.getElementById('identities-table-host').replaceChildren(
      buildSortableTable({
        id: 'identities-table',
        caption: `Platform Identities (${res.total ?? res.items.length} total)`,
        rows: res.items,
        onRowClick: (r) => openIdentityInspector(r.id).catch((e) => showError(`Failed to load identity: ${e.message}`)),
        columns: [
          { key: 'display_name', label: 'Display Name', render: (r) => r.display_name || r.vanity_name || r.id },
          { key: 'identity_type', label: 'Type', render: (r) => makeBadge(r.identity_type) },
          { key: 'person_name', label: 'Linked Person', render: (r) => r.person_name || 'Unresolved / Non-person' },
          { key: 'vanity_name', label: 'Vanity' },
          { key: 'project_id', label: 'Project' },
        ],
      }),
      buildPaginationBar({ view, total: res.total ?? res.items.length, limit, offset, count: res.items.length })
    );
  } else if (view === 'conversations') {
    const res = await apiGet('/api/conversations', {
      project_id: state.projectId,
      conversation_type: document.getElementById('conv-type-filter').value,
      has_messages: document.getElementById('conv-messages-filter').value,
      action_status: document.getElementById('conv-action-filter').value,
      spam: document.getElementById('conv-spam-filter').value,
      intent_id: state.intentFilter,
      q: state.search,
      limit,
      offset,
    });
    const host = document.getElementById('conversations-table-host');
    const nodes = [];
    if (state.intentFilter) {
      nodes.push(el('div', { className: 'panel-toolbar' }, [
        el('span', { className: 'filter-pill' }, [
          `Intent: ${state.intentFilter}`,
          el('button', {
            type: 'button',
            className: 'link-btn',
            textContent: '× clear',
            onClick: () => {
              state.intentFilter = '';
              state.offsets.conversations = 0;
              runLoadActiveTab();
            },
          }),
        ]),
      ]));
    }
    nodes.push(
      buildSortableTable({
        id: 'conversations-table',
        caption: `Conversations & Feed Posts (${res.total ?? res.items.length} total)`,
        rows: res.items,
        onRowClick: (r) => openConversationInspector(r.id).catch((e) => showError(`Failed to load conversation: ${e.message}`)),
        columns: [
          { key: 'subject', label: 'Subject', render: (r) => r.subject || r.id },
          { key: 'conversation_type', label: 'Channel', render: (r) => makeBadge(r.conversation_type, 'badge-canonical') },
          { key: 'message_count', label: 'Messages', type: 'number' },
          { key: 'intent_ids', label: 'Intents', sortable: false, render: (r) => (r.intent_ids || []).map((id) => makeBadge(id, 'badge-enrichment')) },
          { key: 'action_status', label: 'Action', render: (r) => r.action_status ? `${r.action_owner || 'none'} / ${r.action_status}` : '—' },
          { key: 'is_spam', label: 'Spam', render: (r) => r.is_spam ? makeBadge('SPAM', 'badge-spam') : 'No' },
          { key: 'latest_message_at', label: 'Latest Activity', sortValue: (r) => r.latest_message_at || r.updated_at || '', render: (r) => fmtDate(r.latest_message_at || r.updated_at) },
        ],
      }),
      buildPaginationBar({ view, total: res.total ?? res.items.length, limit, offset, count: res.items.length })
    );
    host.replaceChildren(...nodes);
  } else if (view === 'notifications') {
    const res = await apiGet('/api/notifications', {
      project_id: state.projectId,
      notification_type: document.getElementById('notif-type-filter').value,
      read_state: document.getElementById('notif-read-filter').value,
      q: state.search,
      limit,
      offset,
    });
    document.getElementById('notifications-table-host').replaceChildren(
      buildSortableTable({
        id: 'notifications-table',
        caption: `Notifications (${res.total ?? res.items.length} total)`,
        rows: res.items,
        onRowClick: (r) => openNotificationInspector(r.id).catch((e) => showError(`Failed to load notification: ${e.message}`)),
        columns: [
          { key: 'type', label: 'Type', render: (r) => makeBadge(r.type, 'badge-ingestor') },
          { key: 'actor_name', label: 'Actor', render: (r) => r.actor_name || '—' },
          { key: 'summary', label: 'Summary', render: (r) => (r.summary || '—').slice(0, 120) },
          { key: 'intent_ids', label: 'Intents', sortable: false, render: (r) => (r.intent_ids || []).map((id) => makeBadge(id, 'badge-enrichment')) },
          { key: 'read_at', label: 'State', render: (r) => r.read_at ? 'Read' : makeBadge('Unread', 'badge-canonical') },
          { key: 'created_at', label: 'Timestamp', render: (r) => r.relative_timestamp || fmtDate(r.created_at) },
        ],
      }),
      buildPaginationBar({ view, total: res.total ?? res.items.length, limit, offset, count: res.items.length })
    );
  } else if (view === 'mentions') {
    const res = await apiGet('/api/mentions', {
      project_id: state.projectId,
      identity_type: document.getElementById('mention-type-filter').value,
      q: state.search,
      limit,
      offset,
    });
    document.getElementById('mentions-table-host').replaceChildren(
      buildSortableTable({
        id: 'mentions-table',
        caption: `Explicit @Mentions (${res.total ?? res.items.length} total)`,
        rows: res.items,
        onRowClick: (r) => r.conversation_id && openConversationInspector(r.conversation_id).catch((e) => showError(`Failed to load conversation: ${e.message}`)),
        columns: [
          { key: 'mention_text', label: 'Mention Text' },
          { key: 'mentioned_identity_type', label: 'Target Type', render: (r) => makeBadge(r.mentioned_identity_type || 'unknown') },
          { key: 'mentioned_name', label: 'Resolved Entity' },
          { key: 'conversation_subject', label: 'Source Post / Thread', render: (r) => r.conversation_subject || r.conversation_id || '—' },
          { key: 'message_preview', label: 'Context Snippet' },
        ],
      }),
      buildPaginationBar({ view, total: res.total ?? res.items.length, limit, offset, count: res.items.length })
    );
  } else if (view === 'events') {
    const [{ items: evItems }, { items: capItems }] = await Promise.all([
      apiGet('/api/events', { project_id: state.projectId }),
      apiGet('/api/captures', { project_id: state.projectId }),
    ]);
    document.getElementById('events-table-host').replaceChildren(buildSortableTable({
      id: 'events-table',
      caption: 'Canonical Events',
      rows: evItems,
      columns: [
        { key: 'name', label: 'Event Name' },
        { key: 'organization', label: 'Organization', render: (r) => r.organization || '—' },
        { key: 'conversation_count', label: 'Conversations', type: 'number' },
        { key: 'aliases', label: 'Aliases', sortable: false, render: (r) => (r.aliases || []).join(', ') || '—' },
      ],
    }));
    document.getElementById('captures-table-host').replaceChildren(buildSortableTable({
      id: 'captures-table',
      caption: 'Recent Capture Files',
      rows: capItems,
      columns: [
        { key: 'relative_path', label: 'Capture Path' },
        { key: 'status', label: 'Status', render: (r) => makeBadge(r.status) },
        { key: 'updated_at', label: 'Updated', render: (r) => fmtDate(r.updated_at) },
      ],
    }));
  }
}

function runLoadOverview() {
  return loadOverview().catch((err) => {
    console.error('Failed to load overview:', err);
    showError(`Failed to load overview: ${err.message}`);
  });
}

function runLoadActiveTab() {
  return loadActiveTab().catch((err) => {
    console.error(`Failed to load tab "${state.activeView}":`, err);
    showError(`Failed to load ${state.activeView}: ${err.message}`);
  });
}

const tabs = [...document.querySelectorAll('[role="tab"]')];
const panels = [...document.querySelectorAll('[role="tabpanel"]')];

function activateTab(viewName) {
  state.activeView = viewName;
  for (const tab of tabs) {
    const active = tab.dataset.view === viewName;
    tab.setAttribute('aria-selected', active ? 'true' : 'false');
    tab.setAttribute('tabindex', active ? '0' : '-1');
  }
  for (const panel of panels) {
    const active = panel.id === `panel-${viewName}`;
    panel.hidden = !active;
    if (active) panel.setAttribute('tabindex', '0');
    else panel.removeAttribute('tabindex');
  }
  runLoadActiveTab();
}

for (const tab of tabs) {
  tab.addEventListener('click', () => activateTab(tab.dataset.view));
  tab.addEventListener('keydown', (e) => {
    const idx = tabs.indexOf(tab);
    if (e.key === 'ArrowRight') {
      e.preventDefault();
      const next = tabs[(idx + 1) % tabs.length];
      next.focus();
      activateTab(next.dataset.view);
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      const prev = tabs[(idx - 1 + tabs.length) % tabs.length];
      prev.focus();
      activateTab(prev.dataset.view);
    }
  });
}

document.getElementById('project-select').addEventListener('change', (e) => {
  state.projectId = e.target.value;
  state.offsets = {};
  runLoadOverview();
  if (state.activeView !== 'overview') runLoadActiveTab();
});

document.getElementById('page-size-select').addEventListener('change', (e) => {
  state.limit = Number(e.target.value) || 200;
  state.offsets = {};
  if (state.activeView !== 'overview') runLoadActiveTab();
});

let searchTimer = null;
document.getElementById('global-search').addEventListener('input', (e) => {
  state.search = e.target.value.trim();
  state.offsets[state.activeView] = 0;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => runLoadActiveTab(), 220);
});

document.getElementById('refresh-btn').addEventListener('click', () => {
  runLoadOverview();
  if (state.activeView !== 'overview') runLoadActiveTab();
});

for (const id of [
  'identity-type-filter',
  'conv-type-filter',
  'conv-messages-filter',
  'conv-action-filter',
  'conv-spam-filter',
  'notif-type-filter',
  'notif-read-filter',
  'mention-type-filter',
]) {
  document.getElementById(id).addEventListener('change', () => {
    state.offsets[state.activeView] = 0;
    runLoadActiveTab();
  });
}

const themeModes = ['', 'dark', 'light'];
let themeIdx = 0;
document.getElementById('theme-toggle').addEventListener('click', (e) => {
  themeIdx = (themeIdx + 1) % themeModes.length;
  const mode = themeModes[themeIdx];
  if (mode) document.documentElement.dataset.theme = mode;
  else delete document.documentElement.dataset.theme;
  e.currentTarget.textContent = `Theme: ${mode ? mode[0].toUpperCase() + mode.slice(1) : 'Auto'}`;
});

runLoadOverview();
