const API_BASE = window.location.origin;

let socket = null;
let devices = [];
let deviceStats = {};
let audioDevices = [];
let isStreaming = false;
let isMuted = false;
let crossoverEnabled = false;
let voiceBoostEnabled = true;
let lowLatencyEnabled = false;
let chestGain = 1.0;
let shoulderGain = 1.0;
let crossoverFreq = 220;
let crossoverFreqDebounceTimer = null;
let zoneGainDebounceTimer = null;
let streamCrossoverSupported = false;
let sampleRate = 8000;
let volumeFactor = 2.0;
let currentEditIndex = null;
let currentView = 'console';
let currentSetupStep = 1;
let setupCompleted = false;
let savedAudioDeviceName = '';
let streamActionInFlight = false;
let volumeDebounceTimer = null;
let lastVolumeDisplayed = -1;
let lastPeakDisplayed = -1;

// Real-time frequency curve analyzer (HiDPI + backend 1024-pt FFT -> 72 log-spaced bins)
let waveformStage, waveformCanvas, waveformCtx;
let waveformResizeObserver = null;
let waveformCssWidth = 0;
let waveformCssHeight = 0;
const FFT_SIZE = 256;
const CURVE_BINS = 72;
let waveformSamples = new Float32Array(FFT_SIZE);
let targetSpectrum = new Float32Array(CURVE_BINS);
let smoothedSpectrum = new Float32Array(CURVE_BINS);
let peakSpectrum = new Float32Array(CURVE_BINS);
let targetLowRms = 0;
let targetHighRms = 0;
let targetPeak = 0;
let smoothedOutRms = 0;
let peakHold = 0;
let peakHoldDecayAt = 0;
let lastAudioPacketAt = 0;

// Precomputed Hann window for clean FFT without spectral leakage
const HANN_WINDOW = new Float32Array(FFT_SIZE);
for (let i = 0; i < FFT_SIZE; i++) {
  HANN_WINDOW[i] = 0.5 * (1 - Math.cos((2 * Math.PI * i) / (FFT_SIZE - 1)));
}

function logFreqAt(normX, minF = 50, maxF = Math.max(1000, sampleRate / 2)) {
  return minF * Math.pow(maxF / minF, normX);
}

function normXForFreq(freq, minF = 50, maxF = Math.max(1000, sampleRate / 2)) {
  const f = Math.max(minF, Math.min(maxF, freq));
  return Math.log(f / minF) / Math.log(maxF / minF);
}

// Lightweight 128-point radix-2 FFT (real -> magnitude array length FFT_SIZE/2)
function computeFftMagnitudes(samples) {
  const N = FFT_SIZE;
  const re = new Float32Array(N);
  const im = new Float32Array(N);
  for (let i = 0; i < N; i++) {
    re[i] = samples[i] * HANN_WINDOW[i];
  }

  // Bit-reversal permutation
  for (let i = 1, j = 0; i < N; i++) {
    let bit = N >> 1;
    for (; j & bit; bit >>= 1) j ^= bit;
    j ^= bit;
    if (i < j) {
      const tr = re[i]; re[i] = re[j]; re[j] = tr;
      const ti = im[i]; im[i] = im[j]; im[j] = ti;
    }
  }

  for (let len = 2; len <= N; len <<= 1) {
    const ang = (-2 * Math.PI) / len;
    const wlenR = Math.cos(ang);
    const wlenI = Math.sin(ang);
    for (let i = 0; i < N; i += len) {
      let wr = 1.0;
      let wi = 0.0;
      const half = len >> 1;
      for (let j = 0; j < half; j++) {
        const uR = re[i + j];
        const uI = im[i + j];
        const vR = re[i + j + half] * wr - im[i + j + half] * wi;
        const vI = re[i + j + half] * wi + im[i + j + half] * wr;
        re[i + j] = uR + vR;
        im[i + j] = uI + vI;
        re[i + j + half] = uR - vR;
        im[i + j + half] = uI - vI;
        const nwr = wr * wlenR - wi * wlenI;
        wi = wr * wlenI + wi * wlenR;
        wr = nwr;
      }
    }
  }

  const mags = new Float32Array(N / 2);
  const scale = 2.0 / (N * 0.5);
  for (let k = 0; k < N / 2; k++) {
    mags[k] = Math.hypot(re[k], im[k]) * scale;
  }
  return mags;
}

function updateSpectrumFromSamples(samples) {
  const mags = computeFftMagnitudes(samples);
  const maxF = Math.max(1000, sampleRate / 2);
  const minF = 50;
  const binHz = sampleRate / FFT_SIZE;
  const maxBin = mags.length - 1;

  // Nearest-neighbor bin mapping (zero smoothing/blur between frequencies)
  for (let i = 0; i < CURVE_BINS; i++) {
    const f = logFreqAt(i / (CURVE_BINS - 1), minF, maxF);
    const idx = Math.max(0, Math.min(maxBin, Math.round(f / binHz)));
    const mag = mags[idx];
    const db = 20 * Math.log10(Math.max(mag, 0.004));
    targetSpectrum[i] = Math.max(0, Math.min(1, (db + 42) / 42));
  }
}

// Unified LED palette matching physical ESP32 NeoPixel states + brand 信号橙
const LED = {
  idle:    { color: '#a1a19a', text: '待机' },       // 未开始播放，未检测设备状态
  ready:   { color: '#16a34a', text: '已连接' },     // 绿灯
  playing: { color: '#2563eb', text: '播放中' },     // 蓝灯
  busy:    { color: '#e84a1b', text: '缓冲满' },     // 橙灯（品牌信号橙）
  offline: { color: '#dc2626', text: '未连接' },     // 红灯
};

document.addEventListener('DOMContentLoaded', async () => {
  initializeWebSocket();
  initializeWaveform();
  setupEventListeners();
  await Promise.all([checkStreamStatus(), loadDevices(), loadAudioDevices()]);

  // Single-page flow: automatically show Setup on first server start (or when no devices exist)
  if (!setupCompleted || devices.length === 0) {
    switchView('setup');
  } else {
    switchView('console');
  }

  renderSetupDevices();
  updateSetupSummary();
});

// ==================== VIEW & SETUP NAVIGATION ====================

function switchView(view) {
  currentView = view === 'setup' ? 'setup' : 'console';
  document.getElementById('viewConsole')?.classList.toggle('active', currentView === 'console');
  document.getElementById('viewSetup')?.classList.toggle('active', currentView === 'setup');

  if (currentView === 'setup') {
    goToSetupStep(1);
    renderSetupDevices();
    updateSetupSummary();
  }
}

async function completeSetup() {
  setupCompleted = true;
  try {
    await fetch(`${API_BASE}/api/setup/complete`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ completed: true }),
    });
  } catch {
    /* keep local transition smooth even if offline */
  }
  switchView('console');
}

function goToSetupStep(step) {
  currentSetupStep = Math.max(1, Math.min(3, step));
  [1, 2, 3].forEach((n) => {
    document.getElementById(`setupStep${n}`)?.classList.toggle('active', n === currentSetupStep);
    const btn = document.getElementById(`stepBtn${n}`);
    if (!btn) return;
    btn.classList.toggle('active', n === currentSetupStep);
    btn.classList.toggle('done', n < currentSetupStep);
  });

  if (currentSetupStep === 2) {
    syncAudioSelects();
    updateSetupModeButtons();
  } else if (currentSetupStep === 3) {
    updateSetupSummary();
  }
}

