#!/usr/bin/env python3
# Status page and API for the Redline encode queue.
import gzip, json, os, re, shutil, signal, socket, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from common import *

PORT = int(os.environ.get('REDLINE_PORT', '8080'))
VIDEO_EXT = {'.mkv', '.mp4', '.m4v', '.avi', '.mov', '.ts', '.m2ts', '.wmv', '.mpg', '.mpeg', '.webm'}
DISK = {}
MACHINE = {}
SCAN = {'running': False, 'phase': '', 'listed': 0, 'total': 0, 'done': 0, 'probed': 0, 'current': '',
        'started': None, 'finished': None, 'error': None, 'root': '', 'stop': False}
LIB_LOCK = threading.Lock()

def lib_root(s):
    return safe(s['library_dir'] or s['media_root'], s)  # redline-fix46

def skip_list(s):  # redline-fix45: folders the user wants left out of the Library scan and the disc search
    return [x for x in str(s.get('library_exclude') or '').splitlines() if x.strip()]

def skipped(path, ex):
    # a full path skips that folder and everything under it; a plain name skips every folder with that name
    if not ex:
        return False
    parts = [c.lower() for c in path.split('/') if c]
    for e in ex:
        if e.startswith('/'):
            if path == e or path.startswith(e + '/'):
                return True
        elif e.lower() in parts:
            return True
    return False

def walk_videos(root, ex=()):
    for dp, dn, fn in os.walk(root):
        dn[:] = sorted(d for d in dn if not d.startswith('.') and d.upper() not in ('VIDEO_TS', 'BDMV') and not skipped(os.path.join(dp, d), ex))
        for f in sorted(fn):
            if not f.startswith('.') and os.path.splitext(f)[1].lower() in VIDEO_EXT:
                yield os.path.join(dp, f)
        if SCAN['stop']:
            return

def scan_worker():
    s = load_settings()
    SCAN.update(running=True, phase='listing', listed=0, total=0, done=0, probed=0, current='',
                started=time.time(), finished=None, error=None, stop=False)
    try:
        root = lib_root(s)
        SCAN['root'] = root
        if not reachable(root, s['drive_timeout']):
            raise ValueError('library folder %s is not reachable' % root)
        files = []
        for p in walk_videos(root, skip_list(s)):
            files.append(p)
            SCAN['listed'] = len(files)
        if SCAN['stop']:
            raise ValueError('stopped')
        SCAN.update(phase='reading', total=len(files))
        with LIB_LOCK:
            cache = read_json(LIBRARY, {})
        seen = set()
        for i, p in enumerate(files):
            if SCAN['stop']:
                raise ValueError('stopped')
            SCAN['current'] = p
            seen.add(p)
            try:
                st = os.stat(p)
            except OSError:
                continue
            old = cache.get(p)
            if not old or old.get('size') != st.st_size or old.get('mtime') != int(st.st_mtime) or any(x.get('dv') and 'dv_compat' not in x for x in old.get('streams') or []):  # redline-fix25: Dolby Vision files are read again once
                try:
                    info = probe(p)
                    entry = {'size': st.st_size, 'mtime': int(st.st_mtime), 'duration': info['duration'], 'streams': info['streams']}
                except Exception as e:
                    entry = {'size': st.st_size, 'mtime': int(st.st_mtime), 'error': str(e)[:200]}
                cache[p] = entry
                SCAN['probed'] += 1
                if SCAN['probed'] % 25 == 0:
                    with LIB_LOCK:
                        write_json(LIBRARY, cache)
            SCAN['done'] = i + 1
        prefix = root.rstrip('/') + '/'
        for p in list(cache):
            if p.startswith(prefix) and p not in seen:
                del cache[p]
        with LIB_LOCK:
            write_json(LIBRARY, cache)
    except Exception as e:
        SCAN['error'] = str(e)
    finally:
        SCAN.update(running=False, phase='', current='', finished=time.time(), stop=False)

def scan_start():
    if SCAN['running']:
        raise ValueError('a scan is already running')
    threading.Thread(target=scan_worker, daemon=True).start()
    time.sleep(0.2)
    return {'ok': True}

def scan_stop():
    SCAN['stop'] = True
    return {'ok': True}

def scan_status():
    return {k: v for k, v in SCAN.items() if k != 'stop'}

def lib_sync(s, root):
    # bring finished jobs into the library cache: read new outputs, forget deleted originals
    if SCAN['running'] or not reachable(root, s['drive_timeout']):
        return
    with LIB_LOCK:
        cache = read_json(LIBRARY, {})
        changed = False
        for e in history():
            if e.get('result') != 'ok':
                continue
            if e.get('original_deleted') and e.get('in') in cache:
                del cache[e['in']]
                changed = True
            out = e.get('out')
            if out and out not in cache and os.path.isfile(out):
                st = os.stat(out)
                try:
                    info = probe(out)
                    cache[out] = {'size': st.st_size, 'mtime': int(st.st_mtime), 'duration': info['duration'], 'streams': info['streams']}
                except Exception as ex:
                    cache[out] = {'size': st.st_size, 'mtime': int(st.st_mtime), 'error': str(ex)[:200]}
                changed = True
        if changed:
            write_json(LIBRARY, cache)

def library():
    s = load_settings()
    root = lib_root(s)
    prefix = root.rstrip('/') + '/'
    try:
        lib_sync(s, root)
    except Exception:
        pass
    with LIB_LOCK:
        cache = read_json(LIBRARY, {})
    ex = skip_list(s)  # redline-fix45
    ocfg = org_cfg()  # redline-fix100
    files = [dict(v, path=p, parts=name_parts(v.get('streams') or [], ocfg)) for p, v in sorted(cache.items(), key=lambda x: x[0].lower()) if p.startswith(prefix) and not skipped(p, ex)]
    kept = {}
    for e in history():
        if e.get('result') == 'ok' and not e.get('original_deleted') and not e.get('out_deleted') and e.get('in') in cache:
            kept[e['in']] = {'id': e.get('id'), 'mode': e.get('mode'),  # redline-fix38
                              'out': e.get('out'), 'verified': bool(e.get('verified')),
                             'saved': (e.get('insize') or 0) - (e.get('outsize') or 0)}
    done = {}  # redline-fix33: files Redline made (original gone or kept), with the date and who added the job
    # redline-fix34: the finished job files stay in queue/done when the finished list is cleared, so they tag older films too (date = when the job was added)
    dd = os.path.join(QUEUE, 'done')
    try:
        names = sorted(os.listdir(dd))
    except OSError:
        names = []
    for nm in names:
        if not nm.endswith('.json'):
            continue
        j = read_json(os.path.join(dd, nm), None) or {}
        o = j.get('output')
        if o and o in cache and o != j.get('input'):
            done[o] = {'id': nm[:-5], 'finished': j.get('created'), 'by': j.get('by')}
    for e in history():
        o = e.get('out')
        if e.get('result') == 'ok' and o and o in cache and not e.get('out_deleted') and o != e.get('in'):
            j = read_json(os.path.join(QUEUE, 'done', str(e.get('id')) + '.json'), None) or {}
            done[o] = {'id': e.get('id'), 'finished': e.get('finished'), 'by': j.get('by')}
    return {'root': root, 'files': files, 'kept': kept, 'done': done, 'dupkeep': read_json(DUPKEEP, []), 'orglast': org_last(), 'orgcfg': ocfg, 'orgpref': (read_json(ORGPREF, {}) or {}).get(root.rstrip('/'), [])}  # redline-fix78, fix91

def notify_test(r):
    import datetime
    urls, hook, msgs = str(r.get('urls', '')), str(r.get('webhook', '')).strip(), []  # redline-fix53: the webhook is tested too
    if not urls.strip() and not hook:
        raise ValueError('no notification URLs set')
    if urls.strip():
        ok, msg = notify(urls, 'Redline test', 'Test notification from Redline on %s.' % socket.gethostname())
        if not ok:
            raise ValueError(msg)
        msgs.append(msg)
    if hook:
        if len(hook) > 500 or not re.match(r'https?://\S+$', hook):
            raise ValueError('webhook URL must start with http:// or https:// and be on one line')
        ok, msg = webhook_post(hook, {'event': 'test', 'title': 'Redline test', 'message': 'Test message from Redline on %s.' % socket.gethostname(),
                                      'job': None, 'host': socket.gethostname(), 'time': datetime.datetime.now().astimezone().isoformat(timespec='seconds')})
        if not ok:
            raise ValueError('webhook: ' + msg)
        msgs.append('webhook ' + msg)
    return {'ok': True, 'message': ' '.join(msgs)}

def disk_watch():
    # checked in the background, so a hung network mount never blocks the page
    while True:
        root = load_settings()['media_root']
        if reachable(root, 10):
            try:
                du = shutil.disk_usage(root)
                DISK.update(root=root, total=du.total, free=du.free, ok=True, at=time.time())
            except OSError:
                DISK.update(root=root, ok=False, at=time.time())
        else:
            DISK.update(root=root, ok=False, at=time.time())
        time.sleep(30)

