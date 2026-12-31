# XGO Duck AI 更新记录 / Changelog

## 0.3.12 · 2026-12-31

### 中文

- 更新 XGO-Duck 行走模型，Duck 和 BD 均换用新版左右脚踢球模型，踢球时长调整为 0.6 秒。
- IMU 标定新增俯仰灵敏度校准和视频引导，**建议升级后重新标定 IMU。**
- Duck 可选快速标定或精准单舵机标定，新增 15 个舵机实拍图和默认姿势三视图。
- Duck 驾驶舱新增倒立和退出按钮，驾驶舱和 9527 控制页均可查看新版本并前往升级。
- 安装时自动补齐缺失的 SSH 主机密钥，SSH 开启失败时提示并继续安装。

### English

- Updated walking for XGO-Duck and both kick models for Duck and BD. Each kick lasts 0.6 seconds.
- Added pitch sensitivity correction and video guidance to IMU calibration. **Recalibrate the IMU after upgrading.**
- Duck now offers quick and precision single-servo calibration. Added photos for all 15 servos and three views of the default pose.
- Duck can enter and exit a headstand from the cockpit. The cockpit and port 9527 control page show update notices and link to the installer.
- The installer generates SSH host keys when none exist and continues with a warning if SSH cannot start.

## 0.3.11 · 2026-12-27

### 中文

- 更新行走、起身和轮滑模型，新增倒立和轮滑起身。
- 新增芯片级陀螺仪灵敏度修正，**建议重新标定 IMU。**
- 新增 XGO-BD 机型、配套标定和语音延迟诊断。
- 默认姿态软启动，IMU 自动恢复，修复串口死锁。
- 手柄可自动重连并接管，蓝牙配网广播常开。

### English

- Updated walking, get-up and skating models. Added headstands and recovery on skates.
- Added on-chip gyro sensitivity correction. **We recommend recalibrating the IMU after upgrading.**
- Added XGO-BD support, calibration and voice latency diagnostics.
- Added default pose soft start and IMU recovery. Fixed a serial deadlock.
- Gamepads can reconnect and take control. Bluetooth setup stays on.

## 0.3.10 · 2026-12-08

### 中文

- 更新起身、前滚翻和坐下起立模型。前滚翻和起立会结合姿态与关节反馈判断动作是否完成。
- 调整 IMU 初始化和采样，启用同步采样及约 24 Hz 低通滤波，加速度量程扩展到 ±8 g。保留对旧版 ±2 g 数据的兼容。
- 开机后按正常顺序滚动显示 IP 地址一分钟，随后以低亮度常显横向电池图标。电压连续 10 秒不高于 6.9 V 时提醒充电，连续 5 秒不高于 6.6 V 时触发低压保护。
- 短时电流偏高和偶发编码器异常可在「在线舵机」旁展开查看 ID。持续或反复出现的编码器异常会在顶部提示。舵机改号时自动记录中位，也可单独设置中位。
- 优化「小鸭小鸭」和「Hey Ducky」唤醒、本地回声消除和语音打断，缩短对话播放前的缓冲时间。更新蓝牙手柄适配和手机驾驶舱的手柄入口。

### English

- Updated the get-up, forward roll and sit-to-stand models. Roll and standing transitions now use posture and joint feedback to determine when the motion is complete.
- Updated IMU startup and synchronized sampling, with a roughly 24 Hz low-pass filter and an accelerometer range of ±8 g. Older ±2 g reports remain supported.
- The display scrolls the IP address in reading order for one minute, then shows a dim horizontal battery icon. Duck reminds you to charge after 10 seconds at or below 6.9 V. Low-voltage protection activates after 5 seconds at or below 6.6 V.
- Expand the notice beside Servos online to see IDs for brief high-current or encoder events. Persistent or recurring encoder faults appear at the top. Changing an ID also saves the current position as the midpoint, which can still be set separately.
- Improved wake-word detection, local echo cancellation and voice interruption. Reduced audio buffering before replies, updated Bluetooth gamepad support and added gamepad controls in the mobile cockpit.

