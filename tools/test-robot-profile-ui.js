/* Browser regression for XGO-Duck / XGO-BD profile switcher & cockpit camera flip. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const root = path.join(__dirname, '../assets');
const version = fs.readFileSync(path.join(root, '../version.txt'), 'utf8').trim();
const nextVersion = version.replace(/\d+$/, n => String(Number(n) + 1));
const installer = 'https://tools.xgorobot.com/duck/index.html';
const shotDir = process.env.DUCK_PROFILE_SHOTS || '';

async function checkUpgrade(page, label, noticeText) {
  const link = page.locator('[data-upgrade-link]');
  const notice = page.locator('[data-update-notice]');
  await notice.waitFor({ state: 'visible' });
  assert.equal(await notice.innerText(), noticeText + nextVersion + ' ↗');
  assert.equal(await link.textContent(), label + ' ↗');
  for (const target of [link, notice]) {
    assert.equal(await target.getAttribute('href'), installer);
    assert.equal(await target.getAttribute('target'), '_blank');
  }
  assert.equal(await page.locator('[data-app-version]').innerText(), 'v' + version);
}

const mimeTypes = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.webp': 'image/webp',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.svg': 'image/svg+xml',
  '.json': 'application/json',
  '.webmanifest': 'application/manifest+json',
  '.wav': 'audio/wav',
};

(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'chrome' });
  try {
    let profile = 'duck';
    let offline = false;
    let headstandLoaded = true;
    let inverted = false;
    let cameraFlip = false;
    const MOTOR_IDS = [10, 11, 12, 13, 14, 20, 21, 22, 23, 24, 30, 31, 32, 33, 34];
    let mode = 'policy';
    let enabled = true;
    let mcuCalibrating = false;
    let calDone = Array(MOTOR_IDS.length).fill(false);
    const writes = [];
    const profilePayload = () => ({
      id: profile,
      name: profile === 'bd' ? 'XGO-BD' : 'XGO-Duck',
      appearance: profile === 'bd' ? 'XGO-BD' : 'XGO-Duck',
      model_dir: profile === 'bd' ? 'bd_models' : '.',
      default_camera_flip: profile === 'bd',
      camera_flip: cameraFlip,
    });
    const mediaState = () => ({
      camera: {
        available: true, running: false, ready: false, device: '/dev/video2',
        frames: 0, fps: 0, error: '', flipped: cameraFlip,
        light: { supported: true, enabled: false, error: '' },
      },
      audio: { available: true, volume: 60, state: 'idle' },
    });
    const robotState = () => ({
      mode, enabled, feedback_hz: 99.9, inference_hz: 50.0,
      control_ready: true, full_robot_ready: true, imu_ok: true, feedback_age_ms: 10,
      motors: MOTOR_IDS,
      servo_ids: MOTOR_IDS,
      raw_mask: (1 << MOTOR_IDS.length) - 1,
      raw_pos: MOTOR_IDS.map((_, i) => 2048 + i * 10),
      cal_done: calDone.slice(),
      mcu_calibrating: mcuCalibrating,
      voltage_v: 7.4,
      battery: { voltage_v: 7.4, below_threshold: false, low: false },
      recovery: { active: mode === 'policy', phase: 'walk', angle_deg: inverted ? 175 : 1.2 },
      robot_profile: profilePayload(),
      roller: { enabled: false },
      // Existing boards can load the fallback Duck model even on BD.
      headstand: { active: inverted, loaded: headstandLoaded, achieved: inverted, last_exit: '' },
      heading_hold: { enabled: true },
      deployment: { action_scale: 1.0, action_alpha: 0.35, action_alpha_head: 0.45, gyro_alpha: 0.5, gravity_tau_s: 0.3 },
      imu_calibration: { calibrated: true, active: false },
      input_source: 'web',
    });

    const installRoutes = async page => {
      await page.route('**/*', async route => {
        const req = route.request();
        const url = new URL(req.url());
        if (!url.hostname.endsWith('.test')) return route.abort();
        if (url.pathname.startsWith('/api/')) {
          if (req.method() === 'POST') {
            const body = req.postDataJSON();
            writes.push({ path: url.pathname, body, headers: req.headers() });
            if (url.pathname === '/api/robot/profile') {
              assert.ok(['duck', 'bd'].includes(body.profile));
              const changed = body.profile !== profile;
              profile = body.profile;
              if (changed) {
                cameraFlip = profile === 'bd';
                enabled = false;
                if (mode === 'calibrate') {
                  mode = 'off';
                  mcuCalibrating = false;
                  calDone.fill(false);
                }
              }
              return route.fulfill({ json: { ...profilePayload(), changed, disarmed: changed } });
            }
            if (url.pathname === '/api/cal/enter') {
              mode = 'calibrate';
              enabled = false;
              mcuCalibrating = true;
              calDone.fill(false);
              return route.fulfill({ json: { ok: true, mode } });
            }
            if (url.pathname === '/api/cal/heartbeat') {
              return route.fulfill({ json: { ok: true } });
            }
            if (url.pathname === '/api/cal/exit') {
              mode = 'off';
              enabled = false;
              mcuCalibrating = false;
              calDone.fill(false);
              return route.fulfill({ json: { ok: true } });
            }
            if (url.pathname === '/api/cal/center') {
              const idx = Number(body.index);
              assert.ok(idx >= 0 && idx < MOTOR_IDS.length);
              calDone[idx] = true;
              return route.fulfill({ json: { ok: true, index: idx, id: MOTOR_IDS[idx] } });
            }
            if (url.pathname === '/api/media/camera/flip') {
              assert.equal(req.headers()['x-device-test'], '1');
              assert.equal(typeof body.flipped, 'boolean');
              cameraFlip = body.flipped;
              return route.fulfill({ json: mediaState() });
            }
            return route.fulfill({ json: { ok: true } });
          }
          if (url.pathname === '/api/robot/profile') return route.fulfill({ json: profilePayload() });
          if (url.pathname === '/api/status') return route.fulfill({ json: robotState() });
          if (url.pathname === '/api/version') return route.fulfill({ json: { version } });
          if (url.pathname === '/api/version/latest') return offline ? route.abort()
            : route.fulfill({ json: { latest_version: nextVersion, update_available: true } });
          if (url.pathname === '/api/voice/status') return route.fulfill({ json: { state: 'idle', cloud_connected: true, latency: {} } });
          if (url.pathname === '/api/voice/region') return route.fulfill({ json: { cloud_region: 'global', custom_endpoint: false, configured: true } });
          if (url.pathname === '/api/media/status') return route.fulfill({ json: mediaState() });
          if (url.pathname === '/api/gamepad/status') return route.fulfill({ json: { input: { connected: false }, control: { enabled: false }, usb: { available: true, host: true, mode: 'host' } } });
          if (url.pathname === '/api/tof/status') return route.fulfill({ json: { state: 'ranging', fresh: true, center_mm: 500, min_mm: 200, grid_mm: [], avoidance_enabled: false } });
          return route.fulfill({ status: 404, json: { error: 'not found' } });
        }
        const rel = url.pathname === '/' ? (url.port === '9527' ? 'index.html' : 'mobile.html') : url.pathname.slice(1);
        const file = path.join(root, rel);
        if (!fs.existsSync(file)) return route.fulfill({ status: 404, body: 'missing ' + rel });
        const ext = path.extname(file);
        return route.fulfill({ contentType: mimeTypes[ext] || 'application/octet-stream', body: fs.readFileSync(file) });
      });
    };

    // 1. Console (:9527/) test
    const ctx = await browser.newContext({ locale: 'zh-CN', viewport: { width: 1280, height: 860 } });
    const consolePage = await ctx.newPage();
    const errors = [];
    consolePage.on('pageerror', e => errors.push('console: ' + e.message));
    await consolePage.addInitScript(() => {
      localStorage.setItem('xgoduck.hardwareCheckAck', '1');
      localStorage.setItem('xgoduck.singleControlTipSeen', '1');
    });
    await installRoutes(consolePage);
    await consolePage.goto('http://duck.test:9527/');
    const hwCheck = consolePage.locator('#hardware-check');
    if (await hwCheck.isVisible().catch(() => false)) {
      await hwCheck.locator('button').last().click();
      await hwCheck.waitFor({ state: 'hidden' });
    }

    assert.equal(await consolePage.locator('#brand-title').innerText(), 'XGO-Duck');
    assert.equal(await consolePage.title(), 'XGO-Duck 控制台');
    assert.equal(await consolePage.locator('#robot-profile-name').innerText(), 'XGO-Duck');
    assert.equal(await consolePage.locator('#mode-profile-pill').innerText(), 'XGO-Duck');
    await consolePage.locator('#headstand').waitFor({ state: 'visible' });
    await checkUpgrade(consolePage, '版本升级', '发现新版本 v');
    assert.equal(await consolePage.locator('.nav [data-upgrade-link]').isVisible(), true);
    if (shotDir) {
      fs.mkdirSync(shotDir, { recursive: true });
      await consolePage.screenshot({ path: path.join(shotDir, 'console-update.png') });
    }

    // Open profile modal and verify both images load
    await consolePage.locator('#robot-profile-trigger').click();
    await consolePage.locator('#robot-profile-dialog').waitFor({ state: 'visible' });
    await consolePage.waitForFunction(() =>
      ['duck', 'bd'].every(id => {
        const img = document.querySelector(`#rprof-card-${id} img`);
        return img && img.complete && img.naturalWidth > 100;
      })
    );
    assert.equal(await consolePage.locator('#rprof-apply').isDisabled(), true);

    // Select BD card -> shows armed warning text & enables apply
    await consolePage.locator('#rprof-card-bd').click();
    assert.equal(await consolePage.locator('#rprof-apply').isDisabled(), false);
    assert.match(await consolePage.locator('#rprof-apply').innerText(), /XGO-BD/);
    if (shotDir) {
      await consolePage.waitForTimeout(150);
      fs.mkdirSync(shotDir, { recursive: true });
      await consolePage.screenshot({ path: path.join(shotDir, 'console-profile-modal.png') });
    }

    // Apply switch to XGO-BD
    await consolePage.locator('#rprof-apply').click();
    await consolePage.waitForFunction(() => document.getElementById('brand-title').textContent === 'XGO-BD');
    assert.equal(await consolePage.title(), 'XGO-BD 控制台');
    assert.equal(await consolePage.locator('#robot-profile-trigger').getAttribute('data-profile'), 'bd');
    assert.equal(await consolePage.locator('#mode-profile-pill').innerText(), 'XGO-BD');
    await consolePage.locator('#headstand').waitFor({ state: 'hidden' });
    assert.equal(cameraFlip, true, 'Switching to BD must default backend camera flip to true');
    await consolePage.locator('#rprof-close').click();
    if (shotDir) {
      await consolePage.screenshot({ path: path.join(shotDir, 'console-bd-active.png') });
    }

    // Toggle English on console -> keeps XGO-BD brand
    await consolePage.locator('#language').click();
    await checkUpgrade(consolePage, 'Update', 'Update available · v');
    assert.equal(await consolePage.locator('#brand-title').innerText(), 'XGO-BD');
    assert.equal(await consolePage.title(), 'XGO-BD');
    assert.equal(await consolePage.locator('#headstand').isVisible(), false);
    offline = true;
    const failedCheck = consolePage.waitForEvent('requestfailed', req => req.url().endsWith('/api/version/latest'));
    await consolePage.reload();
    await failedCheck;
    offline = false;
    assert.equal(await consolePage.locator('[data-update-notice]').isHidden(), true);
    assert.equal(await consolePage.locator('[data-upgrade-link]').getAttribute('href'), installer);
    assert.equal(await consolePage.locator('[data-app-version]').innerText(), 'v' + version);
    await consolePage.waitForFunction(() => document.getElementById('brand-title').textContent === 'XGO-BD'
      && document.getElementById('rx').textContent.includes('99.9'));
    assert.equal(await consolePage.locator('#headstand').isVisible(), false);
    assert.equal(await consolePage.locator('#headstand').isDisabled(), true);
    assert.equal(await consolePage.locator('#roulade').isVisible(), true);

    // 2. Cockpit (/) desktop test
    const cockpitPage = await ctx.newPage();
    cockpitPage.on('pageerror', e => errors.push('cockpit: ' + e.message));
    await installRoutes(cockpitPage);
    await cockpitPage.goto('http://duck.test/');

    await cockpitPage.waitForFunction(() => document.getElementById('brandName').textContent === 'XGO-BD');
    assert.equal(await cockpitPage.title(), 'XGO-BD 驾驶舱');
    assert.equal(await cockpitPage.locator('#brandMarkLetter').innerText(), 'B');
    assert.equal(await cockpitPage.locator('#profileChipValue').innerText(), 'XGO-BD');
    await cockpitPage.waitForFunction(() => document.getElementById('flipCamera').getAttribute('aria-checked') === 'true');
    assert.equal(await cockpitPage.locator('#flipCamera').innerText(), '画面已翻转');
    const headstand = cockpitPage.locator('[data-motion=headstand]');
    assert.equal(await headstand.isHidden(), true);
    assert.equal(await headstand.isDisabled(), true);
    await checkUpgrade(cockpitPage, '版本升级 · v' + nextVersion, '新版 v');
    if (shotDir) {
      await cockpitPage.screenshot({ path: path.join(shotDir, 'cockpit-bd-desktop.png') });
    }

    // Manually toggle camera flip off in cockpit
    await cockpitPage.locator('#flipCamera').click();
    await cockpitPage.waitForFunction(() => document.getElementById('flipCamera').getAttribute('aria-checked') === 'false');
    assert.equal(await cockpitPage.locator('#flipCamera').innerText(), '翻转画面');
    assert.equal(cameraFlip, false);

    // Switch back to XGO-Duck via Cockpit top chip
    await cockpitPage.locator('#openProfile').click();
    await cockpitPage.locator('#robot-profile-dialog').waitFor({ state: 'visible' });
    await cockpitPage.locator('#rprof-card-duck').click();
    await cockpitPage.locator('#rprof-apply').click();
    await cockpitPage.waitForFunction(() => document.getElementById('brandName').textContent === 'XGO-Duck');
    assert.equal(await cockpitPage.title(), 'XGO-Duck 驾驶舱');
    assert.equal(await cockpitPage.locator('#profileChipValue').innerText(), 'XGO-Duck');
    await cockpitPage.locator('#rprof-close').click();
    await headstand.waitFor({ state: 'visible' });
    assert.equal(await headstand.innerText(), '倒立');
    assert.equal(await headstand.isDisabled(), true, 'Profile switch disarms until the user stands again.');
    enabled = true;
    await cockpitPage.locator('[data-motion=headstand]:enabled').waitFor();
    if (shotDir) await cockpitPage.screenshot({ path: path.join(shotDir, 'cockpit-update.png') });
    await cockpitPage.locator('#settings').click();
    await cockpitPage.locator('#quickPanel [data-upgrade-link]').waitFor({ state: 'visible' });
    if (shotDir) await cockpitPage.screenshot({ path: path.join(shotDir, 'cockpit-settings.png') });
    await cockpitPage.locator('#closeConfig').click();
    await cockpitPage.locator('#language').click();
    await checkUpgrade(cockpitPage, 'Update · v' + nextVersion, 'New v');
    assert.equal(await headstand.innerText(), 'Headstand');
    headstandLoaded = false;
    await headstand.waitFor({ state: 'hidden' });
    headstandLoaded = true;
    await headstand.waitFor({ state: 'visible' });
    // A headstand started from the other page must be stoppable without a first-use dialog.
    inverted = true;
    await cockpitPage.getByRole('button', { name: 'Exit headstand', exact: true }).waitFor();
    await cockpitPage.locator('#language').click();
    assert.equal(await headstand.innerText(), '退出倒立');
    const exit = cockpitPage.waitForRequest(req => req.url().endsWith('/api/cockpit/motion'), { timeout: 3000 });
    await headstand.click();
    assert.equal((await exit).postDataJSON().kind, 'headstand_exit');
    inverted = false;
    await cockpitPage.getByRole('button', { name: '倒立', exact: true }).waitFor();
    await cockpitPage.setViewportSize({ width: 390, height: 844 });
    await cockpitPage.locator('#clean').click();
    await cockpitPage.locator('[data-hud-choice=sticks]').click();
    await checkUpgrade(cockpitPage, '版本升级 · v' + nextVersion, '新版 v');
    if (shotDir) await cockpitPage.screenshot({ path: path.join(shotDir, 'cockpit-phone-default.png') });
    await cockpitPage.locator('#clean').click();
    await cockpitPage.locator('[data-hud-choice=all]').click();
    await checkUpgrade(cockpitPage, '版本升级 · v' + nextVersion, '新版 v');
    if (shotDir) await cockpitPage.screenshot({ path: path.join(shotDir, 'cockpit-phone-update.png') });
    enabled = false;
    await consolePage.bringToFront();
    await consolePage.locator('#headstand').waitFor({ state: 'visible' });
    assert.equal(cameraFlip, false);

    // 3. Calibration page (/calibrate.html): XGO-Duck vs XGO-BD
    const calPage = await ctx.newPage();
    calPage.on('pageerror', e => errors.push('calibrate: ' + e.message));
    await installRoutes(calPage);
    await calPage.goto('http://duck.test:9527/calibrate.html');
    await calPage.waitForFunction(() => !document.getElementById('complete-calibration').disabled);

    assert.equal(await calPage.title(), '标定 · XGO-Duck');
    assert.equal(await calPage.locator('#overview-title').innerText(), '舵机标定');
    assert.equal(await calPage.locator('#unified-panel').isVisible(), true);
    assert.equal(await calPage.locator('#neck-panel').isVisible(), true);
    assert.equal(await calPage.locator('#single-panel').isHidden(), true);
    assert.equal(await calPage.locator('#finish-single-row').isVisible(), true);
    assert.equal(await calPage.locator('#finish-recheck-link').getAttribute('href'), '#main-joints-title');
    assert.deepEqual(await calPage.locator('section .cal-step').allTextContents(), ['01', '02', '03', '04']);

    // Switch to XGO-BD from calibration page header
    await calPage.locator('#robot-profile-trigger').click();
    await calPage.locator('#robot-profile-dialog').waitFor({ state: 'visible' });
    await calPage.locator('#rprof-card-bd').click();
    await calPage.locator('#rprof-apply').click();
    await calPage.waitForFunction(() =>
      document.getElementById('unified-panel').hidden &&
      document.getElementById('neck-panel').hidden &&
      !document.getElementById('single-panel').hidden &&
      document.querySelectorAll('#single-id option').length === 15
    );
    await calPage.locator('#rprof-close').click();

    assert.equal(await calPage.title(), '标定 · XGO-BD');
    assert.equal(await calPage.locator('#overview-title').innerText(), 'XGO-BD 标定');
    assert.match(await calPage.locator('#overview-sequence').innerText(), /单舵机标定/);
    assert.equal(await calPage.locator('#unified-panel').isHidden(), true);
    assert.equal(await calPage.locator('#neck-panel').isHidden(), true);
    assert.equal(await calPage.locator('#single-panel').isVisible(), true);
    assert.equal(await calPage.locator('#single-bd-guide').isVisible(), true);
    assert.equal(await calPage.locator('#single-bd-steps li').count(), 4);
    assert.equal(await calPage.locator('#single-intro').isHidden(), true);
    assert.equal(await calPage.locator('#finish-single-row').isHidden(), true);
    assert.equal(await calPage.locator('#finish-recheck-link').getAttribute('href'), '#single-title');
    assert.equal(await calPage.locator('#finish-faq-link').getAttribute('href'), 'https://wiki.xgorobot.com/xgo/kb/xgo-duck/duck-troubleshooting');
    assert.deepEqual(await calPage.locator('section:not([hidden]) .cal-step').allTextContents(), ['01', '02', '03']);
    assert.equal(await calPage.locator('#single-id').inputValue(), '10');
    assert.deepEqual(
      await calPage.locator('#single-id optgroup').evaluateAll(groups => groups.map(g => g.label)),
      ['左腿', '右腿', '头颈']
    );
    assert.deepEqual(
      await calPage.locator('#single-id option').evaluateAll(opts => opts.map(o => Number(o.value))),
      [10, 11, 12, 13, 14, 20, 21, 22, 23, 24, 30, 31, 32, 33, 34]
    );

    // Verify DOM order: #single-panel precedes #imu-panel precedes #finish
    const order = await calPage.evaluate(() =>
      Array.from(document.querySelectorAll('main > section:not([hidden])')).map(el => el.id)
    );
    assert.deepEqual(order, ['single-panel', 'imu-panel', 'finish']);

    // Verify all single-servo images loaded cleanly
    await calPage.waitForFunction(() => {
      const imgs = Array.from(document.querySelectorAll('#single-pictures img'));
      return imgs.length >= 2 && imgs.every(img => img.complete && img.naturalWidth > 0);
    });

    // Switching profile on /calibrate.html cleanly exits calibration, switches, and re-enters unloaded
    await calPage.waitForFunction(() => !document.getElementById('single-start').disabled);
    assert.equal(await calPage.locator('#single-progress').innerText(), '本次已标定 0 / 15');
    assert.equal(await calPage.locator('#single-start').innerText(), '设置 10 号舵机中位');
    await calPage.locator('#single-start').click();
    await calPage.waitForFunction(() =>
      document.getElementById('single-progress').textContent === '本次已标定 1 / 15'
    );
    const opt10 = await calPage.locator('#single-id option[value="10"]').textContent();
    assert.ok(opt10.startsWith('✓ ID 10'), 'Expected calibrated checkmark on ID 10, got: ' + opt10);

    // Unloading all before IMU / readjustment must preserve session calibration progress
    await calPage.locator('#single-unload').click();
    await calPage.waitForFunction(() => !document.getElementById('single-start').disabled);
    assert.equal(await calPage.locator('#single-progress').innerText(), '本次已标定 1 / 15');
    assert.ok((await calPage.locator('#single-id option[value="10"]').textContent()).startsWith('✓ ID 10'));

    if (shotDir) {
      fs.mkdirSync(shotDir, { recursive: true });
      await calPage.screenshot({ path: path.join(shotDir, 'calibrate-bd-desktop.png'), fullPage: true });
    }

    // English toggle on XGO-BD calibration page
    await calPage.locator('#language').click();
    assert.equal(await calPage.title(), 'Calibration · XGO-BD');
    assert.equal(await calPage.locator('#overview-title').innerText(), 'XGO-BD calibration');
    assert.equal(await calPage.locator('#single-progress').innerText(), 'Calibrated in this session: 1 / 15');
    assert.equal(await calPage.locator('#single-bd-steps li').count(), 4);
    assert.equal(await calPage.locator('#finish-faq-link').getAttribute('href'), 'https://wiki.xgorobot.com/kb/the-xgo-series-robot/duck-troubleshooting?model=duck');

    // Narrow mobile viewport check (Chinese)
    await calPage.locator('#language').click();
    await calPage.setViewportSize({ width: 390, height: 844 });
    assert.ok(await calPage.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'no horizontal overflow at 390px');
    if (shotDir) {
      await calPage.screenshot({ path: path.join(shotDir, 'calibrate-bd-mobile.png'), fullPage: true });
    }

    assert.deepEqual(errors, [], 'Unexpected browser errors: ' + errors.join('; '));
    console.log('robot-profile UI test passed:', writes.map(w => `${w.path}:${JSON.stringify(w.body)}`).join(', '));
  } finally {
    await browser.close();
  }
})();
