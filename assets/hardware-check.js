/* 9527 hardware reminder. Only an explicit confirmation enables later arm clicks. */
(() => {
  const key = 'xgo_duck_hardware_check_v1';
  const stop = document.getElementById('stop');
  let choice = '', dialog;

  function savedChoice() {
    if (choice === 'confirmed') return choice;
    try { return localStorage.getItem(key) || choice; } catch { return choice; }
  }

  function dismiss(result) {
    if (result === 'confirmed' || savedChoice() !== 'confirmed') {
      choice = result;
      try { localStorage.setItem(key, result); } catch {}
      if (result === 'confirmed') {
        // This inspection also covers the cockpit's earlier rear-cover reminder.
        try { document.cookie = 'xgo_duck_rear_cover_ack=1; Max-Age=31536000; Path=/; SameSite=Lax'; } catch {}
      }
    }
    dialog.close();
  }

  function show() {
    if (dialog?.open) return;
    if (!dialog) {
      dialog = document.createElement('dialog');
      dialog.id = 'hardware-check';
      dialog.setAttribute('aria-labelledby', 'hardware-check-title');
      document.body.append(dialog);
      dialog.addEventListener('cancel', event => { event.preventDefault(); dismiss('later'); });
      dialog.addEventListener('keydown', event => {
        if (event.repeat && event.key === 'Enter') event.preventDefault();
      });
    }
    const t = (en, zh) => document.documentElement.lang.startsWith('zh') ? zh : en;
    dialog.innerHTML = `
      <div class="hardware-heading"><h2 id="hardware-check-title" tabindex="-1" autofocus>${t('Check the hardware before moving Duck', '运动前，请检查扩展板和保护壳')}</h2>
        ${stop ? '<button class="stop" type="button" data-release>' + t('Torque off', '舵机卸力') + '</button>' : ''}</div>
      <div class="hardware-body">
        <div class="hardware-steps">
          <figure>
            <figcaption><h3>${t('1. Check the expansion board version', '1. 确认扩展板版本')}</h3>
              <p class="hardware-version"><strong>${t('V1.2 expansion boards need no insulating tape.', 'V1.2 扩展板无需贴绝缘胶带。')}</strong>
                <button type="button" data-switch-board aria-controls="hardware-board-note hardware-board-photo">${t('View V1.2 photo', '查看 V1.2 实物图')}</button></p>
              <div id="hardware-board-note" aria-live="polite">
                <p>${t('On V1.1 and earlier boards, cover the area outlined in yellow on the underside with electrical tape before connecting the UNO Q. If tape is already in place, check that it covers the entire area and is firmly attached.', 'V1.1 及更早版本请在插接 UNO Q 前，用电工绝缘胶带盖住扩展板背面的黄框区域。已贴好胶带的，只需确认覆盖完整、粘贴牢固。')}</p>
                <p hidden>${t('Look for the V1.2 marking above the LUWU logo at the top left. Select the photo to enlarge it.', '看图中左上角，LUWU 标志上方印有「V1.2」。点击图片可放大查看。')}</p>
              </div>
            </figcaption>
            <div id="hardware-board-photo">
              <a class="hardware-picture" href="hardware-insulation.webp" target="_blank" rel="noopener"><img src="hardware-insulation.webp" width="1208" height="910" alt="${t('Enlarge the photo showing the tape location on the underside of the expansion board', '放大查看扩展板背面黄框标出的贴胶带位置')}"></a>
              <a class="hardware-picture" href="hardware-board-v12.png" target="_blank" rel="noopener" hidden><span class="hardware-v12"><img loading="lazy" src="hardware-board-v12.png" width="1134" height="850" alt="${t('Enlarge the V1.2 expansion board photo with the version marked at the top left', '放大查看 V1.2 扩展板实物图，版本号在左上角')}"></span></a>
            </div>
          </figure>
          <figure>
            <figcaption><h3>${t('2. Tighten both side screws', '2. 拧紧保护壳两侧螺丝')}</h3>
              <p class="hardware-cover-warning"><strong>${t('We do not recommend using a cover without a screw on each side.', '没有两侧螺丝加固的保护壳不建议使用。')}<br>
                ${t('Please 3D print the latest cover and matching parts.', '请打印最新的保护壳和相关结构。')}</strong></p>
              <p>${t('Align the cover with the threaded holes in the new 3D-printed battery housing.', '将保护壳对准新版电池仓 3D 打印件上的螺纹孔。')}
                <strong>${t('Fit one M2 × 6 screw on each side and tighten both.', '左右两侧各装一颗 M2 × 6 螺丝，并拧紧。')}</strong>
                ${t('Check that the cover is secure before moving Duck.', '轻推保护壳，确认没有松动，再让小鸭运动。')}</p>
            </figcaption>
            <a class="hardware-picture" href="hardware-rear-cover.webp" target="_blank" rel="noopener"><span class="hardware-cover"><img src="hardware-rear-cover.webp" width="603" height="474" alt="${t('Enlarge the side view of the cover and battery housing. Fit the matching screw on the opposite side.', '放大查看保护壳与电池仓的侧边固定位置，另一侧也要装上螺丝。')}"></span></a>
          </figure>
        </div>
        <details><summary>${t('See where the boards can touch', '查看可能短路的接触位置')}</summary>
          <img src="hardware-contact.webp" loading="lazy" width="968" height="796" alt="${t('Arrows indicating the possible contact points', '红色箭头标出了可能接触的位置')}"></details>
      </div>
      <div class="hardware-choices"><button type="button" data-later>${t('Check later', '稍后检查')}</button>
        <button type="button" data-confirm>${t('I checked my hardware', '已按板型完成检查')}</button></div>`;
    const switchBoard = dialog.querySelector('[data-switch-board]');
    const viewPhoto = switchBoard.textContent;
    switchBoard.onclick = () => {
      for (const item of dialog.querySelectorAll('#hardware-board-note > p, #hardware-board-photo > a')) {
        item.hidden = !item.hidden;
      }
      switchBoard.textContent = dialog.querySelector('.hardware-v12').parentElement.hidden
        ? viewPhoto : t('Back to tape guide', '返回贴胶示意图');
    };
    dialog.querySelector('[data-later]').onclick = () => dismiss('later');
    dialog.querySelector('[data-confirm]').onclick = () => dismiss('confirmed');
    if (stop) dialog.querySelector('[data-release]').onclick = () => { dismiss('later'); stop.click(); };
    dialog.showModal();
  }

  for (const button of document.querySelectorAll('[data-hardware-arm]')) {
    button.addEventListener('click', event => {
      if (savedChoice() === 'confirmed') return;
      event.preventDefault();
      event.stopImmediatePropagation();
      show();
    }, true);
    button.addEventListener('keydown', event => {
      if (event.repeat && event.key === 'Enter') event.preventDefault();
    });
  }
  function openLinkedReminder() {
    if (location.hash === '#hardware-check') show();
  }
  window.addEventListener('hashchange', openLinkedReminder);
  if (!savedChoice()) show();
  else openLinkedReminder();
})();
