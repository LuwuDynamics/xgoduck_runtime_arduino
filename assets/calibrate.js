const $=id=>document.getElementById(id);
const MOTOR_IDS=[10,11,12,13,14,20,21,22,23,24,30,31,32,33,34];
const SINGLE_ZONE_ORDER=['left','right','head'];
const MOTOR_COUNT=MOTOR_IDS.length, ALL_MASK=(1<<MOTOR_COUNT)-1;
const UNIFIED_PHOTOS=[[983,770],[620,743],[690,661],[599,669]];
const DEFAULT_POSE_PHOTOS=[
  {src:'cal-default-pose-front.jpg',width:900,height:1200},
  {src:'cal-default-pose-side.jpg',width:900,height:1200},
  {src:'cal-default-pose-rear.jpg',width:900,height:1200}
];

const strings={
  en:{
    docTitle:'Calibration · XGO-Duck',docTitleBd:'Calibration · XGO-BD',title:'Calibration',
    bdOverviewTitle:'XGO-BD calibration',
    bdOverviewSequence:'Single-servo calibration (15 servos) → IMU → Default pose check',
    bdUnloaded:'All servos are unloaded. Calibrate all 15 servos below one by one, then calibrate the IMU.',
    bdSingleIntro:'XGO-BD uses a different shell geometry from XGO-Duck, so sitting unified calibration does not apply. Use single-servo calibration below to set the center of all 15 servos:',
    bdSingleSteps:[
      'Confirm all servos are unloaded (click Unload all if any servo is holding) and support XGO-BD.',
      'Select each of the 15 servos in order (recommended: Left leg 10–14 → Right leg 20–24 → Head & mouth 30–34).',
      'Use the reference photo and diagram to position the selected joint along the green dashed guide, then click Set center. The calibrated servo stays held so you can move directly to the next servo.',
      'After all 15 servos are centered, click Unload all, then complete 02 IMU calibration and 03 Check the default pose below.'
    ],
    bdSingleWarning:'Always confirm servos are unloaded before positioning joints by hand. Keep wires clear of joint hinges to avoid pinching.',
    singleProgress:'Calibrated in this session: {done} / {total}',
    imuTitle:'IMU calibration',imuStart:'Calibrate IMU',
    imuVideoCaption:'Two-step IMU guide · follows live calibration',
    imuVideoOpen:'Enlarge video',
    imuSteps:[
      'Step 1 (Upright still): Unload all servos and hold Duck steady with the board back perpendicular to the level table, no left/right tilt, and bottom edge flat on the table. Click Calibrate IMU and hold still (~3 s).',
      'Step 2 (Lay flat forward): Once Step 1 saves, keep facing the same direction (no turning sideways), smoothly lay Duck flat forward (~90°), hold the robot steady with its back roughly parallel to the table, and hold still (~1 s) to finish automatically.'
    ],
    imuAutoFinishHighlight:'hold still (~1 s) to finish automatically',
    imuWaiting:'Waiting for IMU feedback…',imuUnavailable:'IMU calibration is unavailable on this App version.',
    imuNoFeedback:'Waiting for live IMU feedback. Keep the board still and check the IMU connection if the wait continues.',imuReady:'Ready to calibrate.',
    imuEnterFirst:'Click Unload all to enter calibration.',imuUnloadFirst:'Unload all servos before calibrating the IMU.',
    imuWaitForServo:'Wait for the current servo operation to finish.',
    imuStarting:'Starting IMU calibration…',
    imuCod:'Step 1/2: Calibrating gyroscope sensitivity (COD)… Keep the board back perpendicular to the table and still.',
    imuSampling:'Step 1/2: Hold still. Sampling {percent}%.',
    imuSettling:'Step 1/2: Hold still. Sampling will start shortly.',
    imuPitchWaitUpright:'Step 2/2: Hold Duck upright and still first (current tilt {deg}°).',
    imuPitchTilt:'Step 1 saved! Step 2/2: Keep facing forward (do not turn sideways), smoothly lay Duck flat (~90°, now {deg}°) and hold still.',
    imuPitchHold:'Step 2/2: Flat pose detected ({deg}°). Hold still {percent}%…',
    imuCodNeeded:'Gyroscope sensitivity calibration (COD) is recommended. Click Calibrate IMU to update.',
    imuCodBoardChanged:'A new board or IMU was detected. Click Calibrate IMU to recalibrate.',
    imuRetry:'Readings fluctuated. Automatic retry {retry}/{max_retries}.',
    imuExhausted:'No stable readings after {retries} automatic retries. Support the board and try again.',
    imuSaved:'Pitch sensitivity has not been calibrated yet. Click Calibrate IMU to complete both steps.',
    imuSavedWithPitch:'IMU calibration saved (pitch sensitivity calibrated: ×{scale}).',
    imuStep1KeptRetryPitch:'Hold upright and click Calibrate IMU to recalibrate both steps.',
    imuCancelled:'IMU calibration cancelled.',imuFailed:'IMU calibration failed.',
    imuUpright:'Hold the board upright with the board back perpendicular to the table and battery connector pointing up.',
    imuMovement:'Movement detected. Hold the board still and try again.',
    imuGyroZero:'Gyroscope zero offset is too large. Check the IMU and try again.',
    imuInvalid:'Invalid IMU readings. Check the IMU and try again.',
    imuAcceleration:'Unexpected acceleration. Check the board position and try again.',
    imuTooFew:'Too few IMU readings. Check the connection and try again.',
    imuRestarted:'The IMU restarted. Start calibration again.',
    imuInterrupted:'IMU feedback was interrupted. Check the connection and try again.',
    imuPitchTimeout:'Step 2 timed out. Keep facing forward, lay Duck flat (~90°) and try again.',
    imuPitchTooSmall:'Tilt angle was too small. Lay Duck flat forward (~90°) and try again.',
    imuPitchTooLarge:'Tilt angle was too large. Lay Duck flat forward (~90°) and try again.',
    imuPitchSideways:'Keep facing forward without rolling or turning sideways, then try again.',
    imuPitchHoldFail:'Hold Duck still in the flat pose before finishing.',
    imuPitchStartUpright:'Start upright and still before laying Duck flat.',
    imuPitchInconsistent:'Tilt measurement was inconsistent. Lay Duck flat smoothly without twisting or rocking and try again.',
    imuPitchOutOfRange:'Measured pitch gyroscope sensitivity is out of range. Check the IMU and try again.',
    imuPitchNeedStep1:'Complete Step 1 upright calibration before pitch sensitivity calibration.',
    imuPreviousKept:'The previous calibration is still saved.',
    imuRecalibrate:'The saved IMU calibration is invalid or from an older version. Calibrate again here.',
    exit:'Exit',unloadAll:'Unload all',
    entering:'Entering calibration and unloading all servos…',
    unloaded:'All servos are unloaded. Use the reference photos to position Duck.',
    centerWritten:'Center saved for ID {id}.',
    closed:'Calibration closed. All servos are unloaded.',
    tabQuick:'Quick calibration',
    tabSingle:'Precision single-servo',
    tabHint:'Choose either method.',
    tabAriaLabel:'Servo calibration mode',
    unifiedTitle:'Servo & IMU calibration',
    unifiedSequence:'Quick servo calibration → Neck (ID 30) → IMU → Default pose check',
    singleOverviewSequence:'Precision single-servo (all 15 servos) → IMU → Default pose check',
    neckTitle:'Calibrate the neck servo (ID 30) separately',neckStart:'Calibrate ID 30',
    neckInstruction:'With the servos unloaded, position the neck parallel to the torso as shown. Click Calibrate ID 30, then unload it before calibrating the IMU.',
    neckPhoto:'ID 30 neck calibration pose',encoder:'Encoder {value}',
    jointOffline:'Waiting for feedback from servo ID {id}.',jointUnload:'Unload all servos before positioning the joint.',
    jointWorking:'Setting the center of ID {id}…',jointSaved:'ID {id} is holding its saved center. Select the next servo to continue, or click Unload all to adjust this one again.',
    jointNoReply:'ID {id} did not reply. Check the servo connection.',jointTimeout:'No centering confirmation. Check the servo feedback before retrying.',
    finishSingleLink:'Single-servo fine-tune',
    singleTitle:'Precision single-servo calibration',singleSelect:'Servo',
    singleIntro:'Support Duck. Select each servo below, align the unloaded joint with the reference guide and click Set center. When done, click Unload all before calibrating the IMU.',
    singleLegend:'Orange marks the joint. Align it with the green dashed line. Red shows a misaligned position.',
    singleRealLegend:'Green lines show parallel or flush alignment, red lines with squares show 90° right angles, and the orange dashed ring marks the active servo (click any photo to enlarge).',
    singleLoading:'Loading the calibration guide…',singleUnavailable:'The guide could not load. Click Precision single-servo again to retry.',singleUnavailableBd:'The guide could not load. Reload this page to retry.',
    singleZoneMapTitle:'{zone} · Servo ID map (no disassembly needed)',
    singlePose:'ID {id} · Center position',singleRealPose:'ID {id} · Reference pose',singleStart:'Set center for ID {id}',
    unifiedPose:'Quick servo calibration',photoNumber:'Photo {number}',
    unifiedPoseWarning:'Unload the servos before moving the joints by hand. Keep wires clear of the gaps between the legs and body.',
    unifiedQuickTip:'Tip: If advanced moves like roulade or handstand do not perform well, try Precision single-servo calibration above.',
    completeCalibration:'Calibrate all 15 servos',
    unifiedWorking:'Calibrating the servo centers. Keep Duck in the calibration pose.',
    unifiedRetry:'Retrying servo calibration ({retry}/{max_retries}). Keep Duck in the calibration pose.',
    unifiedSaved:'All 15 servo centers saved. Position the neck for the separate ID 30 calibration below.',
    unifiedExhausted:'Servo calibration still could not finish after {retries} automatic retries.',
    unifiedCheckHardware:'Fully charge the battery, turn off Duck and check that the servo cables are secure, then rerun servo calibration.',
    unifiedUnloadFirst:'Unload all servos before unified calibration.',
    unifiedAllOnline:'Waiting for live feedback from all 15 servos. Keep Duck in the calibration pose.',
    unifiedWaitingIds:'Waiting for live feedback from servo IDs {ids}. Keep Duck in the calibration pose.',
    mcuWaiting:'Waiting for STM32 calibration mode and fresh servo feedback…',
    photoOpen:'Open the full-size picture',
    unifiedPhotoAlts:['Front view of the reference pose','Side view of the head and neck','Close both legs together','Move both legs back until they touch the body'],
    unifiedSteps:[
      'Position Duck as shown in photos 1 and 2. Tilt the neck back to match the reference, lower the head against the neck, and gently close the beak.',
      'Squeeze both legs together with both hands until they close completely (photo 3).',
      'Move both legs back at the same time until they touch the body (photo 4). Move the wires to one side to avoid pinching them.',
      'Let go and click Calibrate all 15 servos.'
    ],
    finishTitle:'Check the default pose',
    finishText:'After calibrating the IMU and all 15 servos, put Duck on a level surface and support it. Click Default pose to enable the servos and compare with the front, side, and rear photos below (backpack vertical, head level).',
    finishMismatch:'Pose looks off? Support the robot, click Unload all, then:',
    finishRecheckCenters:'Recheck servo centers',
    finishFaqLink:'FAQ (Wiki) ↗',
    finishFaqUrl:'https://wiki.xgorobot.com/kb/the-xgo-series-robot/duck-troubleshooting?model=duck',
    poseStart:'Default pose',
    posePhotoTitles:['Front view','Side view','Rear view'],
    posePhotoCaptions:['Head level, legs symmetric','Backpack vertical (90°), head level','Backpack vertical & straight, head level'],
    posePhotoAlts:['Default pose front view showing head level and symmetric legs','Default pose side view showing backpack vertical (90°) and head level','Default pose rear view showing backpack vertical and head level'],
    poseWaiting:'Waiting for feedback…',poseNeedUnload:'Unload the servos before testing the default pose.',
    poseFeedback:'Waiting for live feedback from all 15 servos and the IMU. Support Duck while you wait.',
    poseCalBusy:'Wait for the current calibration to finish.',poseStarting:'Waiting for the servos to enable…',
    poseHolding:'Default pose is active. Compare Duck with the photo.',poseEnded:'Default pose test ended.',
    poseTiltOk:'Live IMU tilt: pitch {pitch} · roll {roll} (normal).',
    poseTiltWarn:'Live IMU tilt: pitch {pitch} · roll {roll} (over 6° — compare with the photos above to confirm whether recalibration is needed).',
    poseArmFailed:'STM32 did not confirm servo enable. Check the servo power and try again.',
    poseLowBattery:'Low battery protection is active. Recharge before testing the default pose.',
    pictureOpen:'Enlarge picture',pictureClose:'Close picture',
    connectionLost:'Cannot read Duck’s status. Check the connection before setting a center.',
    feedbackRestored:'Feedback restored. Check the current calibration state below.',
    requestFailed:'The request failed. Check the connection and try again.',
    invalidReply:'Duck did not confirm the servo calibration. Check its status before retrying.',
    notCalibrating:'Calibration is closed. Click Unload all to enter again.',
    staleFeedback:'STM32 feedback stopped. Check the board connection.',
    sessionChanged:'Calibration was closed or changed. Enter again before setting a center.'
  },
  zh:{
    docTitle:'标定 · XGO-Duck',docTitleBd:'标定 · XGO-BD',title:'舵机与 IMU 标定',
    bdOverviewTitle:'XGO-BD 标定',
    bdOverviewSequence:'单舵机标定（15 个舵机） → IMU → 检查默认姿势',
    bdUnloaded:'所有舵机已卸力。请按下方单舵机标定步骤校准 15 个舵机，再标定 IMU。',
    bdSingleIntro:'XGO-BD 的外壳结构与 XGO-Duck 坐姿靠位不同，不适用坐姿统一标定。请使用下方单舵机标定依次校准全部 15 个舵机的中位：',
    bdSingleSteps:[
      '确认所有舵机已卸力并扶稳 XGO-BD（若需重调已上力的关节，先点「全部卸力」）。',
      '在下方列表中依次选择全部 15 个舵机（建议顺序：左腿 10–14 → 右腿 20–24 → 头颈与嘴部 30–34）。',
      '对照实拍位置图和中位图例，手动将所选关节摆到绿色虚线对齐的中位，再点击「设置 XX 号舵机中位」；标定后该舵机会保持在中位，可直接选下一个继续。',
      '全部 15 个舵机标定完成后，先点一次「全部卸力」，再继续下方的「02 IMU 标定」和「03 检查默认姿势」。'
    ],
    bdSingleWarning:'手动摆位前先确认舵机已卸力；拨开关节周围线束，避免夹线或拉扯。',
    singleProgress:'本次已标定 {done} / {total}',
    imuTitle:'IMU 标定',imuStart:'标定 IMU',
    imuVideoCaption:'两步标定示范 · 随进度自动联动（点击放大）',
    imuVideoOpen:'放大示范视频',
    imuSteps:[
      '第 1 步（竖直静止）：确认舵机已卸力，扶稳小鸭，让电路板后背垂直于桌面、左右不要歪斜、下边缘贴在水平桌面上。点「标定 IMU」后保持静止约 3 秒。',
      '第 2 步（前倾趴平）：第 1 步保存后，保持原朝向不要左右转方向，顺势将小鸭缓慢向前趴平约 90°，扶稳机器使其背部大致平行桌面并保持静止约 1 秒即自动完成。'
    ],
    imuAutoFinishHighlight:'约 1 秒即自动完成',
    imuWaiting:'等待 IMU 反馈…',imuUnavailable:'当前应用版本不支持 IMU 标定。',
    imuNoFeedback:'正在等待 IMU 的实时反馈，请保持板子静止。若持续等待，请检查 IMU 连接。',imuReady:'可以开始标定。',
    imuEnterFirst:'请先点「全部卸力」进入标定。',imuUnloadFirst:'请先点「全部卸力」，再标定 IMU。',
    imuWaitForServo:'请等待当前舵机操作完成。',
    imuStarting:'正在启动 IMU 标定…',
    imuCod:'第 1/2 步：正在校准陀螺仪灵敏度（COD）…请保持电路板后背垂直桌面、左右不偏且静止。',
    imuSampling:'第 1/2 步：请保持静止，已采样 {percent}%。',
    imuSettling:'第 1/2 步：请保持静止，即将开始采样。',
    imuPitchWaitUpright:'第 2/2 步：请先扶直小鸭并保持静止（当前倾角 {deg}°）。',
    imuPitchTilt:'第 1 步已保存！第 2/2 步：保持原朝向不要转身，请缓慢向前趴平约 90°（当前 {deg}°），扶稳机器保持静止。',
    imuPitchHold:'第 2/2 步：已检测到趴平姿势（{deg}°），请保持静止 {percent}%…',
    imuCodNeeded:'尚未完成新版陀螺仪精度校准（COD），请点击「标定 IMU」重新标定一次。',
    imuCodBoardChanged:'检测到更换了主板或 IMU，请点击「标定 IMU」重新标定。',
    imuRetry:'读数有波动，正在自动重试（{retry}/{max_retries}）。',
    imuExhausted:'自动重试 {retries} 次仍未得到稳定读数。请扶稳主板后再试。',
    imuSaved:'尚未完成新版两步标定（缺第 2 步俯仰灵敏度），请按右侧示范点击「标定 IMU」从第 1 步完整标定。',
    imuSavedWithPitch:'两步 IMU 标定已保存（俯仰灵敏度已校准：×{scale}）。',
    imuStep1KeptRetryPitch:'请扶直小鸭后点击「标定 IMU」重新完成两步标定。',
    imuCancelled:'IMU 标定已取消。',imuFailed:'IMU 标定失败。',
    imuUpright:'请让电路板后背垂直桌面、左右不偏，电池接口朝上。',imuMovement:'检测到晃动，请保持板子静止后重试。',
    imuGyroZero:'陀螺仪零偏过大，请检查 IMU 后重试。',
    imuInvalid:'IMU 读数无效，请检查 IMU 后重试。',
    imuAcceleration:'加速度异常，请检查主板摆放姿态后重试。',
    imuTooFew:'IMU 读数不足，请检查连接后重试。',
    imuRestarted:'IMU 已重启，请重新开始标定。',
    imuInterrupted:'IMU 反馈中断，请检查连接后重试。',
    imuPitchTimeout:'第 2 步等待超时，请保持原朝向向前趴平约 90° 后重试。',
    imuPitchTooSmall:'前倾角度太小，请将小鸭向前趴平约 90° 后重试。',
    imuPitchTooLarge:'翻转角度过大，请将小鸭向前趴平约 90° 后重试。',
    imuPitchSideways:'请保持原朝向向前趴平（俯仰），不要左右侧倒或水平转身。',
    imuPitchHoldFail:'趴平后请扶稳机器保持静止约 1 秒。',
    imuPitchStartUpright:'请先竖直扶稳静止，再向前趴平。',
    imuPitchInconsistent:'倾斜过程读数不一致，请平稳向前趴平勿左右扭转或反复晃动后重试。',
    imuPitchOutOfRange:'测得的俯仰陀螺仪灵敏度超出允许范围，请检查 IMU 后重试。',
    imuPitchNeedStep1:'请先完成第 1 步竖直静止标定，再校准俯仰灵敏度。',
    imuPreviousKept:'上一次标定结果已保留。',
    imuRecalibrate:'IMU 标定记录无效或为旧版，请在此重新标定。',
    exit:'退出',unloadAll:'全部卸力',
    entering:'正在进入标定，所有舵机卸力中…',
    unloaded:'所有舵机已卸力。请按参考图摆放小鸭。',
    centerWritten:'已保存 {id} 号舵机的中位。',
    closed:'标定已关闭，所有舵机已卸力。',
    tabQuick:'快速标定',
    tabSingle:'精准单舵机标定',
    tabHint:'两种方式任选其一即可',
    tabAriaLabel:'舵机标定方式',
    unifiedTitle:'舵机标定',
    unifiedSequence:'快速标定 → 30 号颈部舵机 → IMU → 检查默认姿势',
    singleOverviewSequence:'精准单舵机标定（15 个舵机） → IMU → 检查默认姿势',
    neckTitle:'单独标定 30 号颈部舵机',neckStart:'标定 30 号舵机',
    neckInstruction:'确认舵机已卸力，按图将脖子摆到与躯干平行，再点「标定 30 号舵机」。标定后点「全部卸力」，再继续标定 IMU。',
    neckPhoto:'30 号颈部舵机标定姿态',encoder:'编码器 {value}',
    jointOffline:'正在等待 {id} 号舵机反馈。',jointUnload:'请先点「全部卸力」，再手动摆放关节。',
    jointWorking:'正在设置 {id} 号舵机中位…',jointSaved:'{id} 号舵机已标定，正在保持中位。可继续标定下一个。要重调这个舵机，请先点「全部卸力」。',
    jointNoReply:'{id} 号舵机未应答，请检查舵机连接。',jointTimeout:'尚未收到舵机的中位确认，请检查反馈后重试。',
    finishSingleLink:'精准单舵机微调',
    singleTitle:'精准单舵机标定',singleSelect:'选择舵机',
    singleIntro:'扶稳小鸭，在实拍图上找到所选舵机，将已卸力的关节手动摆到图示中位后保存；可依次继续标定下一个，全部完成后点一次「全部卸力」再继续标定 IMU。',
    singleLegend:'橙黄色标出要调整的关节，绿色虚线是对齐位置，红色示意偏离中位的姿势。',
    singleRealLegend:'绿线表示平行或贴平对齐，红线及直角框表示 90° 垂直，橙色虚线圈标出当前舵机（点击图片可放大）。',
    singleLoading:'正在加载标定图例…',singleUnavailable:'标定图例加载失败，请再点一次「精准单舵机标定」页签重试。',singleUnavailableBd:'标定图例加载失败，请刷新页面重试。',
    singleZoneMapTitle:'{zone} · 舵机编号示意（无需拆机）',
    singlePose:'ID {id} · 中位图例',singleRealPose:'ID {id} · 实拍中位参考',singleStart:'设置 {id} 号舵机中位',
    unifiedPose:'快速标定（15 个舵机）',photoNumber:'图 {number}',
    unifiedPoseWarning:'手动摆位前先确认舵机已卸力。拨开线束，以免被腿和躯干夹住。',
    unifiedQuickTip:'提示：如果翻滚、倒立等高难度动作做得不太好，可以使用上方的「精准单舵机标定」。',
    completeCalibration:'标定 15 个舵机',
    unifiedWorking:'正在标定舵机，请保持小鸭的标定姿势。',
    unifiedRetry:'正在自动重试（{retry}/{max_retries}）。请保持小鸭的标定姿势。',
    unifiedSaved:'15 个舵机的中位已保存。请按下图摆放脖子，单独标定 30 号舵机。',
    unifiedExhausted:'自动重试 {retries} 次后仍未完成标定。',
    unifiedCheckHardware:'请把电池充满，关机检查舵机线是否插紧，再重新标定。',
    unifiedUnloadFirst:'统一标定前，请先让所有舵机卸力。',
    unifiedAllOnline:'正在等待 15 个舵机的实时反馈，请保持标定姿势。',
    unifiedWaitingIds:'正在等待 {ids} 号舵机的实时反馈，请保持标定姿势。',
    mcuWaiting:'正在等待 STM32 进入标定模式并返回舵机反馈…',
    photoOpen:'打开原尺寸图片',
    unifiedPhotoAlts:['标定姿势正面','头颈摆放侧面','同时捏住双腿，确保腿完全闭合','双腿后掰至接触躯干'],
    unifiedSteps:[
      '按图 1 和图 2 摆放小鸭。将脖子向后仰到图示位置，低头靠近脖子并自然闭嘴。',
      '双手同时捏住左右腿，确保腿完全闭合（图 3）。',
      '双手同时向后掰，让左右腿与躯干接触（图 4）。把线调整到一边，避免夹到线。',
      '松手，点击「标定 15 个舵机」。'
    ],
    finishTitle:'检查默认姿势',
    finishText:'完成 IMU 和 15 个舵机的标定后，把小鸭放到平坦处并扶稳。点击「默认姿势」让舵机上力，再对照下方正面、侧面、背面实拍检查（背包垂直桌面、头部水平）。',
    finishMismatch:'姿势有偏差？先扶稳点「全部卸力」，再选择：',
    finishRecheckCenters:'复查舵机中位',
    finishFaqLink:'常见问题（Wiki）↗',
    finishFaqUrl:'https://wiki.xgorobot.com/xgo/kb/xgo-duck/duck-troubleshooting',
    poseStart:'默认姿势',
    posePhotoTitles:['正面','侧面','背面'],
    posePhotoCaptions:['头要平、双腿对称','背包垂直桌面（90°）、头要平','背包竖直不歪、头要平'],
    posePhotoAlts:['默认姿势正面实拍：头部水平、双腿左右对称','默认姿势侧面实拍：背包垂直桌面 90°、头部水平','默认姿势背面实拍：背包竖直不歪、头部水平'],
    poseWaiting:'等待反馈…',poseNeedUnload:'请先卸力，再测试默认姿势。',
    poseFeedback:'正在等待 15 个舵机和 IMU 的实时反馈，请扶稳小鸭。',
    poseCalBusy:'请等待当前标定操作完成。',poseStarting:'正在等待舵机使能…',
    poseHolding:'默认姿势已启用，请对照实拍。',poseEnded:'默认姿势测试已结束。',
    poseTiltOk:'实时机身倾角：俯仰 {pitch} · 横滚 {roll}（正常）。',
    poseTiltWarn:'实时机身倾角：俯仰 {pitch} · 横滚 {roll}（偏斜超过 6°，请对照上方实拍确认是否需复查标定）。',
    poseArmFailed:'STM32 未确认舵机使能，请检查舵机供电后重试。',
    poseLowBattery:'低电压保护中，请充电后再测试默认姿势。',
    pictureOpen:'放大图片',pictureClose:'关闭大图',
    connectionLost:'暂时读不到小鸭状态，请检查连接后再设置中位。',
    feedbackRestored:'反馈已恢复，请根据下方的标定状态继续操作。',
    requestFailed:'请求未完成，请检查连接后重试。',
    invalidReply:'小鸭尚未确认舵机标定结果，请先核对状态再重试。',
    notCalibrating:'标定已关闭，点「全部卸力」可重新进入。',
    staleFeedback:'STM32 反馈中断，请检查主板连接。',
    sessionChanged:'标定已关闭或切换，请重新进入后再设置中位。'
  }
};

