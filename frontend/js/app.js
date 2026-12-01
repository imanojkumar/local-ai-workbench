const $ = (s) => document.querySelector(s);
const $$ = (s) => document.querySelectorAll(s);

const WORKSPACE_KEY = 'lai.workspace.v1';
const LEGACY_MESSAGES_KEY = 'lai.messages';
const SETTINGS_KEY = 'lai.settings';
const DARK_KEY = 'lai.dark';

let controller = null;
let installed = new Set();
const installedSizes = new Map();
let searchRows = [];
let requestInFlight = false;
let sidebarFilter = '';
let nameDialogResolver = null;
let ollamaPollTimer = null;
let ollamaHealthInFlight = false;
let ollamaStartInFlight = false;
let lastOllamaState = 'checking';
let localCsrfToken = '';
let localSessionRequest = null;
let pendingAssistant = null;
const activeDownloads = new Map();

const markdown = window.markdownit({ html: false, linkify: false, typographer: false }).disable('image');
markdown.validateLink = (url) => {
  try {
    const parsed = new URL(url, 'http://127.0.0.1:8000/');
    return ['http:', 'https:'].includes(parsed.protocol) && !parsed.username && !parsed.password;
  } catch {
    return false;
  }
};

function safeJsonParse(raw, fallback) {
  try {
    return raw ? JSON.parse(raw) : fallback;
  } catch {
    return fallback;
  }
}

