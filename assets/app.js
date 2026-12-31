const $=id=>document.getElementById(id);
const {t,setText}=window.DuckPanelLanguage;
const toggleLabel=enabled=>enabled?t('On','开'):t('Off','关');
// FEETECH HLS status byte, section 3.2 of the register table.
const servoAlarmBits = [
  [0x01, 'Voltage out of range', '电压异常'],
  [0x02, 'Magnetic encoder fault', '磁编码器异常'],
  [0x04, 'Overheating', '过热'],
  [0x08, 'Overcurrent', '过流'],
];
const hexByte = value => '0x' + value.toString(16).toUpperCase().padStart(2, '0');
function alarmDetails(entries, hiddenBits = 0) {
  return entries.map(([id, alarm]) => {
    const meanings = [];
    let unknown = alarm.code;
    for (const [bit, en, zh] of servoAlarmBits) {
      if ((alarm.code & ~hiddenBits) & bit) meanings.push(t(en, zh));
      unknown &= ~bit;
    }
    if (!meanings.length) meanings.push(t('Unknown alarm', '未知报警'));
    else if (unknown) meanings.push(t('Unknown flag', '未知报警位') + ' ' + hexByte(unknown));
    const when = alarm.active ? t('current', '当前') : t('last 2 s', '最近 2 秒');
    return `ID ${id} · ${meanings.join(t(' + ', '、'))} · ${hexByte(alarm.code)} (${when})`;
  }).join(' / ');
}

function showEncoderAlarms(encoders) {
  const entries = Object.entries(encoders);
  const details = $('servo-encoder');
  details.hidden = !entries.length;
  if (entries.length) {
    details.setAttribute('data-recent', String(!entries.some(([, alarm]) => alarm.active)));
    setText('servo-encoder-ids', () => entries.map(([id, alarm]) =>
      `ID ${id} · ${alarm.active ? t('Reporting now', '当前上报') : t('Reported in the last 5 s', '最近 5 秒上报过')}`).join(' / '));
  } else {
    details.open = false;
  }
  const warnings = entries.filter(([, alarm]) => ['persistent', 'repeated'].includes(alarm.level));
  $('encoder-warning').hidden = !warnings.length;
  if (warnings.length) setText('encoder-warning', () => warnings.map(([id, alarm]) =>
    `ID ${id} · ${alarm.level === 'persistent' ? t('Persistent encoder fault', '编码器持续异常')
      : t('Repeated encoder faults', '编码器反复报异常')}`).join(' / ') + t('. Check the indicated servos.', '。请检查对应舵机。'));
}

function showServoAlarms(alarms, encoders) {
  const entries = Object.entries(alarms || {}).filter(([, alarm]) => alarm.code > 0);
  // Older boards expose only the status byte, without episode history.
  showEncoderAlarms(encoders ?? Object.fromEntries(entries.filter(([, alarm]) => alarm.code & 0x02)));
  const currents = entries.filter(([, alarm]) => (alarm.code & ~0x02) === 0x08);
  const faults = entries.filter(([, alarm]) => alarm.code & ~(0x02 | 0x08));
  const details = $('servo-current');
  details.hidden = !currents.length;
  if (currents.length) {
    const active = currents.some(([, alarm]) => alarm.active);
    details.setAttribute('data-recent', String(!active));
    setText('servo-current-label', () => active ? t('High current', '电流偏高') : t('Recent high current', '刚才电流偏高'));
    setText('servo-current-ids', () => alarmDetails(currents, 0x02));
  } else {
    details.open = false;
  }
  $('servo-alarms').hidden = !faults.length;
  if (faults.length) setText('servo-alarms', () => t('Servo alarm', '舵机报警') + '　' + alarmDetails(faults, 0x02));
}

