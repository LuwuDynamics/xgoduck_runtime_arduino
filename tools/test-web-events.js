// Execute the actual browser script with a minimal DOM and transport.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const nodes = new Map(), win = {}, doc = {}, requests = [], beacons = [];
const element = id => {
  if (!nodes.has(id)) nodes.set(id, {value: '0', textContent: '', firstElementChild: {style: {}},
    insertAdjacentHTML() {}, addEventListener() {},
    setAttribute(name, value) { this[name] = value; }, hasPointerCapture: () => false});
  return nodes.get(id);
};
let browserTime=0;
const intervals=[];
const timeouts=new Map();
let timerId=0;
const context = {document: {hidden: false, documentElement: {}, getElementById: element, querySelectorAll: () => [],
  addEventListener: (name, fn) => doc[name] = fn},
  window: {addEventListener: (name, fn) => win[name] = fn},
  fetch: async (path, options) => {const body=JSON.parse(options.body);requests.push({path, body}); return {ok:true, json:async()=>({roller_gliding:!!body.roller_release})};},
  navigator: {sendBeacon: (path, body) => beacons.push({path, body})}, Blob, URL,
  location: {href: 'http://192.0.2.10:9527/'},
  setTimeout(fn, ms) {timeouts.set(++timerId,{fn,ms});return timerId;},
  clearTimeout(id) {timeouts.delete(id);},
  setInterval(fn, ms) {intervals.push({fn, ms});}, performance:{now:()=>browserTime}, console};
for(const file of ['panel-language.js','app.js'])
  vm.runInNewContext(fs.readFileSync(require('node:path').join(__dirname,'../assets',file),'utf8'), context);
