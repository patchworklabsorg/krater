#!/usr/bin/env bash
# Proves the updates without a person of setup-machine.sh on a disposable Ubuntu 24.04 machine with systemd. The agent is
# a stand-in, a shell script that says what the real one says; the services, the script and the update are the real ones.
# It installs a certificate authority.
#
#   sudo KRATER_DISPOSABLE=1 bash test-update.sh
set -euo pipefail
[ "${KRATER_DISPOSABLE:-}" = 1 ] || { echo "This changes the machine. On a disposable one, set KRATER_DISPOSABLE=1." >&2; exit 2; }
[ "$(id -u)" = 0 ] || { echo "run it as root" >&2; exit 2; }
cd "$(dirname "$0")"
failed=0
check() { local what=$1; shift; if "$@"; then echo "ok   $what"; else echo "FAIL $what"; failed=1; fi; }
refuses() { ! "$@"; }
work=$(mktemp -d) www=/var/lib/krater-test-www at=/usr/local/libexec/krater-agent/krater-runner own=/var/lib/krater-agent-update
mkdir -p $www/runner/v1

cat >/usr/bin/nvidia-smi <<'P'
#!/bin/sh
case "$*" in *compute-apps*) [ ! -e /run/krater-test-busy ] || echo 4242 ;; esac
P
chmod 755 /usr/bin/nvidia-smi
{
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=krater test CA" -keyout "$work/ca.key" -out /usr/local/share/ca-certificates/krater-test.crt
  openssl req -newkey rsa:2048 -nodes -subj "/CN=krater.test" -keyout "$work/key.pem" -out "$work/req"
  echo "subjectAltName=IP:127.0.0.1" >"$work/names"
  openssl x509 -req -in "$work/req" -CA /usr/local/share/ca-certificates/krater-test.crt -CAkey "$work/ca.key" -days 2 -out "$work/cert.pem" -extfile "$work/names"
  update-ca-certificates
} >/dev/null 2>&1
cat >"$work/serve.py" <<'P'
import functools, http.server, os, ssl, sys, time
work, www = sys.argv[1:]
class Files(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.endswith("krater-runner") and os.path.exists("/run/krater-test-slow"): time.sleep(4)
        super().do_GET()
s = http.server.ThreadingHTTPServer(("127.0.0.1", 8444), functools.partial(Files, directory=www))
c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); c.load_cert_chain(work + "/cert.pem", work + "/key.pem")
s.socket = c.wrap_socket(s.socket, server_side=True); s.serve_forever()
P
systemd-run --quiet --collect --unit=krater-test-www python3 "$work/serve.py" "$work" $www

program() { # file, version, what it says about the sandbox
  cat >"$1" <<P
#!/bin/bash
# stand-in $2
case "\$*" in
  "agent --check" | "agent --keys") exit 0 ;;
esac
echo "agent $2 as \$(id -u)"
echo "$3"
[ "${4:-}" != crashes ] || exit 1
trap 'exit 0' TERM
while :; do sleep 0.2; done
P
  chmod 755 "$1"
}
holds="the sandbox holds: this machine takes jobs"
serve() { # version, what it says, [the setup script's sum]
  program $www/runner/v1/krater-runner "$1" "$2"
  printf '{"version": "%s", "sha256": "%s", "setup_sha256": "%s"}' "$1" "$(sha256sum <$www/runner/v1/krater-runner | cut -d' ' -f1)" \
    "${3:-$(sha256sum <setup-machine.sh | cut -d' ' -f1)}" >$www/runner/v1/agent
}
setup() { bash setup-machine.sh install --yes --runner "$1" --sha256 "$(sha256sum <"$1" | cut -d' ' -f1)" "${@:2}"; }
no_timer() { systemctl stop krater-agent-update.timer; } # this script says when
update() { # as the timer starts it; its result is in $code, what it said in $said
  sleep 1
  systemctl reset-failed krater-agent-update 2>/dev/null || true
  code=0; systemctl start krater-agent-update || code=$?
  said=$(journalctl "_SYSTEMD_INVOCATION_ID=$(systemctl show -P InvocationID krater-agent-update)" -o cat --no-pager)
  sed 's/^/     /' <<<"$said"
}
installed() { grep -qx "# stand-in $1" $at; }
is_running() { [ "$(systemctl show -P ActiveState krater-agent)" = active ] && grep -qaF krater-runner "/proc/$(systemctl show -P MainPID krater-agent)/cmdline" &&
  journalctl "_SYSTEMD_INVOCATION_ID=$(systemctl show -P InvocationID krater-agent)" -o cat --no-pager | grep -q "^agent $1 as $(id -u krater-agent)$"; }