<details>
<summary>语音和电量显示细节 / Voice and battery display details</summary>

- 唤醒词推理引擎（`小鸭小鸭` / `Hey Ducky`）切换为零依赖纯 C ARMv8 NEON + INT8 `W8A8` 实现，配合 80 ms 增量 FFT 梅尔频谱（保留 15/16 滑动 embedding 复用与渐进式预热），单窗推理耗时由约 57 ms（71.6% 单核）降至约 20 ms（24.5% 单核），语音主进程运行期完全脱离 `onnxruntime`；其他旧 `.onnx` 模型保留自动回退兼容。播报期唤醒流始终使用未经过 AEC 的原始麦克风音频（避免连续播歌/双讲时神经回声重合成抹掉唤醒词特征），`xiaoya` 播报期与待机阈值统一为 `0.50`。
- 端侧回声消除切换为零依赖纯 C ARMv8 NEON DTLN-AEC 128（`W8A8` 量化权重 + 4 kHz GCC-PHAT 延迟自动锁定、40 ms 因果超前对齐、20 ms 子块能量保护与静音拖尾旁路），本地自动打断（`enable_aec`）改为默认开启，打断模式下默认启用播报 AEC 余量 `aec_output_headroom_db = 12 dB`（按音量渐进保护：`volume ≤ 30` 保持 `0 dB` 不衰减，`30 → 100` 线性渐进至 `12 dB` 防止高音量削波）；初始参考延迟设为 600 ms，参考读游标严格按 1:1 步进并以残差误差做 GCC-PHAT 追踪（打断 `abort/start` 后暂停静音期 GCC-PHAT 更新并采用滚动中位数平滑重锚，提高首次锁定门限至 `PSR ≥ 13` 拦截弱伪峰，仅对非因果 `+60 ms` 或超大幅 `-160 ms` 失配重置 LSTM 以保护双讲首字清晰度，延迟搜索限制在 456–1000 ms 且要求对齐参考段有真实能量），彻底消除 USB/PortAudio 180–350 ms 回调突发引起的 ±60 ms 延迟横跳与参考流撕裂，同时消除打断清空期间的幽灵 PLC 填充。非打断模式（`enable_aec = false`）全程跳过 DTLN-AEC 并保留满音量播报（无 `-12 dB` 余量衰减），仅由本地唤醒词打断播放。
- 聊天网络预缓冲从 1000 ms（17 帧）下调至 360 ms（6 帧），明显加快首字出声（保留 500 ms 声卡输出缓冲防欠载）；打断停播增加 30 ms USB 回收间隙，并新增 2.5 s 声卡输出流卡死看门狗，遇到 ALSA `hw_ptr` 停滞时自动触发内核释放并由守护进程拉起语音子进程自愈（不影响 50 Hz 运控）。
- 加固 AI 语音交互状态机与端侧音视频并发稳定性：新增 `SPEAKING` 15 秒无音频看门狗（规避云端 TTS 异常未发 `tts:stop` 时假死 60 秒，且兼容播放中与 MCP 慢工具调用）；UDP 通道 60 秒空闲失效时主动关闭并回调恢复待机；`enable_aec` 开关改为在线热生效不再重建聊天会话与重连 MQTT；DTLN-AEC GCC-PHAT 延迟估计增加代际锁防止打断清空时旧延迟回写；全双工语音打断保留 DTLN-AEC 尾部参考历史防止 360–560 ms 残余回声漏传 ASR；输出流 `abort/start` 增加异常保护；共享麦克风播放本地鸭叫时仅暂停喂流不再重启唤醒线程（消除 2 秒唤醒盲区），并补全纯播歌/状态切换时的 `/api/voice/status` 同步与并发 `start_chat` 唤醒防误恢复。
- Switched `xiaoya` and `hey_ducky` wake-word inference to a zero-dependency pure-C ARMv8 NEON INT8 (`W8A8`) engine with 80 ms incremental FFT mel spectrograms and progressive embedding cache warmup, cutting steady-state inference from ~57 ms (71.6% single core) to ~20 ms (24.5% single core) and eliminating `onnxruntime` imports in the voice process while retaining automatic ONNX fallback for legacy models. Playback wake detection always taps raw pre-AEC microphone audio so neural double-talk resynthesis cannot suppress the wake word during continuous music/TTS, with `xiaoya` playback and idle thresholds aligned at `0.50`.
- Switched local AEC to a zero-dependency pure-C ARMv8 NEON DTLN-AEC 128 engine (`W8A8` weights, 4 kHz GCC-PHAT burst-invariant residual delay tracking over a steady 1:1 reference cursor with 40 ms causal lead, 20 ms sub-block anti-blowup guard, ghost-PLC abort suppression, and silence-hangover bypass), enabled local barge-in (`enable_aec`) by default, raised default `aec_output_headroom_db` to `12 dB` (`knee_volume = 30`, active in barge-in mode only), and tuned the initial reference delay prior to 600 ms with burst-smoothed post-interrupt re-anchoring, post-abort GCC-PHAT holdoff, weak-PSR (`< 13.0`) lock rejection, causal-slide LSTM preservation (avoiding double-talk speech dips on normal negative corrections), and 456–1000 ms active-reference-segment gating. Non-barge-in mode (`enable_aec = false`) bypasses DTLN-AEC end-to-end and keeps full playback volume without headroom attenuation while retaining local wake-word interruption.
- Reduced chat network prebuffering from 1000 ms (17 frames) to 360 ms (6 frames) for faster first-word playback while keeping 500 ms hardware output latency; added a 30 ms USB settle delay on interruption aborts and a 2.5 s output-stream stall watchdog that cleanly releases a wedged ALSA device via supervised voice restart without interrupting 50 Hz motion control.
- Hardened the AI voice interaction state machine and audio concurrency: added a 15 s silent-`SPEAKING` watchdog (auto-recovering when cloud TTS drops without `tts:stop`, while waiting for active audio and in-flight MCP tools); actively close idle-expired UDP audio channels so the app returns to `IDLE`; hot-apply `enable_aec` toggles without restarting the chat session; added generation-guarded locking between `LocalAEC.clear()` and GCC-PHAT delay checks; preserved DTLN-AEC echo tail references across full-duplex server barge-ins; wrapped `output_stream.abort()/start()` in exception guards; paused shared-capture wake feeding during local duck calls instead of restarting the wake thread; and synced `/api/voice/status` on state transitions while preventing concurrent `start_chat()` from re-attaching idle wake audio.

