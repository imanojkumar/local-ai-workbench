// Run with: node --test tests/frontend_regression.test.js
// The original application functions execute against memory-only browser mocks.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { randomUUID } = require('node:crypto');

const source = fs.readFileSync(path.join(__dirname, '../frontend/js/app.js'), 'utf8').replace(/\r\n/g, '\n');
function originalFunction(name, script = source) {
  const found = script.match(new RegExp('(?:^|\\n)((?:async )?function ' + name + '\\([^]*?\\n})'));
  assert.ok(found, `Original function ${name} exists`);
  return found[1];
}

function browser(options = {}) {
  const storage = new Map();
  const actions = new Map();
  const button = { disabled: false, textContent: 'Download', replaceWith(value) { this.replacement = value; } };
  const bar = { style: {} };
  const text = { textContent: '' };
  const row = { querySelector: selector => selector === '.pull' ? button : selector === '.bar' ? bar : text };
  const select = { value: '', innerHTML: '', add() {} };
  const menu = { innerHTML: '' };
  const statusElements = {
    '#ollamaStatus': { dataset: {} }, '#dot': {}, '#startOllama': {},
    '#statusDetail': { textContent: '' }, '#statusText': { textContent: '' },
  };
  const observations = { fetches: [], sessions: 0, inventory: 0, confirmations: 0, cancelled: 0, released: 0 };
  let reachedFetch;
  const fetching = new Promise(resolve => { reachedFetch = resolve; });
  const context = vm.createContext({
    console, Date, Math, JSON, String, Set, Map, TextDecoder, AbortController, DOMException, TypeError,
    Option: function(label, value) { this.label = label; this.value = value; },
    window: { crypto: { randomUUID }, confirm() { observations.confirmations++; return options.confirm !== false; } },
    document: { createElement: tag => tag === 'div' ? {
      innerHTML: '', querySelector(selector) {
        return selector === '.pull' && this.innerHTML.includes('<button class="pull">') ? button : null;
      },
    } : {} },
    localStorage: { getItem: k => storage.get(k) ?? null, setItem: (k,v) => storage.set(k,String(v)), removeItem: k => storage.delete(k) },
    $: selector => statusElements[selector] || (selector === '#modelSelect' ? select : selector === '#send' ? {} : menu),
    state: { workspace: { conversations: [], projects: [], activeConversationId: null }, messages: [] },
    installed: new Set(), installedSizes: new Map(), activeDownloads: new Map(), localCsrfToken: '', localSessionRequest: null, requestInFlight: false, ollamaStartInFlight: false,
    confirmModelDownload: async () => {
      observations.confirmations++;
      return options.confirm === false ? null : { confirmation: 'fixture-confirmation', context_length: 4096 };
    },
    renderSidebar() {}, render() {}, resetChatLifecycleUi() {}, positionContextMenu() {},
    addMenuButton: (_menu,label,action) => actions.set(label,action), addMenuDivider() {}, addMenuLabel() {},
    askForName: async () => 'Renamed',
    chatLifecycle: { cancelRequested: false }, stopChatLifecycle() {},
    controller: { abort() { context.aborted = true; } },
    async j(url, request = {}) {
      if (request.signal?.aborted) throw new DOMException('Cancelled', 'AbortError');
      if (url === '/api/local-session') {
        observations.sessions++;
        return { csrf_token: 'token-' + observations.sessions };
      }
      assert.equal(url, '/api/models');
      observations.inventory++;
      return options.inventory || { models: [{ name: 'qwen:test', size: 100 }] };
    },
    async fetch(url, request) {
      observations.fetches.push({ url, request });
      reachedFetch();
      if (options.block) {
        await new Promise((resolve, reject) => {
          if (request.signal.aborted) reject(new DOMException('Cancelled', 'AbortError'));
          else request.signal.addEventListener('abort', () => reject(new DOMException('Cancelled', 'AbortError')), { once: true });
        });
      }
      const status = options.statuses?.shift() || 200;
      let index = 0;
      const chunks = options.chunks || ['{"status":"success","verified":true,"name":"qwen:test"}\n'];
      return { ok: status === 200, status, body: { getReader: () => ({
        async read() {
          if (options.interrupted && index === chunks.length) throw new TypeError('connection closed');
          return index === chunks.length ? { done: true } : { done: false, value: new TextEncoder().encode(chunks[index++]) };
        },
        async cancel() { observations.cancelled++; },
        releaseLock() { observations.released++; },
      }) } };
    },
  });
  const functions = ['safeJsonParse','makeId','isoNow','deriveTitle','normalizeWorkspace','loadWorkspace','saveWorkspace','getActiveConversation','saveActiveConversation','ensureConversationForSend','conversationMatches','createProject','openChatMenu','openProjectMenu','getLocalCsrfToken','loadModels','formatBytes','modelInventoryKey','downloadFailureMessage','pull','chatResponseError','chatFailureLabel','stopChat','renderOllamaStatus','variantRow','esc'];
  const constants = source.split('\n').filter(line => /^const (WORKSPACE_KEY|LEGACY_MESSAGES_KEY|SETTINGS_KEY|DARK_KEY) =/.test(line));
  vm.runInContext(constants.join('\n') + '\n' + functions.map(name => originalFunction(name)).join('\n'), context);
  button.onclick = () => context.pull('qwen:test', row, '1GB');
  return { context, storage, actions, button, bar, text, row, observations, fetching, statusElements };
}