(async () => {
  assert.equal(element('cockpit-link').href, 'http://192.0.2.10/');
  const language=element('language');
  assert.equal(language.textContent,'中文');
  language.onclick();
  assert.equal(context.document.documentElement.lang,'zh-CN');
  context.showServoAlarms({'12': {code: 9, active: true}, '21': {code: 0x24, active: true},
    '30': {code: 2, active: false}, '31': {code: 0x80, active: true}});
  assert.equal(element('servo-alarms').hidden,false);
  assert.match(element('servo-alarms').textContent,/12 · 电压异常、过流 · 0x09 \(当前\)/);
  assert.match(element('servo-alarms').textContent,/21 · 过热、未知报警位 0x20 · 0x24 \(当前\)/);
  assert.doesNotMatch(element('servo-alarms').textContent,/ID 30/);
  assert.match(element('servo-encoder-ids').textContent,/ID 30 · 最近 5 秒上报过/);
  assert.equal(element('encoder-warning').hidden,true);
  assert.match(element('servo-alarms').textContent,/31 · 未知报警 · 0x80 \(当前\)/);
  win.keydown({code:'Space',target:language,preventDefault(){assert.fail('language button should receive Space');}});
  assert.deepEqual(requests,[]);
  language.onclick();
  assert.match(element('servo-alarms').textContent,/12 · Voltage out of range \+ Overcurrent · 0x09 \(current\)/);
  assert.match(element('servo-encoder-ids').textContent,/ID 30 · Reported in the last 5 s/);
  element('servo-encoder').open = true;
  win.keydown({code:'Space', target:element('servo-encoder-label'), preventDefault(){assert.fail('disclosure must receive Space');}});
  context.showServoAlarms({10:{code:10,active:true},12:{code:6,active:true}}, {
    10:{level:'persistent',active:true},12:{level:'brief',active:true},21:{level:'repeated',active:false}});
  assert.equal(element('encoder-warning').hidden,false);
  assert.match(element('encoder-warning').textContent,/ID 10 · Persistent encoder fault.*ID 21 · Repeated encoder faults/);
  assert.doesNotMatch(element('encoder-warning').textContent,/ID 12/);
  assert.match(element('servo-alarms').textContent,/ID 12 · Overheating/);
  assert.match(element('servo-current-ids').textContent,/ID 10 · Overcurrent/);
  assert.equal(element('servo-encoder').open,true);
  context.showServoAlarms({'12': {code: 0, active: false}});
  assert.equal(element('servo-alarms').hidden,true);
  context.showServoAlarms({});
  assert.equal(element('servo-alarms').hidden,true);
  assert.equal(element('servo-encoder').open,false);
  assert.equal(element('servo-encoder').hidden,true);
  assert.equal(element('encoder-warning').hidden,true);
  context.showServoAlarms({'12': {code: 8, active: true}, '21': {code: 8, active: false}});
  assert.equal(element('servo-alarms').hidden, true);
  assert.equal(element('servo-current').hidden, false);
  assert.equal(element('servo-current-label').textContent, 'High current');
  assert.match(element('servo-current-ids').textContent, /ID 12 .*current.*ID 21 .*last 2 s/);
  element('servo-current').open = true;
  context.showServoAlarms({'21': {code: 8, active: false}, '22': {code: 12, active: true}});
  assert.equal(element('servo-current').open, true);
  assert.equal(element('servo-current-label').textContent, 'Recent high current');
  assert.match(element('servo-alarms').textContent, /ID 22 · Overheating \+ Overcurrent/);
  context.showServoAlarms({});
  assert.equal(element('servo-current').hidden, true);
  assert.equal(element('servo-current').open, false);
  context.showServoProtection({stall_recovery: {phase: 'retreat', servo_ids: [21]}});
  assert.match(element('servo-protection').textContent, /Returning to the default stance.*ID 21/);
  const disarmed = {stall_recovery: {phase: 'disarmed'}, enabled: false};
  const check = (age, enabled=false) => context.showServoProtection({...disarmed, feedback_age_ms:age, enabled});
  check(300);
  assert.match(element('servo-protection').textContent, /Awaiting servo feedback/);
  assert.equal(element('servo-protection').hidden,false);
  assert.equal(element('servo-release-notice').hidden,true);
  check(4,true);
  assert.equal(element('servo-protection').hidden,false);
  check(4);
  assert.equal(element('servo-protection').hidden,true);
  assert.equal(element('servo-release-notice').hidden,false);
  assert.equal(element('servo-release-notice').textContent,'Servo torque released');
  const firstTimer=timerId;
  check(4); check(300);
  assert.equal(element('servo-protection').hidden,true);
  assert.equal(timerId,firstTimer);
  assert.equal(timeouts.get(firstTimer).ms,3000);
  timeouts.get(firstTimer).fn();
  check(3);
  assert.equal(element('servo-release-notice').hidden,true);
  context.showServoProtection({stall_recovery: {phase: 'monitor'}});
  check(4);
  assert.equal(element('servo-release-notice').hidden,false);
  assert.equal(timerId,firstTimer+1);
  context.document.hidden = true;
  doc.visibilitychange();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests.length, 1);
  assert.equal(requests[0].path, '/api/command');
  assert.deepEqual(requests[0].body.twist, [0,0,0]);
  assert.equal(requests[0].body.idle_heartbeat,undefined);
  assert.equal('head' in requests[0].body,false);
  assert.equal('mouth' in requests[0].body,false);
  win.pagehide();
  assert.equal(beacons[0].path, '/api/command');
  assert.deepEqual(JSON.parse(await beacons[0].body.text()), {twist:[0,0,0]});
  element('stop').onclick();
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(requests.some(r => r.path === '/api/mode' && r.body.mode === 'off'));
  context.document.hidden=false;
  vm.runInNewContext('rollerEnabled=true', context);
  await context.sendCommand();
  assert.equal(requests.at(-1).body.idle_heartbeat,true);
  const event={key:'w',code:'KeyW',target:{}};
  win.keydown(event);
  await new Promise(resolve=>setImmediate(resolve));
  win.keyup(event);
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(requests.at(-1).body.twist,[0,0,0]);
  assert.equal(requests.at(-1).body.roller_release,true);
  assert.equal(requests.at(-1).body.idle_heartbeat,undefined);
  browserTime+=2000;
  await context.sendCommand();
  assert.equal(requests.at(-1).body.roller_release,true);
  // Blur arrives while a release renewal is in flight. The queued command
  // must remain an explicit stop when the pending request is sent.
  const renewal=context.sendCommand();
  win.blur();
  await renewal;
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(requests.at(-1).body.roller_release,undefined);
  assert.equal(requests.at(-1).body.idle_heartbeat,undefined);
  assert.deepEqual(requests.at(-1).body.twist,[0,0,0]);
  await context.sendCommand();
  assert.equal(requests.at(-1).body.idle_heartbeat,true);
  element('zero').onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(requests.at(-1).body.idle_heartbeat,undefined);
  // Idle polling interval throttles neutral heartbeats to 300 ms while active motion stays at 50 ms.
  const cmdTick = intervals.find(t => t.ms === 50).fn;
  const beforeIdle = requests.length;
  browserTime += 50;
  cmdTick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests.length, beforeIdle, 'idle heartbeat must throttle within 300 ms');
  browserTime += 250;
  cmdTick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests.length, beforeIdle + 1);
  assert.equal(requests.at(-1).body.idle_heartbeat, true);
  win.keydown(event);
  await new Promise(resolve => setImmediate(resolve));
  const duringMove = requests.length;
  browserTime += 50;
  cmdTick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests.length, duringMove + 1, 'active motion must keep 50 ms rate');
  assert.equal(requests.at(-1).body.idle_heartbeat, undefined);
  win.keyup(event);
  await new Promise(resolve => setImmediate(resolve));
  console.log('PASS: language switch sends no command; hide/close zero motion; Torque off still works.');
})().catch(e => {console.error(e); process.exitCode=1;});