- 开机点阵从 IP 地址的第一段开始显示，数字和分隔点每 150 毫秒向左移动一列，循环显示 1 分钟。随后常显正极朝右的横向电池图标，按两串 EVE INR18650-35V 的电压曲线估算电量，从左向右连续填充，最多十列。电压读数缺失时图标内显示横线。两种显示均使用约 30% 亮度。
- The startup LED matrix shows the first IPv4 octet first. Digits and dots move left one column every 150 ms for one minute. A horizontal battery icon with its positive terminal on the right then stays on and fills up to ten columns from left to right using the 2S EVE INR18650-35V voltage curve. A dash inside the icon indicates missing voltage. Both displays use about 30% brightness.

</details>

## 0.3.9

站立 IMU 标定的陀螺仪单轴零偏上限从 20 °/s 调整为 100 °/s，以支持静止读数偏高的板子。标定先检查采样波动，再检查零偏；检测到移动时会重新采样。

Standing IMU calibration now accepts a per-axis gyroscope bias of up to 100 °/s (previously 20 °/s). Calibration checks sample stability before evaluating bias and retries when movement is detected.

## 0.3.8

- 站立标定的陀螺仪合成标准差和峰值上限分别调整为 3.0 °/s 和 10.0 °/s。标定成功后，日志和标定文件记录加速度计与陀螺仪的三轴标准差、各轴峰值和合成峰值。
- Standing calibration now accepts gyroscope noise up to 3.0 °/s combined standard deviation and 10.0 °/s combined peak deviation. Successful calibrations log and save per-axis standard deviations, per-axis peaks and the combined peak for both sensors.

