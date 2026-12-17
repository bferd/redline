#!/usr/bin/env python3
# Shared helpers for the Redline status page (server.py) and queue runner (runner.py).
import glob, json, os, re, shutil, subprocess, time

HOME = os.environ.get('REDLINE_HOME', os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.join(HOME, 'state')
QUEUE = os.path.join(HOME, 'queue')
LOGS = os.path.join(HOME, 'logs')
SETTINGS_FILE = os.path.join(HOME, 'settings.json')
HISTORY = os.path.join(STATE, 'history.jsonl')
CURRENT = os.path.join(STATE, 'current.json')
PROGRESS = os.path.join(STATE, 'progress.txt')
CONTROL = os.path.join(STATE, 'control.json')
RUNNER = os.path.join(STATE, 'runner.json')
PAUSED = os.path.join(STATE, 'paused')
CANCEL = os.path.join(STATE, 'cancel')
ORDER = os.path.join(QUEUE, 'order.json')
LIBRARY = os.path.join(STATE, 'library.json')
PARTIAL = '.redline-partial'

for _d in (STATE, QUEUE, LOGS, os.path.join(QUEUE, 'done'), os.path.join(QUEUE, 'failed'), os.path.join(QUEUE, 'removed')):
    os.makedirs(_d, exist_ok=True)

DEFAULTS = {
    'media_root': '/mnt',
    'vaapi_device': '',
    'target_2160': 18,
    'target_1080': 8,
    'target_720': 5,
    'target_480': 0,  # redline-fix63: SD target in Mb/s, 0 keeps SD video as it is
    'org_preset': 'plex',  # redline-fix78: naming and organizing
    'org_template': '{name}[ - {label}][ {edition}]',
    'org_res': '2160p,3000,2000\n1080p,1800,1000\n720p,1200,700\n576p,0,560\n480p,0,0',
    'org_codecs': 'hevc=HEVC\nh264=H.264\nav1=AV1\nvp9=VP9\nmpeg2video=MPEG-2\nvc1=VC-1',
    'org_hdr_name': 'HDR',
    'org_sep': 'space',  # redline-fix88
    'org_verify': False,  # redline-fix92
    'org_audio': True,  # redline-fix93
    'org_bitrate_pct': 20,
    'remux_factor': 1.8,
    'old_codec_factor': 1.25,
    'languages': 'eng,en',
    'min_savings_gb': 1.0,
    'quiet_enabled': False,
    'quiet_start': '23:00',
    'quiet_end': '07:00',
    'stall_seconds': 30,
    'drive_timeout': 10,
    'drive_retry': 30,
    'delete_original_enabled': False,
    'finished_autoclear': True,  # redline-fix14
    'dup_runtime_secs': 120,  # redline-fix40
    'play_dv': True,  # redline-fix25: what the TV and amp can play (all on keeps the old behavior)
    'play_ac3': True,
    'play_eac3': True,
    'play_truehd': True,
    'play_atmos': True,
    'play_dts': True,
    'play_dtshd': True,
    'play_dtshd_hr': True,  # redline-fix40
    'play_dtsx': True,
    'library_dir': '',
    'library_exclude': '',  # redline-fix45
    'notify_urls': '',
    'notify_done': True,
    'notify_failed': True,
    'notify_queue': True,
    'notify_started': False,  # redline-fix10
    'webhook_url': '',  # redline-fix53
    'logout_url': '',
    'allowed_clients': '',
    'listen_address': '0.0.0.0',
    'totals_freed': True,
    'totals_ready': True,
    'totals_done': True,
    'totals_time': True,
    'totals_view': 'all',
    'audio_names': 'source',
    'subs_names': 'source',  # redline-fix41
    'level_preset': 'medium',
    'level_target': 'standard',
    'level_lufs': -20.0,
    'level_eac3': 640,
    'level_aac': 256,
    'level_center': 4.0,
    'level_threshold': -26.0,
    'level_ratio': 3.0,
    'level_attack': 15.0,
    'level_release': 250.0,
    'subs_key': '',
    'subs_user': '',
    'subs_pass': '',
    'subs_langs': 'en',
    'subs_tool': 'ffsubsync',
}

def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default

def write_json(path, obj):
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, path)

def remove(path):
    try:
        os.remove(path)
    except OSError:
        pass

# redline-access helpers
def parse_networks(text):
    import ipaddress
    nets = []
    for x in re.split(r'[,\s]+', str(text or '').strip()):
        if not x:
            continue
        try:
            nets.append(ipaddress.ip_network(x, strict=False))
        except ValueError:
            raise ValueError('allowed clients: "%s" is not an IP address or network' % x)
    return nets