def read_first(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None

def cpu_sample():
    # container CPU time from cgroup v2, else /proc/stat; returns (busy seconds, wall or total seconds, cores)
    cores = len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else (os.cpu_count() or 1)
    mx = (read_first('/sys/fs/cgroup/cpu.max') or '').split()
    if len(mx) == 2 and mx[0] != 'max':
        cores = min(cores, max(1, round(int(mx[0]) / int(mx[1]))))
    cs = read_first('/sys/fs/cgroup/cpu.stat')
    if cs:
        for line in cs.splitlines():
            if line.startswith('usage_usec '):
                return int(line.split()[1]) / 1e6, time.monotonic() * cores, cores
    ps = read_first('/proc/stat')
    if ps:
        v = [int(x) for x in ps.splitlines()[0].split()[1:]]
        idle = v[3] + (v[4] if len(v) > 4 else 0)
        return sum(v) - idle, sum(v), cores
    return None

def mem_sample():
    # (used, total) bytes: cgroup v2 minus reclaimable file cache, else /proc/meminfo
    cur, mx = read_first('/sys/fs/cgroup/memory.current'), read_first('/sys/fs/cgroup/memory.max')
    mi = {}
    for line in (read_first('/proc/meminfo') or '').splitlines():
        k, _, v = line.partition(':')
        if v.strip().endswith('kB'):
            mi[k] = int(v.split()[0]) * 1024
    if cur:
        used = int(cur)
        for line in (read_first('/sys/fs/cgroup/memory.stat') or '').splitlines():
            if line.startswith('inactive_file '):
                used -= int(line.split()[1])
        total = int(mx) if mx and mx.strip() != 'max' else mi.get('MemTotal')
        return max(0, used), total
    if 'MemTotal' in mi and 'MemAvailable' in mi:
        return mi['MemTotal'] - mi['MemAvailable'], mi['MemTotal']
    return None, None

def gpu_sample():
    # per-client GPU engine busy time from DRM fdinfo (Intel i915/xe, AMD); {client: {engine: (ns, capacity)}}
    out = {}
    for pid in os.listdir('/proc'):
        if not pid.isdigit():
            continue
        try:
            fds = os.listdir('/proc/%s/fd' % pid)
        except OSError:
            continue
        for fd in fds:
            try:
                if not os.readlink('/proc/%s/fd/%s' % (pid, fd)).startswith('/dev/dri/'):
                    continue
                info = read_first('/proc/%s/fdinfo/%s' % (pid, fd)) or ''
            except OSError:
                continue
            kv = {}
            for line in info.splitlines():
                k, _, v = line.partition(':')
                kv[k.strip()] = v.strip()
            cid = kv.get('drm-client-id')
            if not cid:
                continue
            eng = {}
            for k, v in kv.items():
                if k.startswith('drm-engine-') and not k.startswith('drm-engine-capacity-') and v.endswith(' ns'):
                    name = k[len('drm-engine-'):]
                    try:
                        eng[name] = (int(v.split()[0]), int(kv.get('drm-engine-capacity-' + name, '1') or 1))
                    except ValueError:
                        pass
            if eng:
                out[(kv.get('drm-pdev', ''), cid)] = eng
    return out

GPU_NOTED = {}
def gpu_note(msg, every=600):
    # redline-fix98: one line in the service log (journalctl -u redline.service); the same kind of line at most every 10 minutes
    k, t = msg[:24], time.time()
    if t - GPU_NOTED.get(k, 0) < every:
        return
    GPU_NOTED[k] = t
    import sys
    sys.stderr.write('redline: ' + msg + '\n')
    sys.stderr.flush()

def machine_watch():
    prev = None
    gprev, gt = {}, None
    gmiss, gseen = 0, 0  # redline-fix98
    while True:
        try:
            s = cpu_sample()
            if s and prev and s[1] > prev[1]:
                MACHINE['cpu'] = round(max(0.0, min(100.0, (s[0] - prev[0]) / (s[1] - prev[1]) * 100)), 1)
            if s:
                MACHINE['cores'] = s[2]
            prev = s
            MACHINE['mem_used'], MACHINE['mem_total'] = mem_sample()
            up = read_first('/proc/uptime')
            MACHINE['uptime'] = float(up.split()[0]) if up else None
        except Exception:
            pass
        try:
            g, now = gpu_sample(), time.monotonic()
            load = {}
            if gt and now > gt:
                for c, eng in g.items():
                    for name, (ns, cap) in eng.items():
                        old = gprev.get(c, {}).get(name)
                        if old:
                            load[name] = load.get(name, 0.0) + max(0, ns - old[0]) / ((now - gt) * 1e9 * cap) * 100
            MACHINE['gpu'] = {k: round(min(100.0, v), 1) for k, v in load.items()}
            gprev, gt = g, now
            gseen = len(g)  # redline-fix98
        except Exception as e:
            MACHINE['gpu'] = {}
            gseen = -1
            gpu_note('GPU load read failed: %s: %s' % (type(e).__name__, e))  # redline-fix98
        try:  # redline-fix98: a job is encoding but no GPU load shows up
            cur = read_json(CURRENT, None) or {}
            gl = MACHINE.get('gpu') or {}
            if cur.get('phase') == 'encoding' and not cur.get('paused') and not any(v >= 1 for v in gl.values()):
                gmiss += 1
                if gmiss == 3:
                    gpu_note('no GPU load of 1 percent or more for %d s while a job is encoding (clients with GPU counters: %d, readings: %s)' % (gmiss * 5, gseen, gl), 0)
            else:
                if gmiss >= 3 and any(v >= 1 for v in gl.values()):
                    gpu_note('GPU load reading is back after %d s' % (gmiss * 5), 0)
                gmiss = 0
        except Exception:
            pass
        time.sleep(5)

def joblog():
    # redline-log: the whole log of the running job (last 1000000 bytes)
    cur = read_json(CURRENT, None) or {}
    path = cur.get('log', '')
    try:
        size = os.path.getsize(path)
    except OSError:
        return {'job': cur.get('job'), 'size': 0, 'text': ''}
    text = tail(path, 1000000)
    if size > 1000000:
        text = '(earlier lines cut)\n' + text.split('\n', 1)[-1]
    return {'job': cur.get('job'), 'size': size, 'text': text}

def tail(path, size=8192):
    try:
        with open(path, 'rb') as f:
            f.seek(0, 2)
            n = f.tell()
            f.seek(max(0, n - size))
            return f.read().decode('utf-8', 'replace')
    except OSError:
        return ''

def progress():
    vals = {}
    for line in tail(PROGRESS).splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            vals[k.strip()] = v.strip()
    return vals

def job_summary(jid):
    j = read_json(job_path(jid), None)
    if not j:
        return None
    return {'id': jid, 'in': j['input'], 'out': j['output'], 'mode': j.get('mode'), 'bitrate': j.get('bitrate'),
            'projected': j.get('projected'), 'src_size': j.get('src_size'), 'level': (j.get('level') or {}).get('title'),
            'xsubs': [x.get('title') or x.get('lang_name') for x in j.get('ext_subs') or []], 'disc': j.get('disc'), 'overwrite': bool(j.get('overwrite'))}  # redline-fix56

def status():
    s = load_settings()
    ctl = read_json(CONTROL, {})
    st = {'now': time.time(), 'host': socket.gethostname(), 'current': None,
          'run': bool(ctl.get('run')), 'stop_reason': ctl.get('reason'), 'runner': read_json(RUNNER, {}),
          'stall_seconds': s['stall_seconds'], 'delete_enabled': s['delete_original_enabled'], 'disk': DISK,
          'scan': scan_status(), 'machine': MACHINE}
    cur = read_json(CURRENT, None)
    if cur:
        p = progress()
        try:
            t = int(p.get('out_time_us', '0')) / 1e6
        except ValueError:
            t = 0.0
        dur = float(cur.get('duration') or 0)
        try:
            spd = float(p.get('speed', '').rstrip('x'))
        except ValueError:
            spd = 0.0
        try:
            cur['age'] = time.time() - os.path.getmtime(PROGRESS)
        except OSError:
            cur['age'] = None
        cur['paused'] = os.path.exists(PAUSED)
        cur['pos'] = t
        cur['percent'] = min(100.0, t / dur * 100) if dur else 0
        cur['fps'] = p.get('fps')
        cur['speed'] = spd
        cur['eta'] = (dur - t) / spd if spd > 0 and dur and not cur['paused'] else None
        try:
            cur['outsize'] = os.path.getsize(cur['out'] + PARTIAL)
        except OSError:
            cur['outsize'] = 0
        cur['logtail'] = '\n'.join(tail(cur.get('log', ''), 4096).splitlines()[-12:])
        try:
            cur['logsize'] = os.path.getsize(cur.get('log', ''))
        except OSError:
            cur['logsize'] = 0
        st['current'] = cur
    cj = cur.get('job') if cur else None
    st['queue'] = [x for x in (job_summary(j) for j in list_jobs() if j != cj) if x]
    hall = history()
    st['history'] = hall[-50:][::-1]
    bl = [e for e in hall if bulk_ok(e)]
    st['bulk'] = {'n': len(bl), 'size': sum(e.get('insize') or 0 for e in bl)}
    st['totals'] = tot_status()
    st['estimate'] = tot_estimate(st)
    return st

# redline-fix10: one flat JSON object for Home Assistant (REST sensor) and other tools
def ha_status():
    st = status()
    cur = st.get('current')
    if cur:
        state = 'paused' if cur.get('paused') else (cur.get('phase') or 'working')
        if state == 'encoding' and cur.get('age') is not None and cur['age'] > (st.get('stall_seconds') or 60):
            state = 'stalled'
    else:
        state = 'idle' if st.get('run') else 'stopped'
    # redline-fix52: warning matches the engine light on the dial
    warn = None
    if cur and cur.get('phase') == 'wait_source':
        warn = 'Waiting for source drive'
    elif cur and cur.get('phase') == 'wait_output':
        warn = 'Waiting for output drive'
    elif state == 'stalled':
        warn = 'No progress for %ds (drive or encoder stalled)' % round(cur.get('age') or 0)
    elif not st.get('run') and st.get('stop_reason'):
        warn = 'Queue stopped: %s' % st.get('stop_reason')
    def num(v):
        try:
            return round(float(v), 1)
        except (TypeError, ValueError):
            return None
    disk, tot, gpu = st.get('disk') or {}, (st.get('totals') or {}).get('all') or {}, st.get('machine', {}).get('gpu') or {}
    eta = cur.get('eta') if cur else None
    # redline-fix53: finish times, queue totals, failures and the running job's sizes
    import datetime
    def iso(t):
        return datetime.datetime.fromtimestamp(t).astimezone().isoformat(timespec='seconds')
    est = st.get('estimate') or {}
    cs = job_summary(cur.get('job')) if cur and cur.get('job') else None
    insz, proj = (cur.get('insize') or 0) if cur else 0, (cs or {}).get('projected') or 0
    bad = [e for e in history() if e.get('result') == 'failed']
    last = max(bad, key=lambda e: e.get('finished') or 0) if bad else None
    err = (last.get('error') or ('ffmpeg exited with code %s' % last['rc'] if last.get('rc') else 'see the job log')) if last else None
    return {'state': state, 'working': bool(cur), 'queue_started': bool(st.get('run')), 'stop_reason': st.get('stop_reason'),
            'job': os.path.basename(cur.get('out') or '') if cur else None,
            'percent': num(cur.get('percent')) if cur else None, 'eta_seconds': int(eta) if eta else None,
            'fps': num(cur.get('fps')) if cur else None, 'speed': num(cur.get('speed')) if cur else None,
            'queue_length': len(st.get('queue') or []), 'free_gb': num((disk.get('free') or 0) / 1e9) if disk.get('ok') else None,
            'freed_gb': num((tot.get('freed') or 0) / 1e9), 'ready_gb': num((tot.get('ready') or 0) / 1e9),
            'films_done': tot.get('done') or 0, 'gpu_render': gpu.get('render', 0), 'gpu_video': gpu.get('video', 0),
            'cpu': MACHINE.get('cpu'), 'host': st.get('host'),
            'warning': bool(warn), 'warning_text': warn,
            'eta_at': iso(st['now'] + eta) if eta else None,
            'queue_eta_seconds': int(est['left']) if est.get('known') else None, 'queue_eta_at': iso(est['finish']) if est.get('known') else None,
            'queue_size_gb': num(sum((q.get('src_size') or 0) for q in st.get('queue') or []) / 1e9),
            'queue_frees_gb': num((est.get('frees') or 0) / 1e9) if est.get('has') else None,
            'films_failed': len(bad), 'last_error': err,
            'last_error_job': os.path.basename(last.get('out') or last.get('in') or str(last.get('id'))) if last else None,
            'last_error_at': iso(last['finished']) if last and last.get('finished') else None,
            'input_gb': num(insz / 1e9) if cur else None, 'output_gb': num((cur.get('outsize') or 0) / 1e9) if cur else None,
            'projected_gb': num(proj / 1e9) if proj else None, 'size_ratio': round(proj / insz, 2) if proj and insz else None}

def browse(path):
    s = load_settings()
    rp = safe(path or s['library_dir'] or s['media_root'], s)  # redline-fix46
    root = os.path.realpath(s['media_root'])
    dirs, files, discs = [], [], []
    with os.scandir(rp) as it:
        for e in it:
            if e.name.startswith('.'):
                continue
            try:
                # redline-disc: .iso images and VIDEO_TS / BDMV folders are listed as discs
                dk = disc_kind_of(os.path.join(rp, e.name)) if e.name.upper() in ('VIDEO_TS', 'BDMV') or e.name.lower().endswith('.iso') else None
                if dk:
                    discs.append(disc_entry(os.path.join(rp, e.name), dk))
                elif e.is_dir():
                    dirs.append(e.name)
                elif os.path.splitext(e.name)[1].lower() in VIDEO_EXT:
                    files.append({'name': e.name, 'path': os.path.join(rp, e.name), 'size': e.stat().st_size})
            except OSError:
                pass
    dirs.sort(key=str.lower)
    files.sort(key=lambda f: f['name'].lower())
    return {'path': rp, 'parent': os.path.dirname(rp) if rp != root else None, 'dirs': [os.path.join(rp, d) for d in dirs], 'files': files,
            'discs': sorted(discs, key=lambda f: f['name'].lower())}

def norm(t):
    return re.sub(r'[._\-]+', ' ', t.lower())

def search(root, q):
    s = load_settings()
    rp = safe(root or s['library_dir'] or s['media_root'], s)  # redline-fix46
    words = norm(q).split()
    out = {'root': rp, 'dirs': [], 'files': [], 'discs': [], 'truncated': False}
    if not words:
        return out
    for dp, dn, fn in os.walk(rp):
        dn[:] = [d for d in dn if not d.startswith('.')]
        for d in list(dn):
            if d.upper() in ('VIDEO_TS', 'BDMV') and disc_kind_of(os.path.join(dp, d)):
                dn.remove(d)
                if all(w in norm(os.path.basename(dp) + ' ' + d) for w in words):
                    out['discs'].append(disc_entry(os.path.join(dp, d), disc_kind_of(os.path.join(dp, d)), rp))
                continue
            if all(w in norm(d) for w in words):
                out['dirs'].append(os.path.join(dp, d))
        for f in fn:
            if f.lower().endswith('.iso') and not f.startswith('.'):
                if all(w in norm(os.path.basename(dp) + ' ' + f) for w in words) and disc_kind_of(os.path.join(dp, f)):
                    out['discs'].append(disc_entry(os.path.join(dp, f), 'iso', rp))
                continue
            if f.startswith('.') or os.path.splitext(f)[1].lower() not in VIDEO_EXT:
                continue
            if all(w in norm(os.path.basename(dp) + ' ' + f) for w in words):
                fp = os.path.join(dp, f)
                try:
                    out['files'].append({'name': os.path.relpath(fp, rp), 'path': fp, 'size': os.path.getsize(fp)})
                except OSError:
                    pass
        if len(out['dirs']) + len(out['files']) + len(out['discs']) >= 200:
            out['truncated'] = True
            break
    out['dirs'].sort(key=str.lower)
    out['files'].sort(key=lambda f: f['name'].lower())
    out['discs'].sort(key=lambda f: f['name'].lower())
    return out

def sample(path, index, start, level='', title=''):
    # about 30 seconds of one audio track as stereo MP3, so the browser can play any codec
    s = load_settings()
    p = safe(path, s)
    if not reachable(p, s['drive_timeout']):
        raise ValueError('the file is not reachable right now')
    try:
        idx, st = int(index), max(0.0, float(start or 0))
    except ValueError:
        raise ValueError('bad track or start time')
    # redline-disc: a disc title is read with its own input options
    dpre, dsrc = [], p
    if title:
        try:  # redline-fix20: the Dialogue Leveler preview works on disc titles too
            dpre, dsrc = disc_input(p, disc_real_kind(p), int(title))
        except (TypeError, ValueError) as e:
            raise ValueError(str(e) or 'bad title number')
    af = []
    if level:
        # Dialogue Leveler preview: same chain, gain measured on this 30 second window
        try:
            lv = json.loads(level)
        except ValueError:
            raise ValueError('bad Dialogue Leveler settings')
        info = disc_title(p, int(title)) if title else probe(p)
        lv['src'] = idx
        job = level_job(lv, {x['index']: x for x in info['streams']}, s)
        m = level_measure(dsrc, idx, job['chain'], pre=['-ss', '%.1f' % st, '-t', '30'] + dpre)
        af = ['-af', level_final(job['chain'], m, job['lufs'])]
    try:
        r = subprocess.run(['nice', '-n', '10', 'ffmpeg', '-hide_banner', '-loglevel', 'error', '-ss', '%.1f' % st] + dpre + ['-i', dsrc,
                            '-map', '0:%d' % idx, '-t', '30', '-vn', '-sn'] + af + ['-ac', '2', '-c:a', 'libmp3lame', '-b:a', '128k',
                            '-f', 'mp3', 'pipe:1'], capture_output=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise ValueError('reading the sample took too long')
    if r.returncode or not r.stdout:
        raise ValueError('could not read audio track %d: %s' % (idx, (r.stderr.decode('utf-8', 'replace').strip().splitlines() or ['ffmpeg failed'])[-1][:200]))
    return r.stdout

def probe_safe(path):
    s = load_settings()
    return probe(safe(path, s))

def out_folder(r, s, default_dir):  # redline-fix63: the folder a job writes to: the one chosen on the page, plus an optional new folder inside it
    odir = default_dir
    if r.get('outdir'):
        odir = safe(str(r['outdir']), s)
    nf = str(r.get('newfolder') or '').strip()
    if nf:
        if '/' in nf or nf.startswith('.') or len(nf) > 200 or any(ord(c) < 32 for c in nf):
            raise ValueError('bad new folder name')
        odir = safe(os.path.join(odir, nf), s)
    if os.path.exists(odir) and not os.path.isdir(odir):
        raise ValueError('that output folder name is already a file')
    return odir

def make_outdir(odir):  # redline-fix63: make the output folder with the permissions of the folder around it
    if os.path.isdir(odir):
        return
    try:
        os.makedirs(odir, exist_ok=True)
        os.chmod(odir, os.stat(os.path.dirname(odir)).st_mode & 0o777)
    except OSError as e:
        if not os.path.isdir(odir):
            raise ValueError('cannot make the output folder: %s' % e)

def add_job(r):
    s = load_settings()
    info = probe(safe(r.get('path', ''), s))
    by = {x['index']: x for x in info['streams']}
    vids = [x for x in info['streams'] if x['type'] == 'video']
    if not vids:
        raise ValueError('no video stream found')
    v = vids[0]
    audio = [int(i) for i in r.get('audio', [])]
    subs = [int(i) for i in r.get('subs', [])]
    if any(by.get(i, {}).get('type') != 'audio' for i in audio):
        raise ValueError('bad audio track')
    if any(by.get(i, {}).get('type') != 'subtitle' for i in subs):
        raise ValueError('bad subtitle track')
    name = str(r.get('outname', '')).strip()
    if not name.lower().endswith('.mkv'):
        name += '.mkv'
    if '/' in name or name.startswith('.') or len(name) > 200:
        raise ValueError('bad output name')
    odir = out_folder(r, s, os.path.dirname(info['path']))  # redline-fix63
    final = os.path.join(odir, name)
    ow = bool(r.get('overwrite')) and os.path.isfile(final)  # redline-fix56: replace the existing file, but only after the new one passes the check
    if (os.path.exists(final) and not ow) or os.path.exists(final + PARTIAL):
        raise ValueError('a file with that output name already exists in the folder. Tick "Replace an existing file with this name" to overwrite it')
    replace = r.get('replace') or ''
    if replace:
        if not valid_id(replace) or not os.path.exists(job_path(replace)):
            raise ValueError('the job being edited is no longer in the queue')
        if (read_json(CURRENT, {}) or {}).get('job') == replace:
            raise ValueError('that job is already running')
    for jid in list_jobs():
        if jid != replace and (read_json(job_path(jid), {}) or {}).get('output') == final:
            raise ValueError('another queued job already writes that file')
    mode = 'copy' if r.get('video') == 'copy' else 'encode'
    args = ['-map', '0:%d' % v['index']]
    # redline-level
    level = level_job(r['level'], by, s) if r.get('level') else None
    for i in audio + ([level['src']] if level else []) + subs:
        args += ['-map', '0:%d' % i]
    # redline-subs: subtitle files added from OpenSubtitles come in as extra inputs, after the kept subtitle tracks
    xsubs = subs_for_job(r.get('ext_subs') or [])
    for k in range(len(xsubs)):
        args += ['-map', '%d:0' % (k + 1)]
    pre = []
    mb = int(r.get('bitrate', s['target_2160']))
    if mode == 'copy':
        args += ['-c:v', 'copy']
    else:
        if not 1 <= mb <= 80:
            raise ValueError('bitrate out of range')
        ten = '10' in (v.get('pix_fmt') or '')
        pre = ['-hwaccel', 'vaapi', '-hwaccel_output_format', 'vaapi', '-hwaccel_device', '@VAAPI@']
        args += ['-c:v', 'hevc_vaapi', '-profile:v', 'main10' if ten else 'main', '-rc_mode', 'VBR',
                 '-b:v', '%dM' % mb, '-maxrate', '%dM' % int(mb * 1.6), '-bufsize', '%dM' % (mb * 2)]
        if v.get('transfer') == 'smpte2084':
            args += ['-color_primaries', 'bt2020', '-color_trc', 'smpte2084', '-colorspace', 'bt2020nc']
    args += ['-c:a', 'copy', '-c:s', 'copy']
    for k, i in enumerate(subs):
        if by[i]['codec'] == 'mov_text':
            args += ['-c:s:%d' % k, 'srt']
    # redline-names: titles for kept audio tracks, keyed by source track number
    titles = {}
    raw = r.get('titles') or {}
    if not isinstance(raw, dict):
        raise ValueError('bad track titles')
    for k, t in raw.items():
        try:
            k = int(k)
        except (TypeError, ValueError):
            raise ValueError('bad track title')
        t = str(t if t is not None else '').strip()
        if len(t) > 200 or any(ord(c) < 32 for c in t):
            raise ValueError('track names must be one line of 200 characters or less')
        if k in audio or k in subs:  # redline-fix28: subtitle names too
            titles[k] = t
    for k, i in enumerate(audio):
        if i in titles:
            args += ['-metadata:s:a:%d' % k, 'title=' + titles[i]]
    for k, i in enumerate(subs):
        if i in titles:
            args += ['-metadata:s:s:%d' % k, 'title=' + titles[i]]
    if level:
        n = len(audio)
        args += ['-filter:a:%d' % n, '@LEVEL@', '-c:a:%d' % n, level['codec'], '-b:a:%d' % n, '%dk' % level['bitrate'],
                 '-metadata:s:a:%d' % n, 'title=' + level['title'], '-disposition:a:%d' % n, '0']
    for k, x in enumerate(xsubs):
        n = len(subs) + k
        args += ['-metadata:s:s:%d' % n, 'language=' + x['lang3'], '-metadata:s:s:%d' % n, 'title=' + x['title'],
                 '-disposition:s:%d' % n, 'forced' if x['forced'] else '0']
    args += ['-max_muxing_queue_size', '4096']
    projected = (mb * 1e6 * info['duration'] / 8) if mode == 'encode' else (v.get('size') or 0)
    projected += sum(by[i].get('size') or 0 for i in audio + subs)
    if level:
        projected += level['bitrate'] * 1000 * info['duration'] / 8
    jid = replace
    if not jid:
        base = '%s-%s' % (time.strftime('%Y%m%d%H%M%S'), re.sub(r'[^a-z0-9]+', '-', name.lower()[:-4]).strip('-')[:40] or 'job')
        jid, n = base, 1
        while os.path.exists(job_path(jid)):
            n += 1
            jid = '%s-%d' % (base, n)
    files = []
    for k, x in enumerate(xsubs):
        if x['src'].startswith(os.path.realpath(SUBS_Q) + os.sep):
            files.append(x['src'])
        else:
            dst = os.path.join(SUBS_Q, '%s-%d-%s.srt' % (jid, k + 1, os.urandom(3).hex()))
            shutil.copyfile(x['src'], dst)
            files.append(dst)
    job = {'id': jid, 'created': time.time(), 'by': r.get('_by'), 'input': info['path'], 'output': final, 'mode': mode, 'bitrate': mb,
           'audio': audio, 'subs': subs, 'pre': pre, 'args': args, 'src_duration': info['duration'],
           'src_size': info['size'], 'src_hdr': v.get('transfer') == 'smpte2084' and mode == 'encode',
           'projected': int(projected), 'outname': name, 'titles': {str(i): t for i, t in titles.items()}, 'level': level, 'inputs': files,
           'ext_subs': [dict({k: v for k, v in x.items() if k != 'src'}, file=f) for x, f in zip(xsubs, files)]}
    if ow:  # redline-fix56
        job['overwrite'] = True
    make_outdir(odir)  # redline-fix63
    write_json(job_path(jid), job)
    return {'job': jid}

def get_job(jid):
    if not valid_id(jid):
        raise ValueError('bad job id')
    j = read_json(job_path(jid), None)
    if not j:
        raise ValueError('job not found')
    return j

def remove_job(jid):
    if not valid_id(jid):
        raise ValueError('bad job id')
    if (read_json(CURRENT, {}) or {}).get('job') == jid:
        raise ValueError('that job is running, use Cancel')
    os.replace(job_path(jid), os.path.join(QUEUE, 'removed', jid + '.json'))
    return {'ok': True}

def queue_clear():  # redline-fix23: remove every waiting job, the one that is encoding stays
    cj = (read_json(CURRENT, {}) or {}).get('job')
    n = 0
    for j in list_jobs():
        if j == cj:
            continue
        try:
            remove_job(j)
            n += 1
        except Exception:
            pass
    return {'ok': True, 'removed': n}

def set_order(ids):
    ids = [i for i in ids if valid_id(i)]
    write_json(ORDER, ids)
    return {'ok': True}

def set_run(run):
    write_json(CONTROL, {'run': bool(run)})
    return {'ok': True}

def signal_current(sig, flag):
    cur = read_json(CURRENT, None)
    if not cur or cur.get('phase') != 'encoding' or not cur.get('pid'):
        raise ValueError('nothing is encoding right now')
    os.kill(int(cur['pid']), sig)
    if flag:
        open(PAUSED, 'w').close()
    else:
        remove(PAUSED)
    return {'ok': True}

def cancel_current():
    cur = read_json(CURRENT, None)
    if not cur:
        raise ValueError('nothing is running')
    open(CANCEL, 'w').close()
    if cur.get('pid'):
        try:
            os.kill(int(cur['pid']), signal.SIGCONT)
        except OSError:
            pass
    return {'ok': True}

# redline-requeue
REQUEUE = os.path.join(STATE, 'requeue.json')
REQUEUE_LOCK = threading.Lock()

def cancel_requeue():
    cur = read_json(CURRENT, None)
    if not cur or not cur.get('job'):
        raise ValueError('nothing is running')
    write_json(REQUEUE, {'job': cur['job'], 'since': time.time()})
    set_run(False)  # redline-fix21: stop the queue too, so nothing starts until Start is pressed
    cancel_current()
    threading.Thread(target=requeue_worker, daemon=True).start()
    return {'ok': True}

def requeue_worker():
    # wait for the runner to finish cancelling, then add the same job again at the end of the queue
    with REQUEUE_LOCK:
        for _ in range(300):
            r = read_json(REQUEUE, None)
            if not r:
                return
            jid = r.get('job', '')
            old = os.path.join(QUEUE, 'removed', jid + '.json')
            cur = read_json(CURRENT, None)
            if os.path.exists(old) and not (cur and cur.get('job') == jid):
                job = read_json(old, None)
                if not job:
                    break
                n = 1
                while True:
                    nid = '%s-r%d' % (re.sub(r'-r\d+$', '', jid), n)
                    if not os.path.exists(job_path(nid)) and not os.path.exists(os.path.join(QUEUE, 'done', nid + '.json')):
                        break
                    n += 1
                job['id'], job['created'] = nid, time.time()
                write_json(job_path(nid), job)
                order = [i for i in (read_json(ORDER, []) or []) if i != nid]
                write_json(ORDER, order + [nid])
                entries = history()
                for e in reversed(entries):
                    if e.get('id') == jid and e.get('result') == 'cancelled':
                        history_write([x for x in entries if x is not e])  # redline-fix1c: re-queued jobs leave Finished
                        break
                break
            time.sleep(1)
        remove(REQUEUE)

# redline-fix1: cancelled rows in Finished can be deleted from the list or put back in the queue
def hist_delete(jid):
    # redline-fix14: any row can be removed from the list (no files are touched); the totals are kept separately, so they are brought up to date first
    try:
        tot_sync()
    except Exception:
        pass
    entries = history()
    keep = [e for e in entries if e.get('id') != jid]
    if len(keep) == len(entries):
        raise ValueError('that job is not in the finished list')
    history_write(keep)
    cmp_drop(jid)
    return {'ok': True}

def hist_restore(jid):
    entries = history()
    e = next((x for x in reversed(entries) if x.get('id') == jid and x.get('result') == 'cancelled'), None)
    if not e:
        raise ValueError('no cancelled job with that id in the finished list')
    if e.get('error') == 'Re-queued':
        raise ValueError('this job was already put back in the queue')
    job = read_json(os.path.join(QUEUE, 'removed', jid + '.json'), None) if valid_id(jid) else None
    if not job:
        raise ValueError('the settings for this job are gone, add it again from Add job')
    if os.path.exists(job['output']):
        raise ValueError('the output file already exists: ' + job['output'])
    if [x for x in job.get('inputs') or [] if not os.path.isfile(x)]:
        raise ValueError('a subtitle file added to this job is gone, add the job again')
    for j in list_jobs():
        if (read_json(job_path(j), {}) or {}).get('output') == job['output']:
            raise ValueError('another queued job already writes that file')
    n = 1
    while True:
        nid = '%s-r%d' % (re.sub(r'-r\d+$', '', jid), n)
        if not any(os.path.exists(p) for p in (job_path(nid), os.path.join(QUEUE, 'done', nid + '.json'),
                                               os.path.join(QUEUE, 'failed', nid + '.json'), os.path.join(QUEUE, 'removed', nid + '.json'))):
            break
        n += 1
    job['id'], job['created'] = nid, time.time()
    write_json(job_path(nid), job)
    order = [i for i in (read_json(ORDER, []) or []) if i != nid]
    write_json(ORDER, order + [nid])
    history_write([x for x in entries if x is not e])
    return {'job': nid}

# redline-fix1c: drop every cancelled row plus its saved job data and its job copies of added subtitles
def hist_clear_cancelled():
    entries = history()
    gone = [e for e in entries if e.get('result') == 'cancelled']
    live = set()
    for j in list_jobs():
        live.update((read_json(job_path(j), {}) or {}).get('inputs') or [])
    for e in gone:
        jid = str(e.get('id', ''))
        if not valid_id(jid):
            continue
        p = os.path.join(QUEUE, 'removed', jid + '.json')
        job = read_json(p, None) or {}
        for x in job.get('inputs') or []:
            if x not in live and os.path.realpath(x).startswith(os.path.realpath(SUBS_Q) + os.sep):
                remove(x)
        remove(p)
    history_write([e for e in entries if e.get('result') != 'cancelled'])
    return {'ok': True, 'cleared': len(gone)}

def hist_cmp(jid):  # redline-fix39: both files side by side for a finished job
    if not valid_id(jid):
        raise ValueError('bad job id')
    e = next((x for x in history() if x.get('id') == jid), None)
    if not e or e.get('result') != 'ok':
        raise ValueError('job not found in the finished list')
    s = load_settings()
    job = read_json(os.path.join(QUEUE, 'done', jid + '.json'), None) or {}

    def look(p):
        try:
            p = safe(p, s)
            return probe(p) if os.path.isfile(p) else None
        except Exception:
            return None
    orig = None if (e.get('original_deleted') or e.get('disc')) else look(e.get('in'))
    new = None if e.get('out_deleted') else look(e.get('out'))
    note = 'Disc source' if e.get('disc') else 'Original deleted' if e.get('original_deleted') else '' if orig else 'Original not found'
    ka, ks = job.get('audio'), job.get('subs')
    return {'orig': orig, 'new': new, 'note': note, 'mode': e.get('mode'), 'disc': bool(e.get('disc')),
            'orig_path': e.get('in'), 'new_path': e.get('out'), 'disc_title': (e.get('disc') or {}).get('title'),  # redline-fix67
            'kept_a': ka if isinstance(ka, list) else None, 'kept_s': ks if isinstance(ks, list) else None}

DUPKEEP = os.path.join(STATE, 'dup_keep.json')  # redline-fix41: duplicate groups the user chose to keep

def dup_keep(paths):
    if not isinstance(paths, list) or not 2 <= len(paths) <= 200 or not all(isinstance(p, str) for p in paths):
        raise ValueError('bad list')
    ps = sorted(set(paths))
    with LIB_LOCK:
        cache = read_json(LIBRARY, {})
    if not all(p in cache for p in ps):
        raise ValueError('a file is not in the Library, press Scan library first')
    cur = read_json(DUPKEEP, [])
    if ps not in cur:
        cur.append(ps)
    write_json(DUPKEEP, cur[-5000:])
    return {'ok': True}

def dup_keep_reset():
    write_json(DUPKEEP, [])
    return {'ok': True}

def lib_busy():
    busy = set()
    for j in list_jobs():
        jj = read_json(job_path(j), {}) or {}
        busy.update([jj.get('input'), jj.get('output')])
    return busy

EDITION_TAG = re.compile(r'\s*\{edition-[^}]*\}')

def lib_rename(path, edition):  # redline-fix41: set or clear the Plex {edition-...} tag on a file name, side files follow
    s = load_settings()
    path = safe(str(path), s)
    root = lib_root(s).rstrip('/') + '/'
    if not path.startswith(root):
        raise ValueError('only files in the library folder can be renamed here')
    with LIB_LOCK:
        cache = read_json(LIBRARY, {})
    if path not in cache or not os.path.isfile(path):
        raise ValueError('the file is not in the Library, press Scan library first')
    ed = re.sub(r'[{}/\\:*?"<>|\x00-\x1f]', '', str(edition or '')).strip()
    if len(ed) > 60:
        raise ValueError('the edition name is too long')
    d, fn = os.path.split(path)
    base, ext = os.path.splitext(fn)
    nb = EDITION_TAG.sub('', base).rstrip()
    if ed:
        nb = '%s {edition-%s}' % (nb, ed)
    if nb == base:
        raise ValueError('the name already has this edition')
    moves = [(path, os.path.join(d, nb + ext))]
    for n in sorted(os.listdir(d)):
        if n != fn and n.startswith(base + '.') and os.path.splitext(n)[1].lower() not in VIDEO_EXT and not n.endswith('.redline-partial'):
            moves.append((os.path.join(d, n), os.path.join(d, nb + n[len(base):])))
    if path in lib_busy():
        raise ValueError('a queued or running job is using this file')
    for a, b in moves:
        if os.path.exists(b):
            raise ValueError('%s already exists, nothing was renamed' % os.path.basename(b))
    done = []
    try:
        for a, b in moves:
            os.rename(a, b)
            done.append((a, b))
    except OSError as e:
        for a, b in reversed(done):
            try:
                os.rename(b, a)
            except OSError:
                pass
        raise ValueError('could not rename: %s' % e)
    new = moves[0][1]
    entries = history()
    changed = False
    for e in entries:
        if e.get('in') == path:
            e['in'] = new
            changed = True
            cmp_drop(e.get('id'))
        if e.get('out') == path:
            e['out'] = new
            changed = True
            cmp_drop(e.get('id'))
    if changed:
        history_write(entries)
    dd = os.path.join(QUEUE, 'done')
    try:
        names = [n for n in os.listdir(dd) if n.endswith('.json')]
    except OSError:
        names = []
    for n in names:
        p = os.path.join(dd, n)
        job = read_json(p, None) or {}
        if job.get('input') == path or job.get('output') == path:
            if job.get('input') == path:
                job['input'] = new
            if job.get('output') == path:
                job['output'] = new
            write_json(p, job)
    with LIB_LOCK:
        cache = read_json(LIBRARY, {})
        v = cache.pop(path, None)
        if v is not None:
            cache[new] = v
            write_json(LIBRARY, cache)
    return {'ok': True, 'path': new}

def dup_ids(paths):  # redline-fix40: which of these names are really the same file (hardlinks, symlinks)
    if not isinstance(paths, list) or len(paths) > 5000:
        raise ValueError('bad list')
    s = load_settings()
    out = {}
    for p in paths:
        try:
            st = os.stat(safe(str(p), s))
            out[p] = '%d:%d' % (st.st_dev, st.st_ino)
        except (OSError, ValueError):
            pass
    return {'ids': out}

def lib_delete(path, keep):  # redline-fix40: delete one copy of a duplicate, only while another copy stays
    s = load_settings()
    if not s['delete_original_enabled']:
        raise ValueError('deleting is turned off in Settings')
    path, keep = safe(str(path), s), safe(str(keep), s)
    root = lib_root(s).rstrip('/') + '/'
    if not path.startswith(root) or not keep.startswith(root):
        raise ValueError('only files in the library folder can be deleted here')
    if path == keep:
        raise ValueError('that is the same file')
    with LIB_LOCK:
        cache = read_json(LIBRARY, {})
    if path not in cache or keep not in cache:
        raise ValueError('the file is not in the Library, press Scan library first')
    if not os.path.isfile(path) or not os.path.isfile(keep):
        raise ValueError('a file is missing, press Scan library')
    a, b = os.stat(path), os.stat(keep)
    if (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino):
        raise ValueError('both names are the same file, nothing was deleted')
    busy = set()
    for j in list_jobs():
        jj = read_json(job_path(j), {}) or {}
        busy.update([jj.get('input'), jj.get('output')])
    if path in busy or keep in busy:
        raise ValueError('a queued or running job is using one of these files')
    os.remove(path)
    entries = history()
    changed = False
    for e in entries:
        if e.get('in') == path and not e.get('original_deleted'):
            e['original_deleted'] = True
            changed = True
            cmp_drop(e.get('id'))
        if e.get('out') == path and not e.get('out_deleted'):
            e['out_deleted'] = True
            changed = True
            cmp_drop(e.get('id'))
    if changed:
        history_write(entries)
    with LIB_LOCK:
        cache = read_json(LIBRARY, {})
        if cache.pop(path, None) is not None:
            write_json(LIBRARY, cache)
    return {'ok': True}

ORGLOG = os.path.join(STATE, 'orglog.json')  # redline-fix75: what the last organize runs moved, for Undo
ORGPREF = os.path.join(STATE, 'orgpref.json')  # redline-fix91: where kept files went last time, per library folder
ORG_LOCK = threading.Lock()
import errno, hashlib  # redline-fix92: moving between disks, and the organize job that runs in the background
ORG_JOB = {}
ORG_JOBL = threading.Lock()
ORG_JOBF = os.path.join(STATE, 'orgjob.json')
ORG_REC = {}

def org_jsave():
    if not ORG_JOB.get('persist'):
        return
    try:
        write_json(ORG_JOBF, {k: ORG_JOB.get(k) for k in ('state', 'kind', 'name', 'done', 'cur', 'part', 'total')})
    except OSError:
        pass

def org_jclear():
    ORG_JOB.pop('persist', None)
    if ORG_REC:
        return
    try:
        os.remove(ORG_JOBF)
    except OSError:
        pass

def org_note(src, dst):
    ORG_JOB.setdefault('done', []).append([src, dst])
    org_jsave()

def org_boot():
    j = read_json(ORG_JOBF, None)
    if not isinstance(j, dict) or j.get('state') not in ('running', 'interrupted'):
        return
    part = j.get('part')
    if part and str(part).endswith('.redline-part'):
        try:
            os.remove(part)
        except OSError:
            pass
    cur = j.get('cur')
    both = bool(cur and len(cur) == 2 and os.path.exists(cur[0]) and os.path.exists(cur[1]))
    ORG_REC.update(state='interrupted', kind=j.get('kind'), name=j.get('name') or '', done=j.get('done') or [],
                   cur=cur, both=both, file=os.path.basename(cur[1]) if cur else '', total=j.get('total'))
    j['state'] = 'interrupted'
    j['part'] = None
    write_json(ORG_JOBF, j)

def org_dev(p):
    while p and not os.path.exists(p):
        q = os.path.dirname(p)
        if q == p:
            break
        p = q
    return os.stat(p).st_dev

def org_cross(moves):
    n = sz = 0
    for a, b in moves:
        try:
            if os.stat(a).st_dev != org_dev(os.path.dirname(b)):
                n += 1
                sz += os.path.getsize(a)
        except OSError:
            pass
    return n, sz

def org_mv(a, b, verify=False):
    try:
        os.rename(a, b)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    size = os.path.getsize(a)
    if ORG_JOB.get('cancel'):  # redline-fix95
        raise OSError('cancelled')
    if shutil.disk_usage(os.path.dirname(b)).free < size + 100 * 2 ** 20:
        raise OSError('there is not enough free space on the disk for %s' % os.path.basename(b))
    tmp = b + '.redline-part'
    ORG_JOB.update(file=os.path.basename(b), phase='copy', cur=[a, b], part=tmp)
    org_jsave()
    h = hashlib.sha256() if verify else None
    try:
        with open(a, 'rb') as fi, open(tmp, 'wb') as fo:
            while True:
                buf = fi.read(8 << 20)
                if not buf:
                    break
                fo.write(buf)
                if h:
                    h.update(buf)
                ORG_JOB['bytes'] = ORG_JOB.get('bytes', 0) + len(buf)
                if ORG_JOB.get('cancel'):  # redline-fix95
                    raise OSError('cancelled')
            fo.flush()
            os.fsync(fo.fileno())
            if verify and hasattr(os, 'posix_fadvise'):
                try:
                    os.posix_fadvise(fo.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                except OSError:
                    pass
        shutil.copystat(a, tmp)
        if os.path.getsize(tmp) != size:
            raise OSError('the copy of %s has a different size, the original was kept' % os.path.basename(a))
        if verify:
            ORG_JOB['phase'] = 'verify'
            h2 = hashlib.sha256()
            with open(tmp, 'rb') as f:
                while True:
                    buf = f.read(8 << 20)
                    if not buf:
                        break
                    h2.update(buf)
                    ORG_JOB['bytes'] = ORG_JOB.get('bytes', 0) + len(buf)
                    if ORG_JOB.get('cancel'):  # redline-fix95
                        raise OSError('cancelled')
            if h2.hexdigest() != h.hexdigest():
                raise OSError('the copy of %s does not match the original (checksum), the original was kept' % os.path.basename(a))
        os.rename(tmp, b)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        ORG_JOB.update(cur=None, part=None, phase='copy')
        org_jsave()
        raise
    ORG_JOB['phase'] = 'copy'
    try:
        os.remove(a)
    except OSError:
        try:
            os.remove(b)
        except OSError:
            pass
        ORG_JOB.update(cur=None, part=None)
        org_jsave()
        raise
    ORG_JOB.update(cur=None, part=None)

def org_rollback():
    with ORG_LOCK:
        done = [(x[0], x[1]) for x in (ORG_REC.get('done') or [])]
        cur = ORG_REC.get('cur')
        back = [(dst, src) for src, dst in reversed(done) if os.path.exists(dst) and not os.path.exists(src)]
        ORG_JOB.update(bytes=0, total=org_cross(back)[1], steps=1, done=[], persist=False)
        try:
            if ORG_REC.get('both') and cur and os.path.getsize(cur[0]) == os.path.getsize(cur[1]):
                os.remove(cur[1])
            for dst, src in back:
                os.makedirs(os.path.dirname(src), exist_ok=True)
                org_mv(dst, src)
        except OSError as e:
            raise ValueError('could not roll back: %s' % e)
        ORG_REC.clear()
        try:
            os.remove(ORG_JOBF)
        except OSError:
            pass
        return {'ok': True, 'restored': len(back)}

def org_start(kind, r):
    with ORG_JOBL:
        if ORG_JOB.get('state') == 'running':
            raise ValueError('an organize or undo is still running, wait for it to finish')
        if ORG_REC and kind != 'rollback':
            raise ValueError('an earlier organize was interrupted by a restart, roll it back or dismiss it first')
        ORG_JOB.clear()
        if isinstance(r, dict) and r.get('verify') is not None:
            ver = bool(r.get('verify'))
        else:
            ver = bool(load_settings().get('org_verify'))
        ORG_JOB.update(state='running', kind=kind, bytes=0, total=0, steps=1, phase='copy', file='', name='',
                       result=None, error=None, verify=ver, done=[])

    def run():
        try:
            if kind == 'apply':
                res = org_apply(r)
            elif kind == 'undo':
                res = org_undo()
            else:
                res = org_rollback()
            ORG_JOB.update(state='done', result=res)
        except Exception as e:
            ORG_JOB.update(state='error', error=str(e))
        org_jclear()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(float(os.environ.get('REDLINE_ORG_WAIT', '1')))  # redline-fix94
    if ORG_JOB.get('state') == 'done':
        return ORG_JOB['result']
    if ORG_JOB.get('state') == 'error':
        raise ValueError(ORG_JOB['error'])
    return {'job': True}

def org_job():
    if not ORG_JOB.get('state') and ORG_REC:
        return dict(ORG_REC)
    return {k: ORG_JOB.get(k) for k in ('state', 'kind', 'bytes', 'total', 'steps', 'phase', 'file', 'name', 'result', 'error')}

def org_cancel():
    if ORG_JOB.get('state') != 'running':
        raise ValueError('nothing is running')
    ORG_JOB['cancel'] = True  # redline-fix95
    return {'ok': True}

def org_recover(r):
    if not ORG_REC:
        raise ValueError('nothing to recover')
    act = r.get('action')
    if act == 'dismiss':
        ORG_REC.clear()
        try:
            os.remove(ORG_JOBF)
        except OSError:
            pass
        return {'ok': True}
    if act == 'rollback':
        return org_start('rollback', None)
    raise ValueError('unknown action')
ORG_BAD = re.compile(r'[{}/\\:*?"<>|\x00-\x1f]')

def org_clean(x, n):
    return ORG_BAD.sub('', str(x or '')).strip(' .')[:n].strip()

def org_last():
    lg = read_json(ORGLOG, [])
    if not lg:
        return None
    b = lg[-1]
    return {'name': b.get('name'), 'moved': len(b.get('moves') or []), 'deleted': len(b.get('deleted') or [])}

def refs_repath(pairs):  # redline-fix75: history, finished jobs and the Library list follow files that moved
    m = dict(pairs)
    entries = history()
    changed = False
    for e in entries:
        for k in ('in', 'out'):
            if e.get(k) in m:
                e[k] = m[e[k]]
                changed = True
                if e.get('id'):
                    cmp_drop(e.get('id'))
    if changed:
        history_write(entries)
    dd = os.path.join(QUEUE, 'done')
    try:
        names = [n for n in os.listdir(dd) if n.endswith('.json')]
    except OSError:
        names = []
    for n in names:
        p = os.path.join(dd, n)
        job = read_json(p, None) or {}
        ch = False
        for k in ('input', 'output'):
            if job.get(k) in m:
                job[k] = m[job[k]]
                ch = True
        if ch:
            write_json(p, job)
    with LIB_LOCK:
        cache = read_json(LIBRARY, {})
        ch = False
        for a, b in pairs:
            if a in cache:
                cache[b] = cache.pop(a)
                ch = True
        if ch:
            write_json(LIBRARY, cache)

def org_sidecars(d, fn):  # side files of one video: same name start, not a video, and not closer to another video in the folder
    base = os.path.splitext(fn)[0]
    names = sorted(os.listdir(d))
    vids = [os.path.splitext(x)[0] for x in names if os.path.splitext(x)[1].lower() in VIDEO_EXT]
    out = []
    for n in names:
        if n == fn or os.path.splitext(n)[1].lower() in VIDEO_EXT or n.endswith('.redline-partial'):
            continue
        if not n.startswith(base + '.'):
            continue
        owner = max([b for b in vids if n.startswith(b + '.')] or [base], key=len)
        if owner == base:
            out.append(n)
    return out

# redline-fix78: file names come from a template. Text in [ ] is left out when every value inside it is empty.
ORG_PRESETS = {'plex': '{name}[ - {label}][ {edition}]', 'embyjf': '{name}[ - {edition_text} {label}]'}
ORG_TOKEN = re.compile(r'\[([^\[\]]*)\]|\{(name|label|edition|edition_text)\}')
ORG_IN = re.compile(r'\{(name|label|edition|edition_text)\}')

def org_render(tpl, v):
    def one(m):
        if m.group(2):
            return v.get(m.group(2), '')
        inner = m.group(1)
        toks = ORG_IN.findall(inner)
        if toks and not any(v.get(k) for k in toks):
            return ''
        return ORG_IN.sub(lambda q: v.get(q.group(1), ''), inner)
    return re.sub(r'\s+', ' ', ORG_TOKEN.sub(one, tpl)).strip()

def org_template(s):
    return ORG_PRESETS.get(s.get('org_preset')) or s.get('org_template') or ORG_PRESETS['plex']

def org_presets():
    v = {'name': 'Title (2024)', 'label': '1080p', 'edition': '{edition-Extended}', 'edition_text': 'Extended'}
    return {k: {'template': t, 'example': org_render(t, v) + '.mkv'} for k, t in ORG_PRESETS.items()}

def org_cfg():
    s = load_settings()
    res = []
    for ln in str(s['org_res']).splitlines():
        p = [x.strip() for x in ln.split(',')]
        if len(p) == 3 and p[0] and p[1].isdigit() and p[2].isdigit():
            res.append([p[0], int(p[1]), int(p[2])])
    codecs = {}
    for ln in str(s['org_codecs']).splitlines():
        k, _, v = ln.partition('=')
        if k.strip() and v.strip():
            codecs[k.strip().lower()] = v.strip()
    sep = {'space': ' ', 'dot': '.', 'dash': '-', 'underscore': '_'}.get(s['org_sep'], ' ')  # redline-fix88
    return {'res': res, 'codecs': codecs, 'hdr': s['org_hdr_name'], 'bitrate': s['org_bitrate_pct'], 'sep': sep, 'audio': bool(s['org_audio'])}

# redline-fix100: the version text for a file name (resolution, codec, HDR, best audio), one builder for every place that names a file
NAME_CH = {1: '1.0', 2: '2.0', 6: '5.1', 7: '6.1', 8: '7.1'}
NAME_AUD = {'truehd': 'TrueHD', 'dts': 'DTS', 'eac3': 'DDP', 'ac3': 'DD', 'aac': 'AAC', 'flac': 'FLAC', 'opus': 'Opus', 'mp3': 'MP3'}
NAME_RANK = {'truehd': 90, 'flac': 70, 'eac3': 50, 'dts': 45, 'ac3': 40, 'aac': 30, 'opus': 28, 'mp3': 15}

def name_aud_label(a):
    c, p = a.get('codec') or '', a.get('profile') or ''
    t = NAME_AUD.get(c) or c.upper()
    if c == 'dts' and re.search('MA', p):
        t = 'DTS-HD MA'
    if c == 'dts' and re.search('HRA', p):
        t = 'DTS-HD HRA'
    if re.search('Atmos', p, re.I):
        t += ' Atmos'
    if re.search('DTS:X', p, re.I):
        t += ' DTS:X'
    if c.startswith('pcm'):
        t = 'PCM'
    n = a.get('channels') or 0
    return (t + ' ' + (NAME_CH.get(n) or ('%dch' % n if n else ''))).strip()

def name_aud_rank(a):
    c, p = a.get('codec') or '', a.get('profile') or ''
    k = NAME_RANK.get(c) or (72 if c.startswith('pcm') else 20)
    if c == 'dts' and re.search('MA', p):
        k = 80
    if c == 'dts' and re.search('HRA', p):
        k = 60
    if re.search('Atmos|DTS:X', p, re.I):
        k += 5
    return k

def name_best_audio(streams):
    b = None
    for s in streams:
        if s.get('type') != 'audio' or re.search('comment', s.get('title') or '', re.I):
            continue
        if b is None or name_aud_rank(s) > name_aud_rank(b) or (name_aud_rank(s) == name_aud_rank(b) and (s.get('channels') or 0) > (b.get('channels') or 0)):
            b = s
    return b

def name_parts(streams, cfg=None, vcodec=None, audio=None):
    # vcodec: the codec the output will have (for an encode job), audio: the audio track the name should show; both default to what the file has
    cfg = cfg or org_cfg()
    v = next((s for s in streams if s.get('type') == 'video'), None)
    out = []
    if not v:
        return out
    w, h = v.get('width') or 0, v.get('height') or 0
    rs = ''
    for n, mw, mh in cfg['res']:
        if (mw > 0 and w >= mw) or (mh > 0 and h >= mh) or (not mw and not mh):
            rs = n
            break
    else:
        rs = cfg['res'][-1][0] if cfg['res'] else ''
    if rs:
        out.append({'k': 'res', 't': rs})
    codec = vcodec or v.get('codec')
    if codec:
        out.append({'k': 'codec', 't': cfg['codecs'].get(codec.lower()) or codec.upper()})
    if (v.get('dv') or v.get('transfer') == 'smpte2084') and cfg['hdr']:
        out.append({'k': 'hdr', 't': cfg['hdr']})
    if cfg['audio']:
        ab = audio if audio is not None else name_best_audio(streams)  # redline-fix101
        if ab:
            out.append({'k': 'audio', 't': name_aud_label(ab)})
    return out

# redline-fix101: the name and the folder suggested for a new job
def job_vcodec():
    return 'hevc'  # the codec an encode job writes

def name_tag(parts, sep):
    return sep.join((p['t'].replace(' ', sep) if p['k'] == 'audio' else p['t']) for p in parts)

def name_job(r):
    s = load_settings()
    cfg = org_cfg()
    title = org_clean(r.get('title'), 150)
    if not title:
        raise ValueError('no title')
    streams = r.get('streams')
    if not isinstance(streams, list) or len(streams) > 200:
        raise ValueError('bad track list')
    streams = [x for x in streams if isinstance(x, dict)]
    ai = r.get('audio')
    audio = False  # no audio track picked: no audio in the name
    if isinstance(ai, int) and not isinstance(ai, bool):
        audio = next((x for x in streams if x.get('type') == 'audio' and x.get('index') == ai), False)
    parts = name_parts(streams, cfg, vcodec=job_vcodec() if r.get('video') == 'encode' else None, audio=audio)
    name = org_render(org_template(s), {'name': title, 'label': name_tag(parts, cfg['sep']), 'edition': '', 'edition_text': ''})
    return {'name': org_clean(name + str(r.get('suffix') or '')[:40], 190), 'folder': title}  # redline-fix102

def org_plan(r):
    s = load_settings()
    root = lib_root(s).rstrip('/')
    items = r.get('items')
    if not isinstance(items, list) or not 1 <= len(items) <= 12:
        raise ValueError('bad list')
    name = org_clean(r.get('name'), 150)
    if not name:
        raise ValueError('type the name the files should get, for example Title (Year)')
    with LIB_LOCK:
        cache = read_json(LIBRARY, {})
    busy = lib_busy()
    keep, drop, seen, meta = [], [], set(), {}  # redline-fix80
    for it in items:
        p = safe(str((it or {}).get('path', '')), s)
        if not p.startswith(root + '/'):
            raise ValueError('only files in the library folder can be organized here')
        if p in seen:
            raise ValueError('the same file is listed twice')
        seen.add(p)
        if p not in cache or not os.path.isfile(p):
            raise ValueError('a file is not in the Library, press Scan library first')
        if p in busy:
            raise ValueError('a queued or running job is using one of these files')
        meta[p] = it
        (keep if it.get('keep') else drop).append((p, org_clean(it.get('label'), 60)))  # redline-fix93
    if not keep:
        raise ValueError('keep at least one file')
    kin = set()
    for p, _ in keep:
        st = os.stat(p)
        kin.add((st.st_dev, st.st_ino))
    for p, _ in drop:
        st = os.stat(p)
        if (st.st_dev, st.st_ino) in kin:
            raise ValueError('a file to delete is the same file as one you keep (a hard link), nothing was changed')
    # redline-fix81: every kept file has its own destination, where is stay or move

    def rel_dir(rel, movie):
        rel = str(rel or '').strip().strip('/')
        if not rel:
            raise ValueError('type the folder to move the file to, or choose to leave it where it is')
        if ('/' + rel + '/').startswith(root + '/'):
            raise ValueError('type only the part after the library folder (%s)' % root)
        parts = rel.split('/')
        if len(rel) > 400 or any(x in ('', '.', '..') or re.search(r'[\x00-\x1f]', x) for x in parts):
            raise ValueError('the folder is not valid')
        td = safe(os.path.join(root, rel), s)
        if movie and os.path.basename(td) != name:
            td = os.path.join(td, name)
        if not td.startswith(root + '/'):
            raise ValueError('the folder must be inside the library folder')
        return td
    tds = {}
    for p, _ in keep:
        it = meta[p]
        tds[p] = rel_dir(it.get('dest'), it.get('movie', True) is not False) if it.get('where') == 'move' else os.path.dirname(p)
    tdirs = sorted(set(tds.values()))
    for td in tdirs:
        if os.path.exists(td) and not os.path.isdir(td):
            raise ValueError('a file with the folder name already exists')
    uselabel = r.get('use_label', True) is not False  # redline-fix81: a tag is used when given, also for one kept file
    tpl = org_template(s)
    moves, names = [], {}
    for p, label in keep:
        d, fn = os.path.split(p)
        base, ext = os.path.splitext(fn)
        em = EDITION_TAG.search(base)
        it = meta[p]  # redline-fix88: the edition comes from the page when it sends one
        if 'edition' in it:
            ed = re.sub(r'[{}/\\:*?"<>|\x00-\x1f]', '', str(it.get('edition') or '')).strip()[:60]
            et = '{edition-%s}' % ed if ed else ''
        else:
            et = em.group(0).strip() if em else ''
        nb = org_render(tpl, {'name': name, 'label': label if uselabel else '', 'edition': et, 'edition_text': et[9:-1] if et else ''})
        if not nb:
            raise ValueError('the naming template gives an empty name, check Settings')
        td = tds[p]
        if (td, nb.lower()) in names:
            raise ValueError('two files would get the same name (%s) in the same folder, change a label' % nb)
        names[(td, nb.lower())] = p
        moves.append((p, os.path.join(td, nb + ext)))
        for n in org_sidecars(d, fn):
            moves.append((os.path.join(d, n), os.path.join(td, nb + n[len(base):])))
    moves = [(a, b) for a, b in moves if a != b]
    dsts = [b for a, b in moves]
    if len(set(dsts)) != len(dsts):
        raise ValueError('two files would get the same name, change a label')
    for a, b in moves:
        if os.path.exists(b):
            raise ValueError('%s already exists, nothing was changed' % os.path.basename(b))
    can = bool(s['delete_original_enabled'])
    deletes, stay = [], []
    for p, _ in drop:
        if can:
            d, fn = os.path.split(p)
            deletes.append((p, [os.path.join(d, n) for n in org_sidecars(d, fn)]))
        else:
            stay.append(p)
    if not moves and not deletes:
        raise ValueError('nothing to do, the files already have these names')
    gone = set(a for a, b in moves) | set(p for p, sc in deletes) | set(x for p, sc in deletes for x in sc)
    empty = []
    for d in sorted(set(os.path.dirname(x) for x in gone)):
        if d == root or d in tdirs:
            continue
        try:
            left = [n for n in os.listdir(d) if os.path.join(d, n) not in gone]
        except OSError:
            continue
        if not left:
            empty.append(d)
    rl = lambda p: os.path.relpath(p, root)
    pub = {'dest': rl(tdirs[0]), 'new_dir': not os.path.isdir(tdirs[0]), 'dirs': [{'path': rl(x), 'new': not os.path.isdir(x)} for x in tdirs], 'moves': [{'from': rl(a), 'to': rl(b)} for a, b in moves],
           'delete': [rl(x) for p, sc in deletes for x in [p] + sc], 'stay': [rl(p) for p in stay], 'empty': [rl(d) for d in empty],
           'cross': org_cross(moves)[0], 'cross_bytes': org_cross(moves)[1],
           'verify': bool(load_settings().get('org_verify'))}  # redline-fix92
    return pub, {'tdirs': tdirs, 'moves': moves, 'deletes': deletes, 'keep0': keep[0][0], 'keeps': [p for p, _ in keep], 'name': name, 'root': root}  # redline-fix85

ORG_SAME = {}  # redline-fix80: background full compares of two files

def org_same_quick(a, b):
    sa, sb = os.stat(a), os.stat(b)
    if sa.st_dev == sb.st_dev and sa.st_ino == sb.st_ino:
        return {'link': True, 'size': True, 'sample': True}
    if sa.st_size != sb.st_size:
        return {'link': False, 'size': False, 'sample': False}
    n, blk = sa.st_size, 1048576
    offs = [0] if n <= 3 * blk else [0, (n - blk) // 2, n - blk]
    ln = n if n <= 3 * blk else blk
    ok = True
    with open(a, 'rb') as fa, open(b, 'rb') as fb:
        for o in offs:
            fa.seek(o)
            fb.seek(o)
            if fa.read(ln) != fb.read(ln):
                ok = False
                break
    return {'link': False, 'size': True, 'sample': ok}

def org_full(key, a, b):
    st = ORG_SAME[key]
    try:
        done = 0
        with open(a, 'rb') as fa, open(b, 'rb') as fb:
            while True:
                x, y = fa.read(8388608), fb.read(8388608)
                if x != y:
                    st['state'] = 'different'
                    return
                if not x:
                    break
                done += len(x)
                st['done'] = done
        st['state'] = 'same'
    except OSError as e:
        st['state'] = 'error'
        st['error'] = str(e)

def org_same(r):  # the first file against each of the others: same file, same size, same sampled data, and optionally a full compare
    s = load_settings()
    root = lib_root(s).rstrip('/')
    paths = r.get('paths')
    if not isinstance(paths, list) or not 2 <= len(paths) <= 12:
        raise ValueError('bad list')
    ps = []
    for x in paths:
        p = safe(str(x or ''), s)
        if not p.startswith(root + '/') or not os.path.isfile(p):
            raise ValueError('a file is not in the library folder')
        ps.append(p)
    out = []
    for p in ps[1:]:
        q = org_same_quick(ps[0], p)
        sa, sb = os.stat(ps[0]), os.stat(p)
        key = '%s|%d|%d|%s|%d|%d' % (ps[0], sa.st_size, sa.st_mtime_ns, p, sb.st_size, sb.st_mtime_ns)
        if r.get('full') and q['size'] and q['sample'] and not q['link'] and key not in ORG_SAME:
            if len(ORG_SAME) > 40:
                for k in [k for k, v in ORG_SAME.items() if v['state'] != 'running']:
                    del ORG_SAME[k]
            ORG_SAME[key] = {'state': 'running', 'done': 0, 'total': sa.st_size}
            threading.Thread(target=org_full, args=(key, ps[0], p), daemon=True).start()
        q['full'] = dict(ORG_SAME[key]) if r.get('full') and key in ORG_SAME else None
        out.append(q)
    return {'results': out}

def org_dirs(r):  # redline-fix76: the folders inside one folder of the library, for the folder picker
    s = load_settings()
    root = lib_root(s).rstrip('/')
    rel = str(r.get('path') or '').strip().strip('/')
    if rel and any(x in ('', '.', '..') or re.search(r'[\x00-\x1f]', x) for x in rel.split('/')):
        raise ValueError('the folder is not valid')
    d = safe(os.path.join(root, rel), s) if rel else root
    if d != root and not d.startswith(root + '/'):
        raise ValueError('the folder must be inside the library folder')
    if not os.path.isdir(d):
        raise ValueError('that folder does not exist')
    names = sorted((n for n in os.listdir(d) if not n.startswith('.') and os.path.isdir(os.path.join(d, n))), key=str.lower)
    return {'path': '' if d == root else os.path.relpath(d, root), 'dirs': names[:500], 'more': len(names) > 500}

def org_preview(r):
    return org_plan(r)[0]

def org_apply(r):
    with ORG_LOCK:
        pub, pl = org_plan(r)
        moves = pl['moves']
        made, chain = [], []
        for td in pl['tdirs']:
            d = td
            while not os.path.isdir(d) and d not in chain:
                chain.append(d)
                d = os.path.dirname(d)
        try:
            for d in sorted(chain, key=len):
                os.mkdir(d)
                made.append(d)
        except OSError as e:
            for d in reversed(made):
                try:
                    os.rmdir(d)
                except OSError:
                    pass
            raise ValueError('could not create the folder: %s' % e)
        done = []
        cn, cb = org_cross(moves)  # redline-fix92
        ver = bool(ORG_JOB.get('verify')) and cn > 0
        ORG_JOB.update(bytes=0, total=cb * (2 if ver else 1), steps=2 if ver else 1, done=[], name=pl.get('name') or '', persist=cn > 0)
        org_jsave()
        try:
            for a, b in moves:
                org_mv(a, b, ver)
                done.append((a, b))
                org_note(a, b)
        except OSError as e:
            ORG_JOB.update(cancelled=bool(ORG_JOB.get('cancel')), cancel=False)  # redline-fix95
            for a, b in reversed(done):
                try:
                    org_mv(b, a)
                except OSError:
                    pass
            for d in reversed(made):
                try:
                    os.rmdir(d)
                except OSError:
                    pass
            raise ValueError('Cancelled. Anything already moved was put back.' if ORG_JOB.get('cancelled') else 'could not move: %s' % e)
        refs_repath(moves)
        mv = dict(moves)
        newkeep = mv.get(pl['keep0'], pl['keep0'])
        dk = None  # redline-fix85: several kept versions stop showing as a duplicate group
        if len(pl['keeps']) > 1:
            dk = sorted(set(mv.get(p, p) for p in pl['keeps']))
            cur = read_json(DUPKEEP, [])
            if dk not in cur:
                cur.append(dk)
            write_json(DUPKEEP, cur[-5000:])
        deleted, errs = [], []
        for p, sc in pl['deletes']:
            try:
                lib_delete(p, newkeep)
            except Exception as e:
                errs.append('%s: %s' % (os.path.basename(p), e))
                continue
            deleted.append(os.path.relpath(p, pl['root']))
            for x in sc:
                try:
                    os.remove(x)
                    deleted.append(os.path.relpath(x, pl['root']))
                except OSError:
                    pass
        lg = read_json(ORGLOG, [])
        lg.append({'id': int(time.time() * 1000), 'ts': time.time(), 'name': pl['name'], 'moves': [[a, b] for a, b in moves],
                   'made': made, 'deleted': deleted, 'dupkeep': dk})
        write_json(ORGLOG, lg[-20:])
        try:  # redline-fix91: remember where the kept files went, never which files were kept or their names
            ks = [it for it in (r.get('items') or []) if isinstance(it, dict) and it.get('keep')]
            pf = []
            for it in ks[:12]:
                mv = it.get('where') == 'move'
                pf.append({'where': 'move' if mv else 'stay', 'dest': str(it.get('dest') or '').strip().strip('/')[:300] if mv else '', 'movie': it.get('movie', True) is not False})
            allp = read_json(ORGPREF, {})
            if not isinstance(allp, dict):
                allp = {}
            allp[pl['root']] = pf
            write_json(ORGPREF, allp)
        except Exception:
            pass
        empty = []
        for d in sorted(set(os.path.dirname(a) for a, b in moves) | set(os.path.dirname(p) for p, sc in pl['deletes'])):
            if d != pl['root'] and d not in pl['tdirs']:
                try:
                    if not os.listdir(d):
                        empty.append(os.path.relpath(d, pl['root']))
                except OSError:
                    pass
        return {'ok': True, 'dest': pub['dest'], 'dirs': pub['dirs'], 'moves': pub['moves'], 'deleted': deleted, 'errors': errs, 'empty': empty}  # redline-fix81

def org_undo():
    with ORG_LOCK:
        lg = read_json(ORGLOG, [])
        if not lg:
            raise ValueError('nothing to undo')
        b = lg[-1]
        moves = [(x[0], x[1]) for x in b.get('moves') or []]
        busy = lib_busy()
        for a, c in moves:
            if not os.path.exists(c):
                raise ValueError('%s is no longer there, nothing was undone' % os.path.basename(c))
            if os.path.exists(a):
                raise ValueError('%s already exists, nothing was undone' % os.path.basename(a))
            if c in busy:
                raise ValueError('a queued or running job is using one of these files')
        done = []
        cn, cb = org_cross([(c, a) for a, c in moves])  # redline-fix92
        ver = bool(ORG_JOB.get('verify')) and cn > 0
        ORG_JOB.update(bytes=0, total=cb * (2 if ver else 1), steps=2 if ver else 1, done=[], name='', persist=cn > 0)
        org_jsave()
        try:
            for a, c in reversed(moves):
                os.makedirs(os.path.dirname(a), exist_ok=True)
                org_mv(c, a, ver)
                done.append((a, c))
                org_note(c, a)
        except OSError as e:
            ORG_JOB.update(cancelled=bool(ORG_JOB.get('cancel')), cancel=False)  # redline-fix95
            for a, c in reversed(done):
                try:
                    org_mv(a, c)
                except OSError:
                    pass
            raise ValueError('Cancelled. Anything already put back was moved to where it was before.' if ORG_JOB.get('cancelled') else 'could not move back: %s' % e)
        refs_repath([(c, a) for a, c in moves])
        for d in reversed(b.get('made') or []):
            try:
                os.rmdir(d)
            except OSError:
                pass
        dk = b.get('dupkeep')  # redline-fix85
        if dk:
            write_json(DUPKEEP, [x for x in read_json(DUPKEEP, []) if x != dk])
        lg.pop()
        write_json(ORGLOG, lg)
        return {'ok': True, 'restored': len(moves), 'deleted': len(b.get('deleted') or [])}

def disc_list(plain=False):  # redline-fix44: every disc (ISO, VIDEO_TS, BDMV) under the library folder, and whether a video file sits next to it
    s = load_settings()
    root = lib_root(s)
    ex = skip_list(s)  # redline-fix45
    found = []
    pool = []  # redline-fix54: every video file under the library folder
    truncated = False
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if not d.startswith('.') and not skipped(os.path.join(dp, d), ex)]
        for d in list(dn):
            if d.upper() in ('VIDEO_TS', 'BDMV'):
                dn.remove(d)
                p = os.path.join(dp, d)
                k = disc_kind_of(p)
                if k:
                    found.append((p, k, dp))
        for f in fn:
            if f.lower().endswith('.iso') and not f.startswith('.'):
                p = os.path.join(dp, f)
                if disc_kind_of(p):
                    found.append((p, 'iso', dp))
            elif not f.startswith('.') and os.path.splitext(f)[1].lower() in VIDEO_EXT:
                pool.append((dp, f))
        if len(found) >= 500:
            truncated = True
            break
    per = {}
    for p, k, dp in found:
        per[dp] = per.get(dp, 0) + 1
    found.sort(key=lambda x: x[0].lower())  # redline-fix54: score every video in the library against every disc
    ents = [disc_entry(p, k, root) for p, k, dp in found]
    if plain:  # redline-fix59: just the discs, no matching and no reading
        return {'root': root, 'discs': ents, 'truncated': truncated}
    got = disc_matches(found, ents, per, pool, root)
    out = []
    with DISC_LOCK:  # redline-fix60
        seq0 = DISC_SEQ[0]
    for e in ents:
        e['matches'] = got.get(e['path'], [])
        full = disc_full_get(e['path'])
        if full:
            e['matches'], e['main_len'], e['checked'] = full['matches'], full['main_len'], True
        e['video'] = [m['file'] for m in e['matches']]
        out.append(e)
    DISC_CUR[:] = [e['path'] for e in ents if e['matches']]
    disc_refine_start()
    return {'root': root, 'discs': out, 'truncated': truncated, 'pending': len(disc_pending()), 'seq': seq0}

MATCH_MIN = 20  # redline-fix54: matches that score below this are not shown
DISC_POOL = {}
DISC_PROBE = {}
DISC_FULL = {}  # redline-fix58: disc path -> the matches after the length check
DISC_FAIL = {}
DISC_CUR = []
DISC_SEQ = [0]
DISC_RUN = {'on': False}
DISC_LOCK = threading.Lock()

def disc_sig(p):
    return tuple((m['path'], m['score']) for m in DISC_POOL.get(p, []))

def disc_full_get(p):
    f = DISC_FULL.get(p)
    return f if f and f['sig'] == disc_sig(p) else None

def disc_pending():
    out = []
    for p in list(DISC_CUR):
        if disc_full_get(p) or DISC_FAIL.get(p) == disc_sig(p):
            continue
        out.append(p)
    return out

def disc_refine_run():
    try:
        while True:
            todo = disc_pending()
            if not todo:
                break
            todo.sort(key=lambda p: (-((DISC_POOL.get(p) or [{'score': 0}])[0]['score']), p.lower()))
            for p in todo:
                try:
                    disc_match(p)
                except Exception:
                    DISC_FAIL[p] = disc_sig(p)
                time.sleep(0.2)
    finally:
        with DISC_LOCK:
            DISC_RUN['on'] = False
    disc_refine_start()

def disc_refine_start():
    with DISC_LOCK:
        if DISC_RUN['on'] or not disc_pending():
            return
        DISC_RUN['on'] = True
    threading.Thread(target=disc_refine_run, daemon=True).start()

def disc_scores(since):
    try:
        since = int(since or 0)
    except ValueError:
        since = 0
    with DISC_LOCK:  # redline-fix60
        top = DISC_SEQ[0]
    d = {}
    for p in list(DISC_CUR):
        f = disc_full_get(p)
        if f and f['seq'] > since:
            d[p] = {'matches': f['matches'], 'main_len': f['main_len']}
    return {'discs': d, 'seq': top, 'pending': len(disc_pending()), 'total': len(DISC_CUR)}

def match_words(t, ign=frozenset()):  # redline-fix55: the words of a name, without years and without the words to ignore
    w = set(re.findall(r'[a-z0-9]+', t.lower()))
    y = {x for x in w if re.fullmatch(r'(?:19|20)\d\d', x)}
    k = w - y  # redline-fix61: a name that is only a year (like 1917) keeps it
    return (k - ign) or k or w

def match_ignore(names):  # redline-fix55: words that cannot tell films apart: very short words, and words found in more than 5% of the names
    df = {}
    for n in names:
        for x in match_words(n):
            df[x] = df.get(x, 0) + 1
    big = len(names) >= 40
    return {x for x, c in df.items() if x.isalpha() and (len(x) <= 2 or (big and c > 0.05 * len(names)))}

def match_name_points(a, b):  # redline-fix55: a = words of the disc name, b = words of the video name; up to 50 points, ramping up with how much of both names is shared
    both = a & b
    if not a or not b or not both:
        return 0, ''
    if a == b:
        return 50, 'the names match exactly'
    if all(x.isdigit() for x in both):  # redline-fix61: sharing only numbers (DVD 3 and Spiderman 3) says nothing about the film
        return 0, ''
    pts = int(round(50 * (len(both) / len(a)) * (len(both) / len(b))))
    if not pts:
        return 0, ''
    return pts, 'the names share %s (%d of %d disc words, %d of %d video words)' % (', '.join(x.capitalize() for x in sorted(both)), len(both), len(a), len(both), len(b))

def match_folder_points(vdir, dp, nvid, ndisc):  # redline-fix54
    if vdir == dp:
        if ndisc == 1 and nvid == 1:
            return 30, 'the only disc and the only video in its folder'
        if ndisc == 1:
            return 15, 'the only disc in its folder (%d videos there)' % nvid
        return 8, 'in the same folder as %d discs' % ndisc
    if vdir.startswith(dp + '/'):
        return 10, 'in a folder under the disc folder'
    if vdir == os.path.dirname(dp):
        return 8, 'in the folder above the disc folder'
    if os.path.dirname(vdir) == os.path.dirname(dp):
        return 5, 'in a neighboring folder'
    return 0, ''

def match_disc_names(p, k):  # redline-fix54: names a rip could carry: (name, weight, label)
    if k == 'iso':
        return [(os.path.splitext(os.path.basename(p))[0], 1.0, ''), (os.path.basename(os.path.dirname(p)), 0.6, ' (folder name)')]
    d = os.path.dirname(p.rstrip('/'))
    return [(os.path.basename(d), 1.0, ''), (os.path.basename(os.path.dirname(d)), 0.8, ' (outer folder name)')]

def disc_matches(found, ents, per, pool, root):  # redline-fix54
    ign = match_ignore([os.path.splitext(f)[0] for d, f in pool] + [n for p, k, dp in found for n, wt, lab in match_disc_names(p, k)])  # redline-fix55
    vids, bydir, index = [], {}, {}
    for i, (d, f) in enumerate(pool):
        w = match_words(os.path.splitext(f)[0], ign)
        vids.append((d, f, w))
        bydir.setdefault(d, []).append(i)
        for x in w:
            index.setdefault(x, []).append(i)
    sizes = {e['path']: e['size'] for e in ents}
    out = {}
    for p, k, dp in found:
        dp = dp.rstrip('/')
        names = [(match_words(n, ign), wt, lab) for n, wt, lab in match_disc_names(p, k) if n]
        cand = set()
        for w, wt, lab in names:
            for x in w:
                lst = index.get(x)
                if lst and len(lst) <= 400:
                    cand.update(lst)
        for d, lst in bydir.items():
            if d == dp or d.startswith(dp + '/') or d == os.path.dirname(dp) or os.path.dirname(d) == os.path.dirname(dp):
                cand.update(lst)
        ms = []
        for i in cand:
            d, f, w = vids[i]
            best, why = 0, ''
            for nw, wt, lab in names:
                pts, y = match_name_points(nw, w)
                pts = int(round(pts * wt))
                if pts > best:
                    best, why = pts, y + lab
            fp, fy = match_folder_points(d, dp, len(bydir.get(d, [])), per.get(dp, 1))
            if best < 10 and not fy.startswith('the only disc and'):
                continue
            full = os.path.join(d, f)
            try:
                vs = os.path.getsize(full)
            except OSError:
                continue
            ds = sizes.get(p) or 0
            sp, sy = (10, 'the size is plausible for this disc') if ds and 0.1 * ds <= vs <= 1.3 * ds else (0, '')
            total = min(100, best + fp + sp)
            if total < MATCH_MIN:
                continue
            ms.append({'path': full, 'file': f, 'dir': os.path.relpath(d, root) if d != root else '', 'size': vs,
                       'score': total, 'why': [[t, n] for t, n in ((why, best), (fy, fp), (sy, sp)) if t]})  # redline-fix55: each reason with its points
        ms.sort(key=lambda m: (-m['score'], m['path'].lower()))
        out[p] = ms[:3]
        DISC_POOL[p] = out[p]
    return out

def disc_match(path):  # redline-fix54: read the disc, compare its title lengths with the matched videos, and return their details
    s = load_settings()
    p = safe(path, s)
    ms = DISC_POOL.get(p)
    if not ms:
        raise ValueError('no matches are stored for this disc, run the disc search again')
    sig = disc_sig(p)  # redline-fix58
    full = disc_full_get(p)
    if full:
        return {'matches': full['matches'], 'main_len': full['main_len']}
    info = disc_open(p)
    lens = [t['duration'] for t in info['titles'] if t.get('duration')]
    main = next((t['duration'] for t in info['titles'] if t['title'] == info['main']), 0)
    with LIB_LOCK:
        cache = read_json(LIBRARY, {})
    out = []
    for m0 in ms:
        m = dict(m0)
        try:
            st = os.stat(m['path'])
        except OSError:
            continue
        c = cache.get(m['path'])
        if not (c and c.get('size') == st.st_size and c.get('streams')):
            key = (m['path'], st.st_size, int(st.st_mtime))
            c = DISC_PROBE.get(key)
            if c is None:
                try:
                    pi = probe(m['path'])
                    c = {'duration': pi['duration'], 'streams': pi['streams']}
                except Exception as ex:
                    c = {'error': str(ex)[:200]}
                DISC_PROBE[key] = c
        m['streams'] = c.get('streams') or []
        m['duration'] = c.get('duration') or 0
        m['error'] = c.get('error')
        if m['duration'] and lens:
            diff = min(abs(m['duration'] - t) / t for t in lens)
            pts, y = ((45, 'the length matches a disc title (within 1%)') if diff <= 0.01 else
                      (40, 'the length matches a disc title (within 2%)') if diff <= 0.02 else
                      (25, 'the length is close to a disc title (within 5%)') if diff <= 0.05 else
                      (10, 'the length is near a disc title (within 10%)') if diff <= 0.10 else
                      (-25, 'the length is very different from every disc title') if diff > 0.20 else (0, ''))
            m['score'] = max(0, min(100, m['score'] + pts))
            if y:
                m['why'] = m['why'] + [[y, pts]]
        out.append(m)
    out = [m for m in out if m['score'] >= MATCH_MIN]  # redline-fix61: after the length check a weak match is not a match
    out.sort(key=lambda m: (-m['score'], m['path'].lower()))
    with DISC_LOCK:  # redline-fix60: the number and the stored result change together
        DISC_SEQ[0] += 1
        DISC_FULL[p] = {'sig': sig, 'matches': out, 'main_len': main, 'seq': DISC_SEQ[0]}
    return {'matches': out, 'main_len': main}

def disc_video_delete(path, video):  # redline-fix62: delete one video that the disc finder matched to this disc
    s = load_settings()
    if not s['delete_original_enabled']:
        raise ValueError('deleting is turned off in Settings')
    p, v = safe(str(path), s), safe(str(video), s)
    root = lib_root(s).rstrip('/') + '/'
    if not v.startswith(root):
        raise ValueError('only files in the library folder can be deleted here')
    full = disc_full_get(p)
    known = [m['path'] for m in DISC_POOL.get(p, [])] + [m['path'] for m in (full['matches'] if full else [])]
    if v not in known:
        raise ValueError('that video is not one of the matches for this disc, run the disc search again')
    if not os.path.isfile(v):
        raise ValueError('the file is missing, run the disc search again')
    busy = set()
    for j in list_jobs():
        jj = read_json(job_path(j), {}) or {}
        busy.update([jj.get('input'), jj.get('output')])
    if v in busy:
        raise ValueError('a queued or running job is using this file')
    os.remove(v)
    entries = history()
    changed = False
    for e in entries:
        if e.get('in') == v and not e.get('original_deleted'):
            e['original_deleted'] = True
            changed = True
            cmp_drop(e.get('id'))
        if e.get('out') == v and not e.get('out_deleted'):
            e['out_deleted'] = True
            changed = True
            cmp_drop(e.get('id'))
    if changed:
        history_write(entries)
    with LIB_LOCK:
        cache = read_json(LIBRARY, {})
        if cache.pop(v, None) is not None:
            write_json(LIBRARY, cache)
    with DISC_LOCK:  # every disc that listed this video loses it, with the stored scores kept in step
        for q in list(DISC_POOL):
            if not any(m['path'] == v for m in DISC_POOL[q]):
                continue
            f = DISC_FULL.get(q)
            ok = bool(f) and f['sig'] == disc_sig(q)
            DISC_POOL[q] = [m for m in DISC_POOL[q] if m['path'] != v]
            if ok:
                DISC_SEQ[0] += 1
                DISC_FULL[q] = {'sig': disc_sig(q), 'matches': [m for m in f['matches'] if m['path'] != v], 'main_len': f['main_len'], 'seq': DISC_SEQ[0]}
        top = DISC_SEQ[0]
    f = disc_full_get(p)
    return {'ok': True, 'matches': f['matches'] if f else DISC_POOL.get(p, []), 'main_len': f['main_len'] if f else 0, 'seq': top}

def hist_info():  # redline-fix35
    def size(p):
        try:
            return os.path.getsize(p)
        except OSError:
            return 0
    dd = os.path.join(QUEUE, 'done')
    try:
        jn = [n for n in os.listdir(dd) if n.endswith('.json')]
    except OSError:
        jn = []
    return {'history': {'count': len(history()), 'bytes': size(HISTORY)},
            'jobs': {'count': len(jn), 'bytes': sum(size(os.path.join(dd, n)) for n in jn)}}

def hist_view(what):  # redline-fix35
    rows = []
    if what == 'jobs':
        dd = os.path.join(QUEUE, 'done')
        try:
            names = [n for n in os.listdir(dd) if n.endswith('.json')]
        except OSError:
            names = []
        for n in names:
            j = read_json(os.path.join(dd, n), None) or {}
            rows.append({'name': os.path.basename(j.get('output') or j.get('input') or n), 'when': j.get('created'), 'by': j.get('by')})
        rows.sort(key=lambda x: x.get('when') or 0, reverse=True)
    else:
        for e in reversed(history()):
            rows.append({'name': os.path.basename(e.get('out') or e.get('in') or ''), 'when': e.get('finished') or e.get('started'), 'result': e.get('result')})
    return {'total': len(rows), 'rows': rows[:200]}

def jobs_clear():  # redline-fix35: the saved copies of added subtitles go too, unless a job still in the queue uses them
    try:
        tot_sync()
    except Exception:
        pass
    live = set()
    for j in list_jobs():
        live.update((read_json(job_path(j), {}) or {}).get('inputs') or [])
    dd = os.path.join(QUEUE, 'done')
    try:
        names = [n for n in os.listdir(dd) if n.endswith('.json')]
    except OSError:
        names = []
    for n in names:
        p = os.path.join(dd, n)
        job = read_json(p, None) or {}
        for x in job.get('inputs') or []:
            if x not in live and os.path.realpath(x).startswith(os.path.realpath(SUBS_Q) + os.sep):
                remove(x)
        remove(p)
    return {'ok': True, 'cleared': len(names)}

def clear_history():
    history_write([])
    cmp_drop()
    return {'ok': True}

def delete_original(jid, accept=False):
    s = load_settings()
    if not s['delete_original_enabled']:
        raise ValueError('deleting originals is turned off in Settings')
    entries = history()
    for e in entries:
        if e.get('id') == jid:
            break
    else:
        raise ValueError('job not found in the finished list')
    if e.get('result') != 'ok' or not (e.get('verified') or accept):
        raise ValueError('only verified jobs can have their original deleted')
    if e.get('out_deleted'):
        raise ValueError('the new copy was deleted, not deleting the original')
    if e.get('original_deleted'):
        raise ValueError('original already deleted')
    src, out = safe(e['in'], s), e['out']
    if os.path.realpath(src) == os.path.realpath(out):
        raise ValueError('source and output are the same file')
    if not os.path.isfile(out):
        raise ValueError('the new file is missing, not deleting the original')
    if disc_kind_of(src):
        disc_delete(src)
    else:
        os.remove(src)
    cmp_drop(jid)
    e['original_deleted'] = True
    if not e.get('verified'):
        e['accepted'] = True
    history_write(entries)
    with LIB_LOCK:
        cache = read_json(LIBRARY, {})
        if cache.pop(src, None) is not None:
            write_json(LIBRARY, cache)
    if s.get('finished_autoclear'):
        hist_delete(jid)  # redline-fix14: nothing left to act on, so the row goes (totals keep the job)
    return {'ok': True}

# redline-names: bulk delete of verified originals
def bulk_ok(e):
    return e.get('result') == 'ok' and e.get('verified') and not e.get('original_deleted') and not e.get('out_deleted') and os.path.realpath(e.get('in') or '') != os.path.realpath(e.get('out') or '')  # redline-fix56: a file that replaced itself has no separate original

def bulk_list():
    s = load_settings()
    files = []
    for e in history():
        if not bulk_ok(e):
            continue
        src, out = e.get('in') or '', e.get('out') or ''
        if not reachable(os.path.dirname(src) or '/', s['drive_timeout']):
            why = 'drive not reachable right now'
        elif not os.path.exists(src):
            why = 'original is already gone'
        elif not os.path.isfile(out):
            why = 'new copy is missing'
        else:
            why = ''
        files.append({'id': e['id'], 'in': src, 'out': out, 'insize': e.get('insize') or 0,
                      'outsize': e.get('outsize') or 0, 'finished': e.get('finished'), 'problem': why})
    files.reverse()
    return {'enabled': s['delete_original_enabled'], 'files': files}

def delete_originals(ids):
    if not isinstance(ids, list) or not ids:
        raise ValueError('nothing selected')
    if len(ids) > 1000:
        raise ValueError('too many at once')
    if not load_settings()['delete_original_enabled']:
        raise ValueError('deleting originals is turned off in Settings')
    done, failed = [], []
    for jid in ids:
        jid = str(jid)
        try:
            delete_original(jid)
            done.append(jid)
        except Exception as e:
            failed.append({'id': jid, 'error': str(e)})
    return {'deleted': done, 'failed': failed}

# redline-failactions
def delete_output(jid):
    s = load_settings()
    entries = history()
    for e in entries:
        if e.get('id') == jid:
            break
    else:
        raise ValueError('job not found in the finished list')
    if e.get('result') != 'ok' or e.get('verified'):
        raise ValueError('only a new copy that failed the check can be deleted here')
    if e.get('original_deleted'):
        raise ValueError('the original was already deleted, not deleting the only copy')
    if e.get('out_deleted'):
        raise ValueError('new copy already deleted')
    src, out = e['in'], safe(e['out'], s)
    if os.path.realpath(src) == os.path.realpath(out):
        raise ValueError('source and output are the same file')
    if not os.path.isfile(src):
        raise ValueError('the original is missing, not deleting the new copy')
    if os.path.isfile(out):
        os.remove(out)
    cmp_drop(jid)
    e['out_deleted'] = True
    history_write(entries)
    with LIB_LOCK:
        cache = read_json(LIBRARY, {})
        if cache.pop(out, None) is not None:
            write_json(LIBRARY, cache)
    return {'ok': True}

# redline-compare
CMP_DIR = os.path.join(STATE, 'compare')
CMP_LOCK = threading.Lock()
TONEMAP = 'zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p'

def cmp_drop(jid=None):
    shutil.rmtree(os.path.join(CMP_DIR, jid) if jid else CMP_DIR, ignore_errors=True)

DUPCMP = os.path.join(STATE, 'dupcmp.json')  # redline-fix72: pairs of files from a duplicate group opened in Compare
DUPCMP_LOCK = threading.Lock()

def dup_cmp_get(jid):
    if not str(jid).startswith('dup'):
        return None
    return (read_json(DUPCMP, {}) or {}).get(jid)

def dup_cmp_open(a, b):
    s = load_settings()
    a, b = safe(str(a), s), safe(str(b), s)
    root = lib_root(s).rstrip('/') + '/'
    if not a.startswith(root) or not b.startswith(root):
        raise ValueError('only files in the library folder can be compared here')
    if a == b:
        raise ValueError('pick two different files')
    if not os.path.isfile(a) or not os.path.isfile(b):
        raise ValueError('a file is missing, press Scan library')
    x, y = os.stat(a), os.stat(b)
    if (x.st_dev, x.st_ino) == (y.st_dev, y.st_ino):
        raise ValueError('both names are the same file')
    jid = 'dup' + hashlib.sha1((a + '\0' + b).encode('utf-8')).hexdigest()[:14]
    with DUPCMP_LOCK:
        reg = read_json(DUPCMP, {}) or {}
        reg[jid] = {'a': a, 'b': b, 't': time.time()}
        for k in sorted(reg, key=lambda k: reg[k].get('t', 0))[:max(0, len(reg) - 60)]:
            reg.pop(k, None)
        write_json(DUPCMP, reg)
    return {'id': jid}

def cmp_entry(jid):
    if not valid_id(jid):
        raise ValueError('bad job id')
    dp = dup_cmp_get(jid)
    if dp:
        s = load_settings()
        a, b = safe(dp['a'], s), safe(dp['b'], s)
        if not os.path.isfile(a) or not os.path.isfile(b):
            raise ValueError('one of the two files is missing or was renamed, close this and scan the library again')
        return {'id': jid, 'in': a, 'out': b, 'result': 'ok', 'mode': 'dup', 'verified': False, 'disc': None}, a, b
    for e in history():
        if e.get('id') == jid:
            break
    else:
        raise ValueError('job not found in the finished list')
    if e.get('result') != 'ok' or e.get('original_deleted') or e.get('out_deleted'):
        raise ValueError('both the original and the new copy are needed to compare')
    s = load_settings()
    if e.get('disc'):  # redline-fix67: a disc job is compared with the disc title it was made from
        if e.get('mode') != 'encode':
            raise ValueError('a copy to MKV looks the same as the disc, so there is nothing to compare')
        out = safe(e['out'], s)
        if not os.path.isfile(out):
            raise ValueError('the new copy is missing')
        pre, dsrc, p, n = disc_args(e['in'], (e['disc'] or {}).get('title'))
        return e, dsrc, out
    src, out = safe(e['in'], s), safe(e['out'], s)
    if not os.path.isfile(src) or not os.path.isfile(out):
        raise ValueError('the original or the new copy is missing')
    return e, src, out

def cmp_pre(e):  # redline-fix67: input options for a disc title, none for a file
    return disc_args(e['in'], (e['disc'] or {}).get('title'))[0] if e.get('disc') else []

def cmp_dur(e):  # redline-fix67: length of a disc title from the saved job when ffprobe gives none
    if not e.get('disc'):
        return 0
    return (read_json(os.path.join(QUEUE, 'done', str(e.get('id')) + '.json'), {}) or {}).get('src_duration') or 0

def cmp_video(path, pre=(), dur0=0):
    d = ffprobe(path, pre=pre)
    v = next((x for x in d.get('streams', []) if x.get('codec_type') == 'video' and not x.get('disposition', {}).get('attached_pic')), None)
    if not v:
        raise ValueError('no video stream in ' + os.path.basename(path))
    try:
        n, m = (v.get('avg_frame_rate') or v.get('r_frame_rate') or '0/1').split('/')
        fps = float(n) / float(m)
    except (ValueError, ZeroDivisionError):
        fps = 0
    return {'dur': float(d.get('format', {}).get('duration') or 0) or float(dur0 or 0), 'fps': fps or 24.0,
            'hdr': v.get('color_transfer') in ('smpte2084', 'arib-std-b67'),
            'deep': '10' in (v.get('pix_fmt') or '') or '12' in (v.get('pix_fmt') or ''),
            'w': v.get('width') or 0, 'h': v.get('height') or 0}

GEO_CACHE = {}  # redline-fix73: how to crop the two pictures so they line up
CROP_SAMPLES = (0.2, 0.5, 0.8)

def crop_arg(c):
    return 'crop=%d:%d:%d:%d' % (c[2], c[3], c[0], c[1])

def cmp_crop(path, pre, dur, w, h):
    # the active picture (x, y, w, h): cropdetect on a few frames, the largest box seen, so a dark scene cannot cut into the picture
    box = None
    for f in (CROP_SAMPLES if dur else (0,)):
        cmd = ['nice', '-n', '10', 'ffmpeg', '-hide_banner', '-nostdin', '-ss', '%.1f' % (dur * f)] + list(pre) + ['-i', path, '-map', '0:v:0',
               '-frames:v', '12', '-vf', 'cropdetect=limit=0.1:round=2:reset=0', '-f', 'null', '-']  # redline-fix74: a fraction scales with the bit depth, a whole number is read as 8-bit only
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            continue
        m = re.findall(r'crop=(\d+):(\d+):(\d+):(\d+)', r.stderr or '')
        if not m:
            continue
        cw, ch, cx, cy = [int(x) for x in m[-1]]
        b = [cx, cy, cx + cw, cy + ch]
        box = b if box is None else [min(box[0], b[0]), min(box[1], b[1]), max(box[2], b[2]), max(box[3], b[3])]
    if not box:
        return (0, 0, w, h)
    return (box[0], box[1], box[2] - box[0], box[3] - box[1])

def cmp_geo(e, src, out):
    # (crop for the original side, crop for the new side), each (x, y, w, h) or None. Only when the pictures do not line up as they are.
    pre = cmp_pre(e)
    try:
        key = (src, out, tuple(pre), os.path.getmtime(out), 0 if pre else os.path.getmtime(src))
    except OSError:
        return None, None
    if key in GEO_CACHE:
        return GEO_CACHE[key]
    res = (None, None)
    try:
        a, b = cmp_video(src, pre, cmp_dur(e)), cmp_video(out)
        if a['w'] and a['h'] and b['w'] and b['h']:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(2) as ex:
                fa = ex.submit(cmp_crop, src, pre, a['dur'], a['w'], a['h'])
                fb = ex.submit(cmp_crop, out, [], b['dur'], b['w'], b['h'])
                ca, cb = fa.result(), fb.result()
            frac = lambda c, w, h: (c[0] / w, c[1] / h, (c[0] + c[2]) / w, (c[1] + c[3]) / h)
            asp = (a['w'] / a['h']) / (b['w'] / b['h'])
            need = abs(asp - 1) > 0.02 or any(abs(x - y) > 0.015 for x, y in zip(frac(ca, a['w'], a['h']), frac(cb, b['w'], b['h'])))
            if need:
                bars = lambda c, w, h: c[2] * c[3] < 0.99 * w * h
                res = (ca if bars(ca, a['w'], a['h']) else None, cb if bars(cb, b['w'], b['h']) else None)
    except Exception:
        res = (None, None)
    GEO_CACHE[key] = res
    return res

def cmp_info(jid):
    e, src, out = cmp_entry(jid)
    a, b = cmp_video(src, cmp_pre(e), cmp_dur(e)), cmp_video(out)
    ca, cb = cmp_geo(e, src, out)
    dur = min(a['dur'], b['dur']) or a['dur']
    spots = [round(dur * (0.05 + 0.9 * (i + 0.5) / 6), 3) for i in range(6)]
    cached = read_json(os.path.join(CMP_DIR, jid, 'ssimc.json' if (ca or cb) else 'ssim.json'), {})
    return {'id': jid, 'in': e['in'] if e.get('disc') else src, 'out': out, 'duration': dur, 'fps': a['fps'], 'spots': spots,
            'hdr': a['hdr'] or b['hdr'], 'size': [ca[2], ca[3]] if ca else [a['w'], a['h']], 'crop': [bool(ca), bool(cb)], 'ssim': cached, 'disc': bool(e.get('disc')), 'durs': [round(a['dur'], 1), round(b['dur'], 1)],
            'verified': bool(e.get('verified')), 'dup': e.get('mode') == 'dup', 'delete_enabled': load_settings()['delete_original_enabled'] and not e.get('disc') and e.get('mode') != 'dup'}

def cmp_time(t, dur):
    try:
        t = float(t)
    except ValueError:
        raise ValueError('bad time')
    return max(0.0, min(t, max(0.0, dur - 0.05)))

def cmp_frame(jid, which, t):
    e, src, out = cmp_entry(jid)
    path = src if which == 'o' else out
    pre = cmp_pre(e) if which == 'o' else []
    info = cmp_video(path, pre, cmp_dur(e) if which == 'o' else 0)
    t = cmp_time(t, info['dur'])
    d = os.path.join(CMP_DIR, jid)
    ca, cb = cmp_geo(e, src, out)  # redline-fix73
    cr = ca if which == 'o' else cb
    f = os.path.join(d, '%s-%d%s.jpg' % ('o' if which == 'o' else 'n', round(t * 1000), 'c' if cr else ''))
    if not os.path.isfile(f):
        os.makedirs(d, exist_ok=True)
        cmd = ['ffmpeg', '-v', 'error', '-nostdin', '-y', '-ss', '%.3f' % t] + pre + ['-i', path, '-map', '0:v:0', '-frames:v', '1']
        vfs = (['yadif=deint=interlaced'] if (e.get('disc') and which == 'o') else []) + ([crop_arg(cr)] if cr else []) + ([TONEMAP] if info['hdr'] else [])
        if vfs:
            cmd += ['-vf', ','.join(vfs)]
        cmd += ['-c:v', 'mjpeg', '-q:v', '1', '-qmin', '1', '-f', 'image2', f + '.tmp']
        with CMP_LOCK:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0 or not os.path.isfile(f + '.tmp'):
            remove(f + '.tmp')
            raise ValueError((r.stderr or 'ffmpeg could not read a frame').strip()[-300:])
        os.replace(f + '.tmp', f)
    with open(f, 'rb') as fh:
        return fh.read()

CLIP_LOCK = threading.Lock()  # redline-fix68
CLIP_KEEP = 8

def cmp_clip(jid, side, t, length):
    # redline-fix68: a short browser-friendly clip of one side (video without sound, plus every audio track as its own file)
    e, src, out = cmp_entry(jid)
    if side not in ('o', 'n'):
        raise ValueError('bad side')
    try:
        t = max(0.0, float(t))
        length = min(60.0, max(5.0, float(length)))
    except (TypeError, ValueError):
        raise ValueError('bad time or length')
    if not clip_encoder():
        raise ValueError('this ffmpeg has no H.264 encoder (libx264), so clips cannot be made')
    path = src if side == 'o' else out
    pre = cmp_pre(e) if side == 'o' else []
    info = probe(path, pre=pre)
    dur = info['duration'] or (cmp_dur(e) if side == 'o' else 0)
    if dur:
        t = min(t, max(0.0, dur - length))
    v = next((s for s in info['streams'] if s['type'] == 'video'), None)
    if not v:
        raise ValueError('no video stream found')
    auds = [s for s in info['streams'] if s['type'] == 'audio'][:8]
    base = os.path.join(CMP_DIR, jid)
    ca, cb = cmp_geo(e, src, out)  # redline-fix73: bars cropped when the two pictures do not line up
    cr = ca if side == 'o' else cb
    name = 'clip-%s-%d-%d%s' % (side, round(t * 1000), round(length), 'c' if cr else '')
    d = os.path.join(base, name)
    m = read_json(os.path.join(d, 'meta.json'), None)
    if m:
        return m
    try:
        old = sorted([x for x in os.listdir(base) if x.startswith('clip-')], key=lambda x: os.path.getmtime(os.path.join(base, x)))
    except OSError:
        old = []
    for x in old[:max(0, len(old) - CLIP_KEEP + 1)]:
        shutil.rmtree(os.path.join(base, x), ignore_errors=True)
    tmp = d + '.tmp'
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)
    hdr = v.get('transfer') in ('smpte2084', 'arib-std-b67')
    vf = ','.join(['yadif=deint=interlaced'] + ([crop_arg(cr)] if cr else []) + ["scale=-2:'min(720,ih)'"] + ([TONEMAP] if hdr else []))
    L = '%.3f' % length
    cmd = ['nice', '-n', '10', 'ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', '-ss', '%.3f' % t] + list(pre) + ['-i', path,
           '-map', '0:v:%d' % 0, '-t', L, '-vf', vf, '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '22', '-pix_fmt', 'yuv420p', '-an',
           '-movflags', '+faststart', os.path.join(tmp, 'v.mp4')]
    for k, s in enumerate(auds):
        cmd += ['-map', '0:%d' % s['index'], '-t', L, '-vn', '-c:a', 'aac', '-b:a', '128k', '-ac', '2', os.path.join(tmp, 'a%d.m4a' % k)]
    with CLIP_LOCK:
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=600)
        except subprocess.TimeoutExpired:
            shutil.rmtree(tmp, ignore_errors=True)
            raise ValueError('making the clip took too long')
    if r.returncode or not os.path.isfile(os.path.join(tmp, 'v.mp4')):
        shutil.rmtree(tmp, ignore_errors=True)
        raise ValueError('could not make a clip here: ' + ffmpeg_err(r))
    try:
        n1, n2 = (v.get('fps') or '0/1').split('/')
        fps = float(n1) / float(n2)
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    url = lambda f: 'compare_clip_file?id=%s&f=%s/%s' % (jid, name, f)
    m = {'side': side, 't': round(t, 3), 'length': length, 'duration': dur, 'fps': round(fps, 3), 'w': cr[2] if cr else v.get('width'), 'h': cr[3] if cr else v.get('height'),
         'video': url('v.mp4'),
         'audio': [dict({x: s.get(x) for x in ('lang', 'title', 'codec', 'profile', 'channels', 'layout', 'default', 'comment')}, file=url('a%d.m4a' % k))
                   for k, s in enumerate(auds) if os.path.isfile(os.path.join(tmp, 'a%d.m4a' % k))]}
    write_json(os.path.join(tmp, 'meta.json'), m)
    shutil.rmtree(d, ignore_errors=True)
    os.replace(tmp, d)
    return m

def clip_path(jid, f):  # redline-fix68
    if not valid_id(jid) or not re.match(r'^clip-[on]-\d+-\d+c?/(v\.mp4|a[0-7]\.m4a)$', f or ''):
        raise ValueError('bad clip file')
    p = os.path.join(CMP_DIR, jid, f)
    if not os.path.isfile(p):
        raise ValueError('that clip is gone, make it again')
    return p

def cmp_ssim(jid, t):
    e, src, out = cmp_entry(jid)
    a, b = cmp_video(src, cmp_pre(e), cmp_dur(e)), cmp_video(out)
    t = cmp_time(t, min(a['dur'], b['dur']) or a['dur'])
    key = str(round(t * 1000))
    ca, cb = cmp_geo(e, src, out)  # redline-fix73
    sf = os.path.join(CMP_DIR, jid, 'ssimc.json' if (ca or cb) else 'ssim.json')
    cached = read_json(sf, {})
    if key in cached:
        return {'t': t, 'ssim': cached[key]}
    fmt = 'yuv420p10le' if a['deep'] or b['deep'] else 'yuv420p'
    sa, sb = (ca[2], ca[3]) if ca else (a['w'], a['h']), (cb[2], cb[3]) if cb else (b['w'], b['h'])
    sc = 'scale=%d:%d:flags=bicubic,' % sa if sa != sb else ''
    ya = ('yadif=deint=interlaced,' if e.get('disc') else '') + (crop_arg(ca) + ',' if ca else '')
    yb = crop_arg(cb) + ',' if cb else ''
    cmd = ['ffmpeg', '-hide_banner', '-nostats', '-nostdin', '-ss', '%.3f' % t] + cmp_pre(e) + ['-i', src, '-ss', '%.3f' % t, '-i', out,
           '-filter_complex', '[0:v:0]%sformat=%s,setpts=PTS-STARTPTS[a];[1:v:0]%sformat=%s,setpts=PTS-STARTPTS[b];[a][b]ssim' % (ya, fmt, yb + sc, fmt),
           '-frames:v', '1', '-f', 'null', '-']
    with CMP_LOCK:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    m = re.search(r'All:([0-9.]+)', r.stderr or '')
    if not m:
        raise ValueError((r.stderr or 'ffmpeg could not compare the frames').strip()[-300:])
    v = round(float(m.group(1)) * 100, 2)
    os.makedirs(os.path.dirname(sf), exist_ok=True)
    cached = read_json(sf, {})
    cached[key] = v
    write_json(sf, cached)
    return {'t': t, 'ssim': v}

# redline-totals
TOTALS = os.path.join(STATE, 'totals.json')
TOT_LOCK = threading.Lock()

def tot_load():
    t = read_json(TOTALS, {})
    if not isinstance(t, dict):
        t = {}
    t.setdefault('since', 0)
    t.setdefault('jobs', {})
    t.setdefault('run', None)
    return t

def tot_sync():
    with TOT_LOCK:
        t = tot_load()
        before = json.dumps(t, sort_keys=True)
        now = time.time()
        ctl = read_json(CONTROL, {})
        cur = read_json(CURRENT, None)
        cj = cur.get('job') if cur else None
        busy = bool(cur) or (bool(ctl.get('run')) and any(j != cj for j in list_jobs()))
        r = t['run']
        if busy and (not r or r.get('ended')):
            t['run'] = {'started': now, 'ended': None}
        elif not busy and r and not r.get('ended'):
            r['ended'] = now
        for e in history():
            jid = e.get('id')
            if not jid or not e.get('in') or (e.get('finished') or 0) < t['since']:
                continue
            rec = t['jobs'].get(jid, {})
            if 'mode' not in rec:
                j = read_json(os.path.join(QUEUE, 'done', jid + '.json'), None) or read_json(os.path.join(QUEUE, 'failed', jid + '.json'), None) or {}
                rec['mode'] = j.get('mode')
                rec['duration'] = j.get('src_duration')
            for k in ('result', 'insize', 'outsize', 'elapsed', 'finished', 'verified', 'original_deleted', 'out_deleted'):
                rec[k] = e.get(k)
            t['jobs'][jid] = rec
        if json.dumps(t, sort_keys=True) != before:
            write_json(TOTALS, t)
        return t

def tot_watch():
    while True:
        try:
            tot_sync()
        except Exception:
            pass
        time.sleep(5)

def tot_agg(recs):
    ok = [r for r in recs if r.get('result') == 'ok']
    return {'freed': sum(max(0, (r.get('insize') or 0) - (r.get('outsize') or 0)) for r in ok if r.get('original_deleted')),
            'ready': sum(max(0, (r.get('insize') or 0) - (r.get('outsize') or 0)) for r in ok if not r.get('original_deleted') and not r.get('out_deleted')),
            'done': len(ok), 'time': sum(r.get('elapsed') or 0 for r in recs)}

def tot_speeds(recs):
    sp = {}
    for mode in ('encode', 'copy'):
        rs = [r for r in recs if r.get('result') == 'ok' and r.get('mode') == mode and r.get('duration') and (r.get('elapsed') or 0) > 1]
        if rs:
            sp[mode] = sum(r['duration'] for r in rs) / sum(r['elapsed'] for r in rs)
    return sp

def tot_allowed(s, ts):
    if not s['quiet_enabled']:
        return True
    now = time.strftime('%H:%M', time.localtime(ts))
    a, b = s['quiet_start'], s['quiet_end']
    return a <= now < b if a <= b else (now >= a or now < b)

def tot_estimate(st):
    s = load_settings()
    t = tot_load()
    recs = list(t['jobs'].values())
    sp = tot_speeds(recs)
    now = time.time()
    left, known, frees = 0.0, True, 0
    cur = st.get('current')
    if cur:
        cs = job_summary(cur.get('job')) if cur.get('job') else None
        if cs:
            frees += max(0, (cs.get('src_size') or 0) - (cs.get('projected') or 0))
        if cur.get('eta'):
            left += cur['eta']
        else:
            spd = sp.get((cs or {}).get('mode'))
            dur = float(cur.get('duration') or 0)
            if spd and dur:
                left += max(0.0, dur - (cur.get('pos') or 0)) / spd
            elif dur:
                known = False
    clock = now + left
    for q in st.get('queue', []):
        frees += max(0, (q.get('src_size') or 0) - (q.get('projected') or 0))
        j = read_json(job_path(q['id']), {})
        spd = sp.get(j.get('mode'))
        dur = float(j.get('src_duration') or 0)
        if not spd or not dur:
            known = False
            continue
        n = 0
        while not tot_allowed(s, clock) and n < 1440:
            clock += 60 - clock % 60
            n += 1
        clock += dur / spd
    has = bool(cur) or bool(st.get('queue'))
    return {'has': has, 'known': known and has, 'left': clock - now, 'finish': clock, 'frees': frees}

def tot_status():
    t = tot_load()
    recs = list(t['jobs'].values())
    r = t['run'] or {}
    run = [x for x in recs if r.get('started') and (x.get('finished') or 0) >= r['started'] and (not r.get('ended') or (x.get('finished') or 0) <= r['ended'] + 10)]
    return {'all': tot_agg(recs), 'run': tot_agg(run), 'run_started': r.get('started'), 'run_ended': r.get('ended'), 'since': t['since']}

def tot_reset():
    with TOT_LOCK:
        r = tot_load()['run']
        write_json(TOTALS, {'since': time.time(), 'jobs': {}, 'run': r})
    return {'ok': True}

# redline-access
USER_HEADERS = ('Remote-Name', 'Remote-User', 'X-Forwarded-User', 'X-Auth-Request-Preferred-Username', 'X-Auth-Request-User',
                'X-authentik-name', 'X-authentik-username', 'X-Remote-User', 'X-Forwarded-Email', 'X-Auth-Request-Email', 'Remote-Email')

def who(headers):
    # display only: a client on the LAN can send any header it likes, so this never grants access
    for h in USER_HEADERS:
        v = (headers.get(h) or '').strip()
        if v:
            return v[:120]
    return None

def allowed_list():
    env = os.environ.get('REDLINE_ALLOWED_CLIENTS')
    return parse_networks(env if env is not None else load_settings()['allowed_clients'])

def client_ok(addr, nets=None):
    import ipaddress
    nets = allowed_list() if nets is None else nets
    if not nets:
        return True
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if getattr(ip, 'ipv4_mapped', None):
        ip = ip.ipv4_mapped
    if ip.is_loopback:  # redline-fix45: this machine is always allowed
        return True
    return any(ip.version == n.version and ip in n for n in nets)

def save_settings_from(r, addr):
    env = os.environ.get('REDLINE_ALLOWED_CLIENTS')
    if env is None and not client_ok(addr, parse_networks(r.get('allowed_clients', ''))):
        raise ValueError('allowed clients would lock out this device (%s). Add its address or network to the list.' % addr)
    return {'settings': subs_mask(save_settings(r))}

def settings_info():
    s = load_settings()
    dev = vaapi_device(s)
    return {'settings': subs_mask(s), 'ffsubsync': bool(shutil.which(s['subs_tool'])), 'devices': vaapi_devices(), 'ffmpeg': bool(shutil.which('ffmpeg')),
            'ffprobe': bool(shutil.which('ffprobe')), 'mkvpropedit': bool(shutil.which('mkvpropedit')),
            'device_in_use': dev, 'device_ok': bool(dev) and os.path.exists(dev),
            'device_name': gpu_name(dev), 'device_names': {d: gpu_name(d) for d in vaapi_devices()},
            'apprise': bool(shutil.which('apprise')), 'org_presets': org_presets(),
            'org_defaults': {'org_res': DEFAULTS['org_res'], 'org_codecs': DEFAULTS['org_codecs']}}  # redline-fix79

# redline-subs: find subtitles on OpenSubtitles, check their timing with ffsubsync, then save them next to the film or add them to a job
import hashlib, struct, urllib.request, urllib.error
from urllib.parse import quote_plus
SUBS_DIR = os.path.join(STATE, 'subs')
SUBS_DL = os.path.join(SUBS_DIR, 'downloads')
SUBS_Q = os.path.join(QUEUE, 'subs')
for _d in (SUBS_DIR, SUBS_DL, SUBS_Q):
    os.makedirs(_d, exist_ok=True)
SUBS_API = os.environ.get('REDLINE_SUBS_API', 'https://api.opensubtitles.com/api/v1')
SUBS_UA = 'Redline v1.0'
SUBS = {}
SUBS_LOCK = threading.Lock()
SUBS_AUTH = {}
SRT_TIME = re.compile(r'(\d+):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d+):(\d{2}):(\d{2})[,.](\d{1,3})')

class SubsHTTP(ValueError):
    def __init__(self, code, msg):
        ValueError.__init__(self, 'OpenSubtitles: %s (HTTP %s)' % (msg, code))
        self.code = code

def subs_mask(s):
    # the API key and password never go back to the page
    s = dict(s)
    for k in ('subs_key', 'subs_pass'):
        s[k + '_set'] = bool(s.get(k))
        s[k] = ''
    return s

def os_hash(path):
    # OpenSubtitles file hash: file size plus the 64-bit words of the first and last 64 KB
    size = os.path.getsize(path)
    if size < 131072:
        raise ValueError('the file is too small to identify')
    h = size
    with open(path, 'rb') as f:
        for off in (0, size - 65536):
            f.seek(off)
            for (x,) in struct.iter_unpack('<Q', f.read(65536)):
                h = (h + x) & 0xFFFFFFFFFFFFFFFF
    return '%016x' % h

def os_request(method, path, params=None, body=None, auth=True):
    s = load_settings()
    if not s['subs_key']:
        raise ValueError('add your OpenSubtitles API key in Settings first (free: sign in at opensubtitles.com, then open API consumers)')
    url = (SUBS_AUTH.get('base') or SUBS_API) + path
    if params:
        # their docs ask for parameters in alphabetical order, lowercase, with + for spaces
        url += '?' + '&'.join('%s=%s' % (k, quote_plus(str(v).lower(), safe=',')) for k, v in sorted(params.items()) if v not in (None, ''))
    h = {'Api-Key': s['subs_key'], 'User-Agent': SUBS_UA, 'Accept': 'application/json'}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h['Content-Type'] = 'application/json'
    if auth and SUBS_AUTH.get('token'):
        h['Authorization'] = 'Bearer ' + SUBS_AUTH['token']
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h, method=method), timeout=30) as r:
            return json.loads(r.read() or b'{}')
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read() or b'{}')
            msg = j.get('message') or '; '.join(str(x) for x in (j.get('errors') or []))
        except ValueError:
            msg = ''
        raise SubsHTTP(e.code, msg or e.reason)
    except urllib.error.URLError as e:
        raise ValueError('could not reach OpenSubtitles: %s' % e.reason)
    except (socket.timeout, TimeoutError):
        raise ValueError('OpenSubtitles did not answer in time')