## 0.3.7

### 简体中文

#### 轮滑、行走与起身

- 优化轮滑起步和停车。前后滑行时速度逐渐升高，松开摇杆后速度指令归零，轮滑模型继续维持平衡。系统根据腿部位置、关节速度和机身姿态判断是否已收稳，最多等待 2 秒。期间可重新推杆调整方向。驾驶舱与 9527 控制页使用相同的轮滑速度范围。
- 轮滑默认动作幅度为 0.6，腿部和头部动作滤波系数分别为 0.4 和 0.5。普通行走和轮滑沿用 0.3.6 的 ONNX 模型，本次更新了跌倒起身和坐站两个模型。
- 前后倾超过 55° 或左右侧倾超过 35°，持续 150 毫秒后开始起身。机身回到直立 15° 以内并保持 1 秒后恢复行走。从坐姿站起时沿用上一帧的动作历史，站起过程为 1.2 秒，腿部和头部滤波系数均为 0.2，动作倍率为 1.1。
- 左右脚踢球时长均为 0.4 秒，腿部和头部滤波系数均为 0.2，动作倍率为 1.0。

#### 舵机设置与标定

- 舵机设置新增可旋转的 3D 安装图。点选舵机 ID 会高亮对应关节，可在图下方启动「单舵机运动控制」，轻拖滑条，对照实机确认关节位置和运动方向。
- 修改 ID 时会把当前位置设为中位，开启电压保护和 2 A 过流保护，并写入 KP 5、KD 10。页面分别显示写入和回读结果，KP/KD 区域可直接查看、修改并重新读取保存值和运行值。
- 扫描通过读取 ID 寄存器确认舵机，单个地址最多尝试 10 次，减少串口回显和漏包造成的误判。停止扫描会保留已发现的 ID。若一个都没找到，可对照可放大的实拍图检查电池和接线。
- 统一标定后可单独校准 30 号颈部舵机。默认姿势与参考照片不符时，可从检查步骤进入舵机设置核对安装位置，也可展开「单舵机标定」，按实拍和中位图例逐个校准。在同一标定会话中，从 30 号切到 31 号时，已标好的关节可以继续保持。 [标定图解](calibration-guide.md)

#### 驾驶舱、语音与摄像头

- 驾驶舱新增「前向避障」开关，默认关闭，选择会保存到设备。开启后，前方障碍物过近时会限制前进。关闭后仍可查看 ToF 实时测距。 [前向避障](forward-avoidance.md)
- 驾驶舱顶部新增「控制调试中心」入口。控制、标定和舵机设置三页统一了导航和内容宽度。控制页说明了电压取自在线舵机供电读数的中间值，并提醒用户在用手机遥控前关闭电脑上的控制页，避免走走停停。
- 语音指令「打开补光灯」会先启动摄像头，等画面就绪再开灯。「关闭补光灯」可以单独执行，「关闭摄像头」会同时熄灯并结束预览。网页预览上限为每秒 15 帧，拍照保留完整 JPEG 帧。支持处理器调度的设备会在语音进程启动时降低其优先级，并尽量让唤醒词和语音处理使用独立于运动控制的 CPU 核心。 [摄像头说明](usb-camera.md)

#### 保护、诊断与安装

