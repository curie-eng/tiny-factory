import { $, $$, ADMIN_TABS, S, baseBranch, brandIcon, btn, errorView, extLink, fetchJson,
  fmtCost, fmtTime, h, hideDiscardBar, icon, loadState, postAction, repoLink, setAlert, setIf, setSr, showToast, syncLive,
  syncTabSet, tabButton, tabPanel, updateChrome, updateDocTitle, updateNav } from './state.js';
import { renderInbox } from './inbox.js';
/* ---------- admin ---------- */

const loadJson = async (url, key) => {
  try {
    const { status, data } = await fetchJson(url); return status === 401 || status === 304 ? false : !!(S[key] = data);
  } catch { return false; }
};
export const loadSettings = () => loadJson('/api/settings', 'settings'); export const loadConfig = () => loadJson('/api/config', 'config');

const AUTO_MERGE_OPTS = [['off', 'Off'], ['shadow', 'Shadow only'], ['low', 'Low impact'], ['low_medium', 'Low and medium']];
const AUTO_MERGE_LABELS = Object.fromEntries(AUTO_MERGE_OPTS);
const roText = (v) => (v == null || v === '' ? 'Not set' : Array.isArray(v) ? (v.join(', ') || 'None') : String(v));
const onOff = (v) => (v ? 'On' : 'Off');
const adminHeader = (title, repo, note, actions = null, backFocus = null) =>
  h('div.thread-head-wrap.admin-head-wrap', h('header.thread-head.admin-head',
    h('a.back.admin-back', { href: '/', 'data-go': 'inbox', 'data-focus': backFocus }, icon('arrowLeft'), h('span', { text: 'Back' })),
    h('div.thread-head-main', h('div.thread-head-top', h('h1.thread-title', { text: title })),
      h('div.det-meta', title.toLowerCase() + ' / ', repoLink(repo, S.data?.code, 'det-meta-item det-meta-link'),
        h('span.sep', { text: '·' }), h('span', { text: note }))), actions));

export function renderConfig() {
  const cfg = S.config, old = $('#view'); if (!old?.parentNode) return;
  const grid = (pairs) => h('div.form-grid', pairs.map(([l, v, a]) => fixedField(l, v, a)));
  const view = cfg ? h('div.view.admin-view.config-view', { id: 'view', 'data-config-view': '' },
    adminHeader('Config', S.data?.repo || cfg.repo, 'Read-only view'),
    h('div.admin-wrap',
      h('p.config-ro-banner', { role: 'status', text: 'Read-only configuration. Ask an admin to change settings.' }),
      adminSection('Repository', 'Where work starts and where results land.', grid([
        ['Repo', roText(cfg.repo), { 'data-config-repo': '' }], ['Ticket source', roText(cfg.ticket_source)],
        ['Labels that start work', roText(cfg.labels)], ['Default model', roText(cfg.default_model)]])),
      adminSection('Limits', 'Spending, concurrency and timeout caps.', grid([
        ['Spending limit per ticket', cfg.spend_limit_usd != null ? '$' + cfg.spend_limit_usd : 'Not set'],
        ['Tickets at once', roText(cfg.max_concurrent)], ['Check timeout (seconds)', roText(cfg.check_timeout_s)],
        ['Step timeout (seconds)', roText(cfg.step_timeout_s)]]), 'limits-sec'),
      adminSection('Pull requests', 'Automation rules for pull requests.', grid([
        ['Auto-merge impact level', AUTO_MERGE_LABELS[cfg.auto_merge_level] || roText(cfg.auto_merge_level)],
        ['Request CI on publication', onOff(cfg.auto_ci)], ['Repair failed checks', onOff(cfg.repair_ci)],
        ['Resolve merge conflicts', onOff(cfg.repair_conflicts)]])),
      adminSection('Workflow', 'Steps loaded from tiny-factory.yaml in the repository.', wfBody(cfg), 'wf-sec')))
    : errorView('Config', 'Loading configuration…', 'Fetching read-only factory settings.', 'reload');
  old.replaceWith(view); $('.main-pane')?.classList.add('is-admin'); $('#app')?.classList.add('view-admin'); updateDocTitle();
}

function wfBody(set) {
  const steps = (Array.isArray(set.workflow_steps) ? set.workflow_steps : []).filter((s) => s && typeof s === 'object');
  const wfText = typeof set.workflow === 'string' ? set.workflow : '';
  const wfErr = typeof set.workflow_error === 'string' ? set.workflow_error.trim() : '';
  return [
    wfErr && h('p.wf-error', { role: 'alert', text: wfErr }),
    h('ol.wf-steps', { 'aria-label': 'Workflow steps' },
      ...steps.map((st, i) => h('li.wf-step', h('span.wf-step-num', { text: `${i + 1}.` }),
        h('span.wf-step-name', { text: st.name || st.key || '' }),
        ...(Array.isArray(st.labels) ? st.labels : []).map((label) => h('span.wf-tag', { text: label })),
        st.read_only && h('span.wf-tag', { text: 'read only' })))),
    h('div.wf-check-row', h('span.wf-step-num', { text: `${steps.length + 1}.` }),
      h('span.wf-step-name', { text: 'Check' }), h('span.wf-tag.wf-tag-factory', { text: 'run by the factory' })),
    wfText && h('details.wf-raw', h('summary', { text: 'tiny-factory.yaml' }), h('div.code-box', h('pre', { text: wfText })))];
}

const ADMIN_FIELDS = [
  { name: 'spend_limit_usd', label: 'Spending limit per ticket', prefix: '$', inputmode: 'decimal', hint: 'A run stops at this limit. It must be above zero.', num: true },
  { name: 'max_concurrent', label: 'Tickets at once', inputmode: 'numeric', hint: 'Other labelled tickets wait in the queue.', num: true },
  { name: 'check_timeout_s', label: 'Check timeout (seconds)', inputmode: 'numeric', hint: 'Setup and check commands stop after this many seconds (1-86400).', num: true },
  { name: 'step_timeout_s', label: 'Step timeout (seconds)', inputmode: 'numeric', hint: 'Each model step stops after this many seconds (1-86400).', num: true }
];
const ADMIN_SECS = [
  ['Limits', 'Spending, concurrency and timeout caps.', ['spend_limit_usd', 'max_concurrent', 'check_timeout_s', 'step_timeout_s']]
];
const ADMIN_ICONS = { Connections: 'link', Repository: 'repo', Repositories: 'repo', Limits: 'cost', 'Pull requests': 'prOpen', People: 'users', Analytics: 'steps' };
const fieldInput = (attrs) => h('input.in', { type: 'text', autocomplete: 'off', spellcheck: 'false', ...attrs });
const fixedField = (label, value, attrs = {}, hint = '', cls = '') => h('div.field' + cls,
  h('span.col-label', { text: label }), h('div.fixed-value', { ...attrs, text: value }), hint && h('p.hint', { text: hint }));