function makeId(prefix) {
  if (window.crypto?.randomUUID) return `${prefix}-${window.crypto.randomUUID()}`;
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

function isoNow() {
  return new Date().toISOString();
}

function deriveTitle(text) {
  const clean = String(text ?? '').replace(/\s+/g, ' ').trim();
  if (!clean) return 'New chat';
  return clean.length > 48 ? `${clean.slice(0, 48).trimEnd()}…` : clean;
}

function normalizeWorkspace(input) {
  const workspace = input && typeof input === 'object' ? input : {};
  workspace.version = 1;
  workspace.activeConversationId = typeof workspace.activeConversationId === 'string' ? workspace.activeConversationId : null;
  workspace.conversations = Array.isArray(workspace.conversations) ? workspace.conversations : [];
  workspace.projects = Array.isArray(workspace.projects) ? workspace.projects : [];

  workspace.projects = workspace.projects.map((project) => ({
    id: String(project.id || makeId('project')),
    name: String(project.name || 'Untitled project'),
    createdAt: project.createdAt || isoNow(),
    updatedAt: project.updatedAt || project.createdAt || isoNow(),
    collapsed: Boolean(project.collapsed),
  }));

  const validProjectIds = new Set(workspace.projects.map((project) => project.id));
  workspace.conversations = workspace.conversations.map((conversation) => ({
    id: String(conversation.id || makeId('chat')),
    title: String(conversation.title || 'New chat'),
    createdAt: conversation.createdAt || isoNow(),
    updatedAt: conversation.updatedAt || conversation.createdAt || isoNow(),
    pinned: Boolean(conversation.pinned),
    projectId: validProjectIds.has(conversation.projectId) ? conversation.projectId : null,
    model: typeof conversation.model === 'string' ? conversation.model : '',
    messages: Array.isArray(conversation.messages) ? conversation.messages.map((message) =>
      message?.response_status === 'streaming' ? { ...message, response_status: 'interrupted' } : message) : [],
  }));

  if (!workspace.conversations.some((conversation) => conversation.id === workspace.activeConversationId)) {
    workspace.activeConversationId = null;
  }

  return workspace;
}

function loadWorkspace() {
  const stored = safeJsonParse(localStorage.getItem(WORKSPACE_KEY), null);
  if (stored) return normalizeWorkspace(stored);

  const workspace = normalizeWorkspace(null);
  const legacyMessages = safeJsonParse(localStorage.getItem(LEGACY_MESSAGES_KEY), []);
  if (Array.isArray(legacyMessages) && legacyMessages.length) {
    const firstUser = legacyMessages.find((message) => message?.role === 'user' && message?.content);
    const now = isoNow();
    const migrated = {
      id: makeId('chat'),
      title: deriveTitle(firstUser?.content || 'Previous conversation'),
      createdAt: now,
      updatedAt: now,
      pinned: false,
      projectId: null,
      model: '',
      messages: legacyMessages,
    };
    workspace.conversations.push(migrated);
    workspace.activeConversationId = migrated.id;
  }

  localStorage.setItem(WORKSPACE_KEY, JSON.stringify(workspace));
  localStorage.removeItem(LEGACY_MESSAGES_KEY);
  return workspace;
}

const state = {
  workspace: loadWorkspace(),
  messages: [],
  settings: normalizeInference(safeJsonParse(localStorage.getItem(SETTINGS_KEY), {})),
};

function normalizeInference(input) {
  const value = input || {};
  const allowedContexts = [2048, 4096, 8192, 16384, 32768, 65536, 131072];
  const optional = (setting, min, max) => Number.isInteger(setting) && setting >= min && setting <= max ? setting : null;
  return {
    system: typeof value.system === 'string' ? value.system : 'You are a helpful local AI assistant.',
    temperature: Number.isFinite(value.temperature) && value.temperature >= 0 && value.temperature <= 2 ? value.temperature : 0.7,
    context_length: allowedContexts.includes(value.context_length) ? value.context_length : null,
    max_tokens: optional(value.max_tokens, 1, 32768),
    keep_alive_seconds: optional(value.keep_alive_seconds, 0, 3600),
  };
}

function showInferenceSettings() {
  $('#system').value = state.settings.system;
  $('#temp').value = state.settings.temperature;
  $('#tempVal').textContent = state.settings.temperature;
  $('#inferenceContext').value = state.settings.context_length ?? '';
  $('#inferenceMaxTokens').value = state.settings.max_tokens ?? '';
  $('#inferenceKeepAlive').value = state.settings.keep_alive_seconds ?? '';
}

async function showRuntimeContext() {
  const selected = $('#modelSelect').value;
  const output = $('#inferenceRuntime');
  const requested = state.settings.context_length?.toLocaleString() || 'Runtime default';
  output.textContent = 'Requested context: ' + requested;
  if (!selected || selected === 'No models installed') return;
  try {
    const data = await j('/api/runtime/model?name=' + encodeURIComponent(selected));
    if ($('#modelSelect').value !== selected) return;
    output.textContent = [
      'Requested context: ' + requested,
      'Model maximum: ' + (data.model_max_context?.toLocaleString() || 'unknown'),
      'Loaded Ollama context: ' + (data.effective_context?.toLocaleString() || 'unknown or unloaded'),
    ].join(' · ');
  } catch { output.textContent += ' · Ollama context snapshot unavailable'; }
}

const activeAtLoad = state.workspace.conversations.find(
  (conversation) => conversation.id === state.workspace.activeConversationId,
);
state.messages = activeAtLoad ? activeAtLoad.messages : [];

const chatLifecycle = {
  active: false,
  label: '',
  kind: '',
  startedAt: 0,
  firstTokenAt: 0,
  timerId: null,
  cancelRequested: false,
};

async function j(url, opt = {}) {
  const isProtectedRead = (!opt.method || opt.method === 'GET') && url !== '/api/local-session';
  const read = async () => fetch(url, isProtectedRead ? {
    ...opt,
    headers: { ...opt.headers, 'X-CSRF-Token': await getLocalCsrfToken(opt.signal) },
  } : opt);
  let r = await read();
  if (isProtectedRead && r.status === 403) {
    localCsrfToken = '';
    r = await read();
  }
  if (!r.ok) throw new Error(await r.text());
  return r.json();
}

function renderOllamaStatus(runtime) {
  const status = $('#ollamaStatus');
  const dot = $('#dot');
  const action = $('#startOllama');
  const detail = $('#statusDetail');
  const stateName = runtime.state || 'offline';

  status.dataset.state = stateName;
  dot.className = ['connected', 'no_models', 'health_delayed', 'generating', 'model_loading'].includes(stateName)
    ? 'ok'
    : stateName === 'starting' ? 'starting' : stateName === 'error' ? 'error' : '';
  action.hidden = !['offline', 'error'].includes(stateName);
  action.disabled = ollamaStartInFlight || stateName === 'starting';
  action.textContent = stateName === 'error' ? 'Retry' : 'Start Ollama';
  detail.textContent = '';

  if (stateName === 'connected') {
    $('#statusText').textContent = 'Ollama connected';
    detail.textContent = `${runtime.model_count} model${runtime.model_count === 1 ? '' : 's'} installed`;
    if (runtime.management === 'external') detail.textContent += ' · Managed outside Workbench';
  } else if (stateName === 'no_models') {
    $('#statusText').textContent = 'Ollama connected';
    detail.textContent = 'No models installed';
  } else if (stateName === 'starting') {
    $('#statusText').textContent = 'Starting Ollama…';
    detail.textContent = 'Waiting for the local API';
  } else if (stateName === 'model_loading' || stateName === 'generating') {
    $('#statusText').textContent = stateName === 'generating' ? 'Ollama generating' : 'Ollama preparing model';
    detail.textContent = runtime.health_delayed ? 'Health check delayed while inference is active' : 'Workbench inference is active';
  } else if (stateName === 'health_delayed') {
    $('#statusText').textContent = 'Ollama health check delayed';
    detail.textContent = 'Ollama responded recently. Workbench will check again.';
  } else if (stateName === 'error') {
    $('#statusText').textContent = 'Ollama start failed';
    detail.textContent = runtime.error || 'Try again or check the Ollama installation.';
  } else if (stateName === 'temporarily_unavailable') {
    $('#statusText').textContent = 'Ollama temporarily unavailable';
    detail.textContent = 'Workbench is running. Check Ollama or wait for the next status check.';
    action.hidden = true;
  } else if (stateName === 'backend_unavailable') {
    $('#statusText').textContent = 'Workbench backend unavailable';
    detail.textContent = 'Restart Local AI Workbench';
    action.hidden = true;
  } else {
    $('#statusText').textContent = 'Ollama offline';
  }
}

async function health() {
  const response = await j('/api/health');
  if (typeof response.version === 'string') $('#workbenchVersion').textContent = response.version;
  const runtime = response.ollama_status || {
    state: response.ollama ? 'connected' : 'offline',
    connected: Boolean(response.ollama),
    model_count: 0,
  };
  const online = ['connected', 'no_models', 'health_delayed', 'model_loading', 'generating'];
  const becameConnected = !online.includes(lastOllamaState) && online.includes(runtime.state);
  renderOllamaStatus(runtime);
  lastOllamaState = runtime.state;
  if (becameConnected) await loadModels().catch(() => {});
  return runtime;
}

function scheduleOllamaPoll(delay = 5000) {
  if (ollamaPollTimer) window.clearTimeout(ollamaPollTimer);
  ollamaPollTimer = window.setTimeout(refreshOllamaStatus, delay);
}

async function refreshOllamaStatus() {
  if (ollamaHealthInFlight) return;
  ollamaHealthInFlight = true;
  try {
    const runtime = await health();
    scheduleOllamaPoll(['starting', 'health_delayed'].includes(runtime.state) ? 2000 : 5000);
  } catch {
    renderOllamaStatus({ state: 'backend_unavailable' });
    lastOllamaState = 'backend_unavailable';
    scheduleOllamaPoll(5000);
  } finally {
    ollamaHealthInFlight = false;
  }
}

async function getLocalCsrfToken(signal, refresh = false) {
  if (signal?.aborted) throw signal.reason;
  if (localCsrfToken && !refresh) return localCsrfToken;
  if (!localSessionRequest) {
    localSessionRequest = j('/api/local-session').then(session => {
      localCsrfToken = session.csrf_token;
    }).finally(() => { localSessionRequest = null; });
  }
  await localSessionRequest;
  if (signal?.aborted) throw signal.reason;
  return localCsrfToken;
}

async function startOllama() {
  if (ollamaStartInFlight) return;
  ollamaStartInFlight = true;
  renderOllamaStatus({ state: 'starting' });
  try {
    const csrfToken = await getLocalCsrfToken();
    const runtime = await j('/api/ollama/start', {
      method: 'POST',
      headers: { 'X-CSRF-Token': csrfToken },
    });
    renderOllamaStatus(runtime);
    lastOllamaState = runtime.state;
    if (['connected', 'no_models'].includes(runtime.state)) await loadModels().catch(() => {});
    scheduleOllamaPoll(runtime.state === 'starting' ? 1000 : 5000);
  } catch (error) {
    localCsrfToken = '';
    renderOllamaStatus({
      state: 'error',
      error: error.message || 'The startup request failed.',
    });
    lastOllamaState = 'error';
    scheduleOllamaPoll(5000);
  } finally {
    ollamaStartInFlight = false;
    $('#startOllama').disabled = false;
  }
}

async function loadModels(options = {}) {
  const x = await j('/api/models', options);
  if (x.error || !Array.isArray(x.models)) {
    throw new Error('The installed-model inventory is unavailable. Check Ollama and retry.');
  }
  const s = $('#modelSelect');
  installed = new Set((x.models || []).map((m) => m.name));
  const old = s.value;
  const activeModel = getActiveConversation()?.model || '';
  installedSizes.clear();
  x.models.forEach(model => installedSizes.set(modelInventoryKey(model.name || model.model), model.size));
  $('#installedLibrary').textContent = x.models.length
    ? 'Installed locally · ' + x.models.map(model => (model.name || model.model) + ' (' + (formatBytes(model.size) || 'size unknown') + ')').join(' · ')
    : 'No installed models reported by Ollama.';

  s.innerHTML = '';
  if (!x.models.length) {
    s.innerHTML = '<option>No models installed</option>';
    $('#send').disabled = true;
    return x.models;
  }

  s.add(new Option('Select local model…', ''));
  x.models.forEach((m) => s.add(new Option(`${m.name} (${formatBytes(m.size)})`, m.name)));

  if (installed.has(activeModel)) s.value = activeModel;
  else if (installed.has(old)) s.value = old;

  $('#send').disabled = false;
  return x.models;
}

function formatBytes(n) {
  if (!Number.isFinite(n) || n < 0) return '';
  if (n === 0) return '0 B';
  const u = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  const i = Math.min(Math.floor(Math.log(n) / Math.log(1024)), 4);
  return `${(n / 1024 ** i).toFixed(i > 2 ? 1 : 0)} ${u[i]}`;
}

function renderAssistantMarkdown(content) {
  const text = String(content ?? '');
  if (text.length > 65536) return '<pre class="plain-response">' + esc(text) + '</pre>';
  return DOMPurify.sanitize(markdown.render(text), {
    ALLOWED_TAGS: ['p', 'br', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'pre', 'code',
      'ul', 'ol', 'li', 'em', 'strong', 's', 'hr', 'a', 'table', 'thead', 'tbody', 'tr', 'th', 'td'],
    ALLOWED_ATTR: ['href', 'title', 'class', 'start'],
    ALLOW_DATA_ATTR: false,
    ALLOW_ARIA_ATTR: false,
  });
}

function addCodeCopyButtons(container) {
  container.querySelectorAll('pre>code').forEach((code) => {
    const pre = code.parentElement;
    if (pre.querySelector('.copy-code')) return;
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'copy-code';
    button.title = 'Copy code';
    button.textContent = 'Copy';
    pre.appendChild(button);
  });
}

function formatElapsed(ms) {
  const total = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
}

function formatSeconds(ms) {
  return `${(ms / 1000).toFixed(1)}s`;
}

function updateChatStatus() {
  if (!chatLifecycle.active) return;
  $('#chatStatusTime').textContent = formatElapsed(performance.now() - chatLifecycle.startedAt);
}

function startChatLifecycle() {
  chatLifecycle.active = true;
  chatLifecycle.label = 'Preparing model...';
  chatLifecycle.kind = 'active';
  chatLifecycle.startedAt = performance.now();
  chatLifecycle.firstTokenAt = 0;
  chatLifecycle.cancelRequested = false;
  $('#chatStatus').hidden = false;
  $('#chatStatus').className = 'chat-status active';
  $('#chatStatusLabel').textContent = chatLifecycle.label;
  updateChatStatus();
  chatLifecycle.timerId = window.setInterval(updateChatStatus, 250);
}

function setChatLifecycleLabel(label) {
  chatLifecycle.label = label;
  $('#chatStatusLabel').textContent = label;
  updateChatStatus();
}

function finishChatLifecycle(kind, label, summary) {
  if (chatLifecycle.timerId) {
    window.clearInterval(chatLifecycle.timerId);
    chatLifecycle.timerId = null;
  }
  chatLifecycle.active = false;
  chatLifecycle.kind = kind;
  $('#chatStatus').hidden = false;
  $('#chatStatus').className = `chat-status ${kind}`;
  $('#chatStatusLabel').textContent = label;
  $('#chatStatusTime').textContent = summary || '';
}

function resetChatLifecycleUi() {
  if (chatLifecycle.timerId) {
    window.clearInterval(chatLifecycle.timerId);
    chatLifecycle.timerId = null;
  }
  chatLifecycle.active = false;
  chatLifecycle.label = '';
  chatLifecycle.kind = '';
  chatLifecycle.startedAt = 0;
  chatLifecycle.firstTokenAt = 0;
  chatLifecycle.cancelRequested = false;
  $('#chatStatus').hidden = true;
  $('#chatStatus').className = 'chat-status';
  $('#chatStatusLabel').textContent = '';
  $('#chatStatusTime').textContent = '';
}

function completeChatLifecycle() {
  const total = performance.now() - chatLifecycle.startedAt;
  const ttft = chatLifecycle.firstTokenAt ? chatLifecycle.firstTokenAt - chatLifecycle.startedAt : null;
  finishChatLifecycle(
    'complete',
    'Completed',
    `Completed in ${formatSeconds(total)}${ttft === null ? '' : ` · First token ${formatSeconds(ttft)}`}`,
  );
}

function stopChatLifecycle() {
  finishChatLifecycle('stopped', 'Stopped', '');
}

function failChatLifecycle(label) {
  finishChatLifecycle('error', label, '');
}

async function chatResponseError(response) {
  let code = 'backend_error';
  let message = 'The Workbench backend rejected the request.';
  try {
    const payload = await response.json();
    const detail = payload?.detail;
    if (detail && typeof detail === 'object') {
      code = detail.code || code;
      message = detail.message || message;
    }
  } catch (_error) {
    // Keep the safe fallback; never display raw server or HTML error bodies.
  }
  const error = new Error(message);
  error.kind = code;
  return error;
}

function chatFailureLabel(error, responseStarted, hasPartialResponse) {
  const labels = {
    ollama_unavailable: 'Ollama unavailable',
    model_load_failed: 'Model could not be loaded',
    ollama_inference_failed: 'Ollama inference failed',
    context_overflow: 'Context exceeded. Increase context or start a new conversation.',
    context_unsupported: 'Context is unsupported for this model or runtime. Choose a smaller supported value or Runtime default.',
  };
  if (labels[error.kind]) return labels[error.kind];
  if (responseStarted || hasPartialResponse) return 'Stream interrupted';
  if (error.kind === 'backend_error') return 'Backend error';
  return 'Backend unavailable';
}

function setRequestControls(active) {
  $('#stop').hidden = !active;
  $('#send').hidden = active;
  $('#newChat').disabled = active;
}

function stopChat() {
  if (!requestInFlight) return;
  chatLifecycle.cancelRequested = true;
  stopChatLifecycle();
  controller?.abort();
}

function saveWorkspace() {
  localStorage.setItem(WORKSPACE_KEY, JSON.stringify(state.workspace));
}

function getActiveConversation() {
  return state.workspace.conversations.find(
    (conversation) => conversation.id === state.workspace.activeConversationId,
  ) || null;
}

function saveActiveConversation({ touch = true } = {}) {
  const conversation = getActiveConversation();
  if (!conversation) return;
  conversation.messages = state.messages;
  if (touch) conversation.updatedAt = isoNow();
  const model = $('#modelSelect')?.value || '';
  if (model && model !== 'No models installed') conversation.model = model;
  saveWorkspace();
  renderSidebar();
}

function ensureConversationForSend(model, firstPrompt) {
  let conversation = getActiveConversation();
  if (conversation) return conversation;

  const now = isoNow();
  conversation = {
    id: makeId('chat'),
    title: deriveTitle(firstPrompt),
    createdAt: now,
    updatedAt: now,
    pinned: false,
    projectId: null,
    model,
    messages: [],
  };
  state.workspace.conversations.push(conversation);
  state.workspace.activeConversationId = conversation.id;
  state.messages = conversation.messages;
  saveWorkspace();
  renderSidebar();
  return conversation;
}

function switchTab(tabName) {
  $$('.nav,.tab').forEach((element) => element.classList.remove('active'));
  const nav = $(`.nav[data-tab="${tabName}"]`);
  const tab = $(`#${tabName}`);
  nav?.classList.add('active');
  tab?.classList.add('active');
  if (tabName === 'models' && !searchRows.length) searchCatalog();
  if (tabName === 'settings') showRuntimeContext();
}

function startNewChat() {
  if (requestInFlight) return;
  closeContextMenu();
  state.workspace.activeConversationId = null;
  state.messages = [];
  saveWorkspace();
  resetChatLifecycleUi();
  render();
  renderSidebar();
  switchTab('chat');
  $('#prompt').focus();
}

function openConversation(id) {
  if (requestInFlight) return;
  const conversation = state.workspace.conversations.find((item) => item.id === id);
  if (!conversation) return;

  state.workspace.activeConversationId = conversation.id;
  state.messages = conversation.messages;
  saveWorkspace();
  resetChatLifecycleUi();
  render();
  renderSidebar();
  switchTab('chat');

  if (installed.has(conversation.model)) $('#modelSelect').value = conversation.model;
  else if (conversation.model) $('#modelSelect').value = '';
}

function sortByUpdatedDesc(items) {
  return [...items].sort((a, b) => String(b.updatedAt).localeCompare(String(a.updatedAt)));
}

function conversationMatches(conversation, filter) {
  if (!filter) return true;
  return conversation.title.toLowerCase().includes(filter.toLowerCase());
}

function createConversationRow(conversation) {
  const row = document.createElement('div');
  row.className = `chat-row${conversation.id === state.workspace.activeConversationId ? ' active' : ''}`;
  row.dataset.chatId = conversation.id;

  const open = document.createElement('button');
  open.type = 'button';
  open.className = 'chat-open';
  open.dataset.action = 'open-chat';
  open.dataset.chatId = conversation.id;
  open.title = conversation.title;

  const title = document.createElement('span');
  title.className = 'chat-title';
  title.textContent = conversation.title;
  open.appendChild(title);

  const more = document.createElement('button');
  more.type = 'button';
  more.className = 'chat-more';
  more.dataset.action = 'chat-menu';
  more.dataset.chatId = conversation.id;
  more.title = `Actions for ${conversation.title}`;
  more.setAttribute('aria-label', `Actions for ${conversation.title}`);
  more.textContent = '•••';

  row.append(open, more);
  return row;
}

function renderConversationList(container, conversations, emptyText = '') {
  container.innerHTML = '';
  if (!conversations.length) {
    if (emptyText) {
      const empty = document.createElement('div');
      empty.className = 'sidebar-empty';
      empty.textContent = emptyText;
      container.appendChild(empty);
    }
    return;
  }
  conversations.forEach((conversation) => container.appendChild(createConversationRow(conversation)));
}

function renderProjects(filter) {
  const box = $('#projectsList');
  box.innerHTML = '';

  if (!state.workspace.projects.length) {
    const empty = document.createElement('div');
    empty.className = 'sidebar-empty';
    empty.textContent = 'No projects yet';
    box.appendChild(empty);
    return;
  }

  const projects = [...state.workspace.projects].sort((a, b) => a.name.localeCompare(b.name));
  projects.forEach((project) => {
    const allProjectChats = sortByUpdatedDesc(
      state.workspace.conversations.filter(
        (conversation) => conversation.projectId === project.id && !conversation.pinned,
      ),
    );
    const projectNameMatches = filter && project.name.toLowerCase().includes(filter.toLowerCase());
    const chats = filter && !projectNameMatches
      ? allProjectChats.filter((conversation) => conversationMatches(conversation, filter))
      : allProjectChats;

    if (filter && !projectNameMatches && !chats.length) return;

    const projectEl = document.createElement('div');
    projectEl.className = 'project-group';

    const header = document.createElement('div');
    header.className = 'project-row';

    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'project-toggle';
    toggle.dataset.action = 'toggle-project';
    toggle.dataset.projectId = project.id;
    toggle.title = project.collapsed ? `Expand ${project.name}` : `Collapse ${project.name}`;

    const chevron = document.createElement('span');
    chevron.className = 'project-chevron';
    chevron.textContent = filter || !project.collapsed ? '⌄' : '›';

    const name = document.createElement('span');
    name.className = 'project-name';
    name.textContent = project.name;

    const count = document.createElement('span');
    count.className = 'project-count';
    count.textContent = String(allProjectChats.length);

    toggle.append(chevron, name, count);

    const more = document.createElement('button');
    more.type = 'button';
    more.className = 'project-more';
    more.dataset.action = 'project-menu';
    more.dataset.projectId = project.id;
    more.title = `Actions for ${project.name}`;
    more.setAttribute('aria-label', `Actions for ${project.name}`);
    more.textContent = '•••';

    header.append(toggle, more);
    projectEl.appendChild(header);

    const list = document.createElement('div');
    list.className = 'chat-list project-chat-list';
    const expanded = Boolean(filter) || !project.collapsed;
    list.hidden = !expanded;
    if (expanded) renderConversationList(list, chats, filter ? '' : 'No chats yet');
    projectEl.appendChild(list);

    box.appendChild(projectEl);
  });

  if (!box.children.length) {
    const empty = document.createElement('div');
    empty.className = 'sidebar-empty';
    empty.textContent = 'No matching projects';
    box.appendChild(empty);
  }
}

function renderSidebar() {
  const filter = sidebarFilter.trim();
  const conversations = state.workspace.conversations;

  const pinned = sortByUpdatedDesc(
    conversations.filter((conversation) => conversation.pinned && conversationMatches(conversation, filter)),
  );
  $('#pinnedSection').hidden = pinned.length === 0;
  renderConversationList($('#pinnedChats'), pinned);

  renderProjects(filter);

  const recent = sortByUpdatedDesc(
    conversations.filter(
      (conversation) => !conversation.pinned
        && !conversation.projectId
        && conversationMatches(conversation, filter),
    ),
  );
  renderConversationList($('#recentChats'), recent, filter ? 'No matching chats' : 'No chats yet');
}

function render() {
  const box = $('#messages');
  box.innerHTML = state.messages.length
    ? ''
    : '<div class="hero"><h1>Your local AI workbench</h1><p>Find a local model in Model Library, install it with Ollama, then start chatting.</p></div>';

  state.messages.forEach((message) => {
    const d = document.createElement('div');
    d.className = `msg ${message.role}`;
    if (message.role === 'assistant') {
      d.innerHTML = renderAssistantMarkdown(message.content);
      addCodeCopyButtons(d);
      const label = { stopped: 'Response stopped', interrupted: 'Response interrupted', failed: 'Response failed' }[message.response_status];
      if (label) {
        const status = document.createElement('small');
        status.className = 'muted';
        status.textContent = label;
        d.appendChild(status);
      }
    } else {
      d.textContent = message.content;
    }
    box.appendChild(d);
  });

  box.scrollTop = box.scrollHeight;
}

async function readChatEvents(response, showText) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  const structured = response.headers?.get('content-type')?.includes('application/x-ndjson');
  let buffer = '';
  let completed = false;
  let metrics = null;
  function process(line) {
    if (!line.trim()) return;
    const event = JSON.parse(line);
    if (completed) throw new Error('Unexpected chat data after completion.');
    if (event.type === 'text' && typeof event.text === 'string') showText(event.text);
    else if (event.type === 'done') {
      completed = true;
      metrics = event.metrics || null;
    } else {
      const failure = new Error('Ollama could not finish the response.');
      failure.kind = event.code || 'stream_interrupted';
      throw failure;
    }
  }
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      const data = decoder.decode(value, { stream: true });
      if (!structured) showText(data);
      else {
        buffer += data;
        const lines = buffer.split('\n');
        buffer = lines.pop();
        lines.forEach(process);
      }
    }
    const tail = decoder.decode();
    if (structured) {
      process(buffer + tail);
      if (!completed) {
        const error = new Error('Response stopped before the terminal event.');
        error.kind = 'stream_interrupted';
        throw error;
      }
    } else if (tail) showText(tail);
    return metrics;
  } finally {
    try { await reader.cancel(); } catch { /* the browser may already have aborted */ }
    reader.releaseLock();
  }
}