- 堵转保护结合关节角度、速度、持续告警时间和当前动作判断。轮滑中的短时过流只提示，持续热负载达到阈值时会尝试回到默认姿势，回位受阻时卸力。低压保护触发时，若姿态和反馈允许，会先尝试坐下再卸力。日志增加跌倒前的关节反馈、告警及卸力原因，方便排查突然倒地。
- Linux 与 STM32 使用 Arduino 可靠串口协议，握手后协商到 2 Mbaud。IMU 六轴读数连续 10 帧全零时，STM32 卸力并重新初始化传感器。连续 3 帧有效后恢复反馈，需重新发出起立或上力指令才能继续运动。
- 开机连上 Wi-Fi 后，UNO Q 点阵向右滚动显示完整 IPv4 地址，包括分隔点，30 秒后熄灭。运动前的硬件检查增加实拍图，标明 V1.1 及更早扩展板的绝缘位置和后部保护壳的固定方式。
- GitHub 和 ModelScope 均提供带版本号的 0.3.7 全量 ZIP 和预编译 ARD，可用配套 SHA-256 核对下载。首次安装或跨版本升级推荐全量包。升级或回退时，使用与目标 STM32 固件配套的 Router。 [安装与回退](deployment.md)

### English

#### Skating, walking and recovery

- Roller mode ramps up forward and reverse speed. Releasing the stick sets the velocity command to zero while the roller policy continues balancing. Duck uses leg angles, joint speeds and body attitude to check for a settled stance for up to 2 seconds. Moving the stick again resumes manual input. The cockpit and port 9527 controls use the same roller speed limits.
- Roller mode defaults to an action scale of 0.6, with smoothing coefficients of 0.4 for the legs and 0.5 for the head. The walk and roller ONNX models carry over from 0.3.6. This release updates the fall-recovery and sit/stand models.
- Duck starts getting up after pitch exceeds 55° or roll exceeds 35° for 150 ms. Walking resumes after Duck stays within 15° of upright for 1 second. Standing from sitting carries over the last seated action and runs for 1.2 seconds, with leg and head smoothing of 0.2 and an action scale of 1.1.
- Left and right kicks each last 0.4 seconds, with leg and head smoothing of 0.2 and an action scale of 1.0.

#### Servo setup and calibration

- Servo setup adds a rotatable 3D installation diagram. Select an ID to highlight its joint. Use the single-servo control below the diagram to move the joint slightly and check its location and direction on the robot.
- Changing an ID sets the current position as the center, enables voltage and 2 A overcurrent protection, and writes KP 5 and KD 10. The page reports which settings it could verify. The gain controls stay visible so you can edit the values and read back both saved and active gains.
- Scanning reads each servo’s ID register, with up to 10 attempts per address to handle missed replies and distinguish servos from serial echoes. Stopping a scan keeps the IDs already found. If the list is empty, a troubleshooting dialog includes an enlargeable battery and wiring photo.
- After calibrating all servos, you can center neck servo 30 separately. If the default pose differs from the reference photo, open Servo setup to verify installation or expand single-servo calibration for photos and center-position diagrams. Within the same session, servo 30 can keep holding its calibrated position while you center servo 31. [Calibration guide](calibration-guide.md)

#### Cockpit, voice and camera

- The cockpit adds a Forward avoidance switch. It defaults to off and remembers the selection across restarts. When enabled, a nearby obstacle limits forward motion. Live ToF distances remain available with the switch off. [Forward avoidance](forward-avoidance.md)
- The control and debugging center is accessible from the top of the cockpit. The control, calibration and servo setup pages share the same navigation and content width. The control page explains that voltage is the median of the reporting servos’ supply readings. It also reminds phone users to close the computer’s control page to avoid intermittent stops.
- Asking Duck to turn on the fill light starts the camera and waits for video before switching on the light. The light can be switched off independently. Asking Duck to close the camera turns off the light and ends the preview. The web preview is capped at 15 fps, while photos use the full JPEG frame. On supported systems the voice process starts at lower priority and is assigned to a subset of CPU cores to leave capacity for motion control. [Camera guide](usb-camera.md)

#### Protection, diagnostics and installation

