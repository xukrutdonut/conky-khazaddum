#!/usr/bin/env python3
"""Daemon que recolecta stats de los contenedores IA (Intel OpenVINO + Ninfer V100).
Monitoriza el uso de GPU para Intel y el contenedor ninfer-serve para el V100.
Escribe /tmp/conky_containers.dat para que containers_render.py lo lea.
"""
import json
import os
import subprocess
import time
import socket
import re

DAT_FILE = '/tmp/conky_containers.dat'
INTERVAL = 5          # poll cada 5s
INTEL_PORT = 8006
# V100: contenedor docker `ninfer-volta` (drcain1/ninfer-volta, DFlash2 K=7,
# KV int4 ~1,5M, contexto 1M). API OpenAI en :8090 sin bearer; logs con
# `docker logs` (timestamps locales: la imagen lleva tzdata y TZ=Europe/Madrid);
# /metrics publica Prometheus con prefijo ninfer_ (sin llamacpp:).
NINFER_CONTAINER = 'ninfer-volta'
NINFER_PROC = 'ninfer-serve'
NINFER_PORT = 8090
NINFER_API = f'http://127.0.0.1:{NINFER_PORT}'
NINFER_API_KEY = os.environ.get('NINFER_API_KEY', 'ninfer')

# Motor llama.cpp Vulkan en la RX 480 (USB4): unidad systemd rx480-llama.service
RX480_LLAMA_PORT = 8086
RX480_LLAMA_KEY = os.environ.get('RX480_LLAMA_KEY', 'rx480')
RX480_UNIT = 'rx480-sd.service'
RX480_DAT = '/tmp/conky_rx480.dat'
# LocalMaxxer: motor lmx-engine en la RX 480 (sin API HTTP; se sondea el
# proceso y el json del downloader en ~/.config/LocalMaxxer/downloader/).
LMX_DL_DIR = '/home/arkantu/.config/LocalMaxxer/downloader'

# --- NeuralSplice: consola de enrutamiento ---
# route.json (plan de motores) + logs del door (:18093) y del auto-router
# (:18096). El door registra cada peticion con wall/ttft/dtok/hit; el auto
# registra cada decision 'model=auto -> <nodo> (modelo) pt=N load=N'.
NS_ROUTE_FILE = os.path.expanduser(
    '~/produccion/ia/ia-services-stack/neuralsplice/state/route/route.json')
NS_DOOR_CONTAINER = 'neuralsplice'
NS_AUTO_CONTAINER = 'neuralsplice-auto'

# --- monitor de prefill de las 3 tarjetas ---
# OVMS y llama.cpp no exponen tok/s de prefill: el daemon sondea cada
# PREFILL_INTERVAL s con una peticion de prueba (stream, max_tokens=1) y
# mide el TTFT; prefill_tps = tokens del prompt / ttft.
PREFILL_INTERVAL = 60
PREFILL_PROMPT = ('monitorea el enrutamiento del stack de inferencia local '
                  'y mide la velocidad de prefill de cada tarjeta. ' * 14)
PREFILL_ENGINES = [
    ('V100', 'http://127.0.0.1:8090/v1/chat/completions', 'qwen4-35b-a3b', None),
    ('Arc', 'http://127.0.0.1:8006/v1/chat/completions', 'Qwen3-4B-64k-int4-ov', None),
    ('RX480', 'http://127.0.0.1:8081/v1/chat/completions', 'qwen3-4b-rx480',
     os.environ.get('RX480_LLAMA_KEY', 'rx480')),
]
_prefill_last = 0.0
_prefill_val = {'V100': 0.0, 'Arc': 0.0, 'RX480': 0.0}

# --- histórico persistido (revive del commit c61f97c; se perdió en a90bd83) ---
# 180 muestras x 5 s = 15 min; se agrega por máximos a SPARK_W columnas para que
# los picos no se pierdan. Persiste en disco para no vaciarse al reiniciar el
# daemon, y además guarda el registro de modelos (__reg__) para que los carriles
# de swap no cambien de orden/identidad si la API falla un ciclo.
HIST_FILE = '/tmp/conky_gpu_hist.json'
HIST_MAX = 180
SPARK_W = 46          # 46 x 5.42 px = 249 px + etiqueta <=14 = 325 px < 344 utiles
_SPARK_BLOCKS = '▁▂▃▄▅▆▇█'
_hist = {}            # series 0-100 de uso GPU (para la sparkline)
_loads = {}           # id -> (duracion ultimo 'engine ready' en s, ts de fin)
_load_seen = {}       # id -> ts en que el panel vio 'loading' por primera vez


def hist_load():
    global _hist, _loads
    try:
        with open(HIST_FILE) as f:
            d = json.load(f)
        _loads = {k: (float(v[0]), float(v[1])) for k, v in (d.get('__loads__') or {}).items()}
        # se descartan las series SWAP:: antiguas (carriles de tiempo)
        _hist = {k: [float(x) for x in v][-HIST_MAX:]
                 for k, v in d.items()
                 if not k.startswith('__') and not k.startswith('SWAP::')}
    except Exception:
        _hist, _loads = {}, {}


def hist_save():
    try:
        out = {**_hist, '__loads__': {k: [v[0], v[1]] for k, v in _loads.items()}}
        tmp = HIST_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(out, f)
        os.replace(tmp, HIST_FILE)
    except Exception:
        pass


def hist_push(key, val):
    try:
        v = max(0.0, min(100.0, float(val)))
    except Exception:
        v = 0.0
    h = _hist.setdefault(key, [])
    h.append(v)
    del h[:-HIST_MAX]


def hist_cols(key):
    """Columnas del histórico: SPARK_W valores 0-100 (max de cada tramo)."""
    h = _hist.get(key) or [0.0]
    n = len(h)
    cols = []
    for i in range(SPARK_W):
        a = int(i * n / SPARK_W)
        b = max(a + 1, int((i + 1) * n / SPARK_W))
        cols.append(max(h[a:b] or [0.0]))
    # pad de ceros a la izquierda para que el ancho sea constante
    return [0.0] * (SPARK_W - len(cols)) + cols


