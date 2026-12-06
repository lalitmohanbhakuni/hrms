# Run on the server (inside the venv, project folder):
#     python manage.py shell < calibrate_faces.py
#
# Uses YOUR OWN enrolled employees to measure:
#   - how similar one person's own templates are to each other   (genuine range)
#   - how similar DIFFERENT employees get to each other           (impostor range)
# SIM_MIN must sit ABOVE the impostor numbers and BELOW the genuine numbers.
# Needs at least 2 employees with registered faces.

import importlib, struct
import numpy as np

app = FaceCredential.__module__.rsplit('.', 1)[0]
dec = importlib.import_module(app + '.utils').decrypt_face_vector


def sim_matrix(A, B):
    """Human match.similarity (order 2, multiplier 25, min 0.2, max 0.8) for all pairs."""
    d2 = ((A[:, None, :] - B[None, :, :]) ** 2).sum(axis=2)
    norm = np.maximum(0.0, 100.0 - np.sqrt(25.0 * d2)) / 100.0
    return (np.clip(norm, 0.2, 0.8) - 0.2) / 0.6


emps = {}
for c in FaceCredential.objects.filter(is_active=True).select_related('employee'):
    vs = []
    for i in range(1, 6):
        b = getattr(c, 'vector_%d' % i)
        if not b:
            continue
        try:
            raw = dec(bytes(b))
            v = np.array(struct.unpack('1024f', raw), dtype=np.float32)
            if np.all(np.isfinite(v)):
                vs.append(v)
        except Exception as e:
            print('decode error', c.id, i, e)
    if vs:
        emps.setdefault(str(c.employee), []).extend(vs)

print('\n=== EMPLOYEES WITH FACES: %d ===' % len(emps))

genuine_means, genuine_mins = [], []
print('\n--- GENUINE (same person, template vs template) ---')
for name, vs in emps.items():
    A = np.vstack(vs)
    S = sim_matrix(A, A)
    iu = np.triu_indices(len(vs), k=1)
    if len(iu[0]) == 0:
        print('%-22s only %d template(s)' % (name, len(vs)))
        continue
    pair = S[iu]
    dup = int((pair >= 0.999).sum())
    genuine_means.append(pair.mean())
    genuine_mins.append(pair.min())
    print('%-22s templates=%d  min=%.2f  mean=%.2f  near-identical pairs=%d/%d'
          % (name, len(vs), pair.min(), pair.mean(), dup, len(pair)))

print('\n--- IMPOSTOR (different employees, best template pair) ---')
names = list(emps.keys())
inter = []
for i in range(len(names)):
    for j in range(i + 1, len(names)):
        S = sim_matrix(np.vstack(emps[names[i]]), np.vstack(emps[names[j]]))
        inter.append((float(S.max()), names[i], names[j]))
inter.sort(reverse=True)
for m, a, b in inter[:10]:
    print('%.2f   %s  <->  %s' % (m, a, b))

print('\n=== RESULT ===')
if not inter:
    print('Need at least 2 registered employees to measure the impostor range.')
else:
    max_inter = inter[0][0]
    print('Highest score between two DIFFERENT employees : %.2f' % max_inter)
    if genuine_means:
        print('Lowest same-person template pair              : %.2f' % min(genuine_mins))
        print('Average same-person template pair             : %.2f' % (sum(genuine_means) / len(genuine_means)))
    low = round(max_inter + 0.05, 2)
    print('\nSIM_MIN (kiosk.js) and KIOSK_FACE_SIM_MIN (settings) should be at least: %.2f' % low)
    print('Live scans score a little lower than template-vs-template, so keep it')
    print('well under the genuine numbers; confirm with real scans (DEBUG screen).')
    print('Few employees = weak sample. Re-run when more people are registered.')