async function send() {
  const p = $('#prompt').value.trim();
  const model = $('#modelSelect').value;
  if (requestInFlight || !p || !model || model === 'No models installed') return;

  ensureConversationForSend(model, p);
  requestInFlight = true;
  startChatLifecycle();
  setRequestControls(true);

  state.messages.push({ role: 'user', content: p });
  $('#prompt').value = '';
  saveActiveConversation();
  render();

  const assistant = { role: 'assistant', content: '', response_status: 'streaming' };
  pendingAssistant = assistant;
  state.messages.push(assistant);
  saveWorkspace();
  render();

  controller = new AbortController();
  let responseStarted = false;

  try {
    const csrf = await getLocalCsrfToken(controller.signal, true);
    const r = await fetch('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
      signal: controller.signal,
      body: JSON.stringify({
        model,
        messages: state.messages.slice(0, -1).filter(message => message.role !== 'assistant' || message.content)
          .map(({ role, content }) => ({ role, content })),
        ...state.settings,
        events: true,
      }),
    });

    if (!r.ok) {
      if (r.status === 403) localCsrfToken = '';
      throw await chatResponseError(r);
    }
    responseStarted = true;

    setChatLifecycleLabel('Processing prompt...');
    let lastSaved = 0;
    const metrics = await readChatEvents(r, (chunk) => {
      if (chunk.trim() && !chatLifecycle.firstTokenAt) {
        chatLifecycle.firstTokenAt = performance.now();
        setChatLifecycleLabel('Generating response...');
      }
      assistant.content += chunk;
      if (performance.now() - lastSaved > 1000) {
        saveWorkspace();
        lastSaved = performance.now();
      }
      render();
    });

    if (!assistant.content.trim()) {
      const error = new Error('Ollama returned no response.');
      error.kind = 'ollama_inference_failed';
      throw error;
    }
    assistant.response_status = 'complete';
    if (metrics) assistant.response_metrics = metrics;
    completeChatLifecycle();
  } catch (e) {
    if (e.name === 'AbortError' || chatLifecycle.cancelRequested) {
      assistant.response_status = 'stopped';
      if (chatLifecycle.active) stopChatLifecycle();
    } else {
      assistant.response_status = responseStarted ? 'interrupted' : 'failed';
      failChatLifecycle(chatFailureLabel(e, responseStarted, Boolean(assistant.content)));
    }
  } finally {
    pendingAssistant = null;
    controller = null;
    requestInFlight = false;
    setRequestControls(false);
    saveActiveConversation();
    render();
  }
}