- Stall detection considers joint position, speed, alarm duration and the current activity. Brief overcurrent during skating raises a warning. Sustained thermal load triggers an attempt to return to the default stance, with torque released if the joints cannot make progress. On low voltage, Duck attempts to sit before releasing torque when posture and feedback permit. Diagnostic logs include joint feedback leading up to a fall, servo alarms and the reason for torque release.
- Linux and STM32 use Arduino’s reliable serial protocol and negotiate 2 Mbaud after the handshake. After 10 consecutive all-zero IMU samples, STM32 releases torque and reinitializes the sensor. Three consecutive valid samples restore feedback. A fresh stand or arm command is required to resume motion.
- Once Wi-Fi connects at startup, the UNO Q LED matrix scrolls the complete IPv4 address, including the dots, to the right for 30 seconds. The pre-motion hardware check includes photos showing where to insulate expansion boards up to V1.1 and how to secure the rear cover.
- GitHub and ModelScope offer the versioned 0.3.7 full ZIP and precompiled ARD with matching SHA-256 files. Use the full ZIP for a first install or cross-version upgrade. Use the Router matched to the target STM32 firmware when upgrading or rolling back. [Deployment guide](deployment.md)

## 0.3.6

### 简体中文

#### 遥控与手柄

- 手机驾驶舱的横屏和竖屏布局都保留双摇杆。左杆控制前后和侧移，右杆转向。旋转手机会释放当前摇杆输入。驾驶页新增轮滑开关，小鸭在保持姿势模式下站稳时也能直接点「坐下」。
- 「视图」可选显示全部控件、只保留常用遥控或只看摄像头。小屏可单独打开 ToF 深度图和设备工具。支持补光的摄像头出图后，可在工具里开关补光灯并查看实际状态。
- 蓝牙手柄可单独绑定坐下、切换轮滑、左脚踢、右脚踢，以及七种鸭叫。「行走 / 起身」也能让坐着的小鸭站起来。已有按键映射会保留，手柄设置页随驾驶舱切换中英文。[手柄设置](gamepad.md)
- 驾驶舱和 9527 控制页在第一次发出遥控动作前提醒安装后部保护壳。确认后需要重新发出动作指令，两页在同一板子地址下共用确认记录。

#### 语音、联网与绑定

- 小鸭正在回答时，可以再次说「小鸭小鸭」或 “Hey Ducky” 打断。小鸭先停止本地播放并发出回应音，再收下一句话。唤醒与对话共用麦克风，首句缓存从回应音结束后开始，避免把唤醒词尾音或提示音传给语音服务。
- 连上 Wi-Fi 后，UNO Q 板载 LED 点阵显示 IP 地址的最后一段约一分钟。需要绑定时，小鸭可用中文或英文逐位播报完整地址三遍。配网页面也能正确显示中文 Wi-Fi 名称。

#### 标定与运动控制

- 标定页改为三个步骤。先按四张参考图摆位，在全部舵机在线、卸力后统一标定 15 个舵机（含 30 号颈部舵机），再标定 IMU，最后点「默认姿势」对照实拍检查。批量写入等待 STM32 确认，失败时只重试当前阶段。[标定图解](calibration-guide.md)
- 默认姿势检查在离开页面或切到后台时卸力，心跳中断后最多保持两秒。单舵机安装检查的「停止」可以打断仍在等待回复的角度调整，读回舵机扭矩已关闭后才显示停止成功。
- 运动控制允许单个舵机短暂漏回反馈，容差上限为 15 帧、150 毫秒。Bridge 可分别识别状态反馈中断和指令回执停滞。通信恢复时先确认 MCU 保留的目标，已经卸力的小鸭会保持卸力，移动需要重新发令。
- 驾驶舱分别显示实时电压和低电压运动保护状态。供电恢复后，电压读数恢复正常颜色，仍生效的运动锁定继续显示。

#### 安装与更新