function showFirstControlTip() {
  const key = 'xgoduck.singleControlTipSeen';
  try {
    if (localStorage.getItem(key)) return;
    localStorage.setItem(key, '1');
  } catch (_) { /* Storage may be unavailable in private browsing. */ }
  const help = $('single-control-help');
  setText('single-control-text', () => help.textContent);
  $('single-control-tip').hidden = false;
  $('dismiss-control-tip').onclick = () => { $('single-control-tip').hidden = true; };
}
showFirstControlTip();
const actionLabels={
  pick:['Pick','叼东西'],roulade:['Roulade','翻滚'],headstand:['Headstand','倒立'],
  headstand_exit:['Exit headstand','退出倒立'],sit:['Sit','坐下'],stand:['Stand','站起'],
  left_kick:['Left kick','左脚踢球'],right_kick:['Right kick','右脚踢球']
};
const modeLabels={
  shadow:['inference only','仅推理'],off:['torque off','舵机卸力'],hold:['default pose','默认姿态'],
  policy:['walk','行走'],calibrate:['calibration','标定'],servo_debug:['servo setup','舵机设置'],
  sit:['sit','坐姿'],stand:['stand','正在站起'],headstand:['headstand','倒立'],
  left_kick:['left kick','左脚踢球'],right_kick:['right kick','右脚踢球']
};
const recoveryLabels={walk:['Walking','行走中'],default_pose:['Preparing to get up','准备起身'],getup:['Getting up','正在起身']};
const serverMessages=new Map([
  ['Request failed.','请求失败。'],
  ['Could not read robot status.','暂时无法读取小鸭状态。'],
  ['Not calibrated. Hold the board upright and still.','尚未标定，请将主板竖直放稳。'],
  ['Saved IMU calibration loaded.','已加载保存的 IMU 标定。'],
  ['IMU calibrated and saved.','IMU 标定已保存。'],
  ['IMU calibration reset. Previous calibration backed up.','IMU 标定已重置，原标定结果已备份。'],
  ['Calibration cancelled. Previous calibration kept.','标定已取消，已保留上一次结果。'],
  ['Calibration could not be loaded. Calibrate again or reset it.','无法加载 IMU 标定，请重新标定或重置。'],
  ['IMU calibration is in progress. Wait for it to finish or exit calibration.','IMU 正在标定，请等待完成或退出标定。'],
  ['Hold the board upright with the battery connector pointing up.','请让主板保持竖直，电池接口朝上。'],
  ['Stop motion and hold the board upright and still.','请停止运动，将主板竖直放稳。'],
  ['Unload all joints before calibrating the IMU.','请先卸力所有舵机，再标定 IMU。'],
  ['Wait for the current action to finish before calibrating.','请等当前动作完成后再标定。'],
  ['IMU readings are stale. Check the connection and try again.','IMU 读数已过期，请检查连接后重试。'],
  ['IMU readings were interrupted. Try again.','IMU 读数中断，请重试。'],
  ['The IMU restarted. Try again.','IMU 已重启，请重试。'],
  ['Not enough IMU readings. Check the connection and try again.','IMU 读数不足，请检查连接后重试。'],
  ['Not enough IMU readings. Keep the board still and try again.','IMU 读数不足，请保持主板静止后重试。'],
  ['Unexpected acceleration. Keep the board still and try again.','加速度异常，请保持主板静止后重试。'],
  ['IMU vector must have three values','IMU 读数无效，请检查 IMU 后重试。'],
  ['IMU contains nonfinite values','IMU 读数无效，请检查 IMU 后重试。'],
  ['Movement detected. Hold the board still and try again.','检测到晃动，请保持主板静止后重试。'],
  ['Calibrating gyroscope sensitivity (COD)… Keep the board still.','正在校准陀螺仪灵敏度（COD）…请保持主板静止。'],
  ['IMU gyroscope calibration (COD) failed to start. Try again.','陀螺仪精度校准（COD）启动失败，请重试。'],
  ['IMU gyroscope calibration (COD) timed out. Try again.','陀螺仪精度校准（COD）超时，请重试。'],
  ['Lost connection while running IMU gyroscope calibration (COD).','陀螺仪精度校准（COD）期间连接中断，请重试。'],
  ['Gyroscope zero offset is too large. Check the IMU and try again.','陀螺仪零偏过大，请检查 IMU 后重试。'],
  ['Calibration cancelled because the control mode changed.','控制模式已切换，标定已取消。'],
  ['Calibration cancelled because the app stopped.','应用已停止，标定已取消。'],
  ['App stopped. Calibration cancelled.','应用已停止，标定已取消。'],
  ['Stop motion before resetting IMU calibration.','请先停止运动，再重置 IMU 标定。'],
  ['Could not reset calibration. Previous calibration kept.','无法重置 IMU 标定，已保留上一次结果。'],
  ['MCU feedback is stale','STM32 反馈已过期。'],
  ['IMU feedback is stale','IMU 反馈已过期。'],
  ['required servo feedback / IMU missing','缺少必要的舵机或 IMU 反馈。'],
  ['STM32 feedback timed out; motion paused, holding last targets','STM32 反馈超时，运动已暂停，舵机保持上一次目标位置。'],
  ['sensor feedback lost; disarmed','IMU 姿态反馈中断，舵机已卸力','IMU attitude feedback interrupted. Servos disarmed.'],
  ['MCU released torque during the feedback pause','反馈中断期间，STM32 已卸力。'],
  ['calibrate/servo_debug heartbeat lost; exited','标定或舵机设置页面失去连接，已退出当前模式。'],
  ['exit calibrate/servo_debug first','请先退出标定或舵机设置。'],
  ['exit calibrate/servo_debug before sit/stand','请先退出标定或舵机设置，再执行坐下或站起。'],
  ['motion commands disabled in calibrate/servo_debug','标定或舵机设置期间无法发送运动指令。'],
  ['Action preparation timed out; action cancelled.','动作准备超时，已取消。'],
  ['Roulade start timed out; action cancelled.','翻滚启动超时，已取消。'],
  ['stand up before switching to walk','请先站起，再切换到行走。'],
  ['stand up before switching roller mode','请先站起，再切换滑行模式。'],
  ['stand up before starting pick','请先站起，再叼东西。'],
  ['stand up before starting roulade','请先站起，再翻滚。'],
  ['wait for the current action to finish preparing','请等待当前动作准备完成。'],
  ['wait for kick to finish before switching to walk','请等踢球完成后再切换到行走。'],
  ['wait for kick to finish before switching roller mode','请等踢球完成后再切换滑行模式。'],
  ['wait for roulade to finish before switching roller mode','请等翻滚完成后再切换滑行模式。'],
  ['wait for kick to finish before sit/stand','请等踢球完成后再坐下或站起。'],
  ['wait for kick to finish before pick','请等踢球完成后再叼东西。'],
  ['wait for kick to finish before roulade','请等踢球完成后再翻滚。'],
  ['wait for pick/roulade to finish before sitting','请等叼取或翻滚完成后再坐下。'],
  ['wait for get-up recovery before sit/stand','请等待起身完成，再坐下或站起。'],
  ['sit/stand is already active','坐下或站起动作正在进行。'],
  ['stand is only available after sit','小鸭坐下后才能执行站起动作。'],
  ['kick requires shadow/policy mode','请先切换到仅推理或行走模式，再踢球。'],
  ['pick requires shadow/policy mode','请先切换到仅推理或行走模式，再叼东西。'],
  ['roulade requires shadow/policy mode','请先切换到仅推理或行走模式，再翻滚。'],
  ['kick only while walking upright with no other action','踢球需要小鸭在行走模式下站稳，且没有其他动作。'],
  ['pick only while walking upright','叼东西需要小鸭在行走模式下站稳。'],
  ['roulade only while walking','翻滚需要小鸭处于行走模式。'],
  ['wait for roulade to finish','请等待翻滚结束。'],
  ['wait for IMU feedback before roulade','请等待 IMU 反馈后再翻滚。'],
  ['headstand model not loaded for this robot profile','当前机型未加载倒立模型。'],
  ['exit skating mode before headstand','请先关闭滑行模式，再倒立。'],
  ['wait for kick to finish before headstand','请等踢球完成后再倒立。'],
  ['stand up before starting headstand','请先站起，再倒立。'],
  ['headstand requires shadow/policy mode','请先切换到仅推理或行走模式，再倒立。'],
  ['headstand only while walking upright','倒立需要小鸭处于行走站稳状态。'],
  ['wait for IMU feedback before headstand','请等待 IMU 反馈后再倒立。'],
  ['exit headstand first','请先退出倒立。'],
  ['exit headstand before switching to walk','请先退出倒立，再切换到行走。'],
  ['exit headstand before switching roller mode','请先退出倒立，再切换滑行模式。'],
  ['command exceeds bounds','指令参数超出范围。'],
  ['walking vx must be between -0.2 and 0.2','行走前后速度 vx 必须在 −0.2 到 0.2 之间。'],
  ['action scale must be within [0,2]','动作幅度必须在 0 到 2 之间。'],
  ['gyro alpha must be between 0 and 0.95','陀螺仪平滑参数必须在 0 到 0.95 之间。'],
  ['gravity tau must be between 0.01 and 2 seconds','重力平滑时间必须在 0.01 到 2 秒之间。'],
  ['action alpha must be within [0,1]','动作平滑参数必须在 0 到 1 之间。'],
  ['低电压保护中，请充电后重新使能。 Low battery protection is active.','低电压保护中，请充电后重新使能。','Low battery protection is active. Recharge before enabling torque.'],
  ['IMU 标定文件无效或为旧版。请在 9527 的 Control 页重新标定 IMU。','IMU 标定文件无效或为旧版，请重新标定 IMU。','The IMU calibration file is invalid or outdated. Calibrate the IMU again.'],
  ['STM32 未确认舵机使能，请重新点击「站起来」。','STM32 未确认舵机使能，请重新发送动作指令。','STM32 did not confirm torque enable. Send the command again.'],
  ['鸭子正在准备动作，请稍等。','小鸭正在准备动作，请稍等。','Duck is preparing an action. Please wait.']
].map(([original,zh,en=original])=>[original,[en,zh]]));
function localizeMessage(message){
  if(!message)return '';
  for(const [prefix,zh] of [['Previous calibration kept. ','已保留上一次标定结果。'],['Motion command failed: ','运动指令失败。']]){
    if(message.startsWith(prefix))return t(prefix,zh)+localizeMessage(message.slice(prefix.length));
  }
  const imuRetries=message.match(/^No stable IMU readings after (\d+) automatic retries\./);
  if(imuRetries)return t(message,`自动重试 ${imuRetries[1]} 次仍未得到稳定读数。请扶稳主板后再试。`);
  const remaining=message.match(/^旧版软件零位.*尚未完成的 ID：([\d, ]+)。/);
  if(remaining)return t(`Set the mechanical centers on the Calibration page. Remaining servo IDs ${remaining[1]}.`,`请先在标定页设置舵机机械中位。未完成的舵机 ID ${remaining[1]}。`);
  const rollerRange=message.match(/^roller wz must be between (-?[\d.]+) and (-?[\d.]+)$/);
  if(window.DuckPanelLanguage.chinese&&rollerRange)return `滑行转向速度 ωz 必须在 ${rollerRange[1]} 到 ${rollerRange[2]} 之间。`;
  return t(...(serverMessages.get(message)||[message,message]));
}
function requestErrorText(error){
  if(error instanceof TypeError||error instanceof SyntaxError)return t('Could not contact Duck. Check the connection and try again.','暂时无法连接小鸭，请检查连接后重试。');
  return localizeMessage(error.message);
}
let statusBusy=false, commandBusy=false, commandPending=false, rollerBusy=false;
let rollerEnabled=false;
let sitstandPhase='idle', sitstandBusy=false, sitstandReady=false;
let headstandActive=false, headstandBusy=false, headstandLoaded=false;
let kickActive=false, kickBusy=false;
let imuCalibrationActive=false, imuReady=false;
let imuState=null, controlModeAvailable=true;
let actionPreparing=false;
let headingBusy=false;
const motionRanges={
  walk:{forward:.2,backward:.2,strafe:.3,yaw:1,keyboard:[.2,.15,.5]},
  roller:{forward:.4,backward:.4,strafe:0,yaw:.45,keyboard:[.4,0,.45]}
};
function showPreparation(active){
  actionPreparing=!!active;
  if(actionPreparing)for(const id of ['pick','roulade','headstand','sitstand','left_kick','right_kick','roller-mode'])$(id).disabled=true;
}
async function post(path, body){const r=await fetch('/api/'+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});const x=await r.json();if(!r.ok)throw new Error(typeof x.detail==='string'&&x.detail?x.detail:'Request failed.');if(x.preparing)showPreparation(true);return x;}
function showError(e){setText('message',()=>requestErrorText(e));}
function showHeading(h){
  if(!h)return;
  $('heading-hold').checked=h.enabled;setText('heading-state',()=>toggleLabel(h.enabled));
}
$('heading-hold').onchange=async()=>{
  if(headingBusy)return;
  const enabled=$('heading-hold').checked;
  headingBusy=true;$('heading-hold').disabled=true;
  try{showHeading(await post('heading-hold',{enabled}));}
  catch(e){$('heading-hold').checked=!enabled;showError(e);}
  finally{headingBusy=false;$('heading-hold').disabled=false;}
};
async function setMode(mode){try{await post('mode',{mode});setText('message',()=>t('Mode updated','模式已更新'));}catch(e){showError(e);}}
document.querySelectorAll('[data-mode]').forEach(b=>b.onclick=()=>setMode(b.dataset.mode));
function showRoller(enabled){
  const changed=rollerEnabled!==enabled;
  rollerEnabled=enabled;
  $('roller-mode').checked=enabled;setText('roller-state',()=>toggleLabel(enabled));
  $('roller-warning').hidden=!enabled;
  setText('action-profile',()=>enabled?t('Skating','滑行'):t('Walking / other models','行走 / 其他模型'));
  const limits=motionRanges[enabled?'roller':'walk'];
  const strafe=limits.strafe?'±'+limits.strafe:'0';
  setText('motion-limits',()=>t(`Limits: vx -${limits.backward} to +${limits.forward}, vy ${strafe}, ωz ±${limits.yaw}.`,`速度范围 · vx −${limits.backward} 至 +${limits.forward}，vy ${strafe}，ωz ±${limits.yaw}。`));
  setText('left-label',()=>enabled?t('Forward / backward','前进 / 后退'):t('Forward / strafe','前后 / 侧移'));
  if(changed)zero(false);
}
$('roller-mode').onchange=async()=>{
  if(rollerBusy)return;
  const enabled=$('roller-mode').checked;
  showRoller(enabled);
  rollerBusy=true;$('roller-mode').disabled=true;
  try{const r=await post('roller',{enabled});showRoller(r.enabled);showActionSettings(r);setText('message',()=>r.enabled?t('Skating mode on','滑行模式已开启'):t('Skating mode off','滑行模式已关闭'));}
  catch(e){showRoller(!enabled);showError(e);}
  finally{rollerBusy=false;$('roller-mode').disabled=false;}
};
$('pick').onclick=async()=>{try{await post('pick',{});setText('message',()=>t(...actionLabels.pick));}catch(e){showError(e);}};
$('roulade').onclick=async()=>{try{await post('roulade',{});setText('message',()=>t(...actionLabels.roulade));}catch(e){showError(e);}};
function updateHeadstandVisibility(){
  // BD can report the fallback Duck model as loaded. Always keep an active action stoppable.
  const canStart=window.DuckProfile?.current==='duck'&&headstandLoaded;
  $('headstand').hidden=!(canStart||headstandActive);
}
window.addEventListener('duck-profilechange',updateHeadstandVisibility);
function showHeadstand(state){
  const active=!!state?.active;
  const loaded=!!state?.loaded;
  if(active!==headstandActive)zero(false);
  headstandActive=active;
  headstandLoaded=loaded;
  updateHeadstandVisibility();
  setText('headstand',()=>t(...actionLabels[active?'headstand_exit':'headstand']));
  if(active){
    document.querySelector('[data-mode="policy"]').disabled=true;
    $('pick').disabled=$('roulade').disabled=$('sitstand').disabled=true;
    $('left_kick').disabled=$('right_kick').disabled=true;
    $('roller-mode').disabled=true;
  }
}
$('headstand').onclick=async()=>{
  if($('headstand').hidden||headstandBusy||actionPreparing)return;
  const action=headstandActive?'stop':'start';
  headstandBusy=true;$('headstand').disabled=true;
  try{
    const r=await post('headstand',{action});
    showHeadstand(r);
    setText('message',()=>action==='start'?t(...actionLabels.headstand):t(...actionLabels.headstand_exit));
  }catch(e){showError(e);}
  finally{headstandBusy=false;}
};
function showKick(state){
  const active=!!state?.active;
  if(active!==kickActive)zero(false);
  kickActive=active;
  for(const side of ['left','right'])$(side+'_kick').disabled=kickBusy||active||actionPreparing;
  if(active){
    document.querySelector('[data-mode="policy"]').disabled=true;
    $('pick').disabled=$('roulade').disabled=$('headstand').disabled=$('sitstand').disabled=true;
    $('roller-mode').disabled=true;
  }
}
for(const side of ['left','right'])$(side+'_kick').onclick=async()=>{
  if(kickBusy||kickActive||actionPreparing)return;
  kickBusy=true;
  for(const foot of ['left','right'])$(foot+'_kick').disabled=true;
  try{
    showKick(await post(side+'_kick',{}));
    setText('message',()=>t(...actionLabels[side+'_kick']));
  }catch(e){showError(e);}
  finally{
    kickBusy=false;
    for(const foot of ['left','right'])$(foot+'_kick').disabled=kickActive||actionPreparing;
  }
};
function showSitstand(state){
  const phase=state?.phase||'idle';
  if(phase!==sitstandPhase)zero(false);
  sitstandPhase=phase;
  setText('sitstand',()=>t(...actionLabels[phase==='idle'?'sit':'stand']));
  $('sitstand').disabled=sitstandBusy||phase==='stand'||!sitstandReady||kickActive||actionPreparing;
  if(phase!=='idle'){
    document.querySelector('[data-mode="policy"]').disabled=true;
    $('pick').disabled=$('roulade').disabled=$('headstand').disabled=true;
    $('roller-mode').disabled=true;
  }
}
$('sitstand').onclick=async()=>{
  if(sitstandBusy||sitstandPhase==='stand'||!sitstandReady||actionPreparing)return;
  const action=sitstandPhase==='sit'?'stand':'sit';
  sitstandBusy=true;showSitstand({phase:sitstandPhase});
  try{
    const r=await post('sitstand',{action});showSitstand(r);
    setText('message',()=>action==='sit'?t('Sitting','正在坐下'):t('Standing up','正在站起'));
  }catch(e){showError(e);}
  finally{sitstandBusy=false;showSitstand({phase:sitstandPhase});}
};
$('stop').onclick=()=>{zero();setMode('off')};
const keys=new Set(), sticks={left:{x:0,y:0},right:{x:0,y:0}}, resetSticks=[];
let motion=[0,0,0], targetMotion=[0,0,0];
let rollerReleasing=false, stopPending=false;
let lastCommandAt=-Infinity;
const IDLE_HEARTBEAT_MS=300;
const deadzone=v=>Math.abs(v)<=.15?0:v;
function updateMotion(){
  if(kickActive||imuCalibrationActive){targetMotion=[0,0,0];return;}
  const key=(a,b)=>keys.has(a)-keys.has(b);
  const limits=motionRanges[rollerEnabled?'roller':'walk'];
  const forward=deadzone(sticks.left.y);
  targetMotion=[keys.has('w')||keys.has('s')?key('w','s')*limits.keyboard[0]:forward*(forward<0?limits.backward:limits.forward),
    keys.has('a')||keys.has('d')?key('a','d')*limits.keyboard[1]:deadzone(-sticks.left.x)*limits.strafe,
    keys.has('q')||keys.has('e')?key('q','e')*limits.keyboard[2]:deadzone(-sticks.right.x)*limits.yaw];
  targetMotion[0]=Math.max(-limits.backward,Math.min(limits.forward,targetMotion[0]));
  targetMotion[2]=Math.max(-limits.yaw,Math.min(limits.yaw,targetMotion[2]));
}
function showMotion(){
  ['vx','vy','wz'].forEach((id,i)=>$(id+'Value').textContent=motion[i].toFixed(2));
}
function releaseMotion(){
  updateMotion();
  if(rollerEnabled && motion[0] && !targetMotion.some(Boolean)){
    rollerReleasing=true;
    motion=[0,0,0];
  }
  sendCommand();
}
async function sendCommand(){
  if(imuCalibrationActive||!controlModeAvailable)return;
  if(commandBusy){commandPending=true;return;}
  commandBusy=true;commandPending=false;
  if(targetMotion.some(Boolean))rollerReleasing=false;
  const stop=stopPending;
  stopPending=false;
  const rollerRelease=rollerReleasing&&!stop;
  const idleHeartbeat=!stop&&!rollerRelease&&!motion.some(Boolean)&&!targetMotion.some(Boolean);
  lastCommandAt=performance.now();
  motion=motion.map((old,i)=>{const value=.75*old+.25*targetMotion[i];return targetMotion[i]===0&&Math.abs(value)<.02?0:value;});
  showMotion();
  try{
    const result=await post('command',{twist:stop?[0,0,0]:[...motion],
      roller_release:rollerRelease||undefined,idle_heartbeat:idleHeartbeat||undefined});
    if(rollerRelease&&!result.roller_gliding)rollerReleasing=false;
  }catch(e){rollerReleasing=false;showError(e);}
  finally{commandBusy=false;if(commandPending)sendCommand();}
}
function joystick(id,side){
  const zone=$(id),knob=zone.firstElementChild;
  let pointer=null;
  function reset(){
    const old=pointer;pointer=null;
    sticks[side]={x:0,y:0};knob.style.transform='translate(0px,0px)';
    if(old!==null&&zone.hasPointerCapture(old))zone.releasePointerCapture(old);
  }
  resetSticks.push(reset);
  function move(e){
    const b=zone.getBoundingClientRect(),radius=(zone.clientWidth-knob.offsetWidth)/2;
    let dx=e.clientX-b.left-b.width/2,dy=e.clientY-b.top-b.height/2;
    const distance=Math.hypot(dx,dy);
    if(distance>radius){dx*=radius/distance;dy*=radius/distance;}
    knob.style.transform=`translate(${dx}px,${dy}px)`;
    const wasTravelling=targetMotion[0]!==0;
    sticks[side]={x:dx/radius,y:-dy/radius};updateMotion();
    if(rollerEnabled&&wasTravelling&&!targetMotion.some(Boolean))releaseMotion();
  }
  zone.onpointerdown=e=>{if(pointer!==null||e.button!==0)return;e.preventDefault();pointer=e.pointerId;zone.setPointerCapture(pointer);move(e);sendCommand();};
  zone.onpointermove=e=>{if(e.pointerId===pointer)move(e);};
  zone.onpointerup=e=>{if(e.pointerId!==pointer)return;reset();releaseMotion();};
  zone.onpointercancel=zone.onlostpointercapture=e=>{if(e.pointerId===pointer)zero();};
}
joystick('joy-left','left');joystick('joy-right','right');
function zero(send=true){
  rollerReleasing=false;keys.clear();resetSticks.forEach(reset=>reset());motion=[0,0,0];updateMotion();showMotion();
  if(send){stopPending=true;sendCommand();}
}
$('zero').onclick=()=>zero();
['leg-alpha','head-alpha'].forEach(id=>$(id).onchange=()=>post('filter',{leg:+$('leg-alpha').value,head:+$('head-alpha').value}).catch(showError));
const actionInputs=[['action-scale','action_scale'],['leg-alpha','action_alpha'],['head-alpha','action_alpha_head']];
actionInputs.forEach(([id])=>$(id).oninput=()=>$(id+'-value').textContent=(+$(id).value).toFixed(2));
function showActionSettings(settings){
  actionInputs.forEach(([id,key])=>{if(document.activeElement!==$(id)){$(id).value=settings[key];$(id+'-value').textContent=(+$(id).value).toFixed(2);}});
}
$('action-scale').onchange=()=>post('action-scale',{scale:+$('action-scale').value}).catch(showError);
const imuFilters=[['gyro-alpha','gyro_alpha'],['gravity-tau','gravity_tau_s']];
imuFilters.forEach(([id,key])=>{
  const input=$(id),output=$(id+'-value');
  input.oninput=()=>output.textContent=(+input.value).toFixed(2);
  input.onchange=()=>post('imu-filter',{[key]:+input.value}).catch(showError);
});
let gainCheckDone = false, gainCheckBusy = false, gainCheckAfter = 0;
let overcurrentCheckBusy = false, overcurrentCheckAfter = 0, overcurrentCheckedIds = '';
const lowOvercurrent = new Map();
window.addEventListener('pageshow', event => {
  if (event.persisted) {
    overcurrentCheckedIds = '';
    overcurrentCheckAfter = 0;
    lowOvercurrent.clear();
  }
});