function getDeviceFirmwareInfo(deviceName) {
  const st = deviceStats[deviceName];
  const dev = devices.find((d) => d.name === deviceName);
  if (st && st.firmware) {
    return {
      firmware: st.firmware,
      firmware_version: st.firmware_version || (dev && dev.firmware_version) || '',
      crossover: Boolean(st.crossover_supported),
    };
  }
  if (dev && dev.firmware) {
    return {
      firmware: dev.firmware,
      firmware_version: dev.firmware_version || '',
      crossover: Boolean(dev.crossover_supported),
    };
  }
  if (dev && (dev.crossover_supported || (Array.isArray(dev.capabilities) && dev.capabilities.includes('crossover')))) {
    return {
      firmware: dev.firmware || '3amp',
      firmware_version: dev.firmware_version || '',
      crossover: true,
    };
  }
  return null;
}

function isCrossoverSupported() {
  const infos = devices.map((d) => getDeviceFirmwareInfo(d.name)).filter(Boolean);
  if (infos.length > 0) return infos.some((info) => info.crossover);
  return Boolean(streamCrossoverSupported);
}

function firmwareLabel(firmware) {
  const fw = String(firmware || '').toLowerCase();
  if (fw === '3amp') return 'V2';
  if (fw === 'classic' || fw === 'legacy' || fw === 'single') return 'V1';
  return '';
}

function updateCrossoverAvailability() {
  const supported = isCrossoverSupported();
  const toggle = document.getElementById('crossoverToggle');
  const desc = document.getElementById('crossoverDesc');
  const dualBtn = document.getElementById('setupModeDual');
  const monoBtn = document.getElementById('setupModeMono');
  const hint = document.getElementById('setupModeHint');

  if (toggle) {
    toggle.disabled = !supported;
    if (!supported) toggle.checked = false;
  }
  if (dualBtn) {
    dualBtn.disabled = !supported;
    dualBtn.title = supported ? '' : '仅 V2 背心支持分频';
  }
  if (monoBtn) monoBtn.title = '';
  if (desc) {
    desc.textContent = supported
      ? `≤${crossoverFreq} Hz 送胸部，>${crossoverFreq} Hz 送左右肩`
      : '仅 V2 背心支持分频';
  }
  if (hint) {
    hint.textContent = supported
      ? 'V2 背心：可设胸部低频、左右肩高频'
      : 'V1 背心不支持分频';
  }

  const freqSlider = document.getElementById('crossoverFreqSlider');
  const freqValue = document.getElementById('crossoverFreqValue');
  const chestSlider = document.getElementById('chestGainSlider');
  const chestValue = document.getElementById('chestGainValue');
  const shoulderSlider = document.getElementById('shoulderGainSlider');
  const shoulderValue = document.getElementById('shoulderGainValue');
  if (freqSlider) {
    freqSlider.disabled = !supported;
    freqSlider.value = String(Math.round(crossoverFreq));
  }
  if (freqValue) freqValue.textContent = `${Math.round(crossoverFreq)} Hz`;
  if (chestSlider) {
    chestSlider.disabled = !supported;
    chestSlider.value = String(Math.round(chestGain * 100));
  }
  if (chestValue) chestValue.textContent = `${Math.round(chestGain * 100)}%`;
  if (shoulderSlider) {
    shoulderSlider.disabled = !supported;
    shoulderSlider.value = String(Math.round(shoulderGain * 100));
  }
  if (shoulderValue) shoulderValue.textContent = `${Math.round(shoulderGain * 100)}%`;
  return supported;
}

function updateSetupModeButtons() {
  const monoBtn = document.getElementById('setupModeMono');
  const dualBtn = document.getElementById('setupModeDual');
  updateCrossoverAvailability();
  monoBtn?.classList.toggle('btn-primary', !crossoverEnabled);
  dualBtn?.classList.toggle('btn-primary', crossoverEnabled && isCrossoverSupported());
}

function updateSetupSummary() {
  const devEl = document.getElementById('summaryDevices');
  const audioEl = document.getElementById('summaryAudio');
  const modeEl = document.getElementById('summaryMode');
  const gainEl = document.getElementById('setupGainValue');
  const sliderEl = document.getElementById('setupVolumeSlider');
  const hintEl = document.getElementById('setupStep1Hint');

  if (devEl) devEl.textContent = `${devices.length} 台`;
  if (hintEl) {
    hintEl.textContent = devices.length > 0
      ? `已添加 ${devices.length} 台背心`
      : '电脑和背心要连在同一个 Wi-Fi';
  }

  const select = document.getElementById('setupAudioSelect') || document.getElementById('audioDeviceSelect');
  if (audioEl) {
    const selectedOpt = select && select.selectedOptions ? select.selectedOptions[0] : null;
    audioEl.textContent = selectedOpt ? selectedOpt.textContent.replace(/\s*\(.*\)$/, '') : (savedAudioDeviceName || '自动选择');
  }
  if (modeEl) modeEl.textContent = (crossoverEnabled && isCrossoverSupported()) ? '双频分频' : '标准模式';
  if (gainEl) gainEl.textContent = `${volumeFactor.toFixed(1)}x`;
  if (sliderEl) sliderEl.value = volumeFactor.toFixed(1);
}

// ==================== WAVEFORM VISUALIZER ====================

function initializeWaveform() {
  waveformStage = document.getElementById('waveformStage');
  waveformCanvas = document.getElementById('waveformCanvas');
  if (!waveformCanvas || !waveformStage) return;
  waveformCtx = waveformCanvas.getContext('2d');

  const resizeCanvas = () => {
    const rect = waveformStage.getBoundingClientRect();
    const cssW = Math.max(200, Math.floor(rect.width || waveformStage.offsetWidth || 640));
    const cssH = Math.max(160, Math.floor(rect.height || waveformStage.offsetHeight || 210));
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    if (cssW === waveformCssWidth && cssH === waveformCssHeight) return;
    waveformCssWidth = cssW;
    waveformCssHeight = cssH;
    waveformCanvas.width = Math.floor(cssW * dpr);
    waveformCanvas.height = Math.floor(cssH * dpr);
    waveformCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  };

  if (typeof ResizeObserver !== 'undefined') {
    waveformResizeObserver = new ResizeObserver(resizeCanvas);
    waveformResizeObserver.observe(waveformStage);
  }
  window.addEventListener('resize', resizeCanvas);
  resizeCanvas();
  updateVisualizerChrome();
  requestAnimationFrame(animateWaveform);
}

function perceptualBoost(level) {
  if (level <= 0) return 0;
  return Math.min(1.0, Math.pow(level, 0.68) * 1.15);
}

function getSystemLedState() {
  // Idle = no live ACK telemetry exists yet, so never claim "ready"
  if (!isStreaming) return 'idle';
  if (isMuted) return 'offline';
  const vals = Object.values(deviceStats);
  if (vals.length === 0) return 'idle';
  if (vals.some((s) => s.status === 'timeout' || s.status === 'error')) return 'offline';
  if (vals.some((s) => s.status === 'buffer_full')) return 'busy';
  if (vals.some((s) => s.status === 'connected')) return 'playing';
  return 'idle';
}

function setPillState(pillId, dotId, textId, ledKey, label) {
  const pill = document.getElementById(pillId);
  const dot = document.getElementById(dotId);
  const text = document.getElementById(textId);
  if (pill) pill.className = `status-pill ${ledKey}`;
  if (dot) dot.className = `led-dot ${ledKey}`;
  if (text) text.textContent = label;
}