# A restart returns before the new program has said its first line, so give it a moment.
running() { for _ in $(seq 50); do ! is_running "$1" || return 0; sleep 0.2; done; return 1; }
says() { grep -q "$1" <<<"$said"; }

echo "== turning it on"
program "$work/old" 1.2.0 "$holds"
echo '{"krater_url": "https://127.0.0.1:8444/"}' >"$work/config.json"; echo token >"$work/token"
setup "$work/old" --config "$work/config.json" --token "$work/token" >/dev/null
check "without --updates there is no timer" test ! -e /etc/systemd/system/krater-agent-update.timer
serve 1.3.0 "$holds"
setup "$work/old" --updates on >/dev/null
check "--updates on starts the timer" systemctl is-active -q krater-agent-update.timer
setup "$work/old" >/dev/null
check "a later run without the option keeps it" systemctl is-enabled -q krater-agent-update.timer
mkdir -p /etc/systemd/system/krater-agent-update.service.d
printf '[Service]\nEnvironment=KRATER_UPDATE_WAIT=10\n' >/etc/systemd/system/krater-agent-update.service.d/test.conf
no_timer; systemctl daemon-reload

echo "== a new release"
update; check "a machine whose agent is stopped is left alone" installed 1.2.0
systemctl start krater-agent
touch /var/lib/krater-agent/pause; update; rm /var/lib/krater-agent/pause
check "a paused one too" installed 1.2.0
touch /run/krater-test-busy; update
check "it waits for programs on the GPUs" installed 1.2.0
touch -d '13 hours ago' $own/waiting; update
check "but not for ever" running 1.3.0
rm /run/krater-test-busy
serve 1.3.1 "$holds"; mkdir -p /var/lib/krater-agent/jobs/one; update
check "it waits for a job that uses no GPU yet" installed 1.3.0
touch /run/krater-test-slow; rmdir /var/lib/krater-agent/jobs/one
sleep 1; systemctl start --no-block krater-agent-update; sleep 2; systemctl stop krater-agent; sleep 4; rm /run/krater-test-slow
check "an agent that a person stops during the download stays off" refuses systemctl is-active -q krater-agent
check "   and as it was" installed 1.3.0
systemctl start krater-agent; touch /run/krater-test-slow
sleep 1; systemctl start --no-block krater-agent-update; sleep 2; mkdir /var/lib/krater-agent/jobs/one; sleep 4; rm /run/krater-test-slow
check "a job that comes during the download is waited for" installed 1.3.0
rmdir /var/lib/krater-agent/jobs/one; serve 1.3.0 "$holds"
pid=$(systemctl show -P MainPID krater-agent); update
check "the same version again changes nothing" test "$pid" = "$(systemctl show -P MainPID krater-agent)" -a "$code" = 0