let imuCodDialogDismissedFor = null;
function imuPromptReason(state) {
  if (!imuReady || !state || !state.calibrated || state.active) return null;
  if (state.cod_needed) return state.cod_reason === 'board_changed' ? 'board_changed' : 'cod_missing';
  if (state.pitch_calibrated === false) return 'pitch_missing';
  return null;
}
function imuCodSessionKey(state) {
  return 'xgoduck.imuCodPromptDismissed:' + (state?.cod_usid || 'default') + ':' + (imuPromptReason(state) || 'none');
}
function isImuCodDismissed(state) {
  const key = imuCodSessionKey(state);
  if (imuCodDialogDismissedFor === key) return true;
  try { return sessionStorage.getItem(key) === '1'; } catch (_) { return false; }
}
function dismissImuCodDialog() {
  if (imuState) {
    const key = imuCodSessionKey(imuState);
    imuCodDialogDismissedFor = key;
    try { sessionStorage.setItem(key, '1'); } catch (_) {}
  }
  const dlg = $('imu-cod-dialog');
  if (dlg?.open) dlg.close();
}
$('imu-cod-later')?.addEventListener('click', dismissImuCodDialog);
$('imu-cod-dialog')?.addEventListener('cancel', () => {
  if (imuState) {
    const key = imuCodSessionKey(imuState);
    imuCodDialogDismissedFor = key;
    try { sessionStorage.setItem(key, '1'); } catch (_) {}
  }
});

function showStartupWarnings() {
  $('startup-check').hidden = $('gain-check-warning').hidden && $('imu-check-warning').hidden
    && $('imu-cod-warning').hidden && $('overcurrent-check-warning').hidden;
}

