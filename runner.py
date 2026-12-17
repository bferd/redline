#!/usr/bin/env python3
# Queue runner: takes jobs from the queue in order and runs them one at a time.
import datetime, os, queue, shutil, signal, socket, subprocess, threading, time
from common import *

def runner_state(state, **extra):
    d = {'state': state, 'since': time.time()}
    d.update(extra)
    write_json(RUNNER, d)

def note(logf, msg):
    with open(logf, 'a') as f:
        f.write('== %s %s\n' % (time.strftime('%H:%M:%S'), msg))

def in_quiet_window(s):
    if not s['quiet_enabled']:
        return True
    now = time.strftime('%H:%M')
    a, b = s['quiet_start'], s['quiet_end']
    return a <= now < b if a <= b else (now >= a or now < b)

OUTBOX = queue.Queue()

def outbox_worker():
    # one sender thread, so notifications arrive in order and never hold up the queue
    while True:
        urls, title, body, hook = OUTBOX.get()
        for ok, msg in ([notify(urls, title, body)] if urls else []) + ([webhook_post(*hook)] if hook else []):
            if not ok:
                with open(os.path.join(LOGS, 'notify.log'), 'a') as f:
                    f.write('%s %s: %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), title, msg))

def gbr(b):
    return round((b or 0) / 1e9, 2)

def send(kind, title, body, job=None, event=None, extra=None):
    # redline-fix53: the same four notify_ switches also decide which events go to the webhook
    s = load_settings()
    if not s['notify_' + kind]:
        return
    hook = None
    if s['webhook_url']:
        data = {'event': event or {'queue': 'queue_finished'}.get(kind, kind), 'title': title, 'message': body, 'job': job,
                'host': socket.gethostname(), 'time': datetime.datetime.now().astimezone().isoformat(timespec='seconds')}
        data.update(extra or {})
        hook = (s['webhook_url'], data)
    if s['notify_urls'] or hook:
        OUTBOX.put((s['notify_urls'], title, body, hook))

def notify_job(e):
    name = os.path.basename(e.get('out') or e.get('in') or e.get('id', 'job'))
    if e['result'] == 'ok':
        body = '%s to %s, saved %s in %s. %s' % (fmt_size(e.get('insize')), fmt_size(e.get('outsize')),
               fmt_size((e.get('insize') or 0) - (e.get('outsize') or 0)), fmt_time(e.get('elapsed')),
               'Verified.' if e.get('verified') else 'Verify FAILED: ' + '; '.join(e.get('verify_notes', [])))
        send('done', 'Encode finished: ' + name, body, job=name, extra={'insize_gb': gbr(e.get('insize')), 'outsize_gb': gbr(e.get('outsize')),
             'saved_gb': gbr((e.get('insize') or 0) - (e.get('outsize') or 0)), 'elapsed_seconds': int(e.get('elapsed') or 0), 'verified': bool(e.get('verified'))})
    elif e['result'] == 'failed':
        why = e.get('error') or ('ffmpeg exited with code %s' % e['rc'] if e.get('rc') else 'see the job log')
        send('failed', 'Encode failed: ' + name, why, job=name, extra={'error': why})

def queue_running():
    return bool(read_json(CONTROL, {}).get('run'))

def finish_job(jid, folder):
    try:
        os.replace(job_path(jid), os.path.join(QUEUE, folder, jid + '.json'))
    except OSError:
        remove(job_path(jid))

# redline-verifykept
def stream_seconds(s):
    try:
        x = float(s.get('duration') or 0)
    except (TypeError, ValueError):
        x = 0
    if x:
        return x
    for k, v in (s.get('tags') or {}).items():
        if k.upper().startswith('DURATION'):
            try:
                h, m, sec = str(v).split(':')
                return int(h) * 3600 + int(m) * 60 + float(sec)
            except ValueError:
                pass
    return 0

def kept_duration(job):
    # longest of the source tracks this job keeps (the -map 0:N entries), 0 if unknown
    # redline-disc: a disc title has no file to probe, its length from the disc is used instead
    if job.get('disc'):
        return 0
    import re as _re
    a = job.get('args') or []
    idx = {int(y[2:]) for x, y in zip(a, a[1:]) if x == '-map' and _re.match(r'0:\d+$', str(y))}
    if not idx:
        return 0
    try:
        d = ffprobe(job['input'], timeout=600)
    except Exception:
        return 0
    # redline-avonly: subtitle tracks often report the container end, so use video and audio only
    kept = [s for s in d.get('streams', []) if s.get('index') in idx]
    av = [s for s in kept if s.get('codec_type') in ('video', 'audio')] or kept
    return max([stream_seconds(s) for s in av] or [0])

def verify(job, path):
    notes = []
    try:
        d = ffprobe(path, timeout=600)
    except Exception as e:
        return False, ['ffprobe failed: %s' % e]
    st = d.get('streams', [])
    dur = float(d.get('format', {}).get('duration') or 0)
    v = [x for x in st if x.get('codec_type') == 'video' and not x.get('disposition', {}).get('attached_pic')]
    a = [x for x in st if x.get('codec_type') == 'audio']
    t = [x for x in st if x.get('codec_type') == 'subtitle']
    sd = kept_duration(job) or job.get('src_duration') or 0
    if not v:
        notes.append('no video stream')
    tol = 0.01 if job.get('disc') else 0.002
    if sd and abs(dur - sd) > max(2.0, sd * tol):
        notes.append('duration %.1fs but the kept source tracks run %.1fs' % (dur, sd))
    # redline-level: the leveled track is one extra audio track
    want = len(job['audio']) + (1 if job.get('level') else 0)
    if len(a) != want:
        notes.append('%d audio tracks, expected %d' % (len(a), want))
    # redline-subs: added subtitle files are extra subtitle tracks
    want = len(job['subs']) + len(job.get('inputs') or [])
    if len(t) != want:
        notes.append('%d subtitle tracks, expected %d' % (len(t), want))
    if job.get('src_hdr') and v and v[0].get('color_transfer') != 'smpte2084':
        notes.append('HDR10 (PQ) transfer missing')
    if notes:
        return False, notes
    return True, ['duration, tracks and HDR match the source']

def wait_for_drives(cur, job, s, logf):
    # returns True when both drives are reachable, False if the job was cancelled or the queue stopped
    src, dest_dir = job['input'], os.path.dirname(job['output'])
    last = None
    while True:
        if os.path.exists(CANCEL) or not queue_running():
            return False
        if not reachable(src, s['drive_timeout']):
            phase = 'wait_source'
        elif not reachable(dest_dir, s['drive_timeout']) or not os.access(dest_dir, os.W_OK):
            phase = 'wait_output'
        else:
            if last:
                note(logf, 'Drives reachable again')
            return True
        if phase != last:
            note(logf, 'Waiting for %s drive' % ('source' if phase == 'wait_source' else 'output'))
            last = phase
        cur['phase'] = phase
        cur['since'] = time.time()
        write_json(CURRENT, cur)
        for _ in range(s['drive_retry']):
            if os.path.exists(CANCEL) or not queue_running():
                return False
            time.sleep(1)

def run_job(jid, s):
    job = read_json(job_path(jid), None)
    if not job:
        remove(job_path(jid))
        return
    logf = os.path.join(LOGS, jid + '.log')
    open(logf, 'w').close()
    open(PROGRESS, 'w').close()
    final = job['output']
    tmp = final + PARTIAL
    cur = {'job': jid, 'in': job['input'], 'out': final, 'duration': job.get('src_duration', 0),
           'insize': job.get('src_size', 0), 'start': time.time(), 'log': logf, 'phase': 'checking', 'pid': None}
    write_json(CURRENT, cur)
    send('started', 'Encode started: ' + os.path.basename(final), 'Source %s.' % fmt_size(job.get('src_size')),
         job=os.path.basename(final), extra={'insize_gb': gbr(job.get('src_size'))})  # redline-fix10
    entry = {'id': jid, 'in': job['input'], 'out': final, 'insize': job.get('src_size', 0), 'outsize': 0,
             'mode': job.get('mode'), 'result': 'failed', 'verified': False, 'verify_notes': [],
             'original_deleted': False, 'started': time.time(), 'disc': job.get('disc')}

    def done(result, folder, rc=None):
        entry['result'] = result
        entry['rc'] = rc
        entry['finished'] = time.time()
        entry['elapsed'] = entry['finished'] - entry['started']
        history_add(entry)
        notify_job(entry)
        remove(CURRENT)
        remove(PAUSED)
        remove(CANCEL)
        finish_job(jid, folder)

    if not wait_for_drives(cur, job, s, logf):
        remove(CURRENT)
        if os.path.exists(CANCEL):
            note(logf, 'Cancelled while waiting for drives')
            done('cancelled', 'removed')
        return
    if os.path.exists(final) and not job.get('overwrite'):  # redline-fix56
        note(logf, 'Output file already exists, not overwriting: ' + final)
        done('failed', 'failed')
        return
    if not shutil.which('ffmpeg'):
        note(logf, 'ffmpeg not found')
        done('failed', 'failed')
        return
    pre = list(job.get('pre', []))
    if '@VAAPI@' in pre:
        dev = vaapi_device(s)
        if not dev:
            note(logf, 'No GPU render device found')
            done('failed', 'failed')
            return
        pre = [dev if x == '@VAAPI@' else x for x in pre]
    args = list(job['args'])
    gone = [x for x in job.get('inputs') or [] if not os.path.isfile(x)]
    if gone:
        note(logf, 'Subtitle file missing: ' + ', '.join(gone))
        done('failed', 'failed')
        return
    lv = job.get('level')
    if lv:
        cur['phase'] = 'measuring'
        write_json(CURRENT, cur)
        note(logf, 'Dialogue Leveler: measuring loudness of track %d' % lv['src'])
        open(PROGRESS, 'w').close()
        m = level_measure(job.get('ffinput') or job['input'], lv['src'], lv['chain'], pre=job.get('dpre') or [], progress=PROGRESS,  # redline-fix20
                          stop=lambda: os.path.exists(CANCEL), log=logf)
        if os.path.exists(CANCEL):
            note(logf, 'Cancelled')
            done('cancelled', 'removed')
            return
        if m is None:
            note(logf, 'Dialogue Leveler: could not measure the loudness of track %d' % lv['src'])
            done('failed', 'failed')
            return
        note(logf, 'Dialogue Leveler: %.1f LUFS after compression, %+.1f dB to reach %.0f LUFS' % (m, lv['lufs'] - m, lv['lufs']))
        entry['level'] = {'measured': m, 'target': lv['lufs'], 'title': lv['title']}
        args = [level_final(lv['chain'], m, lv['lufs']) if x == '@LEVEL@' else x for x in args]
    open(PROGRESS, 'w').close()
    cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-nostats', '-y', '-progress', PROGRESS] + pre + ['-i', job.get('ffinput') or job['input']] + [y for x in job.get('inputs') or [] for y in ('-i', x)] + args + ['-f', 'matroska', tmp]
    with open(logf, 'a') as lf:
        lf.write('== command: ' + ' '.join(cmd) + '\n')
        lf.flush()
        p = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)
    cur.update(phase='encoding', pid=p.pid, start=time.time())
    entry['started'] = cur['start']
    write_json(CURRENT, cur)
    cancelled = False
    while p.poll() is None:
        if os.path.exists(CANCEL):
            cancelled = True
            try:
                os.kill(p.pid, signal.SIGCONT)
                p.terminate()
                p.wait(30)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            except OSError:
                pass
            break
        time.sleep(1)
    rc = p.returncode
    cur['pid'] = None
    remove(PAUSED)
    if cancelled:
        note(logf, 'Cancelled')
        remove(tmp)
        done('cancelled', 'removed', rc)
        return
    if rc != 0:
        note(logf, 'ffmpeg exited with code %s' % rc)
        remove(tmp)
        done('failed', 'failed', rc)
        return
    cur['phase'] = 'verifying'
    write_json(CURRENT, cur)
    note(logf, 'Verifying output')
    ok, notes = verify(job, tmp)
    entry['verified'], entry['verify_notes'] = ok, notes
    note(logf, 'Verify %s: %s' % ('passed' if ok else 'FAILED', '; '.join(notes)))
    cur['phase'] = 'finalizing'
    write_json(CURRENT, cur)
    if shutil.which('mkvpropedit'):
        note(logf, 'Updating track statistics tags')
        with open(logf, 'a') as lf:
            subprocess.run(['mkvpropedit', '--add-track-statistics-tags', tmp], stdout=lf, stderr=subprocess.STDOUT)
    try:
        entry['outsize'] = os.path.getsize(tmp)
    except OSError:
        pass
    if os.path.exists(final) and job.get('overwrite') and ok:  # redline-fix56: the new file passed the check, so it replaces the old one in a single step
        note(logf, 'Replacing the existing file: ' + final)
        os.replace(tmp, final)
        note(logf, 'Saved ' + final)
        done('ok', 'done', rc)
        return
    if os.path.exists(final):
        note(logf, ('The new file did not pass the check, so the existing file was kept. The new file is left as ' if job.get('overwrite') else 'Output file appeared while encoding, leaving result as ') + tmp)
        entry['out'] = tmp
        done('failed', 'failed', rc)
        return
    os.rename(tmp, final)
    note(logf, 'Saved ' + final)
    done('ok', 'done', rc)