async function searchCatalog() {
  const box = $('#catalog');
  const q = $('#modelQuery').value.trim();
  box.innerHTML = '<div class="empty">Searching Ollama…</div>';
  try {
    const x = await j(`/api/catalog/search?q=${encodeURIComponent(q)}`);
    searchRows = x.models || [];
    renderFamilies();
  } catch (e) {
    box.innerHTML = `<div class="empty">Search failed: ${esc(e.message)}</div>`;
  }
}

function renderFamilies() {
  const box = $('#catalog');
  const rows = [...searchRows];
  if ($('#sortModels').value === 'name') rows.sort((a, b) => a.name.localeCompare(b.name));
  else rows.sort((a, b) => (b.downloads_value ?? -1) - (a.downloads_value ?? -1));

  if (!rows.length) {
    box.innerHTML = '<div class="empty">No matching Ollama models found. Try another model family name.</div>';
    return;
  }

  box.innerHTML = '';
  rows.forEach((m) => {
    const d = document.createElement('article');
    d.className = 'family';
    d.innerHTML = `<div class="family-summary"><div><h3>${esc(m.name)}</h3><div class="chips">${(m.capabilities || []).map((c) => `<span class="chip">${esc(c)}</span>`).join('')}</div><p>${esc(m.description || 'Ollama model family')}</p><div class="meta">${m.downloads ? `Downloads: ${esc(m.downloads)}` : ''}${m.updated ? ` · Updated ${esc(m.updated)}` : ''}</div></div><button class="details">Show variants</button></div><div class="variants" hidden></div>`;
    const details = d.querySelector('.meta');
    if (!m.downloads) details.append(' · Downloads unavailable');
    if (m.parameters?.length) details.append(' · Parameter sizes ' + m.parameters.join(', '));
    if (m.variants != null) details.append(' · ' + m.variants + ' tags');
    d.querySelector('.details').onclick = () => toggleDetail(m, d);
    box.appendChild(d);
  });
}