test('download requires explicit confirmation and carries the local CSRF session', async () => {
  const refused = browser({ confirm: false });
  await refused.button.onclick();
  assert.equal(refused.observations.fetches.length, 0);
  assert.equal(refused.observations.sessions, 0);
  const accepted = browser();
  await accepted.button.onclick();
  assert.equal(accepted.observations.confirmations, 1);
  assert.equal(accepted.observations.fetches.length, 1);
  const request = accepted.observations.fetches[0].request;
  assert.equal(request.headers['X-CSRF-Token'], 'token-1');
  assert.equal(request.credentials, 'same-origin');
  assert.deepEqual(JSON.parse(request.body), {
    name: 'qwen:test', informed: true, confirmation: 'fixture-confirmation', context_length: 4096,
  });
  assert.equal(accepted.text.textContent, 'Installed successfully.');
  assert.equal(accepted.observations.inventory, 1);
});

for (const [name, options, message] of [
  ['disk full', { chunks: ['{"error":"disk full at C:/private/path"}\n'] }, /model drive is full/],
  ['server failure', { chunks: ['{"error":"private details","code":"download_server_error"}\n'] }, /Ollama logs/],
  ['incomplete EOF', { chunks: ['{"status":"downloading"}\n'] }, /before verified completion/],
  ['empty stream', { chunks: [] }, /before verified completion/],
  ['malformed final record', { chunks: ['{"status":'] }, /incomplete or invalid/],
  ['unverified success', { chunks: ['{"status":"success"}\n'] }, /not verified/],
  ['wrong verified model', { chunks: ['{"status":"success","verified":true,"name":"other:test"}\n'] }, /not verified/],
  ['interrupted after success marker', { interrupted: true }, /interrupted/],
  ['inventory unavailable', { inventory: { models: [], error: 'Ollama is not reachable' } }, /inventory is unavailable/],
  ['requested model missing', { inventory: { models: [{ name: 'qwen:other' }] } }, /not installed/],
]) {
  test(`download never reports success: ${name}`, async () => {
    const app = browser(options);
    await app.button.onclick();
    assert.match(app.text.textContent, message);
    assert.doesNotMatch(app.text.textContent, /Installed successfully|private/);
    assert.equal(app.button.replacement, undefined);
    assert.equal(app.button.disabled, false);
    assert.equal(app.button.textContent, 'Retry');
    assert.equal(app.context.activeDownloads.size, 0);
    assert.equal(app.observations.released, 1);
  });
}

test('fragmented terminal event without final newline still requires inventory', async () => {
  const app = browser({ chunks: ['{"status":"pulling manifest"}\n{"status":"suc', 'cess","verified":true,"name":"qwen:test"}'] });
  await app.button.onclick();
  assert.equal(app.text.textContent, 'Installed successfully.');
  assert.equal(app.observations.inventory, 1);
});

test('an expired CSRF session is renewed only on explicit retry', async () => {
  const app = browser({ statuses: [403, 200] });
  await app.button.onclick();
  assert.match(app.text.textContent, /session expired or was rejected/);
  assert.equal(app.observations.fetches.length, 1);
  await app.button.onclick();
  assert.equal(app.observations.fetches.length, 2);
  assert.equal(app.observations.sessions, 2);
  assert.equal(app.observations.confirmations, 2);
  assert.equal(app.text.textContent, 'Installed successfully.');
});

