# 桌面应用打包指南（Electron）

把 Web 控制端和 Python 后端打包成一个可直接双击打开的桌面应用。终端用户不需要安装 Python、Node.js 或浏览器。

## 实现方式

- `desktop/`：Electron 外壳
  - `main.js`：启动本地 Python 后端、等待 `/api/health`、打开应用窗口、退出时结束后端；单实例锁；动态选择空闲端口
  - `loading.html`：启动等待页
  - `package.json`：Electron 依赖和 electron-builder 打包配置
  - `scripts/build_backend.py`：使用 PyInstaller 把 Python 后端打成独立目录
  - `requirements-desktop.txt`：打包后端所需 Python 依赖
- Python 后端仍然复用根目录的 `web_sender.py` / `sound_sender.py`，打包后位于应用资源目录 `resources/backend/`。
- 后端通过环境变量接收桌面端配置：
  - `SOUNDSTREAM_PORT`：Electron 分配的空闲本地端口
  - `SOUNDSTREAM_HOST=127.0.0.1`：只监听本机
  - `SOUNDSTREAM_NO_BROWSER=1`：不自动打开系统浏览器
  - `SOUNDSTREAM_DATA_DIR`：用户数据目录，配置保存在这里的 `sender_config.json`
- 前端 Socket.IO 客户端已改为本地 `static/vendor/socket.io.min.js`，不依赖外网 CDN。
- 后端日志保存在用户数据目录的 `backend.log`。
- 应用图标使用拾聪 EMBRACING 品牌符号（默认 `icon-dark.svg` 的声学三柱 + 橙色定位点），
  通过 `desktop/build/icon.ico`（Windows）和 `desktop/build/icon.png`（macOS/Linux）设置，
  不使用 Electron 默认图标。

## 打包机环境要求

仅**开发/打包机器**需要：

- Node.js 20+ 与 npm
- Python 3.10+（已验证 3.15；需要能创建 venv 并联网安装依赖）
- Windows / macOS / Linux 对应平台的构建工具

终端用户不需要安装以上任何东西。

> PyInstaller 不能跨平台交叉编译。请在目标操作系统上执行对应构建命令：
> Windows 构建 Windows 安装包，macOS 构建 dmg，Linux 构建 AppImage/deb。

## 开发模式运行

```bash
cd desktop
npm install
npm start
```

开发模式会尝试使用仓库根目录 `.venv` 中的 Python；也可以显式指定：

```powershell
$env:SOUNDSTREAM_PYTHON = "C:\path\to\python.exe"
npm start
```

## 构建安装包

Windows：

```powershell
cd desktop
npm install
npm run dist:win
```

产物：`desktop/release/EMBRACING Stage Box-0.2.0-win-x64.exe`（NSIS 安装包）。

macOS：

```bash
cd desktop
npm install
npm run dist:mac
```

产物：`desktop/release/EMBRACING Stage Box-0.2.0-mac-*.dmg`。
未配置 Apple 开发者签名/公证时，首次打开可能需要在「系统设置 → 隐私与安全性」中允许。

Linux：

```bash
sudo apt-get install -y python3-venv
cd desktop
npm install
npm run dist:linux
```

产物：`desktop/release/EMBRACING Stage Box-0.2.0-linux-*.AppImage` 和 `.deb`。
Linux 系统回环采集依赖 PulseAudio/PipeWire 的 monitor source。

也可以直接用：

```bash
npm run dist
```

它会先构建当前平台后端，再调用 `electron-builder` 构建当前平台安装包。

## 后端打包流程

`desktop/scripts/build_backend.py` 会：

1. 在 `desktop/.build-venv` 创建构建虚拟环境
2. 安装 `requirements-desktop.txt`：
   - flask / flask-socketio / flask-cors / numpy / soundcard / pyinstaller
3. 用 PyInstaller 生成 `desktop/backend-dist/soundstream-backend/`
4. 将 `static/` 静态资源一起打入后端目录

electron-builder 再通过 `extraResources` 把 `backend-dist/soundstream-backend` 复制到应用的 `resources/backend/`。

### 关于音频后端依赖

- Windows 上 PyAudio 从源码编译需要 MSVC Build Tools，因此桌面构建默认不包含 PyAudio。
- 打包版使用 `soundcard` 同时支持：
  - 系统扬声器回环（`系统回环`）
  - 物理麦克风（`麦克风`）
- 无需 PyAudio 即可完成系统音频回环和麦克风采集。
- 降噪功能依赖可选的 `noisereduce`，默认不打包以减小体积；未安装时界面会显示降噪不可用。

## 打包后的数据位置

Windows 示例：

```text
%APPDATA%\EMBRACING Stage Box\sender_config.json
%APPDATA%\EMBRACING Stage Box\backend.log
```

卸载应用不会自动删除该目录下的用户配置；如需重置配置可手动删除。

## 常见问题

- **npm install 下载 Electron 慢**：可配置 npm 镜像后重试。
- **后端启动失败**：查看用户数据目录下的 `backend.log`，或开发模式下运行 `python web_sender.py` 验证。
- **macOS 提示应用已损坏/无法验证**：未签名应用需要在隐私与安全性中放行，或配置 Developer ID 签名与 notarization。
- **Linux 没有声音设备**：确认系统有可用的 PipeWire/PulseAudio 输出设备，并安装运行库。
- **需要重新构建后端**：删除 `desktop/.build-venv`、`desktop/backend-dist` 后重新运行 `npm run build:backend`。
