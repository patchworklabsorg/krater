#!/usr/bin/env bash
# Prints the -test.run pattern of one part of the tests, so CI can split them over several machines:
#
#   bash shard.sh <runner.test> <pattern> <part> <parts>
#
# <pattern> says which tests to split (`.` for all). The tests come from the program itself, so none can get lost.
# test-times.txt has the slow ones: each test goes, slowest first, to the part with the least to do so far.
set -euo pipefail
program=$1 pattern=$2 part=$3 parts=$4
if ! [[ $part =~ ^[1-9][0-9]*$ && $parts =~ ^[1-9][0-9]*$ ]] || [ "$part" -gt "$parts" ]; then
  echo "part $part of $parts?" >&2
  exit 2
fi
names=$("$program" -test.list "$pattern" | grep '^Test')
awk 'NR == FNR { if ($1 !~ /^#/) seconds[$1] = $2; next } { print ($1 in seconds ? seconds[$1] : 1), $1 }' \
  "$(dirname "$0")/test-times.txt" <(echo "$names") | sort -k1,1nr -k2,2 |
  awk -v part="$part" -v parts="$parts" '
    { best = 1; for (i = 2; i <= parts; i++) if (total[i] < total[best]) best = i
      total[best] += $1; if (best == part) mine = mine (mine ? "|" : "") $2 }
    END { if (!mine) exit 1; print "^(" mine ")$" }'