// Same rule as the cockpit: Chinese browsers get Chinese, everything else English; the toggle only lasts for this page.
const panelLanguage=()=>window.DuckPanelLanguage.chinese?'zh':'en';
let language=panelLanguage();
const t=(key,values={})=>String(strings[language][key]??strings.en[key]??key).replace(/\{(\w+)\}/g,(_,name)=>String(values[name]??''));
const list=key=>strings[language][key]||strings.en[key]||[];
function h(tag,attrs,...kids){
  const el=document.createElement(tag);
  for(const [name,value] of Object.entries(attrs||{})){
    if(value==null||value===false)continue;
    if(name==='class')el.className=value;
    else if(name==='text')el.textContent=value;
    else el.setAttribute(name,value===true?'':value);
  }
  el.append(...kids.flat().filter(kid=>kid!=null&&kid!==false));
  return el;
}
async function readJSON(url,options={},timeout=3000){
  const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),timeout);
  try{
    const r=await fetch(url,{...options,signal:controller.signal,cache:'no-store'});
    const x=await r.json();
    if(!r.ok)throw new Error(typeof x.detail==='string'?x.detail:t('requestFailed'));
    return x;
  }finally{clearTimeout(timer);}
}
async function post(path, body={}, timeout=3000){
  return readJSON('/api/'+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)},timeout);
}
function renderMessage(){$('message').textContent=note.error?errorText(note.error):t(note.key,note.values);}
function setNote(key,values){note={key,values};renderMessage();}
function errorText(e){
  const message=e.message||String(e);
  const missingJoint=message.match(/^No servo replied at ID (\d+); centering was not started$/);
  if(missingJoint)return t('jointNoReply',{id:missingJoint[1]});
  const imuRetries=message.match(/^No stable IMU readings after (\d+) automatic retries\./);
  if(imuRetries)return t('imuExhausted',{retries:imuRetries[1]});
  const exhausted=message.match(/^Sitting calibration failed after (\d+) retries\./);
  if(exhausted)return t('unifiedExhausted',{retries:exhausted[1]})+' '+t('unifiedCheckHardware');
  if(/^Sitting calibration (timed out|failed) at (2048|target positions)\.$/.test(message)){
    return t('unifiedCheckHardware');
  }
  const known={'not in calibrate mode':'notCalibrating','MCU feedback is stale':'staleFeedback',
    'Unload all joints before sitting calibration.':'unifiedUnloadFirst',
    'All 15 servos must be online for sitting calibration.':'unifiedAllOnline',
    'calibration session changed':'sessionChanged',
    'centering acknowledgement timeout':'jointTimeout',
    'Unload the servos before testing the default pose.':'poseNeedUnload',
    'All 15 servos and the IMU need fresh feedback for the default pose test.':'poseFeedback',
    'Wait for the current calibration to finish.':'poseCalBusy',
    '低电压保护中，请充电后重新使能。 Low battery protection is active.':'poseLowBattery',
    'STM32 未确认舵机使能，请重新点击「站起来」。':'poseArmFailed',
    'Unload all joints before calibrating the IMU.':'imuUnloadFirst',
    'Hold the board upright with the battery connector pointing up.':'imuUpright',
    'Movement detected. Hold the board still and try again.':'imuMovement',
    'Gyroscope zero offset is too large. Check the IMU and try again.':'imuGyroZero',
    'IMU vector must have three values':'imuInvalid','IMU contains nonfinite values':'imuInvalid',
    'Unexpected acceleration. Keep the board still and try again.':'imuAcceleration',
    'Not enough IMU readings. Check the connection and try again.':'imuTooFew',
    'Not enough IMU readings. Keep the board still and try again.':'imuTooFew',
    'The IMU restarted. Try again.':'imuRestarted','required servo feedback / IMU missing':'imuInterrupted',
    'IMU readings were interrupted. Try again.':'imuInterrupted',
    'IMU readings were interrupted during tilt. Try again.':'imuInterrupted',
    'IMU readings are stale. Check the connection and try again.':'imuInterrupted',
    'Not enough IMU readings for pitch sensitivity calibration. Try again.':'imuTooFew',
    'Pitch sensitivity calibration timed out. Lay Duck flat forward (~90 degrees) and try again.':'imuPitchTimeout',
    'Tilt angle is too small. Lay Duck flat (~90 degrees) and try again.':'imuPitchTooSmall',
    'Pitch rotation was too small. Lay Duck flat (~90 degrees) and try again.':'imuPitchTooSmall',
    'Pitch tilt was too short. Lay Duck flat smoothly and hold still.':'imuPitchTooSmall',
    'Tilt angle is too large. Lay Duck flat (~90 degrees) and try again.':'imuPitchTooLarge',
    'Keep Duck pitching forward without rolling sideways, then try again.':'imuPitchSideways',
    'Keep Duck pitching forward without rolling or turning sideways, then try again.':'imuPitchSideways',
    'Hold Duck still in the flat pose before finishing.':'imuPitchHoldFail',
    'Start upright and still before tilting Duck flat.':'imuPitchStartUpright',
    'Tilt measurement was inconsistent. Lay Duck flat smoothly without twisting sideways and try again.':'imuPitchInconsistent',
    'Measured pitch gyroscope sensitivity is out of range. Check the IMU and try again.':'imuPitchOutOfRange',
    'Complete upright IMU calibration before pitch sensitivity calibration.':'imuPitchNeedStep1',
    'Calibration could not be loaded. Calibrate again or reset it.':'imuRecalibrate',
    'IMU 标定文件无效或为旧版。请在 9527 的 Control 页重新标定 IMU。':'imuRecalibrate'};
  if(known[message])return t(known[message]);
  if(e.name==='AbortError'||e instanceof TypeError||e instanceof SyntaxError)return t('requestFailed');
  return message;
}
function showError(e){note={error:e};renderMessage();}