const adminSecHead = (title, desc, extra) => h('div.form-sec-head',
  h('h2.sec-label', icon(ADMIN_ICONS[title], 15), h('span', { text: title })), desc && h('p', { text: desc }), extra);
const adminSection = (title, desc, body, cls = '', attrs = {}, extra = null) =>
  h('section.form-sec' + (cls ? '.' + cls : ''), attrs, adminSecHead(title, desc, extra), body);
const copyText = (value) => navigator.clipboard.writeText(value)
  .then(() => showToast('Copied.'), () => window.prompt('Copy this value', value));
async function runAndReload(url, params, method, okMsg, errMsg, reload) {
  const res = await postAction(url, new URLSearchParams(params), method); if (!res?.ok) return showToast(res?.error || errMsg, 'error');
  showToast(okMsg); await reload();
  return res;
}
async function loadRows(url, key, listEl, emptyMsg, errMsg, renderRow) {
  try {
    const rows = (await fetchJson(url)).data?.[key] || []; const nodes = renderRow(rows);
    listEl.replaceChildren(...(nodes.length ? nodes : emptyMsg ? [h('p.hint', { text: emptyMsg })] : []));
  } catch { listEl.textContent = errMsg; }
}
export let labelPickerApi = null; let defaultModelDraft = false;

function buildLabelPicker() {
  const box = h('div.label-options', { role: 'group', 'aria-label': 'Labels that start work' });
  const empty = h('p.label-picker-empty', { role: 'status', hidden: true });
  const value = h('span.label-picker-value', { text: 'Loading labels…' }); const more = h('span.label-picker-more', { hidden: true });
  const toggle = h('summary.in.label-picker-toggle', h('span.sr-only', { text: 'Labels that start work' }), value, more, icon('chevronRight', 12));
  const panel = h('div.label-picker-panel', box, empty);
  const picker = h('details.label-picker', { 'data-label-picker': '', 'data-state': 'loading' }, toggle, panel);
  const sync = () => {
    const state = picker.dataset.state || 'loading'; empty.hidden = state !== 'empty' && state !== 'error';
    empty.textContent = { error: 'Labels unavailable. Reload to retry.', empty: 'No labels available.' }[state] || '';
    const selected = state === 'ready' ? $$('input[name="labels"]:checked', box).map((el) => el.value) : [];
    const label = { loading: 'Loading labels…', empty: 'No labels available', error: 'Labels unavailable' }[state];
    value.textContent = label || (selected.length ? selected.slice(0, 2).join(', ') : 'Select labels');
    more.hidden = state !== 'ready' || selected.length <= 2;
    more.textContent = more.hidden ? '' : `+${selected.length - 2}`;
  };
  const refresh = async () => {
    const oldSource = box.dataset.source, prior = new Map($$('input[name="labels"]', box).map((el) => [el.value, [el.checked, el.dataset.saved === 'true']]));
    delete box.dataset.source; picker.open = false; picker.dataset.state = 'loading'; box.replaceChildren(); sync();
    try {
      const { data } = await fetchJson('/api/labels'); if (!data?.labels) throw Error();
      box.dataset.source = data.source;
      box.replaceChildren(...data.labels.map((name) => {
        const saved = data.selected.includes(name), keep = oldSource === data.source && prior.get(name);
        const checked = keep && keep[0] !== keep[1] ? keep[0] : saved;
        return h('label.wf-check.label-option',
          h('input', { type: 'checkbox', name: 'labels', value: name, checked, form: 'settings-form', 'data-saved': String(saved) }), h('span', { text: name }));
      }));
      picker.dataset.state = data.labels.length ? 'ready' : 'empty';
    } catch { picker.dataset.state = 'error'; }
    sync();
  };
  box.addEventListener('change', (e) => {
    if (!e.target.matches('input[name="labels"]')) return; sync(); defaultModelDraft = false;
    const form = $('#settings-form'); if (form) clearSettingsErrors(form); setAdminDirty(true);
  });
  labelPickerApi = { reload: refresh }; refresh(); return picker;
}
const refreshStartLabels = () => labelPickerApi?.reload?.();

function adminField(f, value) {
  const id = 'f-' + f.name;
  return h('div.field', { class: f.wide ? 'wide' : null }, h('label', { for: id, text: f.label }),
    h('div.input-wrap', f.prefix && h('span.prefix', { text: f.prefix }),
      fieldInput({
        class: f.prefix ? 'has-prefix' : null, id, name: f.name,
        value: value == null ? '' : String(value), inputmode: f.inputmode || null,
        'aria-describedby': `${f.hint ? id + '-hint ' : ''}err-${f.name}`
      })), f.hint && h('p.hint', { id: id + '-hint', text: f.hint }),
    h('p.field-error', { id: 'err-' + f.name, 'data-err': f.name, hidden: true }));
}

export const personRow = (p, i) => h('div.person',
  fieldInput({
    value: p.github || '', placeholder: 'github-login', 'data-person': 'github',
    'aria-label': `GitHub login for person ${i + 1}`, 'aria-describedby': 'err-people'
  }),
  h('input', { type: 'hidden', value: p.chat || '', 'data-person': 'chat' }),
  btn('button.icon-btn.danger', { 'data-remove-person': '', 'aria-label': `Remove person ${i + 1}` }, icon('x')));