function updateVisualizerChrome() {
  const overlay = document.getElementById('waveformOverlay');
  if (isStreaming && isMuted) {
    setPillState('vizModePill', 'vizModeDot', 'vizModeText', 'offline', '静音');
    if (overlay) {
      overlay.textContent = '已静音';
      overlay.className = 'viz-overlay offline';
    }
  } else if (isStreaming) {
    const sysLed = getSystemLedState();
    const label = sysLed === 'busy' ? '缓冲满' : (sysLed === 'offline' ? '部分离线' : (crossoverEnabled ? `双频 ${crossoverFreq} Hz` : '全频'));
    setPillState('vizModePill', 'vizModeDot', 'vizModeText', sysLed, label);
    if (overlay) overlay.className = 'viz-overlay hidden';
  } else {
    setPillState('vizModePill', 'vizModeDot', 'vizModeText', 'idle', '待机');
    if (overlay) {
      overlay.textContent = '点击「开始」播放音频';
      overlay.className = 'viz-overlay';
    }
  }

  const swatchA = document.getElementById('legendSwatchA');
  const swatchB = document.getElementById('legendSwatchB');
  const lowLabel = document.getElementById('legendLowLabel');
  const highLabel = document.getElementById('legendHighLabel');
  if (crossoverEnabled) {
    if (swatchA) swatchA.style.background = '#e84a1b';
    if (swatchB) swatchB.style.background = '#2563eb';
    if (lowLabel) lowLabel.textContent = `胸部 ≤${crossoverFreq} Hz`;
    if (highLabel) highLabel.textContent = `左右肩 >${crossoverFreq} Hz`;
  } else {
    if (swatchA) swatchA.style.background = '#2563eb';
    if (swatchB) swatchB.style.background = '#111111';
    if (lowLabel) lowLabel.textContent = '全频输出';
    if (highLabel) highLabel.textContent = '峰值';
  }
}

function drawFreqReticle(ctx, padL, padR, padT, padB, width, height, dualMode) {
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;
  const maxF = Math.max(1000, sampleRate / 2);

  ctx.lineWidth = 1;
  ctx.font = '10px Consolas, "Courier New", monospace';

  // Horizontal dB lines: 0, -12, -24, -36 dB
  const dbTicks = [
    { label: '0', ratio: 0.0 },
    { label: '-12', ratio: 0.33 },
    { label: '-24', ratio: 0.66 },
    { label: '-36', ratio: 1.0 },
  ];
  dbTicks.forEach(({ label, ratio }) => {
    const y = Math.round(padT + plotH * ratio) + 0.5;
    ctx.strokeStyle = ratio === 1.0 ? 'rgba(17, 17, 17, 0.25)' : 'rgba(17, 17, 17, 0.06)';
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(padL + plotW, y);
    ctx.stroke();

    ctx.fillStyle = '#666660';
    ctx.textAlign = 'right';
    ctx.fillText(label, padL - 7, y + 3);
  });

  // Logarithmic frequency vertical lines
  const freqTicks = [60, 100, 220, 500, 1000, 2000, 4000].filter((f) => f <= maxF * 1.02);
  ctx.textAlign = 'center';
  freqTicks.forEach((f) => {
    const x = Math.round(padL + normXForFreq(f, 50, maxF) * plotW) + 0.5;
    const isXover = dualMode && f === 220;
    ctx.strokeStyle = isXover ? 'rgba(232, 74, 27, 0.65)' : 'rgba(17, 17, 17, 0.05)';
    if (isXover) ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(x, padT);
    ctx.lineTo(x, padT + plotH);
    ctx.stroke();
    ctx.setLineDash([]);

    ctx.fillStyle = isXover ? '#e84a1b' : '#666660';
    const lbl = f >= 1000 ? `${(f / 1000).toFixed(f % 1000 === 0 ? 0 : 1)}k` : `${f}`;
    ctx.fillText(isXover ? `${f} Hz` : lbl, x, padT + plotH + 15);
  });

  if (dualMode) {
    const splitX = padL + normXForFreq(crossoverFreq, 50, maxF) * plotW;
    ctx.fillStyle = '#e84a1b';
    ctx.textAlign = 'left';
    ctx.fillText('CHEST', padL + 6, padT + 11);
    ctx.fillStyle = '#2563eb';
    ctx.fillText('CLAVICLE', splitX + 8, padT + 11);
  }
  ctx.textAlign = 'left';
}

function traceSmoothCurve(ctx, pts) {
  if (pts.length < 2) return;
  ctx.moveTo(pts[0].x, pts[0].y);
  for (let i = 0; i < pts.length - 1; i++) {
    const xc = (pts[i].x + pts[i + 1].x) * 0.5;
    const yc = (pts[i].y + pts[i + 1].y) * 0.5;
    ctx.quadraticCurveTo(pts[i].x, pts[i].y, xc, yc);
  }
  const last = pts[pts.length - 1];
  ctx.lineTo(last.x, last.y);
}

function animateWaveform() {
  if (!waveformCtx || !waveformCanvas) return;

  const now = performance.now();
  const width = waveformCssWidth || 640;
  const height = waveformCssHeight || 220;
  const padL = 34;
  const padR = 14;
  const padT = 16;
  const padB = 26;
  const plotW = Math.max(100, width - padL - padR);
  const plotH = Math.max(80, height - padT - padB);
  const baseY = padT + plotH;
  const ctx = waveformCtx;

  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, width, height);

  const liveActive = isStreaming && !isMuted;
  if (isStreaming && !isMuted && now - lastAudioPacketAt > 400) {
    targetLowRms *= 0.88;
    targetHighRms *= 0.88;
    targetPeak *= 0.88;
    for (let i = 0; i < CURVE_BINS; i++) targetSpectrum[i] *= 0.84;
  } else if (!liveActive) {
    targetLowRms = 0;
    targetHighRms = 0;
    targetPeak = 0;
    targetSpectrum.fill(0);
  }

  // Instant zero-lag response (no mushy smoothing): immediate attack, crisp drop
  for (let i = 0; i < CURVE_BINS; i++) {
    const t = targetSpectrum[i];
    if (t >= smoothedSpectrum[i]) {
      smoothedSpectrum[i] = t; // zero attack lag
    } else {
      smoothedSpectrum[i] = Math.max(t, smoothedSpectrum[i] - 0.12); // fast linear drop
    }

    if (smoothedSpectrum[i] >= peakSpectrum[i]) {
      peakSpectrum[i] = smoothedSpectrum[i];
    } else {
      peakSpectrum[i] = Math.max(smoothedSpectrum[i], peakSpectrum[i] - 0.03);
    }
  }

  const outTarget = Math.max(targetLowRms, targetHighRms);
  smoothedOutRms = outTarget >= smoothedOutRms ? outTarget : Math.max(outTarget, smoothedOutRms - 0.1);
  if (targetPeak >= peakHold) {
    peakHold = targetPeak;
    peakHoldDecayAt = now + 180;
  } else if (now > peakHoldDecayAt) {
    peakHold = Math.max(targetPeak, peakHold - 0.05);
  }

  drawFreqReticle(ctx, padL, padR, padT, padB, width, height, crossoverEnabled);

  const sysLed = getSystemLedState();
  const maxF = Math.max(1000, sampleRate / 2);

  // Fine slim vertical bars (72 log-spaced bins, crisp edges, minimal stepping)
  const cols = CURVE_BINS;
  const barStep = plotW / cols;
  const barW = Math.max(2, Math.min(4, Math.floor(barStep * 0.46)));
  const offsetX = (barStep - barW) * 0.5;
  const quantStep = 2; // fine 2px vertical resolution

  for (let c = 0; c < cols; c++) {
    const x = Math.round(padL + c * barStep + offsetX);
    const freq = logFreqAt(c / (cols - 1), 50, maxF);
    const isLowBand = freq <= crossoverFreq;

    let activeColor = '#2563eb'; // LED 蓝 (playing)
    if (sysLed === 'busy') activeColor = '#e84a1b';
    else if (crossoverEnabled && isLowBand) activeColor = '#e84a1b'; // 品牌信号橙 (≤220 Hz)

    // Faint full-height guide slot behind every slim bar
    ctx.fillStyle = 'rgba(17, 17, 17, 0.04)';
    ctx.fillRect(x, padT, barW, plotH);

    if (!liveActive) {
      ctx.fillStyle = isMuted ? '#dc2626' : '#16a34a';
      ctx.fillRect(x, baseY - 3, barW, 3);
      continue;
    }

    const rawH = Math.round(smoothedSpectrum[c] * (plotH - 6));
    const barH = Math.max(2, Math.floor(rawH / quantStep) * quantStep);
    ctx.fillStyle = activeColor;
    ctx.fillRect(x, baseY - barH, barW, barH);

    // Crisp 2px carbon peak tick
    if (peakSpectrum[c] > 0.06) {
      const rawP = Math.round(peakSpectrum[c] * (plotH - 6));
      const peakH = Math.floor(rawP / quantStep) * quantStep;
      if (peakH > barH) {
        ctx.fillStyle = '#111111';
        ctx.fillRect(x, baseY - peakH - 2, barW, 2);
      }
    }
  }

  // Level meter DOM update
  const volBar = document.getElementById('volumeBar');
  const volPct = document.getElementById('volumePercent');
  const peakMarker = document.getElementById('peakHoldMarker');
  const peakEl = document.getElementById('peakValue');
  const clipEl = document.getElementById('clipIndicator');

  const displayLevel = liveActive ? Math.round(Math.min(100, perceptualBoost(smoothedOutRms) * 100)) : 0;
  if (displayLevel !== lastVolumeDisplayed) {
    lastVolumeDisplayed = displayLevel;
    if (volBar) {
      volBar.style.width = `${displayLevel}%`;
      volBar.style.background = displayLevel >= 88 ? '#dc2626' : (displayLevel >= 65 ? '#e84a1b' : '#2563eb');
    }
    if (volPct) volPct.textContent = (isStreaming && isMuted) ? '静音' : `${displayLevel}%`;
  }

  const displayPeak = liveActive ? Math.round(Math.min(100, peakHold * 100)) : 0;
  if (displayPeak !== lastPeakDisplayed) {
    lastPeakDisplayed = displayPeak;
    if (peakEl) peakEl.textContent = `${displayPeak}%`;
    if (peakMarker) {
      peakMarker.style.left = `${Math.min(98, displayPeak)}%`;
      peakMarker.style.opacity = displayPeak > 2 ? '1' : '0';
    }
    if (clipEl) clipEl.classList.toggle('visible', displayPeak >= 96);
  }

  requestAnimationFrame(animateWaveform);
}

