const { app, BrowserWindow, dialog, shell, Menu } = require('electron');
const { spawn, spawnSync } = require('child_process');
const path = require('path');
const fs = require('fs');
const http = require('http');
const net = require('net');

const APP_NAME = 'EMBRACING Stage Box';
const WINDOW_TITLE = '拾聪 EMBRACING Stage Box';
const PROJECT_ROOT = path.resolve(__dirname, '..');

let mainWindow = null;
let backendProcess = null;
let backendPort = 0;
let backendLogTail = '';
let quitting = false;

function desktopErrorLogPath() {
  try {
    return path.join(app.getPath('userData'), 'desktop-error.log');
  } catch {
    return path.join(PROJECT_ROOT, 'desktop-error.log');
  }
}

function logDesktopError(label, err) {
  const line = `[${new Date().toISOString()}] ${label}: ${err && err.stack ? err.stack : String(err)}\n`;
  try {
    fs.appendFileSync(desktopErrorLogPath(), line, 'utf8');
  } catch {
    /* ignore */
  }
  console.error(line);
}

process.on('uncaughtException', (err) => {
  logDesktopError('uncaughtException', err);
});
process.on('unhandledRejection', (err) => {
  logDesktopError('unhandledRejection', err);
});

app.setName(APP_NAME);
if (process.platform === 'win32') {
  app.setAppUserModelId('com.embracing.stagebox');
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port;
      server.close(() => resolve(port));
    });
  });
}

function resolveBackendCommand() {
  const exeName = process.platform === 'win32' ? 'soundstream-backend.exe' : 'soundstream-backend';

  if (app.isPackaged) {
    const backendDir = path.join(process.resourcesPath, 'backend');
    const exePath = path.join(backendDir, exeName);
    if (fs.existsSync(exePath)) {
      return { command: exePath, args: [], cwd: backendDir };
    }
    throw new Error(`找不到内置后端程序：${exePath}`);
  }

  if (process.env.SOUNDSTREAM_BACKEND) {
    return { command: process.env.SOUNDSTREAM_BACKEND, args: [], cwd: PROJECT_ROOT };
  }

  const venvPython = process.platform === 'win32'
    ? path.join(PROJECT_ROOT, '.venv', 'Scripts', 'python.exe')
    : path.join(PROJECT_ROOT, '.venv', 'bin', 'python');
  const python = process.env.SOUNDSTREAM_PYTHON
    || (fs.existsSync(venvPython) ? venvPython : (process.platform === 'win32' ? 'python' : 'python3'));

  return {
    command: python,
    args: [path.join(PROJECT_ROOT, 'web_sender.py')],
    cwd: PROJECT_ROOT,
  };
}

function appendBackendLog(chunk, stream) {
  const text = chunk.toString();
  backendLogTail = (backendLogTail + text).slice(-8000);
  stream.write(`[backend] ${text}`);
}

async function startBackend() {
  backendPort = await getFreePort();
  const dataDir = process.env.SOUNDSTREAM_DATA_DIR || app.getPath('userData');
  fs.mkdirSync(dataDir, { recursive: true });

  const { command, args, cwd } = resolveBackendCommand();
  const env = {
    ...process.env,
    SOUNDSTREAM_PORT: String(backendPort),
    SOUNDSTREAM_HOST: '127.0.0.1',
    SOUNDSTREAM_NO_BROWSER: '1',
    SOUNDSTREAM_DATA_DIR: dataDir,
    BROWSER: 'none',
    PYTHONUNBUFFERED: '1',
  };

  const logPath = path.join(dataDir, 'backend.log');
  let logStream = null;
  try {
    logStream = fs.createWriteStream(logPath, { flags: 'a' });
  } catch {
    logStream = null;
  }

  backendProcess = spawn(command, args, {
    cwd,
    env,
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'],
  });

  backendProcess.stdout.on('data', (d) => appendBackendLog(d, process.stdout));
  backendProcess.stderr.on('data', (d) => {
    appendBackendLog(d, process.stderr);
    if (logStream) logStream.write(d);
  });

  backendProcess.on('exit', (code, signal) => {
    backendProcess = null;
    if (logStream) {
      try { logStream.end(); } catch { /* ignore */ }
    }
    if (!quitting) {
      const detail = backendLogTail.trim().split(/\r?\n/).slice(-12).join('\n');
      dialog.showErrorBox(
        '本地服务已停止',
        `后端进程已退出（code=${code}, signal=${signal}）。\n\n${detail || '请查看日志：' + logPath}`
      );
      app.quit();
    }
  });

  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    if (await pingBackend()) return;
    if (!backendProcess) {
      throw new Error('后端进程启动失败');
    }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  throw new Error('等待本地服务启动超时');
}

function pingBackend() {
  return new Promise((resolve) => {
    const req = http.get(
      { host: '127.0.0.1', port: backendPort, path: '/api/health', timeout: 1000 },
      (res) => {
        res.resume();
        resolve(res.statusCode === 200);
      }
    );
    req.on('error', () => resolve(false));
    req.on('timeout', () => {
      req.destroy();
      resolve(false);
    });
  });
}

function stopBackend() {
  if (!backendProcess) return;
  const pid = backendProcess.pid;
  backendProcess = null;
  if (process.platform === 'win32') {
    spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], { stdio: 'ignore', windowsHide: true });
  } else {
    try {
      process.kill(pid, 'SIGTERM');
    } catch {
      /* already exited */
    }
  }
}

async function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 920,
    minWidth: 1080,
    minHeight: 680,
    backgroundColor: '#F2F2EF',
    title: WINDOW_TITLE,
    icon: path.join(__dirname, 'assets', 'icon.png'),
    autoHideMenuBar: true,
    show: false,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  mainWindow.once('ready-to-show', () => mainWindow.show());
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//i.test(url)) shell.openExternal(url);
    return { action: 'deny' };
  });

  await mainWindow.loadFile(path.join(__dirname, 'loading.html'));

  try {
    await startBackend();
  } catch (err) {
    logDesktopError('startBackend', err);
    const detail = backendLogTail.trim().split(/\r?\n/).slice(-12).join('\n');
    dialog.showErrorBox('无法启动本地服务', `${err.message}\n\n${detail || ''}`);
    app.quit();
    return;
  }

  try {
    await mainWindow.loadURL(`http://127.0.0.1:${backendPort}/`);
  } catch (err) {
    logDesktopError('loadURL', err);
    dialog.showErrorBox('无法打开界面', `${err.message}\n\n后端端口：${backendPort}`);
    app.quit();
  }
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (!mainWindow) return;
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.focus();
  });

  app.whenReady().then(() => {
    if (process.platform !== 'darwin') Menu.setApplicationMenu(null);
    createWindow();
  });

  app.on('window-all-closed', () => {
    app.quit();
  });

  app.on('before-quit', () => {
    quitting = true;
    stopBackend();
  });
}