function workflowEditUrl(set) {
  const repo = String(set.repo || S.data?.repo || '').replace(/^\/+|\/+$/g, ''); if (!repo) return '';
  const path = repo.split('/').map(encodeURIComponent).join('/');
  const branch = encodeURIComponent(String(set.base_branch || baseBranch() || 'main').trim() || 'main');
  return S.data?.code === 'bitbucket' ? `https://bitbucket.org/${path}/src/${branch}/tiny-factory.yaml?mode=edit`
    : `https://github.com/${path}/edit/${branch}/tiny-factory.yaml`;
}
function buildWorkflowSection(set) {
  const editUrl = workflowEditUrl(set), codeName = S.data?.code === 'bitbucket' ? 'Bitbucket' : 'GitHub';
  return adminSection('Workflow', '', [
    h('p.hint.wf-help', { text: 'Steps come from tiny-factory.yaml in the repository. Setup, Check and timeout stay there too.' }),
    ...wfBody(set)], 'wf-sec', {},
    editUrl && extLink(editUrl, 'a.btn.sm.wf-edit-btn', icon('external', 14), h('span', { text: `Edit on ${codeName}` })));
}
function buildLessonsSection() {
  const lessonList = h('div.lessons-list', { 'data-lesson-list': '' }, 'Loading lessons…');
  const labelSelect = h('select.in', { 'data-lesson-label': '', 'aria-label': 'Label' });
  const labelStatus = h('p.hint', { role: 'status', 'data-lesson-label-status': '', hidden: true });
  const promoteSelected = btn('button.btn.sm.primary', { 'data-lesson-promote-selected': '' }, h('span', { text: 'Promote selected' }));
  promoteSelected.disabled = true; let lessons = [], repoRows = null;
  const primaryRepo = String(S.settings?.repo || S.data?.repo || '');
  const configuredLabels = () => (Array.isArray(S.settings?.labels) ? S.settings.labels : []);
  const labelsFor = (repo) => {
    if (!repo || repo.toLowerCase() === primaryRepo.toLowerCase()) return configuredLabels();
    const row = repoRows?.find((r) => String(r.repo || '').toLowerCase() === repo.toLowerCase());
    return row && Array.isArray(row.labels) && row.labels.length ? row.labels : row ? configuredLabels() : [];
  };
  const syncSelection = () => {
    const selected = $$('[data-lesson-select]:checked', lessonList)
      .map((el) => lessons.find((l) => l.id === Number(el.dataset.lessonSelect))).filter(Boolean);
    promoteSelected.disabled = !selected.length; const labels = labelsFor(selected[0]?.repo || primaryRepo), prev = labelSelect.value;
    labelSelect.replaceChildren(...labels.map((name) => h('option', { value: name, text: name })));
    labelSelect.value = labels.includes(prev) ? prev : (labels.find((x) => String(x).toLowerCase() !== 'bug') || labels[0] || '');
    labelSelect.hidden = !labels.length;
  };
  const renderLessons = (rows) => {
    lessons = rows.filter((x) => x.status === 'pending' || x.status === 'promoted');
    const pending = lessons.filter((x) => x.status === 'pending').length, badge = $('[data-lessons-badge]');
    if (badge) {
      badge.textContent = String(pending);
      badge.hidden = !pending;
    }
    return lessons.map((l) => {
      if (l.status === 'promoted') return h('div.lesson-row', { 'data-lesson-row': l.id }, h('p.lesson-text', { text: l.text }),
        l.issue_url && extLink(l.issue_url, 'a.text-link', { 'data-lesson-issue': l.id },
          h('span', { text: 'Issue' + (l.issue_number ? ' #' + l.issue_number : '') }), icon('external', 12)));
      const meta = [l.ticket && 'Ticket #' + l.ticket, l.source].filter(Boolean).join(' · ');
      const count = l.count > 1 && h('span.lesson-count', { text: (meta ? ' · ' : '') + '×' + l.count });
      const edit = h('div.lesson-edit', { hidden: true },
        h('div.field', h('label', { for: 'lesson-text-' + l.id, text: 'Lesson text' }),
          h('textarea.in', { id: 'lesson-text-' + l.id, rows: '3', 'aria-label': 'Lesson text', 'data-lesson-text': l.id }, l.text || '')),
        h('div.field', h('label', { for: 'lesson-step-' + l.id, text: 'Target step' }),
          fieldInput({ id: 'lesson-step-' + l.id, value: l.target_step || '', placeholder: 'Target step (optional)', 'aria-label': 'Target step', 'data-lesson-step': l.id })),
        h('div.provider-actions', btn('button.btn.sm.primary', { 'data-lesson-save': l.id }, h('span', { text: 'Save' })),
          btn('button.btn.sm', { 'data-lesson-cancel': l.id }, h('span', { text: 'Cancel' }))));
      const view = h('div.lesson-view', h('p.lesson-text', { text: l.text }), (meta || count) && h('p.lesson-meta', meta && h('span', { text: meta }), count),
        h('div.provider-actions', h('label.wf-check', h('input', { type: 'checkbox', 'data-lesson-select': l.id, 'aria-label': 'Select lesson' }), h('span', { text: 'Select' })),
          btn('button.btn.sm', { 'data-lesson-edit': l.id }, h('span', { text: 'Edit' })), btn('button.btn.sm.primary', { 'data-lesson-promote': l.id }, h('span', { text: 'Promote' })),
          btn('button.btn.sm.quiet', { 'data-lesson-dismiss': l.id }, h('span', { text: 'Dismiss' }))));
      return h('div.lesson-row', { 'data-lesson-row': l.id, 'data-text': l.text || '', 'data-step': l.target_step || '' }, view, edit);
    });
  };
  const loadLessons = async () => {
    try { const { data } = await fetchJson('/api/repos'); repoRows = Array.isArray(data?.repos) ? data.repos : null; }
    catch { repoRows = null; }
    labelStatus.textContent = repoRows ? '' : 'Could not load repository labels. Promotions will use the repository default label.';
    labelStatus.hidden = Boolean(repoRows);
    await loadRows('/api/lessons', 'lessons', lessonList, 'No pending lessons.', 'Lessons unavailable. Reload to retry.', renderLessons);
    syncSelection();
  };
  lessonList.addEventListener('click', (e) => {
    const el = e.target.closest('[data-lesson-edit],[data-lesson-save],[data-lesson-cancel],[data-lesson-promote],[data-lesson-dismiss]');
    if (!el) return; const row = el.closest('[data-lesson-row]'), edit = !!el.dataset.lessonEdit, cancel = !!el.dataset.lessonCancel;
    const id = Number(el.dataset.lessonEdit || el.dataset.lessonSave || el.dataset.lessonCancel || el.dataset.lessonPromote || el.dataset.lessonDismiss);
    if (edit || cancel) {
      row.classList.toggle('is-editing', edit); $('.lesson-edit', row).hidden = !edit;
      const actions = $$('[data-lesson-edit],[data-lesson-promote],[data-lesson-dismiss],[data-lesson-select]', lessonList);
      for (const b of actions) b.disabled = edit;
      if (edit) $('[data-lesson-text]', row).focus(); else { $('[data-lesson-text]', row).value = row.dataset.text || ''; $('[data-lesson-step]', row).value = row.dataset.step || ''; }
      return;
    }
    if (row.classList.contains('is-editing') && !el.dataset.lessonSave) return;
    const promote = !!el.dataset.lessonPromote, dismiss = !!el.dataset.lessonDismiss;
    const params = el.dataset.lessonSave ? { text: $('[data-lesson-text]', row).value, target_step: $('[data-lesson-step]', row).value } : dismiss ? { status: 'dismissed' } : {};
    runAndReload('/api/lessons/' + id + (promote ? '/promote' : ''), params, promote ? 'POST' : 'PATCH',
      promote ? 'Lesson promoted.' : dismiss ? 'Lesson dismissed.' : 'Lesson saved.', 'Could not update lesson.', loadLessons);
  });
  lessonList.addEventListener('change', (e) => { if (e.target.matches('[data-lesson-select]')) syncSelection(); });
  promoteSelected.onclick = () => {
    const ids = $$('[data-lesson-select]:checked', lessonList).map((el) => Number(el.dataset.lessonSelect)); if (!ids.length) return;
    const params = { ids: ids.join(',') }; if (labelSelect.value) params.label = labelSelect.value;
    runAndReload('/api/lessons/promote', params, 'POST', 'Lessons promoted.', 'Could not promote lessons.', loadLessons);
  };
  loadLessons();
  return h('div.lessons-sec', { 'data-lessons': '' }, h('h3.sec-label', { text: 'Workflow lessons' }),
    h('p.hint', { text: 'Promote opens a labeled issue to update tiny-factory.yaml, which starts a run.' }),
    h('div.provider-actions', labelSelect, promoteSelected), labelStatus, lessonList);
}
function providerSetup() {
  const repo = S.settings.repo;
  const manifest = JSON.stringify({ display_information: { name: 'Tiny Factory' },
    features: { bot_user: { display_name: 'Factory', always_online: true } },
    oauth_config: { scopes: { bot: ['chat:write', 'channels:read', 'groups:read', 'app_mentions:read',
      'channels:history', 'groups:history'] } },
    settings: { socket_mode_enabled: true, event_subscriptions: {
      bot_events: ['app_mention', 'message.channels', 'message.groups'] } }
  }, null, 2);
  const github = 'https://github.com/settings/apps/new?' + new URLSearchParams({
    name: 'Tiny Factory ' + repo.split('/').pop(), url: location.origin, webhook_active: 'false',
    contents: 'write', issues: 'write', pull_requests: 'write', actions: 'write', checks: 'read'
  });
  const root = h('section.form-sec.providers', adminSecHead('Connections', 'Changes here save separately.'));
  const rows = h('div', 'Loading connections…'), notice = h('p.hint', { role: 'status' }); let reposBlock = null;
  root.append(rows, notice);
  const button = (title, onclick, primary = false, attrs = {}) =>
    Object.assign(btn('button.btn.sm' + (primary ? '.primary' : ''), attrs, title), { onclick });
  const link = (title, url) => extLink(url, 'a.btn.sm', title, icon('external'));
  const copy = (title, value) => button(title, () => copyText(value)); const actionBar = (...kids) => h('div.provider-actions', ...kids);
  const providerTag = (tag) => h('span.provider-tag' + (tag === 'Required' ? '.is-required' : ''), { text: tag });
  const dmInput = fieldInput({ id: 'f-default_model', name: 'default_model', form: 'settings-form',
    value: S.settings.default_model ?? '', placeholder: 'provider/model', 'aria-describedby': 'f-default_model-hint' });
  dmInput.addEventListener('input', () => { if (!S.adminDirty) defaultModelDraft = true; setAdminDirty(true); });
  const defaultModel = h('div.field.provider-default', h('label', { for: 'f-default_model', text: 'Default model' }),
    h('div.input-wrap', dmInput), h('p.hint', { id: 'f-default_model-hint', text: 'Used for steps that leave their model blank.' }));
  const specs = {
    github: ['Code · GitHub', [
      h('p', 'Create a private GitHub App (webhooks off) and install it on the repositories this factory uses. Enter its App ID and .pem key; leave the key blank to reuse a saved one.'),
      actionBar(link('Create GitHub App', github), link('Manage apps', 'https://github.com/settings/apps'), copy('Copy repo', repo))
    ], [['app_id', 'App ID', '123456'], ['pem', 'Private key (.pem)', '', true]]],
    bitbucket: ['Code · Bitbucket', [
      h('p', 'Use a service account email and API token with account read, repository write and pull request write access to ' + repo + '.')
    ], [['username', 'Account email', 'bot@example.com'], ['token', 'API token', 'ATBB…', true]]],
    linear: ['Tickets · Linear', [
      h('p', 'Create a personal API key with read and comment access. Team key is the prefix in ENG-123. Add members as member_id=github_login, one per line.'),
      actionBar(link('Create API key', 'https://linear.app/settings/api'), link('Workspace members', 'https://linear.app/settings/members'))
    ], [['team', 'Team key', 'ENG'], ['users', 'Team members'], ['key', 'API key', 'lin_api_…', true]]],
    jira: ['Tickets · Jira', [
      h('p', 'Enter your Jira Cloud site URL, project key, service account email and API token. Add members as member_id=github_login, one per line.')
    ], [['base_url', 'Site URL', 'https://org.atlassian.net'], ['project', 'Project key', 'ENG'],
      ['email', 'Account email', 'bot@example.com'], ['users', 'Team members'], ['token', 'API token', 'ATATT…', true]]],
    slack: ['Chat · Slack', [
      h('p', 'Create a Slack app from this manifest, install it, invite the bot to your channel, and enter the tokens and channel ID. Add members as member_id=github_login, one per line.'),
      actionBar(copy('Copy manifest', manifest), link('Create Slack app', 'https://api.slack.com/apps?new_app=1&manifest_json=' + encodeURIComponent(manifest)),
        link('Manage Slack apps', 'https://api.slack.com/apps'), copy('Copy scope', 'connections:write'))
    ], [['channel', 'Channel ID', 'C…'], ['users', 'Members'], ['bot_token', 'Bot token', 'xoxb-…', true], ['app_token', 'App token', 'xapp-…', true]]],
    model: ['Model', [
      h('p', 'Use an OpenAI-compatible HTTPS Chat Completions endpoint for new runs. Leave the key blank to keep it for the same URL.')
    ], [['base_url', 'Base URL', 'https://api.openai.com/v1'], ['key', 'API key', 'sk-…', true]]],
    signin: ['GitHub sign-in', [
      h('p', 'Register a GitHub OAuth App with the callback URL below (not the repository App ID or .pem key used by Code). Keep a local admin for recovery.')
    ], [['callback', 'Callback URL', '', false, true], ['client_id', 'Client ID', 'GitHub OAuth Client ID'], ['client_secret', 'Client secret', 'GitHub OAuth client secret', true]]]
  };
  const rowDefs = [
    ['tickets', 'Tickets', ['github', 'linear', 'jira'], 'Ticket source'],
    ['code', 'Code', ['github', 'bitbucket'], 'Code provider'], ['model', 'Model', ['model'], 'Model provider'],
    ['chat', 'Chat', ['slack'], 'Chat provider'], ['signin', 'GitHub sign-in', ['signin'], '']
  ]; const pName = (name) => specs[name][0].split(' · ').pop();
  const labelOf = (kind, name) => (kind === 'tickets' && name === 'github' ? 'GitHub Issues' : pName(name));
  function render(data, picked = {}) {
    const stateOf = (name) => data[name] || { configured: false, mounted: false, fields: {} };
    async function submit(provider, action, fields, status) {
      const msg = provider === 'signin' && action === 'disable'
        ? 'Disable GitHub sign-in? Existing GitHub sessions will be signed out; local accounts remain.'
        : action === 'disconnect' ? 'Disconnect ' + specs[provider][0] + '? This stops access here and clears saved credentials. Revoke tokens at the provider separately.' : '';
      if (msg && !confirm(msg)) return; const controls = $$('button', rows);
      const selection = $('select[aria-label="Ticket source"]', rows)?.value, codeSel = $('select[aria-label="Code provider"]', rows)?.value;
      controls.forEach((b) => { b.disabled = true; });
      status.textContent = { disconnect: 'Disconnecting…', disable: 'Disabling…' }[action]
        || (provider === 'model' || provider === 'signin' ? 'Saving…' : 'Checking access…');
      try {
        const version = provider === 'signin' ? data.signin.version : data.version;
        const res = await fetch('/api/providers', { method: 'POST', body: new URLSearchParams({ ...fields, provider, action, version, csrf: S.data.csrf }) });
        const next = await res.json(); if (!res.ok) return void (status.textContent = next.error || 'Check your settings.');
        if (action === 'test') return void (status.textContent = 'Access verified. Nothing saved.');
        render(next, { tickets: selection, code: codeSel });
        if (provider === 'signin') {
          notice.textContent = action === 'disable' ? 'GitHub sign-in disabled.' : 'GitHub sign-in saved.';
          return showToast(notice.textContent);
        }
        notice.textContent = action === 'disconnect' ? 'Disconnected.'
          : (provider === 'linear' || provider === 'jira') && next.tickets !== provider ? 'Connected. Apply above to start importing tickets.'
          : provider === 'model' ? 'Saved. Model provider configured.' : 'Access verified and settings saved.';
        if (provider === 'model') setIf($('[data-provider-row="model"] [data-provider-status]', rows), 'textContent', 'Saved');
        await loadSettings(); await loadState({ force: true });
        if (provider === 'model') {
          dmInput.value = next.model?.fields?.model || S.settings.default_model || '';
          if (defaultModelDraft) setAdminDirty(false, 'Saved · ' + fmtTime(Date.now() / 1000));
        }
        refreshStartLabels(); showToast(notice.textContent);
      } catch { status.textContent = 'Could not confirm the result. Reload to check.'; }
      finally { controls.forEach((b) => { b.disabled = false; }); }
    }
    const cards = rowDefs.filter(([kind]) => kind !== 'signin' || data.signin).map(([kind, label, options, aria]) => {
      const isSignin = kind === 'signin', tag = kind === 'chat' || isSignin ? 'Optional' : 'Required';
      const active = (kind === 'tickets' || kind === 'code') && options.includes(data[kind]) ? data[kind] : kind === 'tickets' || kind === 'code' ? 'github' : options[0];
      const initial = options.includes(picked[kind]) ? picked[kind] : active;
      const picker = isSignin ? null : h('select.in', { 'aria-label': aria }, ...options.map((name) =>
        h('option', { value: name, selected: name === initial, text: labelOf(kind, name) })));
      if (kind === 'tickets' && data.tickets === 'both') picker.prepend(h('option', { selected: true, disabled: true }, 'Both (deployment)'));
      const headIcon = h('strong.provider-name', brandIcon(isSignin ? 'github' : initial), h('span', { text: label }), providerTag(tag));
      const rowStatus = h('span', { 'data-provider-status': '' }), forms = {}; let open = null, apply = null;
      const current = () => (picker ? picker.value : options[0]);
      const toggle = button('Configure', () => { open = open === current() ? null : current(); sync(); }, false, { 'aria-expanded': 'false' });
      const row = h('div.provider-row', headIcon, picker || h('span', { text: 'OAuth login' }), rowStatus, toggle);
      const card = h('div.provider-card', { 'data-provider-row': kind }, row);
      for (const name of options) {
        const state = stateOf(name), status = h('p.hint', { role: 'status' }), shared = name === 'github' && kind === 'tickets' && state.configured;
        const intro = shared ? [h('p', 'GitHub Issues uses the GitHub App under Code. Test here, set labels under Code, or switch by connecting Linear or Jira and applying above.')]
          : isSignin ? [...specs[name][1], actionBar(link('GitHub OAuth settings', 'https://github.com/settings/developers'), copy('Copy callback', state.callback || ''))]
          : specs[name][1];
        const form = Object.assign(h('form.provider-form.field', ...intro), { onsubmit: (e) => e.preventDefault(), hidden: true });
        const inputs = {}; let pem = '';
        if (!shared) for (const [key, fieldLabel, placeholder, secret, ro] of specs[name][2]) {
          if (key === 'pem') {
            const file = h('input.in', { type: 'file', accept: '.pem', 'aria-label': fieldLabel });
            file.onchange = async () => {
              pem = '';
              try { if (file.files[0]) { pem = await file.files[0].text(); status.textContent = 'Key loaded. Test connection before saving.'; } }
              catch { status.textContent = 'Could not read the key file.'; }
            };
            form.append(h('label', fieldLabel, file)); continue;
          }
          const input = key === 'users'
            ? h('textarea.in', { rows: '3', placeholder: 'member_id=github_login', autocomplete: 'off', spellcheck: 'false', autocapitalize: 'none',
                value: '' })
            : fieldInput({ type: secret ? 'password' : 'text', readOnly: !!ro, autocomplete: isSignin && secret ? 'new-password' : 'off',
                placeholder: secret && !isSignin && state.configured && !state.env ? 'Leave blank to keep saved value' : placeholder,
                value: key === 'callback' ? (state.callback || '') : (state.fields?.[key] || ''), autocapitalize: 'none' });
          if (!ro) inputs[key] = input;
          if (key === 'users') input.value = Object.entries(JSON.parse(state.fields.users || '{}')).map(([id, login]) => `${id}=${login}`).join('\n');
          form.append(h('label', fieldLabel, input));
        }
        if (name === 'model') form.append(defaultModel);
        const send = (action) => {
          const fields = Object.fromEntries(Object.entries(inputs).map(([k, input]) => [k, input.value]));
          if (name === 'github') fields.pem = pem; if (name === 'model') fields.model = dmInput.value.trim();
          if (inputs.users) {
            const pairs = inputs.users.value.split('\n').map((line) => line.trim()).filter(Boolean)
              .map((line) => line.split('=').map((part) => part.trim()));
            const valid = pairs.length && pairs.every((p) => p.length === 2 && p[0] && p[1])
              && new Set(pairs.map(([id]) => id)).size === pairs.length;
            if (!valid) return void (status.textContent = 'Pair each unique member ID with a GitHub login. Add approved logins in People first.');
            fields.users = JSON.stringify(Object.fromEntries(pairs));
          }
          submit(name, action, fields, status);
        };
        const actions = name === 'model' || isSignin ? [] : [button('Test connection', () => send('test'))];
        if (!shared) actions.push(button(name === 'model' || isSignin ? 'Save' : state.configured ? 'Save changes' : 'Connect', () => send(isSignin ? 'save' : 'connect'), true));
        if (state.configured && !shared && name !== 'model') actions.push(button(isSignin ? 'Disable' : 'Disconnect', () => submit(name, isSignin ? 'disable' : 'disconnect', {}, status)));
        form.append(actionBar(...actions), status); forms[name] = form;
      }
      if (kind === 'tickets' || kind === 'code') row.append(apply = button('Apply', () => submit(kind, 'select', { choice: picker.value }, notice)));
      const sync = () => {
        const choice = options.includes(current()) ? current() : active, state = stateOf(choice);
        headIcon.replaceChildren(brandIcon(isSignin ? 'github' : choice), h('span', { text: label }), providerTag(tag));
        rowStatus.title = state.env ? 'Active from TF_MODEL_UPSTREAM. Save an override below.' : state.mounted ? 'Configured when the factory was installed.' : '';
        rowStatus.textContent = isSignin ? (state.state || (state.disabled ? 'Disabled' : state.configured ? 'Saved' : 'Not set up'))
          : state.env ? `Configured (env · ${state.env.name && state.env.name !== state.env.host ? state.env.name + '/' + state.env.host : state.env.host})`
          : state.configured ? 'Configured' : 'Not set up';
        toggle.textContent = state.configured || state.disabled ? 'Configure' : 'Set up';
        toggle.setAttribute('aria-expanded', String(open === choice));
        for (const [name, form] of Object.entries(forms)) form.hidden = !(name === choice && open === name);
        if (apply) {
          apply.hidden = choice === (kind === 'code' ? (data.code || 'github') : data.tickets) || !state.configured;
          apply.textContent = `Use ${labelOf(kind, choice)} for ${kind}`;
        }
      };
      picker?.addEventListener('change', () => { open = null; sync(); }); sync(); card.append(...Object.values(forms));
      if (kind === 'code') card.append(reposBlock || (reposBlock = buildReposBlock())); return card;
    });
    rows.replaceChildren(...cards); const code = data.code || 'github';
    if (!data[code]?.configured) notice.textContent = 'Set up a code host before starting work.';
    else if (data.tickets !== 'github' && data.tickets !== 'both' && !data[data.tickets]?.configured)
      notice.textContent = 'Set up the selected ticket source or switch tickets to GitHub Issues.';
  }
  fetchJson('/api/providers').then(({ data }) => render(data)).catch(() => { rows.replaceChildren(
    h('div.provider-card', { 'data-provider-row': 'code' }, reposBlock || (reposBlock = buildReposBlock())), h('p.hint', { text: 'Connections unavailable. Reload to retry.' })); });
  return root;
}