// ==================== WEBSOCKET ====================

function initializeWebSocket() {
  if (typeof io === 'undefined') return;
  socket = io(`${API_BASE}/logs`);

  socket.on('audio_level', (data) => {
    if (!data) return;
    lastAudioPacketAt = performance.now();
    if (typeof data.crossover === 'boolean') crossoverEnabled = data.crossover;

    const outRms = typeof data.out_rms === 'number' ? data.out_rms : (data.rms || 0);
    targetLowRms = typeof data.low_rms === 'number' ? data.low_rms : outRms;
    targetHighRms = typeof data.high_rms === 'number' ? data.high_rms : outRms;
    targetPeak = typeof data.out_peak === 'number' ? data.out_peak : (data.peak || 0);

    if (Array.isArray(data.spectrum) && data.spectrum.length === CURVE_BINS) {
      for (let i = 0; i < CURVE_BINS; i++) {
        targetSpectrum[i] = Math.max(0, Math.min(1, Number(data.spectrum[i]) || 0));
      }
    } else if (Array.isArray(data.values) && data.values.length > 0) {
      const len = waveformSamples.length;
      const srcLen = data.values.length;
      for (let i = 0; i < len; i++) {
        const srcIdx = Math.min(srcLen - 1, Math.floor((i / len) * srcLen));
        waveformSamples[i] = Math.max(-1, Math.min(1, data.values[srcIdx] / 32768.0));
      }
      updateSpectrumFromSamples(waveformSamples);
    }
  });

  socket.on('device_stats', (data) => {
    if (data && data.stats) {
      deviceStats = data.stats;
      renderDevices();
      updateStreamingUI(isStreaming);
      updateVisualizerChrome();
    }
  });

  socket.on('devices_updated', (data) => {
    if (data && Array.isArray(data.devices)) {
      devices = data.devices;
      renderDevices();
      renderSetupDevices();
      updateCrossoverAvailability();
      updateSetupModeButtons();
      updateSetupSummary();
    }
  });

  socket.on('stream_status', (status) => {
    applyStreamStatus(status);
  });
}

function applyStreamStatus(status) {
  if (!status) return;
  isStreaming = Boolean(status.active);
  isMuted = Boolean(status.muted);
  if (typeof status.crossover_enabled === 'boolean') crossoverEnabled = status.crossover_enabled;
  if (typeof status.crossover_freq === 'number') crossoverFreq = status.crossover_freq;
  if (typeof status.crossover_supported === 'boolean') streamCrossoverSupported = status.crossover_supported;
  if (typeof status.rate === 'number' && status.rate > 0) sampleRate = status.rate;
  if (typeof status.setup_completed === 'boolean') setupCompleted = status.setup_completed;
  if (typeof status.volume_factor === 'number') volumeFactor = status.volume_factor;
  if (typeof status.last_audio_device_name === 'string') savedAudioDeviceName = status.last_audio_device_name;

  updateStreamingUI(isStreaming);
  updateVisualizerChrome();
  updateSetupModeButtons();

  const slider = document.getElementById('volumeSlider');
  const gainValue = document.getElementById('gainValue');
  const setupSlider = document.getElementById('setupVolumeSlider');
  const setupGain = document.getElementById('setupGainValue');
  if (slider) slider.value = volumeFactor.toFixed(1);
  if (gainValue) gainValue.textContent = `${volumeFactor.toFixed(1)}x`;
  if (setupSlider) setupSlider.value = volumeFactor.toFixed(1);
  if (setupGain) setupGain.textContent = `${volumeFactor.toFixed(1)}x`;

  const muteBtn = document.getElementById('muteBtn');
  if (muteBtn) {
    muteBtn.textContent = isMuted ? '已静音' : '静音';
    muteBtn.classList.toggle('btn-danger-outline', isMuted);
  }

  const crossoverSupported = updateCrossoverAvailability();
  const crossoverToggle = document.getElementById('crossoverToggle');
  if (crossoverToggle) crossoverToggle.checked = crossoverSupported && crossoverEnabled;

  const nrToggle = document.getElementById('noiseReductionToggle');
  if (nrToggle) {
    if (typeof status.noise_reduction === 'boolean') nrToggle.checked = status.noise_reduction;
    if (status.noise_reduction_available === false) nrToggle.disabled = true;
  }

  const voiceToggle = document.getElementById('voiceBoostToggle');
  if (voiceToggle) {
    if (typeof status.voice_boost === 'boolean') voiceBoostEnabled = status.voice_boost;
    voiceToggle.checked = Boolean(voiceBoostEnabled);
  }

  if (typeof status.crossover_freq === 'number') crossoverFreq = status.crossover_freq;
  if (typeof status.chest_gain === 'number') chestGain = status.chest_gain;
  if (typeof status.shoulder_gain === 'number') shoulderGain = status.shoulder_gain;
  if (typeof status.low_latency === 'boolean') lowLatencyEnabled = status.low_latency;
  const lowLatencyToggle = document.getElementById('lowLatencyToggle');
  if (lowLatencyToggle) lowLatencyToggle.checked = Boolean(lowLatencyEnabled);
  updateCrossoverAvailability();

  renderDevices();
}

// ==================== EVENTS ====================

