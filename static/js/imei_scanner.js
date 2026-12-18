/**
 * RedCover IMEI & Barcode Camera Scanner (Browser + Standalone PWA)
 * - Uses native BarcodeDetector when available (Chrome/Android/PWA, works offline)
 * - Falls back to @zxing/library for iOS Safari / iOS PWA / Firefox
 * - Includes native camera photo fallback (capture="environment"), torch toggle & camera switch
 */
(function () {
    'use strict';

    const ZXING_CDN = 'https://cdn.jsdelivr.net/npm/@zxing/library@0.21.3/umd/index.min.js';

    let currentStream = null;
    let currentTrack = null;
    let torchOn = false;
    let scanningActive = false;
    let scanTimer = null;
    let zxingControls = null;
    let zxingLoadPromise = null;
    let videoDevices = [];
    let currentDeviceIdx = 0;

    let activeTargetEl = null;
    let activeOptions = { mode: 'search', autoSubmit: false, afterScanClick: null };
    let pendingNonImeiCode = null;
    let lastNonImeiTs = 0;

    function el(id) {
        return document.getElementById(id);
    }

    function esImeiLuhnValido(s) {
        if (!/^\d{15}$/.test(s)) return false;
        let sum = 0;
        for (let i = 0; i < 15; i++) {
            let d = parseInt(s.charAt(i), 10);
            if (i % 2 === 1) {
                d *= 2;
                if (d > 9) d -= 9;
            }
            sum += d;
        }
        return sum % 10 === 0;
    }

    function extraerCandidato(rawText) {
        const clean = String(rawText || '').trim();
        const matches15 = clean.match(/\d{15}/g);
        if (matches15 && matches15.length) {
            const luhnValid = matches15.find(esImeiLuhnValido);
            if (luhnValid) return { code: luhnValid, isImei: true };
            return { code: matches15[0], isImei: true };
        }
        const onlyDigits = clean.replace(/\D/g, '');
        if (/^\d{15}$/.test(onlyDigits)) {
            return { code: onlyDigits, isImei: true };
        }
        return { code: clean, isImei: false };
    }

    function playBeep() {
        try {
            const AudioCtx = window.AudioContext || window.webkitAudioContext;
            if (!AudioCtx) return;
            const ctx = new AudioCtx();
            const osc = ctx.createOscillator();
            const gain = ctx.createGain();
            osc.type = 'sine';
            osc.frequency.setValueAtTime(1180, ctx.currentTime);
            gain.gain.setValueAtTime(0.12, ctx.currentTime);
            gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.11);
            osc.connect(gain);
            gain.connect(ctx.destination);
            osc.start();
            osc.stop(ctx.currentTime + 0.12);
        } catch (e) { /* ignore audio errors */ }
        try {
            if (navigator.vibrate) navigator.vibrate(70);
        } catch (e) { /* ignore */ }
    }

    function setStatus(msg, isError) {
        const st = el('imeiScannerStatus');
        if (!st) return;
        st.textContent = msg;
        st.className = isError
            ? 'small fw-semibold text-danger text-center mt-2'
            : 'small text-muted text-center mt-2';
    }

    function hideWarning() {
        const w = el('imeiScannerWarning');
        if (w) w.classList.add('d-none');
        pendingNonImeiCode = null;
    }

    function showWarning(code) {
        const now = Date.now();
        if (pendingNonImeiCode === code && now - lastNonImeiTs < 2500) return;
        pendingNonImeiCode = code;
        lastNonImeiTs = now;
        const txt = el('imeiScannerWarnCode');
        const w = el('imeiScannerWarning');
        if (txt) txt.textContent = code;
        if (w) w.classList.remove('d-none');
    }

    function ensureZxing() {
        if (window.ZXing && window.ZXing.BrowserMultiFormatReader) {
            return Promise.resolve(window.ZXing);
        }
        if (zxingLoadPromise) return zxingLoadPromise;
        zxingLoadPromise = new Promise((resolve, reject) => {
            const s = document.createElement('script');
            s.src = ZXING_CDN;
            s.async = true;
            s.onload = () => {
                if (window.ZXing) resolve(window.ZXing);
                else reject(new Error('ZXing no se inicializó.'));
            };
            s.onerror = () => reject(new Error('No se pudo cargar el lector de códigos de barras.'));
            document.head.appendChild(s);
        });
        return zxingLoadPromise;
    }

    function stopStream() {
        scanningActive = false;
        if (scanTimer) {
            clearTimeout(scanTimer);
            scanTimer = null;
        }
        if (zxingControls && typeof zxingControls.stop === 'function') {
            try { zxingControls.stop(); } catch (e) {}
            zxingControls = null;
        }
        if (currentTrack && torchOn) {
            try { currentTrack.applyConstraints({ advanced: [{ torch: false }] }); } catch (e) {}
        }
        torchOn = false;
        const btnTorch = el('btnToggleTorch');
        if (btnTorch) {
            btnTorch.classList.remove('btn-warning', 'text-dark');
            btnTorch.classList.add('btn-outline-light');
        }
        if (currentStream) {
            currentStream.getTracks().forEach(t => {
                try { t.stop(); } catch (e) {}
            });
            currentStream = null;
        }
        currentTrack = null;
        const video = el('imeiScannerVideo');
        if (video) {
            try {
                video.pause();
                video.srcObject = null;
            } catch (e) {}
        }
    }

    function aplicarResultado(code) {
        if (!code) return;
        playBeep();
        const target = activeTargetEl;
        const opts = activeOptions;
        stopStream();

        const modalEl = el('modalEscanerIMEI');
        const inst = modalEl ? bootstrap.Modal.getInstance(modalEl) : null;
        if (inst) inst.hide();

        if (target) {
            target.value = code;
            target.focus();
            target.dispatchEvent(new Event('input', { bubbles: true }));
            target.dispatchEvent(new Event('change', { bubbles: true }));

            if (opts.afterScanClick) {
                const clickEl = document.querySelector(opts.afterScanClick);
                if (clickEl) setTimeout(() => clickEl.click(), 60);
            } else if (opts.autoSubmit && target.form) {
                setTimeout(() => target.form.submit(), 80);
            }
        }
    }

    function onDecodedRaw(rawText) {
        if (!scanningActive) return;
        const parsed = extraerCandidato(rawText);
        if (!parsed.code) return;

        if (activeOptions.mode === 'strict' && !parsed.isImei) {
            showWarning(parsed.code);
            return;
        }
        aplicarResultado(parsed.code);
    }

    async function refreshVideoDevices() {
        try {
            if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return;
            const devices = await navigator.mediaDevices.enumerateDevices();
            const cams = devices.filter(d => d.kind === 'videoinput');
            // Prefer rear cameras first
            const rears = cams.filter(d => /back|rear|trasera|environment/i.test(d.label));
            videoDevices = rears.length ? rears.concat(cams.filter(d => !rears.includes(d))) : cams;
            const btnCam = el('btnSwitchCamera');
            if (btnCam) {
                btnCam.classList.toggle('d-none', videoDevices.length <= 1);
            }
        } catch (e) { /* ignore */ }
    }

    async function startCamera(deviceId) {
        stopStream();
        hideWarning();

        const video = el('imeiScannerVideo');
        if (!video) return;

        const secureOk = window.isSecureContext || location.hostname === 'localhost' || location.hostname === '127.0.0.1';
        if (!secureOk || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
            setStatus('El navegador/PWA requiere HTTPS para cámara en vivo. Usa "Tomar Foto" abajo.', true);
            return;
        }

        setStatus('Iniciando cámara trasera...', false);

        const videoConstraints = deviceId
            ? { deviceId: { exact: deviceId }, width: { ideal: 1280 }, height: { ideal: 720 } }
            : { facingMode: { ideal: 'environment' }, width: { ideal: 1280 }, height: { ideal: 720 } };

        try {
            currentStream = await navigator.mediaDevices.getUserMedia({ video: videoConstraints, audio: false });
        } catch (err) {
            // Retry without ideal resolution in case an older phone rejects 1280x720
            try {
                currentStream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: 'environment' }, audio: false });
            } catch (err2) {
                setStatus('No se pudo acceder a la cámara (' + (err2.name || 'permiso denegado') + '). Usa "Tomar Foto".', true);
                return;
            }
        }

        video.setAttribute('playsinline', '');
        video.setAttribute('muted', '');
        video.muted = true;
        video.srcObject = currentStream;

        try {
            await video.play();
        } catch (e) { /* autoplay fallback */ }

        const tracks = currentStream.getVideoTracks();
        currentTrack = tracks.length ? tracks[0] : null;

        // Try enabling continuous autofocus & detect torch capability
        const btnTorch = el('btnToggleTorch');
        if (btnTorch) btnTorch.classList.add('d-none');

        if (currentTrack && typeof currentTrack.getCapabilities === 'function') {
            try {
                const caps = currentTrack.getCapabilities();
                if (caps.focusMode && caps.focusMode.includes('continuous')) {
                    currentTrack.applyConstraints({ advanced: [{ focusMode: 'continuous' }] }).catch(() => {});
                }
                if (caps.torch && btnTorch) {
                    btnTorch.classList.remove('d-none');
                }
            } catch (e) { /* ignore */ }
        }

        await refreshVideoDevices();
        scanningActive = true;
        setStatus('Apunta al código de barras del IMEI...', false);

        // Prefer native BarcodeDetector if available with Code 128 support
        let useNative = false;
        if ('BarcodeDetector' in window) {
            try {
                const supported = await window.BarcodeDetector.getSupportedFormats();
                if (supported && supported.includes('code_128')) {
                    useNative = true;
                }
            } catch (e) {
                useNative = false;
            }
        }

        if (useNative) {
            const detector = new window.BarcodeDetector({
                formats: ['code_128', 'code_39', 'code_93', 'ean_13', 'ean_8', 'itf', 'qr_code', 'data_matrix', 'codabar']
            });
            const loop = async () => {
                if (!scanningActive) return;
                try {
                    if (video.readyState >= 2) {
                        const codes = await detector.detect(video);
                        if (codes && codes.length) {
                            for (const c of codes) {
                                if (c.rawValue) {
                                    onDecodedRaw(c.rawValue);
                                    if (!scanningActive) return;
                                }
                            }
                        }
                    }
                } catch (e) { /* ignore frame error */ }
                if (scanningActive) {
                    scanTimer = setTimeout(loop, 120);
                }
            };
            loop();
        } else {
            try {
                const ZXing = await ensureZxing();
                const hints = new Map();
                if (ZXing.DecodeHintType && ZXing.BarcodeFormat) {
                    hints.set(ZXing.DecodeHintType.TRY_HARDER, true);
                    hints.set(ZXing.DecodeHintType.POSSIBLE_FORMATS, [
                        ZXing.BarcodeFormat.CODE_128,
                        ZXing.BarcodeFormat.CODE_39,
                        ZXing.BarcodeFormat.CODE_93,
                        ZXing.BarcodeFormat.EAN_13,
                        ZXing.BarcodeFormat.ITF,
                        ZXing.BarcodeFormat.QR_CODE,
                        ZXing.BarcodeFormat.DATA_MATRIX,
                    ]);
                }
                const reader = new ZXing.BrowserMultiFormatReader(hints);
                const canvas = document.createElement('canvas');
                const ctx = canvas.getContext('2d', { willReadFrequently: true });

                const zxingLoop = () => {
                    if (!scanningActive) return;
                    try {
                        if (video.readyState >= 2 && video.videoWidth > 0 && video.videoHeight > 0) {
                            canvas.width = video.videoWidth;
                            canvas.height = video.videoHeight;
                            ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
                            const img = new Image();
                            const dataUrl = canvas.toDataURL('image/jpeg', 0.85);
                            img.onload = async () => {
                                if (!scanningActive) return;
                                try {
                                    const res = await reader.decodeFromImageElement(img);
                                    if (res && res.getText) {
                                        onDecodedRaw(res.getText());
                                    }
                                } catch (e) { /* not found in this frame */ }
                                if (scanningActive) {
                                    scanTimer = setTimeout(zxingLoop, 180);
                                }
                            };
                            img.src = dataUrl;
                            return;
                        }
                    } catch (e) { /* ignore */ }
                    if (scanningActive) {
                        scanTimer = setTimeout(zxingLoop, 200);
                    }
                };
                zxingLoop();
            } catch (err) {
                setStatus('Usa el botón "Tomar Foto" para escanear el código.', true);
            }
        }
    }

    async function decodeFromFile(file) {
        if (!file) return;
        setStatus('Analizando imagen...', false);
        hideWarning();
        const url = URL.createObjectURL(file);
        try {
            const img = new Image();
            await new Promise((res, rej) => {
                img.onload = res;
                img.onerror = rej;
                img.src = url;
            });

            if ('BarcodeDetector' in window) {
                try {
                    const detector = new window.BarcodeDetector({
                        formats: ['code_128', 'code_39', 'code_93', 'ean_13', 'ean_8', 'itf', 'qr_code', 'data_matrix']
                    });
                    const codes = await detector.detect(img);
                    if (codes && codes.length && codes[0].rawValue) {
                        const parsed = extraerCandidato(codes[0].rawValue);
                        if (activeOptions.mode === 'strict' && !parsed.isImei) {
                            showWarning(parsed.code);
                        } else {
                            aplicarResultado(parsed.code);
                            return;
                        }
                    }
                } catch (e) { /* fallback to ZXing */ }
            }

            const ZXing = await ensureZxing();
            const hints = new Map();
            if (ZXing.DecodeHintType) hints.set(ZXing.DecodeHintType.TRY_HARDER, true);
            const reader = new ZXing.BrowserMultiFormatReader(hints);
            const res = await reader.decodeFromImageElement(img);
            if (res && res.getText) {
                const parsed = extraerCandidato(res.getText());
                if (activeOptions.mode === 'strict' && !parsed.isImei) {
                    showWarning(parsed.code);
                } else {
                    aplicarResultado(parsed.code);
                }
            } else {
                setStatus('No se detectó ningún código en la foto. Acerca más la etiqueta e intenta de nuevo.', true);
            }
        } catch (e) {
            setStatus('No se pudo leer el código de la foto. Intenta con mejor iluminación y enfoque.', true);
        } finally {
            URL.revokeObjectURL(url);
        }
    }

    function openScanner(target, options) {
        let targetEl = null;
        if (typeof target === 'string') {
            targetEl = document.querySelector(target);
        } else if (target && target.tagName === 'INPUT') {
            targetEl = target;
        } else if (target && target.closest) {
            const container = target.closest('.input-group, .saas-search-pill, .imei-input-group, .mb-2, .mb-3, .col-md-6, .col-12');
            if (container) targetEl = container.querySelector('input[type="text"], input:not([type="hidden"])');
        }

        if (!targetEl) return;

        activeTargetEl = targetEl;
        activeOptions = Object.assign({
            mode: targetEl.dataset.imeiMode || 'search',
            autoSubmit: targetEl.dataset.imeiSubmit === 'true',
            afterScanClick: targetEl.dataset.imeiClick || null
        }, options || {});

        const modalEl = el('modalEscanerIMEI');
        if (!modalEl) return;

        // Ensure scanner modal always opens above any currently open Bootstrap modal
        if (modalEl.parentElement !== document.body) {
            document.body.appendChild(modalEl);
        }
        const openModalsCount = document.querySelectorAll('.modal.show').length;
        modalEl.style.zIndex = 1090 + (openModalsCount * 20);

        const inst = bootstrap.Modal.getOrCreateInstance(modalEl);
        inst.show();

        setTimeout(() => {
            const backdrops = document.querySelectorAll('.modal-backdrop');
            if (backdrops.length) {
                const topBackdrop = backdrops[backdrops.length - 1];
                topBackdrop.style.zIndex = 1085 + (openModalsCount * 20);
            }
        }, 10);

        currentDeviceIdx = 0;
        startCamera(null);
    }

    document.addEventListener('DOMContentLoaded', () => {
        const modalEl = el('modalEscanerIMEI');
        if (modalEl) {
            modalEl.addEventListener('hidden.bs.modal', () => {
                stopStream();
                hideWarning();
            });
        }

        const btnTorch = el('btnToggleTorch');
        if (btnTorch) {
            btnTorch.addEventListener('click', async () => {
                if (!currentTrack) return;
                torchOn = !torchOn;
                try {
                    await currentTrack.applyConstraints({ advanced: [{ torch: torchOn }] });
                    btnTorch.classList.toggle('btn-warning', torchOn);
                    btnTorch.classList.toggle('text-dark', torchOn);
                    btnTorch.classList.toggle('btn-outline-light', !torchOn);
                } catch (e) {
                    torchOn = false;
                }
            });
        }

        const btnSwitch = el('btnSwitchCamera');
        if (btnSwitch) {
            btnSwitch.addEventListener('click', () => {
                if (videoDevices.length <= 1) return;
                currentDeviceIdx = (currentDeviceIdx + 1) % videoDevices.length;
                startCamera(videoDevices[currentDeviceIdx].deviceId);
            });
        }

        const fileInp = el('imeiScannerFileInput');
        if (fileInp) {
            fileInp.addEventListener('change', (e) => {
                const f = e.target.files && e.target.files[0];
                e.target.value = '';
                if (f) decodeFromFile(f);
            });
        }

        const btnUseAny = el('btnScannerUsarCodigo');
        if (btnUseAny) {
            btnUseAny.addEventListener('click', () => {
                if (pendingNonImeiCode) aplicarResultado(pendingNonImeiCode);
            });
        }
    });

    // Global delegated click for any [data-imei-scan] button
    document.addEventListener('click', (e) => {
        const btn = e.target.closest('[data-imei-scan]');
        if (!btn) return;
        e.preventDefault();
        const targetSel = btn.getAttribute('data-imei-target');
        const opts = {
            mode: btn.getAttribute('data-imei-mode') || undefined,
            autoSubmit: btn.hasAttribute('data-imei-submit') ? btn.getAttribute('data-imei-submit') === 'true' : undefined,
            afterScanClick: btn.getAttribute('data-imei-click') || undefined
        };
        Object.keys(opts).forEach(k => opts[k] === undefined && delete opts[k]);
        openScanner(targetSel || btn, opts);
    });

    // Stop camera cleanly if PWA goes to background
    document.addEventListener('visibilitychange', () => {
        if (document.hidden && scanningActive) {
            stopStream();
        }
    });
    window.addEventListener('pagehide', stopStream);

    window.abrirEscanerIMEI = openScanner;
})();