def spark(key):
    """Histórico en UNA fila de 8 niveles, color fijo (sin umbrales rojo/amarillo)."""
    out = []
    for v in hist_cols(key):
        v = max(0.0, min(100.0, v))
        out.append(_SPARK_BLOCKS[int(round(v / 100.0 * 7))])
    return ''.join(out)


def parse_dur(txt):
    """'1m 24.1s' | '50.2s' | '710 ms' | '30m 23.8s' -> segundos."""
    total = 0.0
    for val, unit in re.findall(r'([\d.]+)\s*(ms|m|s)', txt):
        v = float(val)
        total += v / 1000.0 if unit == 'ms' else (v * 60.0 if unit == 'm' else v)
    return total


def log_ts(line):
    # Timestamps del log de ninfer: 'YYYY-MM-DD HH:MM:SS.mmm' (formato que
    # escribe el propio binario y que journalctl -o cat conserva). Son hora
    # LOCAL del host (verificado contra `date`), asi que se convierten con
    # mktime; con timegm los "hace" salian desviados una hora.
    m = re.search(r'(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)', line)
    if not m:
        return 0.0
    try:
        return time.mktime(time.strptime(m.group(1), '%Y-%m-%d %H:%M:%S'))
    except Exception:
        return 0.0


def alpha_prefix(word):
    """Primera secuencia alfabetica en minuscula: 'qwen38-...'->'qwen', 'Gemma-4'->'gemma'."""
    return ''.join(re.findall(r'[a-z]+', word.lower())[:1])


def read_ninfer_log():
    """Ultimos ~256 KB del log de ninfer-volta (una lectura por ciclo).

    El motor corre en el contenedor docker `ninfer-volta`, asi que el log sale
    de `docker logs` (stdout+stderr combinados, con el timestamp propio del
    binario en hora local). Se limita a las ultimas 4000 lineas.
    """
    try:
        r = subprocess.run(
            ['docker', 'logs', '--tail', '4000', NINFER_CONTAINER],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=8)
        return (r.stdout or '')[-262144:]
    except Exception:
        return ''


def parse_ninfer_log(text):
    """Cola de serve.log: (eventos engine-ready, episodio de carga abierto).

    Evento = (ts_fin, dur_s, nombre_artefacto) de
    "engine ready | NAME | total 1m 24.1s".
    Episodio = (ts_inicio, pct|None, ts_ultimo, eta_s|None) mientras haya lineas
    "loading weights" posteriores al ultimo evento. serve.log nombra el ARTEFACTO
    (qwen38-35b-a3b-distill), no el id del router (qwen3.8-35b-a3b): cada evento se
    atribuye al id cuyo prefijo alfabetico coincide, y si no coincide ninguno y el
    buffer solo tiene un candidato posible, al ultimo modelo cargado.
    """
    events = []
    ep_start = ep_last = 0.0
    ep_pct = ep_eta = None
    for line in text.splitlines():
        ts = log_ts(line)
        if not ts:
            continue
        if 'engine ready' in line and ' | ' in line:
            m = re.search(r'total (.+?)\s*(?:\||$)', line)
            nm = re.search(r'engine ready \| ([^|]+?)\s*\|', line)
            if m:
                events.append((ts, parse_dur(m.group(1)), nm.group(1).strip() if nm else ''))
            ep_start = ep_last = 0.0
            ep_pct = ep_eta = None
        elif re.search(r'INFO\s+loading weights \|', line):
            ep_start = ep_start or ts
            ep_last = ts
        elif re.search(r'INFO\s+loading weights \d', line):
            m = re.search(r'loading weights ([\d.]+)%.*ETA (.+?)\s*(?:\||$)', line)
            if m:
                ep_pct = float(m.group(1))
                ep_eta = parse_dur(m.group(2))
            ep_start = ep_start or ts
            ep_last = ts
    ep = (ep_start, ep_pct, ep_last, ep_eta) if ep_start else None
    return events, ep


def fmt_tokrate(x):
    """'809.3' | '1070' | '1.07k' -> cadena compacta de tok/s (soporta sufijo k)."""
    try:
        s = str(x).strip().lower().replace(',', '')
        mult = 1000.0 if s.endswith('k') else 1.0
        if s.endswith('k'):
            s = s[:-1]
        v = float(s) * mult
    except (TypeError, ValueError):
        return '?'
    if v >= 1000:
        return f'{v/1000:.1f}k'
    return f'{v:.0f}'


def fmt_tok(n):
    """987 / 48.2k / 1.03M (cifras de tokens en la consola, columna estrecha)."""
    n = int(n)
    if n >= 1_000_000:
        return f'{n/1_000_000:.2f}M'
    if n >= 1000:
        return f'{n/1000:.1f}k'
    return str(n)







def emit_loads(lines, ninfer, text):
    """LOAD*: estado por modelo + duracion de su ultima carga + swap en curso.

    STATE: loaded (residente) | loading (la API reporta carga en marcha) |
    unloaded. DUR/AGO salen del evento 'engine ready' atribuido al id que se
    quedo cargado. Si ningun id dice 'loading' pero el episodio de serve.log
    sigue vivo, el render pinta una linea generica "swap en curso" con pct/ETA.
    """
    states = ninfer.get('swap') or []
    events, ep = parse_ninfer_log(text)
    now = time.time()
    # atribuir por prefijo alfabetico: el ultimo evento de cada prefijo es la
    # ultima carga de su id (no depende de que el modelo este cargado AHORA,
    # asi sobrevive reinicios del daemon y swaps entre ambos)
    by_pref = {}
    for name, _v in states:
        by_pref.setdefault(alpha_prefix(name), []).append(name)
    for ev_ts, ev_dur, ev_name in events:
        cand = by_pref.get(alpha_prefix(ev_name))
        if cand and len(cand) == 1:
            _loads[cand[0]] = (ev_dur, ev_ts)
            _load_seen.pop(cand[0], None)
    if ep and events and ep[0] < events[-1][0]:
        ep = None
    lines.append(f'LOAD_COUNT:{len(states)}')
    for i, (name, val) in enumerate(states):
        if val in ('loaded', 'ready', 'running'):
            st = 'loaded'
        elif val in ('loading', 'starting', 'pending', 'warming', 'sync'):
            st = 'loading'
        else:
            st = 'unloaded'
        dur = ago = elap = ''
        if st == 'loading':
            # serve.log escribe con buffer: durante la carga puede no haber
            # lineas nuevas aun, asi que el cronometro lo lleva el daemon.
            t = _load_seen.setdefault(name, now)
            elap = f'{max(0.0, now - t):.0f}'
        else:
            _load_seen.pop(name, None)
        if name in _loads:
            d, ts = _loads[name]
            dur, ago = f'{d:.1f}', f'{max(0.0, now - ts):.0f}'
        lines.append(f'LOAD{i}_NAME:{name}')
        lines.append(f'LOAD{i}_STATE:{st}')
        lines.append(f'LOAD{i}_DUR:{dur}')
        lines.append(f'LOAD{i}_AGO:{ago}')
        lines.append(f'LOAD{i}_ELAP:{elap}')
    if ep and (now - ep[2]) < 120:
        _start, pct, last, eta = ep
        lines.append(f'LOAD_EP:{last:.0f}|{"" if pct is None else pct}|{"" if eta is None else f"{eta:.0f}"}')
    hist_save()