def os_login(force=False):
    # optional sign-in: raises the daily download limit
    s = load_settings()
    if not (s['subs_user'] and s['subs_pass']):
        SUBS_AUTH.clear()
        return
    key = (s['subs_key'], s['subs_user'], hashlib.sha256(s['subs_pass'].encode()).hexdigest())
    if not force and SUBS_AUTH.get('key') == key and time.time() < SUBS_AUTH.get('until', 0):
        return
    SUBS_AUTH.clear()
    try:
        j = os_request('POST', '/login', body={'username': s['subs_user'], 'password': s['subs_pass']}, auth=False)
    except SubsHTTP as e:
        if e.code in (400, 401, 403):
            raise ValueError('OpenSubtitles sign-in failed, check the user name and password in Settings (%s)' % e)
        raise
    base = str(j.get('base_url') or '')
    SUBS_AUTH.update(key=key, token=j.get('token'), until=time.time() + 20 * 3600,
                     base=('https://%s/api/v1' % base) if base and 'REDLINE_SUBS_API' not in os.environ and re.fullmatch(r'[\w.\-]+', base) else None)

def subs_prune():
    # checks older than 30 days go; job copies go after 60 days unless a queued job still uses them
    now = time.time()
    try:
        for n in os.listdir(SUBS_DIR):
            p = os.path.join(SUBS_DIR, n)
            if n != 'downloads' and os.path.isdir(p) and now - os.path.getmtime(p) > 30 * 86400:
                shutil.rmtree(p, ignore_errors=True)
        used = set()
        for jid in list_jobs():
            used.update((read_json(job_path(jid), {}) or {}).get('inputs') or [])
        for n in os.listdir(SUBS_Q):
            p = os.path.join(SUBS_Q, n)
            if p not in used and now - os.path.getmtime(p) > 60 * 86400:
                remove(p)
    except OSError:
        pass