async function checkRuntimeGains() {
  gainCheckBusy = true;
  try {
    const response = await fetch('/api/servo/gain-check', {cache:'no-store', signal:AbortSignal.timeout(2000)});
    if (!response.ok) return;
    const result = await response.json();
    if (result.state !== 'checked' || !Array.isArray(result.mismatches)) return;
    gainCheckDone = true;
    const ids = result.mismatches.map(({id,kp,kd}) => `ID ${id} (${kp} / ${kd})`).join(', ');
    if (ids) {
      setText('gain-check-text', () => t('Runtime KP/KD differs from 5 / 10 on', '运行 KP/KD 与 5 / 10 不一致的舵机') + ' · ' + ids);
      $('gain-check-warning').hidden = false;
      showStartupWarnings();
    }
  } catch (_) {
    // The next eligible status update retries the read.
  } finally {
    gainCheckBusy = false;
    gainCheckAfter = performance.now() + 3000;
  }
}

async function checkOvercurrent() {
  overcurrentCheckBusy = true;
  try {
    const response = await fetch('/api/servo/overcurrent-check', {cache:'no-store', signal:AbortSignal.timeout(2000)});
    if (!response.ok) return;
    const result = await response.json();
    if (result.state !== 'checked' || !Array.isArray(result.checked_ids) || !Array.isArray(result.low_thresholds)) return;
    for (const id of result.checked_ids) lowOvercurrent.delete(id);
    for (const {id,current_a} of result.low_thresholds) lowOvercurrent.set(id, current_a);
    overcurrentCheckedIds = result.checked_ids.join(',');
  } catch (_) {
    // The next eligible status update retries the read.
  } finally {
    overcurrentCheckBusy = false;
    overcurrentCheckAfter = performance.now() + 3000;
  }
}

function updateStartupChecks(status) {
  const missingImu = imuReady && imuState && !imuState.calibrated && !imuState.active;
  $('imu-check-warning').hidden = !missingImu;
  if (missingImu) {
    const invalid = imuState.state === 'error';
    setText('imu-check-text', () => invalid
      ? t('IMU online. No valid calibration is loaded.', 'IMU 在线，当前没有有效的标定。')
      : t('IMU online. Calibration has not been saved.', 'IMU 在线，尚未保存标定。'));
  }
  const imuReason = imuPromptReason(imuState);
  const needsImuUpgrade = Boolean(imuReason);
  $('imu-cod-warning').hidden = !needsImuUpgrade;
  const codDialog = $('imu-cod-dialog');
  if (needsImuUpgrade) {
    setText('imu-cod-text', () => {
      if (imuReason === 'board_changed') {
        return t('A new board or IMU was detected. Please complete the two-step IMU calibration to calibrate gyroscope sensitivity.',
          '检测到更换了主板或 IMU 传感器，请前往标定页重新完成两步 IMU 标定。');
      }
      if (imuReason === 'cod_missing') {
        return t('IMU has not completed the new two-step gyroscope calibration (COD + pitch scale), which may affect rolling and getup stability.',
          'IMU 尚未完成新版两步陀螺仪精度标定（含 COD 与俯仰灵敏度），可能影响翻滚、起身等动态稳定性，建议重新标定一次。');
      }
      return t('IMU has not completed Step 2 (pitch gyroscope sensitivity) of the new two-step calibration. Recalibrating is recommended for best rolling and getup stability.',
        'IMU 尚未完成新版两步标定（缺第 2 步俯仰灵敏度校准），如翻滚、起身等动作偶发不稳，建议重新标定一次。');
    });
    setText('imu-cod-dialog-desc', () => {
      if (imuReason === 'board_changed') {
        return t('A different IMU sensor was detected on this robot. Complete the two-step IMU calibration (hold upright still ~3 s, then lay flat forward ~1 s to finish automatically) to ensure accurate attitude and rolling stability.',
          '检测到当前主板/IMU 与原标定记录不一致。请前往标定页完成新版两步 IMU 标定（竖直静置约 3 秒，再向前趴平静置约 1 秒自动完成），确保陀螺仪灵敏度与零偏准确。');
      }
      if (imuReason === 'cod_missing') {
        return t('This update adds two-step IMU calibration (on-chip COD + pitch gyro scale), greatly improving rolling and getup stability. Hold upright still (~3 s), then lay flat forward (~1 s) to finish automatically and save permanently (normal operation still works beforehand).',
          '新版固件新增了芯片级自校准（COD）与俯仰灵敏度两步标定，可大幅提升翻滚、起身等动态动作稳定性。在标定页竖直静置约 3 秒、再向前趴平静置约 1 秒即可自动完成并永久生效（未重新标定前仍可正常使用）。');
      }
      return t('This update upgrades IMU calibration to a two-step flow with Step 2 pitch gyroscope scale calibration to further improve rolling and getup stability. Hold upright still (~3 s), then lay flat forward (~1 s) on the calibration page to finish automatically and save permanently (normal operation still works beforehand).',
        '新版升级了两步 IMU 标定，新增第 2 步俯仰陀螺仪灵敏度校准，可进一步提升翻滚、起身等动作稳定性。前往标定页按示范竖直静置约 3 秒、再向前趴平静置约 1 秒即可自动完成并永久保存（未重新标定前仍可正常使用）。');
    });
    if (codDialog && !codDialog.open && !isImuCodDismissed(imuState)
        && !document.querySelector('dialog[open]')) {
      codDialog.showModal();
    }
  } else if (codDialog?.open) {
    codDialog.close();
  }
  const servoIds = status.servo_ids || [];
  const low = servoIds.filter(id => lowOvercurrent.has(id)).map(id => `ID ${id} (${lowOvercurrent.get(id)} A)`);
  $('overcurrent-check-warning').hidden = !low.length;
  if (low.length) {
    setText('overcurrent-check-text', () => t(
      `Setting suggestion: ${low.join(', ')}. The overcurrent threshold is below the recommended 2 A.`,
      `设置建议：${low.join('、')} 的过流保护阈值低于建议值 2 A。`));
  }
  showStartupWarnings();
  if (document.hidden || gainCheckBusy || overcurrentCheckBusy || imuState?.active
      || status.feedback_age_ms == null || status.feedback_age_ms >= 150
      || status.enabled !== false || !['off','shadow'].includes(status.mode)) return;
  const now = performance.now();
  if (!gainCheckDone && now >= gainCheckAfter && servoIds.length === 15) {
    void checkRuntimeGains();
  } else if (servoIds.length && now >= overcurrentCheckAfter && servoIds.join(',') !== overcurrentCheckedIds) {
    void checkOvercurrent();
  }
}

