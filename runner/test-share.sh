#!/usr/bin/env bash
# Proves on a disposable Ubuntu 24.04 machine with systemd that setup-machine.sh --staging keeps the two agents apart and
# that a loan always ends. The agents are stand-ins; the services, the script and the helper are the real ones.
#
#   sudo KRATER_DISPOSABLE=1 bash test-share.sh [loan] [asks] [ends]     the parts to run, each on a machine of its own if
#                                                                       you like; none: all
set -euo pipefail
[ "${KRATER_DISPOSABLE:-}" = 1 ] || { echo "This changes the machine. On a disposable one, set KRATER_DISPOSABLE=1." >&2; exit 2; }
[ "$(id -u)" = 0 ] || { echo "run it as root" >&2; exit 2; }
cd "$(dirname "$0")"
failed=0
parts=" ${*:-loan asks ends} "
part() { case "$parts" in *" $1 "*) echo "== $2" ;; *) return 1 ;; esac; }
ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; failed=1; }
check() { local what=$1; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
refuses() { ! "$@"; }
within() { # seconds, what, command
  local end=$((SECONDS + $1)) what=$2; shift 2
  while ! "$@" >/dev/null 2>&1; do [ $SECONDS -lt $end ] || { bad "$what"; return 0; }; sleep 0.3; done
  ok "$what"
}
main=krater-agent other=krater-agent-staging
home=/var/lib/$main theirs=/var/lib/$other said=/var/lib/$main-share/answer
work=$(mktemp -d)
printf '#!/bin/sh\nexit 0\n' >/usr/bin/nvidia-smi; chmod 755 /usr/bin/nvidia-smi
# In its service, the stand-in writes down what it can see, and what it is.
cat >"$work/agent" <<'P'
#!/bin/bash
case "$*" in "agent --check" | "agent --keys") exit 0 ;; esac
seen=/var/lib/krater-agent/seen-by-standin
{ id -u; cat /etc/krater-agent/config.json "$CREDENTIALS_DIRECTORY/token"; ls /var/lib /etc /run 2>/dev/null; } >$seen
[ ! -e /var/lib/krater-agent/stubborn ] || trap '' TERM
[ -e /var/lib/krater-agent/stubborn ] || trap 'exit 0' TERM
echo "what keeps this machine from jobs: nothing: free again"
while :; do sleep 0.2; done
P
chmod 755 "$work/agent"
sum=$(sha256sum <"$work/agent" | cut -d' ' -f1)
for side in production staging; do
  echo "{\"krater_url\": \"https://$side.test/\"}" >"$work/$side.json"; echo "token-of-$side" >"$work/$side.token"
done
setup() { bash setup-machine.sh "$@"; }
install() { local side=$1; shift; setup install --yes --runner "$work/agent" --sha256 "$sum" --config "$work/$side.json" --token "$work/$side.token" "$@"; }
runs() { [ "$(systemctl show -P ActiveState $1)" = active ]; }
ask() { printf '%s\n' "$1" >"$work/ask"; command install -m 600 -o $main -g $main "$work/ask" $home/lend.new; mv $home/lend.new $home/lend; }
answers() { grep -qx "$1" $said; }
a=aaaaaaaaaaaaaaaa b=bbbbbbbbbbbbbbbb c=cccccccccccccccc
lend() { ask "$1 lend"; within 15 "it is lent" answers "$1 lent"; within 15 "   and staging's agent runs" runs $other; }
gone() { within "${1:-30}" "the machine comes back" answers "$2 home"; check "   and nothing of staging's runs" refuses pgrep -u $other; }

echo "== installing"
check "staging's agent alone is refused" refuses install staging --staging
install production >/dev/null
check "one with the account of production's is refused" refuses install staging --staging --user $main
systemctl start $main
install staging --staging >/dev/null
within 20 "the helper is there" answers "none home"
check "staging's agent doesn't run" refuses runs $other
systemctl start $other 2>/dev/null || true
check "   nor when a person starts it" refuses runs $other
check "   nor with the machine" test "$(systemctl is-enabled $other)" = static
check "production's can't be removed before it" refuses setup remove --yes