function renderUnified(){
  $('unified-photos').replaceChildren(...UNIFIED_PHOTOS.map(([width,height],i)=>{
    const number=t('photoNumber',{number:i+1});
    const src=`cal-unified-${i+1}.png`;
    return h('figure',{},
      h('button',{type:'button',class:'cal-enlarge','data-picture':src,'aria-label':t('pictureOpen')+' · '+number},
        h('img',{src,width,height,loading:'lazy',alt:list('unifiedPhotoAlts')[i]})),
      h('figcaption',{},h('b',{text:number}),h('span',{text:list('unifiedPhotoAlts')[i]})));
  }));
  $('unified-steps').replaceChildren(...list('unifiedSteps').map(step=>h('li',{text:step})));
}
function renderDefaultPosePhotos(){
  const titles=list('posePhotoTitles'), captions=list('posePhotoCaptions'), alts=list('posePhotoAlts');
  $('default-pose-photos')?.replaceChildren(...DEFAULT_POSE_PHOTOS.map(({src,width,height},i)=>h('figure',{},
    h('button',{type:'button',class:'cal-enlarge','data-picture':src,'aria-label':t('pictureOpen')+' · '+titles[i]},
      h('img',{src,width,height,loading:'lazy',alt:alts[i]})),
    h('figcaption',{},h('b',{text:titles[i]}),h('span',{text:captions[i]})))));
}