def check_listen(v):
    import ipaddress
    v = str(v or '').strip() or '0.0.0.0'
    try:
        ipaddress.ip_address(v)
    except ValueError:
        raise ValueError('listen address must be an IP address, like 0.0.0.0')
    return v

# redline-level: Dialogue Leveler (center lift, compressor, measured gain, peak limiter)
LEVEL_PRESETS = {
    'light':  {'center': 2.0, 'threshold': -20.0, 'ratio': 2.0, 'attack': 20.0, 'release': 300.0},
    'medium': {'center': 4.0, 'threshold': -26.0, 'ratio': 3.0, 'attack': 15.0, 'release': 250.0},
    'strong': {'center': 6.0, 'threshold': -32.0, 'ratio': 4.5, 'attack': 10.0, 'release': 200.0},
}
LEVEL_TARGETS = {'quiet': -24.0, 'standard': -20.0, 'loud': -16.0}
LEVEL_RANGES = {'center': (0, 12, 'center lift'), 'threshold': (-60, 0, 'compressor threshold'), 'ratio': (1, 20, 'compressor ratio'),
                'attack': (0.1, 2000, 'attack'), 'release': (1, 9000, 'release'), 'lufs': (-31, -10, 'custom loudness')}
EAC3_RATES = (384, 448, 640, 768, 1024, 1536)
AAC_RATES = (128, 160, 192, 224, 256, 320)
LEVEL_TP = -2.0
LEVEL_LAYOUTS = {'mono': ['FC'], 'stereo': ['FL', 'FR'], '5.1': ['FL', 'FR', 'FC', 'LFE', 'BL', 'BR'],
                 '5.1(side)': ['FL', 'FR', 'FC', 'LFE', 'SL', 'SR'], '7.1': ['FL', 'FR', 'FC', 'LFE', 'BL', 'BR', 'SL', 'SR']}
LEVEL_GUESS = {1: 'mono', 2: 'stereo', 6: '5.1', 8: '7.1'}

def level_num(v, key):
    lo, hi, name = LEVEL_RANGES[key]
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ValueError('%s must be a number' % name)
    if not lo <= x <= hi:
        raise ValueError('%s must be from %g to %g' % (name, lo, hi))
    return x

def level_layout(st):
    lay = st.get('layout') or LEVEL_GUESS.get(st.get('channels') or 0)
    if lay not in LEVEL_LAYOUTS:
        raise ValueError('the Dialogue Leveler works with mono, stereo, 5.1 and 7.1 tracks, this one is %s' % (lay or 'unknown'))
    return LEVEL_LAYOUTS[lay]

def level_outputs(names):
    return [6, 2] if 'FC' in names and len(names) >= 6 else [2] if len(names) == 2 else [1]

def level_chain(names, ch, p):
    g = 10 ** (p['center'] / 20.0)
    if ch == 6:
        if 'SL' in names and 'BL' in names:
            sl, sr = '0.7071*SL+0.7071*BL', '0.7071*SR+0.7071*BR'
        elif 'SL' in names:
            sl, sr = 'SL', 'SR'
        else:
            sl, sr = 'BL', 'BR'
        pan = 'pan=5.1(side)|FL=FL|FR=FR|FC=%.4f*FC|LFE=LFE|SL=%s|SR=%s' % (g, sl, sr)
    elif ch == 2 and 'FC' in names:
        # stereo from surround: center weighted up, surrounds down, LFE left out
        if 'SL' in names and 'BL' in names:
            ls, rs = '0.25*SL+0.25*BL', '0.25*SR+0.25*BR'
        elif 'SL' in names:
            ls, rs = '0.35*SL', '0.35*SR'
        else:
            ls, rs = '0.35*BL', '0.35*BR'
        c = 0.7071 * g
        pan = 'pan=stereo|FL=%.4f*FC+0.5*FL+%s|FR=%.4f*FC+0.5*FR+%s' % (c, ls, c, rs)
    elif ch == 2:
        # stereo source: lift the middle (what both speakers share, where dialogue sits)
        a, b = (g + 1) / 2, (g - 1) / 2
        pan = 'pan=stereo|FL=%.4f*FL+%.4f*FR|FR=%.4f*FR+%.4f*FL' % (a, b, a, b)
    else:
        pan = 'pan=mono|c0=c0'
    thr = max(0.000976563, 10 ** (p['threshold'] / 20.0))
    comp = 'acompressor=threshold=%.6f:ratio=%g:attack=%g:release=%g:knee=2.82843:makeup=1:detection=rms:link=maximum' % (
        thr, p['ratio'], p['attack'], p['release'])
    return 'aresample=48000,%s,%s' % (pan, comp)