function updateControlsForImuCalibration(){
  document.querySelector('[data-mode="shadow"]').disabled=imuCalibrationActive;
  if(imuCalibrationActive){
    document.querySelectorAll('[data-mode]').forEach(b=>b.disabled=true);
    for(const id of ['pick','roulade','headstand','sitstand','left_kick','right_kick','roller-mode'])$(id).disabled=true;
  }
}
function keyCommand(){updateMotion();sendCommand();}
$('voltage-help').onclick=()=>{
  if(keys.size||motion.some(Boolean))zero();
  $('voltage-dialog').showModal();
};
$('voice-latency-help').onclick=()=>{
  if(keys.size||motion.some(Boolean))zero();
  $('voice-latency-dialog').showModal();
  renderVoiceLatency();
  void pollVoiceStatus(true);
};
$('robot-profile-trigger')?.addEventListener('click',()=>{
  if(keys.size||motion.some(Boolean))zero();
});
$('walking-help')?.addEventListener('toggle',e=>{if(e.currentTarget.open&&(keys.size||motion.some(Boolean)))zero();});
window.addEventListener('keydown',e=>{
  if(e.defaultPrevented||e.target.closest?.('#walking-help, #hardware-check, #voltage-dialog, #voice-latency-dialog, #robot-profile-dialog'))return;
  if(e.code==='Space'&&[ $('voltage-help'), $('voice-latency-help'), $('servo-current-label'), $('servo-encoder-label'), $('dismiss-control-tip') ].includes(e.target))return;
  if(e.code==='Space'){if(e.target===$('language'))return;e.preventDefault();$('stop').click();return;}
  const k=e.key.toLowerCase();
  if(!e.repeat&&k.length===1&&'wasdqe'.includes(k)){keys.add(k);keyCommand();}
});
window.addEventListener('keyup',e=>{const k=e.key.toLowerCase();if(keys.delete(k))releaseMotion();});
window.addEventListener('blur',()=>zero());
document.addEventListener('visibilitychange',()=>{if(document.hidden)zero();});
window.addEventListener('pagehide',()=>{
  zero(false);
  navigator.sendBeacon('/api/command',new Blob([JSON.stringify({twist:[0,0,0]})],{type:'application/json'}));
});
setInterval(()=>{
  if(document.hidden||commandBusy)return;
  const active=stopPending||rollerReleasing||motion.some(Boolean)||targetMotion.some(Boolean);
  if(!active&&performance.now()-lastCommandAt<IDLE_HEARTBEAT_MS)return;
  sendCommand();
},50);
setInterval(async()=>{if(statusBusy||document.hidden)return;statusBusy=true;try{
const r=await fetch('/api/status');
if(!r.ok)throw new Error('Could not read robot status.');
const s=await r.json();
window.DuckProfile?.syncFromStatus(s);
$('rx').textContent=s.feedback_hz.toFixed(1)+' Hz';
$('rl').textContent=s.inference_hz.toFixed(1)+' Hz';
$('servos').textContent=(s.servo_ids?.length||0)+'/15';
showServoAlarms(s.servo_alarms, s.servo_encoder_alarms);
setText('imu',()=>s.imu_ok?t('online','在线'):t('offline','离线'));
const mode=s.left_kick?.active?'left_kick':s.right_kick?.active?'right_kick':s.headstand?.active?'headstand':s.sitstand?.active?s.sitstand.phase:s.mode;
setText('mode',()=>{
  const torque=s.enabled?t(' · enabled',' · 舵机已使能'):t(' · torque off',' · 舵机卸力');
  return t(...(modeLabels[mode]||[mode,mode]))+(mode==='off'&&!s.enabled?'':torque);
});
setText('message',()=>localizeMessage(s.last_error)||(s.control_ready?t('Robot ready','小鸭已就绪'):t('Waiting for robot…','等待小鸭就绪…')));
controlModeAvailable=!['calibrate','servo_debug'].includes(s.mode);
if(!headingBusy)showHeading(s.heading_hold);
$('voltage').textContent=s.voltage_v==null?'—':s.voltage_v.toFixed(1)+' V';
const imuActive=!!s.imu_calibration?.active;
if(imuActive!==imuCalibrationActive)zero(false);
imuCalibrationActive=imuActive;
imuState=s.imu_calibration||null;
imuReady=!!s.imu_ok&&s.feedback_age_ms!=null&&s.feedback_age_ms<150;
updateStartupChecks(s);
document.querySelectorAll('[data-mode="hold"],[data-mode="policy"]').forEach(b=>b.disabled=!s.control_ready);
if(s.roller&&!rollerBusy)showRoller(s.roller.enabled);
if(!rollerBusy)showActionSettings(s.deployment);
imuFilters.forEach(([id,key])=>{if(document.activeElement!==$(id)){$(id).value=s.deployment[key];$(id+'-value').textContent=(+$(id).value).toFixed(2);}});
const recovery=s.recovery, pick=s.pick, roulade=s.roulade, headstand=s.headstand, sitstand=s.sitstand, rightKick=s.right_kick;
showPreparation(s.action_preparation?.active);
const kick=s.left_kick?.active?s.left_kick:rightKick;
const sitActive=!!sitstand?.active, kickRunning=!!kick?.active, hsActive=!!headstand?.active;
sitstandReady=!!sitstand&&!!s.control_ready&&recovery?.phase==='walk'&&!pick?.active&&!roulade?.active&&!hsActive&&!kickRunning&&!actionPreparing;
showSitstand(sitstand);
showHeadstand(headstand);
showKick(kick);
document.querySelector('[data-mode="policy"]').disabled=!s.control_ready||sitActive||kickRunning||hsActive;
$('roller-mode').disabled=rollerBusy||sitActive||kickRunning||hsActive||actionPreparing;
const upright=(s.mode==='shadow'||s.mode==='policy')&&recovery&&recovery.active&&recovery.phase==='walk';
$('pick').disabled=actionPreparing||sitActive||kickRunning||hsActive||!upright||(pick&&pick.active)||(roulade&&roulade.active);
$('roulade').disabled=$('pick').disabled;
$('headstand').disabled=$('headstand').hidden||headstandBusy||actionPreparing||!(hsActive||(headstandLoaded&&!rollerEnabled&&!sitActive&&!kickRunning&&upright&&!(pick&&pick.active)&&!(roulade&&roulade.active)));
for(const side of ['left','right'])$(side+'_kick').disabled=kickBusy||!s[side+'_kick']||!s.control_ready||$('pick').disabled;
if(recovery){
  const phaseLabel=()=>{
    const preparingLabel=t(...(actionLabels[s.action_preparation?.action]||['action','动作']));
    return s.action_preparation?.active?t(`Preparing ${preparingLabel}`,`准备${preparingLabel}`)
      :kickRunning?t(...actionLabels[kick.side==='left'?'left_kick':'right_kick'])
      :hsActive?t(...actionLabels.headstand)
      :sitActive?(sitstand.phase==='sit'?t('Sitting','坐姿'):t('Standing up','正在站起'))
      :roulade?.active?t(...actionLabels.roulade)
      :pick?.active?t(...actionLabels.pick)
      :t(...(recoveryLabels[recovery.phase]||[recovery.phase,recovery.phase]));
  };
  setText('recovery-phase',()=>recovery.active?phaseLabel():t('idle','待机'));
  setText('active-model',()=>recovery.active?phaseLabel():'—');
  $('tilt-angle').textContent=recovery.angle_deg==null?'—':recovery.angle_deg.toFixed(1)+'°';
  const walking=recovery.phase==='walk'&&!actionPreparing&&!kickRunning&&!sitActive&&!hsActive&&!roulade?.active&&!pick?.active;
  setText('recovery-timer',()=>!recovery.active?t('Stopped','已停止'):walking?t('Ready','就绪'):phaseLabel());
}
updateControlsForImuCalibration();
for(const [id,values]of [['acc-values',s.acc_corrected||s.acc],['gyro-values',s.gyro_corrected||s.gyro],['gravity-values',s.gravity],['acc-raw-values',s.acc],['gyro-raw-values',s.gyro]])$(id).textContent=values?values.map(x=>x.toFixed(3)).join(' / '):'—';
setText('command-health',()=>s.control_ready?t('Controls ready.','控制已就绪。'):t('Waiting for feedback.','等待反馈。'));
if(s.angles)$('joints').innerHTML=s.motors.map((id,i)=>`<tr class="${s.servo_ids.includes(id)?'':'missing'}"><td>${id}</td><td>${s.angles[i].toFixed(1)}</td><td>${s.targets[i].toFixed(1)}</td></tr>`).join('');
}catch(e){showServoAlarms();showError(e);}finally{statusBusy=false;}},250);

// ---------- Voice latency & diagnostics (independent 2 s poll, zero impact on 50 Hz motion) ----------
let lastVoiceData = null;
let voiceStatusBusy = false;
let voicePingBusy = false;
const escHtml = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmtMs = ms => (ms == null || !Number.isFinite(ms)) ? '—' : (ms >= 1000 ? (ms / 1000).toFixed(2) + ' s' : Math.round(ms) + ' ms');
const fmtShortMs = ms => (ms == null || !Number.isFinite(ms)) ? '—' : (ms >= 1000 ? (ms / 1000).toFixed(2) + 's' : Math.round(ms) + 'ms');
const fmtLocalTime = (ts, fallback) => (typeof ts === 'number' && Number.isFinite(ts))
  ? new Date(ts * 1000).toLocaleTimeString([], {hour12: false}) : (fallback || '—');

const voiceStateLabels = {
  idle: ['Idle', '待命'],
  connecting: ['Connecting', '连接中'],
  listening: ['Listening', '聆听中'],
  speaking: ['Speaking', '播报中'],
  disabled: ['Disabled', '已关闭'],
  waiting_audio: ['Waiting audio', '等待音频设备'],
  awaiting_binding: ['Awaiting binding', '等待绑定'],
  awaiting_network: ['Awaiting Wi-Fi', '等待联网'],
  checking_binding: ['Checking binding', '检查绑定中'],
  media: ['Web audio active', '网页音频占用'],
  unconfigured: ['Unconfigured', '未配置'],
  hardware_error: ['Hardware error', '硬件异常'],
  ready: ['Ready', '已就绪'],
  starting: ['Starting', '启动中'],
  unavailable: ['Unavailable', '不可用'],
};

function wifiQualityText(q) {
  if (q === 'good') return t('good', '良好');
  if (q === 'fair') return t('fair', '一般');
  if (q === 'poor') return t('weak', '偏弱');
  return '—';
}

function bindingPageUrl() {
  try {
    const u = new URL('/', location.href);
    u.port = '';
    u.searchParams.set('binding', '1');
    return u.href;
  } catch {
    return '/mobile.html?binding=1';
  }
}