- 发布包提供三种安装方式，均附 SHA-256 校验文件。全量 ZIP 为新板备齐运行镜像、系统依赖和上传工具。预编译 `.ard` 自带 STM32 固件和 Python 环境。App Lab 源码 ZIP 适合编辑源码并在板上编译。
- 预编译版启动前会校验 STM32 固件及其构建输入。固件缺失、损坏或输入有变更时，会尝试在板上重新构建。安装脚本也修复了原生音频库目录权限，普通 App 用户可以加载 `libopus`。
- 安装指南补充了已有安装的识别、同一台机器的标定与绑定数据迁移，以及整机重启后的自启动验收。首装时可先验收运动控制，语音待绑定或接上 USB 音频设备后再验收。中英文 README 都提供了官方 Wiki 入口。[部署指南](deployment.md)

### English

#### Remote control and gamepads

- Both portrait and landscape phone layouts keep the two joysticks on screen. The left stick drives and strafes, and the right stick turns. Rotating the phone releases the current input. The cockpit adds a Roller switch and lets Duck sit directly from Hold when upright.
- The View menu offers all controls, driving controls only, or a camera-only view. Small screens can open the ToF depth grid and device tools separately. Once a supported camera is streaming, the tools let you switch its light on or off and see the state reported by the camera.
- Gamepad buttons can now be assigned to Sit, Roller mode, left kick, right kick, and each of the seven duck calls. Walk / get up also stands Duck up from sitting. Existing bindings carry over, and the setup panel follows the cockpit language. [Gamepad setup](gamepad.md)
- The cockpit and port 9527 controls show a rear-cover reminder before the first driving action. After acknowledging it, issue the command again. Both pages share the acknowledgement when opened at the same board address.

#### Voice, Wi-Fi and binding

- Say “Hey Ducky” or “小鸭小鸭” again to interrupt a spoken reply. Duck stops local playback, plays its acknowledgement cue and listens for the next sentence. Wake detection and chat share one microphone. Buffering starts after the cue to keep the wake-word tail and cue out of the audio sent to the voice service.
- After Wi-Fi connects, the UNO Q LED matrix displays the last part of its IP address for about one minute. When binding is required, Duck can read the full address digit by digit three times in English or Chinese. Wi-Fi setup also displays Chinese network names correctly.

#### Calibration and motion control

- The calibration page guides you through three steps. Position Duck using four reference photos, calibrate all 15 unloaded servos together (including neck servo 30), then calibrate the IMU and check Default pose against a photo. Each servo write stage waits for STM32 confirmation. A failed stage is retried on its own. [Calibration guide](calibration-guide.md)
- The default-pose check releases torque when you leave or hide the page, or within two seconds if the heartbeat stops. In the single-servo installation check, Stop interrupts a pending angle request and reports success only after the servo confirms torque is off.
- Motion control tolerates brief gaps in one servo’s feedback, up to 15 frames and 150 ms. Bridge recovery distinguishes missing state feedback from stalled command acknowledgements. On reconnection it checks the MCU’s retained target. Duck stays unloaded if torque was released, and travel requires a fresh command.
- The cockpit reports live voltage separately from the low-voltage motion lock. When the supply recovers, the voltage readout returns to its normal color while any active motion lock stays visible.

#### Installation and updates

- All three packages have a matching SHA-256 checksum file. The full ZIP bundles the runtime image, system dependencies and upload tools for a new board. The precompiled `.ard` includes STM32 firmware and the Python environment. Use the App Lab source ZIP to edit the source and build on the board.
- The precompiled release checks its STM32 firmware and build inputs at startup. If the firmware is missing, damaged or out of date, it attempts a rebuild on the board. The installer also fixes native audio library directory permissions so the app user can load `libopus`.
- The installation guide covers identifying an existing installation, migrating calibration and binding data for the same Duck, and verifying autostart after a board reboot. On a first install, you can check motion control before binding a voice account or connecting USB audio. Both READMEs link to the official Wiki. [Deployment guide](deployment.md)

