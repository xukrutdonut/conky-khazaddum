#!/bin/sh
awk -F: '$1=="LM_GPU" {print $2; exit}' /tmp/conky_containers.dat