def level_final(chain, measured, lufs):
    gain = 0.0 if measured is None else max(-30.0, min(30.0, lufs - measured))
    return '%s,volume=%.2fdB,alimiter=limit=%.4f:level=0:latency=1' % (chain, gain, 10 ** (LEVEL_TP / 20.0))

def level_job(lv, by, s):
    if not isinstance(lv, dict):
        raise ValueError('bad Dialogue Leveler settings')
    try:
        src = int(lv.get('src'))
    except (TypeError, ValueError):
        src = -1
    st = by.get(src)
    if not st or st.get('type') != 'audio':
        raise ValueError('Dialogue Leveler: pick an audio track to start from')
    names = level_layout(st)
    allowed = level_outputs(names)
    try:
        ch = int(lv.get('ch') or allowed[0])
    except (TypeError, ValueError):
        ch = 0
    if ch not in allowed:
        raise ValueError('Dialogue Leveler: that channel layout is not available for this track')
    preset = lv.get('preset') or s['level_preset']
    if preset == 'custom':
        raw = lv.get('params') if isinstance(lv.get('params'), dict) else {}
        params = {k: level_num(raw.get(k, s['level_' + k]), k) for k in ('center', 'threshold', 'ratio', 'attack', 'release')}
    elif preset in LEVEL_PRESETS:
        params = dict(LEVEL_PRESETS[preset])
    else:
        raise ValueError('Dialogue Leveler: unknown strength')
    target = lv.get('target') or s['level_target']
    if target == 'custom':
        lufs = level_num(lv.get('lufs', s['level_lufs']), 'lufs')
    elif target in LEVEL_TARGETS:
        lufs = LEVEL_TARGETS[target]
    else:
        raise ValueError('Dialogue Leveler: unknown loudness')
    codec = 'eac3' if ch == 6 else 'aac'
    rates = EAC3_RATES if codec == 'eac3' else AAC_RATES
    try:
        br = int(lv.get('bitrate') or s['level_' + codec])
    except (TypeError, ValueError):
        br = 0
    if br not in rates:
        raise ValueError('Dialogue Leveler: bitrate must be one of %s kb/s' % ', '.join(map(str, rates)))
    title = 'Leveled (%s, %s)' % (preset.capitalize(), {6: '5.1', 2: '2.0', 1: '1.0'}[ch])
    # redline-fix12: the page may send its own name for the track
    custom = str(lv.get('title') or '').strip()
    if custom:
        if len(custom) > 200 or any(ord(c) < 32 for c in custom):
            raise ValueError('track names must be one line of 200 characters or less')
        title = custom
    return {'src': src, 'ch': ch, 'preset': preset, 'params': params, 'target': target, 'lufs': lufs,
            'codec': codec, 'bitrate': br, 'title': title, 'chain': level_chain(names, ch, params)}

def level_measure(path, index, chain, pre=(), progress=None, stop=None, log=None):
    # integrated loudness (EBU R128 / ITU BS.1770) of the chain's output, in LUFS; None if it could not be read
    import tempfile
    cmd = ['nice', '-n', '10', 'ffmpeg', '-hide_banner', '-nostdin', '-nostats'] + (['-progress', progress] if progress else []) + \
          list(pre) + ['-i', path, '-map', '0:%d' % index, '-vn', '-sn', '-dn', '-af', chain + ',ebur128=framelog=quiet', '-f', 'null', '-']
    with tempfile.TemporaryFile(mode='w+') as err:
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=err, start_new_session=True)
        while p.poll() is None:
            if stop and stop():
                p.terminate()
                try:
                    p.wait(30)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
                return None
            time.sleep(0.5)
        err.seek(0)
        text = err.read()
    if log:
        with open(log, 'a') as f:
            f.write(text[-3000:])
    m = re.findall(r'^\s*I:\s+(-?[\d.]+|-inf)\s+LUFS', text, re.M)
    if p.returncode != 0 or not m:
        return None
    try:
        v = float(m[-1])
    except ValueError:
        return None
    return v if v > -70 else None