function renderSinglePictures(){
  const zone=guide.zones.find(group=>group.ids.includes(selectedId));
  const info=guide.joints[selectedId], photo=guide.photos[zone.photo];
  const useReal=!isBdProfile()&&Boolean(info.real_image?.[language]);
  const caption=t(useReal?'singleRealPose':'singlePose',{id:selectedId});
  function picture(src,width,height,title,detail,dim){
    const img=h('img',{src,width,height,alt:title});
    const content=dim?h('span',{class:'single-zone-photo'},img,
      h('span',{class:'single-photo-dim '+dim,'aria-hidden':'true'})):img;
    return h('figure',{},h('button',{type:'button',class:'cal-enlarge','data-picture':src,
      'aria-label':t('pictureOpen')+' · '+title},content),
      h('figcaption',{},h('b',{text:title}),detail&&h('span',{text:detail})));
  }
  const poseSrc=useReal?(info.real_version?info.real_image[language]+'?v='+info.real_version:info.real_image[language]):(info.image_version?info.image+'?v='+info.image_version:info.image);
  const poseW=useReal?960:340, poseH=useReal?960:330;
  const figures=[picture(photo.src,photo.width,photo.height,t('singleZoneMapTitle',{zone:zone.title[language]}),zone.note[language],
    zone.focus==='right'?'left':zone.focus==='left'?'right':null),
    picture(poseSrc,poseW,poseH,caption)];
  if(!useReal&&info.photo)figures.push(picture(info.photo.src,info.photo.width,info.photo.height,info.photo[language]));
  $('single-pictures').replaceChildren(...figures);
  const legend=$('single-legend');
  if(legend)legend.textContent=t(useReal?'singleRealLegend':'singleLegend');
  $('single-pose').textContent=info.pose[language];
  $('single-start').textContent=t('singleStart',{id:selectedId});
}
function renderSingleGuide(){
  if($('single-panel').hidden)return;
  renderStatus('single-loading',guide?'':t(guideLoading?'singleLoading':isBdProfile()?'singleUnavailableBd':'singleUnavailable'));
  $('single-guide').hidden=!guide;
  if(!guide)return;
  $('single-id').replaceChildren(...guide.zones.map(zone=>h('optgroup',{label:zone.title[language]},
    zone.ids.map(id=>{
      const doneMark=isSingleMode()&&isServoCalibrated(id)?'✓ ':'';
      return h('option',{value:id,text:doneMark+'ID '+id+' · '+zone.title[language]+' · '+guide.joints[id].name[language]});
    }))));
  $('single-id').value=String(selectedId);
  renderSinglePictures();
}
async function ensureSingleGuideLoaded(){
  if(guide||guideLoading)return;
  guideLoading=true;
  renderSingleGuide();
  try{
    const data=await readJSON('calibrate-joints.json');
    const zoneIds={head:MOTOR_IDS.slice(10),left:MOTOR_IDS.slice(0,5),right:MOTOR_IDS.slice(5,10)};
    if(!Array.isArray(data.zones)||data.zones.length!==3||
        !Object.entries(zoneIds).every(([key,ids])=>data.zones.some(zone=>zone.key===key&&
          ids.join()===zone.ids?.join()&&data.photos?.[zone.photo]?.src&&zone.title?.en&&zone.title?.zh&&zone.note?.en&&zone.note?.zh))||
        !MOTOR_IDS.every(id=>{const j=data.joints?.[id];return j?.image&&j.name?.en&&j.name?.zh&&j.pose?.en&&j.pose?.zh;})){
      throw new Error('Invalid calibration guide');
    }
    data.zones=SINGLE_ZONE_ORDER.map(key=>data.zones.find(zone=>zone.key===key));
    guide=data;
  }catch{guide=null;}
  finally{guideLoading=false;}
  renderSingleGuide();
  refresh();
}