async function toggleDetail(m, card) {
  const area = card.querySelector('.variants');
  const btn = card.querySelector('.details');
  if (!area.hidden) {
    area.hidden = true;
    btn.textContent = 'Show variants';
    return;
  }

  area.hidden = false;
  btn.textContent = 'Hide variants';
  if (area.dataset.loaded) return;
  area.innerHTML = '<div class="meta variants-message">Loading published Ollama variants…</div>';

  try {
    const x = await j(`/api/catalog/model/${encodeURIComponent(m.name)}`);
    const variants = $('#localOnly').checked ? x.local_variants : x.variants;
    area.innerHTML = '';
    if (!variants.length) {
      area.innerHTML = '<div class="meta variants-message">No locally downloadable variants with published size were found.</div>';
      return;
    }
    variants.forEach((v) => area.appendChild(variantRow(v)));
    area.dataset.loaded = '1';
  } catch (e) {
    area.innerHTML = `<div class="meta variants-message">Could not load variants: ${esc(e.message)}</div>`;
  }
}

function variantRow(v) {
  const row = document.createElement('div');
  row.className = 'variant';
  const localSize = installedSizes.get(modelInventoryKey(v.tag));
  const isInstalled = installed.has(v.tag) || installedSizes.has(modelInventoryKey(v.tag));
  row.innerHTML = `<div class="variant-name">${esc(v.tag)}</div><div>${esc(v.size)}</div><div>${esc(v.context)} context</div><div>${esc(v.input)}</div><div>${isInstalled ? '<span class="installed">✓ Installed</span>' : v.local ? '<button class="pull">Download</button>' : '<span class="meta">Cloud / unavailable locally</span>'}</div><div class="progress"><div class="bar"></div></div><div class="meta ptext">${esc(v.updated || '')}</div>`;
  if (localSize && row.querySelector('.ptext')) row.querySelector('.ptext').textContent = 'Installed size ' + formatBytes(localSize);
  const b = row.querySelector('.pull');
  if (b) b.onclick = () => pull(v.tag, row, v.size);
  return row;
}