echo "== releases that must not stay"
serve 1.4.0 "THIS MACHINE CAN'T RUN JOBS SAFELY, so it takes none."
update
check "a hole in the sandbox puts the old agent back" running 1.3.0
check "   and the update has failed" test "$code" != 0
update; check "   and that program is not tried again" says "failed here before"
program "$work/hand" 1.3.0 "$holds"$'\n'"what keeps this machine from jobs: someone uses the machine"
setup "$work/hand" >/dev/null; no_timer; systemctl restart krater-agent; serve 1.4.1 "$holds"; update
check "a machine that a person uses is left alone" running 1.3.0
program "$work/hand" 1.3.0 "$holds"$'\n'"THIS MACHINE CAN'T RUN JOBS SAFELY" # it held at first
setup "$work/hand" >/dev/null; no_timer; systemctl restart krater-agent; serve 1.4.1 "THIS MACHINE CAN'T RUN JOBS SAFELY"; update
check "where the old agent's sandbox failed too, the new one isn't to blame" test ! -e $own/bad -a -e $own/later
serve 1.4.1 "the relay doesn't answer"
update
check "no result puts the old agent back" running 1.3.0
pid=$(systemctl show -P MainPID krater-agent); update
check "   and it is not tried again at once" test "$pid" = "$(systemctl show -P MainPID krater-agent)"
serve 1.4.1 "$holds"; echo "$(sha256sum <$www/runner/v1/krater-runner | cut -d' ' -f1)" >$own/later; touch -d '7 hours ago' $own/later
update; check "   but later it is" running 1.4.1
serve 1.5.0 "$holds"; echo x >>$www/runner/v1/krater-runner
update; check "a program with another sum is not installed" running 1.4.1
serve 1.5.0 "$holds" "$(printf '0%.0s' {1..64})"
update; check "a release with another setup-machine.sh waits for a person" running 1.4.1
check "   and says so" says "A PERSON MUST INSTALL IT"
echo '{"version": "$(touch /run/krater-test-evil)", "sha256": "x", "setup_sha256": "x"}' >$www/runner/v1/agent
update; check "an answer that can't be read changes nothing" running 1.4.1
rm $www/runner/v1/agent; update; check "nor does no answer" running 1.4.1

program "$work/hand" 1.4.1 "$holds" crashes
setup "$work/hand" >/dev/null; no_timer; systemctl restart krater-agent; sleep 1; serve 1.4.2 "$holds"
update; check "an agent that crashes again and again is updated" running 1.4.2
serve 1.4.1 "$holds"; update; check "   (and back)" running 1.4.1

echo "== an update that is cut short"
serve 1.6.0 "still testing"
sleep 1; systemctl start --no-block krater-agent-update
for _ in $(seq 100); do ! installed 1.6.0 || break; sleep 0.1; done
check "(it is under way)" installed 1.6.0
systemctl kill -s KILL krater-agent-update; sleep 1
update; check "the next look puts the old agent back" running 1.4.1
serve 1.6.0 "still testing"; rm $own/later
sleep 1; systemctl start --no-block krater-agent-update
for _ in $(seq 100); do ! installed 1.6.0 || break; sleep 0.1; done
sleep 2; systemctl kill -s KILL krater-agent-update; cp $own/before $at.x; mv $at.x $at
update; check "   also when only the file was put back" running 1.4.1
serve 1.6.1 "still testing"
sleep 1; systemctl start --no-block krater-agent-update
for _ in $(seq 100); do ! installed 1.6.1 || break; sleep 0.1; done
systemctl stop krater-agent; sleep 7
check "an agent that a person stops during the test stays off" refuses systemctl is-active -q krater-agent
check "   with the old program" installed 1.4.1
systemctl start krater-agent
program "$work/hand" 1.7.0 "$holds"; echo x >$own/trying
setup "$work/hand" >/dev/null; no_timer; systemctl restart krater-agent; serve 1.7.0 "$holds"
update; check "what a person installs stays" running 1.7.0
serve 1.4.1 "$holds"; update; check "an older release (a revert) goes in too" running 1.4.1

echo "== turning it off"
setup "$work/hand" --updates off >/dev/null
check "--updates off removes it" test ! -e /etc/systemd/system/krater-agent-update.timer -a ! -e /usr/local/libexec/krater-agent/update
setup "$work/hand" --updates on >/dev/null
bash setup-machine.sh remove --purge --yes >/dev/null
rm -r /etc/systemd/system/krater-agent-update.service.d; systemctl daemon-reload
check "remove leaves nothing of it" test -z "$(ls -d /etc/systemd/system/krater-agent* $own /usr/local/libexec/krater-agent 2>/dev/null)"
systemctl stop krater-test-www
exit $failed
