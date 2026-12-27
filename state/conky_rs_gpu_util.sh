#!/bin/sh
awk -F: '$1=="RS_GPU_UTIL" {print $2; exit}' /tmp/conky_containers.dat