function modelInventoryKey(name) {
  const parts = String(name || '').split('/');
  const modelTag = parts.pop().split(':');
  const namespace = parts.pop() || 'library';
  const host = parts.pop() || 'registry.ollama.ai';
  return `${host.toLowerCase()}/${namespace.toLowerCase()}/${modelTag[0].toLowerCase()}:${modelTag[1] || 'latest'}`;
}

function downloadFailureMessage(event) {
  const messages = {
    download_disk_full: 'The model drive is full. Free disk space on that drive, then retry.',
    download_permission_denied: 'Ollama cannot write to its model directory. Check its permissions, then retry.',
    download_access_denied: 'Ollama could not access this model. Check the model name and registry access.',
    download_not_found: 'The model or tag was not found. Choose an available variant.',
    download_network_error: 'The download connection failed. Check the network and Ollama, then retry.',
    download_interrupted: 'The download connection was interrupted. Check the network and Ollama, then retry.',
    download_incomplete: 'The download ended before completion. Check the connection and retry.',
    download_verification_failed: 'Completion could not be verified. Check Ollama and retry to verify the model.',
    download_model_missing: 'The requested model is not installed. Check Ollama logs and retry.',
    download_invalid_stream: 'Ollama returned invalid download progress. Check Ollama and retry.',
  };
  if (messages[event.code]) return messages[event.code];
  // Also recognize older backends' raw error events, without displaying them.
  if (/disk full|no space left|not enough space/i.test(String(event.error))) return messages.download_disk_full;
  return 'Ollama could not finish the download. Check Ollama logs and retry.';
}

async function pull(name, row, publishedSize = 'Unknown') {
  const key = modelInventoryKey(name);
  if (activeDownloads.has(key)) return;
  const b = row.querySelector('.pull');
  const bar = row.querySelector('.bar');
  const txt = row.querySelector('.ptext');
  const originalClick = b.onclick;
  const downloadController = new AbortController();
  activeDownloads.set(key, downloadController);
  let approval;
  try {
    approval = await confirmModelDownload(name, publishedSize);
    if (!approval) {
      activeDownloads.delete(key);
      return;
    }
  } catch {
    activeDownloads.delete(key);
    txt.textContent = 'Could not review the download. Retry after checking Workbench.';
    return;
  }
  let reader;
  let complete = false;
  b.disabled = false;
  b.textContent = 'Cancel';
  b.onclick = () => {
    downloadController.abort();
    b.disabled = true;
    txt.textContent = 'Cancelling download…';
  };
  bar.style.width = '0%';
  txt.textContent = 'Starting download…';

  try {
    const csrfToken = await getLocalCsrfToken(downloadController.signal);
    const r = await fetch('/api/pull', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken },
      body: JSON.stringify({ name, informed: true, ...approval }),
      signal: downloadController.signal,
    });
    if (!r.ok) {
      if (r.status === 403) {
        localCsrfToken = '';
        throw new Error('The local session expired or was rejected. Retry to establish a new session.');
      }
      if (r.status === 409) {
        const result = await r.json();
        throw new Error(typeof result.detail === 'string' ? result.detail : 'The download is blocked.');
      }
      throw new Error(r.status === 400 || r.status === 422
        ? 'The model name or tag is invalid. Choose an available variant.'
        : 'The Workbench download request failed. Check the backend and Ollama, then retry.');
    }
    if (!r.body) throw new Error('The download response is missing. Check the backend and retry.');

    reader = r.body.getReader();
    const dec = new TextDecoder('utf-8', { fatal: true });
    let buf = '';
    let verifiedTerminal = false;
    function progress(line) {
      if (!line.trim()) return;
      let event;
      try { event = JSON.parse(line); } catch {
        throw new Error('The download progress was incomplete or invalid. Retry the download.');
      }
      if (!event || typeof event !== 'object' || Array.isArray(event)) {
        throw new Error('The download progress was invalid. Retry the download.');
      }
      if (event.error) throw new Error(downloadFailureMessage(event));
      if (event.status === 'success') {
        if (event.verified !== true || modelInventoryKey(event.name) !== key) {
          throw new Error('Download completion was not verified by Workbench. Retry using the current backend.');
        }
        verifiedTerminal = true;
        txt.textContent = 'Verifying installed model…';
      } else {
        if (verifiedTerminal || typeof event.status !== 'string' || !event.status) {
          throw new Error('The download progress was invalid. Retry the download.');
        }
        txt.textContent = event.status;
        if (Number.isFinite(event.total) && event.total > 0 && Number.isFinite(event.completed)) {
          bar.style.width = `${Math.max(0, Math.min(100, Math.round((event.completed / event.total) * 100)))}%`;
        }
      }
    }
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const lines = buf.split('\n');
      buf = lines.pop();
      lines.forEach(progress);
    }
    buf += dec.decode();
    if (buf.trim()) progress(buf);
    if (!verifiedTerminal) throw new Error('The download ended before verified completion. Check Ollama and retry.');
    const inventory = await loadModels({ signal: downloadController.signal });
    if (!inventory.some((model) => modelInventoryKey(model.name || model.model) === key)) {
      throw new Error('The requested model is not installed. Check Ollama logs and retry.');
    }
    if (downloadController.signal.aborted) throw new DOMException('Cancelled', 'AbortError');

    complete = true;
    txt.textContent = 'Installed successfully.';
    bar.style.width = '100%';
    b.replaceWith(Object.assign(document.createElement('span'), {
      className: 'installed',
      textContent: '✓ Installed',
    }));
  } catch (e) {
    if (downloadController.signal.aborted || e.name === 'AbortError') {
      txt.textContent = 'Download cancelled. Ollama may retain partial data; Retry when ready.';
    } else if (e instanceof TypeError) {
      txt.textContent = 'Download connection failed or was interrupted. Check the network and Workbench, then retry.';
    } else {
      txt.textContent = `Download failed: ${e.message}`;
    }
    bar.style.width = '0%';
  } finally {
    if (!complete) downloadController.abort();
    if (reader) {
      try { await reader.cancel(); } catch { /* The connection may already be closed. */ }
      try { reader.releaseLock(); } catch { /* Keep Retry available after a failed reader. */ }
    }
    activeDownloads.delete(key);
    b.onclick = originalClick;
    b.textContent = 'Retry';
    b.disabled = false;
  }
}

