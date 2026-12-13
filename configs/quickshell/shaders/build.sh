#!/usr/bin/env bash

set -euo pipefail
cd "$(dirname "$0")"

for stage in blob squircle; do
	for ext in vert frag; do
		[ -f "$stage.$ext" ] || continue
		qsb-qt6 --glsl "120,150,300es" --msl 12 -o "$stage.$ext.qsb" "$stage.$ext"
		echo "baked $stage.$ext.qsb"
	done
done