def gpu_hist(lines, intel, ninfer, rx480=None):
    """Empuja el histórico de uso GPU y añade las filas SPARK que lee el render."""
    gu = intel.get('gpu_usage') or {}
    hist_push('INTEL_GPU_BUSY', float(gu.get('gpu_busy', 0) or 0))
    hist_push('NINFER_GPU_UTIL', float(ninfer.get('gpu_util', 0) or 0))
    keys = ['INTEL_GPU_BUSY', 'NINFER_GPU_UTIL']
    if rx480 is not None:
        hist_push('RX480_GPU_UTIL', float(rx480.get('gpu_util', 0) or 0))
        keys.append('RX480_GPU_UTIL')
    for key in keys:
        lines.append(f'{key}_SPARK:{spark(key)}')
    hist_save()


def write_dat(lines):
    try:
        with open(DAT_FILE + '.tmp', 'w') as f:
            f.write('\n'.join(lines) + '\n')
        os.replace(DAT_FILE + '.tmp', DAT_FILE)
    except Exception:
        pass


def docker_status(name):
    try:
        r = subprocess.run(
            ['docker', 'inspect', name, '--format', '{{.State.Status}}|{{.State.Running}}'],
            capture_output=True, text=True, timeout=5
        )
        if r.returncode == 0 and r.stdout.strip():
            parts = r.stdout.strip().split('|')
            status = parts[0]
            running = parts[1].lower() == 'true' if len(parts) > 1 else False
            return running, status
    except Exception:
        pass
    return False, 'not-found'


def http_get_json(url, timeout=3, bearer=None):
    try:
        cmd = ['curl', '-s', '--max-time', str(timeout)]
        if bearer:
            # auth bearer: la API del contenedor asha-ninfer lo exige
            cmd += ['-H', 'Authorization: Bearer %s' % bearer]
        cmd.append(url)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 2)
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout.strip())
    except Exception:
        pass
    return None


