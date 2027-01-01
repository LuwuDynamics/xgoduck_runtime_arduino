// Local-only calibration simulator. It never opens a robot connection.
// Run: node tests/calibration-mock.cjs [port]
const http = require('node:http');
const fs = require('node:fs/promises');
const path = require('node:path');
const MOTORS = [10,11,12,13,14,20,21,22,23,24,30,31,32,33,34];
const ASSETS = path.resolve(__dirname, '../assets');

async function createMock(port=0) {
  const state = {mode:'shadow', held:Array(15).fill(false), mask:32767, imu:false, enabled:false, poseBeats:0,
    mcuCalibrating:true, failBatch:null, delayBatch:false, releaseBatch:null, sittingCalibration:null,
    calls:[], saved:new Set(), failCenter:null, statusDown:false, beats:0,
    delayStatus:false, releaseStatus:null, delayCenter:false, releaseCenter:null,
    guideFailure:null, imuOk:true, imuStartError:null, imuSampleError:null,
    imuHoldPitch:false, imuPitchScale:1.02, gravity:[0,0,-1],
    imuResult:{state:'idle', progress:0, calibrated:false}};
  let imuTimer = null;
  let imuStartedAt = 0;
  function imuSnapshot() {
    const progress = imuTimer ? Math.min((Date.now() - imuStartedAt) / 1500, 1) : state.imuResult.progress;
    return {...state.imuResult, progress, active:state.imu, seconds:1.5};
  }
  const server = http.createServer(async (req,res) => {
    const url = new URL(req.url, 'http://127.0.0.1');
    function json(code, body) {
      res.writeHead(code, {'Content-Type':'application/json', 'Cache-Control':'no-store'});
      res.end(JSON.stringify(body));
    }
    try {
      if (req.method === 'GET' && url.pathname === '/api/status') {
        if (state.statusDown) return json(503, {detail:'offline'});
        const snapshot = {mode:state.mode, motors:MOTORS, cal_done:[...state.held], raw_mask:state.mask,
          raw_pos:MOTORS.map((_,i)=>state.held[i]?2048:2200+i),
          enabled:state.enabled, imu_ok:state.imuOk, feedback_age_ms:10,
          gravity:state.gravity,
          mcu_calibrating:state.mode==='calibrate'&&state.mcuCalibrating,
          full_robot_ready:state.mask===32767&&state.imuOk,
          imu_calibration:imuSnapshot(), sitting_calibration:state.sittingCalibration, last_error:''};
        if (state.delayStatus) {
          state.delayStatus = false;
          await new Promise(resolve=>{state.releaseStatus=resolve;});
          state.releaseStatus = null;
        }
        return json(200, snapshot);
      }
      if (req.method === 'POST' && (url.pathname.startsWith('/api/cal/') || url.pathname === '/api/imu-calibration')) {
        let raw = '';
        for await (const chunk of req) raw += chunk;
        const body = JSON.parse(raw || '{}');
        state.calls.push({path:url.pathname, body});
        switch (url.pathname) {
          case '/api/cal/enter':
            if (state.imu) return json(400, {detail:'IMU calibration is active'});
            state.mode = 'calibrate'; state.enabled = false; state.held.fill(false);
            return json(200, {ok:true});
          case '/api/cal/exit':
            if (state.imu && state.mode === 'calibrate') {
              clearTimeout(imuTimer);
              imuTimer = null;
              state.imu = false;
              state.imuResult.state = 'cancelled';
            }
            state.mode = 'shadow'; state.enabled = false; state.held.fill(false);
            return json(200, {ok:true});
          case '/api/cal/heartbeat':
            if (body.default_pose === true) {
              if (state.mode !== 'hold') return json(400, {detail:'Default pose test has ended.'});
              state.poseBeats++;
              return json(200, {ok:true});
            }
            if (state.mode !== 'calibrate') return json(400, {detail:'not in calibrate mode'});
            state.beats++;
            return json(200, {ok:true});
          case '/api/cal/default-pose':
            if (state.imu || state.mode === 'hold') return json(400, {detail:'Calibration is busy.'});
            if (state.mask !== 32767 || !state.imuOk) {
              return json(400, {detail:'All 15 servos and the IMU need fresh feedback for the default pose test.'});
            }
            state.mode = 'hold'; state.held.fill(false);
            return json(200, {mode:'hold'});
          case '/api/cal/sitting':
            if (state.mode!=='calibrate'||!state.mcuCalibrating||state.imu) {
              return json(400, {detail:'not in calibrate mode'});
            }
            if (state.mask!==32767) return json(400, {detail:'All 15 servos must be online for sitting calibration.'});
            if (state.enabled||state.held.some(Boolean)) return json(400, {detail:'Unload all joints before sitting calibration.'});
            if (state.delayBatch) {
              state.delayBatch=false;
              await new Promise(resolve=>{state.releaseBatch=resolve;});
              state.releaseBatch=null;
            }
            if (state.mode!=='calibrate') return json(400, {detail:'calibration session changed'});
            if (state.failBatch) return json(400, {detail:state.failBatch});
            MOTORS.forEach((_,index)=>state.saved.add(index));
            return json(200, {ok:true, positions:MOTORS.map(()=>2048)});
          case '/api/cal/center': {
            const i = body.index;
            if (!Number.isInteger(i) || i<0 || i>=15) return json(400, {detail:'joint index out of range'});
            if (state.mode !== 'calibrate') return json(400, {detail:'not in calibrate mode'});
            if (state.imu) return json(400, {detail:'IMU calibration is in progress.'});
            if (state.delayCenter) {
              state.delayCenter=false;
              await new Promise(resolve=>{state.releaseCenter=resolve;});
              state.releaseCenter=null;
            }
            if (state.failCenter===i || !(state.mask & (1<<i))) {
              return json(400, {detail:`No servo replied at ID ${MOTORS[i]}; centering was not started`});
            }
            if (state.mode==='calibrate') { state.held[i]=true; state.saved.add(i); }
            return json(200, {ok:true, index:i, id:MOTORS[i], hold_pos:2048});
          }
          case '/api/imu-calibration':
            if (body.action === 'skip_pitch') {
              clearTimeout(imuTimer);
              imuTimer = null;
              state.imu = false;
              state.imuResult = {...state.imuResult, state:'saved', progress:1, calibrated:true,
                pitch_calibrated:false, pitch_skipped:true, gyro_scale:[1,1,1]};
              return json(200, imuSnapshot());
            }
            if (body.action === 'start_pitch') {
              if (state.imu) return json(200, imuSnapshot());
              if (!state.imuResult.calibrated) return json(400, {detail:'Complete upright IMU calibration before pitch sensitivity calibration.'});
              state.imu = true;
              imuStartedAt = Date.now();
              state.imuResult = {...state.imuResult, state:'sampling', phase:'pitch_tilt', step:2, step1_saved:true, pitch_deg:0, progress:0};
              if (!state.imuHoldPitch) {
                imuTimer = setTimeout(() => {
                  state.imu = false;
                  imuTimer = null;
                  state.imuResult = {state:'saved', progress:1, calibrated:true, pitch_calibrated:true,
                    gyro_scale:[1, state.imuPitchScale, 1]};
                }, 400);
              }
              return json(200, imuSnapshot());
            }
            if (body.action !== 'start') return json(400, {detail:'unknown IMU calibration action'});
            if (state.imu) return json(200, imuSnapshot());
            if (!['off','shadow','hold','calibrate'].includes(state.mode)) return json(400, {detail:'Stop motion before calibrating.'});
            if (state.mode === 'calibrate' && state.held.some(Boolean)) return json(400, {detail:'Unload all joints before calibrating the IMU.'});
            if (!state.imuOk) return json(400, {detail:'required servo feedback / IMU missing'});
            if (state.imuStartError) return json(400, {detail:state.imuStartError});
            state.imu = true;
            imuStartedAt = Date.now();
            state.imuResult = {...state.imuResult, state:'sampling', phase:'sampling', step:1, progress:0};
            imuTimer = setTimeout(() => {
              if (state.imuSampleError) {
                state.imu = false;
                imuTimer = null;
                state.imuResult = {...state.imuResult, state:'error', message:'Previous calibration kept. ' + state.imuSampleError};
                return;
              }
              if (body.two_step && state.imuHoldPitch) {
                imuTimer = null;
                state.imuResult = {...state.imuResult, state:'sampling', phase:'pitch_tilt', step:2,
                  step1_saved:true, calibrated:true, pitch_deg:12, progress:0};
                return;
              }
              state.imu = false;
              imuTimer = null;
              state.imuResult = body.two_step
                ? {state:'saved', progress:1, calibrated:true, pitch_calibrated:true, gyro_scale:[1, state.imuPitchScale, 1]}
                : {state:'saved', progress:1, calibrated:true};
            }, 1500);
            return json(200, imuSnapshot());
        }
        return json(404, {detail:'unknown calibration command'});
      }
      if (req.method!=='GET') return json(405, {detail:'method not allowed'});
      if (url.pathname==='/calibrate-joints.json' && state.guideFailure) {
        if (state.guideFailure==='missing') return json(404, {detail:'not found'});
        if (state.guideFailure==='slow') await new Promise(resolve=>setTimeout(resolve,3500));
        if (state.guideFailure==='invalid') {
          const guide=JSON.parse(await fs.readFile(path.join(ASSETS,'calibrate-joints.json'),'utf8'));
          guide.zones[0].ids.reverse();
          return json(200,guide);
        }
      }
      const file=path.resolve(ASSETS, '.'+(url.pathname==='/'?'/calibrate.html':decodeURIComponent(url.pathname)));
      if (!file.startsWith(ASSETS+path.sep)) return json(403, {detail:'outside assets'});
      const mime={'.html':'text/html; charset=utf-8','.js':'text/javascript; charset=utf-8',
        '.css':'text/css; charset=utf-8','.json':'application/json','.svg':'image/svg+xml',
        '.webp':'image/webp','.png':'image/png','.jpg':'image/jpeg','.mp4':'video/mp4'};
      const data=await fs.readFile(file);
      const ctype=mime[path.extname(file)]||'application/octet-stream';
      const range=req.headers.range;
      if (range && range.startsWith('bytes=')) {
        const [s,e]=range.slice(6).split('-');
        const start=Number(s)||0;
        const end=e?Math.min(Number(e),data.length-1):data.length-1;
        res.writeHead(206, {'Content-Type':ctype,'Accept-Ranges':'bytes',
          'Content-Range':`bytes ${start}-${end}/${data.length}`,
          'Content-Length':end-start+1,'Cache-Control':'no-store'});
        return res.end(data.subarray(start,end+1));
      }
      res.writeHead(200, {'Content-Type':ctype,'Accept-Ranges':'bytes','Content-Length':data.length,'Cache-Control':'no-store'});
      res.end(data);
    } catch (error) {
      if (!res.headersSent) json(error.code==='ENOENT'?404:500, {detail:'mock request failed'});
      else res.end();
    }
  });
  await new Promise(resolve=>server.listen(port,'127.0.0.1',resolve));
  return {state, url:`http://127.0.0.1:${server.address().port}`,
    close:()=>new Promise(resolve=>{
      clearTimeout(imuTimer);
      state.releaseStatus?.();
      state.releaseCenter?.();
      server.close(resolve);
      server.closeAllConnections();
    })};
}

module.exports={createMock,MOTORS};
if (require.main===module) {
  // Keep the same implementation for an interactive preview; bind only to loopback.
  createMock(Number(process.argv[2]||0)).then(mock=>{
    console.log(`Calibration SIMULATOR (no hardware): ${mock.url}/calibrate.html`);
    process.on('SIGINT',()=>mock.close().then(()=>process.exit()));
    process.on('SIGTERM',()=>mock.close().then(()=>process.exit()));
  });
}