const SERVO_MODE_STORAGE_KEY='xgoduck-cal-servo-mode';
function loadSavedServoMode(){
  try{return window.localStorage?.getItem(SERVO_MODE_STORAGE_KEY)==='single'?'single':'quick';}
  catch{return 'quick';}
}
function saveServoMode(mode){
  try{window.localStorage?.setItem(SERVO_MODE_STORAGE_KEY,mode==='single'?'single':'quick');}
  catch{}
}

let currentProfile=window.DuckProfile?.current||'duck';
let servoMode=loadSavedServoMode(), userSelectedJoint=false;
const isBdProfile=()=>currentProfile==='bd';
const isSingleMode=()=>isBdProfile()||servoMode==='single';

async function setServoMode(next,{persist=true,focus=false}={}){
  if(isBdProfile())return;
  const normalized=next==='single'?'single':'quick';
  if(normalized!==servoMode&&calibrationBusy())return;
  const changed=normalized!==servoMode;
  servoMode=normalized;
  if(persist)saveServoMode(servoMode);
  if(changed){
    applyProfileLayout();
    renderSingleGuide();
    refresh();
  }
  if(servoMode==='single'){
    if(focus){
      $('single-title').focus({preventScroll:true});
      $('single-panel').scrollIntoView({block:'start'});
    }
    await ensureSingleGuideLoaded();
  }
}

function applyProfileLayout(){
  const bd=isBdProfile();
  const single=isSingleMode();
  const bar=$('servo-mode-bar');
  if(bar)bar.hidden=bd;
  const tabs=$('servo-mode-tabs');
  if(tabs){
    tabs.hidden=bd;
    tabs.setAttribute('aria-label',t('tabAriaLabel'));
    $('cal-tab-quick')?.setAttribute('aria-selected',String(!single));
    $('cal-tab-single')?.setAttribute('aria-selected',String(single));
  }
  $('unified-panel').hidden=single;
  $('neck-panel').hidden=single;
  $('finish-single-row').hidden=single;
  $('single-bd-guide').hidden=!bd;
  $('single-intro').hidden=bd;
  const singleStep=$('single-step');
  singleStep.hidden=!single;
  singleStep.classList.toggle('cal-step',single);
  $('single-progress').hidden=!single;
  $('imu-step').textContent=single?'02':'03';
  $('finish-step').textContent=single?'03':'04';
  $('finish-recheck-link').setAttribute('href',single?'#single-title':'#main-joints-title');
  $('overview-title').textContent=t(bd?'bdOverviewTitle':'unifiedTitle');
  $('overview-sequence').textContent=t(bd?'bdOverviewSequence':single?'singleOverviewSequence':'unifiedSequence');
  if(single){
    $('imu-panel').before($('single-panel'));
    $('single-panel').hidden=false;
    if(bd){
      $('single-bd-intro').textContent=t('bdSingleIntro');
      $('single-bd-steps').replaceChildren(...list('bdSingleSteps').map(step=>h('li',{text:step})));
      $('single-bd-warning').textContent=t('bdSingleWarning');
    }
    void ensureSingleGuideLoaded();
  }else{
    $('finish').after($('single-panel'));
    $('single-panel').hidden=true;
    $('single-toggle')?.setAttribute('aria-expanded','false');
  }
}

function setProfile(next){
  const normalized=next==='bd'?'bd':'duck';
  if(normalized===currentProfile)return;
  currentProfile=normalized;
  if(note.key==='unloaded'||note.key==='bdUnloaded')note={key:isBdProfile()?'bdUnloaded':'unloaded'};
  renderAll();
}

