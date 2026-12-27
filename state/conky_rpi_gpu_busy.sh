#!/bin/sh
awk -F: '$1=="RPI_GPU_BUSY" {print $2; exit}' /tmp/conky_containers.dat