def subs_langs(v, s):
    v = ','.join(sorted(set(x.strip().lower() for x in str(v or s['subs_langs']).split(',') if x.strip())))
    if not v or any(x not in OS_LANGS for x in v.split(',')):
        raise ValueError('languages must be OpenSubtitles codes like en or en,fr,pt-br')
    return v

import difflib
# redline-fix2: name closeness for sorting subtitle results
SUB_TAGS = re.compile(r'\b(2160p|1080p|720p|576p|480p|4k|uhd|blu ?ray|bdrip|brrip|remux|web[ -]?dl|webrip|web|hdtv|dvdrip|dvd)\b', re.I)

def sub_norm(s):
    return re.sub(r'[^a-z0-9]+', ' ', str(s or '').lower()).strip()

def name_close(a, b):
    if not a or not b:
        return 0.0
    ta, tb = set(a.split()), set(b.split())
    return 0.5 * difflib.SequenceMatcher(None, a, b).ratio() + 0.5 * len(ta & tb) / len(ta | tb)

def subs_search(path, q, year, langs):
    s = load_settings()
    p = safe(path, s)
    if not reachable(p, s['drive_timeout']):
        raise ValueError('the file is not reachable right now')
    langs = subs_langs(langs, s)
    subs_prune()
    disc = bool(disc_kind_of(p))  # redline-fix17: a disc has no single file to fingerprint, so only the title search is used
    h = None if disc else os_hash(p)
    found = {}
    def add(d, by_hash):
        for it in d.get('data') or []:
            a = it.get('attributes') or {}
            if (a.get('nb_cd') or 1) > 1:
                continue
            fd = a.get('feature_details') or {}
            for f in (a.get('files') or [])[:1]:
                fid = f.get('file_id')
                if not isinstance(fid, int):
                    continue
                code = str(a.get('language') or '').lower()
                x = found.setdefault(fid, {
                    'file_id': fid, 'lang': code, 'lang_name': OS_LANGS.get(code, ('und', code or '?'))[1],
                    'release': str(a.get('release') or f.get('file_name') or '')[:300],
                    'title': ('%s (%s)' % (fd.get('title'), fd.get('year')) if fd.get('year') else str(fd.get('title') or ''))[:200],
                    'hi': bool(a.get('hearing_impaired')), 'forced': bool(a.get('foreign_parts_only')),
                    'ai': bool(a.get('ai_translated') or a.get('machine_translated')), 'trusted': bool(a.get('from_trusted')),
                    'downloads': int(a.get('download_count') or 0), 'fps': a.get('fps'), 'url': a.get('url'), 'match': False})
                if by_hash and a.get('moviehash_match'):
                    x['match'] = True
    if h:
        add(os_request('GET', '/subtitles', {'languages': langs, 'moviehash': h}), True)
    q = re.sub(r'\s+', ' ', str(q or '')).strip()[:200]
    m = re.fullmatch(r'(?:tt)?(\d{5,9})', q, re.I)
    if m:
        add(os_request('GET', '/subtitles', {'imdb_id': int(m.group(1)), 'languages': langs}), False)
    elif q:
        y = str(year or '').strip()
        before = len(found)
        add(os_request('GET', '/subtitles', {'languages': langs, 'query': q, 'year': y if re.fullmatch(r'(19|20)\d\d', y) else None}), False)
        bare = re.sub(r'\s+', ' ', SUB_TAGS.sub(' ', q)).strip()
        if len(found) == before and bare and bare != q:  # redline-fix2: too specific, retry with the title alone
            add(os_request('GET', '/subtitles', {'languages': langs, 'query': bare, 'year': y if re.fullmatch(r'(19|20)\d\d', y) else None}), False)
    out = [x for x in found.values() if x['lang'] in OS_LANGS]
    # redline-fix2: after hash matches, the closest release name to the film's file name comes first
    base = sub_norm(disc_name(p) if disc else os.path.splitext(os.path.basename(p))[0])
    for x in out:
        x['close'] = round(name_close(sub_norm(x['release'] or x['title']), base), 2)
    out.sort(key=lambda x: (not x['match'], -round(x['close'] * 20), x['ai'], -x['downloads']))
    return {'hash': h, 'langs': langs, 'results': out[:80]}