let note={key:'entering'}, statusBusy=false, active=false, fresh=false, epoch=0;
let robotStatus=null, presentMask=0, held=Array(MOTOR_COUNT).fill(false);
const sessionCalibrated=new Set();
const isServoCalibrated=id=>{
  const idx=MOTOR_IDS.indexOf(id);
  return sessionCalibrated.has(id)||(idx>=0&&Boolean(held[idx]));
};
let sessionBusy=false, enterRequest=null, unifiedBusy=false;
let unifiedNotice=null, jointNotice=null, centeringId=null;
let guide=null, guideLoading=false, selectedId=10;
let imuState=null, imuRequest=null, imuError=null;
let poseRequest=null, posePreview=false, poseNotice=null;

const imuBusy=()=>Boolean(imuRequest||imuState?.active);
const calibrationBusy=()=>sessionBusy||unifiedBusy||centeringId!==null||imuBusy();
const feedbackReady=()=>fresh&&Number.isFinite(robotStatus?.feedback_age_ms)&&robotStatus.feedback_age_ms<150;
const servosEnabled=()=>Boolean(robotStatus?.enabled);
const calibrationHolding=()=>servosEnabled()||held.some(Boolean);

function calibrationBlockReason(){
  if(!fresh)return 'mcuWaiting';
  if(calibrationBusy())return 'imuWaitForServo';
  if(!active)return 'notCalibrating';
  if(!feedbackReady()||!robotStatus.mcu_calibrating)return 'mcuWaiting';
  if(robotStatus.battery?.low)return 'poseLowBattery';
  return '';
}
function unifiedBlockReason(){
  return calibrationBlockReason()
    ||(calibrationHolding()?'unifiedUnloadFirst':'')
    ||(presentMask!==ALL_MASK?'unifiedAllOnline':'');
}
function jointOnline(id){
  const index=MOTOR_IDS.indexOf(id);
  return index>=0&&feedbackReady()&&robotStatus.motors?.[index]===id&&Boolean(presentMask&(1<<index));
}
function jointBlockReason(id){
  const index=MOTOR_IDS.indexOf(id);
  return calibrationBlockReason()
    ||(robotStatus.sitting_calibration?'imuWaitForServo':'')
    ||(servosEnabled()?'jointUnload':'')
    ||(!jointOnline(id)?'jointOffline':'')
    ||(typeof robotStatus.cal_done?.[index]!=='boolean'?'mcuWaiting':'')
    ||(held[index]?'jointSaved':'');
}
function imuBlockReason(){
  if(!fresh)return 'imuWaiting';
  if(!imuState)return 'imuUnavailable';
  if(!feedbackReady()||!robotStatus.imu_ok)return 'imuNoFeedback';
  if(sessionBusy||unifiedBusy||centeringId!==null)return 'imuWaitForServo';
  if(!active)return 'imuEnterFirst';
  if(!robotStatus.mcu_calibrating)return 'mcuWaiting';
  if(calibrationHolding())return 'imuUnloadFirst';
  return '';
}
function poseBlockReason(){
  if(!fresh)return 'poseWaiting';
  if(calibrationBusy())return 'poseCalBusy';
  if(!['calibrate','shadow','off'].includes(robotStatus?.mode)||calibrationHolding())return 'poseNeedUnload';
  if(!robotStatus.full_robot_ready)return 'poseFeedback';
  if(robotStatus.battery?.low)return 'poseLowBattery';
  return '';
}

function renderStatus(id,message,state=''){
  const el=$(id);
  el.hidden=!message;
  el.dataset.state=state;
  if(el.textContent!==message)el.textContent=message;
}
const IMU_VIDEO_SEGMENTS={
  preview:{start:0,end:9.0,loopStart:0,loop:true},
  step1:{start:0,end:1.95,loopStart:0,loop:true},
  pitch_tilt:{start:2.0,end:6.45,loopStart:3.0,loop:true},
  pitch_hold:{start:6.5,end:7.95,loopStart:6.5,loop:true},
  done:{start:8.5,end:8.5,loopStart:8.5,loop:false}
};
let imuVideoMode='preview', imuVideoLang='';
const imuVideoSrc=()=>`imu-calibration-guide-${language==='zh'?'zh':'en'}.mp4`;

function applyImuVideoSegment(forceSeek=false){
  const video=$('imu-guide-video');
  if(!video)return;
  const seg=IMU_VIDEO_SEGMENTS[imuVideoMode]||IMU_VIDEO_SEGMENTS.preview;
  video.dataset.syncMode=imuVideoMode;
  if(video.readyState>=1){
    if(forceSeek||video.currentTime<seg.start||video.currentTime>seg.end){
      try{video.currentTime=seg.start;}catch{}
    }
    if(seg.loop){
      if(video.paused)video.play().catch(()=>{});
    }else if(!video.paused){
      video.pause();
    }
  }
}
function setImuVideoMode(next){
  if(next===imuVideoMode)return;
  imuVideoMode=next;
  applyImuVideoSegment(true);
}
function syncImuVideoSource(){
  const video=$('imu-guide-video');
  if(!video)return;
  const wantLang=language==='zh'?'zh':'en';
  if(imuVideoLang===wantLang)return;
  imuVideoLang=wantLang;
  const nextSrc=imuVideoSrc();
  if(video.getAttribute('src')!==nextSrc){
    video.setAttribute('src',nextSrc);
    try{video.load();}catch{}
  }
  applyImuVideoSegment(true);
}
function enforceImuVideoBounds(){
  const video=$('imu-guide-video');
  if(!video||video.readyState<1)return;
  const seg=IMU_VIDEO_SEGMENTS[imuVideoMode]||IMU_VIDEO_SEGMENTS.preview;
  if(!seg.loop){
    if(Math.abs(video.currentTime-seg.start)>0.15){
      try{video.currentTime=seg.start;}catch{}
    }
    if(!video.paused)video.pause();
    return;
  }
  if(video.currentTime>=seg.end){
    try{video.currentTime=seg.loopStart;}catch{}
  }
}