def port_open(port, timeout=1, host='127.0.0.1'):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def read_intel_gpu_stats():
    p = None
    try:
        p = subprocess.Popen(
            ['intel_gpu_top', '-J', '-s', '1000'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
        )
        if p.stdout is None: return None
        buf = ''
        import time as _t
        deadline = _t.time() + 5
        while _t.time() < deadline:
            line = p.stdout.readline()
            if not line: break
            buf += line
            idx = buf.find('{')
            if idx == -1: continue
            depth = 0
            end = -1
            for i, c in enumerate(buf[idx:], idx):
                if c == '{': depth += 1
                elif c == '}': depth -= 1
                if depth == 0:
                    end = i + 1
                    break
            if end > 0:
                obj = json.loads(buf[idx:end])
                rc6 = obj.get('rc6', {}).get('value', 100)
                gpu_busy = max(0, 100 - rc6)
                power = obj.get('power', {})
                engines = obj.get('engines', {})
                render = engines.get('Render/3D', {}).get('busy', 0)
                compute = engines.get('Compute', {}).get('busy', 0)
                if compute == 0:
                    for k, v in engines.items():
                        if v.get('busy', 0) > 0 and k != 'Render/3D':
                            compute = max(compute, v['busy'])
                return {
                    'gpu_busy': round(gpu_busy, 1),
                    'gpu_power': round(power.get('GPU', 0), 2),
                    'pkg_power': round(power.get('Package', 0), 2),
                    'render': round(render, 1),
                    'compute': round(compute, 1),
                }
    except Exception:
        pass
    finally:
        if p:
            p.kill()
            p.wait()
    return None


def model_disk_size_mb(name, _cache={}):
    if name in _cache: return _cache[name]
    total = 0
    try:
        base = '/home/arkantu/produccion/openvino-models/.openvino-ir'
        mdir = os.path.join(base, name)
        if os.path.isdir(mdir):
            for root, _dirs, files in os.walk(mdir):
                for fn in files:
                    try: total += os.path.getsize(os.path.join(root, fn))
                    except OSError: pass
    except Exception: pass
    _cache[name] = total / (1024 * 1024)
    return _cache[name]


def read_v100_gpu_stats():
    """Lee VRAM/GPU del fichero que escribe get_v100_val.sh / v100_stats.sh."""
    try:
        p = subprocess.run(
            ['bash', '-c', 'cat /tmp/conky_v100.dat 2>/dev/null || echo ""'],
            capture_output=True, text=True, timeout=5
        )
        if p.returncode != 0 or not p.stdout.strip():
            return {}
        stats = {}
        for line in p.stdout.strip().splitlines():
            if ':' in line:
                k, v = line.split(':', 1)
                stats[k.strip()] = v.strip()
        return stats
    except Exception:
        return {}


def read_arc_gpu_stats():
    """Lee la iGPU Arc (driver Xe) del arc_gpu_daemon.py.

    intel_gpu_top NO soporta el driver xe ("Detected Xe device ... please use
    'gputop'"); arc_gpu_daemon lee /proc/<pid>/fdinfo (sin abrir el device) y
    atribuye por proceso (OVMS vs llama), escribiendo /tmp/conky_arc.dat.
    """
    try:
        with open('/tmp/conky_arc.dat') as f:
            data = {}
            for line in f.read().splitlines():
                if ':' in line:
                    k, v = line.split(':', 1)
                    data[k.strip()] = v.strip()
        data['gpu_busy'] = data.get('RNDR', '0')
        data['render'] = data.get('RNDR', '0')
        data['compute'] = data.get('COMPUTE', '0')
        # arc.dat no trae potencia (solo fdinfo): se deja a 0 salvo que el daemon
        # lo amplíe con act_freq; mantener el contrato de build_dat.
        data.setdefault('gpu_power', '0')
        data.setdefault('pkg_power', '0')
        data.setdefault('gpu_process_memory_mb', '0')
        return data
    except Exception:
        return None


def ninfer_status():
    """Estado del motor: contenedor docker `ninfer-volta` + puerto API."""
    running, status = docker_status(NINFER_CONTAINER)
    if running:
        alive = port_open(NINFER_PORT)
        return (alive, 'running' if alive else 'starting')
    return False, status


def proc_cpu_rss(comm):
    """(CPU %, RSS en MB) sumando los procesos con ese nombre exacto."""
    try:
        r = subprocess.run(['ps', '-C', comm, '-o', 'pcpu=,rss='],
                           capture_output=True, text=True, timeout=5)
        rows = [ln.split() for ln in (r.stdout or '').strip().splitlines() if ln.strip()]
        cpu = round(sum(float(x[0]) for x in rows), 1)
        rss = round(sum(int(x[1]) for x in rows) / 1024.0, 1)
        return cpu, rss
    except Exception:
        return 0.0, 0.0


def sys_mem_total_mb():
    try:
        with open('/proc/meminfo') as f:
            for line in f:
                if line.startswith('MemTotal:'):
                    return float(line.split()[1]) / 1024.0
    except Exception:
        pass
    return 0.0


def ninfer_cmdline():
    """argv del proceso ninfer-serve (artefacto servido y sus flags)."""
    try:
        pids = subprocess.run(['pgrep', '-x', NINFER_PROC], capture_output=True,
                              text=True, timeout=4).stdout.split()
        if pids:
            with open('/proc/%s/cmdline' % pids[0], 'rb') as f:
                return [a.decode('utf-8', 'replace') for a in f.read().split(b'\0') if a]
    except Exception:
        pass
    return []


def cmdline_flag(argv, flag):
    """Valor de un flag de argv ('--draft-tokens' -> '3')."""
    try:
        return argv[argv.index(flag) + 1]
    except (ValueError, IndexError):
        return ''


def model_artifact(argv):
    """Ruta del .ninfer servido (primer argumento .ninfer que no sea la ngram table)."""
    for a in argv[1:4]:
        if a.endswith('.ninfer') and 'ngram' not in a:
            return a
    return ''


def quant_from_artifact(path):
    """'.../Qwen4-35B-A3B-UD-Q4_K_M-ninfer-v3.ninfer' -> 'Q4_K_M'."""
    m = re.search(r'-(I?Q\d[A-Za-z0-9_]*)-', os.path.basename(path))
    return m.group(1) if m else ''


def parse_rate(s):
    """'66.6' | '1.07k' -> tok/s float."""
    try:
        s = str(s).strip().lower()
        v = float(s[:-1]) * 1000.0 if s.endswith('k') else float(s)
        return round(v, 1)
    except (TypeError, ValueError):
        return 0.0


def ninfer_metrics():
    """Series Prometheus utiles de ninfer-volta (prefijo ninfer_).

    /metrics de ninfer-volta no trae kv_cache_usage_ratio ni gauges de ritmo:
    el KV es el pool de contexto (live/capacity en bytes, etiquetados por
    domain="device") y el ritmo se deriva de la ultima linea `throughput |`
    del log cuando hay peticion en curso.
    """
    out = {}
    try:
        r = subprocess.run(['curl', '-s', '--max-time', '5', NINFER_API + '/metrics'],
                           capture_output=True, text=True, timeout=7)
        t = r.stdout or ''
    except Exception:
        return out

    def scalar(name):
        m = re.search(rf'^{re.escape(name)}\s+([0-9.eE+-]+)\s*$', t, re.M)
        return float(m.group(1)) if m else None

    def labeled(name, kind):
        m = re.search(
            rf'^{re.escape(name)}\{{[^}}]*domain="device"[^}}]*kind="{kind}"[^}}]*\}}\s+([0-9.eE+-]+)\s*$',
            t, re.M)
        return float(m.group(1)) if m else None

    out['running'] = scalar('ninfer_requests_running')
    out['waiting'] = scalar('ninfer_requests_waiting')
    out['max_context'] = scalar('ninfer_max_context_tokens')
    out['kv_live'] = labeled('ninfer_context_pool_bytes', 'live')
    out['kv_capacity'] = labeled('ninfer_context_pool_bytes', 'capacity')
    return out


def collect_ninfer():
    """Estado del motor ninfer-volta de la V100 (contenedor docker, :8090).

    Fuentes: `docker inspect` + puerto para estado, `ps` para CPU/RAM del
    proceso, /v1/models (OpenAI, sin bearer) para el modelo y max_model_len,
    /metrics (ninfer_*) para peticiones y ocupacion del pool KV, log de
    `docker logs` para el ritmo, y /tmp/conky_v100.dat (v100_stats.sh) para
    VRAM/util/temperatura de la GPU.
    """
    running, status = ninfer_status()
    out = {'running': running, 'status': status,
           'cpu': 0.0, 'mem_used': 0.0, 'mem_total': 0.0,
           'kv_cache_pct': 0.0, 'vram_used': 0.0, 'vram_total': 0.0,
           'gpu_util': 0.0, 'gpu_temp': 0.0,
           'model': '', 'quant': '', 'ctx': '', 'mtp': '', 'spec': '',
           'n_running': 0, 'n_waiting': 0, 'gen_tps': 0.0, 'pre_tps': 0.0,
           'swap': []}
    if not running:
        return out

    v100 = read_v100_gpu_stats()
    if v100:
        out['vram_used'] = float(v100.get('MEMUSED', 0)) / 1024.0
        out['vram_total'] = float(v100.get('MEMTOTAL', 32768)) / 1024.0
        out['gpu_util'] = float(v100.get('UTIL', 0))
        out['gpu_temp'] = float(v100.get('TEMP', 0))

    out['cpu'], out['mem_used'] = proc_cpu_rss(NINFER_PROC)
    out['mem_total'] = sys_mem_total_mb()

    argv = ninfer_cmdline()
    art = model_artifact(argv)
    out['quant'] = quant_from_artifact(art)
    if not out['quant'] and 'unbound' in os.path.basename(art).lower():
        out['quant'] = 'NVFP4'
    out['mtp'] = cmdline_flag(argv, '--draft-tokens')
    out['spec'] = cmdline_flag(argv, '--spec') or ('mtp' if out['mtp'] else '')

    # /v1/models: volta no trae status/meta (un unico modelo siempre cargado);
    # si el campo status existe se respeta como en el router de NInfer-all.
    cfg = http_get_json(NINFER_API + '/v1/models')
    data = (cfg or {}).get('data') or []
    any_status = any(isinstance(e, dict) and isinstance(e.get('status'), dict)
                     and (e.get('status') or {}).get('value') for e in data)
    chosen = None
    for entry in data:
        if not isinstance(entry, dict) or not entry.get('id'):
            continue
        if any_status:
            val = str((entry.get('status') or {}).get('value') or 'unloaded').lower()
        else:
            val = 'loaded'
        out['swap'].append((entry['id'], val))
        if val in ('loaded', 'ready', 'running') and chosen is None:
            chosen = entry
    if chosen is None and data and isinstance(data[0], dict):
        chosen = data[0]   # idle: se sigue pintando el modelo servido
    if chosen is not None:
        out['model'] = chosen.get('id', '')
        meta = chosen.get('meta') or {}
        out['ctx'] = str(meta.get('n_ctx') or chosen.get('context_length')
                         or chosen.get('max_model_len') or '')

    # /metrics (ninfer_*): peticiones y pool KV (live/capacity)
    m = ninfer_metrics()
    if m.get('kv_capacity'):
        out['kv_cache_pct'] = (m.get('kv_live') or 0.0) / m['kv_capacity'] * 100.0
    if m.get('running') is not None:
        out['n_running'] = int(m['running'])
    if m.get('waiting') is not None:
        out['n_waiting'] = int(m['waiting'])
    if not out['ctx'] and m.get('max_context'):
        out['ctx'] = str(int(m['max_context']))

    # ritmo: no hay gauges de tok/s en /metrics; se lee la ultima linea
    # `throughput |` del log solo mientras hay peticion en curso (en idle el
    # valor seria de la ultima peticion).
    if out['n_running']:
        text = read_ninfer_log()
        for raw in reversed(text.splitlines()):
            if 'throughput |' in raw:
                mm = re.search(r'prefill ([\d.]+k?) tok/s', raw)
                if mm:
                    out['pre_tps'] = parse_rate(mm.group(1))
                mm = re.search(r'decode ([\d.]+k?) tok/s', raw)
                if mm:
                    out['gen_tps'] = parse_rate(mm.group(1))
                break
    return out


def collect_intel():
    running, status = docker_status('ia-gpu-intel-openvino')
    if not running:
        return {'running': False, 'status': status, 'models': [], 'gpu': {}, 'gpu_usage': None, 'swap': []}
    ready = port_open(INTEL_PORT)
    config = http_get_json(f'http://127.0.0.1:{INTEL_PORT}/v1/config')
    loaded_models = []
    all_models = []
    if isinstance(config, dict):
        for name in config:
            entry = {'name': name, 'type': 'embeddings' if ('embed' in name.lower() or 'minilm' in name.lower()) else 'llm', 'loaded': True, 'size_mb': model_disk_size_mb(name)}
            all_models.append(entry)
            loaded_models.append(entry)
    # La iGPU Arc usa el driver xe: intel_gpu_top NO lo soporta. arc_gpu_daemon
    # lee fdinfo (sin abrir el device) y atribuye por proceso.
    arc = read_arc_gpu_stats()
    gpu = {'device': 'Intel Arc'} if arc is not None else {}
    if arc is not None:
        gpu['gpu_process_memory_mb'] = float(arc.get('GTT', '0')) * 1024
    return {'running': True, 'status': status, 'health': 'ready' if ready else 'starting',
            'models': all_models, 'loaded_models': loaded_models,
            'gpu': gpu, 'gpu_usage': arc,
            'swap': [(m['name'], 1) for m in loaded_models]}


def http_get_metrics(url, prefix='llamacpp:', bearer=None, timeout=5):
    """Parsea /metrics Prometheus -> dict 'nombre:completo' -> ultimo valor.

    Se queda solo con las series cuyo nombre empieza por `prefix` y descarta
    los sufijos de histograma (_bucket/_sum/_count). Para gauges vale la ultima
    muestra; los counter (_total) los usa quien necesite calcular deltas.
    """
    cmd = ['curl', '-s', '--max-time', str(timeout)]
    if bearer:
        cmd += ['-H', 'Authorization: Bearer %s' % bearer]
    cmd.append(url)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 2)
        if r.returncode != 0:
            return {}
    except Exception:
        return {}
    out = {}
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if '{' in line:
            name, _, rest = line.partition('{')
            val = rest.rsplit('}', 1)[-1].strip()
        else:
            bits = line.split()
            if len(bits) < 2:
                continue
            name, val = bits[0], bits[1]
        if not name.startswith(prefix):
            continue
        if any(name.endswith(sfx) for sfx in ('_bucket', '_sum', '_count')):
            continue
        try:
            out[name] = float(val)
        except ValueError:
            continue
    return out


