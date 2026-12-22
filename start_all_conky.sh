#!/usr/bin/env bash
set -euo pipefail

# Unified Conky startup script for all instances
# Manages: rpi1-4, khazaddum, openrouter, containers, etc.
# Includes lockfile, dynamic display detection, watchdog and dependency checks

LOCKFILE="/tmp/start_all_conky.lock"
exec 200>"$LOCKFILE"
flock -n 200 || { echo "[$(date '+%H:%M:%S')] Another start_all_conky script is already running. Exiting."; exit 0; }

CONKY_DIR="$HOME/.config/conky"
LOG_DIR="$HOME/.local/share/conky"
TMPDIR_RPi="/tmp/conky_rpi"

# Ensure log directory exists
mkdir -p "$LOG_DIR" "$TMPDIR_RPi"

# ==============================================================================
# DISPLAY & XAUTHORITY DETECTION
# ==============================================================================

if [ -z "${XAUTHORITY:-}" ]; then
    MUTTER_AUTH=$(ls -t /run/user/$(id -u)/.mutter-Xwaylandauth.* 2>/dev/null | head -1)
    if [ -n "$MUTTER_AUTH" ]; then
        export XAUTHORITY="$MUTTER_AUTH"
    fi
fi

DETECTED_DISPLAY=""
for d in "${DISPLAY:-}" :0 :1 :2; do
    if [ -n "$d" ] && DISPLAY="$d" xset q >/dev/null 2>&1; then
        DETECTED_DISPLAY="$d"
        break
    fi
done

if [ -z "$DETECTED_DISPLAY" ]; then
    echo "[$(date '+%H:%M:%S')] ERROR: Could not find active X11/Xwayland display. Exiting." | tee -a "$LOG_DIR/conky.log"
    exit 1
fi

export DISPLAY="$DETECTED_DISPLAY"
echo "[$(date '+%H:%M:%S')] Using DISPLAY=$DISPLAY, XAUTHORITY=${XAUTHORITY:-default}" | tee -a "$LOG_DIR/conky.log"

# ==============================================================================
# GEOMETRÍA: gap_x es relativo al origen del monitor PRIMARIO de X
# ==============================================================================
# Conky 1.22 bajo mutter/XWayland coloca en X = primary_x + gap_x - 4. Si el
# usuario arrastra las pantallas en Ajustes, el primario salta de +1920 a +0 y
# toda la flota se apila en x=3482 (clamp). Por eso cada conf declara su
# columna ABSOLUTA en el comentario `-- abs_x=NNNN` y aquí se generan copias
# de ejecución con gap_x = abs_x - primary_x + 4.

RUN_DIR="$HOME/.cache/conky-run"
mkdir -p "$RUN_DIR"

primary_x() {
    DISPLAY="$DISPLAY" xrandr --listmonitors 2>/dev/null \
        | awk '/\*/{print $3}' | sed -nE 's/.*\+([0-9]+)\+[0-9]+$/\1/p' | head -1
}

build_runtime_confs() {
    local src fname target gap out
    for src in "$CONKY_DIR"/conky_*.conf; do
        fname=$(basename "$src")
        [ "$fname" = "conky_zzz_test.conf" ] && continue
        target=$(sed -nE 's/.*abs_x=([0-9]+).*/\1/p' "$src" | head -1)
        [ -n "$target" ] || continue
        gap=$(( target - PRIMARY_X + 4 ))
        out="$RUN_DIR/$fname"
        sed -E "s/^([[:space:]]*gap_x[[:space:]]*=[[:space:]]*)[0-9]+/\1${gap}/" "$src" > "$out"
    done
}

PRIMARY_X=$(primary_x); PRIMARY_X=${PRIMARY_X:-0}
build_runtime_confs
echo "[$(date '+%H:%M:%S')] PRIMARY_X=$PRIMARY_X; runtime confs en $RUN_DIR" | tee -a "$LOG_DIR/conky.log"

# ==============================================================================
# PRE-CREATE DAEMON DATA
# ==============================================================================

touch /tmp/conky_diskio.dat /tmp/conky_v100.dat /tmp/conky_arc.dat /tmp/conky_npu.dat 2>/dev/null || true

# Los daemons de GPU (v100_stats.sh, rx480_stats.sh) se ejecutan como unidades
# systemd --user (conky-v100-stats), igual que npu-daemon
# y fetch-rpi-stats: así no hay dos copias peleándose por el mismo .dat.

# Stats daemon de contenedores IA (OpenVINO :8006 + llama.cpp Pi5 .80:1235)

# Start OpenRouter stats daemon (feeds openrouter_pie_gen.py)
pkill -f 'fetch_openrouter_stats\.py' 2>/dev/null || true
if [ -x "$CONKY_DIR/fetch_openrouter_stats.py" ]; then
    setsid "$CONKY_DIR/fetch_openrouter_stats.py" >> "$LOG_DIR/conky_openrouter_daemon.log" 2>&1 200>&- &
    echo "[$(date '+%H:%M:%S')] Started OpenRouter stats daemon"
fi

# Start IA Containers stats daemon (feeds containers_render.py cache)
pkill -f 'fetch_containers_stats\.py' 2>/dev/null || true
if [ -x "$CONKY_DIR/fetch_containers_stats.py" ]; then
    setsid "$CONKY_DIR/fetch_containers_stats.py" >> "$LOG_DIR/conky_containers_daemon.log" 2>&1 200>&- &
    echo "[$(date '+%H:%M:%S')] Started IA Containers stats daemon"
fi