function diagnosisText(diag, v, lat, ap) {
  const code = diag?.code || 'idle';
  const last = lat?.last_turn;
  const rssi = lat?.wifi?.rssi_dbm;
  const hwOut = ap?.output_hw_delay_ms ?? ap?.output_latency_ms;
  const baseMs = lat?.device_baseline_ms;
  switch (code) {
    case 'voice_disabled':
      return t('Voice chat is disabled in settings.', '语音对话当前已关闭。');
    case 'awaiting_binding':
      return t('Device is not bound yet. Complete AI voice binding (or switch China/Global region) first.',
               '设备尚未绑定，请先完成 AI 语音交互绑定（可切换国内/国际版）。');
    case 'awaiting_network':
      return t('Waiting for Wi-Fi connection before connecting to the voice cloud.',
               '正在等待连接 Wi-Fi 网络，联网后会自动接入语音云端。');
    case 'media_busy':
      return t('Voice chat is paused while web audio is using the USB sound device.',
               '网页音频正在占用 USB 声卡，语音对话已暂停，结束后会自动恢复。');
    case 'starting':
      return t('Voice service is starting up and opening USB audio…',
               '语音服务正在启动并连接云端，请稍候…');
    case 'unconfigured':
      return t('Voice binding or credentials check failed. Check account binding and app logs.',
               '语音账号绑定或凭证校验未通过，请检查绑定状态与日志。');
    case 'audio_unavailable':
      return t('USB microphone or speaker not ready. Check the USB audio connection.', '未检测到可用的 USB 麦克风或扬声器，请检查 USB 音频连接。');
    case 'cloud_disconnected':
      return t('Not connected to the voice cloud. Check Wi-Fi and account binding.', '尚未连接到语音云端，请检查 Wi-Fi 和设备绑定状态。');
    case 'device_fallback':
      return t(`Local audio fell back to PortAudio (${fmtMs(ap?.output_latency_ms)} buffer). Restart the app to restore native low-latency audio.`,
               `本机音频异常回退到了 PortAudio 兼容模式（缓冲 ${fmtMs(ap?.output_latency_ms)}），建议重启应用恢复原生低延迟。`);
    case 'network_jitter':
      return t('Downlink network jitter detected during playback. Audio packets arrived late over Wi-Fi / internet.',
               '播报中途检测到网络抖动：音频包在 Wi-Fi 或公网路上延迟到达，建议靠近路由器或检查网络。');
    case 'server_stall':
      return t('Cloud TTS stalled mid-reply (server paused sending audio). Local hardware is healthy; copy diagnostics with Session ID to check cloud logs.',
               '播报中途出现云端断供（服务端暂停供音，非本机硬件问题）。可点下方「复制诊断信息」带会话 ID 排查云端。');
    case 'device_slow':
      return t(`Local playback took ${fmtMs(last?.device_ms)} (prebuffer wait ${fmtMs(last?.prebuf_wait_ms)} + speaker ${fmtMs(last?.hw_delay_ms)}).`,
               `本机出声偏慢（${fmtMs(last?.device_ms)}：预缓冲等待 ${fmtMs(last?.prebuf_wait_ms)} + 喇叭缓冲 ${fmtMs(last?.hw_delay_ms)}）。`);
    case 'slow_mcp': {
      const cm = last?.cloud_metrics || {};
      const toolMs = Math.max(last?.mcp_ms || 0, cm.tool_ms || 0);
      const tools = [...new Set([...(last?.mcp_tools || []), ...(cm.tools || [])])].join(', ');
      return t(`This turn used a tool${tools ? ' (' + tools + ')' : ''} (${fmtMs(toolMs)}), so a longer response time is expected.`,
               `本轮调用了工具${tools ? '（' + tools + '）' : ''}（耗时 ${fmtMs(toolMs)}），响应变长属正常现象。`);
    }
    case 'slow_cloud': {
      const cm = last?.cloud_metrics;
      if (cm && cm.server_total_ms != null) {
        const ranked = [
          [t('LLM', 'LLM思考'), cm.llm_ms || 0],
          [t('TTS', 'TTS合成'), cm.tts_ms || 0],
          [t('VAD+ASR', '停顿+识别'), (cm.vad_ms || 0) + (cm.asr_ms || 0)],
          [t('Pre-chat', '前置/记忆'), cm.pre_chat_ms || 0],
        ].sort((a, b) => b[1] - a[1]);
        const top = ranked[0];
        return t(`Slowness is on the cloud side (mainly ${top[0]} ${fmtMs(top[1])}; cloud total ${fmtMs(cm.server_total_ms)}, local ${fmtMs(last?.device_ms)}).`,
                 `偏慢主要在云端（大头在 ${top[0]} ${fmtMs(top[1])}；云端全链路 ${fmtMs(cm.server_total_ms)}，本机出声 ${fmtMs(last?.device_ms)} 正常）。`);
      }
      return t(`Slowness is on the cloud side: cloud took ${fmtMs(last?.cloud_ms)}, while local audio was only ${fmtMs(last?.device_ms)}. Copy diagnostics with Session ID to check cloud logs.`,
               `偏慢主要在云端：云端思考与合成耗时 ${fmtMs(last?.cloud_ms)}，本机音频仅 ${fmtMs(last?.device_ms)}（正常）。可复制下方诊断信息带会话 ID 查云端日志。`);
    }
    case 'slow_network': {
      const cm = last?.cloud_metrics;
      const cloudPart = cm?.server_total_ms != null ? fmtMs(cm.server_total_ms) : fmtMs(last?.cloud_ms);
      return t(`High network latency (~${fmtMs(last?.net_est_ms)}; cloud ${cloudPart}, local ${fmtMs(last?.device_ms)}). If connecting cross-region or on weak Wi-Fi, click "Ping cloud" below to re-measure.`,
               `网络延迟偏高（约 ${fmtMs(last?.net_est_ms)}；云端 ${cloudPart}，本机出声 ${fmtMs(last?.device_ms)} 正常）。跨区连接或 Wi-Fi 波动时偏高，可点下方「测速」复测实时延迟。`);
    }
    case 'wifi_weak':
      return t(`Weak Wi-Fi signal (${rssi} dBm), which can cause slow recognition or choppy speech. Move closer to the router.`,
               `Wi-Fi 信号偏弱（${rssi} dBm），容易导致响应变慢或播报卡顿，建议靠近路由器。`);
    case 'device_underrun':
      return t(`Local playback underflows/starvations detected (${ap?.output_underflows ?? 0} / ${ap?.pcm_starvations ?? 0}).`,
               `本机播放出现欠载/断流（硬件欠载 ${ap?.output_underflows ?? 0} 次 · 缓冲断流 ${ap?.pcm_starvations ?? 0} 次）。`);
    case 'idle': {
      const rtt = lat?.ping?.ok ? lat.ping.rtt_ms : lat?.hello_rtt_ms;
      if (rtt != null) {
        return t(`Voice is ready (local → server RTT ${fmtMs(rtt)}). Say the wake word and chat to record the full per-turn breakdown.`,
                 `语音已就绪，本地到语音服务器延迟 ${fmtMs(rtt)}；唤醒聊一句后这里会自动记录完整全链路拆解。`);
      }
      return t('Voice is ready and measuring RTT to the voice server. Say the wake word and chat to record the full per-turn breakdown.',
               '语音已就绪，正在测量本地到语音服务器延迟；唤醒聊一句后这里会自动记录完整全链路拆解。');
    }
    default: {
      const cm = last?.cloud_metrics;
      if (cm && last?.e2e_total_ms != null) {
        const asrTotal = (cm.vad_ms || 0) + (cm.asr_ms || 0);
        return t(`Healthy: full E2E ${fmtMs(last.e2e_total_ms)} (ASR ${fmtShortMs(asrTotal)} · LLM ${fmtShortMs(cm.llm_ms)} · TTS ${fmtShortMs(cm.tts_ms)} · Local ${fmtShortMs(last.device_ms)}).`,
                 `响应正常：全链路 ${fmtMs(last.e2e_total_ms)}（识别 ${fmtShortMs(asrTotal)} · LLM ${fmtShortMs(cm.llm_ms)} · TTS ${fmtShortMs(cm.tts_ms)} · 本机 ${fmtShortMs(last.device_ms)}）。`);
      }
      return t(`Healthy: latest turn took ${fmtMs(last?.total_ms)} (cloud ${fmtMs(last?.cloud_ms)} + local ${fmtMs(last?.device_ms)}).`,
               `响应正常：最近一轮总计 ${fmtMs(last?.total_ms)}（云端思考与合成 ${fmtMs(last?.cloud_ms)}，本机出声 ${fmtMs(last?.device_ms)}）。`);
    }
  }
}

function turnTagText(turn) {
  const tags = [];
  const toolMs = Math.max(turn.mcp_ms || 0, turn.cloud_metrics?.tool_ms || 0);
  if (turn.network_jitters > 0) tags.push(t('Net jitter', '网络抖动'));
  if (turn.server_stalls > 0) tags.push(t('Cloud stall', '云端断供'));
  if (toolMs >= 50) tags.push(`${t('Tool', '工具')} ${fmtShortMs(toolMs)}`);
  if (turn.interrupted) tags.push(t('Interrupted', '已打断'));
  if (!tags.length) tags.push(t('OK', '正常'));
  return tags.join(' · ');
}

function formatVadCell(cm) {
  if (!cm) return '—';
  if (cm.vad_ms != null) return fmtShortMs(cm.vad_ms);
  if (cm.asr_mode === 'cloud_vad' || cm.asr_mode === 'cloud_endpoint') return t('Auto', '云端自判');
  return '—';
}