def read_rx480_gpu_stats():
    out = {}
    try:
        with open(RX480_DAT) as f:
            for line in f:
                if ':' in line:
                    k, v = line.rstrip('\n').split(':', 1)
                    out[k] = v
    except Exception:
        pass
    return out


def collect_rx480():
    """Estado de llama.cpp Vulkan (Qwen3-4B) en la RX 480, :8081."""
    out = {'running': False, 'status': 'stopped', 'model': '', 'quant': 'fp16',
           'ctx': '', 'gpu_util': 0.0, 'gpu_temp': 0.0, 'gpu_pwr': 0.0,
           'vram_used': 0.0, 'vram_total': 0.0, 'vram_pct': 0.0,
           'freq': 0, 'freqmax': 0, 'link': '', 'state': ''}
    try:
        r = subprocess.run(['systemctl', 'is-active', RX480_UNIT],
                           capture_output=True, text=True, timeout=3)
        status = (r.stdout or '').strip() or 'unknown'
    except Exception:
        status = 'unknown'
    alive = port_open(RX480_LLAMA_PORT)
    out['status'] = 'running' if alive else status
    out['running'] = alive

    st = read_rx480_gpu_stats()
    out['state'] = st.get('STATE', '')
    out['link'] = st.get('LINK', '')
    def num(key):
        try:
            return float(str(st.get(key, '0')).strip() or 0)
        except ValueError:
            return 0.0
    out['gpu_util'] = num('UTIL')
    out['gpu_temp'] = num('TEMP')
    out['gpu_pwr'] = num('POWER')
    out['vram_used'] = num('VRAMUSED')
    out['vram_total'] = num('VRAMTOTAL')
    out['vram_pct'] = num('VRAMPCT')
    out['freq'] = int(num('FREQ'))
    out['freqmax'] = int(num('FREQMAX'))

    if alive:
        cfg = http_get_json(f'http://127.0.0.1:{RX480_LLAMA_PORT}/v1/models',
                            timeout=2, bearer=RX480_LLAMA_KEY)
        data = (cfg or {}).get('data') or []
        if data and isinstance(data[0], dict):
            out['model'] = data[0].get('id', '') or out['model']
    if not out['model']:
        out['model'] = 'sd-xl-turbo-fp16'
    return out


