#!/bin/sh
awk -F: '$1=="RX480_GPU_UTIL" {print $2; exit}' /tmp/conky_containers.dat