function setupEventListeners() {
  // Navigation (single-page flow: Setup appears automatically on first start)
  document.getElementById('openSetupBtn')?.addEventListener('click', () => switchView('setup'));
  document.getElementById('skipSetupBtn')?.addEventListener('click', () => completeSetup());

  // Setup wizard controls
  [1, 2, 3].forEach((n) => {
    document.getElementById(`stepBtn${n}`)?.addEventListener('click', () => goToSetupStep(n));
  });
  document.getElementById('setupAutoScanBtn')?.addEventListener('click', runAutoSetup);
  document.getElementById('setupManualAddBtn')?.addEventListener('click', () => openModal('addDeviceModal'));
  document.getElementById('setupRefreshAudioBtn')?.addEventListener('click', loadAudioDevices);
  document.getElementById('setupNext1')?.addEventListener('click', () => goToSetupStep(2));
  document.getElementById('setupBack2')?.addEventListener('click', () => goToSetupStep(1));
  document.getElementById('setupNext2')?.addEventListener('click', () => goToSetupStep(3));
  document.getElementById('setupBack3')?.addEventListener('click', () => goToSetupStep(2));
  document.getElementById('setupAudioSelect')?.addEventListener('change', (e) => {
    const mainSel = document.getElementById('audioDeviceSelect');
    if (mainSel) mainSel.value = e.target.value;
    updateSetupSummary();
  });
  document.getElementById('setupModeMono')?.addEventListener('click', () => setCrossover(false));
  document.getElementById('setupModeDual')?.addEventListener('click', () => setCrossover(true));
  document.getElementById('setupVolumeSlider')?.addEventListener('input', (e) => onVolumeInput(e.target.value));
  document.getElementById('finishAndStartBtn')?.addEventListener('click', async () => {
    await completeSetup();
    await startStreaming();
  });

  // Console controls
  document.getElementById('refreshAudioBtn')?.addEventListener('click', loadAudioDevices);
  document.getElementById('startBtn')?.addEventListener('click', startStreaming);
  document.getElementById('stopBtn')?.addEventListener('click', stopStreaming);
  document.getElementById('scanBtn')?.addEventListener('click', scanDevices);
  document.getElementById('addDeviceBtn')?.addEventListener('click', () => openModal('addDeviceModal'));
  document.getElementById('saveDeviceBtn')?.addEventListener('click', saveNewDevice);
  document.getElementById('updateDeviceBtn')?.addEventListener('click', updateDevice);
  document.getElementById('addAllScannedBtn')?.addEventListener('click', addAllScannedDevices);
  document.getElementById('muteBtn')?.addEventListener('click', toggleMute);
  document.getElementById('volumeSlider')?.addEventListener('input', (e) => onVolumeInput(e.target.value));
  document.getElementById('crossoverToggle')?.addEventListener('change', (e) => setCrossover(e.target.checked));
  document.getElementById('noiseReductionToggle')?.addEventListener('change', toggleNoiseReduction);
  document.getElementById('lowLatencyToggle')?.addEventListener('change', toggleLowLatency);
  document.getElementById('crossoverFreqSlider')?.addEventListener('input', onCrossoverFreqInput);
  document.getElementById('chestGainSlider')?.addEventListener('input', onZoneGainInput);
  document.getElementById('shoulderGainSlider')?.addEventListener('input', onZoneGainInput);
  document.getElementById('testChestBtn')?.addEventListener('click', () => triggerTestTone('chest'));
  document.getElementById('testLeftBtn')?.addEventListener('click', () => triggerTestTone('left'));
  document.getElementById('testRightBtn')?.addEventListener('click', () => triggerTestTone('right'));
  document.getElementById('voiceBoostToggle')?.addEventListener('change', toggleVoiceBoost);

  document.getElementById('audioDeviceSelect')?.addEventListener('change', (e) => {
    const setupSel = document.getElementById('setupAudioSelect');
    if (setupSel) setupSel.value = e.target.value;
    updateSetupSummary();
  });

  // Modals close buttons & backdrop click
  document.querySelectorAll('[data-close]').forEach((btn) => {
    btn.addEventListener('click', () => closeModal(btn.getAttribute('data-close')));
  });
  document.querySelectorAll('.modal-backdrop').forEach((bd) => {
    bd.addEventListener('click', (e) => {
      if (e.target === bd) closeModal(bd.id);
    });
  });

  ['deviceName', 'deviceIP', 'devicePort'].forEach((id) => {
    document.getElementById(id)?.addEventListener('keypress', (e) => {
      if (e.key === 'Enter') saveNewDevice();
    });
  });
  ['editDeviceName', 'editDeviceIP', 'editDevicePort'].forEach((id) => {
    document.getElementById(id)?.addEventListener('keypress', (e) => {
      if (e.key === 'Enter') updateDevice();
    });
  });
}

// ==================== API ACTIONS ====================

async function runAutoSetup() {
  const btn = document.getElementById('setupAutoScanBtn');
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner"></span> 扫描中';
  }
  try {
    const res = await fetch(`${API_BASE}/api/auto-setup`, { method: 'POST' });
    const result = await res.json();
    if (result.success) {
      devices = result.devices || devices;
      if (result.audio_device?.name) savedAudioDeviceName = result.audio_device.name;
      await loadAudioDevices();
      renderDevices();
      renderSetupDevices();
      updateCrossoverAvailability();
      updateSetupModeButtons();
      updateSetupSummary();
      showToast(result.discovered_count > 0 ? `发现 ${result.discovered_count} 台设备` : '未发现新设备');
    } else {
      showToast(result.error || '扫描失败');
    }
  } catch {
    showToast('连接服务失败');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = '自动扫描';
    }
  }
}

function onVolumeInput(rawValue) {
  volumeFactor = parseFloat(rawValue);
  const label = `${volumeFactor.toFixed(1)}x`;
  const mainSlider = document.getElementById('volumeSlider');
  const setupSlider = document.getElementById('setupVolumeSlider');
  const gainEl = document.getElementById('gainValue');
  const setupGainEl = document.getElementById('setupGainValue');
  if (mainSlider) mainSlider.value = volumeFactor.toFixed(1);
  if (setupSlider) setupSlider.value = volumeFactor.toFixed(1);
  if (gainEl) gainEl.textContent = label;
  if (setupGainEl) setupGainEl.textContent = label;

  clearTimeout(volumeDebounceTimer);
  volumeDebounceTimer = setTimeout(async () => {
    try {
      await fetch(`${API_BASE}/api/audio/volume`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ volume_factor: volumeFactor }),
      });
    } catch {
      /* ignore transient */
    }
  }, 80);
}

async function toggleVoiceBoost(e) {
  const next = Boolean(e.target.checked);
  try {
    const res = await fetch(`${API_BASE}/api/audio/volume`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ voice_boost: next }),
    });
    const result = await res.json();
    if (result.success) {
      voiceBoostEnabled = Boolean(result.voice_boost);
      e.target.checked = voiceBoostEnabled;
      showToast(voiceBoostEnabled ? '已开启人声增强' : '已关闭人声增强');
    } else {
      e.target.checked = !next;
      showToast(result.error || '设置失败');
    }
  } catch {
    e.target.checked = !next;
    showToast('设置失败');
  }
}

async function toggleLowLatency(e) {
  const next = Boolean(e.target.checked);
  try {
    const res = await fetch(`${API_BASE}/api/audio/volume`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ low_latency: next }),
    });
    const result = await res.json();
    if (result.success) {
      lowLatencyEnabled = Boolean(result.low_latency);
      e.target.checked = lowLatencyEnabled;
      showToast(lowLatencyEnabled ? '已开启低延迟（重新开始播放后生效）' : '已切回稳定模式（重新开始播放后生效）');
    } else {
      e.target.checked = !next;
      showToast(result.error || '设置失败');
    }
  } catch {
    e.target.checked = !next;
    showToast('设置失败');
  }
}