def collect_localmaxxer():
    """LocalMaxxer (motor lmx-engine en la RX 480): proceso vivo + descarga activa.

    El engine no expone API HTTP (habla por stdio con la app), así que el
    estado sale del proceso y del json del downloader: ficheros completados
    vs. esperados y presencia de .part.
    """
    out = {'running': False, 'model': '', 'variant': '', 'state': 'inactivo',
           'file_done': 0, 'file_total': 0}
    try:
        r = subprocess.run(['pgrep', '-f', 'lmx-engine serve'],
                           capture_output=True, text=True, timeout=3)
        out['running'] = bool((r.stdout or '').strip())
    except Exception:
        pass
    try:
        import glob
        for jf in sorted(glob.glob(os.path.join(LMX_DL_DIR, '*.json'))):
            j = json.load(open(jf))
            out['model'] = j.get('model', '')
            out['variant'] = j.get('variant', '')
            d = j.get('dir', '')
            files = j.get('files') or []
            out['file_total'] = len(files)
            done = 0
            part = False
            for f in files:
                name = f.get('name', '')
                if not name:
                    continue
                if os.path.exists(os.path.join(d, name + '.part')):
                    part = True
                elif os.path.exists(os.path.join(d, name)):
                    done += 1
            out['file_done'] = done
            if part:
                out['state'] = 'descargando'
            elif out['file_total'] and done == out['file_total']:
                out['state'] = 'listo'
            break
    except Exception:
        pass
    if not out['model']:
        out['state'] = 'inactivo'
    return out


def read_route_json():
    """Plan de motores de NeuralSplice (route.json): id -> url/modelo/familia."""
    try:
        with open(NS_ROUTE_FILE) as f:
            d = json.load(f)
        return d.get('engines') or {}
    except Exception:
        return {}


def read_ns_logs():
    """Ultimas lineas de los logs del door y del auto-router (docker logs)."""
    out = {'door': '', 'auto': ''}
    for key, cont in (('door', NS_DOOR_CONTAINER), ('auto', NS_AUTO_CONTAINER)):
        try:
            r = subprocess.run(['docker', 'logs', '--tail', '400', cont],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, timeout=8)
            out[key] = (r.stdout or '')[-131072:]
        except Exception:
            pass
    return out


def parse_door_routes(text, maxn=6):
    """Rutas del door: (ts, model, engine, status, wall_s, ttft_s, ctoks, dtok).

    Linea: '2026-12-27T18:26:08 POST /v1/chat/completions model=X engine=Y
    status=200 wall_us=N ttft_us=N ctoks=N chunks=N dtok=N hit=N'. Solo POST
    con status 200 (las 404 de sondeo y los GET se ignoran).
    """
    routes = []
    for line in text.splitlines():
        if ' POST /v1/chat/completions ' not in line or 'status=200' not in line:
            continue
        def num(k):
            m = re.search(k + r'=([-0-9.]+)', line)
            return float(m.group(1)) if m else 0.0
        m = re.search(r'^(\S+T\d{2}:\d{2}:\d{2})', line)
        ts = m.group(1) if m else ''
        mm = re.search(r'model=(\S+)', line)
        me = re.search(r'engine=(\S+)', line)
        routes.append({
            'ts': ts, 'model': mm.group(1) if mm else '?',
            'engine': me.group(1) if me else '?',
            'wall': num('wall_us') / 1e6, 'ttft': num('ttft_us') / 1e6,
            'ctoks': int(num('ctoks')), 'dtok': num('dtok'),
        })
    return routes[-maxn:]


