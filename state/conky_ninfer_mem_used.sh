#!/bin/sh
awk -F: '$1=="NINFER_MEM_USED" {print $2; exit}' /tmp/conky_containers.dat