function onCrossoverFreqInput(e) {
  const val = Math.round(parseFloat(e.target.value));
  const label = document.getElementById('crossoverFreqValue');
  if (label) label.textContent = `${val} Hz`;
  clearTimeout(crossoverFreqDebounceTimer);
  crossoverFreqDebounceTimer = setTimeout(async () => {
    try {
      const res = await fetch(`${API_BASE}/api/audio/crossover`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ freq: val }),
      });
      const result = await res.json();
      if (result.success) {
        crossoverFreq = result.crossover_freq;
        updateCrossoverAvailability();
        updateVisualizerChrome();
      } else {
        showToast(result.error || '分频点设置失败');
      }
    } catch {
      showToast('分频点设置失败');
    }
  }, 120);
}

function onZoneGainInput() {
  const chestSlider = document.getElementById('chestGainSlider');
  const shoulderSlider = document.getElementById('shoulderGainSlider');
  const chestValue = document.getElementById('chestGainValue');
  const shoulderValue = document.getElementById('shoulderGainValue');
  chestGain = chestSlider ? parseFloat(chestSlider.value) / 100 : chestGain;
  shoulderGain = shoulderSlider ? parseFloat(shoulderSlider.value) / 100 : shoulderGain;
  if (chestValue) chestValue.textContent = `${Math.round(chestGain * 100)}%`;
  if (shoulderValue) shoulderValue.textContent = `${Math.round(shoulderGain * 100)}%`;
  clearTimeout(zoneGainDebounceTimer);
  zoneGainDebounceTimer = setTimeout(async () => {
    try {
      await fetch(`${API_BASE}/api/audio/crossover`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ chest_gain: chestGain, shoulder_gain: shoulderGain }),
      });
    } catch {
      /* ignore transient */
    }
  }, 120);
}

async function triggerTestTone(channel) {
  try {
    const res = await fetch(`${API_BASE}/api/audio/test`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ channel }),
    });
    const result = await res.json();
    if (result.success) {
      const label = channel === 'chest' ? '胸部' : (channel === 'left' ? '左肩' : '右肩');
      showToast(`正在测试${label}`);
    } else {
      showToast(result.error || '测试失败');
    }
  } catch {
    showToast('测试失败');
  }
}