## 0.3.5

### 简体中文

- 9527 控制台新增自检。15 个舵机全部在线且卸力时核对运行 KP/KD，列出偏离 5 / 10 的舵机。IMU 在线时提示缺失或无效的标定记录。卸力后，过流保护已开启且读回的阈值大于 0、低于 1.6 A 时，列出对应舵机并建议设为 2 A。
- IMU 标定分别判断采样波动和陀螺仪零偏，避免将静止时的固定零偏误判为晃动。零偏过大时会单独提示。
- 舵机设置新增带关节图的单舵机安装检查，滑条可从起始位置调整 ±30°。连续 10 秒未调整目标角度、退出测试、断线或连续超过 10 帧没有位置反馈时自动卸力。
- 舵机设置可分别启用或禁用电压保护和过流保护，并逐台显示保护开关和已保存的过流阈值。电流输入框预填 2 A。
- 小鸭未保存服务区域时，联网后会根据账号绑定自动选区。国内有绑定时优先使用国内服务。已保存的区域或自定义服务优先。
- 驾驶舱入口改为「AI 语音交互绑定」。未选区且检测到摄像头时自动打开选区窗口。9527 顶部新增 GitHub 和 Wiki 链接，「走不稳？」帮助可完整收起。

### English

- The port 9527 control page checks live KP/KD when all 15 servos are online and unloaded, listing values that differ from 5 / 10. It flags missing or invalid calibration when the IMU is online. While unloaded, it recommends 2 A for servos with overcurrent protection enabled and a reported threshold above 0 A and below 1.6 A.
- IMU calibration checks motion and gyroscope bias separately so a steady bias can be calibrated while Duck is stationary. An excessive zero offset has its own message.
- Servo setup adds an illustrated single-joint test with ±30° travel from the starting position. It releases torque after 10 seconds without a new target angle, on exit or disconnect, or after more than 10 consecutive missing position feedback frames.
- Servo setup provides separate voltage and overcurrent protection switches and shows the saved protection settings and current threshold for each servo. The current input starts at 2 A.
- With no service region saved, Duck checks account bindings after connecting to Wi-Fi and gives priority to China when a binding exists there. A saved region or custom service takes precedence.
- The cockpit opens the AI binding region picker automatically when it detects a camera and the region is unset. The port 9527 header links to GitHub and the Wiki, and the walking-help panel collapses fully.

## 0.3.4

### 简体中文

- 按住手机遥控方向键时，小鸭可先起身，站稳后再移动。坐着也可以转头，语音可以直接下达动作指令。
- STM32 反馈短暂中断时，舵机保持上一组目标。反馈恢复且扭矩仍使能时，自动恢复原控制模式，移动需重新发令。
- 驾驶舱和 9527 控制台新增互跳入口和「走不稳？」帮助，可查看舵机安装、舵盘松动、标定和 KP/KD 检查步骤。标定页注明左右腿以机器人的视角为准。
- 驾驶舱新增音量入口，调节后自动保存，并对齐音频上传按钮。网页视频预览最高 15 帧/秒，拍照保留原始分辨率。
- 安装脚本使用两个编译任务。README 补充了 Cursor 代装验证记录。

### English

- Holding a direction on the phone remote can stand Duck up before it moves. Duck can turn its head while seated and accept voice motion commands directly.
- The servos hold their last targets during a brief STM32 feedback gap. When feedback returns and torque is still enabled, Duck resumes the previous control mode. Travel requires a fresh command.
- The cockpit and port 9527 control page link to each other and offer walking help for servo installation, loose servo horns, calibration, and KP/KD. The calibration page labels left and right from Duck's perspective.
- The cockpit adds a speaker volume shortcut, saves volume adjustments automatically, and aligns the audio upload button. Web video previews send up to 15 frames per second. Photos retain the original resolution.
- The installer uses two compile jobs. The README records a successful AI-assisted installation with Cursor.