test('cancel aborts the request, prevents duplicates, and preserves explicit retry', async () => {
  const options = { block: true };
  const app = browser(options);
  const pending = app.button.onclick();
  await app.fetching;
  await app.context.pull('qwen:test', app.row);
  assert.equal(app.observations.fetches.length, 1);
  app.button.onclick();
  await pending;
  assert.match(app.text.textContent, /cancelled/);
  assert.equal(app.observations.inventory, 0);
  assert.equal(app.context.activeDownloads.size, 0);
  options.block = false;
  await app.button.onclick();
  assert.equal(app.text.textContent, 'Installed successfully.');
  assert.equal(app.observations.fetches.length, 2);
});

test('inventory aliases distinguish default latest from a different tag', () => {
  const { context } = browser();
  assert.equal(context.modelInventoryKey('qwen'), context.modelInventoryKey('registry.ollama.ai/library/qwen:latest'));
  assert.notEqual(context.modelInventoryKey('qwen:test'), context.modelInventoryKey('qwen:latest'));
});

test('history migration, persistence, pins, projects and search retain their behavior', async () => {
  const app = browser();
  const { context: c, storage, actions } = app;
  storage.set('lai.messages', JSON.stringify([{ role: 'user', content: 'Legacy chat' }]));
  assert.equal(c.loadWorkspace().conversations[0].title, 'Legacy chat');
  assert.equal(storage.has('lai.messages'), false);
  assert.equal(c.loadWorkspace().conversations.length, 1);
  c.state.workspace = c.normalizeWorkspace(null);
  const chat = c.ensureConversationForSend('qwen:test', 'Research chat');
  c.state.messages.push({ role: 'user', content: 'Keep this message' });
  c.saveActiveConversation();
  assert.equal(c.loadWorkspace().conversations[0].messages[0].content, 'Keep this message');
  const project = c.createProject('Research');
  c.openChatMenu({}, chat.id);
  actions.get('Pin chat')();
  await actions.get('Rename')();
  actions.get('Research')();
  assert.equal(chat.pinned, true);
  assert.equal(chat.title, 'Renamed');
  assert.equal(chat.projectId, project.id);
  assert.equal(c.conversationMatches(chat, 'renamed'), true);
  c.openProjectMenu({}, project.id);
  await actions.get('Rename project')();
  assert.equal(project.name, 'Renamed');
  actions.get('Delete project')();
  assert.equal(c.state.workspace.conversations.length, 1);
  assert.equal(chat.projectId, null);
  assert.equal(c.state.workspace.projects.length, 0);
  c.openChatMenu({}, chat.id);
  actions.get('Delete chat')();
  assert.equal(c.state.workspace.activeConversationId, null);
  assert.equal(c.state.workspace.conversations.length, 0);
});

test('existing chat cancellation and safe failure labels are retained', async () => {
  const { context: c } = browser();
  c.requestInFlight = true;
  c.stopChat();
  assert.equal(c.aborted, true);
  assert.equal(c.chatLifecycle.cancelRequested, true);
  const error = await c.chatResponseError({ json: async () => ({ detail: { code: 'model_load_failed', message: 'safe' } }) });
  assert.equal(c.chatFailureLabel(error, false, false), 'Model could not be loaded');
  assert.equal(c.chatFailureLabel({}, true, true), 'Stream interrupted');
});

test('runtime delay is displayed separately from backend availability', () => {
  const { context, statusElements: elements } = browser();
  context.renderOllamaStatus({ state: 'temporarily_unavailable' });
  assert.equal(elements['#statusText'].textContent, 'Ollama temporarily unavailable');
  assert.match(elements['#statusDetail'].textContent, /Workbench is running/);
  assert.equal(elements['#startOllama'].hidden, true);
  context.renderOllamaStatus({ state: 'offline' });
  assert.equal(elements['#startOllama'].hidden, false);
  context.renderOllamaStatus({ state: 'connected', model_count: 1 });
  assert.equal(elements['#statusText'].textContent, 'Ollama connected');
});