async function confirmModelDownload(name, publishedSize) {
  const dialog = $('#pullDialog');
  if (dialog.open) return false;
  const details = $('#pullDialogDetails');
  const confirm = $('#pullDialogConfirm');
  const terms = $('#pullDialogTerms');
  const request = new AbortController();
  const contextLength = state.settings.context_length || 4096;
  let approval = null;
  details.textContent = 'Checking storage and hardware for ' + name + '…';
  dialog.returnValue = 'cancel';
  confirm.disabled = true;
  terms.hidden = true;
  const decision = new Promise(resolve => dialog.addEventListener('close', () => {
    request.abort();
    resolve(dialog.returnValue === 'download' && !confirm.disabled ? approval : null);
  }, { once: true }));
  dialog.showModal();
  async function review() {
    try {
      const signal = request.signal;
      const csrf = await getLocalCsrfToken(signal);
      const response = await fetch('/api/pull/preview', {
        method: 'POST', credentials: 'same-origin', signal,
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
        body: JSON.stringify({ name, context_length: contextLength }),
      });
      if (response.status === 403) localCsrfToken = '';
      if (!response.ok) throw new Error('Download review unavailable');
      const info = await response.json();
      if (signal.aborted) return;
      const estimated = info.estimated_bytes
        ? (info.estimated_bytes / 1e9).toFixed(2) + ' GB (decimal estimate)'
        : publishedSize === 'Unknown' ? 'Unknown' : publishedSize + ' (published estimate)';
      const lines = [
        name,
        'Estimated download: ' + estimated,
        'Configured storage: ' + (info.configured_path || 'Unknown'),
        info.effective_path ? 'Effective storage: ' + info.effective_path : 'Effective storage is unknown. Check the running Ollama service’s model drive before continuing.',
        'Free space on effective drive: ' + (formatBytes(info.free_bytes) || 'Unknown'),
        info.reason || 'Hardware suitability is unknown.',
      ];
      details.replaceChildren(...lines.map(line => {
        const paragraph = document.createElement('p');
        paragraph.textContent = line;
        return paragraph;
      }));
      if (info.model_card) {
        terms.href = info.model_card;
        terms.hidden = false;
      }
      approval = typeof info.confirmation === 'string'
        ? { confirmation: info.confirmation, context_length: contextLength } : null;
      confirm.disabled = info.blocked === true || !approval;
    } catch {
      if (!request.signal.aborted) details.textContent = 'Could not review this model. Close and retry before downloading.';
    }
  }
  void review();
  return decision;
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  })[c]);
}

function closeContextMenu() {
  const menu = $('#contextMenu');
  menu.hidden = true;
  menu.innerHTML = '';
}

function positionContextMenu(anchor) {
  const menu = $('#contextMenu');
  const rect = anchor.getBoundingClientRect();
  menu.hidden = false;
  const menuRect = menu.getBoundingClientRect();
  const gap = 6;
  let left = rect.right + gap;
  let top = rect.top;

  if (left + menuRect.width > window.innerWidth - 8) left = rect.left - menuRect.width - gap;
  if (top + menuRect.height > window.innerHeight - 8) top = window.innerHeight - menuRect.height - 8;
  if (top < 8) top = 8;

  menu.style.left = `${Math.max(8, left)}px`;
  menu.style.top = `${top}px`;
}

function addMenuButton(menu, label, action, { danger = false, disabled = false } = {}) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = `context-menu-item${danger ? ' danger' : ''}`;
  button.textContent = label;
  button.disabled = disabled;
  button.addEventListener('click', async () => {
    closeContextMenu();
    await action();
  });
  menu.appendChild(button);
}

function addMenuLabel(menu, label) {
  const el = document.createElement('div');
  el.className = 'context-menu-label';
  el.textContent = label;
  menu.appendChild(el);
}

function addMenuDivider(menu) {
  const divider = document.createElement('div');
  divider.className = 'context-menu-divider';
  menu.appendChild(divider);
}

function openChatMenu(anchor, conversationId) {
  if (requestInFlight) return;
  const conversation = state.workspace.conversations.find((item) => item.id === conversationId);
  if (!conversation) return;

  const menu = $('#contextMenu');
  menu.innerHTML = '';

  addMenuButton(menu, conversation.pinned ? 'Unpin chat' : 'Pin chat', () => {
    conversation.pinned = !conversation.pinned;
    saveWorkspace();
    renderSidebar();
  });

  addMenuButton(menu, 'Rename', async () => {
    const name = await askForName('Rename chat', 'Chat title', conversation.title);
    if (!name) return;
    conversation.title = name;
    saveWorkspace();
    renderSidebar();
  });

  addMenuDivider(menu);
  addMenuLabel(menu, 'Move to project');

  addMenuButton(menu, 'Recent (no project)', () => {
    conversation.projectId = null;
    saveWorkspace();
    renderSidebar();
  }, { disabled: !conversation.projectId });

  state.workspace.projects
    .slice()
    .sort((a, b) => a.name.localeCompare(b.name))
    .forEach((project) => {
      addMenuButton(menu, project.name, () => {
        conversation.projectId = project.id;
        saveWorkspace();
        renderSidebar();
      }, { disabled: conversation.projectId === project.id });
    });

  addMenuButton(menu, 'Create project…', async () => {
    const name = await askForName('New project', 'Project name', '');
    if (!name) return;
    const project = createProject(name);
    conversation.projectId = project.id;
    saveWorkspace();
    renderSidebar();
  });

  addMenuDivider(menu);
  addMenuButton(menu, 'Delete chat', () => {
    if (!window.confirm(`Delete “${conversation.title}”? This cannot be undone.`)) return;
    state.workspace.conversations = state.workspace.conversations.filter((item) => item.id !== conversation.id);
    if (state.workspace.activeConversationId === conversation.id) {
      state.workspace.activeConversationId = null;
      state.messages = [];
      resetChatLifecycleUi();
      render();
    }
    saveWorkspace();
    renderSidebar();
  }, { danger: true });

  positionContextMenu(anchor);
}

function createProject(name) {
  const now = isoNow();
  const project = {
    id: makeId('project'),
    name,
    createdAt: now,
    updatedAt: now,
    collapsed: false,
  };
  state.workspace.projects.push(project);
  return project;
}