async function updateDeviceVolume(index, rawValue) {
  const d = devices[index];
  if (!d) return;
  const vol = parseFloat(rawValue);
  try {
    const res = await fetch(`${API_BASE}/api/devices/${index}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: d.name, ip: d.ip, port: d.port, volume: vol }),
    });
    const result = await res.json();
    if (result.success) {
      devices = result.devices;
      renderDevices();
      renderSetupDevices();
    } else {
      showToast(result.error || '强度设置失败');
    }
  } catch {
    showToast('强度设置失败');
  }
}

async function toggleMute() {
  const nextMuted = !isMuted;
  try {
    const res = await fetch(`${API_BASE}/api/audio/volume`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ muted: nextMuted }),
    });
    const result = await res.json();
    if (result.success) {
      isMuted = Boolean(result.muted);
      const muteBtn = document.getElementById('muteBtn');
      if (muteBtn) {
        muteBtn.textContent = isMuted ? '已静音' : '静音';
        muteBtn.classList.toggle('btn-danger-outline', isMuted);
      }
      updateStreamingUI(isStreaming);
      updateVisualizerChrome();
      showToast(isMuted ? '已静音' : '已恢复输出');
    }
  } catch {
    showToast('静音切换失败');
  }
}

async function setCrossover(enabled) {
  if (enabled && !isCrossoverSupported()) {
    const toggle = document.getElementById('crossoverToggle');
    if (toggle) toggle.checked = false;
    showToast('仅 V2 背心支持分频');
    return;
  }
  try {
    const res = await fetch(`${API_BASE}/api/audio/crossover`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: Boolean(enabled) }),
    });
    const result = await res.json();
    if (result.success) {
      crossoverEnabled = Boolean(result.crossover_enabled);
      if (typeof result.crossover_freq === 'number') crossoverFreq = result.crossover_freq;
      if (typeof result.chest_gain === 'number') chestGain = result.chest_gain;
      if (typeof result.shoulder_gain === 'number') shoulderGain = result.shoulder_gain;
      if (typeof result.crossover_supported === 'boolean') streamCrossoverSupported = result.crossover_supported;
      const toggle = document.getElementById('crossoverToggle');
      if (toggle) toggle.checked = isCrossoverSupported() && crossoverEnabled;
      updateCrossoverAvailability();
      updateSetupModeButtons();
      updateSetupSummary();
      updateVisualizerChrome();
      showToast(crossoverEnabled ? '已开启分频：胸部低频，左右肩高频' : '已切回全频');
      renderDevices();
    } else {
      const toggle = document.getElementById('crossoverToggle');
      if (toggle) toggle.checked = false;
      showToast(result.error || '模式切换失败');
    }
  } catch {
    showToast('模式切换失败');
  }
}

async function toggleNoiseReduction(e) {
  const enabled = e.target.checked;
  try {
    const res = await fetch(`${API_BASE}/api/noise-reduction`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    });
    const result = await res.json();
    if (result.success) {
      showToast(enabled ? '已开启降噪' : '已关闭降噪');
    } else {
      e.target.checked = !enabled;
      showToast(result.error || '降噪不可用');
    }
  } catch {
    e.target.checked = !enabled;
    showToast('降噪切换失败');
  }
}

async function loadDevices() {
  try {
    const res = await fetch(`${API_BASE}/api/devices`);
    devices = await res.json();
    renderDevices();
    renderSetupDevices();
    updateSetupSummary();
  } catch {
    showToast('加载设备失败');
  }
}

async function loadAudioDevices() {
  try {
    const res = await fetch(`${API_BASE}/api/audio-devices`);
    const data = await res.json();
    if (!Array.isArray(data)) return;
    audioDevices = data;
    syncAudioSelects();
    updateSetupSummary();
  } catch {
    showToast('加载音源失败');
  }
}

function syncAudioSelects() {
  const selects = [
    document.getElementById('audioDeviceSelect'),
    document.getElementById('setupAudioSelect'),
  ].filter(Boolean);

  selects.forEach((select) => {
    const prev = select.value;
    select.innerHTML = '<option value="">自动选择最佳音源...</option>';
    audioDevices.forEach((d) => {
      const opt = document.createElement('option');
      opt.value = d.index;
      const srcLabel = d.is_loopback ? '系统回环' : (d.is_virtual ? '系统音频' : '麦克风');
      opt.textContent = `${d.name} (${srcLabel})`;
      select.appendChild(opt);
    });
    if (audioDevices.length > 0) {
      const saved = savedAudioDeviceName ? audioDevices.find((d) => d.name === savedAudioDeviceName) : null;
      const keep = prev !== '' ? audioDevices.find((d) => String(d.index) === String(prev)) : null;
      const pick = saved || keep || audioDevices.find((d) => d.is_virtual) || audioDevices[0];
      select.value = pick.index;
    }
  });
}

function getDeviceLedMeta(deviceName) {
  // No live ACK when idle → state is unknown; do not show fake "ready"
  if (!isStreaming) return { key: 'idle', text: '未检测' };
  if (isMuted) return { key: 'offline', text: '已静音' };
  const st = deviceStats[deviceName];
  if (!st) return { key: 'idle', text: '等待中' };
  switch (st.status) {
    case 'connected':   return { key: 'playing', text: '播放中' };
    case 'buffer_full': return { key: 'busy', text: '缓冲满' };
    case 'timeout':     return { key: 'offline', text: '未连接' };
    case 'error':       return { key: 'offline', text: '异常' };
    default:            return { key: 'idle', text: '等待中' };
  }
}

function renderDevices() {
  const container = document.getElementById('deviceList');
  if (!container) return;
  updateCrossoverAvailability();

  // Update summary pill strictly using LED colors
  const countEl = document.getElementById('deviceCount');
  if (devices.length === 0) {
    setPillState('deviceSummaryPill', 'deviceSummaryDot', 'deviceCount', 'idle', '0 台');
    container.innerHTML = `
      <div class="empty-state">
        <p>还没有配置任何设备</p>
        <button type="button" class="btn btn-primary btn-sm" onclick="switchView('setup')">初始化</button>
      </div>`;
    return;
  }

  let playingCount = 0;
  let busyCount = 0;
  let offlineCount = 0;
  devices.forEach((d) => {
    const k = getDeviceLedMeta(d.name).key;
    if (k === 'playing') playingCount++;
    else if (k === 'busy') busyCount++;
    else if (k === 'offline') offlineCount++;
  });

  if (isStreaming) {
    const summaryKey = offlineCount > 0 ? 'offline' : (busyCount > 0 ? 'busy' : (playingCount > 0 ? 'playing' : 'idle'));
    setPillState('deviceSummaryPill', 'deviceSummaryDot', 'deviceCount', summaryKey, `${playingCount + busyCount}/${devices.length} 在线`);
  } else {
    setPillState('deviceSummaryPill', 'deviceSummaryDot', 'deviceCount', 'idle', `${devices.length} 台已配置`);
  }
  if (!countEl) return;

  container.innerHTML = devices.map((device, index) => {
    const meta = getDeviceLedMeta(device.name);
    const st = deviceStats[device.name];
    const fwInfo = getDeviceFirmwareInfo(device.name);
    const fwText = fwInfo ? firmwareLabel(fwInfo.firmware) : '';
    const fwTag = fwText
      ? `<span class="fw-tag ${fwText === 'V2' ? 'v2' : 'v1'}">${fwText}</span>`
      : '';
    const fwVersionRaw = fwInfo && fwInfo.firmware_version ? String(fwInfo.firmware_version).trim() : '';
    const fwVersionText = fwVersionRaw ? `v${fwVersionRaw.replace(/^v/i, '')}` : '';
    const fwVersionTag = fwVersionText
      ? `<span class="fw-tag ver">${escapeHtml(fwVersionText)}</span>`
      : '';
    const rttText = (isStreaming && st && st.avg_rtt_ms != null) ? `${st.avg_rtt_ms.toFixed(0)}ms` : '--';
    const lossText = (isStreaming && st && st.packets_sent >= 10) ? `${st.loss_pct.toFixed(1)}%` : '--';
    const dropText = (isStreaming && st) ? String(st.packets_dropped || 0) : '0';
    const rssiText = (st && st.rssi_dbm != null) ? `${st.rssi_dbm} dBm` : '--';
    const bufferText = (st && st.buffer_level != null) ? String(st.buffer_level) : '--';
    const deviceVolume = (typeof device.volume === 'number') ? device.volume : 1.0;

    return `
      <div class="device-card ${meta.key}">
        <div class="device-top">
          <div style="min-width:0;">
            <h3 class="device-name">${escapeHtml(device.name)}</h3>
            <div class="device-addr-row">
              <p class="device-addr">${escapeHtml(device.ip)}:${device.port}</p>
              ${fwTag}
              ${fwVersionTag}
            </div>
          </div>
          <div style="display:flex; gap:2px;">
            <button type="button" class="btn-icon" onclick="editDevice(${index})" title="编辑" aria-label="编辑">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>
            </button>
            <button type="button" class="btn-icon danger" onclick="deleteDevice(${index})" title="删除" aria-label="删除">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6"/></svg>
            </button>
          </div>
        </div>
        <div class="device-bottom">
          <div class="metrics">
            <span>RTT <strong>${rttText}</strong></span>
            <span>丢包 <strong>${lossText}</strong></span>
            <span>丢帧 <strong>${dropText}</strong></span>
            <span>信号 <strong>${rssiText}</strong></span>
            <span>缓冲 <strong>${bufferText}</strong></span>
          </div>
          <span class="status-pill ${meta.key}" style="height:22px; font-size:11px; padding:0 8px;">
            <span class="led-dot ${meta.key}"></span>
            <span>${meta.text}</span>
          </span>
        </div>
        <div style="display:flex; align-items:center; gap:8px; margin-top:8px;">
          <span class="mono" style="font-size:11px; color:var(--ink-muted);">本机强度</span>
          <input type="range" min="0" max="2" step="0.05" value="${deviceVolume.toFixed(2)}" onchange="updateDeviceVolume(${index}, this.value)" style="flex:1;">
          <span class="mono" style="font-size:11px; width:42px; text-align:right;">${deviceVolume.toFixed(2)}x</span>
        </div>
      </div>`;
  }).join('');
}

function renderSetupDevices() {
  const list = document.getElementById('setupDeviceList');
  if (!list) return;
  if (devices.length === 0) {
    list.innerHTML = `<div class="hint-box">还没有设备。打开背心电源，确认它和电脑在同一个 Wi-Fi，然后点「自动扫描」。</div>`;
    return;
  }
  list.innerHTML = devices.map((d, idx) => {
    const meta = getDeviceLedMeta(d.name);
    return `
      <div class="setup-list-row">
        <div style="display:flex; align-items:center; gap:10px;">
          <span class="led-dot ${meta.key}"></span>
          <div>
            <div style="font-size:13px; font-weight:600;">${escapeHtml(d.name)}</div>
            <div class="mono" style="font-size:11px; color:var(--ink-muted);">${escapeHtml(d.ip)}:${d.port}</div>
          </div>
        </div>
        <button type="button" class="btn-icon danger" onclick="deleteDevice(${idx})" title="移除">&times;</button>
      </div>`;
  }).join('');
}

// ==================== CRUD & SCAN ====================

async function saveNewDevice() {
  const name = document.getElementById('deviceName').value.trim();
  const ip = document.getElementById('deviceIP').value.trim();
  const port = parseInt(document.getElementById('devicePort').value, 10);
  if (!name || !ip || Number.isNaN(port)) return showToast('请填写完整设备信息');

  try {
    const res = await fetch(`${API_BASE}/api/devices`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, ip, port }),
    });
    const result = await res.json();
    if (result.success) {
      devices = result.devices;
      renderDevices();
      renderSetupDevices();
      updateSetupSummary();
      closeModal('addDeviceModal');
      document.getElementById('deviceName').value = '';
      document.getElementById('deviceIP').value = '';
      document.getElementById('devicePort').value = '6666';
      showToast(`已添加 ${name}`);
    } else {
      showToast(result.error || '添加失败');
    }
  } catch {
    showToast('添加失败');
  }
}

function editDevice(index) {
  currentEditIndex = index;
  const d = devices[index];
  document.getElementById('editDeviceName').value = d.name;
  document.getElementById('editDeviceIP').value = d.ip;
  document.getElementById('editDevicePort').value = d.port;
  openModal('editDeviceModal');
}

async function updateDevice() {
  if (currentEditIndex === null) return;
  const name = document.getElementById('editDeviceName').value.trim();
  const ip = document.getElementById('editDeviceIP').value.trim();
  const port = parseInt(document.getElementById('editDevicePort').value, 10);
  if (!name || !ip || Number.isNaN(port)) return showToast('请填写完整设备信息');

  try {
    const res = await fetch(`${API_BASE}/api/devices/${currentEditIndex}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, ip, port }),
    });
    const result = await res.json();
    if (result.success) {
      devices = result.devices;
      renderDevices();
      renderSetupDevices();
      updateSetupSummary();
      closeModal('editDeviceModal');
      currentEditIndex = null;
      showToast(`已更新 ${name}`);
    } else {
      showToast(result.error || '更新失败');
    }
  } catch {
    showToast('更新失败');
  }
}

