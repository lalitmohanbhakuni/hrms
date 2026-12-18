/* ═══════════════════════════════════════════════════════════════
   kiosk.js v7 — @vladmandic/human
   - Human result caching disabled (fresh embedding every frame)
   - stale / duplicate embeddings are never counted as hits
   - thresholds in ONE place (calibrate with calibrate_faces.py)
   - employee vectors auto-refresh while idle
   Works with kiosk_clock_api_REPLACE_v3.py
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
    // TUNING  (all thresholds live here)
    // SIM_MIN must equal KIOSK_FACE_SIM_MIN in Django settings.
    // Set SIM_MIN with calibrate_faces.py + your own stranger/photo tests.
    // ═══════════════════════════════════════════════════════
    const DEBUG             = true;   // PRODUCTION: set false (it shows scores on screen)
    const MATCH_INTERVAL_MS = 200;
    const HITS_NEEDED       = 4;      // fresh good frames for the SAME employee
    const SIM_MIN           = 0.70;   // provisional — calibrate!
    const SIM_MARGIN        = 0.06;   // best must beat 2nd-best EMPLOYEE by this
    const NEAR_MISS         = 0.05;   // same person just under SIM_MIN = skip frame, not reset
    const REAL_MIN          = 0.50;   // anti-spoof (photo/screen) — test with a photo!
    const LIVE_MIN          = 0.50;   // liveness score
    const BOX_SCORE_MIN     = 0.80;   // detector confidence
    const MIN_FACE_WIDTH    = 120;    // px
    const MAX_FACE_RATIO    = 0.50;   // face wider than 50% of frame = too close
    const MAX_ANGLE         = 0.35;   // rad (yaw / pitch)
    const MAX_MISSES        = 2;      // soft-gate bad frames tolerated before counter resets
    const ALLOW_STALE       = false;  // true = count identical (cached) embeddings (fallback only)
    const MAX_CAMERA_TIME_MS = 45000;
    const VECTOR_REFRESH_MS  = 120000; // reload employee vectors every 2 min while idle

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
    let prevEmb = null;
    let lastMatch = { id: null, count: 0, sims: [], embs: [], misses: 0 };

    function resetMatch() { lastMatch = { id: null, count: 0, sims: [], embs: [], misses: 0 }; }

    // ── Live clock ──
    setInterval(() => {
        clockEl.textContent = new Date().toLocaleTimeString('en-IN', { hour12: false });
    }, 1000);

    function setStatus(msg) { statusEl.innerHTML = msg; }

    // ═══════════════════════════════════════════════════════
    // SOUND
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
            cacheSensitivity: 0,          // 0 = never reuse results because "image looks similar"
            face: {
                enabled: true,
                detector:    { rotation: true, maxDetected: 2, minConfidence: 0.80, skipFrames: 0, skipTime: 0 },
                mesh:        { enabled: true },
                description: { enabled: true, skipFrames: 0, skipTime: 0 },   // fresh embedding every frame
                antispoof:   { enabled: true, skipFrames: 0, skipTime: 0 },
                liveness:    { enabled: true, skipFrames: 0, skipTime: 0 },
                emotion:     { enabled: false },
                iris:        { enabled: false },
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

    async function loadVectors(quiet) {
        if (!quiet) clockStatusEl.textContent = 'Loading employees...';
        try {
            const res = await fetch(data.vectors_url + '?token=' + encodeURIComponent(data.token));
            const json = await res.json();
            if (!res.ok) throw new Error(json.error || 'Failed');
            employees = json.employees || [];
            countEl.textContent = employees.length;

            const vecs = [], metas = [];
            employees.forEach(emp => {
                const meta = { id: emp.employee_id, name: emp.full_name };
                (emp.vectors || []).forEach(vec => {
                    if (Array.isArray(vec) && vec.length === 1024) {
                        vecs.push(new Float32Array(vec));
                        metas.push(meta);
                    }
                });
            });
            descriptorVectors = vecs;
            descriptorMeta = metas;

            clockStatusEl.textContent = `${employees.length} employees ready`;
        } catch (e) {
            console.error('[kiosk] Load vectors failed:', e);
            if (!quiet) clockStatusEl.textContent = 'Load failed';
        }
    }

    // ═══════════════════════════════════════════════════════
    // MATCHING — best score PER EMPLOYEE, then top-2 different employees
    // ═══════════════════════════════════════════════════════
    function matchEmployee(embedding) {
        const best = new Map();
        for (let i = 0; i < descriptorVectors.length; i++) {
            const sim = human.match.similarity(embedding, descriptorVectors[i]);
            const meta = descriptorMeta[i];
            const cur = best.get(meta.id);
            if (!cur || sim > cur.sim) best.set(meta.id, { sim, meta });
        }
        const ranked = [...best.values()].sort((a, b) => b.sim - a.sim);
        return { first: ranked[0], second: ranked[1] };
    }

    // exact-equality test: a cached embedding is byte-identical to the previous one
    function sameEmbedding(a, b) {
        if (!a || !b || a.length !== b.length) return false;
        let d = 0;
        for (let i = 0; i < a.length; i++) d += Math.abs(a[i] - b[i]);
        return d < 1e-9;
    }

    // ═══════════════════════════════════════════════════════
    // CAMERA  (640x480 — same as face-register.js)
    // ═══════════════════════════════════════════════════════
    async function startCamera() {
        try {
            if (currentStream) currentStream.getTracks().forEach(t => t.stop());
            currentStream = await navigator.mediaDevices.getUserMedia({
                video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: 'user' }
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
        const overlayCanvas = document.getElementById('kFaceOverlay');
        const ctx = overlayCanvas.getContext('2d');
        const f2 = (v) => (typeof v === 'number' ? v.toFixed(2) : 'n/a');
        const esc = (s) => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

        // ===== UI elements =====
        const progBar    = document.getElementById('kProgBar');
        const progText   = document.getElementById('kProgText');
        const matchBadge = document.getElementById('kMatchBadge');
        const matchPctEl = document.getElementById('kMatchPct');
        const matchSimEl = document.getElementById('kMatchSim');
        const distDot    = document.getElementById('kDistDot');
        const distZone   = document.getElementById('kDistZone');
        const distText   = document.getElementById('kDistText');
        const clamp01    = (v) => Math.max(0, Math.min(1, v));
        const need       = (txt) => (DEBUG ? ' (' + txt + ')' : '');   // hide thresholds from users

        // ===== progress: counts smoothly 0 -> 33 -> 66 -> 100 =====
        let shownPct = 0, animRaf = 0;
        function paint(p) {
            if (progBar)  progBar.style.width = p + '%';
            if (progText) progText.textContent = p + '%';
            if (matchPctEl) matchPctEl.textContent = p + '%';
            if (matchBadge) {
                matchBadge.classList.toggle('hidden', p === 0);
                matchBadge.style.background = p >= 100 ? '#10b981' : p >= 60 ? '#f59e0b' : '#6b7280';
            }
        }
        function animateTo(target, ms) {
            cancelAnimationFrame(animRaf);
            const from = shownPct, t0 = performance.now(), dur = ms || 300;
            (function tick(now) {
                const k = Math.min(1, (now - t0) / dur);
                shownPct = Math.round(from + (target - from) * k);
                paint(shownPct);
                if (k < 1) animRaf = requestAnimationFrame(tick);
            })(t0);
        }
        function setSim(p) { if (matchSimEl) matchSimEl.textContent = (p == null) ? '' : 'Face match ' + p + '%'; }

        // ===== distance meter =====
        function setDistance(faceW) {
            if (!distDot) return;
            const dMin = MIN_FACE_WIDTH;
            const dMax = video.videoWidth * MAX_FACE_RATIO;
            const lo = dMin * 0.5, hi = dMax * 1.15;
            const zl = clamp01((dMin - lo) / (hi - lo));
            const zr = clamp01((dMax - lo) / (hi - lo));
            distZone.style.left  = (zl * 100) + '%';
            distZone.style.width = ((zr - zl) * 100) + '%';
            distDot.style.display = 'block';
            distDot.style.left = (clamp01((faceW - lo) / (hi - lo)) * 100) + '%';
            if (faceW < dMin)      { distText.textContent = '⬆️ Too far — come closer'; distDot.style.background = '#ef4444'; }
            else if (faceW > dMax) { distText.textContent = '⬇️ Too close — move back'; distDot.style.background = '#ef4444'; }
            else                   { distText.textContent = '✅ Distance OK';           distDot.style.background = '#10b981'; }
        }
        function clearDistance() {
            if (distDot)  distDot.style.display = 'none';
            if (distText) distText.textContent = 'Stand in front of the camera';
        }

        function reset() { resetMatch(); animateTo(0, 150); setSim(null); }

        // ===== status text =====
        let lastHtml = '';
        function show(html) { if (html !== lastHtml) { lastHtml = html; setStatus(html); } }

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
                const txt = Object.keys(d).map(k => k + '=' + esc(d[k])).join(' ');
                dlog('[kiosk dbg]', msg, JSON.stringify(d));
                show(msg + '<br><small style="font-size:12px;opacity:.85">' + txt + '</small>');
            } else {
                show(msg);
            }
        }

        // soft failure: a bad frame does not wipe progress until MAX_MISSES in a row
        function soft(msg, d) {
            lastMatch.misses = (lastMatch.misses || 0) + 1;
            if (lastMatch.misses > MAX_MISSES) reset();
            say(msg, d);
        }

        paint(0); clearDistance();

        detectionInterval = setInterval(async () => {
            if (isDetecting || !modelsLoaded || !video.videoWidth || actionInProgress) return;

            if (Date.now() - cameraStartTime > MAX_CAMERA_TIME_MS) {
                setStatus('⏰ Timeout — please try again');
                cancelAction();
                return;
            }

            isDetecting = true;
            try {
                if (overlayCanvas.width !== video.videoWidth)   overlayCanvas.width  = video.videoWidth;
                if (overlayCanvas.height !== video.videoHeight) overlayCanvas.height = video.videoHeight;
                ctx.clearRect(0, 0, overlayCanvas.width, overlayCanvas.height);

                const t0 = performance.now();
                const result = await human.detect(video);
                const ms = Math.round(performance.now() - t0);

                if (actionInProgress || !detectionInterval) return;   // cancelled meanwhile

                const faces = result.face || [];

                // 1. No face
                if (faces.length === 0) {
                    target.classList.remove('detected');
                    reset(); clearDistance();
                    say('👤 Please look at the camera');
                    return;
                }

                // 2. Multiple faces
                if (faces.length > 1) {
                    reset(); clearDistance();
                    say('⚠️ Multiple faces detected. Only 1 person allowed.');
                    return;
                }

                const face = faces[0];
                const box = face.box; // [x, y, w, h]
                target.classList.add('detected');
                setDistance(box[2]);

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
                if (box[2] < MIN_FACE_WIDTH) { soft('🚶 Please come closer to the camera', base); return; }
                if (box[2] > video.videoWidth * MAX_FACE_RATIO) { soft('↔️ Please move back a little', base); return; }

                // 4. Mesh must exist (soft)
                if (!face.mesh || face.mesh.length === 0) {
                    soft('🚫 Face partially covered. Please remove hands/masks.', base);
                    return;
                }

                // 5. Anti-spoof (HARD) + liveness (soft)
                const isFake = realScore < REAL_MIN;
                ctx.strokeStyle = isFake ? '#ef4444' : '#10b981';
                ctx.lineWidth = 4;
                ctx.strokeRect(box[0], box[1], box[2], box[3]);

                if (isFake) {
                    drawLabel(ctx, box, 'FAKE DETECTED', '#ef4444');
                    reset();
                    say('🚫 Fake face detected' + need('need real ≥ ' + REAL_MIN), base);
                    return;
                }
                if (liveScore < LIVE_MIN) {
                    drawLabel(ctx, box, 'Checking...', '#f59e0b');
                    soft('👁 Hold still, look at camera' + need('need live ≥ ' + LIVE_MIN), base);
                    return;
                }

                // 6. Detector confidence (soft)
                if (face.boxScore < BOX_SCORE_MIN) {
                    soft('👤 Poor lighting. Please look straight.' + need('need box ≥ ' + BOX_SCORE_MIN), base);
                    return;
                }

                // 7. Head pose (soft)
                if (ang && (Math.abs(ang.yaw || 0) > MAX_ANGLE || Math.abs(ang.pitch || 0) > MAX_ANGLE)) {
                    soft('👤 Please look straight at the camera', base);
                    return;
                }

                // 8. Centering (soft)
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

                // 9b. Stale (cached) embedding? identical to previous frame -> do not count it
                const emb = Array.from(face.embedding);
                const stale = sameEmbedding(emb, prevEmb);
                prevEmb = emb;
                base.stale = stale ? 'YES' : 'no';
                if (stale && !ALLOW_STALE) {
                    say('👤 Hold still...', base);
                    return;
                }

                // 10. Match (per employee + runner-up check)
                const { first, second } = matchEmployee(emb);
                const mdbg = Object.assign({}, base, {
                    best: first ? f2(first.sim) : 'none',
                    second: second ? f2(second.sim) : 'none',
                    who: first ? first.meta.name : '-',
                });

                if (!first || first.sim < SIM_MIN) {
                    dlog('[Security] Rejected. best =', first ? first.sim.toFixed(3) : 'none');
                    drawLabel(ctx, box, 'Not recognized', '#f59e0b');
                    // same person already tracked and only slightly under threshold:
                    // skip this frame instead of wiping progress
                    if (first && lastMatch.id === first.meta.id && first.sim >= SIM_MIN - NEAR_MISS) {
                        soft('👤 Hold still...', mdbg);
                    } else {
                        reset();
                        say('👤 Face not recognized.' + need('need best ≥ ' + SIM_MIN), mdbg);
                    }
                    return;
                }
                if (second && (first.sim - second.sim) < SIM_MARGIN) {
                    dlog('[Security] Ambiguous. best=' + first.sim.toFixed(3) + ' second=' + second.sim.toFixed(3));
                    reset();
                    say('⚠️ Face confused. Look straight.', mdbg);
                    return;
                }

                const info = first.meta;
                drawLabel(ctx, box, info.name, '#10b981');

                // 11. Consecutive FRESH hits for the SAME employee
                if (lastMatch.id === info.id) {
                    lastMatch.count += 1;
                    lastMatch.sims.push(first.sim);
                    lastMatch.embs.push(emb);
                } else {
                    lastMatch = { id: info.id, count: 1, sims: [first.sim], embs: [emb], misses: 0 };
                }
                lastMatch.misses = 0;

                // progress steps: 1 hit = 33%, 2 hits = 66%, 3 hits = 100% (HITS_NEEDED = 3)
                const stepPct = lastMatch.count >= HITS_NEEDED
                    ? 100
                    : Math.floor((lastMatch.count * 100) / HITS_NEEDED);
                const avgSim = lastMatch.sims.reduce((a, b) => a + b, 0) / lastMatch.sims.length;

                animateTo(stepPct, 300);                         // counts 0->33, 33->66, 66->100
                setSim(Math.round(clamp01(avgSim) * 100));       // shown only for a recognized employee
                say('👤 Hold still… ' + stepPct + '%', mdbg);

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
                        animateTo(100, 200);
                        say('✅ Verified');
                        await new Promise(r => setTimeout(r, 350));   // let the user see 100%
                        console.log('[kiosk] client sim =', m.first.sim.toFixed(3), 'id =', info.id);
                        await sendAttendance(info, m.first.sim, avgEmb);
                    } else {
                        console.log('[Security] Averaged match failed. best =', m.first ? m.first.sim.toFixed(3) : 'none');
                        reset();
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
                case 'cooldown':     state = 'info';    icon = 'la-check-circle';       beep(500, 0.2); break;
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
        prevEmb = null;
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
        prevEmb = null;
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

    // newly registered faces appear without a manual page refresh
    setInterval(() => {
        if (modelsLoaded && !actionInProgress && !detectionInterval) loadVectors(true);
    }, VECTOR_REFRESH_MS);

    // ── INIT ──
    (async function init() {
        console.log('[kiosk] Init v7');
        clockStatusEl.textContent = 'Loading...';
        await loadModels();
        await loadVectors();
        showIdle();
    })();

})();