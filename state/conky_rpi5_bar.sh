#!/bin/sh
awk -F: '$1=="RPI_KV" {print $2; exit}' /tmp/conky_containers.dat