# redline-subs: OpenSubtitles language codes -> (ISO 639-2 code for the MKV track, name)
OS_LANGS = {'ab': ('abk', 'Abkhazian'), 'af': ('afr', 'Afrikaans'), 'sq': ('alb', 'Albanian'), 'am': ('amh', 'Amharic'), 
    'ar': ('ara', 'Arabic'), 'an': ('arg', 'Aragonese'), 'hy': ('arm', 'Armenian'), 'as': ('asm', 'Assamese'), 'at': ('ast', 'Asturian'), 
    'az-az': ('aze', 'Azerbaijani'), 'eu': ('baq', 'Basque'), 'be': ('bel', 'Belarusian'), 'bn': ('ben', 'Bengali'), 
    'bs': ('bos', 'Bosnian'), 'br': ('bre', 'Breton'), 'bg': ('bul', 'Bulgarian'), 'my': ('bur', 'Burmese'), 'ca': ('cat', 'Catalan'), 
    'ze': ('chi', 'Chinese bilingual'), 'zh-ca': ('chi', 'Chinese (Cantonese)'), 'zh-cn': ('chi', 'Chinese (simplified)'), 
    'zh-tw': ('chi', 'Chinese (traditional)'), 'hr': ('hrv', 'Croatian'), 'cs': ('cze', 'Czech'), 'da': ('dan', 'Danish'), 
    'pr': ('per', 'Dari'), 'nl': ('dut', 'Dutch'), 'en': ('eng', 'English'), 'eo': ('epo', 'Esperanto'), 'et': ('est', 'Estonian'), 
    'ex': ('und', 'Extremaduran'), 'fi': ('fin', 'Finnish'), 'fr': ('fre', 'French'), 'gd': ('gla', 'Gaelic'), 'gl': ('glg', 'Galician'), 
    'ka': ('geo', 'Georgian'), 'de': ('ger', 'German'), 'el': ('gre', 'Greek'), 'he': ('heb', 'Hebrew'), 'hi': ('hin', 'Hindi'), 
    'hu': ('hun', 'Hungarian'), 'is': ('ice', 'Icelandic'), 'ig': ('ibo', 'Igbo'), 'id': ('ind', 'Indonesian'), 'ia': ('ina', 'Interlingua'), 
    'ga': ('gle', 'Irish'), 'it': ('ita', 'Italian'), 'ja': ('jpn', 'Japanese'), 'kn': ('kan', 'Kannada'), 'kk': ('kaz', 'Kazakh'), 
    'km': ('khm', 'Khmer'), 'ko': ('kor', 'Korean'), 'ku': ('kur', 'Kurdish'), 'lv': ('lav', 'Latvian'), 'lt': ('lit', 'Lithuanian'), 
    'lb': ('ltz', 'Luxembourgish'), 'mk': ('mac', 'Macedonian'), 'ms': ('may', 'Malay'), 'ml': ('mal', 'Malayalam'), 
    'ma': ('mni', 'Manipuri'), 'mr': ('mar', 'Marathi'), 'mn': ('mon', 'Mongolian'), 'me': ('cnr', 'Montenegrin'), 'nv': ('nav', 'Navajo'), 
    'ne': ('nep', 'Nepali'), 'se': ('sme', 'Northern Sami'), 'no': ('nor', 'Norwegian'), 'oc': ('oci', 'Occitan'), 'or': ('ori', 'Odia'), 
    'fa': ('per', 'Persian'), 'pl': ('pol', 'Polish'), 'pt-pt': ('por', 'Portuguese'), 'pt-br': ('por', 'Portuguese (BR)'), 
    'pm': ('por', 'Portuguese (MZ)'), 'ps': ('pus', 'Pushto'), 'ro': ('rum', 'Romanian'), 'ru': ('rus', 'Russian'), 'sx': ('sat', 'Santali'), 
    'sr': ('srp', 'Serbian'), 'sd': ('snd', 'Sindhi'), 'si': ('sin', 'Sinhalese'), 'sk': ('slo', 'Slovak'), 'sl': ('slv', 'Slovenian'), 
    'so': ('som', 'Somali'), 'az-zb': ('aze', 'South Azerbaijani'), 'es': ('spa', 'Spanish'), 'sp': ('spa', 'Spanish (EU)'), 
    'ea': ('spa', 'Spanish (LA)'), 'sw': ('swa', 'Swahili'), 'sv': ('swe', 'Swedish'), 'sy': ('syr', 'Syriac'), 'tl': ('tgl', 'Tagalog'), 
    'ta': ('tam', 'Tamil'), 'tt': ('tat', 'Tatar'), 'te': ('tel', 'Telugu'), 'tm-td': ('tet', 'Tetum'), 'th': ('tha', 'Thai'), 
    'tp': ('und', 'Toki Pona'), 'tr': ('tur', 'Turkish'), 'tk': ('tuk', 'Turkmen'), 'uk': ('ukr', 'Ukrainian'), 'ur': ('urd', 'Urdu'), 
    'uz': ('uzb', 'Uzbek'), 'vi': ('vie', 'Vietnamese'), 'cy': ('wel', 'Welsh')}