def parse_auto_routes(text, maxn=4):
    """Decisiones del auto-router: (dur_s, destino, modelo, pt, load).

    Linea: '[auto] 15.44s model=auto -> v100 (qwen4-35b-a3b) tools pt=62522
    mt=256 load=2 (queued)'.
    """
    out = []
    for line in text.splitlines():
        m = re.search(r'\[auto\] ([\d.]+)s model=\S+ -> (\S+) \((\S+)\).*pt=(\d+).*load=(\d+)', line)
        if m:
            out.append({'dur': float(m.group(1)), 'node': m.group(2),
                        'model': m.group(3), 'pt': int(m.group(4)),
                        'load': int(m.group(5))})
    return out[-maxn:]


def probe_prefill():
    """Sondea las 3 tarjetas y mide tok/s de prefill.

    Peticion no-stream con max_tokens=1: el wall total es practicamente el
    tiempo de prefill (1 token de decode es despreciable). prefill_tps =
    tokens del prompt / wall. Se ejecuta como mucho cada PREFILL_INTERVAL s;
    entre sondeos se reutiliza la ultima medida.
    """
    global _prefill_last
    now = time.time()
    if now - _prefill_last < PREFILL_INTERVAL:
        return dict(_prefill_val)
    _prefill_last = now
    import urllib.request, random, string
    # Prefijo aleatorio: fuerza prefill real (llama.cpp reutiliza la caché de
    # prompt por slot si el prompt es idéntico entre sondeos).
    prompt = ''.join(random.choices(string.ascii_letters, k=8)) + ' ' + PREFILL_PROMPT
    ntok = max(1, len(prompt.split()))
    for name, url, model, key in PREFILL_ENGINES:
        try:
            payload = json.dumps({'model': model,
                                  'messages': [{'role': 'user', 'content': prompt}],
                                  'max_tokens': 1, 'stream': True}).encode()
            req = urllib.request.Request(url, data=payload,
                                         headers={'Content-Type': 'application/json'})
            if key:
                req.add_header('Authorization', 'Bearer ' + key)
            t0 = time.time()
            with urllib.request.urlopen(req, timeout=60) as r:
                # Leer hasta el final del stream: con max_tokens=1 el wall
                # total es practicamente el tiempo de prefill (OVMS se cuelga
                # en no-stream, pero el stream responde).
                while True:
                    chunk = r.readline()
                    if not chunk or b'[DONE]' in chunk:
                        break
            wall = time.time() - t0
            _prefill_val[name] = round(ntok / wall, 1) if wall > 0 else 0.0
        except Exception:
            _prefill_val[name] = 0.0
    return dict(_prefill_val)


def ns_short_model(m):
    """Id de modelo a forma corta (cabe en 48 cols en la consola)."""
    table = {'qwen4-35b-a3b': 'qwen4', 'qwen3-4b-rx480': 'qwen3-4b',
             'lfm2.5-350m-rx480': 'lfm2.5', 'Qwen3-4B-64k-int4-ov': 'qwen3-4b-ov',
             'qwen3-embedding-0.6b-int4-ov': 'embed'}
    return table.get(m, m if len(m) <= 12 else m[:11] + '…')


def ns_node_of(eid):
    """'engine-127.0.0.1-8090' -> 'v100:8090' (nodo por puerto)."""
    m = re.search(r'-(\d+)$', eid)
    port = m.group(1) if m else '?'
    node = {'8090': 'v100', '18082': 'rx480', '8083': 'rx480', '8006': 'arc',
            '8012': 'npu'}.get(port, eid.split('-')[0])
    return f'{node}:{port}'


def emit_neuralsplice(lines, engines, routes, auto_routes, prefill):
    """Filas NS_* de la consola de enrutamiento + monitor de prefill."""
    lines.append(f'NS_ENGINES:{len(engines)}')
    for i, (eid, e) in enumerate(sorted(engines.items())):
        port = int(re.sub(r'.*:(\d+)$', r'\1', e.get('url', '')) or 0)
        host = re.sub(r'^https?://([^:/]+).*$', r'\1', e.get('url', '')) or '127.0.0.1'
        lines.append(f'NS_E{i}_ID:{eid}')
        lines.append(f'NS_E{i}_MODEL:{e.get("model", "")}')
        lines.append(f'NS_E{i}_PORT:{port}')
        lines.append(f'NS_E{i}_UP:{1 if port_open(port, host=host) else 0}')
    lines.append(f'NS_ROUTES:{len(routes)}')
    for i, r in enumerate(routes):
        lines.append(f'NS_R{i}_L:{ns_short_model(r["model"])}->{ns_node_of(r["engine"])} · {r["wall"]:.1f}s · '
                     f'ttft {r["ttft"]:.2f}s · {r["dtok"]:.0f} tok/s · '
                     f'{r["ctoks"]} tok [{r["ts"][11:16] if r["ts"] else "?"}]')
    lines.append(f'NS_AUTO:{len(auto_routes)}')
    for i, a in enumerate(auto_routes):
        lines.append(f'NS_A{i}_L:auto->{a["node"]} ({ns_short_model(a["model"])}) · pt {fmt_tok(a["pt"])} · '
                     f'load {a["load"]} · {a["dur"]:.1f}s')
    for name in ('V100', 'Arc', 'RX480'):
        v = prefill.get(name, 0.0)
        hist_push(f'PF_{name}', v / 10.0)  # escala 0-1000 tok/s -> 0-100
        lines.append(f'PF_{name}:{v:.0f}')
        lines.append(f'PF_{name}_SPARK:{spark("PF_" + name)}')
    hist_save()


