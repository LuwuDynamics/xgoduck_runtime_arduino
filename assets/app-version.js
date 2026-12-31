/* Keep the local badge and upgrade link usable even if Tools cannot be reached. */
(async () => {
  const badge = document.querySelector('[data-app-version]');
  if (!badge) return;
  const link = document.querySelector('[data-upgrade-link]');
  const notice = document.querySelector('[data-update-notice]');
  const cockpit = !!document.getElementById('cockpit');
  let latest = null;

  function render() {
    if (!link || !notice) return;
    const zh = document.documentElement.lang.startsWith('zh');
    const label = zh ? '版本升级' : 'Update';
    const update = latest ? (zh ? '发现新版本 v' : 'Update available · v') + latest : '';
    link.textContent = label + (cockpit && latest ? ' · v' + latest : '') + ' ↗';
    link.toggleAttribute('data-available', !!latest);
    notice.href = link.href;
    notice.hidden = !latest;
    notice.title = update;
    notice.textContent = latest ? (cockpit ? (zh ? '新版 v' : 'New v') + latest : update) + ' ↗' : '';
  }

  async function check() {
    let result;
    try {
      const response = await fetch('/api/version/latest', {cache:'no-store', signal:AbortSignal.timeout(7000)});
      if (response.ok) result = await response.json();
    } catch {
      // Retry quietly when the board comes back online.
    }
    latest = result?.update_available === true ? result.latest_version : null;
    render();
    setTimeout(check, result?.latest_version ? 6 * 3600000 : 5 * 60000);
  }

  window.addEventListener('duck-languagechange', render);
  window.addEventListener('duck-panel-languagechange', render);
  render();
  try {
    const response = await fetch('/api/version', {cache:'no-store'});
    if (!response.ok) return;
    const {version} = await response.json();
    if (typeof version !== 'string' || !version) return;
    badge.textContent = 'v' + version;
    badge.hidden = false;
  } catch {
    return;
  }
  if (link && notice) void check();
})();
