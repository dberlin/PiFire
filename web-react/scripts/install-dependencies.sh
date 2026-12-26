#!/usr/bin/env bash
# Invoked from the checkout root by the installer and the Web UI updater.
set -eu

bun=${1:?Expected the pinned Bun executable}
if [[ ! -f bun.lock || ! -f package.json || ! -f web-react/package.json || ! -f packages/pifire-core/package.json ||
	-L web-react || -L packages || -L packages/pifire-core ]]; then
	echo ' !! Expected a PiFire workspace with a lockfile and local web and core packages.' >&2
	exit 1
fi

# A standalone install leaves real package directories where the isolated
# linker needs symlinks. Bun can report "no changes" and still resolve those
# old packages. Recreate only the two generated dependency trees, not the
# root package store, the downloaded toolchain or the currently served dist.
rm -rf -- web-react/node_modules packages/pifire-core/node_modules
exec "$bun" install --frozen-lockfile --linker isolated