# Start Nous Portal stats daemon (feeds nous_pie_gen.py)
pkill -f 'fetch_nous_stats\.py' 2>/dev/null || true
if [ -x "$CONKY_DIR/fetch_nous_stats.py" ]; then
    setsid "$CONKY_DIR/fetch_nous_stats.py" >> "$LOG_DIR/conky_nous_daemon.log" 2>&1 200>&- &
    echo "[$(date '+%H:%M:%S')] Started Nous Portal stats daemon"
fi

# ==============================================================================
# DEPENDENCIES CHECK
# ==============================================================================

# (sin discos extra: el único disco es el SSD 1TB que es / )

# ==============================================================================
# CLEANUP OLD INSTANCES
# ==============================================================================

echo "[$(date '+%H:%M:%S')] Cleaning up old Conky instances..."
killall -9 conky 2>/dev/null || true
sleep 1

# ==============================================================================
# CONFIGURATION FOR ALL INSTANCES
# ==============================================================================

declare -A CONKY_INSTANCES=(
    [khazaddum]="$RUN_DIR/conky_khazaddum.conf"
    [rpi1]="$RUN_DIR/conky_rpi1.conf"
    [rpi2]="$RUN_DIR/conky_rpi2.conf"
    [rpi4]="$RUN_DIR/conky_rpi4.conf"
    [rpi3b]="$RUN_DIR/conky_rpi3b.conf"
    [openrouter]="$RUN_DIR/conky_openrouter.conf"
    [nous]="$RUN_DIR/conky_nous.conf"
    [containers]="$RUN_DIR/conky_containers.conf"
)

# ==============================================================================
# LAUNCH INSTANCES
# ==============================================================================

echo "[$(date '+%H:%M:%S')] Launching Conky instances..."

for name in "${!CONKY_INSTANCES[@]}"; do
    conf="${CONKY_INSTANCES[$name]}"
    log="$LOG_DIR/conky_${name}.log"
    if [ -f "$conf" ]; then
        setsid conky -c "$conf" >> "$log" 2>&1 200>&- &
        echo "[$(date '+%H:%M:%S')] Started conky_${name}"
        sleep 0.5
    else
        echo "[$(date '+%H:%M:%S')] WARNING: Config not found: $conf" | tee -a "$LOG_DIR/conky.log"
    fi
done

# ==============================================================================
# WATCHDOG LOOP (with safety limit)
# ==============================================================================

echo "[$(date '+%H:%M:%S')] Watchdog started."

(
    declare -A FAIL_COUNTS
    while true; do
        sleep 30

        # Si cambió el monitor primario (Ajustes → arrastrar pantallas),
        # regenerar las confs de ejecución y relanzar la flota: el resto la
        # levanta el bucle de abajo.
        NEW_PX=$(primary_x); NEW_PX=${NEW_PX:-0}
        if [ "$NEW_PX" != "$PRIMARY_X" ]; then
            PRIMARY_X="$NEW_PX"
            build_runtime_confs
            echo "[$(date '+%H:%M:%S')] Primary monitor cambió a +$PRIMARY_X: regenerando geometría y relanzando conky." | tee -a "$LOG_DIR/conky.log"
            killall -9 conky 2>/dev/null || true
            sleep 1
        fi

        # Verify display is still reachable
        if ! DISPLAY="$DISPLAY" xset q >/dev/null 2>&1; then
            echo "[$(date '+%H:%M:%S')] Display unreachable. Stopping watchdog." | tee -a "$LOG_DIR/conky.log"
            break
        fi

        # Ensure helper daemons are running (use pgrep -f: killall fails for python3 scripts)
        if [ -x "$CONKY_DIR/fetch_openrouter_stats.py" ] && ! pgrep -f 'fetch_openrouter_stats\.py' >/dev/null 2>&1; then
            setsid "$CONKY_DIR/fetch_openrouter_stats.py" >> "$LOG_DIR/conky_openrouter_daemon.log" 2>&1 200>&- &
        fi
        if [ -x "$CONKY_DIR/fetch_containers_stats.py" ] && ! pgrep -f 'fetch_containers_stats\.py' >/dev/null 2>&1; then
            setsid "$CONKY_DIR/fetch_containers_stats.py" >> "$LOG_DIR/conky_containers_daemon.log" 2>&1 200>&- &
        fi

        if [ -x "$CONKY_DIR/fetch_nous_stats.py" ] && ! pgrep -f 'fetch_nous_stats\.py' >/dev/null 2>&1; then
            setsid "$CONKY_DIR/fetch_nous_stats.py" >> "$LOG_DIR/conky_nous_daemon.log" 2>&1 200>&- &
        fi

        for name in "${!CONKY_INSTANCES[@]}"; do
            conf="${CONKY_INSTANCES[$name]}"
            log="$LOG_DIR/conky_${name}.log"
            
            # Check if this conky instance is alive by its config path in /proc
            conf_esc=$(echo "$conf" | sed 's/[][]/\\&/g')
            found=0
            for pdir in /proc/[0-9]*/cmdline; do
                if grep -qa "$conf_esc" "$pdir" 2>/dev/null; then
                    found=1
                    break
                fi
            done
            if [ "$found" -eq 0 ]; then
                cnt=${FAIL_COUNTS[$name]:-0}
                if [ "$cnt" -lt 5 ]; then
                    FAIL_COUNTS[$name]=$((cnt + 1))
                    echo "[$(date '+%H:%M:%S')] conky_${name} died (attempt $((cnt+1))/5), restarting..." | tee -a "$log"
                    setsid conky -c "$conf" >> "$log" 2>&1 200>&- &
                else
                    echo "[$(date '+%H:%M:%S')] ERROR: conky_${name} failed 5 times, giving up." | tee -a "$log"
                fi
            else
                FAIL_COUNTS[$name]=0
            fi
        done
    done
) &

echo "[$(date '+%H:%M:%S')] All Conky instances initialized."