function refreshImu(){
  const blocked=imuBlockReason();
  const sampling=fresh&&Boolean(imuState?.active);
  const phase=imuState?.phase||'';
  const inPitch=sampling&&['pitch_wait_upright','pitch_tilt','pitch_hold'].includes(phase);
  const inStep1=sampling&&!inPitch;
  $('imu-start').disabled=Boolean(blocked)||imuBusy();
  $('imu-unload').hidden=blocked!=='imuUnloadFirst'&&blocked!=='imuEnterFirst';
  $('imu-video-figure')?.classList.toggle('cal-imu-step-active',sampling);
  const showProgress=sampling&&(phase==='sampling'||phase==='pitch_hold');
  $('imu-progress').hidden=!showProgress;
  $('imu-progress').value=imuState?.progress??0;

  let nextVideoMode='preview';
  if(imuRequest||inStep1||phase==='pitch_wait_upright')nextVideoMode='step1';
  else if(phase==='pitch_tilt')nextVideoMode='pitch_tilt';
  else if(phase==='pitch_hold')nextVideoMode='pitch_hold';
  else if(!blocked&&imuState?.calibrated&&imuState?.pitch_calibrated&&!imuState?.cod_needed&&imuState?.state==='saved')nextVideoMode='done';
  setImuVideoMode(nextVideoMode);

  let message=t(blocked||'imuReady'), tone='';
  const deg=Math.round(Number(imuState?.pitch_deg)||0);
  if(imuRequest)message=t('imuStarting');
  else if(sampling){
    if(phase==='cod')message=t('imuCod');
    else if(phase==='settling')message=t('imuSettling');
    else if(phase==='pitch_wait_upright')message=t('imuPitchWaitUpright',{deg});
    else if(phase==='pitch_tilt')message=t('imuPitchTilt',{deg});
    else if(phase==='pitch_hold')message=t('imuPitchHold',{deg,percent:Math.round($('imu-progress').value*100)});
    else message=t('imuSampling',{percent:Math.round($('imu-progress').value*100)});
    if(imuState.retry&&inStep1)message=t('imuRetry',imuState)+' '+message;
  }
  else if(fresh&&imuState?.state==='cancelled')message=t('imuCancelled');
  else if((!blocked||blocked==='imuNoFeedback')&&(imuError||imuState?.state==='error')){
    const failure=imuState?.message?.replace(/^Previous calibration kept\. /,'');
    message=imuError?errorText(imuError):failure?errorText(new Error(failure)):t('imuFailed');
    if(!imuError&&imuState?.step===2&&imuState?.step1_saved)message+=' '+t('imuStep1KeptRetryPitch');
    else if(!imuError&&imuState?.calibrated)message+=' '+t('imuPreviousKept');
    tone='error';
  }else if(!blocked&&imuState?.calibrated){
    if(imuState.cod_needed){
      message=t(imuState.cod_reason==='board_changed'?'imuCodBoardChanged':'imuCodNeeded');
    }else if(imuState.pitch_calibrated&&Number.isFinite(imuState.gyro_scale?.[1])){
      message=t('imuSavedWithPitch',{scale:imuState.gyro_scale[1].toFixed(2)});
      tone='saved';
    }else{
      message=t('imuSaved');
      tone='saved';
    }
  }
  renderStatus('imu-status',message,tone);
}
function refreshJoint(prefix,id){
  const blocked=jointBlockReason(id), index=MOTOR_IDS.indexOf(id);
  $(prefix+'-start').disabled=Boolean(blocked);
  $(prefix+'-unload').hidden=active&&!calibrationHolding();
  const validPos=!Array.isArray(robotStatus?.servo_ids)||robotStatus.servo_ids.includes(id);
  const value=jointOnline(id)&&validPos?robotStatus.raw_pos?.[index]:null;
  $(prefix+'-encoder').textContent=Number.isFinite(value)?t('encoder',{value}):'';
  const status=prefix+'-status';
  if(centeringId===id&&active)renderStatus(status,t('jointWorking',{id}));
  else if(jointNotice?.id===id&&jointNotice.error&&(!blocked||blocked==='jointSaved'))renderStatus(status,errorText(jointNotice.error),'error');
  else renderStatus(status,blocked?t(blocked,{id}):'',blocked==='jointSaved'?'saved':'');
}
const POSE_TILT_WARN_DEG=6.0;
function formatSignedDeg(value){
  const rounded=Math.round(value*10)/10;
  return `${rounded>=0?'+':''}${rounded.toFixed(1)}°`;
}
function refreshPose(){
  const blocked=poseBlockReason();
  const holding=posePreview&&fresh&&robotStatus?.full_robot_ready&&servosEnabled();
  $('pose-start').disabled=Boolean(blocked)||posePreview;
  let message='';
  if(poseRequest)message=t('poseStarting');
  else if(posePreview)message=t(!fresh||!robotStatus?.full_robot_ready?'poseWaiting':holding?'poseHolding':'poseStarting');
  else if(poseNotice)message=poseNotice.error?errorText(poseNotice.error):t(poseNotice.key);
  else if(blocked)message=t(blocked);
  const failed=Boolean(poseNotice?.error||poseNotice?.key==='poseArmFailed');
  renderStatus('pose-status',message,holding?'saved':failed?'error':'');
  const grav=holding&&Array.isArray(robotStatus?.gravity)&&robotStatus.gravity.length===3?robotStatus.gravity:null;
  if(grav&&grav.every(Number.isFinite)&&Math.hypot(grav[0],grav[1],grav[2])>0.5){
    const pitchDeg=Math.atan2(grav[0],-grav[2])*180/Math.PI;
    const rollDeg=Math.atan2(-grav[1],-grav[2])*180/Math.PI;
    const over=Math.abs(pitchDeg)>POSE_TILT_WARN_DEG||Math.abs(rollDeg)>POSE_TILT_WARN_DEG;
    renderStatus('pose-tilt',t(over?'poseTiltWarn':'poseTiltOk',{
      pitch:formatSignedDeg(pitchDeg),roll:formatSignedDeg(rollDeg)
    }),over?'warn':'saved');
  }else{
    renderStatus('pose-tilt','');
  }
}
function refresh(){
  refreshImu();
  refreshJoint('neck',30);
  if(guide&&!$('single-panel').hidden){
    refreshJoint('single',selectedId);
    $('single-id').disabled=centeringId!==null;
    if(isSingleMode()){
      const doneCount=MOTOR_IDS.filter(isServoCalibrated).length;
      const progressText=t('singleProgress',{done:doneCount,total:MOTOR_COUNT});
      if($('single-progress').textContent!==progressText)$('single-progress').textContent=progressText;
      for(const option of $('single-id').options){
        const id=Number(option.value);
        const zone=guide.zones.find(g=>g.ids.includes(id));
        if(!zone)continue;
        const nextLabel=(isServoCalibrated(id)?'✓ ':'')+'ID '+id+' · '+zone.title[language]+' · '+guide.joints[id].name[language];
        if(option.textContent!==nextLabel)option.textContent=nextLabel;
      }
    }
  }
  refreshPose();
  const tabBusy=calibrationBusy();
  document.querySelectorAll('[data-servo-tab]').forEach(btn=>{btn.disabled=tabBusy;});
  const blocked=unifiedBlockReason();
  $('complete-calibration').disabled=Boolean(blocked);
  $('unified-unload').hidden=active&&!calibrationHolding();
  const missing=blocked==='unifiedAllOnline'&&robotStatus.motors?.length===MOTOR_COUNT
    ?robotStatus.motors.filter((_,i)=>!(presentMask&(1<<i))):[];
  let unifiedText=missing.length?t('unifiedWaitingIds',{ids:missing.join(language==='zh'?'、':', ')}):blocked?t(blocked):'';
  if(unifiedNotice)unifiedText=unifiedNotice.error?errorText(unifiedNotice.error):t(unifiedNotice.key,unifiedNotice.values);
  renderStatus('unified-status',unifiedText,unifiedNotice?.error?'error':unifiedNotice?.key==='unifiedSaved'?'saved':'');

  document.querySelectorAll('[data-action=unload]').forEach(btn=>{btn.disabled=calibrationBusy();});
}
function renderAll(){
  document.title=t(isBdProfile()?'docTitleBd':'docTitle');
  $('title').textContent=t('title');
  document.querySelectorAll('[data-label]').forEach(el=>{el.textContent=t(el.dataset.label);});
  $('imu-video-button')?.setAttribute('aria-label',t('imuVideoOpen')+' · '+t('imuVideoCaption'));
  const hl=t('imuAutoFinishHighlight');
  $('imu-steps')?.replaceChildren(...list('imuSteps').map(step=>{
    const idx=hl?step.indexOf(hl):-1;
    if(idx<0)return h('li',{text:step});
    return h('li',{},step.slice(0,idx),h('strong',{class:'cal-imu-highlight',text:hl}),step.slice(idx+hl.length));
  }));
  syncImuVideoSource();
  const neckSrc='cal-30-real-'+language+'.webp';
  $('neck-photo').src=neckSrc;
  $('neck-photo').alt=t('neckPhoto');
  $('neck-photo-button')?.setAttribute('data-picture',neckSrc);
  $('finish-faq-link')?.setAttribute('href',t('finishFaqUrl'));
  $('picture-close').textContent=t('pictureClose');
  $('picture-dialog').setAttribute('aria-label',t('pictureOpen'));
  applyProfileLayout();
  renderUnified();
  renderDefaultPosePhotos();
  renderSingleGuide();
  renderMessage();
  refresh();
}