def load_settings():
    s = dict(DEFAULTS)
    saved = read_json(SETTINGS_FILE, {})
    if isinstance(saved, dict):
        old_start = str(saved.get('start_dir') or '').strip().rstrip('/')  # redline-fix46: the old start folder becomes the Library folder
        if old_start and not str(saved.get('library_dir') or '').strip():
            saved = dict(saved, library_dir=old_start)
        s.update({k: v for k, v in saved.items() if k in DEFAULTS})
    return s

def save_settings(new):
    s = load_settings()
    out = {}
    def num(k, lo, hi, cast=float):
        try:
            v = cast(new.get(k, s[k]))
        except (TypeError, ValueError):
            raise ValueError('%s must be a number' % k)
        if not lo <= v <= hi:
            raise ValueError('%s must be between %s and %s' % (k, lo, hi))
        out[k] = v
    def hhmm(k):
        v = str(new.get(k, s[k])).strip()
        if not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', v):
            raise ValueError('%s must be HH:MM' % k)
        out[k] = v
    root = str(new.get('media_root', s['media_root'])).strip().rstrip('/') or '/'
    if not os.path.isabs(root):
        raise ValueError('media root must be an absolute path')
    out['media_root'] = root
    # redline-fix46: the start folder setting is gone, the Library folder replaces it
    dev = str(new.get('vaapi_device', s['vaapi_device'])).strip()
    if dev and not dev.startswith('/dev/'):
        raise ValueError('GPU device must be a /dev path, or blank for auto')
    out['vaapi_device'] = dev
    num('target_2160', 2, 80, int)
    num('target_1080', 1, 40, int)
    num('target_720', 1, 20, int)
    num('target_480', 0, 20, int)  # redline-fix63
    num('remux_factor', 1, 10)
    num('old_codec_factor', 1, 10)
    num('min_savings_gb', 0, 100)
    num('stall_seconds', 5, 3600, int)
    num('drive_timeout', 2, 120, int)
    num('drive_retry', 5, 3600, int)
    num('dup_runtime_secs', 0, 3600, int)  # redline-fix40
    langs = ','.join(x.strip().lower() for x in str(new.get('languages', s['languages'])).split(',') if x.strip())
    if not langs or not re.fullmatch(r'[a-z,\-]+', langs):
        raise ValueError('languages must be a comma separated list of codes like eng,en')
    out['languages'] = langs
    out['quiet_enabled'] = bool(new.get('quiet_enabled', s['quiet_enabled']))
    hhmm('quiet_start')
    hhmm('quiet_end')
    out['delete_original_enabled'] = bool(new.get('delete_original_enabled', s['delete_original_enabled']))
    out['finished_autoclear'] = bool(new.get('finished_autoclear', s['finished_autoclear']))  # redline-fix14
    for k in ('play_dv', 'play_ac3', 'play_eac3', 'play_truehd', 'play_atmos', 'play_dts', 'play_dtshd', 'play_dtshd_hr', 'play_dtsx'):  # redline-fix25
        out[k] = bool(new.get(k, s[k]))
    lib = str(new.get('library_dir', s['library_dir'])).strip().rstrip('/')
    if lib and not os.path.isabs(lib):
        raise ValueError('library folder must be an absolute path')
    if lib:  # redline-fix46: the Library folder must sit inside the media root
        rl, rr = os.path.realpath(lib), os.path.realpath(root)
        if rl != rr and not rl.startswith(rr.rstrip('/') + '/'):
            raise ValueError('library folder must be inside the media root (%s)' % root)
    out['library_dir'] = lib
    ex = []  # redline-fix45: folders to skip, one per line
    for x in str(new.get('library_exclude', s['library_exclude'])).splitlines():
        x = x.strip().rstrip('/')
        if not x:
            continue
        if '/' in x and not x.startswith('/'):
            raise ValueError('Folders to skip: use a full path starting with / or a plain folder name (%s)' % x)
        if x not in ex:
            ex.append(x)
    if len(ex) > 100:
        raise ValueError('too many folders to skip')
    out['library_exclude'] = '\n'.join(ex)
    urls = '\n'.join(x.strip() for x in str(new.get('notify_urls', s['notify_urls'])).splitlines() if x.strip())
    if len(urls) > 8000:
        raise ValueError('notification URLs are too long')
    out['notify_urls'] = urls
    for k in ('notify_done', 'notify_failed', 'notify_queue', 'notify_started'):  # redline-fix10
        out[k] = bool(new.get(k, s[k]))
    for k in ('totals_freed', 'totals_ready', 'totals_done', 'totals_time'):
        out[k] = bool(new.get(k, s[k]))
    # redline-fix78: naming and organizing
    pre = str(new.get('org_preset', s['org_preset'])).strip()
    out['org_preset'] = pre if pre in ('plex', 'embyjf', 'custom') else 'plex'
    tpl = str(new.get('org_template', s['org_template'])).strip()
    toks = re.findall(r'\{([^{}]*)\}', tpl)
    if (not tpl or len(tpl) > 200 or '{name}' not in tpl or any(t not in ('name', 'label', 'edition', 'edition_text') for t in toks)
            or re.search(r'[/\\\x00-\x1f]', tpl) or not re.fullmatch(r'[^\[\]]*(\[[^\[\]]*\][^\[\]]*)*', tpl)):
        raise ValueError('Custom template must contain {name}, may also use {label}, {edition} and {edition_text}, and square brackets cannot be nested')
    out['org_template'] = tpl
    rows = []
    for ln in str(new.get('org_res', s['org_res'])).splitlines():
        ln = ln.strip()
        if not ln:
            continue
        p = [x.strip() for x in ln.split(',')]
        if len(p) != 3 or not p[0] or len(p[0]) > 12 or re.search(r'[/\\\x00-\x1f]', p[0]) or not (p[1].isdigit() and p[2].isdigit()):
            raise ValueError('Resolution names: each line is a name, a minimum width and a minimum height, for example 1080p,1800,1000')
        rows.append('%s,%d,%d' % (p[0], int(p[1]), int(p[2])))
    if not 1 <= len(rows) <= 12:
        raise ValueError('Resolution names: give between 1 and 12 lines')
    out['org_res'] = '\n'.join(rows)
    cods = []
    for ln in str(new.get('org_codecs', s['org_codecs'])).splitlines():
        ln = ln.strip()
        if not ln:
            continue
        k, _, v = ln.partition('=')
        k, v = k.strip(), v.strip()
        if not re.fullmatch(r'[A-Za-z0-9_]{1,30}', k) or not v or len(v) > 20 or re.search(r'[/\\\x00-\x1f]', v):
            raise ValueError('Codec names: each line is the codec name from the file, an equals sign, and the name to show, for example hevc=HEVC')
        cods.append('%s=%s' % (k.lower(), v))
    if len(cods) > 60:
        raise ValueError('Codec names: too many lines')
    out['org_codecs'] = '\n'.join(cods)
    hd = str(new.get('org_hdr_name', s['org_hdr_name'])).strip()
    if len(hd) > 12 or re.search(r'[/\\\x00-\x1f]', hd):
        raise ValueError('HDR name must be 12 characters or fewer and cannot contain a slash')
    out['org_hdr_name'] = hd
    sp = str(new.get('org_sep', s['org_sep'])).strip()  # redline-fix88
    out['org_sep'] = sp if sp in ('space', 'dot', 'dash', 'underscore') else 'space'
    out['org_verify'] = bool(new.get('org_verify', s['org_verify']))  # redline-fix92
    out['org_audio'] = bool(new.get('org_audio', s['org_audio']))  # redline-fix93
    num('org_bitrate_pct', 0, 500, int)
    out['totals_view'] = 'run' if new.get('totals_view', s['totals_view']) == 'run' else 'all'
    # redline-subs: a secret left out of the request keeps its saved value
    for k in ('subs_key', 'subs_pass'):
        v = new.get(k)
        out[k] = s[k] if v is None else str(v)
    out['subs_key'] = out['subs_key'].strip()
    out['subs_user'] = str(new.get('subs_user', s['subs_user'])).strip()
    for k in ('subs_key', 'subs_user', 'subs_pass'):
        if len(out[k]) > 200 or any(ord(c) < 32 for c in out[k]):
            raise ValueError('OpenSubtitles settings must be one line of 200 characters or less')
    v = ','.join(x.strip().lower() for x in str(new.get('subs_langs', s['subs_langs'])).split(',') if x.strip())
    if not v or any(x not in OS_LANGS for x in v.split(',')):
        raise ValueError('subtitle languages must be OpenSubtitles codes like en or en,fr,pt-br')
    out['subs_langs'] = v
    out['subs_tool'] = str(new.get('subs_tool', s['subs_tool'])).strip() or 'ffsubsync'
    if len(out['subs_tool']) > 300 or any(ord(c) < 32 for c in out['subs_tool']):
        raise ValueError('ffsubsync command must be one line')
    out['audio_names'] = 'suggest' if new.get('audio_names', s['audio_names']) == 'suggest' else 'source'
    out['subs_names'] = 'suggest' if new.get('subs_names', s['subs_names']) == 'suggest' else 'source'  # redline-fix41
    v = new.get('level_preset', s['level_preset'])
    out['level_preset'] = v if v in ('light', 'medium', 'strong', 'custom') else 'medium'
    v = new.get('level_target', s['level_target'])
    out['level_target'] = v if v in ('quiet', 'standard', 'loud', 'custom') else 'standard'
    for k in ('lufs', 'center', 'threshold', 'ratio', 'attack', 'release'):
        out['level_' + k] = level_num(new.get('level_' + k, s['level_' + k]), k)
    for k, rates in (('level_eac3', EAC3_RATES), ('level_aac', AAC_RATES)):
        try:
            out[k] = int(new.get(k, s[k]))
        except (TypeError, ValueError):
            out[k] = 0
        if out[k] not in rates:
            raise ValueError('Dialogue Leveler bitrate must be one of %s kb/s' % ', '.join(map(str, rates)))
    hook = str(new.get('webhook_url', s['webhook_url'])).strip()  # redline-fix53
    if hook and (len(hook) > 500 or not re.match(r'https?://\S+$', hook)):
        raise ValueError('webhook URL must start with http:// or https:// and be on one line')
    out['webhook_url'] = hook
    out['logout_url'] = str(new.get('logout_url', s['logout_url'])).strip()
    if out['logout_url'] and not re.match(r'https?://\S+$', out['logout_url']):
        raise ValueError('logout URL must start with http:// or https://')
    out['allowed_clients'] = ', '.join(str(n) for n in parse_networks(new.get('allowed_clients', s['allowed_clients'])))
    out['listen_address'] = check_listen(new.get('listen_address', s['listen_address']))
    write_json(SETTINGS_FILE, out)
    return out

