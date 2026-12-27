#!/bin/sh
awk -F: '$1=="NINFER_CPU" {print $2; exit}' /tmp/conky_containers.dat
