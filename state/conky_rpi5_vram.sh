#!/bin/sh
awk -F: '$1=="RPI_GPU_VRAMPCT" {print $2; exit}' /tmp/conky_containers.dat