function analyticsMetrics() {
  const ns = S.data?.north_star || {}; const pct = (v) => ((Number(v) || 0) * 100).toFixed(1) + '%';
  return { decisions_per_merged_pr: (Number(ns.decisions_per_merged_pr) || 0).toFixed(1), stopped_declined: String(ns.stopped_declined ?? 0),
    shadow_agreement_streak: String(ns.shadow_agreement_streak ?? 0), circuit_breaker: ns.circuit_breaker || 'clear',
    first_try_ci_pass_rate: pct(ns.first_try_ci_pass_rate), auto_repair_count: String(ns.auto_repair_count ?? 0),
    review_revision_rate: pct(ns.review_revision_rate), cost_per_merged_pr: fmtCost(ns.cost_per_merged_pr ?? 0) };
}
const ANALYTICS_CELLS = [
  ['decisions_per_merged_pr', 'Decisions / merged PR', 'Human decisions per merged pull request'],
  ['stopped_declined', 'Stopped / declined', 'Tickets stopped or finished without a PR'],
  ['shadow_agreement_streak', 'Shadow agreement streak', 'Consecutive shadow merges matching a human merge'],
  ['circuit_breaker', 'Circuit breaker', 'Tripped after a revert of a factory auto-merge'],
  ['first_try_ci_pass_rate', 'First-try CI pass', 'Passed CI results before any auto repair'],
  ['auto_repair_count', 'Auto repairs', 'Recorded automatic CI or conflict repairs'],
  ['review_revision_rate', 'Review revisions', 'Reviewed pull requests with a changes-requested review'],
  ['cost_per_merged_pr', 'Cost / merged PR', 'Average run spend per merged pull request']
];
function buildAnalyticsSection() {
  const m = analyticsMetrics();
  return adminSection('Analytics', 'North-star decisions from recorded events.',
    h('div.form-grid.analytics-grid', { 'data-north-star': '' },
      ANALYTICS_CELLS.map(([key, label, title]) => fixedField(label, m[key], { 'data-metric': key, title }))),
    'analytics', { 'data-analytics-panel': '' });
}

