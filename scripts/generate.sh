#!/usr/bin/env bash
# Regenerate src/portos/_generated/ from the contract release contract.json names, with the portos-sdkgen it pins.
#
#   scripts/generate.sh                     emit from contract.json (CI then checks the tree is clean)
#   scripts/generate.sh update [--tag next] move to a newer reference-data release (contract-update workflow)
#
# PORTOS_SDKGEN=<portos-sdkgen checkout> runs that checkout instead of the pinned version.
# Never edit src/portos/_generated/ by hand.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cmd="${1:-generate}"
[ $# -gt 0 ] && shift
if [ -n "${PORTOS_SDKGEN:-}" ]; then
  sdkgen=(go run -C "$PORTOS_SDKGEN" ./cmd/portos-sdkgen)
else
  pin="$(sed -n 's/.*"sdkgen": *"\([^"]*\)".*/\1/p' "$root/contract.json")"
  sdkgen=(go run "github.com/portpowered/portos-sdkgen/cmd/portos-sdkgen@$pin")
fi
"${sdkgen[@]}" "$cmd" --config "$root/contract.json" --lang python --out "$root/src/portos/_generated" "$@"
