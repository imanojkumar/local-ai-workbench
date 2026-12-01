(() => {
  const el = (id) => document.getElementById(id);
  const root = el('setup');
  const panels = [...root.querySelectorAll('[data-setup-step]')];
  const field = (id) => el(id).value.trim();
  const checked = (name) => root.querySelector('input[name="' + name + '"]:checked');
  const choice = () => checked('setupChoice').value;
  const model = () => checked('setupModel')?.value || '';
  const active = new Set(['downloading', 'verifying', 'installing']);
  const labels = {
    operational: 'Ollama is responding', installed_offline: 'Ollama is installed and its API is offline',
    absent: 'Ollama was not detected', incompatible: 'The address did not respond as a compatible Ollama API',
    inaccessible: 'Ollama could not be accessed or verified', external_override: 'The inherited Ollama address controls this session',
    gpu_candidate: 'GPU candidate', cpu_candidate: 'CPU candidate', limited: 'Limited memory',
    unknown: 'Unknown compatibility', storage_blocked: 'Insufficient storage',
    reuse: 'Reuse detected Ollama', connect: 'Connect to an existing installation',
    install: 'Install official Ollama', skip: 'Workbench only',
    none_selected: 'No selection', verified_installed: 'Verified in the installed model inventory',
    inventory_unavailable: 'Installed model inventory unavailable', not_installed: 'Selected model is still pending',
  };
  let step = 0;
  let status;
  let removableModelStorage = false;
  let choiceTouched = false;
  let bindingWarning = null;
  let adviceSequence = 0;
  let suggestions = new Map();
  let polling;
  let busy = false;
  let pulling = false;

  function set(id, value) {
    el(id).textContent = value;
  }

  function make(tag, value, className) {
    const node = document.createElement(tag);
    if (value != null) node.textContent = value;
    if (className) node.className = className;
    return node;
  }

  function bytes(value, decimal = false) {
    if (value == null) return 'Unknown';
    const base = decimal ? 1000 : 1024;
    return value < base ** 3
      ? Math.round(value / base ** 2) + (decimal ? ' MB' : ' MiB')
      : (value / base ** 3).toFixed(1) + (decimal ? ' GB' : ' GiB');
  }

  function details(id, rows) {
    el(id).replaceChildren(...rows.flatMap(([label, value]) => [make('dt', label), make('dd', value)]));
  }

  async function api(route, body = {}) {
    const response = await fetch('/api/setup/' + route, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': await getLocalCsrfToken() },
      body: JSON.stringify(body),
    });
    const data = await response.json();
    if (response.status === 403) localCsrfToken = '';
    if (!response.ok) {
      throw new Error(typeof data.detail === 'string' ? data.detail : 'Check the setup values and try again.');
    }
    return data;
  }

  function runtimeText(runtime) {
    return [labels[runtime.state], runtime.version, runtime.executable,
      runtime.models == null ? null : runtime.models.length + ' installed model(s)'].filter(Boolean).join(' · ');
  }

  function updateOptions() {
    el('setupExisting').hidden = choice() !== 'connect';
    const runtime = status?.runtime;
    if (!runtime) return;
    const externalReuse = choice() === 'reuse' && !runtime.owned && runtime.state === 'operational';
    const allow = choice() !== 'skip' && !externalReuse && runtime.can_configure_model_path;
    el('setupStorageControls').hidden = externalReuse;
    for (const id of ['setupModelPath', 'setupUseProposed', 'setupCheckStorage']) el(id).disabled = !allow;
    set('setupStorageInfo', runtime.effective_model_path
      ? 'The running Workbench-managed Ollama uses ' + runtime.effective_model_path + '. Changes apply on its next start.'
      : runtime.configured_model_path
        ? 'Detected configuration: ' + runtime.configured_model_path + '. A running external process may use a different folder.'
        : 'The effective folder of an independent Ollama process is unknown. A new folder applies only when Workbench starts Ollama.');
  }

  function applyRuntime(runtime) {
    const reuse = root.querySelector('input[name="setupChoice"][value="reuse"]');
    const install = root.querySelector('input[name="setupChoice"][value="install"]');
    reuse.disabled = !['installed_offline', 'operational'].includes(runtime.state);
    install.disabled = runtime.state !== 'absent';
    if (!choiceTouched && !status?.completed && runtime.state === 'operational' && !runtime.owned && step < 5) reuse.checked = true;
    if (checked('setupChoice').disabled && step < 5) {
      (reuse.disabled ? root.querySelector('input[name="setupChoice"][value="skip"]') : reuse).checked = true;
    }
    const explanation = runtime.state === 'operational' && !runtime.owned
      ? ' · Reuse recommended. Start and restart are controlled by the owner of this Ollama process.' : '';
    set('setupOllamaState', runtimeText(runtime) + explanation);
    set('setupOllamaBinding', bindingWarning
      ? 'Ollama has a non-loopback listener. Firewall protection and reachability from other devices have not been verified.'
      : '');
    updateOptions();
  }

  function plan() {
    return {
      choice: choice(),
      endpoint: choice() === 'connect' ? field('setupEndpoint') || null : null,
      executable: choice() === 'connect' ? field('setupExecutable') || null : null,
      model_path: el('setupModelPath').disabled ? null : field('setupModelPath') || null,
      model: model() === 'manual' ? null : model() || null,
    };
  }

  async function scan() {
    set('setupFeedback', 'Scanning this PC…');
    const { windows, cpu, memory, gpus, volumes, destinations, ollama } = await api('profile');
    bindingWarning = ollama.non_loopback_listener;
    details('setupHardware', [
      ['Windows', [windows.edition_name || windows.edition, windows.release, windows.build && 'build ' + windows.build, windows.architecture].filter(Boolean).join(' · ')],
      ['Processor', [cpu.manufacturer, cpu.model, (cpu.physical_cores ?? 'Unknown') + ' physical / ' + (cpu.logical_cores ?? 'unknown') + ' logical cores'].filter(Boolean).join(' · ')],
      ['System RAM', bytes(memory.installed_bytes) + ' installed · ' + bytes(memory.available_bytes) + ' available'],
      ['Graphics', gpus == null ? 'Unknown' : gpus.map((gpu) => gpu.name + ' (' + (gpu.kind || 'unknown kind') + ') · ' +
        bytes(gpu.dedicated_bytes) + ' total dedicated · ' + bytes(gpu.shared_limit_bytes) + ' shared limit').join('\n') || 'No hardware adapter reported · CPU path'],
      ['Available dedicated VRAM', (gpus || []).filter(gpu => gpu.kind === 'discrete').map(gpu =>
        gpu.name + ' · ' + (gpu.available_vram_bytes != null ? bytes(gpu.available_vram_bytes) + ' at scan time' : 'Unknown')).join('\n')
        || 'Unknown · no dedicated reading'],
      ['Application / temporary drives', destinations.application.volume + ' ' + bytes(destinations.application.free_bytes) +
        ' free / ' + destinations.temporary.volume + ' ' + bytes(destinations.temporary.free_bytes) + ' free'],
      ['Volumes', volumes.map((volume) => volume.root + ' ' + bytes(volume.free_bytes) + ' free of ' + bytes(volume.capacity_bytes)).join(' · ') || 'Unknown'],
      ['Ollama', runtimeText(ollama)],
    ]);
    status.runtime = ollama;
    applyRuntime(ollama);
    set('setupFeedback', '');
  }

  async function advise() {
    const sequence = ++adviceSequence;
    const result = await api('advice', { path: plan().model_path, context: Number(field('setupContext')),
      purpose: field('setupPurpose') || null });
    if (sequence !== adviceSequence) return;
    const selection = model();
    suggestions = new Map(result.models.map((entry) => [entry.id, entry]));
    const cards = result.models.map((entry) => {
      const card = make('article', null, 'setup-model-card');
      const label = make('label');
      const radio = make('input');
      radio.type = 'radio';
      radio.name = 'setupModel';
      radio.value = entry.id;
      radio.checked = selection === entry.id;
      radio.disabled = entry.suitability === 'storage_blocked' && !entry.installed;
      label.append(radio, make('strong', entry.name + ' · ' + entry.category + (entry.installed ? ' · Installed' : '')));
      const source = make('a', 'Model card and terms · ' + entry.license);
      if (entry.model_card) {
        source.href = entry.model_card;
        source.target = '_blank';
        source.rel = 'noopener noreferrer';
      } else source.hidden = true;
      card.append(label,
        make('small', [entry.id, entry.parameters + ' parameters', entry.quantization,
          entry.installed_bytes != null ? bytes(entry.installed_bytes) + ' installed size' : bytes(entry.bytes, true) + ' download estimate'].join(' · ')),
        make('small', labels[entry.suitability] + ' · ' + bytes(entry.estimated_memory.lower_bytes) + ' - ' +
          bytes(entry.estimated_memory.upper_bytes) + ' estimated memory · ' + entry.relative_performance),
        make('small', entry.installed ? 'Available in the detected Ollama inventory' : bytes(entry.suggested_free_bytes) + ' suggested free model-drive space for a new download'),
        make('p', entry.use + '. ' + entry.reason), source);
      return card;
    });
    el('setupModels').replaceChildren(...cards);
    if (!checked('setupModel') || checked('setupModel').disabled) {
      root.querySelector('input[name="setupModel"][value=""]').checked = true;
    }
    set('setupCatalogue', 'Offline catalogue ' + result.version + '. ' + result.source);
  }

  function showJob() {
    const job = status.prerequisite;
    const running = active.has(job.stage);
    el('setupDownloadOllama').disabled = running || status.runtime.state !== 'absent' || job.stage === 'installed';
    el('setupCancelOllama').hidden = !job.cancelable;
    el('setupBack').disabled = running;
    el('setupOllamaProgress').hidden = !running;
    el('setupOllamaProgress').value = job.downloaded_bytes / (job.total_bytes || 1);
    set('setupJobStatus', job.message || '');
    if (step === 5) el('setupContinue').disabled = running;
  }

  const removableStorageWarning = 'Use a reliable drive with enough space for models and downloads. Keep it connected while Ollama is running. Removing it can interrupt chat or downloads.';

  function renderReview() {
    const pending = plan();
    details('setupReview', [
      ['Application', status.installed ? 'Installed for this Windows user' : 'Running from the current Workbench folder'],
      ['Ollama', labels[pending.choice]],
      ['Model folder', pending.model_path || status.runtime.configured_model_path || 'Reuse current/default configuration'],
      ...(pending.model_path && removableModelStorage ? [['Removable model storage', removableStorageWarning]] : []),
      ['Model', pending.model || (model() === 'manual' ? 'Choose in Model Library' : 'Skip')],
    ]);
    el('setupDownloadBlock').hidden = pending.choice !== 'install' && !active.has(status.prerequisite.stage);
    set('setupDownloadNotice', 'Download Ollama ' + status.download.version + ' from its official release (' +
      bytes(status.download.bytes, true) + '). Workbench checks SHA-256 and Windows publisher identity before opening the installer.');
    showJob();
  }

  function renderCompletion() {
    details('setupCompletion', [
      ['Workbench', (status.installed ? 'Installed · ' : 'Running · ') + status.version],
      ['Backend', status.backend_ready ? 'Ready' : 'Unavailable'],
      ['Ollama', runtimeText(status.runtime)],
      ['Additional model download', status.selected_model || 'Skipped'],
      ['Active chat model', !status.runtime.models?.length && status.runtime.models
        ? 'No model is installed' : el('modelSelect').value || 'No chat model is selected'],
      ['Model download', labels[status.selected_model_state]],
      ['Next step', status.pending_endpoint ? 'Exit Workbench from the tray and relaunch to apply the saved API address.'
        : status.runtime.state !== 'operational' ? 'Use the tray to connect or explicitly start Ollama before inference.'
          : status.selected_model_state === 'not_installed' ? 'Download the selected model when ready.' : 'Open Chat or the Model Library.'],
    ]);
    if (pulling) return;
    const container = el('setupModelDownload');
    const selected = suggestions.get(status.selected_model);
    if (!selected || status.selected_model_state === 'verified_installed' || status.runtime.state !== 'operational' || status.pending_endpoint) {
      container.replaceChildren();
      return;
    }
    if (container.dataset.model === selected.id && container.firstChild) return;
    container.dataset.model = selected.id;
    const row = make('div', null, 'setup-actions');
    const button = make('button', 'Download selected model', 'pull');
    button.type = 'button';
    const progress = make('div', null, 'progress');
    progress.append(make('div', null, 'bar'));
    const result = make('span', null, 'ptext');
    result.setAttribute('role', 'status');
    button.onclick = async () => {
      pulling = true;
      try {
        await pull(selected.id, row, bytes(selected.bytes, true));
      } finally {
        pulling = false;
        await handle(refresh);
      }
    };
    row.append(button, result, progress);
    container.replaceChildren(row);
  }

  async function refresh() {
    status = await api('state');
    set('workbenchVersion', 'V' + status.version);
    applyRuntime(status.runtime);
    showJob();
    if (step === 6) renderCompletion();
    return status;
  }

  function show(index, focus = true) {
    step = index;
    panels.forEach((panel, i) => { panel.hidden = i !== index; });
    set('setupStepLabel', 'Step ' + (index + 1) + ' of ' + panels.length + ' · ' + panels[index].dataset.setupStep);
    el('setupBack').hidden = index === 0;
    el('setupNavigation').hidden = index === 6;
    el('setupContinue').textContent = index === 5 ? 'Apply and view status' : 'Continue';
    el('setupContinue').disabled = busy || (index === 5 && active.has(status?.prerequisite.stage));
    if (focus) panels[index].querySelector('h2').focus();
    root.scrollTop = 0;
  }

  async function next() {
    if (busy) return;
    busy = true;
    el('setupContinue').disabled = true;
    try {
      if (!status) await refresh();
      if (step === 1) await refresh();
      if (step === 2 && choice() === 'connect' && !field('setupExecutable') && !field('setupEndpoint')) {
        throw new Error('Enter an executable or a running loopback API address.');
      }
      if (step === 3) {
        const path = plan().model_path;
        removableModelStorage = path ? (await api('storage', { path })).removable === true : false;
      }
      if (step === 4) await api('review', plan());
      if (step === 5) status = await api('complete', plan());
      show(step + 1);
      if (step === 1) await scan();
      if (step === 4) await advise();
      if (step === 5) renderReview();
      if (step === 6) renderCompletion();
    } finally {
      busy = false;
      el('setupContinue').disabled = step === 5 && active.has(status?.prerequisite.stage);
    }
  }

  async function handle(operation) {
    set('setupFeedback', '');
    try {
      return await operation();
    } catch (error) {
      set('setupFeedback', error.message || 'Setup could not complete this step. Try again.');
      return null;
    }
  }

  async function openSetup() {
    switchTab('setup');
    await refresh();
    if (status.completed && step === 0) {
      show(6);
      if (status.selected_model) {
        await advise();
        renderCompletion();
      }
    }
  }

  function monitor() {
    window.clearTimeout(polling);
    polling = window.setTimeout(async () => {
      const result = await handle(refresh);
      if (result && active.has(result.prerequisite.stage)) monitor();
    }, 1400);
  }

  root.querySelectorAll('input[name="setupChoice"]').forEach((radio) => {
    radio.onchange = () => { choiceTouched = true; updateOptions(); };
  });
  el('setupScan').onclick = () => handle(scan);
  el('setupContinue').onclick = () => handle(next);
  el('setupBack').onclick = () => show(Math.max(0, step - 1));
  el('setupLater').onclick = el('setupOpenChat').onclick = () => switchTab('chat');
  el('setupOpenModels').onclick = () => switchTab('models');
  el('openWorkbenchSetup').onclick = () => handle(openSetup);
  document.querySelector('.nav[data-tab="setup"]').addEventListener('click', () => handle(openSetup));
  el('setupEdit').onclick = () => show(0);
  el('setupRefresh').onclick = () => handle(refresh);
  el('setupContext').onchange = () => handle(advise);
  el('setupPurpose').onchange = () => handle(advise);
  el('setupUseProposed').onclick = () => {
    el('setupModelPath').value = status.runtime.proposed_model_path;
    el('setupCheckStorage').click();
  };
  el('setupCheckStorage').onclick = () => handle(async () => {
    if (!field('setupModelPath')) throw new Error('Enter a model folder first.');
    const result = await api('storage', { path: field('setupModelPath') });
    set('setupDiskResult', result.path + ' · ' + bytes(result.free_bytes) + ' free of ' + bytes(result.capacity_bytes) +
      '. Workbench checks write access when you apply the plan.' +
      (result.removable ? ' Removable model storage. ' + removableStorageWarning : ''));
  });
  el('setupDownloadOllama').onclick = () => handle(async () => {
    if (!window.confirm('Download and open the official Ollama ' + status.download.version + ' installer?')) return;
    status.prerequisite = await api('install', { version: status.download.version, confirmed: true });
    showJob();
    monitor();
  });
  el('setupCancelOllama').onclick = () => handle(async () => {
    status.prerequisite = await api('cancel');
    showJob();
  });

  show(0, false);
  handle(async () => {
    await refresh();
    if (status.first_run) switchTab('setup');
    if (active.has(status.prerequisite.stage)) {
      root.querySelector('input[name="setupChoice"][value="install"]').checked = true;
      switchTab('setup');
      show(5);
      renderReview();
      monitor();
    }
  });
})();
