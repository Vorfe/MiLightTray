# 极简米家挂灯控制工具 (MiLightTray)

仿 Twinkle Tray 风格的 Windows 11 极简系统托盘控制器，通过局域网直连控制小米屏幕挂灯（开关、亮度、色温）。

> Minimal Windows 11 system tray controller for Xiaomi monitor light bars — QR pairing, LAN control (power, brightness, color temperature), tray wheel dimming, and global hotkeys. No account credentials are saved to disk.

## 功能特点
- **首次扫码绑定**：启动时若未配置设备，自动弹出米家 App 扫码窗口，自动拉取并写入所选设备的局域网 IP、Token 和型号。
  - **隐私说明**：账号、Cookie、`ssecurity` 等登录态仅在内存中使用，拉取设备列表后立即清除，**不会保存到磁盘或日志**。
- **极简控制面板**：左键点击托盘图标弹出/收起圆角深色卡片（点击外部自动隐藏）：
  - 顶部：设备名称、迷你 **`开机自动开灯`** 开关、主开关
  - 亮度滑块：`1%–100%`（支持拖拽、点击、滚轮微调）
  - 色温滑块：`2700K–6500K` 暖黄到冷白渐变轨道
- **快捷交互**：
  - **托盘滚轮调亮度**：鼠标悬停在系统托盘图标上滚动滚轮，`±5%` 实时调整亮度（含 140ms 防抖）。
  - **全局快捷键**：默认 **`Ctrl + Alt + L`** 一键开/关灯（可在配置文件 `"hotkey"` 字段自定义，如 `"Ctrl+Shift+L"`、`"F9"`）。
- **右键菜单**：`开/关灯`、`重新绑定设备`、`随 Windows 开机自启`、`退出`。

## 使用与排障提示
1. **首次使用**：运行 `MiLightTray.exe` → 选择米家服务器区域（默认 `cn`）→ 用手机「米家 App」扫码 → 选择目标挂灯（若未自动匹配，勾选右上角「显示全部设备」）→ 点击「绑定并测试连接」。
2. **局域网与代理软件提示**：
   - 请确保电脑与小米挂灯连接在**同一局域网**（建议在路由器中为挂灯绑定固定 DHCP IP）。
   - 如果你开启了代理软件的 **TUN 模式**（如 Clash Verge 等），请确保前置规则中已为 `192.168.0.0/16` 配置 **`DIRECT` 直连**，避免局域网 UDP 54321 通信被拦截。
3. **配置文件与日志位置**：
   - `%LocalAppData%\MiLightTray\config.json`（仅保存设备 `name`、`ip`、`token`、`model`、`use_miot` 及 `auto_turn_on`、`hotkey` 偏好；覆盖安装或更新版本不会丢失）
   - `%LocalAppData%\MiLightTray\run.log`（已脱敏，不记录 Token）
4. **卸载**：在 Windows「设置 → 应用」中卸载即可；卸载时会询问是否一并清除 `%LocalAppData%\MiLightTray` 中的本地配置（默认保留）。
5. **自定义源码运行**：
   ```powershell
   pip install --no-deps python-miio==0.5.12
   pip install -r requirements.txt
   python tray_light.py
   ```
   如需从模板手动配置，可参考 `config.example.json`。

## 打包命令
在项目根目录运行：
```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1
```
产物位于 `dist\MiLightTray\` 与 `installer\MiLightTray_Setup_v1.0.0.exe`。