def subs_dir(tid):
    if not re.fullmatch(r'\d+-[0-9a-f]{12}', str(tid or '')):
        raise ValueError('bad subtitle id')
    return os.path.join(SUBS_DIR, tid)

def subs_task(tid):
    d = subs_dir(tid)
    with SUBS_LOCK:
        t = SUBS.get(tid)
        if t:
            return {k: v for k, v in t.items() if k != 'stop'}
    t = read_json(os.path.join(d, 'info.json'), None)
    if not t:
        raise ValueError('that subtitle check is gone, search again')
    if t.get('state') == 'running':
        t.update(state='failed', error='stopped when Redline restarted, press Get again')
    return t

def subs_file(tid, which):
    if which not in ('synced', 'orig'):
        raise ValueError('bad timing choice')
    f = os.path.join(subs_dir(tid), which + '.srt')
    if not os.path.isfile(f):
        raise ValueError('that subtitle file is gone, press Get again')
    return f

def subs_set(tid, save=True, **kw):
    with SUBS_LOCK:
        SUBS[tid].update(kw)
        t = {k: v for k, v in SUBS[tid].items() if k != 'stop'}
    if save:
        write_json(os.path.join(subs_dir(tid), 'info.json'), t)

def subs_get(r):
    s = load_settings()
    p = safe(r.get('path', ''), s)
    try:
        fid = int(r.get('file_id'))
    except (TypeError, ValueError):
        raise ValueError('bad subtitle')
    lang = str(r.get('lang') or '').lower()
    if lang not in OS_LANGS:
        raise ValueError('unknown subtitle language')
    dt = None
    if disc_kind_of(p):  # redline-fix17: a disc title, the audio is read from the disc
        try:
            dt = int(r.get('title'))
        except (TypeError, ValueError):
            raise ValueError('pick a title first')
    n = None
    dur = None
    try:
        a = int(r.get('audio'))
        info = disc_title(p, dt) if dt is not None else probe(p)
        A = [x['index'] for x in info['streams'] if x['type'] == 'audio']
        n = A.index(a) if a in A else None
        dur = info.get('duration')
    except (TypeError, ValueError):
        pass
    tid = '%d-%s' % (fid, hashlib.sha1((p if dt is None else '%s#%d' % (p, dt)).encode()).hexdigest()[:12])
    with SUBS_LOCK:
        if (SUBS.get(tid) or {}).get('state') == 'running':
            return {'id': tid}
        SUBS[tid] = {'id': tid, 'state': 'running', 'phase': 'downloading', 'pct': None, 'path': p, 'file_id': fid,
                     'lang': lang, 'lang3': OS_LANGS[lang][0], 'lang_name': OS_LANGS[lang][1],
                     'hi': bool(r.get('hi')), 'forced': bool(r.get('forced')), 'release': str(r.get('release') or '')[:300],
                     'audio_n': n, 'disc_title': dt, 'dur': dur, 'started': time.time(), 'error': None, 'check': None, 'offset': None, 'scale': None,
                     'score': None, 'note': '', 'quota': None, 'stop': False}
    os.makedirs(subs_dir(tid), exist_ok=True)
    subs_set(tid)
    threading.Thread(target=subs_worker, args=(tid, s), daemon=True).start()
    return {'id': tid}