def vaapi_devices():
    return sorted(glob.glob('/dev/dri/renderD*'))

def vaapi_device(s):
    if s['vaapi_device']:
        return s['vaapi_device']
    devs = vaapi_devices()
    return devs[0] if devs else ''

def gpu_name(dev):
    # friendly name for a render device, read from sysfs; works for any vendor
    if not dev:
        return ''
    base = '/sys/class/drm/%s/device' % os.path.basename(dev)
    def rd(p):
        try:
            with open(os.path.join(base, p)) as f:
                return f.read().strip()
        except OSError:
            return ''
    vendor = {'0x8086': 'Intel', '0x1002': 'AMD', '0x10de': 'NVIDIA'}.get(rd('vendor').lower(), '')
    try:
        driver = os.path.basename(os.readlink(os.path.join(base, 'driver')))
    except OSError:
        driver = ''
    try:
        slot = os.path.basename(os.path.realpath(base))
    except OSError:
        slot = ''
    name = (vendor + ' GPU').strip() if vendor else 'GPU'
    if driver:
        name += ' (%s driver)' % driver
    if vendor == 'Intel' and slot.endswith(':00:02.0'):
        # Intel integrated graphics always sits at PCI 00:02.0
        cpu = ''
        try:
            with open('/proc/cpuinfo') as f:
                for line in f:
                    if line.startswith('model name'):
                        cpu = line.split(':', 1)[1]
                        break
        except OSError:
            pass
        cpu = re.sub(r'\((R|TM|tm|r)\)|\bCPU\b|@.*$|\s\d+-Core Processor.*$', '', cpu)
        cpu = ' '.join(cpu.split())
        name = name.replace('GPU', 'integrated GPU', 1) + (', built into ' + cpu if cpu else '')
    return name

