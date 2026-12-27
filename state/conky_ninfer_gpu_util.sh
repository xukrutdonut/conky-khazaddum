#!/bin/sh
awk -F: '$1=="NINFER_GPU_UTIL" {print $2; exit}' /tmp/conky_containers.dat