function renderVoiceLatency() {
  const valEl = $('voice-latency');
  const subEl = $('voice-latency-sub');
  if (!valEl || !subEl) return;
  const v = lastVoiceData;
  if (!v) {
    valEl.textContent = '—';
    valEl.removeAttribute('data-severity');
    subEl.textContent = t('Reading…', '正在读取…');
    return;
  }
  const lat = v.latency || {};
  const ap = v.audio_playback || {};
  const diag = lat.diagnosis || {code: 'idle', severity: 'idle'};
  const last = lat.last_turn;
  const hwOut = ap.output_hw_delay_ms ?? ap.output_latency_ms;
  const wifi = lat.wifi;

  // 1. Compact top metric tile (full E2E when server metrics exist, post-STT otherwise).
  let mainTxt = '—';
  let subTxt = '';
  let subParts = null;
  let subHref = '';
  let sev = diag.severity || 'ok';
  if (diag.code === 'voice_disabled') {
    mainTxt = t('Off', '已关闭');
    subTxt = t('Voice disabled', '语音未启用');
    sev = 'muted';
  } else if (diag.code === 'awaiting_binding' || v.state === 'awaiting_binding') {
    mainTxt = t('Unbound', '待绑定');
    subTxt = t('Bind now ↗', '去绑定 ↗');
    subHref = bindingPageUrl();
    sev = 'warn';
  } else if (diag.code === 'awaiting_network' || v.state === 'awaiting_network') {
    mainTxt = t('No Wi-Fi', '未联网');
    subTxt = t('Waiting for Wi-Fi', '等待连接 Wi-Fi');
    sev = 'warn';
  } else if (diag.code === 'media_busy' || v.state === 'media') {
    mainTxt = t('Paused', '暂停中');
    subTxt = t('Web audio active', '网页音频占用中');
    sev = 'muted';
  } else if (diag.code === 'starting' || v.state === 'starting' || v.state === 'connecting' || v.state === 'checking_binding') {
    mainTxt = t('Starting', '连接中');
    subTxt = t('Starting voice…', '语音服务启动中…');
    sev = 'muted';
  } else if (diag.code === 'unconfigured' || v.state === 'unconfigured' || v.state === 'hardware_error') {
    mainTxt = t('Not ready', '未就绪');
    subTxt = t('Check binding', '检查绑定或配置');
    sev = 'bad';
  } else if (diag.code === 'audio_unavailable' || v.state === 'waiting_audio' || v.state === 'unavailable') {
    mainTxt = t('N/A', '不可用');
    subTxt = t('No USB audio', '无 USB 音频');
    sev = 'bad';
  } else if (!v.cloud_connected) {
    mainTxt = t('Offline', '未连云端');
    subTxt = wifi ? `Wi-Fi ${wifi.rssi_dbm}dBm` : t('Check network', '请检查网络');
    sev = 'bad';
  } else if (last && last.cloud_metrics && last.e2e_total_ms != null) {
    const cm = last.cloud_metrics;
    mainTxt = fmtMs(last.e2e_total_ms);
    if (last.e2e_total_ms >= 4000 && diag.code !== 'slow_mcp' && sev === 'warn') sev = 'bad';
    subParts = [
      `${t('Cloud', '云端')} ${fmtShortMs(cm.server_total_ms)}`,
      ...(last.net_est_ms != null ? [`${t('Net', '网络')} ${fmtShortMs(last.net_est_ms)}`] : []),
      `${t('Local', '本机')} ${fmtShortMs(last.device_ms)}`,
    ];
  } else if (last && last.total_ms != null) {
    mainTxt = fmtMs(last.total_ms);
    if (last.total_ms >= 3000 && diag.code !== 'slow_mcp' && sev === 'warn') sev = 'bad';
    subParts = [
      `${t('Cloud', '云端')} ${fmtShortMs(last.cloud_ms)}`,
      `${t('Local', '本机')} ${fmtShortMs(last.device_ms)}`,
    ];
  } else {
    mainTxt = t('Ready', '就绪');
    if (lat.ping?.ok) {
      subParts = [t(`Server ${fmtShortMs(lat.ping.rtt_ms)}`, `到服务器 ${fmtShortMs(lat.ping.rtt_ms)}`)];
    } else if (lat.hello_rtt_ms != null) {
      subParts = [t(`Server ${fmtShortMs(lat.hello_rtt_ms)}`, `到服务器 ${fmtShortMs(lat.hello_rtt_ms)}`)];
    } else if (lat.ping && lat.ping.ok === false) {
      subParts = [t('Server ping failed', '测速失败')];
    } else {
      subParts = [t('Measuring server…', '测速中…')];
    }
  }
  valEl.textContent = mainTxt;
  valEl.setAttribute('data-severity', sev);
  if (subHref) {
    if (subEl.dataset.renderKey !== `link|${subHref}|${subTxt}`) {
      subEl.innerHTML = `<a class="voice-bind-link" href="${escHtml(subHref)}" target="_blank" rel="noopener noreferrer">${escHtml(subTxt)}</a>`;
      subEl.dataset.renderKey = `link|${subHref}|${subTxt}`;
    }
  } else if (subParts) {
    const key = `parts|${subParts.join('|')}`;
    if (subEl.dataset.renderKey !== key) {
      subEl.innerHTML = subParts.map(p => `<span class="vlat-part">${escHtml(p)}</span>`).join('<span class="vlat-sep" aria-hidden="true">·</span>');
      subEl.dataset.renderKey = key;
    }
  } else {
    const key = `text|${subTxt}`;
    if (subEl.dataset.renderKey !== key) {
      subEl.textContent = subTxt;
      subEl.dataset.renderKey = key;
    }
  }

  // 2. Detail dialog (render if open or updated).
  const dlg = $('voice-latency-dialog');
  if (!dlg || !dlg.open) return;

  const stPair = voiceStateLabels[v.state] || [v.state || '—', v.state || '—'];
  $('vdiag-state').textContent = t(stPair[0], stPair[1]);

  const banner = $('vdiag-banner');
  const diagMsg = diagnosisText(diag, v, lat, ap);
  if (diag.code === 'awaiting_binding' || v.state === 'awaiting_binding') {
    const href = bindingPageUrl();
    const linkTxt = t('Bind now ↗', '去绑定 ↗');
    if (banner.dataset.linkHref !== href || banner.dataset.diagMsg !== diagMsg || banner.dataset.linkText !== linkTxt) {
      banner.innerHTML = `${escHtml(diagMsg)} <a class="vdiag-bind-link" href="${escHtml(href)}" target="_blank" rel="noopener noreferrer">${escHtml(linkTxt)}</a>`;
      banner.dataset.linkHref = href;
      banner.dataset.diagMsg = diagMsg;
      banner.dataset.linkText = linkTxt;
    }
  } else {
    if (banner.dataset.linkHref) {
      delete banner.dataset.linkHref;
      delete banner.dataset.diagMsg;
      delete banner.dataset.linkText;
    }
    banner.textContent = diagMsg;
  }
  banner.setAttribute('data-severity', diag.severity || 'idle');

  const barWrap = $('vdiag-bar-wrap');
  const barEl = $('vdiag-bar');
  const stagesEl = $('vdiag-stages');
  const provEl = $('vdiag-providers');
  const legendEl = $('vdiag-legend');
  const subTotalEl = $('vdiag-bar-sub');
  const lblEl = $('vdiag-bar-label');

  if (last && (last.e2e_total_ms > 0 || last.total_ms > 0)) {
    barWrap.hidden = false;
    const cm = last.cloud_metrics;
    if (cm && cm.server_total_ms != null && last.e2e_total_ms != null) {
      lblEl.textContent = t('Latest turn full breakdown (speech end → speaker)', '最近一轮全链路拆解（说完话 → 喇叭发声）');
      $('vdiag-bar-total').textContent = fmtMs(last.e2e_total_ms);
      subTotalEl.textContent = t(`Post-STT ${fmtMs(last.total_ms)}`, `识别后 ${fmtMs(last.total_ms)}`);
      const p = cm.providers;
      if (p && (p.asr || p.llm || p.tts)) {
        const pBits = [];
        if (p.asr) pBits.push(`ASR:${p.asr}`);
        if (p.llm) pBits.push(`LLM:${p.llm}`);
        if (p.tts) pBits.push(`TTS:${p.tts}`);
        provEl.textContent = pBits.join(' · ');
        provEl.hidden = false;
      } else {
        provEl.hidden = true;
      }

      const netMs = last.net_est_ms;
      const toolMs = cm.tool_ms ?? last.mcp_ms ?? 0;
      const toolNames = [...new Set([...(cm.tools || []), ...(last.mcp_tools || [])])].join(', ');
      const vadSub = cm.vad_ms != null ? t('Silence end', '静音判停')
        : (cm.asr_mode === 'cloud_vad' || cm.asr_mode === 'cloud_endpoint') ? t('Cloud endpoint', '云端自判停') : t('Manual/skip', '手动/跳过');
      const asrSub = cm.voiceprint_ms != null ? `${t('Voiceprint', '声纹')} ${fmtShortMs(cm.voiceprint_ms)}`
        : (cm.vad_ms == null && (cm.asr_mode === 'cloud_vad' || cm.asr_mode === 'cloud_endpoint'))
          ? t('Incl. pause', '含云端停顿判停') : t('Speech to text', '语音转文字');
      const llmSub = cm.llm_ttft_ms != null && Math.abs(cm.llm_ttft_ms - (cm.llm_ms || 0)) >= 20
        ? `TTFT ${fmtShortMs(cm.llm_ttft_ms)}` : t('First spoken token', '首字思考');
      const stages = [
        {cls: 'net', lbl: t('Mic + Net (est.)', '采音+网络(估)'), val: netMs, disp: fmtShortMs(netMs), sub: t('Mic + RTT', '采音+实测RTT')},
        {cls: 'vad', lbl: t('VAD pause', 'VAD 判停'), val: cm.vad_ms, disp: formatVadCell(cm), sub: vadSub},
        {cls: 'asr', lbl: t('ASR', 'ASR 识别'), val: cm.asr_ms, disp: fmtShortMs(cm.asr_ms), sub: asrSub},
        {cls: 'pre', lbl: t('Pre-chat', '前置/意图'), val: cm.pre_chat_ms, disp: fmtShortMs(cm.pre_chat_ms), sub: t('Config/Mem/RAG', '配置/记忆/RAG')},
        {cls: 'llm', lbl: t('LLM', 'LLM 首字'), val: cm.llm_ms, disp: fmtShortMs(cm.llm_ms), sub: llmSub},
        {cls: 'tool', lbl: t('Tool / MCP', '工具 / MCP'), val: toolMs, disp: fmtShortMs(toolMs), sub: toolNames || t('No tool call', '未调用工具')},
        {cls: 'tts', lbl: t('TTS first frame', 'TTS 首包'), val: cm.tts_ms, disp: fmtShortMs(cm.tts_ms), sub: t('First Opus ready', '首帧合成+编码')},
        {cls: 'pad', lbl: t('Server pad', '服务端垫后'), val: cm.tts_pad_ms, disp: fmtShortMs(cm.tts_pad_ms), sub: 'tts_first_audio_delay'},
        {cls: 'dev', lbl: t('Local audio', '本机出声'), val: last.device_ms, disp: fmtShortMs(last.device_ms), sub: `${t('Prebuf', '缓冲')} ${fmtShortMs(last.prebuf_wait_ms)} + ${t('Spk', '喇叭')} ${fmtShortMs(last.hw_delay_ms)}`},
      ];
      const barSum = Math.max(1, stages.reduce((acc, s) => acc + (s.val > 0 ? s.val : 0), 0));
      barEl.innerHTML = stages.filter(s => s.val > 0).map(s =>
        `<span class="vdiag-seg vdiag-seg-${s.cls}" style="flex:${(s.val / barSum).toFixed(4)}" title="${escHtml(s.lbl)}: ${escHtml(s.disp)}"></span>`
      ).join('');
      stagesEl.hidden = false;
      stagesEl.innerHTML = stages.map(s => {
        const dim = !(s.val > 0);
        return `<div class="vdiag-stage"><div class="vdiag-stage-lbl"><i class="vdiag-dot vdiag-dot-${s.cls}"></i>${escHtml(s.lbl)}</div><div class="vdiag-stage-val${dim ? ' vdiag-dim' : ''}">${escHtml(s.disp)}</div><div class="vdiag-stage-sub" title="${escHtml(s.sub)}">${escHtml(s.sub)}</div></div>`;
      }).join('');
      legendEl.innerHTML = '';
    } else {
      lblEl.textContent = t('Latest turn breakdown (post-STT → speaker)', '最近一轮响应拆解（识别后 → 喇叭发声）');
      $('vdiag-bar-total').textContent = fmtMs(last.total_ms);
      subTotalEl.textContent = '';
      provEl.hidden = true;
      stagesEl.hidden = true;
      const mcpMs = Math.min(last.mcp_ms || 0, last.cloud_ms || 0);
      const pureCloudMs = Math.max(0, (last.cloud_ms || 0) - mcpMs);
      const devMs = Math.max(0, last.device_ms || 0);
      const sum = Math.max(1, pureCloudMs + mcpMs + devMs);
      const segs = [
        `<span class="vdiag-seg vdiag-seg-cloud" style="flex:${(pureCloudMs / sum).toFixed(4)}"></span>`,
      ];
      if (mcpMs >= 10) segs.push(`<span class="vdiag-seg vdiag-seg-mcp" style="flex:${(mcpMs / sum).toFixed(4)}"></span>`);
      segs.push(`<span class="vdiag-seg vdiag-seg-dev" style="flex:${(devMs / sum).toFixed(4)}"></span>`);
      barEl.innerHTML = segs.join('');
      const parts = [
        `<span><i class="vdiag-dot vdiag-dot-cloud"></i>${t('Cloud (LLM+TTS)', '云端(LLM+TTS)')}: <b>${fmtMs(pureCloudMs)}</b></span>`,
      ];
      if (mcpMs >= 10) {
        parts.push(`<span><i class="vdiag-dot vdiag-dot-mcp"></i>${t('Device tool (MCP)', '设备工具(MCP)')}: <b>${fmtMs(mcpMs)}</b></span>`);
      }
      parts.push(`<span><i class="vdiag-dot vdiag-dot-dev"></i>${t('Local audio', '本机出声')}: <b>${fmtMs(devMs)}</b> (${t('prebuf', '预缓冲')} ${fmtShortMs(last.prebuf_wait_ms)} + ${t('speaker', '喇叭')} ${fmtShortMs(last.hw_delay_ms)})</span>`);
      legendEl.innerHTML = parts.join('');
    }
  } else {
    barWrap.hidden = true;
  }

  const backendLabel = ap.audio_backend === 'native_alsa'
    ? `<b>${t('Native ALSA (low-latency)', '原生低延迟 (ALSA)')}</b>`
    : ap.audio_backend === 'portaudio'
      ? `<b class="vdiag-warn-txt">${t('PortAudio fallback', 'PortAudio 兼容回退')}</b>`
      : '—';
  const aecStr = ap.aec_delay_ms != null ? `${ap.aec_delay_ms} ms` : '—';
  $('vdiag-audio-kv').innerHTML = [
    `${t('Engine', '引擎')}: ${backendLabel}`,
    `${t('Speaker / Mic', '喇叭 / 麦')}: <b>${fmtShortMs(hwOut)} / ${fmtShortMs(ap.input_latency_ms)}</b>`,
    `${t('Prebuffer / AEC loop', '预缓冲 / 回声环路')}: <b>${fmtShortMs(ap.prebuffer_ms)} / ${escHtml(aecStr)}</b>`,
  ].join('<br>');

  const regionName = lat.region === 'cn' ? t('China (cn)', '中国区')
    : lat.region === 'global' ? t('Global', '国际区') : (lat.region || '—');
  const cloudBadge = v.cloud_connected
    ? `<b>${t('Online', '已连接')}</b> (${escHtml(regionName)})`
    : `<b class="vdiag-bad-txt">${t('Disconnected', '未连接')}</b>${lat.region ? ` (${escHtml(regionName)})` : ''}`;
  const wifiStr = wifi
    ? `Wi-Fi: <b class="${wifi.quality === 'poor' ? 'vdiag-warn-txt' : ''}">${wifi.rssi_dbm} dBm</b> (${wifiQualityText(wifi.quality)})`
    : (v.onboarding?.ipv4 ? `${t('Device IP', '设备 IP')}: <b>${escHtml(v.onboarding.ipv4)}</b>`
      : `Wi-Fi: <b>${v.onboarding?.wifi_connected ? t('Connected', '已连接') : '—'}</b>`);
  const rttParts = [];
  if (lat.hello_rtt_ms != null) rttParts.push(`${t('Wake RTT', '建连')} <b>${fmtShortMs(lat.hello_rtt_ms)}</b>`);
  else if (lat.mqtt_connect_ms != null) rttParts.push(`MQTT <b>${fmtShortMs(lat.mqtt_connect_ms)}</b>`);
  if (lat.ping?.ok) rttParts.push(`${t('Ping', '测速')} <b>${fmtShortMs(lat.ping.rtt_ms)}</b>`);
  $('vdiag-net-kv').innerHTML = [
    `${t('Cloud', '云端')}: ${cloudBadge}`,
    wifiStr,
    `${t('Network RTT', '网络延迟')}: ${rttParts.length ? rttParts.join(' · ') : '—'}`,
  ].join('<br>');

  const stalls = lat.server_stalls || 0;
  const jitters = lat.network_jitters || 0;
  const uf = ap.output_underflows ?? 0;
  const of = ap.input_overflows ?? 0;
  $('vdiag-stab-kv').innerHTML = [
    `${t('Cloud stalls', '云端断供')}: <b class="${stalls ? 'vdiag-warn-txt' : ''}">${stalls}</b>`,
    `${t('Network jitter', '网络抖动')}: <b class="${jitters ? 'vdiag-warn-txt' : ''}">${jitters}</b>`,
    `${t('Local under/overrun', '本机欠载/溢出')}: <b class="${(uf || of) ? 'vdiag-warn-txt' : ''}">${uf} / ${of}</b> (${t('max gap', '最大间隔')} ${fmtShortMs(ap.max_callback_gap_ms)})`,
  ].join('<br>');

  $('vdiag-sid').textContent = lat.session_id ? `Session: ${lat.session_id}` : '';

  const turns = lat.recent_turns || [];
  const hasFull = turns.some(x => x.cloud_metrics && x.cloud_metrics.server_total_ms != null);
  const thead = $('vdiag-turns-head');
  const tbody = $('vdiag-turns');
  if (hasFull) {
    thead.innerHTML = `<tr><th>${t('Time', '时间')}</th><th>${t('Full E2E', '全链路')}</th><th>${t('Net', '网络')}</th><th>VAD</th><th>ASR</th><th>${t('Pre', '前置')}</th><th>LLM</th><th>${t('Tool', '工具')}</th><th>TTS</th><th>${t('Pad', '垫后')}</th><th>${t('Local', '本机')}</th><th>${t('Tag', '状态')}</th></tr>`;
    tbody.innerHTML = turns.map(item => {
      const m = item.cloud_metrics;
      if (m && m.server_total_ms != null) {
        const toolMs = m.tool_ms ?? item.mcp_ms ?? 0;
        return `<tr><td>${escHtml(fmtLocalTime(item.at_ts, item.at))}</td><td><b>${escHtml(fmtMs(item.e2e_total_ms))}</b></td><td>${escHtml(fmtShortMs(item.net_est_ms))}</td><td>${escHtml(formatVadCell(m))}</td><td>${escHtml(fmtShortMs(m.asr_ms))}</td><td>${escHtml(fmtShortMs(m.pre_chat_ms))}</td><td>${escHtml(fmtShortMs(m.llm_ms))}</td><td>${escHtml(fmtShortMs(toolMs))}</td><td>${escHtml(fmtShortMs(m.tts_ms))}</td><td>${escHtml(fmtShortMs(m.tts_pad_ms))}</td><td>${escHtml(fmtShortMs(item.device_ms))}</td><td>${escHtml(turnTagText(item))}</td></tr>`;
      }
      return `<tr><td>${escHtml(fmtLocalTime(item.at_ts, item.at))}</td><td><b>${escHtml(fmtMs(item.total_ms))}</b></td><td>—</td><td>—</td><td>—</td><td>—</td><td colspan="4">${t('Cloud', '云端')} ${escHtml(fmtMs(item.cloud_ms))}</td><td>${escHtml(fmtShortMs(item.device_ms))}</td><td>${escHtml(turnTagText(item))}</td></tr>`;
    }).join('');
  } else {
    thead.innerHTML = `<tr><th>${t('Time', '时间')}</th><th>${t('Total', '总响应')}</th><th>${t('Cloud (LLM+TTS)', '云端(LLM+TTS)')}</th><th>${t('Local', '本机出声')}</th><th>${t('Tag', '状态')}</th></tr>`;
    if (!turns.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="vdiag-empty">${t('No dialogue turns yet. Say the wake word and ask a question to record latency.', '暂无对话记录，唤醒说一句话后会自动记录各段延迟。')}</td></tr>`;
    } else {
      tbody.innerHTML = turns.map(item =>
        `<tr><td>${escHtml(fmtLocalTime(item.at_ts, item.at))}</td><td><b>${escHtml(fmtMs(item.total_ms))}</b></td><td>${escHtml(fmtMs(item.cloud_ms))}</td><td>${escHtml(fmtMs(item.device_ms))}</td><td>${escHtml(turnTagText(item))}</td></tr>`
      ).join('');
    }
  }
}

async function pollVoiceStatus(force = false) {
  if (voiceStatusBusy || (!force && document.hidden)) return;
  voiceStatusBusy = true;
  try {
    const r = await fetch('/api/voice/status', {cache: 'no-store'});
    if (!r.ok) return;
    lastVoiceData = await r.json();
    renderVoiceLatency();
  } catch (_) {
    // Keep last known voice diagnostics without disturbing motion controls.
  } finally {
    voiceStatusBusy = false;
  }
}

$('voice-ping-btn')?.addEventListener('click', async () => {
  if (voicePingBusy) return;
  voicePingBusy = true;
  const btn = $('voice-ping-btn');
  const msg = $('voice-ping-msg');
  btn.disabled = true;
  msg.textContent = t('Testing…', '正在测速…');
  try {
    const r = await fetch('/api/voice/ping', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
    const res = await r.json();
    if (res.ok) {
      msg.textContent = t(`${fmtMs(res.rtt_ms)} (${res.host})`, `${fmtMs(res.rtt_ms)}（${res.host}）`);
    } else {
      msg.textContent = t(`Failed: ${res.error || 'timeout'}`, `测速失败：${res.error || '超时'}`);
    }
    await pollVoiceStatus(true);
  } catch (_) {
    msg.textContent = t('Request failed', '请求失败');
  } finally {
    btn.disabled = false;
    voicePingBusy = false;
  }
});

$('voice-copy-btn')?.addEventListener('click', async () => {
  const v = lastVoiceData || {};
  const payload = {
    copied_at: new Date().toISOString(),
    device_id: v.device_id || '',
    state: v.state || '',
    cloud_connected: !!v.cloud_connected,
    volume: v.volume,
    audio_playback: v.audio_playback || {},
    latency: v.latency || {},
  };
  const text = JSON.stringify(payload, null, 2);
  let ok = false;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      ok = true;
    }
  } catch (_) {}
  if (!ok) {
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      $('voice-latency-dialog').appendChild(ta);
      ta.select();
      ok = document.execCommand('copy');
      ta.remove();
    } catch (_) {}
  }
  const msg = $('voice-ping-msg');
  msg.textContent = ok ? t('Diagnostics copied.', '已复制诊断信息，可直接粘贴发给技术支持。')
    : t('Copy failed; please take a screenshot.', '复制失败，请直接截图本窗口。');
});

$('vdiag-guide-btn')?.addEventListener('click', () => {
  const guide = $('vdiag-guide');
  const btn = $('vdiag-guide-btn');
  if (!guide || !btn) return;
  const open = guide.hidden;
  guide.hidden = !open;
  btn.setAttribute('aria-expanded', String(open));
});
$('language')?.addEventListener('click', () => { renderVoiceLatency(); });
document.addEventListener('visibilitychange', () => { if (!document.hidden) void pollVoiceStatus(true); });
void pollVoiceStatus(true);
setInterval(() => { void pollVoiceStatus(false); }, 2000);
