# XGO Duck AI 部署简表

[English](#english)

适用于运行官方 Debian 13 ARM64 的 Arduino UNO Q。

| 安装包 | 适合谁 | 下载和安装 |
| --- | --- | --- |
| 全量首装 ZIP（约 470 MB） | 新板或刚重刷系统 | [Release 附件](https://github.com/LuwuDynamics/xgoduck_runtime_arduino/releases/latest/download/xgoduck-ai-unoq-full.zip)。校验后用 SCP 传到 UNO Q，解压并以 `arduino` 用户按 `INSTALL.txt` 运行 `bash install.sh`。 |
| 预编译 `.ard`（约 80 MB） | 更新，或在已准备好运行环境的板子上首装 | [Release 附件](https://github.com/LuwuDynamics/xgoduck_runtime_arduino/releases/latest/download/xgoduck-ai-unoq.ard)。用 App Lab 0.11+ 或通过 SSH 用 `arduino-app-cli app install` 安装。板端 App CLI 和 daemon 需 0.14+。 |
| App Lab 源码 ZIP（约 35 MB） | 板端无法装 `.ard`，或需要编辑源码 | [现有 ZIP 链接](https://github.com/LuwuDynamics/xgoduck_runtime_arduino/raw/ai-chat-audio-video-tof/packages/xgoduck_ai.zip)。在 App Lab 导入后，板上准备依赖并编译 STM32。 |

全量包包含参考系统缺少的依赖、ARM64 Docker 镜像、Python 环境、STM32 固件及上传工具。脚本会配置 2 Mbps Router、开机自启并启动 App。包传到板上后，安装可在局域网内完成。绑定账号和云端语音需要互联网。`.ard` 和源码 ZIP 导入后按 README 第 4 步配置并启动。

全量包不会重刷系统。它固定安装到 `install.sh` 中的 `app_root`；换解压目录不会改变安装目标。0.3.12 的目标是 `/var/lib/arduino-app-cli/releases/xgoduck-ai-0-3-12-unoq`。已有目标目录只有在 `.xgoduck-full-install.sha256` 与当前包内 `.ard` 的 SHA-256 完全一致时才能复用。单独装过 `.ard` 没有该收据，同版本重新打包也会改变校验值。遇到冲突时保留已验证可用的安装；明确需要重装时，先保存应保留的数据、停止 App 和相关服务，再处理旧目录。不要伪造收据或覆盖原目录。[完整中英文安装说明](full-install.txt)

## 更新与回退

1. 扶稳小鸭并卸力，停止旧 App，记录默认 App 和安装目录，备份旧 App 及 `data/`。用新的 `.ard` 或源码 ZIP 安装到另一个目录。
2. 新旧 App 都停止时，迁移同一只鸭子的持久数据，包括 `data/imu-calibration.json`、舵机中位记录、`data/voice_config.json`、`data/voice-state/` 和手柄映射。保留文件权限及归属。跳过 `.cache/`、`data/native/` 和运行时 socket。历史软件零位按硬件中位迁移说明处理。 [标定迁移](ai-chat.md)
3. 在新目录按 README 第 4 步配置和启动。当前开发版的 Router 与 STM32 使用可靠协议，从 115200 握手后协商至 2 Mbaud。回退到旧版固定 2M 时，停止新 App，在旧目录恢复硬件支持和开机默认 App，并执行旧目录的 `sudo bash tools/router-2m.sh`，再启动旧 App。 [安装与启动](../README_CN.md#4-终端配置与启动)

若使用全量包迁回旧配置，安装器会自动启动新 App。安装结束后先运行 `arduino-app-cli app stop <新目录>`，再执行 `sudo systemctl stop xgoduck-ai-hardware.service`。按上面的文件范围迁回数据，保留权限、归属和新生成的 `data/native/`。核对完成后依次执行 `sudo systemctl start xgoduck-ai-hardware.service` 和 `arduino-app-cli app start --no-prepare <新目录>`，再验收。

## 安装验收

首次启动及依赖准备完成后，保持舵机卸力，执行一次 `sudo systemctl reboot`。重新连接 Wi-Fi SSH，等待网页/API 就绪，确认 boot ID 已改变、默认 App 自动运行且 `/api/version` 正确；已有配置和标定应保留。按实际接线检查 MCU、舵机、IMU 和可选 ToF。

首次未绑定账号、缺少 USB 音频或没有公网时，不要求语音在线，将对应配置记录为待完成项。语音进程崩溃或依赖错误仍需处理。只有已绑定、音频设备齐全且公网可用时，才验收语音云连接和音频就绪。正常重启验收不要求断网；断网冷启动可在配置完成后另测。

## 发版文件

三个包使用同一版本的源码。源码 ZIP 继续放在 `packages/xgoduck_ai.zip`，同时更新其 `.sha256`。在 UNO Q 上用 `python3 tools/package-ai-app.py --release` 构建带版本号的 `.ard`，让每版有独立的安装目录。制作全量包时使用同一版本的 `.ard`，让包内脚本、安装目录和清单与新版本一致。 [预编译包制作与恢复](ai-chat.md#precompiled-uno-q-release)

用专用目录暂存这个版本的 `.ard`、安装脚本、说明、运行镜像、上传工具和 `debs/`。为每个目标镜像保留一份出厂 `/var/lib/dpkg/status`。在已更新 APT 索引的 Debian 13 ARM64 构建环境中准备依赖，然后用 Python 3.9+ 生成最终 ZIP。

```bash
bash tools/prepare-full-debs.sh build/full/debs baselines/*.status
python3 tools/package-ai-app.py --full-bundle build/full
```

构建仓库随源码维护一份[必带包清单](../tools/full-bundle-packages.txt)，其中包括手柄使用的 `libsdl2-2.0-0`、`python3-dbus`、Router 使用的 `socat`、`v4l-utils` 和配套的 `libv4l2rds0t64`。准备脚本保留暂存目录中已选定的版本，从 Debian 下载缺少的包，按各个镜像的状态解析依赖，并重建 `debs/Packages`。最终打包命令检查清单、索引、每个 deb 的大小和 SHA-256，检查通过才写出 `dist/xgoduck-ai-unoq-full.zip` 和 `.sha256`，包内的 `SHA256SUMS` 也会重新生成。

发布前，用每个目标系统的出厂包清单和全量包内的仓库分别验证离线安装依赖。

构建完成后将 Release 的外层附件命名为 `xgoduck-ai-unoq.ard` 和 `xgoduck-ai-unoq-full.zip`。为这两个最终文件名分别生成 `.sha256` 后一起上传，把这一版设为最新 Release。只在发布时使用固定附件名，`.ard` 的内部目录仍带版本号。旧版可从 [GitHub Releases](https://github.com/LuwuDynamics/xgoduck_runtime_arduino/releases) 的对应标签获取。

仅修改文档而保留版本号时，也需同步源码 ZIP、`.ard` 内的文档及 `build-manifest.json`，并把新的 `.ard` 放入全量包。全量包外层 `INSTALL.txt` 与本仓库 `docs/full-install.txt` 保持一致，更新包内 `SHA256SUMS` 及三个成品的校验文件。保留原实机测试对应的旧校验值，并注明新归档是否重新做过实机安装；仅文档重打包不能表述为新归档已通过实机重装。

---

# English

## XGO Duck AI deployment summary

For an Arduino UNO Q running the official Debian 13 ARM64 image.

| Package | Who it is for | Download and install |
| --- | --- | --- |
| Full first-install ZIP (about 470 MB) | A new board, or one that was just reflashed | [Release asset](https://github.com/LuwuDynamics/xgoduck_runtime_arduino/releases/latest/download/xgoduck-ai-unoq-full.zip). Verify the checksum, copy it to the UNO Q with SCP, unzip it, and run `bash install.sh` as the `arduino` user following `INSTALL.txt`. |
| Precompiled `.ard` (about 80 MB) | Updates, or a first install on a board whose runtime environment is already prepared | [Release asset](https://github.com/LuwuDynamics/xgoduck_runtime_arduino/releases/latest/download/xgoduck-ai-unoq.ard). Install with App Lab 0.11+, or over SSH with `arduino-app-cli app install`. The App CLI and daemon on the board must be 0.14+. |
| App Lab source ZIP (about 35 MB) | Boards that cannot install the `.ard`, or when you need to edit the source | [Current ZIP link](https://github.com/LuwuDynamics/xgoduck_runtime_arduino/raw/ai-chat-audio-video-tof/packages/xgoduck_ai.zip). After importing it into App Lab, prepare the dependencies on the board and compile the STM32 firmware. |

The full package contains the dependencies missing from the reference image, the ARM64 Docker images, the Python environment, the STM32 firmware and the upload tools. The script configures the 2 Mbps Router, enables start on boot and starts the App. Once the package is on the board, installation works on the local network alone. Account binding and cloud voice need Internet access. After importing the `.ard` or the source ZIP, configure and start the App as in step 4 of the README.

The full package does not reflash the system. It always installs to the `app_root` set in `install.sh`; unzipping it somewhere else does not change the install target. For 0.3.7 the target is `/var/lib/arduino-app-cli/releases/xgoduck-ai-0-3-7-unoq`. An existing target directory is reused only when its `.xgoduck-full-install.sha256` exactly matches the SHA-256 of the `.ard` inside the current package. An `.ard` installed on its own has no such receipt, and repackaging the same version also changes the checksum. On a conflict, keep the installation you have verified works. If you really need to reinstall, first save the data you want to keep and stop the App and related services, then deal with the old directory. Do not fake the receipt or overwrite the original directory. [Full install guide (Chinese and English)](full-install.txt)

## Updating and rolling back

1. Support Duck and unload the servos. Stop the old App, note the default App and its install directory, and back up the old App and its `data/`. Install the new `.ard` or source ZIP into a different directory.
2. With both the old and new Apps stopped, migrate this Duck's persistent data: `data/imu-calibration.json`, the servo center records, `data/voice_config.json`, `data/voice-state/` and the gamepad mapping. Keep file permissions and ownership. Skip `.cache/`, `data/native/` and runtime sockets. For legacy software zero offsets, follow the hardware-center migration notes. [Calibration migration](ai-chat-en.md#historical-software-zero-migration-02310232-not-for-0233)
3. Configure and start the App in the new directory as in step 4 of the README. In the current development version the Router and STM32 use the reliable protocol: they handshake at 115200 and then negotiate up to 2 Mbaud. To roll back to an older version that uses a fixed 2M link, stop the new App, restore hardware support and the boot default App from the old directory, run `sudo bash tools/router-2m.sh` from the old directory, then start the old App. [Configure the board and start the App](../README.md#4-configure-the-board-and-start-the-app)

If you use the full package and want to bring your old settings back, note that the installer starts the new App automatically. When installation finishes, first run `arduino-app-cli app stop <new directory>`, then `sudo systemctl stop xgoduck-ai-hardware.service`. Migrate the data using the file list above, keeping permissions, ownership and the newly generated `data/native/`. After checking, run `sudo systemctl start xgoduck-ai-hardware.service` and then `arduino-app-cli app start --no-prepare <new directory>`, and verify.

## Installation acceptance

After the first start and dependency preparation finish, keep the servos unloaded and run `sudo systemctl reboot` once. Reconnect over Wi-Fi SSH and wait for the web page and API to be ready. Confirm that the boot ID has changed, the default App started automatically and `/api/version` is correct; existing settings and calibration should be kept. Check the MCU, servos, IMU and optional ToF against your actual wiring.

On a first start with no bound account, no USB audio device or no Internet access, voice does not need to be online; record those settings as pending. Crashes of the voice process or dependency errors still need fixing. Accept the voice cloud connection and audio readiness only when the account is bound, the audio devices are present and the Internet is reachable. The normal reboot check does not require going offline; an offline cold boot can be tested separately once configuration is complete.

## Release files

All three packages are built from the same source version. The source ZIP stays at `packages/xgoduck_ai.zip`, with its `.sha256` updated alongside it. Build the versioned `.ard` on the UNO Q with `python3 tools/package-ai-app.py --release`, so each version gets its own install directory. Build the full package from the same version's `.ard`, so that the scripts, install directory and manifest inside it match the new version. [Building and restoring the precompiled package](ai-chat-en.md#precompiled-uno-q-release)

Stage this version's `.ard`, install scripts, instructions, runtime images, upload tools and `debs/` in a dedicated directory. Keep one factory `/var/lib/dpkg/status` for each target image. Prepare the dependencies in a Debian 13 ARM64 build environment with an updated APT index, then generate the final ZIP with Python 3.9+.

```bash
bash tools/prepare-full-debs.sh build/full/debs baselines/*.status
python3 tools/package-ai-app.py --full-bundle build/full
```

The build repository keeps a [list of required packages](../tools/full-bundle-packages.txt) alongside the source, including `python3-dbus`, `socat` (used by the Router), `v4l-utils` and its matching `libv4l2rds0t64`. The prepare script keeps the versions already chosen in the staging directory, downloads missing packages from Debian, resolves dependencies against each image's status file and rebuilds `debs/Packages`. The final packaging command checks the list, the index and the size and SHA-256 of every deb, and only writes `dist/xgoduck-ai-unoq-full.zip` and its `.sha256` when all checks pass; the `SHA256SUMS` inside the package is regenerated too.

Before releasing, verify offline dependency installation separately for each target system, using its factory package list and the repository inside the full package.

After building, name the outer Release assets `xgoduck-ai-unoq.ard` and `xgoduck-ai-unoq-full.zip`. Generate a `.sha256` for each of these final file names, upload them together and mark the release as latest. Use the fixed asset names only for publishing; the `.ard`'s internal directory still carries the version number. Older versions are available from the matching tags on [GitHub Releases](https://github.com/LuwuDynamics/xgoduck_runtime_arduino/releases).

When only documentation changes and the version number stays the same, the docs inside the source ZIP and the `.ard`, and `build-manifest.json`, still need to be synced, and the new `.ard` must go into the full package. Keep the outer `INSTALL.txt` of the full package identical to `docs/full-install.txt` in this repository, and update `SHA256SUMS` inside the package and the checksum files of all three artifacts. Keep the old checksums that correspond to the original real-robot test, and state whether the new archive was reinstalled on real hardware; a docs-only repack must not be described as having passed a real-robot reinstall.
