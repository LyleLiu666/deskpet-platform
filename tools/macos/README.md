# macOS 后台服务局域网权限辅助工具

本目录提供 macOS 登录后台服务（`launchd` LaunchAgent）访问局域网设备所需的宿主 `.app` 构建脚本与 `plist` 生成工具。

## 背景说明

macOS 对交互式终端与登录后台进程的「本地网络（Local Network）」权限分别管理。脱离终端运行的 `launchd` 后台服务需要具备明确的[应用归属（App Attribution）](https://developer.apple.com/documentation/technotes/tn3179-understanding-local-network-privacy)，且关联可执行文件需与宿主应用的 [Team Identifier 匹配](https://developer.apple.com/documentation/servicemanagement/updating-helper-executables-from-earlier-versions-of-macos)。

## 构建与配置步骤

1. **构建授权宿主应用**：
   在仓库根目录运行以下命令，在固定目录生成 `.app` 包（目标路径若已存在则不会覆盖）：
   ```sh
   python3 tools/macos/build-network-access.py "$HOME/Applications/DeskPet Network Access.app"
   ```
   打开生成的 `DeskPet Network Access.app`，点击窗口中的 **「请求局域网权限」**，并在 macOS 弹出系统授权提示时确认。

2. **生成 `launchd` 配置文件（`plist`）**：
   应用包内包含原生启动器 `DeskPetReceiverLauncher`，作为 `.app` 包内的父进程直接启动电脑端服务并转发停止信号，从而为后台服务提供应用归属。
   - 运行 `python3 tools/macos/receiver_agent.py --help` 查看参数；
   - 运行 `receiver_agent.py` 生成 `.plist` 文件（使用 `local.deskpet.network-access` 作为 `AssociatedBundleIdentifiers`）。
   - 请将 `.app` 放在固定路径后再生成 `.plist`，再按需将 `.plist` 放入 `~/Library/LaunchAgents` 并通过 `launchctl` 加载。

## 注意事项

本地构建默认使用临时签名（Ad-hoc Signature），重新编译后 macOS 可能会将其识别为新二进制并需要重新确认本地网络权限。若需跨编译保持权限稳定，请使用固定的开发者证书签名。
