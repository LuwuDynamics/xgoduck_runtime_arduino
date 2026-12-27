/* Shared appearance & motion-model profile switcher (XGO-Duck / XGO-BD). */
(() => {
  const PROFILES = {
    duck: {
      id: 'duck',
      name: 'XGO-Duck',
      cockpitBrand: 'XGO-Duck',
      cockpitMark: 'D',
      image: '/profile-duck.webp',
      tag: 'XGO-Duck',
      chipEn: 'XGO-Duck',
      chipZh: 'XGO-Duck',
      subEn: 'Classic XGO-Duck shell',
      subZh: 'XGO-Duck 经典外观',
      modelDirEn: 'python/ (default)',
      modelDirZh: 'python/（默认模型）',
      cameraDefaultEn: 'Normal (0°)',
      cameraDefaultZh: '默认正向（0°）',
      featuresEn: ['Standard motion models', 'Camera upright', '15 servos'],
      featuresZh: ['标准运动模型', '摄像头默认正向', '15 舵机'],
    },
    bd: {
      id: 'bd',
      name: 'XGO-BD',
      cockpitBrand: 'XGO-BD',
      cockpitMark: 'B',
      image: '/profile-bd.webp',
      tag: 'XGO-BD',
      chipEn: 'XGO-BD',
      chipZh: 'XGO-BD',
      subEn: 'XGO-BD explorer shell',
      subZh: 'XGO-BD 探索者外观',
      modelDirEn: 'python/bd_models/',
      modelDirZh: 'python/bd_models/（独立目录）',
      cameraDefaultEn: 'Flipped 180°',
      cameraDefaultZh: '默认 180° 翻转',
      featuresEn: ['Dedicated BD models', 'Auto-flip cockpit & AI camera', '15 servos'],
      featuresZh: ['独立 BD 运动模型', '驾驶舱与 AI 画面默认翻转', '15 舵机'],
    },
  };

  const isCockpit = () => !!document.getElementById('cockpit');
  const isZh = () => {
    if (window.DuckI18n) return window.DuckI18n.language === 'zh';
    if (window.DuckPanelLanguage) return window.DuckPanelLanguage.chinese;
    return /^zh(?:[-_]|$)/i.test(navigator.languages?.[0] || navigator.language || 'en');
  };
  const tr = (en, zh) => (isZh() ? zh : en);

  let currentProfile = 'duck';
  let selectedProfile = 'duck';
  let currentCameraFlip = false;
  let robotMode = 'shadow';
  let robotArmed = false;
  let saving = false;
  let loaded = false;
  let statusText = '';
  let statusState = '';

  const pageKind = (() => {
    if (isCockpit()) return 'cockpit';
    if (document.querySelector('.page-calibrate')) return 'calibrate';
    if (document.querySelector('.page-servo')) return 'servo';
    return 'console';
  })();

  function meta(id) {
    return PROFILES[id] || PROFILES.duck;
  }

  function ensureDialog() {
    let dlg = document.getElementById('robot-profile-dialog');
    if (dlg) return dlg;
    dlg = document.createElement('dialog');
    dlg.id = 'robot-profile-dialog';
    dlg.setAttribute('aria-labelledby', 'rprof-title');
    dlg.innerHTML = `
      <div class="rprof-head">
        <div>
          <span class="rprof-eyebrow" id="rprof-eyebrow">ROBOT PROFILE</span>
          <h2 id="rprof-title">Robot appearance &amp; models</h2>
        </div>
        <button id="rprof-close" class="rprof-close" type="button" aria-label="Close">×</button>
      </div>
      <div class="rprof-body">
        <p class="rprof-intro" id="rprof-intro"></p>
        <div class="rprof-summary">
          <div><span id="rprof-sum-cur-lbl"></span><strong id="rprof-sum-cur">—</strong></div>
          <div><span id="rprof-sum-dir-lbl"></span><strong id="rprof-sum-dir">—</strong></div>
          <div><span id="rprof-sum-cam-lbl"></span><strong id="rprof-sum-cam">—</strong></div>
        </div>
        <div class="rprof-choices">
          ${['duck', 'bd'].map(id => `
            <label class="rprof-card" id="rprof-card-${id}" data-card-profile="${id}">
              <input type="radio" name="robotProfileChoice" id="rprof-radio-${id}" value="${id}">
              <div class="rprof-media">
                <img src="${PROFILES[id].image}" alt="${PROFILES[id].name}" decoding="async">
                <div class="rprof-media-badges">
                  <span class="rprof-tag">${PROFILES[id].tag}</span>
                  <span class="rprof-current" id="rprof-current-${id}"></span>
                </div>
              </div>
              <div class="rprof-card-body">
                <div class="rprof-card-title-row">
                  <span class="rprof-card-title">${PROFILES[id].name}</span>
                  <span class="rprof-radio-dot" aria-hidden="true"></span>
                </div>
                <span class="rprof-card-sub" id="rprof-sub-${id}"></span>
                <ul class="rprof-features" id="rprof-feat-${id}"></ul>
              </div>
            </label>
          `).join('')}
        </div>
        <p class="rprof-note" id="rprof-note"></p>
        <p class="rprof-status" id="rprof-status" role="status" aria-live="polite"></p>
        <div class="rprof-actions">
          <button type="button" class="rprof-btn-cancel" id="rprof-cancel"></button>
          <button type="button" class="rprof-btn-apply" id="rprof-apply"></button>
        </div>
      </div>
    `;
    document.body.appendChild(dlg);
    dlg.querySelector('#rprof-close').onclick = () => dlg.close();
    dlg.querySelector('#rprof-cancel').onclick = () => dlg.close();
    for (const id of ['duck', 'bd']) {
      dlg.querySelector(`#rprof-radio-${id}`).addEventListener('change', () => {
        if (saving) return;
        selectedProfile = id;
        statusText = '';
        statusState = '';
        renderDialog();
      });
    }
    dlg.querySelector('#rprof-apply').addEventListener('click', applySelectedProfile);
    dlg.addEventListener('close', () => {
      if (!saving) {
        selectedProfile = currentProfile;
        statusText = '';
        statusState = '';
      }
    });
    return dlg;
  }

  function applyBranding() {
    const info = meta(currentProfile);
    const isBd = currentProfile === 'bd';
    document.documentElement.dataset.robotProfile = currentProfile;

    if (pageKind === 'console') {
      const h1 = document.getElementById('brand-title');
      if (h1) h1.textContent = info.name;
      document.title = isBd
        ? tr('XGO-BD', 'XGO-BD 控制台')
        : tr('XGO-Duck', 'XGO-Duck 控制台');
      const modePill = document.getElementById('mode-profile-pill');
      if (modePill) {
        modePill.dataset.profile = currentProfile;
        modePill.textContent = info.name;
      }
    } else if (pageKind === 'calibrate') {
      document.title = isBd
        ? tr('Calibration · XGO-BD', '标定 · XGO-BD')
        : tr('Calibration · XGO-Duck', '标定 · XGO-Duck');
    } else if (pageKind === 'servo') {
      document.title = isBd
        ? tr('Servo setup · XGO-BD', '舵机设置 · XGO-BD')
        : tr('Servo setup · XGO-Duck', '舵机设置 · XGO-Duck');
    } else if (pageKind === 'cockpit') {
      const mark = document.getElementById('brandMarkLetter');
      const name = document.getElementById('brandName');
      if (mark) mark.textContent = info.cockpitMark;
      if (name) name.textContent = info.cockpitBrand;
      document.title = isBd
        ? tr('XGO-BD Cockpit', 'XGO-BD 驾驶舱')
        : tr('XGO-Duck Cockpit', 'XGO-Duck 驾驶舱');
    }

    // Console header badge
    const trigger = document.getElementById('robot-profile-trigger');
    if (trigger) {
      trigger.dataset.profile = currentProfile;
      const thumb = document.getElementById('robot-profile-thumb');
      const caption = document.getElementById('robot-profile-caption');
      const label = document.getElementById('robot-profile-name');
      if (thumb) thumb.src = info.image;
      if (caption) caption.textContent = tr('Appearance & models', '外观与模型');
      if (label) label.textContent = info.name;
      const tip = tr(
        `Current appearance: ${info.name}. Click to switch.`,
        `当前外观：${info.name}，点击切换外观与运动模型。`
      );
      trigger.title = tip;
      trigger.setAttribute('aria-label', tip);
    }

    // Cockpit top-bar chip
    const openProfile = document.getElementById('openProfile');
    if (openProfile) {
      openProfile.dataset.profile = currentProfile;
      const chip = document.getElementById('profileChipValue');
      if (chip) chip.textContent = isZh() ? info.chipZh : info.chipEn;
      const tip = tr(
        `Robot appearance: ${info.name}. Tap to switch.`,
        `当前外观：${info.name}，点击切换外观与运动模型`
      );
      openProfile.title = tip;
      openProfile.setAttribute('aria-label', tip);
    }

    // Cockpit settings -> general section
    const settingsThumb = document.getElementById('settingsProfileThumb');
    const settingsName = document.getElementById('settingsProfileName');
    const settingsSub = document.getElementById('settingsProfileSub');
    if (settingsThumb) settingsThumb.src = info.image;
    if (settingsName) settingsName.textContent = info.name;
    if (settingsSub) settingsSub.textContent = isZh() ? info.subZh : info.subEn;
  }

  function renderDialog() {
    const dlg = document.getElementById('robot-profile-dialog');
    if (!dlg) return;
    const cur = meta(currentProfile);
    const sel = meta(selectedProfile);
    const calHook = pageKind === 'calibrate' ? window.DuckCalibrationProfileHook : null;
    const canSwitchViaCalHook = Boolean(calHook && robotMode === 'calibrate' && calHook.canSwitch?.());
    const exclusive = (robotMode === 'calibrate' && !canSwitchViaCalHook) || robotMode === 'servo_debug';
    const armed = robotArmed || robotMode === 'hold' || robotMode === 'policy';

    dlg.querySelector('#rprof-eyebrow').textContent = tr('ROBOT PROFILE', '外观与运动模型');
    dlg.querySelector('#rprof-title').textContent = tr('Switch robot appearance', '选择小鸭外观与模型');
    dlg.querySelector('#rprof-close').setAttribute('aria-label', tr('Close', '关闭'));
    dlg.querySelector('#rprof-intro').textContent = tr(
      'Choose the shell installed on this robot. Each profile loads its own ONNX motion model folder and sets the default backend camera orientation for both Cockpit and AI vision.',
      '请选择当前机身安装的外观。不同外观会加载各自独立的运动模型目录，并自动同步后端摄像头默认方向（驾驶舱预览、保存照片与 AI 识图统一生效）。'
    );
    dlg.querySelector('#rprof-sum-cur-lbl').textContent = tr('Active profile', '当前外观');
    dlg.querySelector('#rprof-sum-cur').textContent = cur.name;
    dlg.querySelector('#rprof-sum-dir-lbl').textContent = tr('Model folder', '模型目录');
    dlg.querySelector('#rprof-sum-dir').textContent = isZh() ? cur.modelDirZh : cur.modelDirEn;
    dlg.querySelector('#rprof-sum-cam-lbl').textContent = tr('Camera orientation', '后端摄像头方向');
    dlg.querySelector('#rprof-sum-cam').textContent = currentCameraFlip
      ? tr('Flipped 180°', '已翻转 180°')
      : tr('Normal (0°)', '正向（0°）');

    for (const id of ['duck', 'bd']) {
      const item = PROFILES[id];
      const card = dlg.querySelector(`#rprof-card-${id}`);
      const radio = dlg.querySelector(`#rprof-radio-${id}`);
      card.dataset.selected = String(selectedProfile === id);
      card.dataset.current = String(currentProfile === id);
      radio.checked = selectedProfile === id;
      radio.disabled = saving;
      dlg.querySelector(`#rprof-current-${id}`).textContent = tr('In use', '当前使用');
      dlg.querySelector(`#rprof-sub-${id}`).textContent = isZh() ? item.subZh : item.subEn;
      const list = dlg.querySelector(`#rprof-feat-${id}`);
      const features = isZh() ? item.featuresZh : item.featuresEn;
      list.innerHTML = features.map(f => `<li>${f}</li>`).join('');
    }

    dlg.querySelector('#rprof-note').textContent = tr(
      'Switching releases servo torque first, reloads the motion models, updates the default camera orientation (BD defaults to flipped), and saves the choice on the robot across reboots. You can still toggle camera flip manually in Cockpit.',
      '切换外观时会先释放舵机扭矩，再重新加载对应目录的运动模型，并自动设置默认摄像头翻转方向（选定 XGO-BD 时默认翻转），设置持久保存在小鸭本机，重启后保持。驾驶舱内仍可随时手动开关翻转。'
    );

    const statusEl = dlg.querySelector('#rprof-status');
    let msg = statusText;
    let st = statusState;
    if (!msg && exclusive) {
      msg = tr(
        'Exit Calibration or Servo setup before switching robot appearance.',
        '当前处于标定或舵机设置模式，请先退出后再切换外观。'
      );
      st = 'warn';
    } else if (!msg && selectedProfile === currentProfile) {
      msg = tr('This profile is currently active.', '当前已使用该外观与运动模型。');
      st = '';
    }
    statusEl.textContent = msg;
    statusEl.dataset.state = st;

    dlg.querySelector('#rprof-cancel').textContent = tr('Close', '关闭');
    const applyBtn = dlg.querySelector('#rprof-apply');
    const unchanged = selectedProfile === currentProfile;
    applyBtn.disabled = saving || unchanged || exclusive;
    applyBtn.dataset.armed = String(!unchanged && armed);
    if (saving) {
      applyBtn.textContent = tr('Switching…', '正在切换模型…');
    } else if (unchanged) {
      applyBtn.textContent = tr('Currently active', '当前已启用');
    } else if (armed) {
      applyBtn.textContent = tr(`Torque off & switch to ${sel.name}`, `卸力并切换为 ${sel.name}`);
    } else {
      applyBtn.textContent = tr(`Switch to ${sel.name}`, `切换为 ${sel.name}`);
    }
  }

  async function refreshProfile() {
    try {
      const res = await fetch('/api/robot/profile', { cache: 'no-store' });
      if (!res.ok) return;
      const data = await res.json();
      if (data && PROFILES[data.id]) {
        const prev = currentProfile;
        currentProfile = data.id;
        if (!loaded || !document.getElementById('robot-profile-dialog')?.open) {
          selectedProfile = currentProfile;
        }
        if (typeof data.camera_flip === 'boolean') currentCameraFlip = data.camera_flip;
        const firstLoad = !loaded;
        loaded = true;
        applyBranding();
        renderDialog();
        if (firstLoad || prev !== currentProfile) {
          window.dispatchEvent(new CustomEvent('duck-profilesync', { detail: data }));
        }
      }
    } catch (_) {
      // Status polling will keep the UI synced when connection recovers.
    }
  }

  async function applySelectedProfile() {
    if (saving || selectedProfile === currentProfile) return;
    const calHook = pageKind === 'calibrate' ? window.DuckCalibrationProfileHook : null;
    const useCalHook = Boolean(calHook && robotMode === 'calibrate' && calHook.canSwitch?.());
    saving = true;
    statusText = tr('Releasing torque and loading motion models…', '正在卸力并重新加载运动模型…');
    statusState = '';
    renderDialog();
    try {
      if (useCalHook) {
        await calHook.beforeSwitch();
        robotMode = 'off';
        robotArmed = false;
      }
      const res = await fetch('/api/robot/profile', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Device-Test': '1' },
        body: JSON.stringify({ profile: selectedProfile }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || data.error || tr('Failed to switch appearance.', '切换外观失败。'));
      }
      if (data && PROFILES[data.id]) {
        currentProfile = data.id;
        selectedProfile = data.id;
      }
      if (typeof data.camera_flip === 'boolean') currentCameraFlip = data.camera_flip;
      if (data.disarmed) robotArmed = false;
      loaded = true;
      const info = meta(currentProfile);
      statusText = tr(
        `Switched to ${info.name}. Models and default camera orientation updated.`,
        `已切换为 ${info.name}，运动模型与默认摄像头方向已同步更新。`
      );
      statusState = '';
      applyBranding();
      renderDialog();
      window.dispatchEvent(new CustomEvent('duck-profilechange', { detail: data }));
      if (useCalHook && calHook.afterSwitch) {
        await calHook.afterSwitch();
      }
    } catch (err) {
      statusText = err?.message || tr('Failed to switch appearance.', '切换外观失败。');
      statusState = 'error';
      renderDialog();
    } finally {
      saving = false;
      renderDialog();
    }
  }

  function openDialog() {
    window.DuckMotion?.release?.();
    const dlg = ensureDialog();
    selectedProfile = currentProfile;
    statusText = '';
    statusState = '';
    renderDialog();
    if (!dlg.open) dlg.showModal();
    void refreshProfile();
  }

  function syncFromStatus(status) {
    if (!status || typeof status !== 'object') return;
    if (typeof status.mode === 'string') robotMode = status.mode;
    if (typeof status.enabled === 'boolean') robotArmed = status.enabled;
    const pid = status.robot_profile?.id;
    if (pid && PROFILES[pid] && pid !== currentProfile) {
      currentProfile = pid;
      if (!saving && !document.getElementById('robot-profile-dialog')?.open) {
        selectedProfile = pid;
      }
      loaded = true;
      applyBranding();
      window.dispatchEvent(new CustomEvent('duck-profilesync', { detail: status.robot_profile }));
    }
    if (document.getElementById('robot-profile-dialog')?.open) renderDialog();
  }

  function syncCameraFlip(flipped) {
    if (typeof flipped !== 'boolean') return;
    if (currentCameraFlip !== flipped) {
      currentCameraFlip = flipped;
      if (document.getElementById('robot-profile-dialog')?.open) renderDialog();
    }
  }

  // Wire triggers on Console & Cockpit
  document.getElementById('robot-profile-trigger')?.addEventListener('click', openDialog);
  document.getElementById('openProfile')?.addEventListener('click', openDialog);
  document.getElementById('settingsOpenProfile')?.addEventListener('click', () => {
    document.getElementById('config')?.close();
    openDialog();
  });

  window.addEventListener('duck-languagechange', () => {
    applyBranding();
    renderDialog();
  });
  window.addEventListener('duck-panel-languagechange', () => {
    applyBranding();
    renderDialog();
  });

  window.DuckProfile = {
    open: openDialog,
    refresh: refreshProfile,
    syncFromStatus,
    syncCameraFlip,
    get current() { return currentProfile; },
    get info() { return meta(currentProfile); },
  };

  applyBranding();
  void refreshProfile();
})();
