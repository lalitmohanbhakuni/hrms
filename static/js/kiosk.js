/* ═══════════════════════════════════════════════════════════════
   kiosk.js v4 — Powered by @vladmandic/human (Fast & Accurate)
   ═══════════════════════════════════════════════════════════════ */

(function() {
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

    // Screens
    const idleScreen   = document.getElementById('kIdleScreen');
    const cameraScreen = document.getElementById('kCameraScreen');
    const panel        = document.getElementById('kPanel');

    // Buttons
    const btnIn     = document.getElementById('kBtnIn');
    const btnOut    = document.getElementById('kBtnOut');
    const cancelBtn = document.getElementById('kCancelBtn');

    // Camera
    const video    = document.getElementById('kVideo');
    const canvas   = document.getElementById('kCanvas');
    const target   = document.getElementById('kTarget');
    const statusEl = document.getElementById('kStatus');

    // Liveness
    const livenessOverlay  = document.getElementById('kLiveness');
    const livenessProgress = document.getElementById('kLivenessProgress');

    // Panel
    const panelIcon = document.getElementById('kPanelIcon');
    const panelName = document.getElementById('kPanelName');
    const panelMsg  = document.getElementById('kPanelMsg');
    const panelTime = document.getElementById('kPanelTime');

    // Status
    const countEl       = document.getElementById('kCount');
    const clockStatusEl = document.getElementById('kClockStatus');
    const clockEl       = document.getElementById('kClock');

    // ── State ──
    let human = null;
    window.human = null; // <-- Ye line add karein
    let employees = [];
    let descriptorVectors = []; // Flat array of Float32Array
    let descriptorMeta = [];    // Parallel array for ID and Name 
    let modelsLoaded = false;
    let currentStream = null;
    let detectionInterval = null;
    let activeAction = null;
    let actionInProgress = false;
    let livenessPassed = false;
    let lastMatch = { id: null, count: 0, timestamp: 0 };
    let cameraStartTime = 0;
    let isDetecting = false; 

    const MATCH_INTERVAL_MS   = 250;    
    const MIN_CONSECUTIVE_HITS = 3;     
    const LIVENESS_TIMEOUT_MS = 20000;
    const MAX_CAMERA_TIME_MS  = 45000;

    // ── Live clock ──
    setInterval(() => {
        const now = new Date();
        clockEl.textContent = now.toLocaleTimeString('en-IN', { hour12: false });
    }, 1000);

    function setStatus(msg) { statusEl.innerHTML = msg; }

    // ═══════════════════════════════════════════════════════
    // SOUND FEEDBACK
    // ═══════════════════════════════════════════════════════
    function beep(freq, duration) {
        try {
            const ctx = new (window.AudioContext || window.webkitAudioContext)();
            const osc = ctx.createOscillator();
            const gain = ctx.createGain();
            osc.connect(gain);
            gain.connect(ctx.destination);
            osc.frequency.value = freq;
            osc.type = 'sine';
            gain.gain.setValueAtTime(0.15, ctx.currentTime);
            gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + duration);
            osc.start();
            osc.stop(ctx.currentTime + duration);
        } catch (e) { }
    }
    function beepSuccess() { beep(800, 0.15); setTimeout(() => beep(1200, 0.25), 150); }
    function beepError() { beep(300, 0.4); }

    // ═══════════════════════════════════════════════════════
    // SCREEN SWITCHING
    // ═══════════════════════════════════════════════════════
    function showIdle() { idleScreen.classList.add('active'); cameraScreen.classList.remove('active'); panel.classList.remove('active'); }
    function showCamera() { idleScreen.classList.remove('active'); panel.classList.remove('active'); cameraScreen.classList.add('active'); }
    function showPanel(state, icon, name, msg, time) {
        idleScreen.classList.remove('active'); cameraScreen.classList.remove('active');
        panel.className = 'k-panel state-' + state + ' active';
        panelIcon.innerHTML = '<i class="las ' + icon + '"></i>';
        panelName.textContent = name || '';
        panelMsg.textContent = msg || '';
        panelTime.textContent = time || '';
        panelTime.style.display = time ? 'inline-block' : 'none';
    }

    // ═══════════════════════════════════════════════════════
    // LOAD MODELS & EMPLOYEES (HUMAN VERSION)
    // ═══════════════════════════════════════════════════════
    async function loadModels() {
        const config = {
            backend: 'webgl',
            modelBasePath: '/static/vendor/human/models',
            face: {
                enabled: true,
                // minConfidence 0.3 kiya taaki photo/video bhi detect ho sake
                detector: { rotation: true, maxDetected: 1, minConfidence: 0.80 }, 
                mesh: { enabled: true },         
                description: { enabled: true },  
                antispoof: { enabled: true },    // <-- FAKE DETECT karne ke liye TRUE
                emotion: { enabled: false },
                iris: { enabled: false },
                liveness: { enabled: true }      // <-- BLINK detect karne ke liye TRUE
            },
            body: { enabled: false },
            hand: { enabled: false }
        };

        human = new Human.Human(config);
        window.human = human; // <-- Ye line add karein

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
                emp.vectors.forEach(vec => {
                    descriptorVectors.push(new Float32Array(vec));
                    descriptorMeta.push(meta); // Same index par meta save hoga
                });
            });

            clockStatusEl.textContent = `${employees.length} employees ready`;
        } catch (e) {
            console.error('[kiosk] Load vectors failed:', e);
            clockStatusEl.textContent = 'Load failed';
        }
    }

    // ═══════════════════════════════════════════════════════
    // CAMERA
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
    // DETECTION LOOP (HUMAN VERSION)
    // ═══════════════════════════════════════════════════════
    function startDetection() {
        const overlayCanvas = document.getElementById('kFaceOverlay');
        const ctx = overlayCanvas.getContext('2d');
        let blinkCounter = 0;

        detectionInterval = setInterval(async () => {
            if (isDetecting || !modelsLoaded || !video.videoWidth) return;
            if (actionInProgress) return;

            if (Date.now() - cameraStartTime > MAX_CAMERA_TIME_MS) {
                setStatus('⏰ Timeout — please try again');
                cancelAction(); return;
            }

            isDetecting = true;
            try {
                overlayCanvas.width = video.videoWidth;
                overlayCanvas.height = video.videoHeight;
                ctx.clearRect(0, 0, overlayCanvas.width, overlayCanvas.height);

                const result = await human.detect(video);

                // CHECK 1: Face mila ya nahi
                if (!result.face || result.face.length === 0) {
                    target.classList.remove('detected');
                    setStatus('👤 Please look at the camera');
                    return;
                }

                // CHECK 2: Ek se zyada face toh nahi hain?
                if (result.face.length > 1) {
                    setStatus('⚠️ Multiple faces detected. Only 1 person allowed.');
                    return;
                }

                const face = result.face[0];
                const box = face.box; // [x, y, width, height]
                target.classList.add('detected');

                // ── CHECK 3: FACE SIZE (Door se check-in na ho) ──
                if (box[2] < 120) {
                    setStatus('🚶 Please come closer to the camera.');
                    return;
                }

                // ── CHECK 4: OCCLUSION DETECTION (Hand/Mask check) ──
                // Normal face ki height width se zyada hoti hai (H > W).
                // Agar koi aadha chehra chhupayega, toh box chaudi (W > H) ho jayegi.
                if (box[2] > box[3]) {
                    setStatus('🚫 Face covered. Please show your full face.');
                    return; 
                }

                // Human mesh check (Agar chehre ke points missing hain matlab kuch chhipa hai)
                if (!face.mesh || face.mesh.length === 0) {
                    setStatus('🚫 Face partially covered. Please remove hands/masks.');
                    return;
                }

                // Canvas Box Draw
                const isFake = (face.real === false); 
                const boxColor = isFake ? '#ef4444' : '#10b981';
                ctx.strokeStyle = boxColor; 
                ctx.lineWidth = 4;
                ctx.strokeRect(box[0], box[1], box[2], box[3]);

                // Text Draw
                ctx.font = 'bold 24px Arial';
                ctx.fillStyle = boxColor;
                let displayName = isFake ? 'FAKE DETECTED 🚫' : 'Verifying...';
                ctx.save();
                ctx.translate(box[0] + box[2], box[1] - 10);
                ctx.scale(-1, 1); 
                ctx.textAlign = 'right'; 
                ctx.fillText(displayName, 0, 0);
                ctx.restore();

                // CHECK 5: Fake (Photo/Video) Check
                if (isFake) {
                    setStatus('🚫 Fake Face Detected');
                    return; 
                }

                // CHECK 6: Center / Head Tracking
                const videoCenterX = video.videoWidth / 2;
                const videoCenterY = video.videoHeight / 2;
                const faceCenterX = box[0] + (box[2] / 2); 
                const faceCenterY = box[1] + (box[3] / 2);
                
                const toleranceX = 80;
                const toleranceY = 100;

                if (faceCenterX < videoCenterX - toleranceX) { setStatus('⬅️ Move slightly RIGHT'); return; }
                if (faceCenterX > videoCenterX + toleranceX) { setStatus('➡️ Move slightly LEFT'); return; }
                if (faceCenterY < videoCenterY - toleranceY) { setStatus('⬇️ Move slightly DOWN'); return; }
                if (faceCenterY > videoCenterY + toleranceY) { setStatus('⬆️ Move slightly UP'); return; }

                // CHECK 7: Blink / Liveness
                if (face.live !== undefined && face.live < 0.4) { 
                    setStatus('👁 Please BLINK to verify');
                    return;
                }

                // ── CHECK 8: SMART MATCHING (Top-2 Confusion Check) ──
                // ── CHECK 7: STRICT MATCHING (Bug Report Fix) ──
                setStatus('👤 Hold still...');
                
                // 1. Quality Checks
                if (face.boxScore < 0.85) {
                    setStatus('👤 Poor lighting. Please look straight.');
                    return;
                }
                if (face.real !== undefined && face.real < 0.70) {
                    setStatus('🚫 Fake Face Detected.');
                    return;
                }

                // 2. Flat Vector Array me match karo
                const match = human.match.find(face.embedding, descriptorVectors);

                // 3. Strict Threshold (0.78)
                if (!match || match.similarity < 0.78) {
                    setStatus('👤 Face not recognized. Move closer.');
                    if (match) console.log(`[Security] Rejected. Similarity: ${match.similarity.toFixed(3)}`);
                    lastMatch = { id: null, count: 0, timestamp: 0 };
                    return;
                }

                // 4. Meta Data se employee nikalo
                const info = descriptorMeta[match.index];

                // Condition 1: STRICT THRESHOLD 0.82 (82% se kam matlab reject)
                if (!bestMatch || bestMatch.similarity < 0.82) {
                    setStatus('👤 Face not recognized. Move closer.');
                    if (bestMatch) console.log(`[Security] Rejected. Low Similarity: ${bestMatch.similarity.toFixed(3)}`);
                    lastMatch = { id: null, count: 0, timestamp: 0 };
                    return;
                }

                // Condition 2: CONFUSION CHECK (Agar top 2 matches 5% ke andar hain)
                if (secondBestMatch && (bestMatch.similarity - secondBestMatch.similarity) < 0.05) {
                    setStatus('⚠️ Face confused. Look straight.');
                    console.log(`[Security] Confusion! Best: ${bestMatch.similarity.toFixed(3)}, Second: ${secondBestMatch.similarity.toFixed(3)}`);
                    lastMatch = { id: null, count: 0, timestamp: 0 };
                    return;
                }

                // Agar sab pass ho gaya
                // const info = JSON.parse(labeledDescriptors[bestMatch.index].label);
                
                ctx.clearRect(box[0], box[1] - 40, box[2], 40);
                ctx.save();
                ctx.translate(box[0] + box[2], box[1] - 10);
                ctx.scale(-1, 1);
                ctx.textAlign = 'right';
                ctx.fillStyle = '#10b981';
                ctx.fillText(info.name, 0, 0);
                ctx.restore();

                if (lastMatch.id === info.id) {
                    lastMatch.count += 1;
                } else {
                    lastMatch = { id: info.id, count: 1, timestamp: Date.now() };
                }

                // 3 baar lagatar match hone ke baad hi server ko bhejo
                if (lastMatch.count >= MIN_CONSECUTIVE_HITS) {
                    target.classList.add('matched');
                    await sendAttendance(info, match.similarity, face.embedding);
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
    async function sendAttendance(info, distance, embedding) {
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
                    confidence: distance,
                    descriptor: Array.from(embedding), // Human 1024D array
                    liveness_verified: true,
                    fingerprint: getFingerprint(),
                }),
            });

            const json = await res.json();

            if (!res.ok) {
                beepError();
                showResult('danger', 'la-exclamation-triangle', info.name, json.error || 'Failed', '');
                scheduleReset(8000); return;
            }

            let state = 'info', icon = 'la-check-circle';
            switch (json.action) {
                case 'in':           state='success'; icon='la-check-circle'; beepSuccess(); break;
                case 'out':          state='success'; icon='la-hand-peace';   beepSuccess(); break;
                case 'already_in':   state='info';    icon='la-info-circle';  beep(500,0.2); break;
                case 'already_out':  state='info';    icon='la-info-circle';  beep(500,0.2); break;
                case 'already_done': state='info';    icon='la-check-circle'; beep(500,0.2); break;
                case 'cooldown':     state='info';    icon='la-clock';        beep(500,0.2); break;
                case 'too_soon':     state='warning'; icon='la-hourglass-half'; beepError(); break;
                case 'not_in':       state='warning'; icon='la-exclamation-circle'; beepError(); break;
                default:             state='info';
            }

            showResult(state, icon, json.full_name, json.message, json.time);
            scheduleReset(25000);   

        } catch (e) {
            console.error('[kiosk] API error:', e);
            beepError();
            showResult('danger', 'la-exclamation-triangle', info.name, 'Server error', '');
            scheduleReset(10000);
        }
    }

    function showResult(state, icon, name, msg, time) { stopCamera(); showPanel(state, icon, name, msg, time); }
    function scheduleReset(ms) {
        setTimeout(() => {
            actionInProgress = false; activeAction = null;
            lastMatch = { id: null, count: 0, timestamp: 0 };
            showIdle();
        }, ms);
    }

    // ═══════════════════════════════════════════════════════
    // ACTION HANDLERS
    // ═══════════════════════════════════════════════════════
    async function startAction(action) {
        if (actionInProgress) return;
        if (!modelsLoaded || !labeledDescriptors.length) { alert('Kiosk not ready. Please wait.'); return; }

        activeAction = action; actionInProgress = false; cameraStartTime = Date.now();
        showCamera();
        setStatus('<i class="las la-spinner la-spin"></i> Starting camera...');
        beep(600, 0.1);

        const ok = await startCamera();
        if (!ok) {
            beepError(); showResult('danger', 'la-exclamation-triangle', '', 'Camera access denied', '');
            scheduleReset(5000); return;
        }

        setStatus('👁 Please blink to verify');
        startDetection();
    }

    function cancelAction() {
        stopDetection(); stopCamera(); actionInProgress = false; activeAction = null;
        lastMatch = { id: null, count: 0, timestamp: 0 };
        beep(400, 0.1); showIdle();
    }

    function resetLiveness() {
        livenessPassed = false;
        lastMatch = { id: null, count: 0, timestamp: 0 };
        target.classList.remove('detected', 'matched');
    }


    // EVENTS
    btnIn.addEventListener('click', () => startAction('in'));
    btnOut.addEventListener('click', () => startAction('out'));
    cancelBtn.addEventListener('click', cancelAction);
    document.getElementById('kOkBtn').addEventListener('click', () => {
        actionInProgress = false; activeAction = null; showIdle();
    });

    // INIT
    (async function init() {
        console.log('[kiosk] Init');
        clockStatusEl.textContent = 'Loading...';
        await loadModels();
        await loadVectors();
        showIdle();
    })();

})();