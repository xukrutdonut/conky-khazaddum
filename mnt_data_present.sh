#!/bin/bash
# 1 si /mnt/data tiene un fs real montado; 0 si solo es el automount (o nada).
# NO hace stat sobre el punto de montaje: solo lee /proc/self/mountinfo (findmnt),
# así que no dispara x-systemd.automount.
fst=$(findmnt -rn -o FSTYPE /mnt/data 2>/dev/null | head -1)
if [ -n "$fst" ] && [ "$fst" != "autofs" ]; then echo 1; else echo 0; fi
