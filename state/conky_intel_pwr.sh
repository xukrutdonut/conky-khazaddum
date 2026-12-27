#!/bin/sh
awk -F: '$1=="INTEL_GPU_PWR" {print $2; exit}' /tmp/conky_containers.dat
