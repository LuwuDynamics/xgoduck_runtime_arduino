# 两步 IMU 标定 / Two-step IMU calibration

在 `http://<板子IP>:9527/calibrate.html` 打开 **IMU 标定**。先扶稳小鸭，确认舵机已卸力。建议从 0.3.11 升级后重新标定一次。

1. **竖直静置**。如图让电池接口朝上，板子下边缘贴住水平桌面。点击 **标定 IMU**，保持静止约 3 秒。按页面提示等待第 1 步保存，期间若自动重试，请继续保持静止。
2. **向前趴平**。看到第 2 步提示后，按视频平稳向前倾约 90°，避免侧歪或转向。保持不动约 1 秒，直到页面确认已保存两步标定并显示俯仰灵敏度系数。

若第 2 步未完成，第 1 步的结果会保留。扶直小鸭后再次点击 **标定 IMU**，从第 1 步重新开始。

Open **IMU calibration** at `http://<board-ip>:9527/calibrate.html`. Support the robot and unload all servos. We recommend recalibrating after upgrading from 0.3.11.

1. **Hold the robot upright.** Point the battery connector up and rest the lower edge of the board on a level table. Click **Calibrate IMU** and hold still for about 3 seconds. Wait for step 1 to save, including any automatic retries.
2. **Tilt the robot forward.** When prompted, follow the video and smoothly tilt forward about 90° without rolling or turning sideways. Hold still for about 1 second until the page confirms both steps and shows the pitch correction factor.

If step 2 fails, step 1 remains saved. Hold the robot upright and click **Calibrate IMU** again to repeat both steps.

<img src="../assets/imu-calibration-pose.png" alt="IMU calibration posture with the battery connector pointing up" width="420">

第 1 步每次先静置 0.5 秒，再采集 1.5 秒，至少需要 90 个不同的 IMU 样本。如果这段读数有晃动或尖峰，程序会丢弃整段，最多自动重试 10 次。页面显示当前重试次数。方向偏离竖直超过 45°、读数中断或陀螺仪零偏超限时会直接提示原因。只有整段合格才会替换上次的标定。保持页面在前台，点击 **退出** 可取消。

加速度采用固定偏移 `[0, 0, -9.8] - mean(raw_acc)`，单位 m/s²。陀螺仪读数先减去同一段静止采样的平均值，第 2 步再校准俯仰轴（Y 轴）灵敏度。偏移直接用于滤波、策略观测和跌倒恢复。接口 `/api/status` 中的 `acc`、`gyro` 是原始读数，`acc_corrected`、`gyro_corrected` 是修正后读数。

AI 版将版本 2 记录保存在 App 的 `data/imu-calibration.json`。保存后立即生效，重启时自动加载。每次保存时，前一次记录写入 `imu-calibration.previous.json`。旧版旋转记录需用网页重标。更换板子或调整安装方向后重新标定。

Each attempt at step 1 allows 0.5 seconds to settle and collects at least 90 distinct IMU samples over 1.5 seconds. If movement or a spike exceeds a limit, the App discards that window and automatically retries up to 10 times. The page shows the retry count. A tilt beyond 45° from upright, interrupted readings or excessive gyro bias ends the run with a specific message. Only a passing window replaces the previous calibration. Keep the page in the foreground and click **Exit** to cancel.

Accelerometer correction adds the fixed offset `[0, 0, -9.8] - mean(raw_acc)` in m/s². Gyro correction subtracts the stationary mean and applies the step 2 sensitivity factor to the pitch axis (Y). Use `acc_corrected` and `gyro_corrected` in `/api/status` to check the result. The raw readings are available as `acc` and `gyro`.

The AI App saves version 2 records in `data/imu-calibration.json`, applies them immediately and reloads them on restart. Each save backs up the preceding record as `imu-calibration.previous.json`. Recalibrate after upgrading from a rotation-based record, changing the board or changing its mounting orientation.