async function deleteDevice(index) {
  const d = devices[index];
  if (!d || !confirm(`移除设备「${d.name}」？`)) return;
  try {
    const res = await fetch(`${API_BASE}/api/devices/${index}`, { method: 'DELETE' });
    const result = await res.json();
    if (result.success) {
      delete deviceStats[d.name];
      devices = result.devices;
      renderDevices();
      renderSetupDevices();
      updateSetupSummary();
      showToast(`已移除 ${d.name}`);
    } else {
      showToast(result.error || '移除失败');
    }
  } catch {
    showToast('移除失败');
  }
}

function isAlreadyAdded(d) {
  return devices.some((e) => e.ip === d.ip && e.port === d.port);
}

function renderScanResults() {
  const container = document.getElementById('scanResults');
  const addAllBtn = document.getElementById('addAllScannedBtn');
  const list = window.scannedDevices || [];

  if (list.length === 0) {
    addAllBtn?.classList.add('hidden');
    container.innerHTML = `<div class="hint-box">没有扫描到设备。确认背心已通电，并且和电脑在同一个 Wi-Fi。</div>`;
    return;
  }

  const newCount = list.filter((d) => !isAlreadyAdded(d)).length;
  if (addAllBtn) {
    addAllBtn.classList.toggle('hidden', newCount === 0);
    addAllBtn.textContent = `全部添加 (${newCount})`;
  }

  container.innerHTML = list.map((d, i) => {
    const exists = isAlreadyAdded(d);
    return `
      <div class="setup-list-row">
        <div style="display:flex; align-items:center; gap:10px;">
          <span class="led-dot idle"></span>
          <div>
            <div style="font-size:13px; font-weight:600;">${escapeHtml(d.name)}</div>
            <div class="mono" style="font-size:11px; color:var(--ink-muted);">${escapeHtml(d.ip)}:${d.port}</div>
          </div>
        </div>
        ${exists
          ? '<span class="status-pill ready" style="height:24px; font-size:11px;">已添加</span>'
          : `<button type="button" class="btn btn-primary btn-sm" onclick="addScannedDevice(${i})">添加</button>`}
      </div>`;
  }).join('');
}

async function scanDevices() {
  openModal('scanModal');
  document.getElementById('addAllScannedBtn')?.classList.add('hidden');
  document.getElementById('scanResults').innerHTML =
    '<div style="display:flex; align-items:center; justify-content:center; gap:8px; padding:48px 0; color:var(--ink-muted);"><span class="spinner"></span> 正在扫描，约 2-3 秒...</div>';
  try {
    const res = await fetch(`${API_BASE}/api/devices/scan`, { method: 'POST' });
    const result = await res.json();
    window.scannedDevices = result.success ? (result.devices || []) : [];
    renderScanResults();
  } catch {
    document.getElementById('scanResults').innerHTML = '<div class="hint-box" style="color:var(--led-offline);">扫描失败，请检查服务连接。</div>';
  }
}

async function addScannedDevice(index) {
  const d = (window.scannedDevices || [])[index];
  if (!d) return;
  try {
    const res = await fetch(`${API_BASE}/api/devices`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(d),
    });
    const result = await res.json();
    if (result.success) {
      devices = result.devices;
      renderDevices();
      renderSetupDevices();
      renderScanResults();
      updateSetupSummary();
      showToast(`已添加 ${d.name}`);
    } else {
      showToast(result.error || '添加失败');
    }
  } catch {
    showToast('添加失败');
  }
}

async function addAllScannedDevices() {
  const list = window.scannedDevices || [];
  try {
    const res = await fetch(`${API_BASE}/api/devices/batch`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ devices: list }),
    });
    const result = await res.json();
    if (result.success) {
      devices = result.devices;
      renderDevices();
      renderSetupDevices();
      renderScanResults();
      updateSetupSummary();
      showToast(`已新增 ${result.added.length} 台设备`);
    }
  } catch {
    showToast('批量添加失败');
  }
}

// ==================== STREAMING ====================

async function startStreaming() {
  if (streamActionInFlight) return;
  if (devices.length === 0) {
    showToast('请先添加至少一台背心');
    switchView('setup');
    return;
  }

  const select = document.getElementById('audioDeviceSelect');
  const payload = {};
  if (select && select.value !== '') {
    const idx = parseInt(select.value, 10);
    if (!Number.isNaN(idx)) payload.device_index = idx;
  }

  streamActionInFlight = true;
  const startBtn = document.getElementById('startBtn');
  if (startBtn) startBtn.disabled = true;

  try {
    const res = await fetch(`${API_BASE}/api/stream/start`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const result = await res.json();
    if (result.success) {
      deviceStats = {};
      if (result.status) applyStreamStatus(result.status);
      else {
        isStreaming = true;
        updateStreamingUI(true);
      }
      showToast('已开始播放');
    } else {
      if (startBtn) startBtn.disabled = false;
      showToast(result.error || '启动失败');
    }
  } catch {
    if (startBtn) startBtn.disabled = false;
    showToast('启动失败');
  } finally {
    streamActionInFlight = false;
  }
}

async function stopStreaming() {
  if (streamActionInFlight) return;
  streamActionInFlight = true;
  const stopBtn = document.getElementById('stopBtn');
  if (stopBtn) stopBtn.disabled = true;

  try {
    const res = await fetch(`${API_BASE}/api/stream/stop`, { method: 'POST' });
    const result = await res.json();
    if (result.success) {
      isStreaming = false;
      deviceStats = {};
      updateStreamingUI(false);
      updateVisualizerChrome();
      renderDevices();
      showToast('已停止播放');
    } else {
      if (stopBtn) stopBtn.disabled = !isStreaming;
      showToast(result.error || '停止失败');
    }
  } catch {
    if (stopBtn) stopBtn.disabled = !isStreaming;
    showToast('停止失败');
  } finally {
    streamActionInFlight = false;
  }
}

async function checkStreamStatus() {
  try {
    const res = await fetch(`${API_BASE}/api/stream/status`);
    const status = await res.json();
    applyStreamStatus(status);
  } catch {
    setPillState('statusPill', 'statusDot', 'statusText', 'offline', '服务离线');
  }
}

function updateStreamingUI(streaming) {
  const startBtn = document.getElementById('startBtn');
  const stopBtn = document.getElementById('stopBtn');
  if (startBtn) startBtn.disabled = streaming;
  if (stopBtn) stopBtn.disabled = !streaming;

  if (!streaming) {
    setPillState('statusPill', 'statusDot', 'statusText', 'idle', '待机');
    return;
  }

  const sysLed = getSystemLedState();
  let label = '等待响应';
  if (isMuted) label = '已静音';
  else if (sysLed === 'busy') label = '缓冲满';
  else if (sysLed === 'offline') label = '部分未连接';
  else if (sysLed === 'playing') label = '播放中';
  setPillState('statusPill', 'statusDot', 'statusText', sysLed, label);
}

// ==================== MODALS & TOAST ====================

function openModal(id) {
  document.getElementById(id)?.classList.add('open');
}

function closeModal(id) {
  document.getElementById(id)?.classList.remove('open');
}

function showToast(message) {
  const container = document.getElementById('toastContainer');
  if (!container) return;
  const el = document.createElement('div');
  el.className = 'toast';
  el.textContent = message;
  container.appendChild(el);
  setTimeout(() => {
    el.classList.add('hiding');
    setTimeout(() => el.remove(), 200);
  }, 2600);
}

function escapeHtml(text) {
  const div = document.createElement('div');
  div.textContent = String(text ?? '');
  return div.innerHTML;
}

setInterval(() => {
  if (!socket || !socket.connected) checkStreamStatus();
}, 4000);