async function calibrateUnified(){
  if(unifiedBlockReason())return;
  const revision=++epoch;
  unifiedBusy=true;jointNotice=null;
  unifiedNotice={key:'unifiedWorking'};
  refresh();
  try{
    // Allow both stages and up to three board-side retries to finish.
    const result=await post('cal/sitting',{},20000);
    if(revision!==epoch||!active)return;
    if(result.ok!==true||result.positions?.length!==MOTOR_COUNT)throw new Error(t('invalidReply'));
    unifiedNotice={key:'unifiedSaved'};
  }catch(error){
    if(revision===epoch)unifiedNotice={error};
  }finally{if(revision===epoch)epoch++;unifiedBusy=false;refresh();}
}
async function calibrateJoint(id){
  if(jointBlockReason(id))return;
  const index=MOTOR_IDS.indexOf(id);
  const revision=++epoch;
  centeringId=id;jointNotice=null;
  refresh();
  try{
    const result=await post('cal/center',{index});
    if(revision!==epoch||!active)return;
    if(result.ok!==true||result.index!==index||result.id!==id)throw new Error(t('invalidReply'));
    held[index]=true;
    sessionCalibrated.add(id);
    setNote('centerWritten',{id});
  }catch(error){if(revision===epoch)jointNotice={id,error};}
  finally{if(revision===epoch)epoch++;centeringId=null;refresh();}
}
async function startImu(){
  if(imuBusy()||imuBlockReason())return;
  const revision=++epoch;
  imuError=null;
  imuRequest=post('imu-calibration',{action:'start',two_step:true});
  refresh();
  try{
    const result=await imuRequest;
    if(revision===epoch)imuState=result;
  }catch(error){if(revision===epoch)imuError=error;}
  finally{if(revision===epoch)epoch++;imuRequest=null;refresh();}
}
async function enter(){
  if(calibrationBusy())return;
  const revision=++epoch;
  sessionBusy=true;fresh=false;active=false;
  jointNotice=null;
  enterRequest=post('cal/enter');
  setNote('entering');
  refresh();
  try{
    await enterRequest;
    if(revision!==epoch)return;
    active=true;
    posePreview=false;
    poseNotice=null;
    held.fill(false);
    imuError=null;
  }catch(error){if(revision===epoch)showError(error);}
  finally{enterRequest=null;if(revision===epoch)sessionBusy=false;refresh();}
}
async function startDefaultPose(){
  if(posePreview||poseBlockReason())return;
  const revision=++epoch;
  sessionBusy=true;
  poseNotice=null;
  poseRequest=post('cal/default-pose');
  refresh();
  try{
    const result=await poseRequest;
    if(revision!==epoch)return;
    if(result.mode!=='hold')throw new Error(t('requestFailed'));
    posePreview=true;active=false;fresh=false;
    held.fill(false);
    setNote('poseStarting');
  }catch(error){if(revision===epoch)poseNotice={error};}
  finally{poseRequest=null;if(revision===epoch)sessionBusy=false;refresh();}
}
async function exit(){
  const revision=++epoch;
  sessionBusy=true;active=false;fresh=false;
  jointNotice=null;
  if(unifiedBusy)unifiedNotice=null;
  refresh();
  try{
    // Send the release after any pending request to enter, start IMU, or arm the pose.
    if(enterRequest)await enterRequest.catch(()=>{});
    if(imuRequest)await imuRequest.catch(()=>{});
    if(poseRequest)await poseRequest.catch(()=>{});
    if(revision!==epoch)return;
    await post('cal/exit');
    if(revision!==epoch)return;
    held.fill(false);
    imuState=null;imuError=null;posePreview=false;poseNotice=null;
    setNote('closed');
  }catch(error){if(revision===epoch)showError(error);}
  finally{if(revision===epoch)sessionBusy=false;refresh();}
}

document.addEventListener('click',event=>{
  const button=event.target.closest('button');
  if(!button||button.disabled)return;
  if(button.dataset.picture){
    const image=$('picture-image'), dlgVid=$('dialog-video');
    if(dlgVid){dlgVid.pause();dlgVid.hidden=true;}
    image.hidden=false;
    image.src=button.dataset.picture;
    image.alt=button.querySelector('img')?.alt||t('pictureOpen');
    $('picture-dialog').showModal();
  }else if(button.dataset.video){
    const image=$('picture-image'), dlgVid=$('dialog-video');
    image.hidden=true;
    if(dlgVid){
      dlgVid.hidden=false;
      const src=imuVideoSrc();
      if(dlgVid.getAttribute('src')!==src){dlgVid.setAttribute('src',src);try{dlgVid.load();}catch{}}
      try{dlgVid.currentTime=0;}catch{}
      dlgVid.play().catch(()=>{});
    }
    $('picture-dialog').showModal();
  }else if(button.dataset.action==='unload')enter();
  else if(button.dataset.action==='exit')exit();
});
$('exit').onclick=exit;
$('complete-calibration').onclick=calibrateUnified;
$('neck-start').onclick=()=>calibrateJoint(30);
$('cal-tab-quick').onclick=()=>setServoMode('quick',{persist:true});
$('cal-tab-single').onclick=()=>setServoMode('single',{persist:true});
$('single-toggle').onclick=()=>setServoMode('single',{persist:true,focus:true});
$('single-id').onchange=()=>{
  userSelectedJoint=true;
  selectedId=Number($('single-id').value);
  renderSinglePictures();
  refresh();
};
$('single-start').onclick=()=>{
  if(guide&&!$('single-panel').hidden){
    if(!isBdProfile())saveServoMode('single');
    calibrateJoint(selectedId);
  }
};
$('imu-start').onclick=startImu;
$('imu-guide-video')?.addEventListener('loadedmetadata',()=>applyImuVideoSegment(true));
$('imu-guide-video')?.addEventListener('timeupdate',enforceImuVideoBounds);
$('pose-start').onclick=startDefaultPose;
function updateLanguage(){language=panelLanguage();renderAll();}
$('language').addEventListener('click',updateLanguage);
function closeMediaDialog(){
  const dlgVid=$('dialog-video');
  if(dlgVid){dlgVid.pause();dlgVid.hidden=true;}
  $('picture-image').hidden=false;
  $('picture-dialog').close();
}
$('picture-close').onclick=closeMediaDialog;
$('picture-dialog').onclick=event=>{if(event.target===$('picture-dialog'))closeMediaDialog();};
$('picture-dialog').addEventListener('close',()=>{const dlgVid=$('dialog-video');if(dlgVid)dlgVid.pause();});
window.addEventListener('languagechange',updateLanguage);
window.addEventListener('duck-profilesync',e=>setProfile(e.detail?.id||window.DuckProfile?.current));
window.addEventListener('duck-profilechange',e=>setProfile(e.detail?.id||window.DuckProfile?.current));
window.DuckCalibrationProfileHook={
  canSwitch:()=>!calibrationBusy(),
  beforeSwitch:async()=>{if(active||posePreview||sessionBusy)await exit();},
  afterSwitch:async()=>{if(!document.hidden)await enter();}
};
window.addEventListener('pagehide',()=>navigator.sendBeacon('/api/cal/exit',new Blob(['{}'],{type:'application/json'})));
document.addEventListener('visibilitychange',()=>{if(document.hidden&&(active||sessionBusy||posePreview))exit();});

setInterval(async()=>{
  if(statusBusy||sessionBusy||document.hidden)return;
  const revision=epoch;
  statusBusy=true;
  try{
    let poseEnded=false;
    if(posePreview){
      await post('cal/heartbeat',{default_pose:true}).catch(error=>{
        poseEnded=error.message==='Default pose test has ended.';
      });
    }else if(active)await post('cal/heartbeat').catch(()=>{});
    const s=await readJSON('/api/status');
    if(revision!==epoch||sessionBusy)return;
    window.DuckProfile?.syncFromStatus(s);
    if(s.robot_profile?.id)setProfile(s.robot_profile.id);
    const wasActive=active;
    robotStatus=s;
    active=s.mode==='calibrate';
    if(active&&unifiedBusy&&s.sitting_calibration?.retry>0){
      unifiedNotice={key:'unifiedRetry',values:s.sitting_calibration};
    }
    presentMask=s.raw_mask||0;
    held=s.cal_done||Array(MOTOR_COUNT).fill(false);
    held.forEach((v,i)=>{if(v)sessionCalibrated.add(MOTOR_IDS[i]);});
    imuState=s.imu_calibration||null;
    fresh=true;
    if(note.key==='entering'&&feedbackReady()&&active&&s.mcu_calibrating&&!calibrationHolding())setNote(isBdProfile()?'bdUnloaded':'unloaded');
    if(note.key==='connectionLost')setNote('feedbackRestored');
    if(wasActive&&!active&&!unifiedBusy)setNote('closed');
    if(posePreview&&(poseEnded||s.mode!=='hold')){
      posePreview=false;
      poseNotice={key:s.arm_failed?'poseArmFailed':'poseEnded'};
      setNote(poseNotice.key);
    }else if(posePreview&&servosEnabled()&&s.full_robot_ready&&note.key!=='poseHolding'){
      setNote('poseHolding');
    }
    if(s.last_error)showError(new Error(s.last_error));
    refresh();
  }catch(error){
    if(revision===epoch){fresh=false;presentMask=0;setNote('connectionLost');refresh();}
  }finally{statusBusy=false;}
},250);

renderAll();
if(!document.hidden)enter();