def subs_download(fid):
    # each subtitle is downloaded once, then kept, so a second Get does not use up the daily allowance
    cache = os.path.join(SUBS_DL, '%d.srt' % fid)
    if os.path.isfile(cache):
        return cache, None
    os_login()
    try:
        j = os_request('POST', '/download', body={'file_id': fid, 'sub_format': 'srt'})
    except SubsHTTP as e:
        if e.code != 401 or not SUBS_AUTH.get('token'):
            raise
        os_login(force=True)
        j = os_request('POST', '/download', body={'file_id': fid, 'sub_format': 'srt'})
    link = j.get('link')
    if not link or not str(link).startswith(('https://', 'http://')):
        raise ValueError(j.get('message') or 'OpenSubtitles did not return a download link')
    try:
        with urllib.request.urlopen(urllib.request.Request(link, headers={'User-Agent': SUBS_UA}), timeout=60) as r:
            data = r.read(5000001)
    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
        raise ValueError('the subtitle download failed: %s' % getattr(e, 'reason', e))
    if not data or len(data) > 5000000:
        raise ValueError('the downloaded subtitle file is empty or too large')
    for enc in ('utf-8-sig', 'cp1252', 'latin-1'):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            pass
    if '-->' not in text:
        raise ValueError('the download is not an SRT subtitle file')
    with open(cache + '.tmp', 'w', encoding='utf-8') as f:
        f.write(text)
    os.replace(cache + '.tmp', cache)
    return cache, {'remaining': j.get('remaining'), 'reset': j.get('reset_time')}

def subs_disc_audio(tid, t, wav):
    # redline-fix17: the chosen audio track of a disc title as a small mono 16 kHz WAV (about 115 MB an hour), for the timing check
    pre, src = disc_input(t['path'], disc_real_kind(t['path']), t['disc_title'])
    prog, errf = wav + '.progress', wav + '.err'
    cmd = ['nice', '-n', '10', 'ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', '-progress', prog] + pre + ['-i', src,
           '-map', '0:a:%d' % t['audio_n'], '-vn', '-sn', '-dn', '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le', '-f', 'wav', wav]
    open(prog, 'w').close()
    with open(errf, 'w') as ef:
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=ef, stdin=subprocess.DEVNULL, start_new_session=True)
    dur = t.get('dur') or 0
    try:
        while p.poll() is None:
            with SUBS_LOCK:
                stop = SUBS[tid].get('stop')
            if stop:
                p.terminate()
                try:
                    p.wait(30)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
                if subs_skipped(tid):
                    raise SubsSkip()
                raise ValueError('Stopped before the timing check finished.')
            m = re.findall(r'out_time_(?:us|ms)=(\d+)', tail(prog, 4096))
            if m and dur:
                subs_set(tid, save=False, pct=round(min(100, int(m[-1]) / 1e6 / dur * 100), 1))
            time.sleep(1)
        if p.returncode != 0:
            last = [x.strip() for x in tail(errf, 4096).splitlines() if x.strip()]
            raise ValueError('could not read the disc audio: %s' % (last[-1][-300:] if last else 'exit code %s' % p.returncode))
    except ValueError:
        remove(wav)
        raise
    finally:
        remove(prog)
        remove(errf)

class SubsSkip(Exception):  # redline-fix31
    pass

def subs_skipped(tid):
    with SUBS_LOCK:
        return bool(SUBS.get(tid, {}).get('skip'))

def subs_worker(tid, s):
    d = subs_dir(tid)
    orig, synced, log = os.path.join(d, 'orig.srt'), os.path.join(d, 'synced.srt'), os.path.join(d, 'check.log')
    wav = None
    try:
        t = subs_task(tid)
        src, quota = subs_download(t['file_id'])
        shutil.copyfile(src, orig)
        remove(synced)
        subs_set(tid, phase='checking', pct=0, quota=quota)
        tool = shutil.which(s['subs_tool'])
        if not tool:
            subs_set(tid, state='done', phase='', check='missing')
            return
        ref = t['path']
        if t.get('disc_title') is not None:  # redline-fix17: ffsubsync cannot read a disc, so the title's audio goes to a small WAV first
            if t['audio_n'] is None:
                raise ValueError('Tick an audio track in the Audio list first, the timing is checked against it.')
            wav = os.path.join(d, 'ref.wav')
            subs_set(tid, phase='extracting', pct=0)
            subs_disc_audio(tid, t, wav)
            ref = wav
            subs_set(tid, phase='checking', pct=0)
        cmd = ['nice', '-n', '10', tool, ref, '-i', orig, '-o', synced, '--skip-sync-on-low-quality']
        if t['audio_n'] is not None and wav is None:
            cmd += ['--reference-stream', 'a:%d' % t['audio_n']]
        env = dict(os.environ, COLUMNS='200', NO_COLOR='1', TERM='dumb')
        with open(log, 'w') as lf:
            lf.write('== command: ' + ' '.join(cmd) + '\n')
            lf.flush()
            p = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env, start_new_session=True)
        while p.poll() is None:
            with SUBS_LOCK:
                stop = SUBS[tid].get('stop')
            if stop:
                p.terminate()
                try:
                    p.wait(30)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
                if wav:
                    remove(wav)
                if subs_skipped(tid):
                    remove(synced)
                    subs_set(tid, state='done', phase='', check='skipped')
                    return
                subs_set(tid, state='failed', phase='', error='Stopped before the timing check finished.')
                return
            m = re.findall(r'([\d.]+)/([\d.]+) \[', tail(log, 4096))
            if m:
                try:
                    subs_set(tid, save=False, pct=round(min(100, 100 * float(m[-1][0]) / float(m[-1][1])), 1))
                except (ValueError, ZeroDivisionError):
                    pass
            time.sleep(1)
        if wav:
            remove(wav)
        with open(log, encoding='utf-8', errors='replace') as f:
            text = f.read()
        if p.returncode != 0 or not os.path.isfile(synced):
            last = [x.strip() for x in text.splitlines() if x.strip()]
            raise ValueError('the timing check failed: %s' % (last[-1][-300:] if last else 'exit code %s' % p.returncode))
        num = lambda k: (lambda m: float(m.group(1)) if m else None)(re.search(k + r':\s*(-?[\d.]+)', text))
        low = re.search(r'low-quality alignment \(([^)]*)\)', text)
        subs_set(tid, state='done', phase='', check='unsure' if low else 'ok', offset=num('offset seconds'),
                 scale=num('framerate scale factor'), score=num('score'), note=low.group(1) if low else '')
    except SubsSkip:
        if wav:
            remove(wav)
        remove(synced)
        subs_set(tid, state='done', phase='', check='skipped')
    except Exception as e:
        if wav:
            remove(wav)
        subs_set(tid, state='failed', phase='', error=str(e))

def subs_skip(tid):
    # stops the timing check but keeps the downloaded subtitle with its original timing
    subs_dir(tid)
    with SUBS_LOCK:
        t = SUBS.get(tid)
        if t and t.get('state') == 'running':
            t['skip'] = True
            t['stop'] = True
    return {'ok': True}

def subs_stop(tid):
    subs_dir(tid)
    with SUBS_LOCK:
        if tid in SUBS:
            SUBS[tid]['stop'] = True
    return {'ok': True}

def subs_cues(tid, which):
    with open(subs_file(tid, which), encoding='utf-8', errors='replace') as f:
        text = f.read().replace('\r', '')
    out = []
    for block in re.split(r'\n\s*\n', text):
        lines = block.strip().split('\n')
        for i, l in enumerate(lines):
            m = SRT_TIME.search(l)
            if m:
                g = [int(x) for x in m.groups()]
                a = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 10 ** len(m.group(4))
                b = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 10 ** len(m.group(8))
                body = re.sub(r'<[^>]+>|\{\\[^}]*\}', '', '\n'.join(lines[i + 1:])).strip()
                if body:
                    out.append([round(a, 3), round(b, 3), body[:500]])
                break
    out.sort(key=lambda c: c[0])
    return {'cues': out}

def shift_val(v):  # redline-fix29
    if v in (None, ''):
        return 0.0
    if isinstance(v, bool):
        raise ValueError('bad timing shift')
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ValueError('bad timing shift')
    if v != v or not -600 <= v <= 600:
        raise ValueError('the timing shift must be between -600 and 600 seconds')
    return round(v, 3)

def scale_val(v):  # redline-fix30
    if v in (None, ''):
        return 1.0
    if isinstance(v, bool):
        raise ValueError('bad speed change')
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ValueError('bad speed change')
    if v != v or not 0.7 <= v <= 1.3:
        raise ValueError('the speed change must be within 30 percent')
    return round(v, 6)

def srt_shift(src, dst, secs, scale=1.0):  # redline-fix29, fix30
    # moves every cue by secs (positive = later) and stretches the times by scale, counted from the first line, so the first line stays put;
    # a cue that would end before 0 is dropped, one that would start before 0 starts at 0
    with open(src, encoding='utf-8-sig', errors='replace') as f:
        text = f.read().replace('\r', '')
    def fmt(t):
        ms = int(round(t * 1000))
        return '%02d:%02d:%02d,%03d' % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)
    cues = []
    for block in re.split(r'\n\s*\n', text):
        lines = block.strip('\n').split('\n')
        for i, l in enumerate(lines):
            m = SRT_TIME.search(l)
            if not m:
                continue
            g = [int(x) for x in m.groups()]
            a = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 10 ** len(m.group(4))
            b = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 10 ** len(m.group(8))
            cues.append((a, b, l[:m.start()], l[m.end():], '\n'.join(lines[i + 1:])))
            break
    first = min((c[0] for c in cues), default=0.0)
    out = []
    for a, b, pre, post, body in cues:
        a = first + (a - first) * scale + secs
        b = first + (b - first) * scale + secs
        if b > 0:
            out.append('%d\n%s\n%s' % (len(out) + 1, pre + fmt(max(a, 0)) + ' --> ' + fmt(b) + post, body))
    if not out:
        raise ValueError('every subtitle line would end before the start of the film, so that shift is too far')
    with open(dst + '.tmp', 'w', encoding='utf-8') as f:
        f.write('\n\n'.join(x.rstrip('\n') for x in out) + '\n\n')
    os.replace(dst + '.tmp', dst)
    return len(out)

def subs_shifted(tid, src, which, shift, scale=None):  # redline-fix29, fix30
    sh, sc = shift_val(shift), scale_val(scale)
    if not sh and sc == 1.0:
        return src
    dst = os.path.join(subs_dir(tid), 'shift-%s-%d-%d.srt' % (which, int(round(sh * 1000)), int(round(sc * 1000000))))
    srt_shift(src, dst, sh, sc)
    return dst

def subs_save(r):
    s = load_settings()
    t = subs_task(r.get('id', ''))
    if t.get('state') != 'done':
        raise ValueError('the subtitle is not ready yet')
    src = subs_file(t['id'], r.get('which'))
    video = safe(t['path'], s)
    if not reachable(os.path.dirname(video), s['drive_timeout']):
        raise ValueError('the film\'s folder is not reachable right now')
    # Plex, Jellyfin and Emby read <film name>.<language>[.sdh|.forced].srt next to the film
    base = os.path.splitext(video)[0]
    if t.get('disc_title') is not None:  # redline-fix17: next to the MKV the disc job will make, named like it
        nm = str(r.get('outname') or '').strip()
        if nm.lower().endswith('.mkv'):
            nm = nm[:-4]
        if not nm or '/' in nm or nm.startswith('.') or len(nm) > 200:
            raise ValueError('give the output a file name first')
        base = os.path.join(os.path.dirname(video.rstrip('/')), nm)
    dest = base + '.' + t['lang'] + ('.sdh' if t['hi'] else '') + ('.forced' if t['forced'] else '') + '.srt'
    if os.path.exists(dest):
        raise ValueError('%s already exists next to the film, nothing was changed' % os.path.basename(dest))
    src = subs_shifted(t['id'], src, r.get('which'), r.get('shift'), r.get('scale'))  # redline-fix29, fix30
    shutil.copyfile(src, dest + '.redline-tmp')
    os.replace(dest + '.redline-tmp', dest)
    return {'saved': dest}

def subs_for_job(lst):
    if not isinstance(lst, list) or len(lst) > 20:
        raise ValueError('bad subtitle list')
    out = []
    for x in lst:
        if not isinstance(x, dict):
            raise ValueError('bad subtitle')
        title = str(x.get('title') or '').strip()
        if len(title) > 200 or any(ord(c) < 32 for c in title):
            raise ValueError('subtitle names must be one line of 200 characters or less')
        which = x.get('which') if x.get('which') in ('synced', 'orig') else 'orig'
        if x.get('id'):
            t = subs_task(str(x['id']))
            if t.get('state') != 'done':
                raise ValueError('a subtitle is still being checked')
            src = subs_file(t['id'], which)
            shift = shift_val(x.get('shift'))  # redline-fix29
            scale = scale_val(x.get('scale'))  # redline-fix30
            src = subs_shifted(t['id'], src, which, shift, scale)
            lang, hi, forced, release = t['lang'], t['hi'], t['forced'], t.get('release', '')
            offset = t.get('offset') if which == 'synced' else 0
        else:
            src = os.path.realpath(str(x.get('file') or ''))
            if not src.startswith(os.path.realpath(SUBS_Q) + os.sep) or not os.path.isfile(src):
                raise ValueError('a subtitle file for this job is missing, remove it and add it again')
            lang = str(x.get('lang') or '').lower()
            if lang not in OS_LANGS:
                raise ValueError('unknown subtitle language')
            hi, forced, release = bool(x.get('hi')), bool(x.get('forced')), str(x.get('release') or '')[:300]
            offset = x.get('offset') if isinstance(x.get('offset'), (int, float)) else None
            shift = x.get('shift') if isinstance(x.get('shift'), (int, float)) and not isinstance(x.get('shift'), bool) else 0  # redline-fix29: already applied to this file, kept for display
            scale = x.get('scale') if isinstance(x.get('scale'), (int, float)) and not isinstance(x.get('scale'), bool) else 1  # redline-fix30
        out.append({'src': src, 'lang': lang, 'lang3': OS_LANGS[lang][0], 'lang_name': OS_LANGS[lang][1], 'hi': bool(hi),
                    'forced': bool(forced), 'title': title, 'which': which, 'release': release, 'offset': offset, 'shift': shift, 'scale': scale})
    return out


# redline-disc: DVD and Blu-ray sources (ISO images, VIDEO_TS and BDMV folders), copied to MKV
import struct

def disc_kind_of(path):
    # 'iso' for an .iso file, 'dvd' for a VIDEO_TS folder, 'bluray' for a BDMV folder, else None
    if path.lower().endswith('.iso'):
        return 'iso' if os.path.isfile(path) else None
    b = os.path.basename(path.rstrip('/')).upper()
    if b not in ('VIDEO_TS', 'BDMV') or not os.path.isdir(path):
        return None
    try:
        names = {n.upper() for n in os.listdir(path)}
    except OSError:
        return None
    if b == 'VIDEO_TS' and 'VIDEO_TS.IFO' in names:
        return 'dvd'
    if b == 'BDMV' and 'INDEX.BDMV' in names:
        return 'bluray'
    return None

def disc_name(path):
    # the film's name: the image name, or the folder that holds VIDEO_TS / BDMV
    if path.lower().endswith('.iso'):
        return os.path.splitext(os.path.basename(path))[0]
    return os.path.basename(os.path.dirname(path.rstrip('/'))) or 'disc'