function openProjectMenu(anchor, projectId) {
  if (requestInFlight) return;
  const project = state.workspace.projects.find((item) => item.id === projectId);
  if (!project) return;

  const menu = $('#contextMenu');
  menu.innerHTML = '';

  addMenuButton(menu, 'Rename project', async () => {
    const name = await askForName('Rename project', 'Project name', project.name);
    if (!name) return;
    project.name = name;
    project.updatedAt = isoNow();
    saveWorkspace();
    renderSidebar();
  });

  addMenuButton(menu, 'Delete project', () => {
    if (!window.confirm(`Delete project “${project.name}”? Chats will be moved to Recent.`)) return;
    state.workspace.conversations.forEach((conversation) => {
      if (conversation.projectId === project.id) conversation.projectId = null;
    });
    state.workspace.projects = state.workspace.projects.filter((item) => item.id !== project.id);
    saveWorkspace();
    renderSidebar();
  }, { danger: true });

  positionContextMenu(anchor);
}

function askForName(title, label, initialValue = '') {
  return new Promise((resolve) => {
    nameDialogResolver = resolve;
    $('#nameDialogTitle').textContent = title;
    $('#nameDialogLabel').textContent = label;
    $('#nameDialogInput').value = initialValue;
    $('#nameDialog').showModal();
    window.setTimeout(() => {
      $('#nameDialogInput').focus();
      $('#nameDialogInput').select();
    }, 0);
  });
}

function finishNameDialog(value) {
  const resolver = nameDialogResolver;
  nameDialogResolver = null;
  $('#nameDialog').close();
  if (resolver) resolver(value || null);
}

$('#messages').addEventListener('click', async (e) => {
  const button = e.target.closest('.copy-code');
  if (!button) return;
  const code = button.parentElement.querySelector('code');
  try {
    await navigator.clipboard.writeText(code.textContent);
    button.textContent = 'Copied';
    window.setTimeout(() => { button.textContent = 'Copy'; }, 1400);
  } catch {
    button.textContent = 'Copy failed';
    window.setTimeout(() => { button.textContent = 'Copy'; }, 1400);
  }
});

$('#sidebarWorkspace').addEventListener('click', (e) => {
  const action = e.target.closest('[data-action]');
  if (!action) return;

  if (action.dataset.action === 'open-chat') {
    openConversation(action.dataset.chatId);
  } else if (action.dataset.action === 'chat-menu') {
    e.stopPropagation();
    openChatMenu(action, action.dataset.chatId);
  } else if (action.dataset.action === 'toggle-project') {
    const project = state.workspace.projects.find((item) => item.id === action.dataset.projectId);
    if (!project) return;
    project.collapsed = !project.collapsed;
    saveWorkspace();
    renderSidebar();
  } else if (action.dataset.action === 'project-menu') {
    e.stopPropagation();
    openProjectMenu(action, action.dataset.projectId);
  }
});

$$('.nav').forEach((button) => {
  button.onclick = () => switchTab(button.dataset.tab);
});

$('#send').onclick = send;
$('#stop').onclick = stopChat;
$('#startOllama').onclick = startOllama;
$('#prompt').onkeydown = (e) => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    send();
  }
};

$('#newChat').onclick = startNewChat;

$('#newProject').onclick = async () => {
  if (requestInFlight) return;
  const name = await askForName('New project', 'Project name', '');
  if (!name) return;
  createProject(name);
  saveWorkspace();
  renderSidebar();
};

$('#chatSearch').oninput = (e) => {
  sidebarFilter = e.target.value;
  renderSidebar();
};

$('#theme').onclick = () => {
  document.body.classList.toggle('dark');
  localStorage.setItem(DARK_KEY, document.body.classList.contains('dark'));
};

$('#modelSelect').onchange = () => {
  const conversation = getActiveConversation();
  if (!conversation) return;
  const value = $('#modelSelect').value;
  if (value && value !== 'No models installed') {
    conversation.model = value;
    saveWorkspace();
  }
};

$('#temp').oninput = (e) => { $('#tempVal').textContent = e.target.value; };
$('#saveSettings').onclick = () => {
  const optional = (id) => $(id).value === '' ? null : Number($(id).value);
  if (!$('#inferenceMaxTokens').checkValidity() || !$('#inferenceKeepAlive').checkValidity()) {
    $('#inferenceSettingsStatus').textContent = 'Use whole numbers in the indicated ranges.';
    return;
  }
  state.settings = normalizeInference({
    system: $('#system').value,
    temperature: +$('#temp').value,
    context_length: optional('#inferenceContext'),
    max_tokens: optional('#inferenceMaxTokens'),
    keep_alive_seconds: optional('#inferenceKeepAlive'),
  });
  localStorage.setItem(SETTINGS_KEY, JSON.stringify(state.settings));
  $('#inferenceSettingsStatus').textContent = 'Settings saved for the next response.';
  showRuntimeContext();
};

$('#resetInference').onclick = () => {
  state.settings = normalizeInference({});
  localStorage.setItem(SETTINGS_KEY, JSON.stringify(state.settings));
  showInferenceSettings();
  showRuntimeContext();
  $('#inferenceSettingsStatus').textContent = 'Default settings restored.';
};

window.addEventListener('pagehide', () => {
  if (pendingAssistant?.response_status === 'streaming') {
    pendingAssistant.response_status = 'stopped';
    controller?.abort();
    saveWorkspace();
  }
});

$('#searchForm').onsubmit = (e) => {
  e.preventDefault();
  searchCatalog();
};
$('#refreshCatalog').onclick = searchCatalog;
$('#sortModels').onchange = renderFamilies;
$('#localOnly').onchange = () => {
  document.querySelectorAll('.variants').forEach((x) => {
    x.dataset.loaded = '';
    x.hidden = true;
  });
  document.querySelectorAll('.details').forEach((x) => { x.textContent = 'Show variants'; });
};

$('#nameDialogForm').addEventListener('submit', (e) => {
  e.preventDefault();
  const value = $('#nameDialogInput').value.trim();
  if (!value) {
    $('#nameDialogInput').focus();
    return;
  }
  finishNameDialog(value);
});

$('#nameDialogCancel').onclick = () => finishNameDialog(null);
$('#nameDialog').addEventListener('cancel', (e) => {
  e.preventDefault();
  finishNameDialog(null);
});

document.addEventListener('click', (e) => {
  const menu = $('#contextMenu');
  if (!menu.hidden && !e.target.closest('#contextMenu') && !e.target.closest('.chat-more,.project-more')) {
    closeContextMenu();
  }
});

window.addEventListener('resize', closeContextMenu);
$('#sidebarWorkspace').addEventListener('scroll', closeContextMenu);

if (localStorage.getItem(DARK_KEY) === 'true') document.body.classList.add('dark');
showInferenceSettings();

render();
renderSidebar();
refreshOllamaStatus();