export function selectAdminTab(name, focus) {
  if (!['settings', 'lessons', 'analytics'].includes(name)) return; if (name !== S.adminTab) $('.admin-wrap').scrollTop = 0;
  S.adminTab = name; syncTabSet($$('[data-admin-tab]'), $$('[data-admin-panel]'), name, ADMIN_TABS, focus);
  if (name === 'analytics') updateAnalytics();
}
export function updateAnalytics() {
  const panel = $('[data-analytics-panel]'); if (!panel || S.adminTab !== 'analytics') return;
  const m = analyticsMetrics(); for (const el of $$('[data-metric]', panel)) el.textContent = m[el.dataset.metric];
}
const rules = [
  ['auto_ci', 'Request CI on publication', 'Leave off if CI can access secrets. Workflow changes skip CI.'],
  ['repair_ci', 'Repair failed checks', 'Try to reproduce and fix a failure locally.'],
  ['repair_conflicts', 'Resolve merge conflicts', 'Update the PR and run checks. Merging still needs approval.']
];
function buildAdminView() {
  const set = S.settings, byName = Object.fromEntries(ADMIN_FIELDS.map((f) => [f.name, f]));
  const form = h('form', { id: 'settings-form', novalidate: true },
    h('p.form-summary', { id: 'form-summary', role: 'alert', hidden: true }),
    ...ADMIN_SECS.map(([title, desc, names]) => adminSection(title, desc, h('div.form-grid',
      ...names.map((n) => adminField(byName[n], set[n]))), title === 'Limits' ? 'limits-sec' : '')),
    adminSection('Pull requests', 'One automatic repair per factory PR, within a new run’s limits.',
      h('div.form-grid',
        h('div.field.wide', h('label', { for: 'f-auto_merge_level', text: 'Auto-merge impact level' }),
          h('select.in', { id: 'f-auto_merge_level', name: 'auto_merge_level' },
            ...AUTO_MERGE_OPTS.map(([value, label]) => h('option', { value, selected: set.auto_merge_level === value, text: label }))),
          h('p.hint', { text: 'Shadow records decisions without merging. High impact always stays manual.' })),
        ...rules.filter(([key]) => key in set).map(([key, text, hint]) => h('div.field.wide.switch-field',
          h('label.switch-row', h('input.switch-input', { type: 'checkbox', role: 'switch', name: key, checked: set[key] }),
            h('span.switch-track', h('span.switch-thumb')), h('span.switch-text', text)), h('p.hint', hint))))),
    adminSection('People', 'Only these people can start or answer work.', [
      h('div.people', h('div.person-head', { 'aria-hidden': 'true' }, h('span', { text: 'GitHub login' }), h('span')),
        ...(Array.isArray(set.people) ? set.people : []).map(personRow)),
      h('div.people-foot', btn('button.btn.sm', { 'data-add-person': '' }, icon('plus'), h('span', { text: 'Add person' })),
        h('span.hint', { text: 'One GitHub login per person.' })),
      h('p.field-error', { id: 'err-people', 'data-err': 'people', hidden: true })]));
  form.addEventListener('submit', onSaveSettings); form.addEventListener('input', () => { defaultModelDraft = false; });
  form.addEventListener('click', (e) => { if (e.target.closest('[data-add-person],[data-remove-person]')) defaultModelDraft = false; });
  return h('div', form, buildWorkflowSection(set), buildTokensSection(), h('div.form-foot',
    h('span.save-state', { text: 'No unsaved changes' }), h('span.spacer'),
    h('a.btn', { href: '/', 'data-go': 'inbox' }, h('span', { text: 'Back to inbox' }))));
}
function buildReposBlock() {
  const repo = fieldInput({ id: 'repo-name', name: 'repo', placeholder: 'owner/repo', 'data-repo-name': '' });
  const image = fieldInput({ id: 'repo-image', name: 'agent_image', placeholder: 'Inherit default AGENT_IMAGE', 'data-repo-image': '' });
  const labels = fieldInput({ id: 'repo-labels', name: 'labels', placeholder: 'Comma-separated labels', 'data-repo-labels': '' });
  const add = btn('button.btn.sm.primary', { 'data-repo-add': '' }, h('span', { text: 'Add repository' }));
  const toggle = btn('button.btn.sm', { 'data-repo-toggle': '', 'aria-expanded': 'false' }, h('span', { text: '+ Add repository' }));
  const form = h('div.repo-add-form', { hidden: true }, h('div.form-grid',
    h('div.field', h('label', { for: 'repo-name', text: 'Repository' }), repo),
    h('div.field', h('label', { for: 'repo-image', text: 'Worker image (optional)' }), image),
    h('div.field', h('label', { for: 'repo-labels', text: 'Labels (optional)' }), labels)), h('div.provider-actions', add));
  toggle.onclick = () => { form.hidden = !form.hidden; toggle.setAttribute('aria-expanded', String(!form.hidden)); };
  const primaryName = String(S.settings?.repo || S.data?.repo || ''), primary = primaryName.toLowerCase();
  const list = h('div.tokens-list', { 'data-repo-list': '' },
    h('div.provider-row.token-row.repo-row.is-primary', { 'data-repo-row': primaryName },
      h('strong.provider-name', h('span', { text: primaryName }), h('span.provider-tag', { text: 'Primary' })),
      h('div.field.repo-labels', h('span.col-label', { text: 'Labels that start work' }), buildLabelPicker(),
        h('p.hint', { text: 'Any selected label can start work, including on existing tickets.' }))),
    h('div.repo-secondary', { 'data-repo-secondary': '' }, h('p.hint', { text: 'Loading repositories…' })));
  const secondary = $('[data-repo-secondary]', list);
  const load = async () => {
    try {
      const { data } = await fetchJson('/api/repos');
      const rows = (data?.repos || []).filter((r) => String(r.repo || '').toLowerCase() !== primary);
      secondary.replaceChildren(...(rows.length ? rows.map((r) => h('div.provider-row.token-row.repo-row', { 'data-repo-row': r.repo },
        h('strong.provider-name', h('span', { text: r.repo })), h('span', { text: [r.agent_image || 'Default image', ...(r.labels || [])].join(' · ') }),
        btn('button.btn.sm.danger', { 'data-repo-remove': r.repo, 'aria-label': `Remove repository ${r.repo}` }, h('span', { text: 'Remove' }))))
        : [h('p.hint', { text: 'No secondary repositories.' })]));
    } catch { secondary.textContent = 'Repositories unavailable. Reload to retry.'; }
  };
  add.onclick = async () => {
    const labelList = labels.value.split(',').map((v) => v.trim()).filter(Boolean);
    const res = await runAndReload('/api/repos', { repo: repo.value.trim(), agent_image: image.value.trim(), labels: JSON.stringify(labelList) },
      'POST', 'Repository saved.', 'Could not save repository.', load);
    if (res?.ok) { repo.value = ''; image.value = ''; labels.value = ''; }
  };
  list.addEventListener('click', (e) => {
    const button = e.target.closest('[data-repo-remove]');
    if (button) runAndReload('/api/repos/delete', { repo: button.dataset.repoRemove }, 'POST', 'Repository removed.', 'Could not remove repository.', load);
  });
  load(); return h('div.repos-block', { 'data-repos-block': '' }, list, h('div.provider-actions', toggle), form);
}
function buildTokensSection() {
  const name = fieldInput({ id: 'token-name', name: 'name', placeholder: 'ci-agent', autocomplete: 'off', 'data-token-name': '' });
  const role = h('select.in', { id: 'token-role', name: 'role', 'data-token-role': '' }, ...['viewer', 'member', 'admin', 'intake'].map((value) => h('option', { value, selected: value === 'member', text: value })));
  const create = btn('button.btn.sm.primary', { 'data-token-create': '' }, h('span', { text: 'Create token' }));
  const toggle = btn('button.btn.sm', { 'data-token-toggle': '', 'aria-expanded': 'false' }, h('span', { text: '+ Create token' }));
  const secret = h('div.field.wide.token-reveal', { 'data-token-secret': '', hidden: true });
  const list = h('div.tokens-list', { 'data-token-list': '' }, 'Loading tokens…');
  const load = () => loadRows('/api/tokens', 'tokens', list, '', 'Tokens unavailable. Reload to retry.',
    (rows) => rows.map((t) => h('div.provider-row.token-row', { 'data-token-row': t.id },
      h('strong.provider-name', h('span', { text: t.name })), h('span.token-role', { text: t.role }),
      btn('button.btn.sm.danger', { 'data-token-revoke': t.id, 'aria-label': `Revoke token ${t.name}` }, h('span', { text: 'Revoke' })))));
  const form = h('div.token-create', { hidden: true },
    h('div.form-grid', h('div.field', h('label', { for: 'token-name', text: 'Token name' }), name),
      h('div.field', h('label', { for: 'token-role', text: 'Role' }), role)), h('div.provider-actions', create), secret);
  toggle.onclick = () => { form.hidden = !form.hidden; toggle.setAttribute('aria-expanded', String(!form.hidden)); };
  create.onclick = async () => {
    const res = await runAndReload('/api/tokens', { name: name.value.trim(), role: role.value }, 'POST', 'Token created.', 'Could not create token.', load);
    if (!res?.token) return; name.value = '';
    const copy = btn('button.btn.sm', { 'data-token-copy': '' }, h('span', { text: 'Copy' })); copy.onclick = () => copyText(res.token);
    secret.replaceChildren(h('label', { for: 'new-token', text: 'New token (shown once)' }), h('div.provider-actions.token-reveal-row',
      fieldInput({ id: 'new-token', value: res.token, readOnly: true, 'aria-label': 'New API token' }), copy));
    secret.hidden = false;
  };
  list.addEventListener('click', (e) => {
    const button = e.target.closest('[data-token-revoke]');
    if (button) runAndReload('/api/tokens/revoke', { id: button.dataset.tokenRevoke }, 'POST', 'Token revoked.', 'Could not revoke token.', load);
  });
  const section = adminSection('API tokens', 'Create an API token for scripts and the MCP endpoint. Copy it when shown; it is never shown again.',
    [list, h('div.provider-actions', toggle), form], 'tokens-sec', { 'data-tokens-section': '' });
  load(); return section;
}
export function renderAdmin() {
  S.route = 'admin'; syncLive();
  updateChrome(); updateNav();
  renderInbox({ preserve: true }); $('.main-pane')?.classList.add('is-admin');
  $('#app')?.classList.remove('detail-open'); $('#app')?.classList.add('view-admin');
  const badge = h('span.tab-count', { 'data-lessons-badge': '', hidden: true });
  const tabDefs = [['settings', 'Settings'], ['lessons', 'Lessons', badge], ['analytics', 'Analytics']];
  const panel = (key, ...body) => tabPanel(key, S.adminTab, ADMIN_TABS, 'admin-panel', body);
  const view = S.settings ? h('div.view.admin-view', { id: 'view' },
    adminHeader('Admin', S.data?.repo || S.settings.repo, 'Changes apply to new runs.',
      h('div.thread-actions.admin-actions',
        h('button.btn.primary.admin-save', { type: 'submit', form: 'settings-form', 'data-focus': 'save-btn', hidden: true },
          icon('check'), h('span.js-save-label', { text: 'Save changes' }))), 'admin-back'),
    h('div.admin-tabs-wrap', h('div.tab-bar.admin-tabbar', { role: 'tablist', 'aria-label': 'Admin sections' },
      ...tabDefs.map(([key, label, mark]) => tabButton({ key, label, mark }, S.adminTab, ADMIN_TABS)))),
    h('div.discard-bar', { role: 'alertdialog', 'aria-label': 'Discard changes', hidden: true },
      h('span.discard-text', { text: 'Discard changes?' }), btn('button.btn.sm.danger', { 'data-discard-confirm': 'true' }, h('span', { text: 'Discard' })),
      btn('button.btn.sm', { 'data-discard-cancel': 'true' }, h('span', { text: 'Keep editing' }))),
    h('div.admin-wrap', panel('settings', providerSetup(), buildAdminView()),
      panel('lessons', buildLessonsSection()), panel('analytics', buildAnalyticsSection())))
    : errorView('Settings', 'Could not load settings.', 'The server did not answer. Nothing here has been changed.', 'reload-settings');
  const old = $('#view'); const scroll = $('.admin-wrap', old)?.scrollTop || 0;
  if (old?.parentNode) old.replaceWith(view); if (scroll && S.settings) $('.admin-wrap', view).scrollTop = scroll;
  if (S.settings) { setAdminDirty(false); refreshStartLabels(); }
  updateDocTitle(); updateChrome();
}

