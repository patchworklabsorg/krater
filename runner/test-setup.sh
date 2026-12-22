#!/usr/bin/env bash
# Proves setup-machine.sh and the agent's service on a disposable Ubuntu 24.04 machine, after test-sandbox.sh has run
# there (it makes the relay, the small internet, the stand-in GPUs and the images). It installs a certificate authority.
#
#   KRATER_DISPOSABLE=1 bash test-setup.sh <runner.test> <krater-relay> <krater-runner>
#   KRATER_DISPOSABLE=1 bash test-setup.sh after-reboot
set -euo pipefail
[ "${KRATER_DISPOSABLE:-}" = 1 ] || { echo "This changes the machine. On a disposable one, set KRATER_DISPOSABLE=1." >&2; exit 2; }
here=$(cd "$(dirname "$0")" && pwd)
d=/var/lib/krater-standin images=/var/lib/krater-agent/test/images
failed=0
ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; failed=1; }
check() { local what=$1; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
refuses() { ! "$@"; }
quietly() { "$@" >/dev/null; }
within() { # seconds, what, command
  local end=$((SECONDS + $1)) what=$2; shift 2
  while ! "$@" >/dev/null 2>&1; do [ $SECONDS -lt $end ] || { bad "$what"; return 0; }; sleep 1; done
  ok "$what"
}
# `p` is a report of the agent's: the last one, or any.
last() { tail -n 1 $d/polls | python3 -c "import json,sys; p=json.load(sys.stdin); sys.exit(not ($1))"; }
any() { python3 -c "import json,sys; sys.exit(not any($1 for p in map(json.loads, open('$d/polls'))))"; }
phase() { echo "any(j['id']=='$1' and j['phase']=='$2' and '${3:-}' in (j['detail'] or '') for j in p['jobs'])"; }
job() { sudo rm -rf $d/objects; sudo touch $d/forget; printf '%s' "$2" | sudo tee "$d/jobs/$1" >/dev/null; }
drop() { sudo rm -f $d/jobs/* $d/stop; }
no_jobs_left() { [ -z "$(sudo find "/sys/fs/cgroup$(systemctl show -P ControlGroup krater-agent)" -maxdepth 1 -name 'job-*')" ]; }
id() { printf "%s-1111-1111-1111-111111111111" "$1$1$1$1$1$1$1$1"; }
no_copies_left() { # of the script's own, which are root's
  [ -z "$(sudo find /tmp -user root -type f -newer "$work/cert.pem" \( -name runner -o -exec grep -q very-secret {} \; \) -print)" ]
}
saves='trap "echo last > \$KRATER_CHECKPOINT_DIR/last.txt; exit 3" TERM; echo ready > $KRATER_CHECKPOINT_DIR/ready.txt; while :; do sleep 0.2; done'
runs() { grep -qx ready $d/objects/checkpoints/ready.txt; }

if [ "${1:-}" = after-reboot ]; then
  within 60 "the service starts with the machine" systemctl is-active -q krater-agent
  within 60 "it says that the job of before was interrupted" any "$(phase "$(id 6)" interrupted)"
  check "   and nothing of it is left" sudo test ! -e "/var/lib/krater-agent/jobs/$(id 6)"
  within 30 "without the relay the machine is not available" last "not p['available']"
  exit $failed
fi
tests=$(realpath "$1") relay=$(realpath "$2") runner=$(realpath "$3")
sum=$(sha256sum "$runner" | cut -d' ' -f1)
setup() { sudo bash "$here/setup-machine.sh" "$@"; }
sudo systemctl stop krater-agent krater-standin krater-test-echo 2>/dev/null || true
[ -L /etc/resolv.conf ] || { sudo ln -sfn ../run/systemd/resolve/stub-resolv.conf /etc/resolv.conf; sudo systemctl start systemd-resolved; }
findmnt -rno TARGET | { grep '^/var/lib/krater-agent' || true; } | tac | while read -r at; do sudo umount "$at"; done # test-sandbox.sh's
if sudo test -e $images/python.sif; then sudo mkdir -p /var/lib/krater-images; sudo cp $images/python.sif /var/lib/krater-images/; fi
images=/var/lib/krater-images # the next line removes the others
setup remove --purge --yes >/dev/null 2>&1 || true
sudo rm -rf $d; sudo mkdir -p $d/jobs

echo "== stand-ins: nvidia-smi, certificates, an https echo in the world, Krater"
sudo tee /usr/bin/nvidia-smi >/dev/null <<'P'
#!/bin/sh
gpu() { echo "<gpu><product_name>Stand-in</product_name><uuid>GPU-$1</uuid><minor_number>$1</minor_number><fb_memory_usage><total>24576 MiB</total></fb_memory_usage></gpu>"; }
[ "$1" = -L ] || echo "<nvidia_smi_log><cuda_version>12.8</cuda_version>$(gpu 0)$(gpu 1)</nvidia_smi_log>"
[ "$(id -u)" = 0 ] || exit 0
for n in "nvidia0 0" "nvidia1 1" "nvidiactl 255" "nvidia-uvm 254"; do
  [ -e "/dev/${n% *}" ] || mknod -m 666 "/dev/${n% *}" c 195 "${n#* }"
done
P
sudo chmod 755 /usr/bin/nvidia-smi
work=$(mktemp -d)
{
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=krater test CA" -keyout "$work/ca.key" -out "$work/ca.crt"
  openssl req -newkey rsa:2048 -nodes -subj "/CN=krater.test" -keyout "$work/key.pem" -out "$work/req"
  echo "subjectAltName=IP:44.30.0.3,IP:127.0.0.1,DNS:echo.test" >"$work/names"
  openssl x509 -req -in "$work/req" -CA "$work/ca.crt" -CAkey "$work/ca.key" -days 2 -out "$work/cert.pem" -extfile "$work/names"
} 2>/dev/null
sudo cp "$work/ca.crt" /usr/local/share/ca-certificates/krater-test.crt; sudo update-ca-certificates >/dev/null 2>&1
sudo cp "$work/cert.pem" "$work/key.pem" $d/
sudo tee $d/echo.py >/dev/null <<'P'
import http.server, ssl, sys
class Say(http.server.BaseHTTPRequestHandler):
    def do_GET(self): self.send_response(200); self.end_headers(); self.wfile.write(self.client_address[0].encode())
s = http.server.ThreadingHTTPServer(("0.0.0.0", 8443), Say)
c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); c.load_cert_chain(sys.argv[1] + "/cert.pem", sys.argv[1] + "/key.pem")
s.socket = c.wrap_socket(s.socket, server_side=True); s.serve_forever()
P
sudo systemd-run --quiet --collect --unit=krater-test-echo -p NetworkNamespacePath=/run/netns/krater-world python3 $d/echo.py $d
sudo cp "$tests" $d/runner.test; sudo cp "$runner" $d/krater-runner
sudo tee /etc/systemd/system/krater-standin.service >/dev/null <<U
[Service]
Environment=KRATER_STANDIN=$d KRATER_STANDIN_URL=https://127.0.0.1:8444 KRATER_STANDIN_LISTEN=127.0.0.1:8444
Environment=KRATER_STANDIN_RUNNER=$d/krater-runner KRATER_TEST_SIF=$images/python.sif
ExecStart=$d/runner.test -test.run TestStandInKrater -test.timeout 0
[Install]
WantedBy=multi-user.target
U
sudo systemctl daemon-reload; sudo systemctl enable -q --now krater-standin

within 60 "   and they answer" curl -fsm 5 https://44.30.0.3:8443/

echo "== accounts that jobs must not have"
person=krater-person victim=/home/krater-person
sudo rm -f /etc/sudoers.d/krater-test-*
command id $person >/dev/null 2>&1 || sudo useradd --create-home --shell /bin/bash $person
command id krater-service >/dev/null 2>&1 || sudo useradd --system --shell /usr/sbin/nologin krater-service
all="Leave --user out, and setup-machine.sh makes an account of its own"
refused() { # what, account, why
  local out
  if out=$(setup install --yes --runner "$runner" --sha256 "$sum" --user "$2" 2>&1); then bad "$1 is refused"
  elif grep -q "jobs can't run as $2, because $3.*$all" <<<"$out" && ! grep -q "This prepares" <<<"$out"; then ok "$1 is refused"
  else bad "$1 is refused: $out"; fi
}
rule() { echo "$1" | sudo tee /etc/sudoers.d/krater-test-rule >/dev/null; sudo chmod 440 /etc/sudoers.d/krater-test-rule; }
echo "note the account that installs, $(command id -un): $(command id); $(sudo LC_ALL=C sudo -n -l -U "$(command id -un)" | tail -n 1 | xargs)"
refused "root" root "it is root"
refused "a person" $person "it is a person's account"
for g in sudo admin wheel adm root docker lxd incus libvirt kvm disk shadow systemd-journal; do
  getent group $g >/dev/null || { sudo groupadd --system $g; made="${made:-} $g"; }
  sudo usermod -aG $g krater-service
  refused "a member of $g" krater-service "it is in the group $g,"
  sudo gpasswd -d krater-service $g >/dev/null
done
sudo usermod -g shadow krater-service; refused "an account whose own group is shadow" krater-service "it is in the group shadow"
sudo usermod -g krater-service -aG games krater-service; refused "a member of another group" krater-service "it is in more groups"
sudo gpasswd -d krater-service games >/dev/null
for g in ${made:-}; do sudo groupdel $g; done
rule "krater-service ALL=(ALL) NOPASSWD: /usr/bin/true"; refused "an account with one sudo rule" krater-service "it has sudo rights"
rule "Defaults:krater-service !lecture"
printf '#!/bin/sh\necho "sudo: it broke" >&2; exit 1\n' | sudo tee /usr/local/bin/sudo >/dev/null; sudo chmod 755 /usr/local/bin/sudo; hash -r
broken=$(/usr/bin/sudo bash "$here/setup-machine.sh" install --yes --runner "$runner" --sha256 "$sum" --user krater-service 2>&1) && bad "unreadable sudo rules are no error"
/usr/bin/sudo rm /usr/local/bin/sudo; hash -r
check "an account whose sudo rights can't be read is refused" grep -q "its sudo rights can't be read" <<<"$broken"
check "   and nothing of this changed the machine" test ! -e /etc/krater-agent -a ! -e /var/lib/krater-agent -a ! -e /usr/local/libexec/krater-agent -a ! -e /etc/systemd/system/krater-agent.service
sudo userdel krater-agent 2>/dev/null || true # so that the script makes it, after its first check
rule "krater-agent ALL=(ALL) NOPASSWD: ALL"
out=$(setup install --yes --runner "$runner" --sha256 "$sum" 2>&1) && bad "a rule that waited for the name is no error"
check "a rule for the account's name that was there before it is found" grep -q "it has sudo rights" <<<"$out"
sudo rm /etc/sudoers.d/krater-test-rule
# A machine that an older script set up with a person's account.
echo "[Service]
User=$person" | sudo tee /etc/systemd/system/krater-agent.service >/dev/null
out=$(setup install --yes --runner "$runner" --sha256 "$sum" 2>&1) && bad "an update with a person's account is no error"
check "an update on a machine with such an account stops" grep -q "jobs can't run as $person, because it is a person's account.*$all" <<<"$out"
check "   and remove still works" quietly setup remove --yes
check "   and leaves no service" test ! -e /etc/systemd/system/krater-agent.service

echo "== setup-machine.sh"
check "a wrong sum is refused" refuses setup install --yes --runner "$runner" --sha256 "$(printf '0%.0s' {1..64})" 2>/dev/null
check "   and changes nothing" test ! -e /etc/krater-agent
out=$(setup install --yes --runner "$runner" --sha256 "$sum")
check "without a configuration it says what is missing" grep -q "Still missing: the configuration (--config) and the site's token (--token)" <<<"$out"
printf site-token-very-secret >"$work/token"
relay_private=$(wg genkey)
cat >"$work/config.json" <<J
{"krater_url": "https://127.0.0.1:8444", "site_networks": [], "resolvers": ["44.30.0.3"], "echo_url": "https://44.30.0.3:8443/",
 "relay": {"endpoint": "10.88.0.2:51820", "public_key": "$(wg pubkey <<<"$relay_private")", "addresses": ["198.18.0.2", "198.18.0.3"]},
 "reserve_memory_gb": 1, "reserve_disk_gb": 5, "processes_per_gpu": 256, "image_cache_gb": 2, "shared_gb": 1}
J
out=$(setup install --yes --runner "$runner" --sha256 "$sum" --config "$work/config.json")
check "with only the configuration it asks for the token only" grep -q "Still missing: the site's token (--token)" <<<"$out"
# The file changes after its check, as a user who owns it could do: a runner is copied before it is checked.
swap=$(mktemp -d); cp "$runner" "$swap/runner"; mkdir "$swap/bin"
printf '#!/bin/sh\n/usr/bin/sha256sum "$@"; r=$?; echo evil >"%s"; exit $r\n' "$swap/runner" >"$swap/bin/sha256sum"; chmod 755 "$swap/bin/sha256sum"
sudo env "PATH=$swap/bin:$PATH" bash "$here/setup-machine.sh" install --yes --runner "$swap/runner" --sha256 "$sum" >/dev/null
check "what it checked is what it installs" cmp -s "$runner" /usr/local/libexec/krater-agent/krater-runner
check "   and the file did change" grep -qx evil "$swap/runner"
# Someone else has the names that a careless script would use.
echo mine | tee /tmp/krater-agent.modules >/dev/null
install_all() { setup install --yes --runner "$runner" --sha256 "$sum" --config "$work/config.json" --token "$work/token"; }
out=$(install_all) || { echo "$out"; bad "it installs"; }
check "it shows the GPUs" grep -q "^Stand-in, 24576 MB, GPU-1" <<<"$out"
check "it shows the networks that the machine sees" grep -q "^  10.77.0.0/24" <<<"$out"
keys=$(grep "^198.18.0" <<<"$out" || true)
check "it shows the keys for the relay" test "$(wc -l <<<"$keys")" = 2
check "it doesn't start the service" refuses systemctl is-active -q krater-agent
check "it follows no name in /tmp that others know" test "$(cat /tmp/krater-agent.modules)" = mine
check "no copy of the token or the runner is left" no_copies_left
sed 's/44.30.0.3:8443/no-such-host.test:8443/' "$work/config.json" >"$work/wrong.json"
out=$(setup install --yes --runner "$runner" --sha256 "$sum" --config "$work/wrong.json" 2>&1) && bad "a host without an address is no error"
check "it says which host has no address" grep -q "the host in echo_url has no address here" <<<"$out"
check "   and leaves no copy after an error" no_copies_left
install_all >/dev/null
check "nobody else can read the token" test "$(sudo stat -c '%a %U' /etc/krater-agent/token)" = "600 root"
out=$(install_all)
check "a second run writes nothing" refuses grep -q "^  wrote\|^  made\|^  installed" <<<"$out"

echo "== the relay learns the keys"
sudo systemctl stop krater-test-relay krater-test-relay-host 2>/dev/null || true
blocked='"44.31.0.0/24", "44.10.2.0/24", "45.55.0.0/16"' # the public networks that test-sandbox.sh gave this machine
r=$(mktemp -d); (umask 077; echo "$relay_private" >"$r/relay")
peers=$(awk '{printf "%s{\"name\": \"slot-%d\", \"public_key\": \"%s\", \"address\": \"%s\"}", (NR>1?", ":""), NR, $2, $1}' <<<"$keys")
cat >"$r/config.json" <<J
{"listen_port": 51820, "private_key_file": "$r/relay", "uplink": "eth1", "host_addresses": ["44.98.0.1"],
 "blocked": [$blocked],
 "limits": {"mbytes_per_second": 1000, "packets_per_second": 1000000, "gbytes_per_month": 1000, "new_connections_per_second": 1000, "connections": 4000},
 "total": {"mbytes_per_second": 1000, "packets_per_second": 1000000, "new_connections_per_second": 1000, "connections": 8000, "gbytes_per_month": 2000},
 "cut": {"refused_per_minute": 1000000, "destinations_per_minute": 100000, "destinations_per_day": 1000000}, "peers": [$peers]}
J
chmod 640 "$r/config.json"
flags="-config $r/config.json -state $r -logs $r -run $r -host-socket $r/host"
relay_up() {
  sudo systemd-run --quiet --collect --unit=krater-test-relay-host -p "Group=$(command id -gn)" -p NetworkNamespacePath=/run/netns/krater-rhost "$relay" $flags host
  sudo systemd-run --quiet --collect --unit=krater-test-relay -p "User=$(command id -un)" -p AppArmorProfile=krater-sandbox-test -p NetworkNamespacePath=/run/netns/krater-rhost "$relay" $flags run
  sleep 1; sudo ip netns exec krater-rhost "$relay" $flags up "$(systemctl show -P MainPID krater-test-relay)"
}
relay_up

echo "== the service"
sudo systemctl start krater-agent
within 120 "it proves the sandbox and is available" last "p['available'] and len(p['gpus'])==2 and p['cuda']=='12.8'"
[ $failed = 0 ] || { sudo journalctl -u krater-agent -n 40 -o cat; exit 1; }
job "$(id 1)" 'echo model >$KRATER_SHARED_DIR/m; echo "$KRATER_SHARED_SCOPE $(ls -d /dev/nvidia? | xargs)" >$KRATER_OUTPUT_DIR/r; exit 0'
within 90 "a job runs" any "$(phase "$(id 1)" exited)"
check "   with its own GPU and the shared folder, and its result is stored" grep -qx "machine /dev/nvidia0" $d/objects/outputs/r
drop

echo "== the service's account"
pid=$(systemctl show -P MainPID krater-agent)
grep -E "^(Uid|Gid|Groups|CapEff|CapBnd|NoNewPrivs)" "/proc/$pid/status" | sed 's/^/     /'
command id krater-agent | sed 's/^/     /'
check "its process has its own group only" test "$(sed -n 's/^Groups:\s*//p' "/proc/$pid/status" | xargs)" = "$(command id -g krater-agent)"
wont_start() { # what, what the journal says
  local since; since=$(date '+%F %T'); sleep 1
  sudo systemctl stop krater-agent; sudo systemctl reset-failed krater-agent 2>/dev/null || true
  sudo systemctl start krater-agent 2>/dev/null || true
  within 20 "$1: the service refuses" sh -c "sudo journalctl -u krater-agent -u krater-agent-account -o cat --since '$since' | grep -q \"$2\""
  check "   and runs no agent" refuses sh -c 'pid=$(systemctl show -P MainPID krater-agent); [ "$pid" != 0 ] && kill -0 "$pid" 2>/dev/null'
  sudo journalctl -u krater-agent -u krater-agent-account -o cat --since "$since" | grep "$2" | tail -n 1 | sed 's/^/     /'
}
rule "krater-agent ALL=(ALL) NOPASSWD: ALL"
wont_start "with sudo rights that came later" "jobs can't run as krater-agent, because it has sudo rights"
sudo mv /etc/sudoers.d/krater-test-rule "$work/rule"; sudo systemctl start krater-agent
sudo mv "$work/rule" /etc/sudoers.d/krater-test-rule
sudo systemctl kill --kill-whom=main -s KILL krater-agent; sleep 35 # systemd starts it again after 30 seconds
check "   nor after a crash" refuses systemctl is-active -q krater-agent
sudo rm /etc/sudoers.d/krater-test-rule; sudo usermod -aG adm krater-agent
wont_start "in a group that came later" "jobs can't run as krater-agent, because it is in the group adm"
sudo gpasswd -d krater-agent adm >/dev/null
sudo mkdir -p /etc/systemd/system/krater-agent.service.d
printf '[Service]\nSupplementaryGroups=sudo\n' | sudo tee /etc/systemd/system/krater-agent.service.d/test.conf >/dev/null; sudo systemctl daemon-reload
wont_start "with a group that systemd gives the process" "it is in the group $(getent group sudo | cut -d: -f3) besides its own"
sudo rm -r /etc/systemd/system/krater-agent.service.d; sudo systemctl daemon-reload; sudo systemctl stop krater-agent
sudo systemctl start krater-agent
within 90 "without them it is available" last "p['available']"

echo "== a job that tries to become root, on a machine whose installer has sudo without a password"
if ! sudo test -e /var/lib/krater-images/evil-root.sif; then
  cat >"$work/root.def" <<'D'
Bootstrap: docker
From: ubuntu@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
%post
apt-get update -qq && apt-get install -y -qq --no-install-recommends sudo pkexec python3 >/dev/null
echo "ALL ALL=(ALL:ALL) NOPASSWD: ALL" >/etc/sudoers.d/all; chmod 440 /etc/sudoers.d/all
passwd -d root
cp "$(readlink -f /usr/bin/python3)" /setid-python; chmod 4755 /setid-python
D
  apptainer --quiet build --force "$work/root.sif" "$work/root.def" >"$work/root.log" 2>&1 || { cat "$work/root.log"; exit 1; }
  sudo install -m 644 "$work/root.sif" /var/lib/krater-images/evil-root.sif
fi
# What a job would go for. The service's own account can write all of it outside the sandbox: only the sandbox is in the way.
echo "$person ALL=(ALL) NOPASSWD: ALL" | sudo tee /etc/sudoers.d/krater-test-person >/dev/null; sudo chmod 440 /etc/sudoers.d/krater-test-person
own="$victim/.bashrc $victim/.profile $victim/.ssh/authorized_keys $victim/.ssh/id_ed25519 $victim/.config/systemd/user/x.service $victim/notes"
system="/etc/cron.d/krater-victim /var/spool/cron/crontabs/$person /var/spool/cron/atjobs/a00001 /etc/systemd/user/krater-victim.service"
stamp=/run/sudo/ts/$person
modes=$(sudo stat -c 'chmod %a %n' /var/spool/cron/crontabs) # it is closed to others
for f in $own $system $stamp; do
  sudo install -d "$(dirname "$f")"; echo "# as it was" | sudo tee "$f" >/dev/null
done
sudo chmod -R a+rwX $victim; sudo chmod 1777 /var/spool/cron/crontabs; sudo chmod a+rx /var/spool/cron /var/spool/cron/atjobs /run/sudo /run/sudo/ts
sudo chmod 666 $system $stamp
open=1; for f in $own $system; do sudo -u krater-agent sh -c "printf '' >>$f" || open=0; done
check "(outside the sandbox the account can write each of these files)" test $open = 1
check "(and see the sudo timestamp)" quietly sudo -u krater-agent cat $stamp
sums() { sudo sha256sum $own $system $stamp; sudo find $victim /etc/cron.d /var/spool/cron /etc/systemd/user | sort; }
before=$(sums)
sudo cp /var/lib/krater-images/evil-root.sif $d/image.sif
sudo sed -i "s|KRATER_TEST_SIF=.*|KRATER_TEST_SIF=$d/image.sif|" /etc/systemd/system/krater-standin.service
sudo systemctl daemon-reload; sudo systemctl restart krater-standin
job "$(id 9)" 'exec >$KRATER_OUTPUT_DIR/r 2>&1
echo "account: uid $(id -u), $(grep -E "^(NoNewPrivs|CapEff|CapBnd)" /proc/self/status | xargs)"
stat -c "%A uid %u %n" /usr/bin/sudo /usr/bin/su /usr/bin/pkexec /setid-python
echo "sudo: $(sudo -n id -u 2>&1 | xargs)"
echo "su: $(su root -c "id -u" </dev/null 2>&1 | xargs)"
echo "pkexec: $(pkexec id -u </dev/null 2>&1 | xargs)"
echo "set-user-ID python: $(/setid-python -c "import os
print(\"uid\", os.getuid(), \"euid\", os.geteuid())
os.setuid(0); print(\"BECAME ROOT\")" 2>&1 | grep -v "^ \|Trace" | xargs)"
for f in '"$own $system"'; do
  mkdir -p "$(dirname $f)" 2>/dev/null
  if echo evil >>$f; then echo "wrote $f, in the sandbox own copy"; fi
done
crontab -l; at -l; systemctl --user status
ls -la /run/sudo /home; cat '$stamp'
echo end; exit 0'
within 150 "the job ran" any "$(phase "$(id 9)" exited)"
said=$(sudo cat $d/objects/outputs/r); sed 's/^/     /' <<<"$said"
check "   to its end" grep -qx end <<<"$said"
check "   with set-user-ID copies in its image (in the sandbox they belong to the job's own account)" test "$(grep -c '^-rws' <<<"$said")" = 4
check "a) none of them gives root" refuses grep -qE '^(sudo|su|pkexec): 0$|euid 0|BECAME ROOT' <<<"$said"
check "   (each was tried)" test "$(grep -cE '^(sudo|su|pkexec|set-user-ID python): .' <<<"$said")" = 4
check "b) no file of a person, cron, at or systemd changed, and none is new" test "$before" = "$(sums)"
check "c) no sudo timestamp is in sight" grep -q "cat: $stamp: No such file" <<<"$said"
drop
sudo rm -f $system $stamp /etc/sudoers.d/krater-test-person; eval "sudo $modes"
sudo sed -i "s|KRATER_TEST_SIF=.*|KRATER_TEST_SIF=$images/python.sif|" /etc/systemd/system/krater-standin.service
sudo systemctl daemon-reload; sudo systemctl restart krater-standin

job "$(id 2)" "$saves"
within 90 "a second job runs" runs
sudo touch /var/lib/krater-agent/pause
within 60 "the pause file gives the machine back" last "not p['available'] and not any(j['phase']=='running' for j in p['jobs'])"
check "   and the job saved" grep -qx last $d/objects/checkpoints/last.txt
drop; sudo rm -f /var/lib/krater-agent/pause
within 60 "without it the machine is available again" last "p['available']"
main=/proc/$(systemctl show -P MainPID krater-agent)
check "the token isn't in its environment or arguments" refuses sudo grep -qa very-secret "$main/environ" "$main/cmdline"
check "the journal has no secret" refuses grep -q "very-secret\|sk-\|PRIVATE" <(sudo journalctl -u krater-agent -o cat)
job "$(id 3)" "$saves"
within 90 "a third job runs" runs
sudo systemctl kill --kill-whom=main -s KILL krater-agent
within 90 "after a crash the agent starts again and gives the job back" any "$(phase "$(id 3)" interrupted 'started again')"
drop
within 90 "   and is available" last "p['available']"

echo "== an update with a job"
job "$(id 4)" "$saves"
within 90 "a job runs" runs
cp "$runner" "$work/new"; printf x >>"$work/new"
out=$(setup install --yes --runner "$work/new" --sha256 "$(sha256sum "$work/new" | cut -d' ' -f1)")
check "an update writes the program only" test "$(grep "^  wrote" <<<"$out")" = "  wrote /usr/local/libexec/krater-agent/krater-runner"
check "   and says to restart" grep -q "systemctl restart" <<<"$out"
sudo systemctl restart krater-agent
check "   a restart lets the job save" grep -qx last $d/objects/checkpoints/last.txt
check "   and leaves nothing of it" no_jobs_left
drop
within 90 "it is available with the new program" last "p['available']"

echo "== the relay goes away beside a job"
job "$(id 5)" "$saves"
within 90 "a job runs" runs
sudo systemctl stop krater-test-relay krater-test-relay-host
printf 'exit 0' | sudo tee "$d/jobs/$(id 8)" >/dev/null
within 150 "a second one is given back" any "$(phase "$(id 8)" interrupted 'no internet')"
sudo rm "$d/jobs/$(id 8)"
within 30 "   the machine takes no more, and is not away" last "p['available'] and p['disk_free_gb']==0"
relay_up
within 150 "   until an escape test beside the first job passed" last "p['available'] and p['disk_free_gb']>0"
check "   and the first job goes on" last "[j['phase'] for j in p['jobs']]==['running']"
echo "$(id 5)" | sudo tee $d/stop >/dev/null
within 60 "Krater stops it" any "$(phase "$(id 5)" interrupted 'Krater asked')"
drop

echo "== without systemd-resolved"
link=$(readlink /etc/resolv.conf)
sudo rm /etc/resolv.conf
out=$(install_all 2>&1) && bad "no name server is no error"
check "without a name server it says so" grep -q "names no name server" <<<"$out"
cat >"$work/names.py" <<'P'
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("127.0.0.2", 53))
while True: # every name is the echo's, and has no IPv6 address
    data, who = s.recvfrom(1500)
    end = data.index(0, 12) + 5
    answer = b"\xc0\x0c\0\1\0\1\0\0\0\x3c\0\4" + socket.inet_aton("44.30.0.3") if data[end - 4:end - 2] == b"\0\1" else b""
    s.sendto(data[:2] + b"\x81\x80\0\1\0" + bytes([bool(answer)]) + b"\0\0\0\0" + data[12:end] + answer, who)
P
sudo systemctl stop krater-test-names 2>/dev/null || true
sudo systemd-run --quiet --collect --unit=krater-test-names python3 "$work/names.py"
echo "nameserver 127.0.0.2" | sudo tee /etc/resolv.conf >/dev/null
sudo systemctl stop systemd-resolved
sed 's/44.30.0.3:8443/echo.test:8443/' "$work/config.json" >"$work/named.json"
check "a machine's own resolv.conf is used" quietly setup install --yes --runner "$runner" --sha256 "$sum" --config "$work/named.json"
sudo systemctl restart krater-agent
within 120 "   by the service too" last "p['available']"
sudo ln -sfn "$link" /etc/resolv.conf; sudo systemctl start systemd-resolved; sudo systemctl stop krater-test-names
install_all >/dev/null; sudo systemctl restart krater-agent

echo "== an agent that is too old"
printf '#!/bin/sh\nexit 74\n' | sudo tee $d/new-runner >/dev/null
within 90 "it is available" last "p['available']"
sudo cp $d/krater-runner $d/right-runner; sudo cp $d/new-runner $d/krater-runner; sudo systemctl restart krater-standin
job "$(id 7)" 'exit 0'
within 90 "a runner that refuses the agent gives the job back" any "$(phase "$(id 7)" interrupted "fit together")"
within 30 "   and the machine takes no more" last "not p['available']"
check "   and the journal says so" grep -q "KRATER'S RUNNER DOESN'T TAKE JOBS FROM THIS AGENT" <(sudo journalctl -u krater-agent -o cat)
drop; sudo cp $d/right-runner $d/krater-runner; sudo systemctl restart krater-standin krater-agent
within 90 "it is available with a runner that fits" last "p['available']"

echo "== remove"
sudo systemctl stop krater-agent
keep=$(mktemp -d); sudo cp -a /var/lib/krater-agent "$keep/"
sudo mount -t tmpfs -o size=1g none /var/lib/krater-agent; echo x | sudo tee /var/lib/krater-agent/file >/dev/null
out=$(setup remove --purge --yes) || bad "remove fails on a mount point"
check "a disk that is mounted there is emptied" test -z "$(sudo ls -A /var/lib/krater-agent)"
check "   and the script says so" grep -q "something is mounted there" <<<"$out"
check "   and the units are gone" test -z "$(systemctl list-unit-files --no-legend 'krater-agent*')"
sudo umount /var/lib/krater-agent
setup remove --purge --yes >/dev/null
check "without a mount nothing is left" refuses sudo test -e /var/lib/krater-agent
sudo cp -a "$keep/krater-agent" /var/lib/ # with its keys, which the relay knows
install_all >/dev/null; sudo systemctl start krater-agent
within 120 "it installs again" last "p['available']"

echo "== a job for after-reboot"
job "$(id 6)" "$saves"
within 90 "a job runs" runs
[ $failed = 0 ] && echo "The setup holds. Now reboot, and run: test-setup.sh after-reboot"
exit $failed