def build_dat(intel, ninfer, rx480=None, lmx=None):
    lines = []
    lines.append(f"INTEL_RUNNING:{1 if intel['running'] else 0}")
    lines.append(f"INTEL_STATUS:{intel['status']}")
    if intel['running']:
        lines.append(f"INTEL_HEALTH:{intel.get('health', '?')}")
        gpu = intel.get('gpu', {})
        lines.append(f"INTEL_GPU_NAME:{gpu.get('device', 'Intel Arc')}")
        lines.append(f"INTEL_GPU_MEM:{gpu.get('gpu_process_memory_mb', 0):.0f}")
        loaded = intel.get('loaded_models', [])
        lines.append(f"INTEL_NUM_LOADED:{len(loaded)}")
        for i, m in enumerate(loaded):
            lines.append(f"INTEL_M{i}_NAME:{m['name']}")
            lines.append(f"INTEL_M{i}_TYPE:{m['type']}")
            lines.append(f"INTEL_M{i}_SIZE:{m['size_mb']:.0f}")
        unloaded = [m for m in intel.get('models', []) if not m['loaded']]
        lines.append(f"INTEL_NUM_AVAIL:{len(unloaded)}")
        for i, a in enumerate(unloaded[:4]):
            lines.append(f"INTEL_A{i}_NAME:{a['name']}")
            lines.append(f"INTEL_A{i}_TYPE:{a['type']}")
        gu = intel.get('gpu_usage')
        if gu:
            lines.append(f"INTEL_GPU_BUSY:{gu['gpu_busy']}")
            lines.append(f"INTEL_GPU_PWR:{gu['gpu_power']}")
            lines.append(f"INTEL_PKG_PWR:{gu['pkg_power']}")
            lines.append(f"INTEL_RENDER:{gu['render']}")
            lines.append(f"INTEL_COMPUTE:{gu['compute']}")
        else:
            lines.extend(["INTEL_GPU_BUSY:0", "INTEL_GPU_PWR:0", "INTEL_PKG_PWR:0", "INTEL_RENDER:0", "INTEL_COMPUTE:0"])

    lines.append(f"NINFER_RUNNING:{1 if ninfer['running'] else 0}")
    lines.append(f"NINFER_STATUS:{ninfer['status']}")
    lines.append(f"NINFER_CPU:{ninfer['cpu']}")
    lines.append(f"NINFER_MEM_USED:{ninfer['mem_used']}")
    lines.append(f"NINFER_MEM_TOTAL:{ninfer['mem_total']}")
    lines.append(f"NINFER_KV_CACHE_PCT:{ninfer.get('kv_cache_pct', 0):.0f}")
    lines.append(f"NINFER_MTP:{ninfer.get('mtp', '')}")
    lines.append(f"NINFER_SPEC:{ninfer.get('spec', '')}")
    lines.append(f"NINFER_RUNNING_REQ:{ninfer.get('n_running', 0)}")
    lines.append(f"NINFER_WAIT_REQ:{ninfer.get('n_waiting', 0)}")
    lines.append(f"NINFER_GEN_TPS:{ninfer.get('gen_tps', 0)}")
    lines.append(f"NINFER_PRE_TPS:{ninfer.get('pre_tps', 0)}")
    lines.append(f"NINFER_VRAM_USED:{ninfer.get('vram_used', 0):.0f}")
    lines.append(f"NINFER_VRAM_TOTAL:{ninfer.get('vram_total', 0):.0f}")
    lines.append(f"NINFER_MODEL:{ninfer.get('model', '')}")
    lines.append(f"NINFER_QUANT:{ninfer.get('quant', '')}")
    lines.append(f"NINFER_CTX:{ninfer.get('ctx', '')}")
    lines.append(f"NINFER_GPU_UTIL:{ninfer.get('gpu_util', 0)}")
    lines.append(f"NINFER_GPU_TEMP:{ninfer.get('gpu_temp', 0)}")

    if rx480 is not None:
        lines.append(f"RX480_RUNNING:{1 if rx480['running'] else 0}")
        lines.append(f"RX480_STATUS:{rx480.get('status', 'unknown')}")
        lines.append(f"RX480_MODEL:{rx480.get('model', '')}")
        lines.append(f"RX480_QUANT:{rx480.get('quant', '')}")
        lines.append(f"RX480_CTX:{rx480.get('ctx', '')}")
        lines.append(f"RX480_GPU_UTIL:{rx480.get('gpu_util', 0)}")
        lines.append(f"RX480_GPU_TEMP:{rx480.get('gpu_temp', 0)}")
        lines.append(f"RX480_GPU_PWR:{rx480.get('gpu_pwr', 0)}")
        lines.append(f"RX480_VRAM_USED:{rx480.get('vram_used', 0):.0f}")
        lines.append(f"RX480_VRAM_TOTAL:{rx480.get('vram_total', 0):.0f}")
        lines.append(f"RX480_VRAM_PCT:{rx480.get('vram_pct', 0):.0f}")
        lines.append(f"RX480_FREQ:{rx480.get('freq', 0)}")
        lines.append(f"RX480_FREQMAX:{rx480.get('freqmax', 0)}")
        lines.append(f"RX480_LINK:{rx480.get('link', '')}")
        lines.append(f"RX480_STATE:{rx480.get('state', '')}")

    if lmx is not None:
        lines.append(f"LMX_RUNNING:{1 if lmx['running'] else 0}")
        lines.append(f"LMX_MODEL:{lmx.get('model', '')}")
        lines.append(f"LMX_VARIANT:{lmx.get('variant', '')}")
        lines.append(f"LMX_STATE:{lmx.get('state', 'inactivo')}")
        lines.append(f"LMX_FILE_DONE:{lmx.get('file_done', 0)}")
        lines.append(f"LMX_FILE_TOTAL:{lmx.get('file_total', 0)}")

    gpu_hist(lines, intel, ninfer, rx480)
    text = read_ninfer_log()
    emit_loads(lines, ninfer, text)
    # Consola de enrutamiento NeuralSplice + monitor de prefill (sustituye a
    # la antigua consola ninfer-volta).
    try:
        engines = read_route_json()
        logs = read_ns_logs()
        routes = parse_door_routes(logs['door'])
        auto_routes = parse_auto_routes(logs['auto'])
        prefill = probe_prefill()
        emit_neuralsplice(lines, engines, routes, auto_routes, prefill)
    except Exception as e:
        lines.append(f'NS_ERROR:{e}')

    write_dat(lines)


def main():
    hist_load()
    while True:
        try:
            intel = collect_intel()
            ninfer = collect_ninfer()
            rx480 = collect_rx480()
            lmx = collect_localmaxxer()
            build_dat(intel, ninfer, rx480, lmx)
        except Exception as e:
            print(f"Error in loop: {e}")
            time.sleep(1)
        time.sleep(INTERVAL)


if __name__ == '__main__':
    main()