test('model library keeps local downloads explicit and installed/cloud variants distinct', () => {
  const app = browser();
  const local = app.context.variantRow({ tag: 'qwen:test', size: '1GB', local: true });
  assert.match(local.innerHTML, /class="pull"/);
  assert.equal(app.observations.fetches.length, 0);
  app.context.installed.add('qwen:test');
  const installed = app.context.variantRow({ tag: 'qwen:test', size: '1GB', local: true });
  assert.match(installed.innerHTML, /Installed/);
  assert.doesNotMatch(installed.innerHTML, /class="pull"/);
  const cloud = app.context.variantRow({ tag: 'qwen:cloud', local: false });
  assert.match(cloud.innerHTML, /unavailable locally/);
  assert.doesNotMatch(cloud.innerHTML, /class="pull"/);
});

test('older inference settings preserve the system message and temperature with runtime defaults', () => {
  const context = vm.createContext({});
  vm.runInContext(originalFunction('normalizeInference'), context);
  const value = JSON.parse(JSON.stringify(context.normalizeInference({ system: '', temperature: 0.2 })));
  assert.deepEqual(value, { system: '', temperature: 0.2, context_length: null, max_tokens: null, keep_alive_seconds: null });
  const migrated = context.normalizeInference({ context_length: 4096, keep_alive_seconds: 0, max_tokens: 128 });
  assert.equal(migrated.context_length, 4096);
  assert.equal(migrated.keep_alive_seconds, 0);
  assert.equal(migrated.max_tokens, 128);
});

test('a fresh chat session token can recover after a backend restart', async () => {
  const { context, observations } = browser();
  assert.equal(await context.getLocalCsrfToken(), 'token-1');
  assert.equal(await context.getLocalCsrfToken(), 'token-1');
  assert.equal(await context.getLocalCsrfToken(undefined, true), 'token-2');
  assert.equal(observations.sessions, 2);
});

test('saved interrupted and stopped chat states preserve the exact Markdown', () => {
  const { context } = browser();
  const history = context.normalizeWorkspace({ conversations: [{
    id: 'x', messages: [
      { role: 'assistant', content: '| missing end', response_status: 'streaming' },
      { role: 'assistant', content: 'partial **literal', response_status: 'stopped' },
    ],
  }] });
  assert.equal(history.conversations[0].messages[0].content, '| missing end');
  assert.equal(history.conversations[0].messages[0].response_status, 'interrupted');
  assert.equal(history.conversations[0].messages[1].content, 'partial **literal');
  assert.equal(history.conversations[0].messages[1].response_status, 'stopped');
});

test('chat event reader preserves fragmented Markdown and requires terminal completion', async () => {
  const context = vm.createContext({ TextDecoder });
  vm.runInContext(originalFunction('readChatEvents'), context);
  let closes = 0;
  const response = chunks => ({
    headers: { get: () => 'application/x-ndjson' },
    body: { getReader: () => ({
      read: async () => chunks.length ? { value: new TextEncoder().encode(chunks.shift()) } : { done: true },
      async cancel() { closes++; },
      releaseLock() {},
    }) },
  });
  const parts = [];
  const metrics = await context.readChatEvents(response(['{"type":"text","te', 'xt":"| cell"}\n{"type":"done","metrics":{"effective_context":4096}}\n']), text => parts.push(text));
  assert.deepEqual(parts, ['| cell']);
  assert.equal(metrics.effective_context, 4096);
  await assert.rejects(context.readChatEvents(response(['{"type":"text","text":"partial"}\n']), () => {}), /terminal event/);
  assert.equal(closes, 2);
});

