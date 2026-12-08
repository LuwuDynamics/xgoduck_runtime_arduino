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
        <p class="hardware-risk">${t('Before handling the boards, switch off Duck and disconnect the battery and USB. A fall can bring exposed pins into contact and cause a short circuit.', '拆装前请关机，并断开电池和 USB 供电。跌倒时，两块板上的裸露引脚可能接触，造成短路。')}</p>
        <div class="hardware-steps">
          <figure>
            <figcaption><h3>${t('1. Check the insulating tape', '1. 检查绝缘胶带')}</h3>
              <p>${t('On V1.1 and earlier expansion boards, cover the yellow-outlined area on the underside with electrical tape before plugging in the UNO Q. If tape is already fitted, check that it covers the area and is firmly attached. Boards with a cutout at this location can skip this step.', 'V1.1 及更早的扩展板：插接 UNO Q 前，用电工绝缘胶带盖住背面黄框区域。出厂已贴好胶带的，只需检查覆盖完整、粘贴牢固。该位置已开孔的新版扩展板可跳过这一步。')}</p>
            </figcaption>
            <a class="hardware-picture" href="hardware-insulation.webp" target="_blank" rel="noopener"><img src="hardware-insulation.webp" width="1208" height="910" alt="${t('Enlarge the photo showing the tape location on the underside of the expansion board', '放大查看扩展板背面黄框标出的贴胶带位置')}"></a>
          </figure>
          <figure>
            <figcaption><h3>${t('2. Tighten both side screws', '2. 拧紧保护壳两侧螺丝')}</h3>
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