export function setAdminDirty(dirty, text) {
  if (dirty && S.route !== 'admin') return; if (!dirty) defaultModelDraft = false;
  S.adminDirty = dirty; if (!dirty) hideDiscardBar();
  const el = $('.save-state'); const save = $('.admin-save');
  if (el) {
    el.textContent = dirty ? 'Unsaved changes' : (text || 'No unsaved changes'); el.classList.toggle('is-dirty', dirty);
  }
  if (save) save.hidden = !dirty;
}

const setFieldError = (node, text = '') => { if (node) Object.assign(node, { hidden: !text, textContent: text }); };
export function clearSettingsErrors(form, field = null) {
  const targets = field ? (field.getAttribute('aria-invalid') === 'true' ? [field] : null) : $$('.field-error, [aria-invalid="true"]', form);
  if (!targets) return;
  for (const el of targets) {
    if (el.classList.contains('field-error')) { setFieldError(el); continue; }
    el.removeAttribute('aria-invalid'); const name = el.name || (el.dataset.person ? 'people' : null);
    setFieldError(name && $(`[data-err="${name}"]`, form));
  }
  setFieldError($('#form-summary', form));
}

function serializeSettings(form) {
  const fd = new FormData(form), val = (name) => String(fd.get(name) ?? '').trim();
  const people = $$('.person', form).map((row) => ({ github: $('[data-person="github"]', row).value.trim(), chat: $('[data-person="chat"]', row).value.trim() }))
    .filter((p) => p.github || p.chat);
  const set = S.settings || {};
  const params = new URLSearchParams({
    csrf: S.data?.csrf || '', repo: set.repo || '', channel: form.elements.channel ? val('channel') : (set.channel || ''),
    people: people.map((p) => `${p.github}, ${p.chat}`).join('\n')
  });
  for (const f of ADMIN_FIELDS) params.set(f.name, val(f.name)); const box = $('.label-options', form) || $('.label-options');
  if (box?.dataset.source && box.querySelector('input:checked[data-saved=false], input[data-saved=true]:not(:checked)')) {
    params.set('labels', JSON.stringify(fd.getAll('labels'))); params.set('label_source', box.dataset.source);
  }
  for (const [key] of rules) if (key in set) params.set(key, String(fd.has(key)));
  if (form.elements.auto_merge_level) params.set('auto_merge_level', val('auto_merge_level'));
  params.set('workflow_revision', set.workflow_revision);
  params.set('default_model', $('#f-default_model')?.value ?? set.default_model ?? ''); return params;
}

