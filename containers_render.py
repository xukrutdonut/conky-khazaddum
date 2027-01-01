#!/usr/bin/env python3
"""Render para Conky: estado de los motores de inferencia locales
(OVMS en la iGPU Intel Arc + NInfer en la V100)."""
import os
import re
import time

DAT_FILE = '/tmp/conky_containers.dat'
HELPER_DIR = os.path.expanduser('~/.config/conky/state')


def helper(name):
    """Ruta persistente del helper (sobrevive reboots; /tmp no)."""
    return os.path.join(HELPER_DIR, name)


def write_helper(name, key):
    """Crea un script helper que extrae un valor del .dat para execgraph/execbar.

    Se reescribe SOLO si cambia el contenido y de forma atómica: Conky ejecuta
    estos scripts cada ciclo y reescribirlos siempre provocaba carreras
    ("Text file busy", "s.dat: not found" en el log de conky).
    """
    os.makedirs(HELPER_DIR, exist_ok=True)
    path = helper(name)
    content = (
        "#!/bin/sh\n"
        f"awk -F: '$1==\"{key}\" {{print $2; exit}}' {DAT_FILE}\n"
    )
    try:
        with open(path) as f:
            if f.read() == content:
                return path
    except OSError:
        pass
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        f.write(content)
    os.chmod(tmp, 0o755)
    os.replace(tmp, path)
    return path


def bar(path, h=6):
    """Barra instantánea del valor que devuelve el helper."""
    return f"${{execbar {h},344 {path}}}"


def gpu_panel(data, key, label, extra=''):
    """Barra instantánea + histórico en UNA sola fila, color fijo.

    Sin umbrales de color rojo/amarillo ni etiqueta % extra: el usuario pidió
    una única gráfica de uso limpia (2026-11-15). El histórico son 46 columnas
    (15 min) que mantiene el daemon en /tmp/conky_gpu_hist.json, así que no se
    vacía al reiniciar Conky como el buffer interno de execgraph.
    """
    path = write_helper(f'conky_{key.lower()}.sh', key)
    val = data.get(key, '0')
    lines = [f"${{color1}}{label} ${{color2}}{val}%${{color}}{extra}"]
    lines.append(f"${{color2}}{bar(path, 8)}${{color}}")
    row = data.get(key + '_SPARK', '')
    lines.append(f"${{color2}}{row}${{color}}" if row else '${color}sin histórico')
    return lines


def fmt_tok(n):
    """Tokens abreviados: 987 / 48.2k / 1.03M."""
    n = int(n)
    if n >= 1_000_000:
        return f"{n/1_000_000:.2f}M"
    if n >= 1000:
        return f"{n/1000:.1f}k"
    return str(n)


def fmt_dur(sec):
    sec = int(float(sec))
    if sec >= 90:
        return f'{sec // 60}m {sec % 60:02d}s'
    return f'{sec}s'


def models_load_state(data):
    """Lista de modelos de ninfer no cargados (debajo del modelo activo en estado).
    Solo los que estan descargados o cargando/swap en curso; el modelo cargado ya
    se muestra como '▶ modelo' en la cabecera del estado."""
    try:
        n = int(data.get('LOAD_COUNT', '0') or 0)
    except ValueError:
        n = 0
    if not n:
        return
    any_loading = False
    for i in range(n):
        name = data.get(f'LOAD{i}_NAME', '?')
        st = data.get(f'LOAD{i}_STATE', 'unloaded')
        dur = data.get(f'LOAD{i}_DUR', '')
        ago = data.get(f'LOAD{i}_AGO', '')
        elap = data.get(f'LOAD{i}_ELAP', '')
        if st == 'loaded':
            continue  # el activo ya esta en ▶ modelo
        if st == 'loading':
            extra = f" {fmt_age(elap)}…" if elap else "…"
            tag = f"${{color5}}CARGANDO{extra}${{color}}"
            any_loading = True
        else:
            tag = "${color}descargado${color}"
        line = f"   {name:<18}{tag}"
        if dur:
            line += f"${{color1}} · última carga:${{color}} ${{color2}}{fmt_dur(dur)}${{color}}"
            if ago:
                line += f" ${{color1}}({fmt_age(ago)})${{color}}"
        print(line)
    ep = data.get('LOAD_EP', '')
    if ep and not any_loading:
        parts = ep.split('|')
        try:
            alive = (time.time() - float(parts[0])) < 120
        except (ValueError, IndexError):
            alive = False
        if alive:
            bits = []
            if len(parts) > 1 and parts[1]:
                bits.append(f"{float(parts[1]):.0f}%")
            if len(parts) > 2 and parts[2]:
                bits.append(f"ETA {fmt_dur(parts[2])}")
            print(f"   ${{color5}}swap en curso${{color}} · ${{color1}}{' · '.join(bits)}${{color}}")


