/* ═══════════════════════════════════════════════════════════════
   kiosk.js v6 — @vladmandic/human (hardened matching + averaged embedding)
   Works with kiosk_clock_api_fixed.py (server re-verifies identity)
   ═══════════════════════════════════════════════════════════════ */

(function () {
    'use strict';

    const data = JSON.parse(document.getElementById('kData').textContent);

    function getFingerprint() {
        try {
            return btoa(
                (screen.width + 'x' + screen.height) + '|' +
                new Date().getTimezoneOffset() + '|' +
                navigator.language + '|' +
                (navigator.hardwareConcurrency || 0)
            );
        } catch (e) { return 'unknown'; }
    }

    // ── Screens ──
    const idleScreen   = document.getElementById('kIdleScreen');
    const cameraScreen = document.getElementById('kCameraScreen');
    const panel        = document.getElementById('kPanel');

    // ── Buttons ──
    const btnIn     = document.getElementById('kBtnIn');
    const btnOut    = document.getElementById('kBtnOut');
    const cancelBtn = document.getElementById('kCancelBtn');

    // ── Camera ──
    const video    = document.getElementById('kVideo');
    const target   = document.getElementById('kTarget');
    const statusEl = document.getElementById('kStatus');

    // ── Panel ──
    const panelIcon = document.getElementById('kPanelIcon');
    const panelName = document.getElementById('kPanelName');
    const panelMsg  = document.getElementById('kPanelMsg');
    const panelTime = document.getElementById('kPanelTime');

    // ── Status ──
    const countEl       = document.getElementById('kCount');
    const clockStatusEl = document.getElementById('kClockStatus');
    const clockEl       = document.getElementById('kClock');

    // ═══════════════════════════════════════════════════════
    // TUNING — calibrate SIM_MIN with real data (see console logs)
    // Must be >= the server's KIOSK_FACE_SIM_MIN to be useful.
    // ═══════════════════════════════════════════════════════
    const MATCH_INTERVAL_MS = 250;
    const HITS_NEEDED       = 4;      // consecutive good frames for the SAME employee
    const SIM_MIN           = 0.80;   // best employee must reach this (Human similarity scale)
    const SIM_MARGIN        = 0.06;   // best must beat 2nd-best EMPLOYEE by this
    const REAL_MIN          = 0.30;   // anti-spoof score
    const LIVE_MIN          = 0.50;   // liveness score
    const BOX_SCORE_MIN     = 0.80;   // detector confidence
    const MIN_FACE_WIDTH    = 120;    // px — must be close to camera
    const MAX_ANGLE         = 0.35;   // rad — yaw / pitch limit
    const MAX_CAMERA_TIME_MS = 45000;

    // ── State ──
    let human = null;
    window.human = null;
    let employees = [];
    let descriptorVectors = [];   // Float32Array[]  (flat)
    let descriptorMeta = [];      // parallel: { id, name }
    let modelsLoaded = false;
    let currentStream = null;
    let detectionInterval = null;
    let resetTimer = null;
    let activeAction = null;
    let actionInProgress = false;
    let cameraStartTime = 0;
    let isDetecting = false;
    let lastMatch = { id: null, count: 0, sims: [], embs: [] };

    function resetMatch() { lastMatch = { id: null, count: 0, sims: [], embs: [] }; }

    // ── Live clock ──
    setInterval(() => {
        clockEl.textContent = new Date().toLocaleTimeString('en-IN', { hour12: false });
    }, 1000);

    function setStatus(msg) { statusEl.innerHTML = msg; }

    // ═══════════════════════════════════════════════════════
    // SOUND (single shared AudioContext — old code leaked one per beep)
    // ═══════════════════════════════════════════════════════
    let audioCtx = null;
    function beep(freq, duration) {
        try {
            if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
            if (audioCtx.state === 'suspended') audioCtx.resume();
            const osc = audioCtx.createOscillator();
            const gain = audioCtx.createGain();
            osc.connect(gain);
            gain.connect(audioCtx.destination);
            osc.frequency.value = freq;
            osc.type = 'sine';
            gain.gain.setValueAtTime(0.15, audioCtx.currentTime);
            gain.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime + duration);
            osc.start();
            osc.stop(audioCtx.currentTime + duration);
        } catch (e) { }
    }
    function beepSuccess() { beep(800, 0.15); setTimeout(() => beep(1200, 0.25), 150); }
    function beepError()   { beep(300, 0.4); }

    // ═══════════════════════════════════════════════════════
    // SCREEN SWITCHING
    // ═══════════════════════════════════════════════════════
    function showIdle() {
        idleScreen.classList.add('active');
        cameraScreen.classList.remove('active');
        panel.classList.remove('active');
    }
    function showCamera() {
        idleScreen.classList.remove('active');
        panel.classList.remove('active');
        cameraScreen.classList.add('active');
    }
    function showPanel(state, icon, name, msg, time) {
        idleScreen.classList.remove('active');
        cameraScreen.classList.remove('active');
        panel.className = 'k-panel state-' + state + ' active';
        panelIcon.innerHTML = '<i class="las ' + icon + '"></i>';
        panelName.textContent = name || '';
        panelMsg.textContent = msg || '';
        panelTime.textContent = time || '';
        panelTime.style.display = time ? 'inline-block' : 'none';
    }

    // ═══════════════════════════════════════════════════════
    // LOAD MODELS & EMPLOYEES
    // ═══════════════════════════════════════════════════════
    async function loadModels() {
        const config = {
            backend: 'webgl',
            modelBasePath: '/static/vendor/human/models',
            face: {
                enabled: true,
                detector: { rotation: true, maxDetected: 2, minConfidence: 0.80 }, // 2 so we can detect "multiple faces"
                mesh: { enabled: true },
                description: { enabled: true },
                antispoof: { enabled: true },
                liveness: { enabled: true },
                emotion: { enabled: false },
                iris: { enabled: false },
            },
            body: { enabled: false },
            hand: { enabled: false },
            gesture: { enabled: false },
        };

        human = new Human.Human(config);
        window.human = human;

        try {
            console.log('[kiosk] Loading Human models...');
            await human.load();
            await human.warmup();
            modelsLoaded = true;
            clockStatusEl.textContent = 'Ready';
            console.log('[kiosk] Models warmed up');
        } catch (e) {
            console.error('[kiosk] Model load failed:', e);
            clockStatusEl.textContent = 'Model load failed';
        }
    }

    async function loadVectors() {
        clockStatusEl.textContent = 'Loading employees...';
        try {
            const res = await fetch(data.vectors_url + '?token=' + encodeURIComponent(data.token));
            const json = await res.json();
            if (!res.ok) throw new Error(json.error || 'Failed');
            employees = json.employees || [];
            countEl.textContent = employees.length;

            descriptorVectors = [];
            descriptorMeta = [];
            employees.forEach(emp => {
                const meta = { id: emp.employee_id, name: emp.full_name };
                (emp.vectors || []).forEach(vec => {
                    if (Array.isArray(vec) && vec.length === 1024) {
                        descriptorVectors.push(new Float32Array(vec));
                        descriptorMeta.push(meta);
                    }
                });
            });

            clockStatusEl.textContent = `${employees.length} employees ready`;
        } catch (e) {
            console.error('[kiosk] Load vectors failed:', e);
            clockStatusEl.textContent = 'Load failed';
        }
    }

    // ═══════════════════════════════════════════════════════
    // MATCHING — best score PER EMPLOYEE, then compare top-2 different employees
    // ═══════════════════════════════════════════════════════
    function matchEmployee(embedding) {
        const best = new Map(); // id -> { sim, meta }
        for (let i = 0; i < descriptorVectors.length; i++) {
            const sim = human.match.similarity(embedding, descriptorVectors[i]);
            const meta = descriptorMeta[i];
            const cur = best.get(meta.id);
            if (!cur || sim > cur.sim) best.set(meta.id, { sim, meta });
        }
        const ranked = [...best.values()].sort((a, b) => b.sim - a.sim);
        return { first: ranked[0], second: ranked[1] };
    }

    // ═══════════════════════════════════════════════════════
    // CAMERA
    // ═══════════════════════════════════════════════════════
    async function startCamera() {
        try {
            if (currentStream) currentStream.getTracks().forEach(t => t.stop());
            currentStream = await navigator.mediaDevices.getUserMedia({
                video: { width: { ideal: 1280 }, height: { ideal: 720 }, facingMode: 'user' }
            });
            video.srcObject = currentStream;
            return true;
        } catch (e) {
            console.error('[kiosk] Camera error:', e);
            return false;
        }
    }

    function stopCamera() {
        if (currentStream) { currentStream.getTracks().forEach(t => t.stop()); currentStream = null; }
        if (video) video.srcObject = null;
    }

    // ═══════════════════════════════════════════════════════
    // DETECTION LOOP
    // ═══════════════════════════════════════════════════════
    function drawLabel(ctx, box, text, color) {
        ctx.font = 'bold 24px Arial';
        ctx.fillStyle = color;
        ctx.save();
        ctx.translate(box[0] + box[2], box[1] - 10);
        ctx.scale(-1, 1);               // video is mirrored via CSS
        ctx.textAlign = 'right';
        ctx.fillText(text, 0, 0);
        ctx.restore();
    }

    function startDetection() {
        const DEBUG      = true;  // shows scores on screen + (throttled) console
        const MAX_MISSES = 2;     // soft-gate failures tolerated before the hit counter resets
        const MAX_FACE_RATIO = 0.5;  // face wider than 50% of the frame = too close (set 1 to disable)
        const NEAR_MISS  = 0.05;  // same person scoring just under SIM_MIN = soft miss, not a reset

        const overlayCanvas = document.getElementById('kFaceOverlay');
        const ctx = overlayCanvas.getContext('2d');

        const f2 = (v) => (typeof v === 'number' ? v.toFixed(2) : 'n/a');

        // ── status line: only touch the DOM when the text really changed ──
        let lastHtml = '';
        function show(html) { if (html !== lastHtml) { lastHtml = html; setStatus(html); } }

        // ── console log, max once per 800 ms (logging every frame slows phones) ──
        let lastLogAt = 0;
        function dlog() {
            if (!DEBUG) return;
            const t = Date.now();
            if (t - lastLogAt < 800) return;
            lastLogAt = t;
            console.log.apply(console, arguments);
        }

        function say(msg, d) {
            if (DEBUG && d) {
                const txt = Object.keys(d).map(k => k + '=' + d[k]).join(' ');
                dlog('[kiosk dbg]', msg, JSON.stringify(d));
                show(msg + '<br><small style="font-size:12px;opacity:.85">' + txt + '</small>');
            } else {
                show(msg);
            }
        }

        // soft failure: one bad frame (blink, small head move, light flicker) does NOT
        // wipe the hit counter immediately; only after MAX_MISSES bad frames in a row.
        function soft(msg, d) {
            lastMatch.misses = (lastMatch.misses || 0) + 1;
            if (lastMatch.misses > MAX_MISSES) resetMatch();
            say(msg, d);
        }

        detectionInterval = setInterval(async () => {
            if (isDetecting || !modelsLoaded || !video.videoWidth || actionInProgress) return;

            if (Date.now() - cameraStartTime > MAX_CAMERA_TIME_MS) {
                setStatus('⏰ Timeout — please try again');
                cancelAction();
                return;
            }

            isDetecting = true;
            try {
                // only resize canvas when needed (resizing every frame is slow on phones)
                if (overlayCanvas.width !== video.videoWidth)   overlayCanvas.width  = video.videoWidth;
                if (overlayCanvas.height !== video.videoHeight) overlayCanvas.height = video.videoHeight;
                ctx.clearRect(0, 0, overlayCanvas.width, overlayCanvas.height);

                const t0 = performance.now();
                const result = await human.detect(video);
                const ms = Math.round(performance.now() - t0);

                // user may have cancelled / already submitted while detect() was running
                if (actionInProgress || !detectionInterval) return;

                const faces = result.face || [];

                // 1. No face
                if (faces.length === 0) {
                    target.classList.remove('detected');
                    resetMatch();
                    say('👤 Please look at the camera');
                    return;
                }

                // 2. Multiple faces
                if (faces.length > 1) {
                    resetMatch();
                    say('⚠️ Multiple faces detected. Only 1 person allowed.');
                    return;
                }

                const face = faces[0];
                const box = face.box; // [x, y, w, h]
                target.classList.add('detected');

                const realScore = typeof face.real === 'number' ? face.real : 0;
                const liveScore = typeof face.live === 'number' ? face.live : 0;
                const ang = face.rotation && face.rotation.angle;

                const base = {
                    real: f2(face.real), live: f2(face.live), box: f2(face.boxScore),
                    w: Math.round(box[2]),
                    yaw: f2(ang && ang.yaw), pitch: f2(ang && ang.pitch),
                    ms: ms,
                };

                // 3. Distance from camera (soft)
                if (box[2] < MIN_FACE_WIDTH) {
                    soft('🚶 Please come closer to the camera', base);
                    return;
                }
                // 3b. Too close (very close faces gave low anti-spoof scores in testing)
                if (box[2] > video.videoWidth * MAX_FACE_RATIO) {
                    soft('↔️ Please move back a little', base);
                    return;
                }

                // 4. Mesh must exist (soft)
                if (!face.mesh || face.mesh.length === 0) {
                    soft('🚫 Face partially covered. Please remove hands/masks.', base);
                    return;
                }

                // 5. Anti-spoof (HARD: reset immediately) + liveness (soft)
                const isFake = realScore < REAL_MIN;

                ctx.strokeStyle = isFake ? '#ef4444' : '#10b981';
                ctx.lineWidth = 4;
                ctx.strokeRect(box[0], box[1], box[2], box[3]);

                if (isFake) {
                    drawLabel(ctx, box, 'FAKE DETECTED', '#ef4444');
                    resetMatch();
                    say('🚫 Fake face detected (need real ≥ ' + REAL_MIN + ')', base);
                    return;
                }
                if (liveScore < LIVE_MIN) {
                    drawLabel(ctx, box, 'Checking...', '#f59e0b');
                    soft('👁 Hold still, look at camera (need live ≥ ' + LIVE_MIN + ')', base);
                    return;
                }

                // 6. Detector confidence (soft)
                if (face.boxScore < BOX_SCORE_MIN) {
                    soft('👤 Poor lighting. Please look straight. (need box ≥ ' + BOX_SCORE_MIN + ')', base);
                    return;
                }

                // 7. Head pose (soft)
                if (ang && (Math.abs(ang.yaw || 0) > MAX_ANGLE || Math.abs(ang.pitch || 0) > MAX_ANGLE)) {
                    soft('👤 Please look straight at the camera', base);
                    return;
                }

                // 8. Centering (soft, relative to video size)
                const dx = (box[0] + box[2] / 2) - video.videoWidth / 2;
                const dy = (box[1] + box[3] / 2) - video.videoHeight / 2;
                const tolX = video.videoWidth * 0.15;
                const tolY = video.videoHeight * 0.20;
                if (dx < -tolX) { soft('⬅️ Move slightly RIGHT', base); return; }
                if (dx >  tolX) { soft('➡️ Move slightly LEFT',  base); return; }
                if (dy < -tolY) { soft('⬇️ Move slightly DOWN',  base); return; }
                if (dy >  tolY) { soft('⬆️ Move slightly UP',    base); return; }

                // 9. Embedding must exist
                if (!face.embedding || face.embedding.length !== 1024) {
                    soft('👤 Hold still... (no embedding)', base);
                    return;
                }
                if (!descriptorVectors.length) {
                    say('⚠️ No employees loaded');
                    return;
                }

                // 10. Match (per employee + runner-up check) — HARD: always resets
                const { first, second } = matchEmployee(face.embedding);
                const mdbg = Object.assign({}, base, {
                    best: first ? f2(first.sim) : 'none',
                    second: second ? f2(second.sim) : 'none',
                    who: first ? first.meta.name : '-',
                });

                if (!first || first.sim < SIM_MIN) {
                    dlog('[Security] Rejected. best =', first ? first.sim.toFixed(3) : 'none');
                    drawLabel(ctx, box, 'Not recognized', '#f59e0b');
                    // Same person already being tracked and only slightly under the threshold:
                    // skip this frame (it is NOT added to the average) instead of wiping progress.
                    // The final decision still needs the averaged embedding >= SIM_MIN.
                    if (first && lastMatch.id === first.meta.id && first.sim >= SIM_MIN - NEAR_MISS) {
                        soft('👤 Hold still...', mdbg);
                    } else {
                        resetMatch();
                        say('👤 Face not recognized. (need best ≥ ' + SIM_MIN + ')', mdbg);
                    }
                    return;
                }
                if (second && (first.sim - second.sim) < SIM_MARGIN) {
                    dlog('[Security] Ambiguous. best=' + first.sim.toFixed(3) + ' second=' + second.sim.toFixed(3));
                    resetMatch();
                    say('⚠️ Face confused. Look straight.', mdbg);
                    return;
                }

                const info = first.meta;
                drawLabel(ctx, box, info.name, '#10b981');

                // 11. Consecutive hits for the SAME employee (collect embeddings)
                if (lastMatch.id === info.id) {
                    lastMatch.count += 1;
                    lastMatch.sims.push(first.sim);
                    lastMatch.embs.push(Array.from(face.embedding));
                } else {
                    lastMatch = { id: info.id, count: 1, sims: [first.sim], embs: [Array.from(face.embedding)], misses: 0 };
                }
                lastMatch.misses = 0;   // a good frame clears the miss budget

                say('👤 Hold still... ' + lastMatch.count + '/' + HITS_NEEDED, mdbg);

                if (lastMatch.count >= HITS_NEEDED) {
                    const n = lastMatch.embs.length;
                    const avgEmb = new Float32Array(1024);
                    for (const e of lastMatch.embs) {
                        for (let i = 0; i < 1024; i++) avgEmb[i] += e[i] / n;
                    }

                    const m = matchEmployee(avgEmb);
                    const ok = m.first && m.first.meta.id === info.id &&
                               m.first.sim >= SIM_MIN &&
                               (!m.second || (m.first.sim - m.second.sim) >= SIM_MARGIN);

                    if (ok) {
                        target.classList.add('matched');
                        console.log('[kiosk Data] client sim =', m.first.sim.toFixed(3), 'id =', info.id);
                        await sendAttendance(info, m.first.sim, avgEmb);
                    } else {
                        console.log('[Security] Averaged match failed. best =', m.first ? m.first.sim.toFixed(3) : 'none');
                        resetMatch();
                    }
                }
            } catch (e) {
                console.error('[kiosk] Detection error:', e);
            } finally {
                isDetecting = false;
            }
        }, MATCH_INTERVAL_MS);
    }
    

    function stopDetection() {
        if (detectionInterval) { clearInterval(detectionInterval); detectionInterval = null; }
    }

    // ═══════════════════════════════════════════════════════
    // API CALL
    // ═══════════════════════════════════════════════════════
    async function sendAttendance(info, similarity, embedding) {
        if (actionInProgress) return;
        actionInProgress = true;
        stopDetection();
        setStatus('<i class="las la-spinner la-spin"></i> Saving...');

        try {
            const res = await fetch(data.clock_url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-Kiosk-Client': 'nitohr-kiosk-v1' },
                body: JSON.stringify({
                    token: data.token,
                    employee_id: info.id,
                    action: activeAction,
                    confidence: similarity,                 // server ignores this and computes its own
                    descriptor: Array.from(embedding),
                    liveness_verified: true,
                    fingerprint: getFingerprint(),
                }),
            });

            const json = await res.json();

            if (!res.ok) {
                beepError();
                // Don't show the matched name when the server rejected the scan
                showResult('danger', 'la-exclamation-triangle', '', json.error || 'Failed', '');
                scheduleReset(5000);
                return;
            }

            let state = 'info', icon = 'la-check-circle';
            switch (json.action) {
                case 'in':           state = 'success'; icon = 'la-check-circle';       beepSuccess(); break;
                case 'out':          state = 'success'; icon = 'la-hand-peace';         beepSuccess(); break;
                case 'already_in':   state = 'info';    icon = 'la-info-circle';        beep(500, 0.2); break;
                case 'already_out':  state = 'info';    icon = 'la-info-circle';        beep(500, 0.2); break;
                case 'already_done': state = 'info';    icon = 'la-check-circle';       beep(500, 0.2); break;
                case 'cooldown':     state = 'info';    icon = 'la-clock';              beep(500, 0.2); break;
                case 'too_soon':     state = 'warning'; icon = 'la-hourglass-half';     beepError(); break;
                case 'not_in':       state = 'warning'; icon = 'la-exclamation-circle'; beepError(); break;
                default:             state = 'info';
            }

            showResult(state, icon, json.full_name, json.message, json.time);
            scheduleReset(25000);

        } catch (e) {
            console.error('[kiosk] API error:', e);
            beepError();
            showResult('danger', 'la-exclamation-triangle', '', 'Server error', '');
            scheduleReset(10000);
        }
    }

    function showResult(state, icon, name, msg, time) { stopCamera(); showPanel(state, icon, name, msg, time); }

    function clearResetTimer() { if (resetTimer) { clearTimeout(resetTimer); resetTimer = null; } }

    function scheduleReset(ms) {
        clearResetTimer();
        resetTimer = setTimeout(() => {
            resetTimer = null;
            actionInProgress = false;
            activeAction = null;
            resetMatch();
            target.classList.remove('detected', 'matched');
            showIdle();
        }, ms);
    }

    // ═══════════════════════════════════════════════════════
    // ACTION HANDLERS
    // ═══════════════════════════════════════════════════════
    async function startAction(action) {
        if (actionInProgress) return;
        if (!modelsLoaded || !descriptorVectors.length) { alert('Kiosk not ready. Please wait.'); return; }

        clearResetTimer();
        resetMatch();
        target.classList.remove('detected', 'matched');

        activeAction = action;
        actionInProgress = false;
        cameraStartTime = Date.now();
        showCamera();
        setStatus('<i class="las la-spinner la-spin"></i> Starting camera...');
        beep(600, 0.1);

        const ok = await startCamera();
        if (!ok) {
            beepError();
            showResult('danger', 'la-exclamation-triangle', '', 'Camera access denied', '');
            scheduleReset(5000);
            return;
        }

        setStatus('👤 Look at the camera');
        startDetection();
    }

    function cancelAction() {
        stopDetection();
        stopCamera();
        clearResetTimer();
        actionInProgress = false;
        activeAction = null;
        resetMatch();
        target.classList.remove('detected', 'matched');
        beep(400, 0.1);
        showIdle();
    }

    // ── EVENTS ──
    btnIn.addEventListener('click',  () => startAction('in'));
    btnOut.addEventListener('click', () => startAction('out'));
    cancelBtn.addEventListener('click', cancelAction);
    document.getElementById('kOkBtn').addEventListener('click', () => {
        clearResetTimer();
        actionInProgress = false;
        activeAction = null;
        resetMatch();
        showIdle();
    });

    // ── INIT ──
    (async function init() {
        console.log('[kiosk] Init');
        clockStatusEl.textContent = 'Loading...';
        await loadModels();
        await loadVectors();
        showIdle();
    })();

})();