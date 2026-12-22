#!/usr/bin/env bash
# npu_daemon.sh — Monitoriza Intel NPU (driver intel_vpu) para Conky.
# El driver no expone contadores de busy en sysfs: derivamos la ocupación de la
# residencia en estado "active" (runtime_status) muestreando 8 veces cada 2 s.
# Salida atómica: /tmp/conky_npu.dat  (BUSY %, FREQ MHz actual, FREQ_MAX, STATE)
NPU_PCI_DIR="/sys/bus/pci/devices/0000:00:0b.0"
NPU_ACCEL_DIR="/sys/class/accel/accel0"
OUTFILE="/tmp/conky_npu.dat"
WINDOW_S=2
SAMPLES=8
SLEEP_S="0.25"

cleanup() { rm -f "$OUTFILE"; exit 0; }
trap cleanup SIGTERM SIGINT

freq_max=$(cat "$NPU_ACCEL_DIR/device/freq/hw_max_freq" 2>/dev/null || echo 1600)

write_dat() {
    printf 'BUSY:%s\nFREQ:%s\nFREQ_MAX:%s\nSTATE:%s\n' "$1" "$2" "$freq_max" "$3" > "$OUTFILE".tmp
    mv "$OUTFILE".tmp "$OUTFILE"
}

write_dat 0 0 suspended
state="suspended"
cur_freq=0
while true; do
    active=0
    peak_freq=0
    last_state="suspended"
    last_freq=0
    for _ in $(seq 1 "$SAMPLES"); do
        rs=$(cat "$NPU_PCI_DIR/power/runtime_status" 2>/dev/null || echo "unknown")
        fq=$(cat "$NPU_ACCEL_DIR/device/freq/current_freq" 2>/dev/null || echo 0)
        last_state="$rs"
        last_freq="$fq"
        if [ "$rs" = "active" ]; then
            active=$((active + 1))
        fi
        if [ "$fq" -gt "$peak_freq" ] 2>/dev/null; then
            peak_freq="$fq"
        fi
        sleep "$SLEEP_S"
    done
    pct=$((active * 100 / SAMPLES))
    # Si la ventana entera está suspendida, el driver devuelve freq 0.
    if [ "$active" -gt 0 ]; then
        state="active"
        cur_freq="$peak_freq"
    else
        state="$last_state"
        cur_freq=0
    fi
    write_dat "$pct" "$cur_freq" "$state"
done