def disc_size(path):
    if os.path.isfile(path):
        return os.path.getsize(path)
    t = 0
    for dp, dn, fn in os.walk(path):
        for f in fn:
            try:
                t += os.path.getsize(os.path.join(dp, f))
            except OSError:
                pass
    return t

def disc_input(path, kind, title):
    # ffmpeg options and input for one title
    if kind == 'bluray':
        root = path if path.lower().endswith('.iso') else os.path.dirname(path.rstrip('/'))
        return ['-playlist', str(int(title))], 'bluray:' + root
    return ['-f', 'dvdvideo', '-title', str(int(title))], path

class Iso9660:
    # just enough ISO 9660 to read small files from a DVD image (DVD images carry an ISO 9660 copy of the UDF tree)
    def __init__(self, path):
        self.f = open(path, 'rb')
        self.f.seek(16 * 2048)
        pvd = self.f.read(2048)
        if pvd[1:6] != b'CD001':
            self.f.close()
            raise ValueError('no ISO 9660 directory')
        self.root = self.rec(pvd[156:190])

    def close(self):
        self.f.close()

    @staticmethod
    def rec(b):
        n = b[32]
        name = b[33:33 + n].decode('latin-1').split(';')[0].rstrip('.').upper()
        return {'lba': struct.unpack('<I', b[2:6])[0], 'size': struct.unpack('<I', b[10:14])[0], 'name': name}

    def ls(self, d):
        self.f.seek(d['lba'] * 2048)
        data = self.f.read(min(d['size'], 1 << 20))
        out, i = {}, 0
        while i < len(data):
            n = data[i]
            if n == 0:
                i = (i // 2048 + 1) * 2048
                continue
            r = self.rec(data[i:i + n])
            if r['name'] not in ('', '\x00', '\x01'):
                out[r['name']] = r
            i += n
        return out

    def chunk(self, r, frac, n):
        # n bytes from a fraction of the way into a file, sector aligned
        self.f.seek(r['lba'] * 2048 + int(r['size'] * frac) // 2048 * 2048)
        return self.f.read(min(n, r['size']))

def bcd(x):
    return (x >> 4) * 10 + (x & 15)

def pgc_seconds(b):
    h, m, s, fr = b[4:8]
    rate = {1: 25.0, 3: 30000 / 1001.0}.get(fr >> 6, 30000 / 1001.0)
    return bcd(h) * 3600 + bcd(m) * 60 + bcd(s) + bcd(fr & 0x3f) / rate

def dvd_titles(read):
    # read(name) returns the bytes of VIDEO_TS/<name> or None; titles, lengths and chapters from the IFO files
    vmg = read('VIDEO_TS.IFO')
    if not vmg or vmg[:12] != b'DVDVIDEO-VMG':
        raise ValueError('VIDEO_TS.IFO is missing or damaged')
    u16 = lambda b, o: struct.unpack('>H', b[o:o + 2])[0]
    u32 = lambda b, o: struct.unpack('>I', b[o:o + 4])[0]
    tt = u32(vmg, 0xC4) * 2048
    titles, vtss = [], {}
    for i in range(min(u16(vmg, tt), 99)):
        e = vmg[tt + 8 + 12 * i: tt + 20 + 12 * i]
        if len(e) < 12:
            break
        vtsn, ttn, dur = e[6], e[7], 0.0
        try:
            if vtsn not in vtss:
                vtss[vtsn] = read('VTS_%02d_0.IFO' % vtsn)
            v = vtss[vtsn]
            ptt, pgcit = u32(v, 0xC8) * 2048, u32(v, 0xCC) * 2048
            offs = [u32(v, ptt + 8 + 4 * k) for k in range(u16(v, ptt))] + [u32(v, ptt + 4) + 1]
            pgcs = []
            for o in range(offs[ttn - 1], offs[ttn], 4):
                pn = u16(v, ptt + o)
                if pn not in pgcs:
                    pgcs.append(pn)
            for pn in pgcs:
                dur += pgc_seconds(v[pgcit + u32(v, pgcit + 8 * pn + 4):][:8])
        except (TypeError, struct.error, IndexError, ValueError):
            pass
        titles.append({'title': i + 1, 'duration': round(dur, 2), 'chapters': u16(e, 2), 'angles': e[1], 'vts': vtsn})
    return titles

def dvd_scrambled(chunks):
    # True when MPEG packets carry the CSS scrambling flag (a copy that still needs decrypting), None if nothing was readable
    seen = 0
    for c in chunks:
        for k in range(0, len(c) - 2047, 2048):
            s = c[k:k + 2048]
            if s[:4] != b'\x00\x00\x01\xba' or len(s) < 24:
                continue
            j = 14 + (s[13] & 7)
            if s[j:j + 3] == b'\x00\x00\x01' and s[j + 3] in (0xe0, 0xbd, 0xc0):
                seen += 1
                if (s[j + 6] >> 4) & 3:
                    return True
    return False if seen else None

def dvd_read(p, image):
    # (read file, read chunk, VOB sizes) for a VIDEO_TS folder or the VIDEO_TS of an image
    if image:
        vt = image.ls(image.ls(image.root)['VIDEO_TS'])
        read = lambda n: image.chunk(vt[n], 0, 1 << 22) if n in vt else None
        chunk = lambda n, fr, k: image.chunk(vt[n], fr, k)
        return read, chunk, {n: r['size'] for n, r in vt.items() if n.endswith('.VOB')}
    names = {n.upper(): n for n in os.listdir(p)}
    def read(n):
        if n not in names:
            return None
        with open(os.path.join(p, names[n]), 'rb') as f:
            return f.read(1 << 22)
    def chunk(n, fr, k):
        fp = os.path.join(p, names[n])
        with open(fp, 'rb') as f:
            f.seek(int(os.path.getsize(fp) * fr) // 2048 * 2048)
            return f.read(k)
    return read, chunk, {n: os.path.getsize(os.path.join(p, f)) for n, f in names.items() if n.endswith('.VOB')}

def disc_bd_titles(src):
    # Blu-ray playlists of 3 minutes or more, as ffmpeg (libbluray) lists them
    try:
        r = subprocess.run(['ffprobe', '-hide_banner', '-loglevel', 'info', '-i', 'bluray:' + src],
                           capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        raise ValueError('reading the Blu-ray took too long')
    out = []
    for m in re.finditer(r'playlist (\d+)\.mpls \((\d+):(\d\d):(\d\d)\)', r.stderr):
        out.append({'title': int(m.group(1)), 'duration': int(m.group(2)) * 3600 + int(m.group(3)) * 60 + int(m.group(4)),
                    'chapters': None, 'angles': None})
    if not out:
        err = [x for x in r.stderr.splitlines() if x.strip()]
        raise ValueError('ffmpeg could not read this Blu-ray%s' % (': ' + err[-1][-200:] if err else ''))
    # redline-fix6: size and track counts of each playlist (ffmpeg asks libbluray for the playlist size)
    def one(t):
        try:
            x = subprocess.run(['nice', '-n', '10', 'ffprobe', '-v', 'error', '-playlist', str(t['title']), '-show_entries', 'format=size:stream=codec_type',
                                '-of', 'json', '-i', 'bluray:' + src], capture_output=True, text=True, timeout=120)
            d = json.loads(x.stdout or '{}')
        except (subprocess.TimeoutExpired, ValueError, OSError):
            return
        try:
            sz = int(d.get('format', {}).get('size') or 0)
        except (TypeError, ValueError):
            sz = 0
        kinds = [s.get('codec_type') for s in d.get('streams', [])]
        t['size'] = sz if sz > 0 else None
        t['audio'] = kinds.count('audio')
        t['subs'] = kinds.count('subtitle')
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=3) as ex:
        list(ex.map(one, out))
    return out

def disc_dvd_probe_titles(p):
    # fallback for images without an ISO 9660 directory: ask ffmpeg title by title
    out = []
    for t in range(1, 100):
        try:
            d = ffprobe(p, pre=['-f', 'dvdvideo', '-title', str(t)], timeout=120)
        except (ValueError, subprocess.TimeoutExpired):
            break
        out.append({'title': t, 'duration': round(float(d.get('format', {}).get('duration') or 0), 2),
                    'chapters': len(d.get('chapters') or []) or None, 'angles': None, 'vts': None})
    if not out:
        raise ValueError('ffmpeg could not read this as a DVD')
    return out

def disc_open(path):
    s = load_settings()
    p = safe(path, s)
    k = disc_kind_of(p)
    if not k:
        raise ValueError('not a disc: pick an .iso file, a VIDEO_TS folder or a BDMV folder')
    if not reachable(p, s['drive_timeout']):
        raise ValueError('the disc is not reachable right now')
    info = {'path': p, 'name': disc_name(p), 'size': disc_size(p), 'image': k == 'iso', 'scrambled': None}
    image = None
    if k == 'iso':
        try:
            image = Iso9660(p)
            top = image.ls(image.root)
        except (ValueError, OSError):
            image, top = None, {}
        k = 'dvd' if 'VIDEO_TS' in top else 'bluray' if 'BDMV' in top else None
        if not k:
            if image:
                image.close()
                image = None
            try:
                info.update(kind='bluray', titles=disc_bd_titles(p))
            except ValueError:
                info.update(kind='dvd', titles=disc_dvd_probe_titles(p))
    info.setdefault('kind', k)
    try:
        if 'titles' not in info and k == 'dvd':
            read, chunk, vobs = dvd_read(p, image)
            info['titles'] = dvd_titles(read)
            for t in info['titles']:
                # titles that share a title set split its size by length
                vts = sum(v for n, v in vobs.items() if re.fullmatch(r'VTS_%02d_[1-9]\.VOB' % t['vts'], n))
                same = [x for x in info['titles'] if x['vts'] == t['vts']]
                tot = sum(x['duration'] for x in same)
                t['size'] = int(vts * t['duration'] / tot) if tot else int(vts / len(same))
            first = sorted(n for n in vobs if re.fullmatch(r'VTS_\d\d_1\.VOB', n))
            main = max(info['titles'], key=lambda t: t['duration'])
            pick = ['VTS_%02d_1.VOB' % main['vts']] if 'VTS_%02d_1.VOB' % main['vts'] in vobs else first[:1]
            info['scrambled'] = dvd_scrambled([chunk(n, fr, 262144) for n in pick for fr in (0.1, 0.5, 0.9)])
        elif 'titles' not in info:
            info['titles'] = disc_bd_titles(p if info['image'] else os.path.dirname(p.rstrip('/')))
    finally:
        if image:
            image.close()
    if not info['titles']:
        raise ValueError('no titles found on this disc')
    info['main'] = max(info['titles'], key=lambda t: t['duration'])['title']
    DISC_KIND[p] = info['kind']
    return info

DISC_KIND = {}
DISC_LABEL = {'dvd': 'DVD folder', 'bluray': 'Blu-ray folder', 'iso': 'disc image'}

def disc_entry(p, kind, rel=None):
    try:
        size = disc_size(p)
    except OSError:
        size = 0
    return {'name': os.path.relpath(p, rel) if rel else os.path.basename(p), 'path': p, 'size': size,
            'kind': kind, 'label': DISC_LABEL[kind]}

def disc_real_kind(p):
    # 'dvd' or 'bluray' for a disc path (an image is looked inside)
    k = disc_kind_of(p)
    if not k:
        raise ValueError('not a disc: pick an .iso file, a VIDEO_TS folder or a BDMV folder')
    if k != 'iso':
        return k
    if p in DISC_KIND:
        return DISC_KIND[p]
    try:
        im = Iso9660(p)
        try:
            top = im.ls(im.root)
        finally:
            im.close()
    except (ValueError, OSError, KeyError):
        top = {}
    # DVD images carry an ISO 9660 directory, Blu-ray images usually only UDF
    return 'dvd' if 'VIDEO_TS' in top else 'bluray'

def disc_title(path, title):
    s = load_settings()
    p = safe(path, s)
    k = disc_real_kind(p)
    try:
        t = int(title)
    except (TypeError, ValueError):
        raise ValueError('bad title number')
    if not reachable(p, s['drive_timeout']):
        raise ValueError('the disc is not reachable right now')
    pre, src = disc_input(p, k, t)
    info = probe(p, pre=pre, ffin=src)
    info.update(disc_title=t, kind=k)
    return info

SET_WORDS = ('cd', 'disc', 'disk', 'dvd', 'part', 'pt')  # redline-fix59: the words Plex accepts before a part number

def disc_set_num(name):
    ms = re.findall(r'(?<![a-z])(?:cd|disc|disk|dvd|part|pt)[\s._-]*0*(\d{1,2})(?!\d)', name or '', re.I)
    return int(ms[-1]) if ms else None

def disc_siblings(path):  # redline-fix59: the other discs next to this one, and whether they look like a numbered set
    s = load_settings()
    root = os.path.realpath(s['media_root'])
    p = safe(path, s)
    k = disc_kind_of(p)
    if not k:
        raise ValueError('not a disc: pick an .iso file, a VIDEO_TS folder or a BDMV folder')
    items = []
    try:
        if k == 'iso':
            cont = os.path.dirname(p)
            for f in sorted(os.listdir(cont), key=str.lower)[:200]:
                fp = os.path.join(cont, f)
                if f.lower().endswith('.iso') and not f.startswith('.') and os.path.isfile(fp) and disc_kind_of(fp):
                    items.append((fp, f[:-4]))
        else:
            cont = os.path.dirname(os.path.dirname(p.rstrip('/')))
            for f in sorted(os.listdir(cont), key=str.lower)[:200]:
                dp = os.path.join(cont, f)
                if f.startswith('.') or not os.path.isdir(dp):
                    continue
                for sub in ('VIDEO_TS', 'BDMV'):
                    c = os.path.join(dp, sub)
                    if os.path.isdir(c) and disc_kind_of(c):
                        items.append((c, f))
                        break
    except OSError:
        items = []
    if k == 'iso':
        cont = os.path.dirname(p)
    else:
        cont = os.path.dirname(os.path.dirname(p.rstrip('/')))
    if not any(x[0] == p for x in items):
        items.append((p, os.path.basename(p)[:-4] if k == 'iso' else os.path.basename(os.path.dirname(p.rstrip('/')))))
    nums = [disc_set_num(n) for fp, n in items]
    auto = len(items) >= 2 and None not in nums and len(set(nums)) == len(nums)
    out = [{'path': fp, 'name': os.path.relpath(fp, root), 'num': nums[i] if auto else i + 1} for i, (fp, n) in enumerate(items)]
    if k == 'iso':
        base = os.path.basename(p)[:-4]
        movie = re.sub(r'[\s._-]*(?:cd|disc|disk|dvd|part|pt)[\s._-]*\d{1,2}\s*$', '', base, flags=re.I).strip(' ._-') or base
        return {'discs': out, 'auto': auto, 'movie': movie, 'dir': cont, 'dirbase': None}
    if not auto:
        dd = os.path.dirname(p.rstrip('/'))
        return {'discs': out, 'auto': False, 'movie': os.path.basename(dd), 'dir': dd, 'dirbase': os.path.dirname(dd)}
    movie = os.path.basename(cont)
    return {'discs': out, 'auto': True, 'movie': movie, 'dir': os.path.join(os.path.dirname(cont), movie), 'dirbase': os.path.dirname(cont)}

def disc_set_map(by0, idx, by2):  # redline-fix59: for each chosen track of the first disc, the matching track of another disc (same kind, language and format, and channels for audio)
    used, out = set(), []
    for i in idx:
        a = by0[i]
        j = None
        for x in sorted(by2.values(), key=lambda v: v['index']):
            if x['index'] in used or x['type'] != a['type'] or (x.get('lang') or 'und') != (a.get('lang') or 'und') or x.get('codec') != a.get('codec'):
                continue
            if a['type'] == 'audio' and x.get('channels') != a.get('channels'):
                continue
            j = x['index']
            break
        if j is None:
            return None, a
        used.add(j)
        out.append(j)
    return out, None

def disc_add_set(r):  # redline-fix59: add every disc of a set with the same settings, named Movie - disk1.mkv and so on, in one folder
    s = load_settings()
    st = r.get('set')
    if not isinstance(st, dict):
        raise ValueError('no set given')
    name = str(st.get('name', '')).strip()
    word = str(st.get('word', 'disk')).strip().lower()
    if word not in SET_WORDS:
        raise ValueError('the word must be one of: ' + ', '.join(SET_WORDS))
    if not name or '/' in name or name.startswith('.') or len(name) > 150 or any(ord(c) < 32 for c in name):
        raise ValueError('bad movie name')
    raw = st.get('parts')
    if not isinstance(raw, list) or not 2 <= len(raw) <= 8:
        raise ValueError('pick 2 to 8 discs for a set')  # redline-fix99
    items = []
    for x in raw:
        try:
            n = int(x.get('num'))
            pr = str(x.get('path', ''))
        except (TypeError, ValueError, AttributeError):
            raise ValueError('bad disc in the set')
        if not 1 <= n <= 99:
            raise ValueError('part numbers go from 1 to 99')
        items.append((n, safe(pr, s)))
    if len({n for n, p in items}) != len(items) or len({p for n, p in items}) != len(items):
        raise ValueError('every disc needs its own part number')
    mine = safe(str(r.get('path', '')), s)
    if mine not in [p for n, p in items]:
        raise ValueError('the disc you are on must be one of the parts')
    dirp = str(st.get('dir', '')).strip()
    if not dirp:
        raise ValueError('pick the folder for the set')
    odir = safe(dirp, s)
    if os.path.exists(odir) and not os.path.isdir(odir):
        raise ValueError('that folder name is already a file')
    items.sort()
    try:
        title = int(r.get('title'))
    except (TypeError, ValueError):
        raise ValueError('pick a title')
    audio = [int(i) for i in r.get('audio', [])]
    subs = [int(i) for i in r.get('subs', [])]
    d0 = disc_open(mine)
    pre0, src0 = disc_input(d0['path'], d0['kind'], title)
    info0 = probe(d0['path'], pre=pre0, ffin=src0)
    by0 = {x['index']: x for x in info0['streams']}
    if any(i not in by0 for i in audio + subs):
        raise ValueError('bad track')
    t0 = next((x for x in d0['titles'] if x['title'] == title), None)
    dur0 = info0['duration'] or (t0 or {}).get('duration') or 0
    level = r.get('level') if isinstance(r.get('level'), dict) else None
    try:
        hint = float(r.get('projected'))
    except (TypeError, ValueError):
        hint = 0
    taken = {(read_json(job_path(j), {}) or {}).get('output') for j in list_jobs()}
    plans, exist = [], []
    for n, pth in items:
        fn = '%s - %s%d.mkv' % (name, word, n)
        final = os.path.join(odir, fn)
        if os.path.exists(final) and not r.get('overwrite'):
            exist.append(fn)
        if final in taken:
            raise ValueError('another queued job already writes %s' % fn)
        r2 = {k: v for k, v in r.items() if k != 'set'}
        r2.update(outdir=odir, outname=fn, replace='', newfolder='')  # redline-fix63
        if pth != mine:
            d2 = disc_open(pth)
            if d2['scrambled']:
                raise ValueError('%s is still encrypted (CSS), make a decrypted copy first' % d2['name'])
            t2 = d2['main']
            pre2, src2 = disc_input(d2['path'], d2['kind'], t2)
            info2 = probe(d2['path'], pre=pre2, ffin=src2)
            by2 = {x['index']: x for x in info2['streams']}
            a2, bad = disc_set_map(by0, audio, by2)
            if bad is None:
                s2, bad = disc_set_map(by0, subs, by2)
            if bad is not None:
                raise ValueError('%s has no %s track like the one you picked (%s)' % (d2['name'], 'audio' if bad['type'] == 'audio' else 'subtitle', ' '.join(str(v) for v in (bad.get('lang'), bad.get('codec')) if v)))
            tmap = dict(zip(audio + subs, a2 + s2))
            titles2 = {}
            for k, v in (r.get('titles') or {}).items():
                try:
                    k = int(k)
                except (TypeError, ValueError):
                    continue
                if k in tmap:
                    titles2[str(tmap[k])] = v
            lv2 = level
            if level:
                try:
                    ls = int(level.get('src'))
                except (TypeError, ValueError):
                    ls = -1
                if ls in by0:
                    m, bad = disc_set_map(by0, [ls], by2)
                    if bad is not None:
                        raise ValueError('%s has no audio track like the Dialogue Leveler source you picked' % d2['name'])
                    lv2 = dict(level, src=m[0])
            dur2 = info2['duration'] or 0
            r2.update(path=d2['path'], title=t2, audio=a2, subs=s2, titles=titles2, level=lv2, ext_subs=[],
                      projected=(hint * dur2 / dur0) if hint and dur0 and dur2 else 0)
        plans.append(r2)
    if exist:
        raise ValueError('these files already exist: %s. Tick "Replace an existing file with this name" to overwrite them' % ', '.join(exist))
    jobs = []
    for r2 in plans:
        try:
            jobs.append(disc_add(r2)['job'])
        except ValueError as e:
            raise ValueError('%s%s' % (e, (' (these were already added: %d)' % len(jobs)) if jobs else ''))
    return {'jobs': jobs}

def disc_add(r):
    # copy one title to MKV, all chosen tracks as they are (LPCM as FLAC, Matroska has no DVD or Blu-ray LPCM)
    s = load_settings()
    d = disc_open(r.get('path', ''))
    if d['scrambled']:
        raise ValueError('this DVD is still encrypted (CSS), make a decrypted copy first')
    try:
        title = int(r.get('title'))
    except (TypeError, ValueError):
        raise ValueError('pick a title')
    t = next((x for x in d['titles'] if x['title'] == title), None)
    if not t:
        raise ValueError('that title is not on this disc')
    pre, src = disc_input(d['path'], d['kind'], title)
    dpre = list(pre)  # redline-fix20: the input options as they are, for measuring the loudness (pre may gain the GPU device below)
    info = probe(d['path'], pre=pre, ffin=src)
    by = {x['index']: x for x in info['streams']}
    vids = [x for x in info['streams'] if x['type'] == 'video']
    if not vids:
        raise ValueError('no video stream found in this title')
    audio = [int(i) for i in r.get('audio', [])]
    subs = [int(i) for i in r.get('subs', [])]
    if any(by.get(i, {}).get('type') != 'audio' for i in audio):
        raise ValueError('bad audio track')
    if any(by.get(i, {}).get('type') != 'subtitle' for i in subs):
        raise ValueError('bad subtitle track')
    name = str(r.get('outname', '')).strip()
    if not name.lower().endswith('.mkv'):
        name += '.mkv'
    if '/' in name or name.startswith('.') or len(name) > 200:
        raise ValueError('bad output name')
    odir = os.path.dirname(d['path'])  # redline-fix59: the output goes next to the disc, in the set folder, or where the edited job already writes
    if not r.get('outdir') and r.get('replace') and valid_id(r.get('replace')):
        oj = read_json(job_path(r['replace']), {}) or {}
        if oj.get('output'):
            odir = os.path.dirname(oj['output'])
    odir = out_folder(r, s, odir)  # redline-fix63: the folder chosen on the page, and an optional new folder inside it
    final = os.path.join(odir, name)
    ow = bool(r.get('overwrite')) and os.path.isfile(final)  # redline-fix56
    if (os.path.exists(final) and not ow) or os.path.exists(final + PARTIAL):
        raise ValueError('a file with that output name already exists in the folder. Tick "Replace an existing file with this name" to overwrite it')
    replace = r.get('replace') or ''
    if replace:
        if not valid_id(replace) or not os.path.exists(job_path(replace)):
            raise ValueError('the job being edited is no longer in the queue')
        if (read_json(CURRENT, {}) or {}).get('job') == replace:
            raise ValueError('that job is already running')
    for jid in list_jobs():
        if jid != replace and (read_json(job_path(jid), {}) or {}).get('output') == final:
            raise ValueError('another queued job already writes that file')
    mode = 'encode' if r.get('video') == 'encode' else 'copy'
    mb = 0
    level = level_job(r['level'], by, s) if r.get('level') else None
    args = ['-map', '0:%d' % vids[0]['index']]
    for i in audio + ([level['src']] if level else []) + subs:
        args += ['-map', '0:%d' % i]
    # redline-fix17: subtitle files from OpenSubtitles come in as extra inputs, after the kept subtitle tracks
    xsubs = subs_for_job(r.get('ext_subs') or [])
    for k in range(len(xsubs)):
        args += ['-map', '%d:0' % (k + 1)]
    if mode == 'encode':
        # redline-fix7: straight from the disc to HEVC, decoded in software and encoded on the GPU, audio and subtitles copied
        try:
            mb = int(r.get('bitrate'))
        except (TypeError, ValueError):
            raise ValueError('pick a bitrate')
        if not 1 <= mb <= 80:
            raise ValueError('bitrate out of range')
        pre = pre + ['-reinit_filter', '0', '-vaapi_device', '@VAAPI@']  # redline-fix69: keep the filter graph when the DVD changes its color tags after the first frames
        args += ['-vf', 'yadif=deint=interlaced,format=nv12,hwupload', '-c:v', 'hevc_vaapi', '-profile:v', 'main', '-rc_mode', 'VBR',
                 '-b:v', '%dM' % mb, '-maxrate', '%dM' % int(mb * 1.6), '-bufsize', '%dM' % (mb * 2), '-c:a', 'copy', '-c:s', 'copy']
    else:
        args += ['-c', 'copy']
    for k, i in enumerate(audio):
        if (by[i]['codec'] or '').startswith('pcm_'):
            args += ['-c:a:%d' % k, 'flac']
    # redline-fix5: names for kept audio and subtitle tracks, keyed by source track number
    titles = {}
    raw = r.get('titles') or {}
    if not isinstance(raw, dict):
        raise ValueError('bad track titles')
    for k, t_ in raw.items():
        try:
            k = int(k)
        except (TypeError, ValueError):
            raise ValueError('bad track title')
        t_ = str(t_ if t_ is not None else '').strip()
        if len(t_) > 200 or any(ord(c) < 32 for c in t_):
            raise ValueError('track names must be one line of 200 characters or less')
        if k in audio or k in subs:
            titles[k] = t_
    for k, i in enumerate(audio):
        if i in titles:
            args += ['-metadata:s:a:%d' % k, 'title=' + titles[i]]
    for k, i in enumerate(subs):
        if i in titles:
            args += ['-metadata:s:s:%d' % k, 'title=' + titles[i]]
    if level:  # the leveled track follows the kept audio tracks and is not the default one
        n = len(audio)
        args += ['-filter:a:%d' % n, '@LEVEL@', '-c:a:%d' % n, level['codec'], '-b:a:%d' % n, '%dk' % level['bitrate'],
                 '-metadata:s:a:%d' % n, 'title=' + level['title'], '-disposition:a:%d' % n, '0']
    for k, x in enumerate(xsubs):
        n = len(subs) + k
        args += ['-metadata:s:s:%d' % n, 'language=' + x['lang3'], '-metadata:s:s:%d' % n, 'title=' + x['title'],
                 '-disposition:s:%d' % n, 'forced' if x['forced'] else '0']
    args += ['-max_muxing_queue_size', '4096']
    jid = replace
    if not jid:
        base = '%s-%s' % (time.strftime('%Y%m%d%H%M%S'), re.sub(r'[^a-z0-9]+', '-', name.lower()[:-4]).strip('-')[:40] or 'job')
        jid, n = base, 1
        while os.path.exists(job_path(jid)):
            n += 1
            jid = '%s-%d' % (base, n)
    size = t.get('size') or 0
    # redline-fix7: the size the output should come to; the page measures the tracks, so its figure is used when it is sane
    dur = info['duration'] or t['duration']
    kept = sum(by[i].get('size') or 0 for i in audio + subs)
    if mode == 'encode':
        projected = mb * 1e6 * dur / 8 + kept
    else:
        projected = size - sum(x.get('size') or 0 for x in info['streams'] if x['type'] != 'video' and x['index'] not in audio + subs) if size else 0
    if level and projected:
        projected += level['bitrate'] * 1000 * dur / 8
    try:
        hint = float(r.get('projected'))
        if 0 < hint < 1e13:
            projected = hint
    except (TypeError, ValueError):
        pass
    files = []
    for k, x in enumerate(xsubs):
        if x['src'].startswith(os.path.realpath(SUBS_Q) + os.sep):
            files.append(x['src'])
        else:
            dst = os.path.join(SUBS_Q, '%s-%d-%s.srt' % (jid, k + 1, os.urandom(3).hex()))
            shutil.copyfile(x['src'], dst)
            files.append(dst)
    job = {'id': jid, 'created': time.time(), 'by': r.get('_by'), 'input': d['path'], 'ffinput': src, 'output': final, 'mode': mode, 'bitrate': mb,
           'audio': audio, 'subs': subs, 'pre': pre, 'args': args, 'src_duration': info['duration'] or t['duration'],
           'src_size': int(size), 'src_hdr': False, 'projected': int(projected), 'outname': name, 'titles': {str(k): v for k, v in titles.items()},
           'level': level, 'dpre': dpre, 'inputs': files,
           'ext_subs': [dict({k: v for k, v in x.items() if k != 'src'}, file=f) for x, f in zip(xsubs, files)],
           'disc': {'kind': d['kind'], 'title': title, 'image': d['image'], 'name': d['name']}}
    if ow:  # redline-fix56
        job['overwrite'] = True
    if not os.path.isdir(odir):  # redline-fix59: a set gets its own folder, made like the folder around it
        try:
            os.makedirs(odir, exist_ok=True)
            os.chmod(odir, os.stat(os.path.dirname(odir)).st_mode & 0o777)
        except OSError as e:
            if not os.path.isdir(odir):
                raise ValueError('cannot make the output folder: %s' % e)
    write_json(job_path(jid), job)
    return {'job': jid}

# redline-fix6: pictures, short clips and subtitle samples from a disc title
DISC_FR = {}
DISC_CL = {}
DISC_FR_SEM = threading.Semaphore(2)
DISC_SCALE = "yadif=deint=interlaced,scale='trunc(iw*sar/2)*2':ih,setsar=1,scale=480:-2"
CLIP_ENC = {}

def disc_args(path, title):
    s = load_settings()
    p = safe(path, s)
    if not reachable(p, s['drive_timeout']):
        raise ValueError('the disc is not reachable right now')
    try:
        n = int(title)
    except (TypeError, ValueError):
        raise ValueError('bad title number')
    pre, src = disc_input(p, disc_real_kind(p), n)
    return pre, src, p, n

def ffmpeg_err(r):
    return (r.stderr.decode('utf-8', 'replace').strip().splitlines() or ['ffmpeg failed'])[-1][:200]

def disc_frame(path, title, t):
    pre, src, p, n = disc_args(path, title)
    try:
        t = max(0.0, float(t or 0))
    except ValueError:
        raise ValueError('bad time')
    key = (p, n, int(t))
    if key in DISC_FR:
        return DISC_FR[key]
    with DISC_FR_SEM:
        try:
            r = subprocess.run(['nice', '-n', '10', 'ffmpeg', '-hide_banner', '-loglevel', 'error', '-ss', '%.1f' % t] + pre + ['-i', src, '-map', '0:v:0',
                               '-frames:v', '1', '-vf', DISC_SCALE, '-f', 'image2pipe', '-c:v', 'mjpeg', '-q:v', '4', 'pipe:1'], capture_output=True, timeout=120)
        except subprocess.TimeoutExpired:
            raise ValueError('reading the picture took too long')
    if r.returncode or not r.stdout:
        raise ValueError('could not make a picture here: ' + ffmpeg_err(r))
    if len(DISC_FR) > 80:
        DISC_FR.pop(next(iter(DISC_FR)))
    DISC_FR[key] = r.stdout
    return r.stdout

def clip_encoder():
    # a short clip has to play in a browser, so it is H.264 in MP4 and needs libx264
    if 'ok' not in CLIP_ENC:
        r = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'], capture_output=True, text=True, timeout=30)
        CLIP_ENC['ok'] = bool(re.search(r'\blibx264\b', r.stdout))
    return CLIP_ENC['ok']

def disc_clip(path, title, t, audio=''):
    pre, src, p, n = disc_args(path, title)
    try:
        t = max(0.0, float(t or 0))
        a = int(audio) if str(audio or '') != '' else None
    except ValueError:
        raise ValueError('bad time or track')
    if not clip_encoder():
        raise ValueError('this ffmpeg has no H.264 encoder (libx264), so clips cannot be made')
    key = (p, n, int(t), a)
    if key in DISC_CL:
        return DISC_CL[key]
    cmd = ['nice', '-n', '10', 'ffmpeg', '-hide_banner', '-loglevel', 'error', '-ss', '%.1f' % t] + pre + ['-i', src, '-t', '12', '-map', '0:v:0']
    cmd += ['-map', '0:%d' % a] if a is not None else []
    cmd += ['-vf', DISC_SCALE, '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '27', '-pix_fmt', 'yuv420p']
    cmd += ['-c:a', 'aac', '-b:a', '96k', '-ac', '2'] if a is not None else ['-an']
    cmd += ['-movflags', 'frag_keyframe+empty_moov+default_base_moof', '-f', 'mp4', 'pipe:1']
    with DISC_FR_SEM:
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=180)
        except subprocess.TimeoutExpired:
            raise ValueError('making the clip took too long')
    if r.returncode or not r.stdout:
        raise ValueError('could not make a clip here: ' + ffmpeg_err(r))
    if len(DISC_CL) > 6:
        DISC_CL.pop(next(iter(DISC_CL)))
    DISC_CL[key] = r.stdout
    return r.stdout

def disc_subs(path, title, sub, w='', h='', dur=''):
    pre, src, p, n = disc_args(path, title)
    return sub_samples(pre, src, sub, w, h, dur)

def sub_samples(pre, src, sub, w='', h='', dur=''):
    # a few lines of one bitmap subtitle track, each cropped to the subtitle itself, from three spots in the title
    import base64, tempfile
    try:
        sub = int(sub)
        w = min(4096, max(160, int(float(w or 1920))))
        h = min(4096, max(120, int(float(h or 1080))))
        dur = min(86400.0, max(120.0, float(dur or 3600)))
    except ValueError:
        raise ValueError('bad track, size or length')
    out = []
    for frac in (0.2, 0.45, 0.7):
        at = dur * frac
        tmp = tempfile.mkdtemp(prefix='redline-subs-')
        try:
            with DISC_FR_SEM:
                try:
                    subprocess.run(['nice', '-n', '10', 'ffmpeg', '-hide_banner', '-loglevel', 'error', '-ss', '%.0f' % at] + pre + ['-t', '60', '-i', src,
                                    '-filter_complex', 'color=c=black:s=%dx%d:r=2,format=rgb24[bg];[bg][0:%d]overlay=format=rgb,scale=960:-2,format=rgb24[o]' % (w, h, sub),
                                    '-map', '[o]', '-t', '60', os.path.join(tmp, '%03d.png')], capture_output=True, timeout=180)
                except subprocess.TimeoutExpired:
                    continue
            files = sorted(os.listdir(tmp))
            if not files:
                continue
            best = max(files, key=lambda f: os.path.getsize(os.path.join(tmp, f)))
            bp = os.path.join(tmp, best)
            # find where the subtitle is: the box around every bright pixel of the picture, read as gray
            g = subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', bp, '-vf', 'format=gray', '-frames:v', '1', '-f', 'rawvideo', 'pipe:1'],
                               capture_output=True, timeout=60).stdout
            W = 960
            if len(g) < W * 8:
                continue
            rows = [y for y in range(len(g) // W) if max(g[y * W:(y + 1) * W]) > 60]
            if not rows:
                continue
            xs = [x for y in rows for x in range(W) if g[y * W + x] > 60]
            pad = 14
            x0, y0 = max(0, min(xs) - pad), max(0, rows[0] - pad)
            x1, y1 = min(W, max(xs) + pad), min(len(g) // W, rows[-1] + pad)
            r = subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', bp, '-vf', 'crop=%d:%d:%d:%d' % (x1 - x0, y1 - y0, x0, y0),
                                '-frames:v', '1', '-f', 'image2pipe', '-c:v', 'png', 'pipe:1'], capture_output=True, timeout=60)
            if r.returncode or not r.stdout:
                continue
            out.append({'t': round(at + (int(best.split('.')[0]) - 1) / 2.0), 'img': 'data:image/png;base64,' + base64.b64encode(r.stdout).decode()})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if not out:
        raise ValueError('no subtitles showed at the spots checked (it may be a forced-only track)')
    return {'samples': out}

# redline-fix12: a few subtitle lines from a track of a normal file (bitmap tracks as cropped pictures, text tracks as text)
TEXT_SUBS = ('subrip', 'srt', 'ass', 'ssa', 'mov_text', 'webvtt', 'text', 'subviewer', 'subviewer1', 'microdvd', 'sami', 'realtext',
             'jacosub', 'mpl2', 'pjs', 'stl', 'vplayer')

def sub_text(src, sub, dur):
    import re
    out = []
    for frac in (0.2, 0.45, 0.7):
        at = dur * frac
        with DISC_FR_SEM:
            try:
                r = subprocess.run(['nice', '-n', '10', 'ffmpeg', '-hide_banner', '-loglevel', 'error', '-ss', '%.0f' % at, '-t', '120', '-copyts', '-i', src,
                                    '-map', '0:%d' % sub, '-f', 'srt', 'pipe:1'], capture_output=True, timeout=180)
            except subprocess.TimeoutExpired:
                continue
        first, texts = None, []
        for blk in re.split(r'\n\s*\n', r.stdout.decode('utf-8', 'replace').replace('\r', '')):
            ln = blk.strip().split('\n')
            if len(ln) < 3 or '-->' not in ln[1]:
                continue
            m = re.match(r'(\d+):(\d+):(\d+)[,.](\d+)', ln[1].strip())
            txt = re.sub(r'<[^>]*>|\{[^}]*\}', '', '\n'.join(ln[2:])).strip()
            if not m or not txt:
                continue
            if first is None:
                first = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
            texts.append(txt[:300])
            if len(texts) >= 3:
                break
        if texts and not any(o['t'] == first for o in out):
            out.append({'t': first, 'text': '\n\n'.join(texts)})
    return out

def file_subs(path, sub):
    s = load_settings()
    p = safe(path, s)
    if not reachable(p, s['drive_timeout']):
        raise ValueError('the file is not reachable right now')
    try:
        idx = int(sub)
    except (TypeError, ValueError):
        raise ValueError('bad track')
    info = probe(p)
    st = next((x for x in info['streams'] if x['index'] == idx and x['type'] == 'subtitle'), None)
    if not st:
        raise ValueError('that is not a subtitle track of this file')
    v = next((x for x in info['streams'] if x['type'] == 'video'), {})
    dur = info['duration'] or 3600.0
    if st['codec'] in TEXT_SUBS:
        res = sub_text(p, idx, dur)
        if not res:
            raise ValueError('no subtitles showed at the spots checked (it may be a forced-only track)')
        return {'samples': res}
    return sub_samples([], p, idx, v.get('width') or 1920, v.get('height') or 1080, dur)

# redline-fix7: how many bytes per second each track of a disc title takes, measured over 30 seconds from the middle without copying anything
DISC_RT = {}

def disc_rates(path, title, dur=''):
    pre, src, p, n = disc_args(path, title)
    try:
        dur = max(0.0, float(dur or 0))
    except ValueError:
        raise ValueError('bad length')
    key = (p, n)
    if key in DISC_RT:
        return DISC_RT[key]
    at = int(dur * 0.35) if dur > 120 else 0
    with DISC_FR_SEM:
        try:
            r = subprocess.run(['nice', '-n', '10', 'ffprobe', '-v', 'error'] + pre + ['-show_entries', 'packet=stream_index,pts_time,size', '-of', 'compact=p=0',
                                '-read_intervals', '%d%%+30' % at, '-i', src], capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            raise ValueError('measuring the bitrate took too long')
    sizes, times = {}, []
    for ln in r.stdout.splitlines():
        kv = dict(x.split('=', 1) for x in ln.strip().split('|') if '=' in x)
        try:
            i, z = int(kv['stream_index']), int(kv['size'])
        except (KeyError, ValueError):
            continue
        sizes[i] = sizes.get(i, 0) + z
        try:
            times.append(float(kv['pts_time']))
        except (KeyError, ValueError):
            pass
    if not sizes:
        raise ValueError('could not measure the bitrate here')
    span = (max(times) - min(times)) if len(times) > 10 else 0
    span = span if span >= 5 else 30.0
    out = {'rates': {str(i): z / span for i, z in sizes.items()}, 'at': at, 'seconds': round(span)}
    DISC_RT[key] = out
    return out

def disc_delete(src):
    # the whole disc goes: the image, or VIDEO_TS (with an empty AUDIO_TS) / BDMV (with CERTIFICATE)
    busy = [read_json(job_path(j), {}) or {} for j in list_jobs()]
    if any(x.get('input') == src for x in busy) or (read_json(CURRENT, {}) or {}).get('in') == src:
        raise ValueError('another job still copies a title from this disc, not deleting it')
    if os.path.isfile(src):
        os.remove(src)
        return
    shutil.rmtree(src)
    up = os.path.dirname(src)
    if os.path.basename(src).upper() == 'VIDEO_TS':
        for n in os.listdir(up):
            if n.upper() == 'AUDIO_TS' and os.path.isdir(os.path.join(up, n)) and not os.listdir(os.path.join(up, n)):
                os.rmdir(os.path.join(up, n))
    else:
        for n in os.listdir(up):
            if n.upper() == 'CERTIFICATE' and os.path.isdir(os.path.join(up, n)):
                shutil.rmtree(os.path.join(up, n))

class H(BaseHTTPRequestHandler):
    def send(self, code, body, ctype='application/json'):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        zipped = ctype == 'application/json' and len(body) > 4096 and 'gzip' in (self.headers.get('Accept-Encoding') or '')
        if zipped:
            body = gzip.compress(body, 5)
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        if zipped:
            self.send_header('Content-Encoding', 'gzip')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_ranged(self, p, ctype):  # redline-fix68: a file with Range support, so a browser can seek in a clip
        size = os.path.getsize(p)
        m = re.match(r'bytes=(\d*)-(\d*)$', (self.headers.get('Range') or '').strip())
        a, b, code = 0, size - 1, 200
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                a = int(m.group(1))
                b = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                a, b = max(0, size - int(m.group(2))), size - 1
            if a > b or a >= size:
                self.send_response(416)
                self.send_header('Content-Range', 'bytes */%d' % size)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Cache-Control', 'private, max-age=600')
        self.send_header('Content-Length', str(b - a + 1))
        if code == 206:
            self.send_header('Content-Range', 'bytes %d-%d/%d' % (a, b, size))
        self.end_headers()
        try:
            with open(p, 'rb') as fh:
                fh.seek(a)
                left = b - a + 1
                while left > 0:
                    chunk = fh.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def blocked(self):
        try:
            ok = client_ok(self.client_address[0])
        except Exception:
            ok = False
        if not ok:
            self.send(403, {'error': 'this device is not in Redline\'s allowed clients'})
        return not ok

    def do_GET(self):
        if self.blocked():
            return
        u = urlparse(self.path)
        q = lambda k: parse_qs(u.query).get(k, [''])[0]
        try:
            if u.path == '/status':
                st = status()
                st['user'] = who(self.headers)
                self.send(200, st)
            elif u.path == '/hist_cmp':
                self.send(200, hist_cmp(q('id')))
            elif u.path == '/hist_info':
                self.send(200, hist_info())
            elif u.path == '/disc_list':
                self.send(200, disc_list(bool(q('plain'))))
            elif u.path == '/disc_match':  # redline-fix54
                self.send(200, disc_match(q('path')))
            elif u.path == '/disc_scores':  # redline-fix58
                self.send(200, disc_scores(q('since')))
            elif u.path == '/disc_set':  # redline-fix59
                self.send(200, disc_siblings(q('path')))
            elif u.path == '/hist_view':
                self.send(200, hist_view(q('what')))
            elif u.path in ('/rest', '/ha'):  # redline-fix39: /rest is the name to use, /ha keeps working for anything already pointed at it
                self.send(200, ha_status())
            elif u.path == '/browse':
                self.send(200, browse(q('path')))
            elif u.path == '/search':
                self.send(200, search(q('root'), q('q')))
            elif u.path == '/sample':
                self.send(200, sample(q('path'), q('index'), q('start'), q('level'), q('title')), 'audio/mpeg')
            elif u.path == '/probe':
                self.send(200, probe_safe(q('path')))
            elif u.path == '/disc':
                self.send(200, disc_open(q('path')))
            elif u.path == '/disc_frame':
                self.send(200, disc_frame(q('path'), q('title'), q('t')), 'image/jpeg')
            elif u.path == '/disc_rates':
                self.send(200, disc_rates(q('path'), q('title'), q('d')))
            elif u.path == '/disc_clip':
                self.send(200, disc_clip(q('path'), q('title'), q('t'), q('a')), 'video/mp4')
            elif u.path == '/disc_subs':
                self.send(200, disc_subs(q('path'), q('title'), q('sub'), q('w'), q('h'), q('d')))
            elif u.path == '/file_subs':
                self.send(200, file_subs(q('path'), q('sub')))
            elif u.path == '/disc_title':
                self.send(200, disc_title(q('path'), q('title')))
            elif u.path == '/joblog':
                self.send(200, joblog())
            elif u.path == '/job':
                self.send(200, get_job(q('id')))
            elif u.path == '/settings':
                self.send(200, settings_info())
            elif u.path == '/compare':
                self.send(200, cmp_info(q('id')))
            elif u.path == '/compare_frame':
                self.send(200, cmp_frame(q('id'), q('w'), q('t')), 'image/jpeg')
            elif u.path == '/compare_ssim':
                self.send(200, cmp_ssim(q('id'), q('t')))
            elif u.path == '/compare_clip':  # redline-fix68
                self.send(200, cmp_clip(q('id'), q('w'), q('t'), q('len')))
            elif u.path == '/compare_clip_file':
                self.send_ranged(clip_path(q('id'), q('f')), 'audio/mp4' if (q('f') or '').endswith('.m4a') else 'video/mp4')
            elif u.path == '/bulk_originals':
                self.send(200, bulk_list())
            elif u.path == '/subs_search':
                self.send(200, subs_search(q('path'), q('q'), q('year'), q('langs')))
            elif u.path == '/subs_task':
                self.send(200, subs_task(q('id')))
            elif u.path == '/subs_cues':
                self.send(200, subs_cues(q('id'), q('which')))
            elif u.path == '/library':
                self.send(200, library())
            elif u.path == '/':
                with open(os.path.join(HOME, 'index.html'), 'rb') as f:
                    self.send(200, f.read(), 'text/html; charset=utf-8')
            else:
                self.send(404, {'error': 'not found'})
        except Exception as e:
            self.send(400, {'error': str(e)})

    def do_POST(self):
        if self.blocked():
            return
        u = urlparse(self.path)
        n = int(self.headers.get('Content-Length') or 0)
        try:
            r = json.loads(self.rfile.read(n) or b'{}')
            routes = {
                '/start': lambda: set_run(True),
                '/stop': lambda: set_run(False),
                '/pause': lambda: signal_current(signal.SIGSTOP, True),
                '/resume': lambda: signal_current(signal.SIGCONT, False),
                '/cancel': cancel_current,
                '/cancel_requeue': cancel_requeue,
                '/remove': lambda: remove_job(r.get('id', '')),
                '/queue_clear': queue_clear,
                '/order': lambda: set_order(r.get('ids', [])),
                '/add': lambda: add_job(dict(r, _by=who(self.headers))),
                '/add_disc': lambda: disc_add(dict(r, _by=who(self.headers))),
                '/add_disc_set': lambda: disc_add_set(dict(r, _by=who(self.headers))),
                '/clear': clear_history,
                '/hist_clear_jobs': jobs_clear,
                '/hist_clear_cancelled': hist_clear_cancelled,
                '/hist_delete': lambda: hist_delete(str(r.get('id', ''))),
                '/hist_restore': lambda: hist_restore(str(r.get('id', ''))),
                '/delete_original': lambda: delete_original(r.get('id', ''), bool(r.get('accept'))),
                '/delete_output': lambda: delete_output(r.get('id', '')),
                '/delete_originals': lambda: delete_originals(r.get('ids')),
                '/lib_delete': lambda: lib_delete(r.get('path', ''), r.get('keep', '')),
                '/disc_video_delete': lambda: disc_video_delete(r.get('path', ''), r.get('video', '')),  # redline-fix62
                '/dup_ids': lambda: dup_ids(r.get('paths')),
                '/dup_keep': lambda: dup_keep(r.get('paths')),
                '/dup_keep_reset': dup_keep_reset,
                '/dup_cmp_open': lambda: dup_cmp_open(r.get('a', ''), r.get('b', '')),
                '/lib_rename': lambda: lib_rename(r.get('path', ''), r.get('edition', '')),
                '/org_plan': lambda: org_preview(r),  # redline-fix75
                '/name_job': lambda: name_job(r),  # redline-fix101
                '/org_apply': lambda: org_start('apply', r),
                '/org_dirs': lambda: org_dirs(r),  # redline-fix76
                '/org_same': lambda: org_same(r),  # redline-fix80
                '/org_undo': lambda: org_start('undo', None),
                '/org_job': org_job,
                '/org_cancel': org_cancel,
                '/org_recover': lambda: org_recover(r),
                '/settings': lambda: save_settings_from(r, self.client_address[0]),
                '/scan': scan_start,
                '/scan_stop': scan_stop,
                '/notify_test': lambda: notify_test(r),
                '/totals_reset': tot_reset,
                '/subs_get': lambda: subs_get(r),
                '/subs_save': lambda: subs_save(r),
                '/subs_stop': lambda: subs_stop(r.get('id', '')),
                '/subs_skip': lambda: subs_skip(r.get('id', '')),
            }
            if u.path not in routes:
                self.send(404, {'error': 'not found'})
            else:
                self.send(200, routes[u.path]())
        except Exception as e:
            self.send(400, {'error': str(e)})

    def log_message(self, *a):
        pass

if __name__ == '__main__':
    threading.Thread(target=disk_watch, daemon=True).start()
    if os.path.exists(REQUEUE):
        threading.Thread(target=requeue_worker, daemon=True).start()
    threading.Thread(target=machine_watch, daemon=True).start()
    threading.Thread(target=tot_watch, daemon=True).start()
    org_boot()  # redline-fix92
    LISTEN = check_listen(os.environ.get('REDLINE_LISTEN') or load_settings()['listen_address'])
    class Srv(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ':' in LISTEN else socket.AF_INET
    Srv((LISTEN, PORT), H).serve_forever()