def webhook_post(url, payload):
    # redline-fix53: POST one JSON message; returns (ok, message)
    import urllib.request
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method='POST',
                                     headers={'Content-Type': 'application/json', 'User-Agent': 'Redline'})
        with urllib.request.urlopen(req, timeout=10) as r:
            return True, 'HTTP %d' % r.status
    except Exception as e:
        return False, str(e)[:300]

def notify(urls, title, body):
    # send through the Apprise CLI; returns (ok, message)
    urls = [u for u in str(urls or '').split() if u]
    if not urls:
        return False, 'no notification URLs set'
    if not shutil.which('apprise'):
        return False, 'apprise is not installed'
    try:
        r = subprocess.run(['apprise', '-t', title, '-b', body] + urls, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return False, 'apprise timed out'
    msg = (r.stdout + r.stderr).strip()[-500:]
    return r.returncode == 0, msg or ('sent' if r.returncode == 0 else 'apprise exited with code %d' % r.returncode)

def fmt_size(b):
    return '%.2f GB' % ((b or 0) / 1e9)

def fmt_time(sec):
    sec = int(sec or 0)
    return '%dh %02dm' % (sec // 3600, sec % 3600 // 60)

def safe(path, s):
    root = os.path.realpath(s['media_root'])
    rp = os.path.realpath(path)
    if rp != root and not rp.startswith(root.rstrip('/') + '/'):
        raise ValueError('path is outside the media root (%s)' % root)
    return rp

def reachable(path, timeout):
    # stat in a child process, so a hung network mount cannot block the caller
    try:
        p = subprocess.Popen(['stat', '-c', '%n', path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return False
    end = time.time() + timeout
    while time.time() < end:
        r = p.poll()
        if r is not None:
            return r == 0
        time.sleep(0.2)
    try:
        p.kill()
    except OSError:
        pass
    return False

def job_path(jid):
    return os.path.join(QUEUE, jid + '.json')

def valid_id(jid):
    return bool(re.fullmatch(r'[A-Za-z0-9][\w.\-]*', str(jid)))

def list_jobs():
    try:
        ids = [f[:-5] for f in os.listdir(QUEUE) if f.endswith('.json') and f != 'order.json']
    except OSError:
        return []
    order = read_json(ORDER, [])
    if not isinstance(order, list):
        order = []
    return [i for i in order if i in ids] + sorted(i for i in ids if i not in order)

def history():
    out = []
    try:
        with open(HISTORY) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
    except OSError:
        pass
    return out

def history_add(entry):
    with open(HISTORY, 'a') as f:
        f.write(json.dumps(entry) + '\n')

def history_write(entries):
    tmp = HISTORY + '.tmp'
    with open(tmp, 'w') as f:
        for e in entries:
            f.write(json.dumps(e) + '\n')
    os.replace(tmp, HISTORY)

def tagval(tags, prefix):
    for k, v in tags.items():
        if k.upper().startswith(prefix):
            return v
    return None

def ffprobe(path, timeout=120, pre=()):
    # redline-disc: pre holds input options, for example the title of a DVD
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_format', '-show_streams', '-of', 'json'] + list(pre) + ['-i', path],
                         capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise ValueError(out.stderr.strip()[-300:] or 'ffprobe failed')
    return json.loads(out.stdout or '{}')

def probe(path, pre=(), ffin=None):
    d = ffprobe(ffin or path, pre=pre)
    fmt = d.get('format', {})
    dur = float(fmt.get('duration') or 0)
    streams = []
    for st in d.get('streams', []):
        t = st.get('codec_type')
        disp = st.get('disposition', {})
        if t not in ('video', 'audio', 'subtitle') or disp.get('attached_pic'):
            continue
        tags = st.get('tags', {})
        try:
            br = int(st.get('bit_rate') or tagval(tags, 'BPS'))
        except (TypeError, ValueError):
            br = None
        try:
            size = int(tagval(tags, 'NUMBER_OF_BYTES'))
        except (TypeError, ValueError):
            size = int(br * dur / 8) if br and dur else None
        sd = [x.get('side_data_type', '') for x in st.get('side_data_list', [])]
        dov = next((x for x in st.get('side_data_list', []) if 'DOVI' in x.get('side_data_type', '')), {})  # redline-fix25
        streams.append({
            'index': st['index'], 'type': t, 'codec': st.get('codec_name'), 'profile': st.get('profile'),
            'lang': tags.get('language', 'und'), 'title': tags.get('title', ''),
            'channels': st.get('channels'), 'layout': st.get('channel_layout'), 'width': st.get('width'), 'height': st.get('height'),
            'fps': st.get('avg_frame_rate'),  # redline-fix7
            'pix_fmt': st.get('pix_fmt'), 'sar': st.get('sample_aspect_ratio'), 'transfer': st.get('color_transfer'),
            'dv': any('DOVI' in x for x in sd), 'dv_profile': dov.get('dv_profile'), 'dv_compat': dov.get('dv_bl_signal_compatibility_id'), 'bitrate': br, 'size': size,
            'default': disp.get('default', 0), 'forced': disp.get('forced', 0),
            'comment': disp.get('comment', 0), 'described': disp.get('visual_impaired', 0)})
    return {'path': path, 'size': int(fmt.get('size') or (os.path.getsize(path) if os.path.isfile(path) else 0)), 'duration': dur, 'streams': streams}