def fmt_age(sec):
    sec = int(sec)
    if sec < 0:
        return '-'
    if sec < 60:
        return f'{sec}s'
    if sec < 3600:
        return f'{sec//60}m'
    return f'{sec//3600}h{(sec%3600)//60:02d}'


def ns_short_model(m):
    """Id de modelo a forma corta para la consola (cabe en 48 cols)."""
    table = {'qwen4-35b-a3b': 'qwen4', 'qwen3-4b-rx480': 'qwen3-4b',
             'lfm2.5-350m-rx480': 'lfm2.5', 'Qwen3-4B-64k-int4-ov': 'qwen3-4b-ov',
             'qwen3-embedding-0.6b-int4-ov': 'embed'}
    return table.get(m, m if len(m) <= 12 else m[:11] + '…')


def ns_short_engine(eid):
    """'engine-127.0.0.1-8090' -> 'v100:8090' (nodo por puerto + puerto)."""
    m = re.search(r'-(\d+)$', eid)
    port = m.group(1) if m else '?'
    node = {'8090': 'v100', '18082': 'rx480', '8083': 'rx480', '8006': 'arc',
            '8012': 'npu'}.get(port, eid.split('-')[0])
    return f'{node}:{port}'


def ns_console_section(data):
    """Consola de enrutamiento NeuralSplice: motores del plan, ultimas rutas
    del door, decisiones del auto-router y prefill de las 3 tarjetas."""
    print()
    print("${color4}── NeuralSplice · enrutamiento ──${color}")
    try:
        n_eng = int(data.get('NS_ENGINES', '0') or 0)
    except ValueError:
        n_eng = 0
    if n_eng:
        for i in range(n_eng):
            eid = data.get(f'NS_E{i}_ID', '?')
            model = data.get(f'NS_E{i}_MODEL', '?')
            port = data.get(f'NS_E{i}_PORT', '?')
            up = data.get(f'NS_E{i}_UP', '0') == '1'
            mark = '${color2}▶${color}' if up else '${color3}·${color}'
            st = '${color2}up${color}' if up else '${color3}down${color}'
            print(f"   {mark} {ns_short_model(model):<12} {port:>5}  {st}")
    try:
        n_r = int(data.get('NS_ROUTES', '0') or 0)
    except ValueError:
        n_r = 0
    if n_r:
        print("${color1}rutas (door):${color}")
        for i in range(max(0, n_r - 3), n_r):
            txt = data.get(f'NS_R{i}_L', '')
            if txt:
                print(f"   ${{color2}}{txt}${{color}}")
    try:
        n_a = int(data.get('NS_AUTO', '0') or 0)
    except ValueError:
        n_a = 0
    if n_a:
        print("${color1}auto-router:${color}")
        for i in range(max(0, n_a - 2), n_a):
            txt = data.get(f'NS_A{i}_L', '')
            if txt:
                print(f"   ${{color5}}{txt}${{color}}")
    pf = []
    for name in ('V100', 'Arc', 'RX480'):
        v = data.get(f'PF_{name}', '0')
        pf.append(f'{name} {v}')
    print(f"${{color1}}Prefill t/s:${{color}} ${{color2}}{' · '.join(pf)}${{color}}")