def recover():
    cur = read_json(CURRENT, None)
    pid = cur and cur.get('pid')
    if pid:
        try:
            with open('/proc/%d/cmdline' % int(pid), 'rb') as f:
                orphan = PROGRESS.encode() in f.read()
        except (OSError, ValueError):
            orphan = False
        if orphan:
            # an ffmpeg left behind by a runner that crashed
            for sig in (signal.SIGCONT, signal.SIGTERM):
                try:
                    os.kill(int(pid), sig)
                except OSError:
                    pass
            for _ in range(30):
                if not os.path.exists('/proc/%d' % int(pid)):
                    break
                time.sleep(1)
            else:
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except OSError:
                    pass
    if cur and cur.get('out'):
        remove(cur['out'] + PARTIAL)
    remove(CURRENT)
    remove(PAUSED)
    remove(CANCEL)

def preflight(jid, s):
    # problems that would fail every job: stop the queue instead of failing them one by one
    for tool in ('ffmpeg', 'ffprobe'):
        if not shutil.which(tool):
            return '%s not found' % tool
    job = read_json(job_path(jid), None) or {}
    if '@VAAPI@' in job.get('pre', []):
        dev = vaapi_device(s)
        if not dev:
            return 'no GPU render device found'
        if not os.path.exists(dev):
            return 'GPU device %s not found' % dev
    return None