test('native dialog workflow refuses dismissal and unreliable free-space claims', async () => {
  let close;
  const dialog = { open: false, addEventListener(_type, action) { close = action; }, showModal() { this.open = true; } };
  const details = { textContent: '', replaceChildren(...rows) { this.rows = rows; } };
  const confirm = { disabled: true };
  const terms = {};
  const elements = { '#pullDialog': dialog, '#pullDialogDetails': details, '#pullDialogConfirm': confirm, '#pullDialogTerms': terms };
  const context = vm.createContext({
    $: selector => elements[selector], AbortController, state: { settings: {} },
    document: { createElement: () => ({}) }, getLocalCsrfToken: async () => 'protected',
    formatBytes: () => '',
    fetch: async (url, request) => {
      assert.equal(url, '/api/pull/preview');
      assert.equal(request.headers['X-CSRF-Token'], 'protected');
      return { ok: true, json: async () => ({
        estimated_bytes: 1e9, configured_path: 'D:/Configured', effective_path: null,
        blocked: true, reason: 'Insufficient storage',
      }) };
    },
  });
  vm.runInContext(originalFunction('confirmModelDownload'), context);
  const reviewed = context.confirmModelDownload('qwen3:0.6b', '1GB');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(dialog.open, true);
  assert.ok(details.rows.some(row => row.textContent.includes('Effective storage is unknown')));
  assert.equal(confirm.disabled, true);
  dialog.returnValue = 'download';
  close();
  assert.equal(await reviewed, null);
  dialog.open = false;
  const dismissal = context.confirmModelDownload('qwen3:0.6b', '1GB');
  close();
  assert.equal(await dismissal, null);
});

test('setup review warns before applying removable model storage', () => {
  const setup = fs.readFileSync(path.join(__dirname, '../frontend/js/setup.js'), 'utf8')
    .replace(/\r\n/g, '\n').replace(/^  /gm, '');
  const warning = setup.match(/^const removableStorageWarning = .*;$/m);
  assert.ok(warning);
  let rows;
  const panel = {};
  const context = vm.createContext({
    status: { installed: true, runtime: {}, prerequisite: { stage: 'idle' }, download: {} },
    removableModelStorage: true,
    plan: () => ({ choice: 'reuse', model_path: 'E:/Models' }),
    labels: { reuse: 'Reuse detected Ollama' },
    details: (_name, input) => { rows = input; },
    model: () => null,
    el: () => panel,
    active: new Set(),
    set: () => {},
    bytes: () => '',
    showJob: () => {},
  });
  vm.runInContext(warning[0] + '\n' + originalFunction('renderReview', setup) + '\nrenderReview();', context);
  assert.match(rows.find(([label]) => label === 'Removable model storage')[1], /reliable.*enough space.*connected/);
  context.removableModelStorage = false;
  vm.runInContext('renderReview();', context);
  assert.equal(rows.some(([label]) => label === 'Removable model storage'), false);
});

test('the main header displays canonical backend version metadata', async () => {
  const label = {};
  const runtime = { state: 'offline' };
  const context = vm.createContext({
    $: id => id === '#workbenchVersion' ? label : {},
    j: async url => {
      assert.equal(url, '/api/health');
      return { version: '1.0.0-rc.77', ollama_status: runtime };
    },
    renderOllamaStatus: () => {},
    lastOllamaState: 'offline',
    loadModels: async () => {},
  });
  vm.runInContext(originalFunction('health'), context);
  assert.equal(await context.health(), runtime);
  assert.equal(label.textContent, '1.0.0-rc.77');
});

test('pinned Markdown browser bundle preserves technical markup and drops passive images', () => {
  const factory = require('../frontend/vendor/markdown-it-14.3.3.min.js');
  const config = source.slice(source.indexOf('const markdown ='), source.indexOf('function safeJsonParse'));
  const context = vm.createContext({
    URL, window: { markdownit: factory },
    DOMPurify: { sanitize: (markup, settings) => {
      assert.ok(!settings.ALLOWED_TAGS.includes('img'));
      assert.ok(!settings.ALLOWED_ATTR.includes('src'));
      return markup;
    } },
  });
  vm.runInContext(config + originalFunction('esc') + originalFunction('renderAssistantMarkdown'), context);
  const output = context.renderAssistantMarkdown([
    '| A | B |', '| - | - |', '| 1 | 2 |', '',
    '~~~js', 'const x = 1;', '~~~', '',
    '![example](https://example.invalid/pixel.png)', '',
    '<img alt="fixture" src="https://example.invalid/image.png">', '',
    '[Docs](https://example.invalid/guide)',
  ].join('\n'));
  assert.match(output, /<table>/);
  assert.match(output, /language-js/);
  assert.doesNotMatch(output, /<img/i);
  assert.match(output, /href="https:\/\/example\.invalid\/guide"/);
  const large = context.renderAssistantMarkdown('x'.repeat(65537) + '<sample>');
  assert.ok(large.startsWith('<pre class="plain-response">') && large.includes('&lt;sample&gt;'));
});