if part loan "a loan"; then
lend $a
within 5 "staging's agent wrote what it sees" test -s $theirs/seen-by-standin
see=$theirs/seen-by-standin
check "   its own configuration" grep -q staging.test $see
check "   its own token" grep -q token-of-staging $see
check "   nothing of production's" refuses grep -q -e production -e "^$main-share" -e "^$other" $see
check "   and it is another account" test "$(head -n 1 $see)" = "$(id -u $other)" -a "$(id -u $other)" != "$(id -u $main)"
for path in $home $home/lend /etc/$main/token; do check "   which can't read $path" refuses setpriv --reuid $other --regid $other --clear-groups cat $path; done
check "   and production's can't read staging's folder" refuses setpriv --reuid $main --regid $main --clear-groups ls $theirs
for each in images models shared clusters tokens seen jobs/one/data; do mkdir -p $theirs/$each; echo x >$theirs/$each/file; done
echo x >$theirs/machines.json; echo x >$theirs/jobs/one/agent.json
mkdir "$work/outside"; echo x >"$work/outside/file"; rm -rf $theirs/shared; ln -s "$work/outside" $theirs/shared
chown -R -h $other:$other $theirs
ask "$b home"; gone 30 $b
check "what staging kept is gone" test ! -e $theirs/images -a ! -e $theirs/models -a ! -e $theirs/clusters -a ! -e $theirs/jobs/one/data
check "   but not what makes it the same machine" test -e $theirs/tokens/file -a -e $theirs/seen/file -a -e $theirs/machines.json -a -e $theirs/jobs/one/agent.json
check "   and a link there leads nowhere" test -e "$work/outside/file" -a ! -L $theirs/shared
check "production's agent ran all the time" runs $main

fi

if part asks "asks that cross"; then
ask "$c lend"; sleep 0.5; ask "$a home"
within 30 "only the last ask is answered as home" answers "$a home"; check "   and nothing of staging's runs" refuses pgrep -u $other
for _ in 1 2 3 4 5; do
  x=$(openssl rand -hex 8) y=$(openssl rand -hex 8); ask "$x lend"; sleep "0.$((RANDOM % 9))"; ask "$y home"
  for _ in $(seq 100); do answers "$y home" && break; sleep 0.2; done
  answers "$y home" && ! pgrep -u $other >/dev/null || bad "a loan that was called off at once"
done
ask "not an id lend"; sleep 5; check "an ask that can't be read lends nothing" refuses runs $other
ln -sfn /etc/shadow $home/lend; sleep 5; check "nor does a link" refuses runs $other; rm $home/lend
mkfifo $home/lend; sleep 8; rm $home/lend; ask "$b home"; within 15 "a pipe there stops nothing" answers "$b home"

fi

if part ends "ends that nobody asks for"; then
lend $c; touch -d '4 minutes ago' $home/lend; gone 30 $c
sleep 4; touch $home/lend; sleep 5; check "a loan that ended doesn't begin again" refuses runs $other
lend $a; systemctl stop $main; gone 30 $a; systemctl start $main
lend $b; systemctl stop $other; gone 30 $b
lend $c; systemctl kill -s KILL $main-share
within 20 "without the helper staging's agent ends" refuses runs $other
within 30 "   and a new helper lends it again" runs $other
ask "$a home"; gone 30 $a
mkdir -p /etc/systemd/system/$other.service.d; printf '[Service]\nTimeoutStopSec=4\n' >/etc/systemd/system/$other.service.d/test.conf; systemctl daemon-reload
command install -o $other -g $other /dev/null $theirs/stubborn
lend $b; ask "$c home"; within 5 "one that doesn't stop is still on its way" answers "$c returning"; gone 40 $c
rm $theirs/stubborn

fi

echo "== removing"
lend $a
setup remove --staging --yes --purge >/dev/null
check "staging's agent is gone" test ! -e /etc/systemd/system/$other.service -a ! -e $theirs -a ! -e $said -a ! -e /etc/systemd/system/$main-share.service
check "   production's runs on" runs $main
setup remove --yes --purge >/dev/null
check "   and can go too" test ! -e /etc/systemd/system/$main.service
exit $failed