async function onSaveSettings(e) {
  e.preventDefault(); const form = e.currentTarget;
  if (S.saving) return; clearSettingsErrors(form);
  S.saving = true; const saveBtn = $('[data-focus="save-btn"]'), label = saveBtn && $('.js-save-label', saveBtn);
  if (saveBtn) saveBtn.disabled = true; if (label) label.textContent = 'Saving…';
  const res = await postAction('/api/settings', serializeSettings(form)); S.saving = false;
  if (saveBtn) saveBtn.disabled = false; if (label) label.textContent = 'Save changes';
  if (res?.ok) {
    await loadSettings(); renderAdmin(); setAdminDirty(false, 'Saved · ' + fmtTime(Date.now() / 1000));
    setSr('Settings saved.'); return showToast('Settings saved.');
  }
  const entries = Object.entries(res?.fields || {});
  for (const [name, msg] of entries) {
    setFieldError($(`[data-err="${name}"]`, form), msg);
    $$(name === 'people' ? '[data-person]' : `[name="${name}"]`, form).forEach((el) => el.setAttribute('aria-invalid', 'true'));
  }
  const summary = $('#form-summary', form); setFieldError(summary, res?.error || 'Check the fields marked below.');
  if (summary && !entries.length) summary.scrollIntoView({ block: 'center' });
  ($('[aria-invalid="true"]', form) || (entries.some(([n]) => n === 'people') ? $('[data-add-person]', form) : null))?.focus();
  setAlert(res?.error || 'Could not save settings.');
  if (!entries.length) showToast(`Could not save settings. ${res?.error || 'The server did not answer.'}`, 'error');
}