def main():
    threading.Thread(target=outbox_worker, daemon=True).start()
    recover()
    had_work, had_since = False, 0
    while True:
        s = load_settings()
        jobs = list_jobs()
        if queue_running() and jobs:
            problem = preflight(jobs[0], s)
            if problem:
                write_json(CONTROL, {'run': False, 'reason': problem})
                runner_state('idle')
                send('failed', 'Encode queue stopped', problem + '. Fix it, then press Start.', event='queue_stopped', extra={'reason': problem})
                had_work = False
                continue
            if in_quiet_window(s):
                runner_state('working')
                if not had_work:
                    had_work, had_since = True, time.time()
                remove(CANCEL)
                try:
                    run_job(jobs[0], s)
                except Exception as e:
                    remove(CURRENT)
                    history_add({'id': jobs[0], 'in': '', 'out': '', 'result': 'failed', 'error': str(e), 'finished': time.time()})
                    finish_job(jobs[0], 'failed')
                continue
            runner_state('quiet', starts=s['quiet_start'])
        else:
            if had_work and queue_running():
                h = [e for e in history() if e.get('finished', 0) >= had_since]
                ok = [e for e in h if e.get('result') == 'ok']
                saved = sum((e.get('insize') or 0) - (e.get('outsize') or 0) for e in ok)
                failed = len([e for e in h if e.get('result') == 'failed'])
                send('queue', 'Encode queue finished', '%d done, %d failed, saved %s.' % (len(ok), failed, fmt_size(saved)),
                     extra={'done': len(ok), 'failed': failed, 'saved_gb': gbr(saved)})
                write_json(CONTROL, {'run': False})  # redline-fix71: the queue is finished and empty, so the button goes back to Start
            had_work = False
            runner_state('idle')
        time.sleep(2)

if __name__ == '__main__':
    main()