def render():
    # Helpers siempre presentes: si faltan, Conky falla al evaluar execgraph
    write_helper('conky_intel_gpu_busy.sh', 'INTEL_GPU_BUSY')
    write_helper('conky_ninfer_cpu.sh', 'NINFER_CPU')
    write_helper('conky_ninfer_mem_used.sh', 'NINFER_MEM_USED')

    if not os.path.exists(DAT_FILE):
        print("${color4}${alignc}IA GPU${color}")
        print("${color1}${alignc}Esperando datos...${color}")
        return

    data = {}
    with open(DAT_FILE) as f:
        for line in f:
            line = line.rstrip('\n')
            if not line or ':' not in line:
                continue
            # NO rstrip completo: los espacios de los carriles SWAP*_ROW son
            # padding izquierdo (modelo no residente al inicio de la ventana)
            # y perderlos correría el tramo pintado hacia la izquierda.
            k, v = line.split(':', 1)
            data[k] = v

    print("${color4}${alignc}IA GPU CONTAINERS${color}")
    print("${hr 1}")

    # ══════════ Intel — OpenVINO ══════════
    running = data.get('INTEL_RUNNING', '0') == '1'
    print("${color4}── Intel Arc — OpenVINO GenAI ──${color}")
    if not running:
        print(f"${{color3}}Estado: {data.get('INTEL_STATUS', 'unknown')}${{color}}")
        print("${color1}:8006${color}  ${color3}DETENIDO${color}")
    else:
        health = data.get('INTEL_HEALTH', '?')
        n_load = int(data.get('INTEL_NUM_LOADED', '0'))
        n_avail = int(data.get('INTEL_NUM_AVAIL', '0'))
        hc = 'color2' if health == 'ready' else 'color5'
        print(f"${{color1}}Estado: ${{{hc}}}{health}${{color}}  ${{color1}}:8006${{color}}")
        total_mb = sum(int(float(data.get(f'INTEL_M{i}_SIZE', '0'))) for i in range(n_load))
        print(f"${{color1}}Peso: ${{color2}}{total_mb/1024:.1f} GB${{color}}  ${{color1}}Modelos: ${{color2}}{n_load}${{color}}")
        if n_load:
            for i in range(n_load):
                name = data.get(f'INTEL_M{i}_NAME', '?')
                mtype = data.get(f'INTEL_M{i}_TYPE', '?')
                size = int(float(data.get(f'INTEL_M{i}_SIZE', '0')))
                short = name if len(name) <= 30 else name[:27] + '...'
                print(f"${{color2}}▶ {short}${{color}} ${{color1}}({mtype}, {size} MB)${{color}}")
        else:
            print("${color5}(Sin modelos cargados)${color}")
        pwr = float(data.get('INTEL_GPU_PWR', '0') or 0)
        for line in gpu_panel(data, 'INTEL_GPU_BUSY', 'Uso GPU OVMS:',
                              f" · Pwr {pwr:.0f} W" if pwr > 0 else ''):
            print(line)
        if n_avail:
            names = []
            for i in range(min(n_avail, 4)):
                a = data.get(f'INTEL_A{i}_NAME', '')
                if a:
                    names.append(a if len(a) <= 20 else a[:17] + '...')
            if names:
                print(f"${{color1}}Disponibles: ${{color}}{', '.join(names)}${{color}}")

    # ══════════ NInfer — V100 :8090 ══════════
    print()
    print("${color4}── ninfer-volta — NVIDIA V100 ──${color}")
    running = data.get('NINFER_RUNNING', '0') == '1'
    if not running:
        print(f"${{color3}}Estado: {data.get('NINFER_STATUS', 'unknown')}${{color}}")
        print("${color1}:8090${color}  ${color3}DETENIDO${color}")
    else:
        cpu = float(data.get('NINFER_CPU', '0') or 0)
        mem_u = float(data.get('NINFER_MEM_USED', '0') or 0)
        mem_t = float(data.get('NINFER_MEM_TOTAL', '0') or 0)
        kv_cache = float(data.get('NINFER_KV_CACHE_PCT', '0') or 0)
        total_vram = float(data.get('NINFER_VRAM_TOTAL', '0') or 0)
        used_vram = float(data.get('NINFER_VRAM_USED', '0') or 0)
        n_run = int(float(data.get('NINFER_RUNNING_REQ', '0') or 0))
        n_wait = int(float(data.get('NINFER_WAIT_REQ', '0') or 0))
        gen_tps = float(data.get('NINFER_GEN_TPS', '0') or 0)
        gpu_temp = int(float(data.get('NINFER_GPU_TEMP', '0') or 0))

        print(f"${{color1}}Estado: ${{color2}}running${{color}}  ${{color1}}:8090${{color}}")

        # Modelo residente: solo se pinta lo que la API/flags confirman
        model = data.get('NINFER_MODEL', '?')
        short = model if len(model) <= 26 else model[:23] + '...'
        bits = []
        quant = data.get('NINFER_QUANT', '')
        ctx = data.get('NINFER_CTX', '')
        mtp = data.get('NINFER_MTP', '')
        spec = data.get('NINFER_SPEC', '')
        if quant:
            bits.append(quant)
        if ctx:
            if ctx.isdigit() and int(ctx) >= 1_000_000:
                bits.append(f'ctx {int(ctx)/1048576:g}M')
            elif ctx.isdigit() and int(ctx) >= 100_000 and int(ctx) % 1000 == 0:
                bits.append(f'ctx {int(ctx)//1000}k')
            else:
                bits.append(f'ctx {ctx}')
        if spec:
            bits.append(f'{spec} {mtp}'.strip())
        elif mtp:
            bits.append(f'mtp {mtp}')
        suffix = f"({', '.join(bits)})" if bits else ''
        print(f"${{color2}}▶ {short}${{color}} ${{color1}}{suffix}${{color}}")
        models_load_state(data)
        print(f"${{color1}}CPU: ${{color2}}{cpu}%${{color}}  "
              f"${{color1}}RAM: ${{color2}}{mem_u/1024:.1f}/{mem_t/1024:.1f} GB${{color}}")

        # Actividad (gauges de /metrics) + VRAM de v100_stats.sh
        print(f"${{color1}}KV ${{color2}}{kv_cache:.0f}%${{color}}  "
              f"${{color1}}en curso ${{color2}}{n_run}${{color}}  "
              f"${{color1}}cola ${{color2}}{n_wait}${{color}}  "
              f"${{color1}}gen ${{color2}}{gen_tps:.0f} t/s${{color}}")
        if total_vram > 0:
            print(f"${{color1}}VRAM: ${{color2}}{used_vram:.0f}/{total_vram:.0f} GB${{color}}")
        for line in gpu_panel(data, 'NINFER_GPU_UTIL', 'Uso GPU V100:', f' · {gpu_temp}°C'):
            print(line)

    # ══════════ stable-diffusion.cpp — RX 480 :8086 ══════════
    print()
    print("${color4}── imagen — Radeon RX 480 ──${color}")
    running = data.get('RX480_RUNNING', '0') == '1'
    if not running:
        print(f"${{color3}}Estado: {data.get('RX480_STATUS', 'unknown')}${{color}}")
        print("${color1}:8086${color}  ${color3}DETENIDO${color}")
    else:
        vram_used = float(data.get('RX480_VRAM_USED', '0') or 0)
        vram_total = float(data.get('RX480_VRAM_TOTAL', '0') or 0)
        vram_pct = float(data.get('RX480_VRAM_PCT', '0') or 0)
        gpu_temp = float(data.get('RX480_GPU_TEMP', '0') or 0)
        gpu_pwr = float(data.get('RX480_GPU_PWR', '0') or 0)
        freq = int(float(data.get('RX480_FREQ', '0') or 0))
        freqmax = int(float(data.get('RX480_FREQMAX', '0') or 0))
        model = data.get('RX480_MODEL', '?')
        short = model if len(model) <= 26 else model[:23] + '...'
        bits = []
        quant = data.get('RX480_QUANT', '')
        ctx = data.get('RX480_CTX', '')
        if quant:
            bits.append(quant)
        if ctx:
            bits.append(f'ctx {ctx}')
        suffix = f"({', '.join(bits)})" if bits else ''
        print(f"${{color1}}Estado: ${{color2}}running${{color}}  ${{color1}}:8086${{color}}")
        print(f"${{color2}}▶ {short}${{color}} ${{color1}}{suffix}${{color}}")
        if vram_total > 0:
            print(f"${{color1}}VRAM: ${{color2}}{vram_used:.0f}/{vram_total:.0f} MB${{color}}  "
                  f"${{color1}}(${{color4}}{vram_pct:.0f}%${{color1}})${{color}}  "
                  f"${{color1}}{freq}/{freqmax} MHz${{color}}")
        for line in gpu_panel(data, 'RX480_GPU_UTIL', 'Uso GPU RX480:',
                              f' · {gpu_temp:.0f}°C · {gpu_pwr:.0f} W'):
            print(line)

    # ══════════ LocalMaxxer — RX 480 (motor lmx-engine) ══════════
    print()
    print("${color4}── LocalMaxxer — RX 480 ──${color}")
    lmx_run = data.get('LMX_RUNNING', '0') == '1'
    lmx_state = data.get('LMX_STATE', 'inactivo')
    lmx_model = data.get('LMX_MODEL', '')
    lmx_var = data.get('LMX_VARIANT', '')
    motor = 'activo' if lmx_run else 'parado'
    if not lmx_model:
        print(f"${{color3}}Sin modelo: motor {motor}${{color}}")
    else:
        fd = data.get('LMX_FILE_DONE', '0')
        ft = data.get('LMX_FILE_TOTAL', '0')
        print(f"${{color2}}▶ {lmx_model}{(' ' + lmx_var) if lmx_var else ''}${{color}}")
        if lmx_state == 'descargando':
            print(f"${{color1}}descargando${{color}}  fichero {fd}/{ft}  ·  motor {motor}")
        elif lmx_state == 'listo':
            print(f"${{color1}}listo${{color}}  ·  motor {motor}")
        else:
            print(f"${{color1}}{lmx_state}${{color}}  ·  motor {motor}")

    ns_console_section(data)

if __name__ == '__main__':
    render()
