/* ═══════════════════════════════════════════════════════════════
   face-register.js v2 — @vladmandic/human (1024D)
   - same Human config / camera size as kiosk.js (templates match the kiosk pipeline)
   - quality gates (single face, size, light, pose, anti-spoof)
   - each of the 5 templates = average of 3 FRESH frames (not one lucky frame)
   - rejects stale/identical frames and a person who is not consistent
   Same HTML ids and same save payload as before.
   ═══════════════════════════════════════════════════════════════ */

(function () {
    'use strict';

    const data = JSON.parse(document.getElementById('frData').textContent);
    const video = document.getElementById('frVideo');
    const oval = document.getElementById('frOval');
    const camWrap = document.getElementById('frCamWrap');
    const instructionEl = document.getElementById('frInstruction');
    const captureBtn = document.getElementById('frCaptureBtn');
    const saveBtn = document.getElementById('frSaveBtn');
    const consent = document.getElementById('frConsent');
    const consentName = document.getElementById('frConsentName');
    const camSwitch = document.getElementById('frCamSwitch');
    const steps = document.querySelectorAll('.fr-step');

    // ── Settings ──
    const REQUIRED_SAMPLES   = 5;
    const FRAMES_PER_SAMPLE  = 3;      // fresh frames averaged into one template
    const FRAME_GAP_MS       = 350;
    const SAMPLE_TIMEOUT_MS  = 7000;
    const BOX_SCORE_MIN      = 0.85;
    const REAL_MIN           = 0.50;   // do not enrol a photo / screen
    const MAX_ANGLE          = 0.25;   // rad — keep poses close to what the kiosk accepts
    const MIN_W_RATIO        = 0.20;   // face width / frame width
    const MAX_W_RATIO        = 0.50;
    const CONSIST_MIN        = 0.55;   // new template must resemble the earlier ones (same person)

    const STEPS = [
        { label: 'Look straight at the camera',        icon: 'la-user' },
        { label: 'Turn head VERY slightly LEFT',       icon: 'la-arrow-left' },
        { label: 'Turn head VERY slightly RIGHT',      icon: 'la-arrow-right' },
        { label: 'Look straight, relax (neutral)',     icon: 'la-meh' },
        { label: 'Look straight, light smile 🙂',      icon: 'la-smile' },
    ];

    const vectors = [];
    let human = null;
    let modelsLoaded = false;
    let capturing = false;
    let bgBusy = false;
    let currentStream = null;
    let cameraFacing = 'user';

    const sleep = (ms) => new Promise(r => setTimeout(r, ms));

    function setInstruction(msg, type, icon) {
        const i = icon ? `<i class="las ${icon}"></i> ` : '';
        instructionEl.innerHTML = i + msg;
        instructionEl.className = 'fr-instruction' + (type ? ' ' + type : '');
    }

    function updateSteps() {
        steps.forEach((el, i) => {
            el.classList.remove('active', 'done');
            if (i < vectors.length) el.classList.add('done');
            else if (i === vectors.length) el.classList.add('active');
        });
    }

    function showStepPrompt() {
        const s = STEPS[vectors.length];
        if (s) setInstruction(s.label, 'success', s.icon);
    }

    // ─── Load HUMAN models (same settings as the kiosk) ───
    async function loadModels() {
        const config = {
            backend: 'webgl',
            modelBasePath: '/static/vendor/human/models',
            cacheSensitivity: 0,
            face: {
                enabled: true,
                detector:    { rotation: true, maxDetected: 2, minConfidence: 0.80, skipFrames: 0, skipTime: 0 },
                mesh:        { enabled: true },
                description: { enabled: true, skipFrames: 0, skipTime: 0 },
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

        try {
            console.log('[fr] Loading Human models...');
            await human.load();
            await human.warmup();
            modelsLoaded = true;
            captureBtn.disabled = false;
            updateSteps();
            showStepPrompt();
            console.log('[fr] Human models loaded');
        } catch (e) {
            console.error('[fr] Model load failed:', e);
            setInstruction('Failed to load models. Please refresh.', 'error', 'la-exclamation-triangle');
        }
    }

    // ─── Start camera (640x480, same as kiosk) ───
    async function startCamera(facing) {
        if (currentStream) currentStream.getTracks().forEach(t => t.stop());
        try {
            currentStream = await navigator.mediaDevices.getUserMedia({
                video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: facing || cameraFacing }
            });
            video.srcObject = currentStream;

            if ((facing || cameraFacing) === 'user') camWrap.classList.add('mirror');
            else camWrap.classList.remove('mirror');

            try {
                const devices = await navigator.mediaDevices.enumerateDevices();
                if (devices.filter(d => d.kind === 'videoinput').length > 1) camSwitch.style.display = 'flex';
            } catch (err) { /* ignore */ }

            console.log('[fr] Camera started:', facing || cameraFacing);
        } catch (e) {
            console.error('[fr] Camera error:', e);
            setInstruction('Camera access denied', 'error', 'la-exclamation-triangle');
        }
    }

    camSwitch.addEventListener('click', async () => {
        cameraFacing = cameraFacing === 'user' ? 'environment' : 'user';
        await startCamera(cameraFacing);
    });

    // ─── Oval colour loop (never overlaps a capture) ───
    function startDetectionLoop() {
        setInterval(async () => {
            if (!modelsLoaded || !video.videoWidth || capturing || bgBusy) return;
            bgBusy = true;
            try {
                const result = await human.detect(video);
                if (capturing) return;
                if (result.face && result.face.length > 0) oval.classList.add('detected');
                else oval.classList.remove('detected');
            } catch (e) { /* ignore */ }
            finally { bgBusy = false; }
        }, 500);
    }

    // ─── Quality gate: returns null if the frame is good, else a message ───
    function checkFrame(result) {
        const faces = result.face || [];
        if (faces.length === 0) return 'No face detected. Look at the camera.';
        if (faces.length > 1)   return 'Only ONE person should be in the frame.';

        const f = faces[0];
        const vw = video.videoWidth || 1;
        const ratio = f.box[2] / vw;
        const ang = f.rotation && f.rotation.angle;

        if (ratio < MIN_W_RATIO) return 'Move a little closer.';
        if (ratio > MAX_W_RATIO) return 'Move back a little.';
        if (!f.mesh || f.mesh.length === 0) return 'Face partly covered. Remove hands / mask.';
        if (f.boxScore < BOX_SCORE_MIN) return 'Light is poor. Face a light source and look at the camera.';
        if (typeof f.real === 'number' && f.real < REAL_MIN) return 'Real face not confirmed. Improve light, move back a little.';
        if (ang && (Math.abs(ang.yaw || 0) > MAX_ANGLE || Math.abs(ang.pitch || 0) > MAX_ANGLE)) {
            return 'Turn your head less — keep it close to straight.';
        }
        if (!f.embedding || f.embedding.length !== 1024) return 'Hold still...';
        return null;
    }

    function l1diff(a, b) {
        let d = 0;
        for (let i = 0; i < a.length; i++) d += Math.abs(a[i] - b[i]);
        return d;
    }

    function mean(arrs) {
        const out = new Array(1024).fill(0);
        for (const a of arrs) for (let i = 0; i < 1024; i++) out[i] += a[i] / arrs.length;
        return out;
    }

    // ─── Capture one template = average of FRAMES_PER_SAMPLE fresh good frames ───
    async function captureSample() {
        if (capturing) return;
        if (vectors.length >= REQUIRED_SAMPLES) {
            setInstruction('All samples captured. Please review and save.', 'success', 'la-check');
            return;
        }

        capturing = true;
        captureBtn.disabled = true;
        const stepNo = vectors.length;
        const frames = [];
        let lastProblem = '';
        let identical = 0;
        const t0 = Date.now();

        try {
            // let any background detect() finish first
            while (bgBusy) await sleep(30);

            while (frames.length < FRAMES_PER_SAMPLE && (Date.now() - t0) < SAMPLE_TIMEOUT_MS) {
                const result = await human.detect(video);
                const problem = checkFrame(result);

                if (problem) {
                    lastProblem = problem;
                    setInstruction(problem, 'error', 'la-exclamation-triangle');
                    await sleep(200);
                    continue;
                }

                const emb = Array.from(result.face[0].embedding);
                const prev = frames[frames.length - 1];
                if (prev && l1diff(prev, emb) < 1e-9) {      // byte-identical = cached/stale result
                    identical++;
                    await sleep(FRAME_GAP_MS);
                    continue;
                }

                frames.push(emb);
                setInstruction('Hold still... ' + frames.length + '/' + FRAMES_PER_SAMPLE, null, 'la-spinner');
                await sleep(FRAME_GAP_MS);
            }

            if (frames.length < FRAMES_PER_SAMPLE) {
                const why = identical > 3
                    ? 'Camera returned repeated identical frames. Reload the page and try again.'
                    : (lastProblem || 'Could not get a clear face. Try again.');
                setInstruction(why, 'error', 'la-exclamation-triangle');
                setTimeout(showStepPrompt, 2500);
                return;
            }

            const template = mean(frames);

            // same-person consistency vs. templates already accepted
            if (vectors.length > 0) {
                const sims = vectors.map(v => human.match.similarity(template, v));
                const avgSim = sims.reduce((a, b) => a + b, 0) / sims.length;
                console.log('[fr] consistency', sims.map(s => s.toFixed(2)), 'avg', avgSim.toFixed(2));
                if (avgSim < CONSIST_MIN) {
                    setInstruction('This sample does not match the earlier ones. Keep ONE person, same light, and try again.', 'error', 'la-exclamation-triangle');
                    setTimeout(showStepPrompt, 3000);
                    return;
                }
            }

            vectors.push(template);
            const idx = vectors.length;

            oval.classList.add('captured');
            setTimeout(() => oval.classList.remove('captured'), 400);
            updateSteps();
            console.log('[fr] Sample ' + idx + '/' + REQUIRED_SAMPLES + ' accepted (avg of ' + frames.length + ' frames)');

            if (idx < REQUIRED_SAMPLES) {
                const next = STEPS[idx];
                setInstruction('Sample ' + idx + '/' + REQUIRED_SAMPLES + ' captured ✓  →  ' + next.label, 'success', next.icon);
            } else {
                setInstruction('All ' + REQUIRED_SAMPLES + ' samples captured ✓  Please save.', 'success', 'la-check-circle');
            }
            updateSaveState();
        } catch (e) {
            console.error('[fr] Capture error:', e);
            setInstruction('Error capturing. Please try again.', 'error');
        } finally {
            capturing = false;
            captureBtn.disabled = vectors.length >= REQUIRED_SAMPLES;
        }
    }

    captureBtn.addEventListener('click', captureSample);

    function updateSaveState() {
        const ready = vectors.length === REQUIRED_SAMPLES
                   && consent.checked
                   && consentName.value.trim().length > 2;
        saveBtn.disabled = !ready;
    }
    consent.addEventListener('change', updateSaveState);
    consentName.addEventListener('input', updateSaveState);
    setInterval(updateSaveState, 400);

    // ─── Save to server (same payload as before) ───
    saveBtn.addEventListener('click', async () => {
        saveBtn.disabled = true;
        setInstruction('Saving...', null, 'la-spinner');

        try {
            const res = await fetch(data.save_url, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': data.csrf_token,
                },
                body: JSON.stringify({
                    employee_id:    data.employee_id,
                    vectors:        vectors,            // 5 templates x 1024
                    consent_name:   consentName.value.trim(),
                    model_version:  'human-3.3.6',
                }),
            });

            const json = await res.json();

            if (res.ok && json.success) {
                setInstruction('✓ ' + json.message, 'success', 'la-check-circle');
                setTimeout(() => { window.location.href = '/employees/' + data.user_id + '/'; }, 1500);
            } else {
                setInstruction('Error: ' + (json.error || 'Save failed'), 'error');
                saveBtn.disabled = false;
            }
        } catch (e) {
            console.error('[fr] Save error:', e);
            setInstruction('Network error. Please try again.', 'error');
            saveBtn.disabled = false;
        }
    });

    // ─── Init ───
    (async function init() {
        console.log('[fr] Init v2');
        await startCamera('user');
        await loadModels();
        startDetectionLoop();
    })();

})();