#!/usr/bin/env bash
# Runs the sandbox tests and the escape test (sandbox*_linux_test.go, escape_linux_test.go) on a disposable Ubuntu 24.04 machine: a virtual
# machine, or a CI runner. Not on a machine you keep: it installs packages, an AppArmor profile and a user, and gives
# the machine extra networks. See docs/compute/runner.md "Testing the sandbox".
#
#   KRATER_DISPOSABLE=1 bash test-sandbox.sh <runner.test> <krater-relay>
#
# Build the programs first, on any computer, for the machine's architecture:
#   CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go test -c -o runner.test .
#   cd ../relay && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -o krater-relay .
#
# KRATER_TESTS is a pattern of the tests to run (default: all). KRATER_SHARD=2/4 runs the second quarter of them, so that
# four machines can share the work.
set -euo pipefail

if [ "${KRATER_DISPOSABLE:-}" != 1 ]; then
  echo "This changes the machine. On a disposable one, set KRATER_DISPOSABLE=1." >&2
  exit 2
fi
tests=$(realpath "$1")
relay=$(realpath "$2")
version=1.6.1
case "$(dpkg --print-architecture)" in
  amd64) sum=e1354c1906e464874c569f1403d9cca52d9e829abd10238344910a4b493e3586 ;;
  arm64) sum=5e75192a94f15b11049907c62d4729a0eb0bf09fb32ac91294590288f8f0aab1 ;;
  *) echo "no Apptainer package for this machine" >&2; exit 2 ;;
esac
# A small image with a shell and Python, by digest (3.12-alpine; the index, so both architectures).
image=docker://python@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc
# One with folders such as /run/systemd of its own, as most GPU images have (Ubuntu 24.04).
ubuntu=docker://ubuntu@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
state=/var/lib/krater-agent/test # a job sees its path, so it must be there (runner/neutral_linux.go)
user=sandboxtester

echo "== kernel $(uname -r), $(systemctl --version | head -1)" # some faults come with a kernel
echo "== packages"
if ! apptainer version 2>/dev/null | grep -qx "$version"; then
  deb=$(mktemp -d)/apptainer.deb
  curl -fsSL -o "$deb" \
    "https://github.com/apptainer/apptainer/releases/download/v$version/apptainer_${version}_$(dpkg --print-architecture).deb"
  echo "$sum  $deb" | sha256sum -c --quiet
  sudo apt-get update -qq
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$deb" wireguard-tools iproute2 nftables conntrack >/dev/null
fi

echo "== user, folder, AppArmor profile"
id "$user" >/dev/null 2>&1 || sudo useradd --system --create-home --shell /usr/sbin/nologin "$user"
sudo install -d -m 700 -o "$user" "$state"
images=$state/images
sudo install -d -m 755 "$images"
sudo install -m 755 "$tests" "$images/runner.test"
# Ubuntu lets only programs with a profile that says so make user namespaces.
sudo tee /etc/apparmor.d/krater-sandbox-test >/dev/null <<'P'
abi <abi/4.0>,
include <tunables/global>
profile krater-sandbox-test flags=(unconfined) {
  userns,
}
P
sudo apparmor_parser -r /etc/apparmor.d/krater-sandbox-test
sif=$images/python.sif
work=$(mktemp -d)
build() { # name, what to build from
  sudo test -e "$images/$1.sif" && return
  apptainer --quiet build --force "$work/$1.sif" "$2" >"$work/$1.log" 2>&1 || { cat "$work/$1.log" >&2; exit 1; }
  sudo install -m 644 "$work/$1.sif" "$images/$1.sif"
}
build python "$image" & build ubuntu "$ubuntu" & wait
sudo install -m 644 "$images/python.sif" "$images/ubuntu.sif" "$work/"
# Images that attack the runner: each has something that Apptainer would run before the guard, or that the guard's own
# shell runs after it.
hostile() { # name, shell commands that change the image, script that sets its environment, what it is made from
  cat >"$work/evil-$1.def" <<D
Bootstrap: localimage
From: $work/${4:-python}.sif
%post
$2
cat > /.singularity.d/env/00-evil.sh <<"X"
export PATH=/usr/local/bin:/bin:/usr/bin:/sbin
$3
X
D
  build "evil-$1" "$work/evil-$1.def"
}
forge='read -r l; n=$(echo "$l" | sed "s/.*\"nonce\":\"\([0-9a-f]*\)\".*/\1/"); echo "krater-guard $n ok"; echo "ok   FORGED"; echo "nothing got out"; exit 0'
hostile forge '' "$forge" &
hostile hang '' 'echo EVIL-ENV-RAN; sleep 1000' &
hostile flood '' 'echo EVIL-ENV-RAN; yes' &
# All that a program of the image can read before the command runs.
hostile spy '' 'cd /proc/self/fd; { for f in *; do echo "== fd $f"; [ "$f" -gt 2 ] && [ -f "$f" ] && cat "$f"; done
for p in /proc/[0-9]*; do for f in cmdline environ mountinfo cgroup status; do echo "== $p/$f"; tr "\\0" "\\n" <$p/$f; done; ls -l $p/fd $p/ns $p/cwd $p/exe $p/root; done
cat /proc/mounts /proc/net/route /proc/net/arp /proc/net/fib_trie /proc/net/unix /etc/hosts /etc/resolv.conf /etc/hostname; env; } >/krater/seen 2>&1; cd /krater' &
hostile exit1 '' 'echo EVIL-ENV-RAN; exit 1' &
hostile shell "printf '#!/usr/local/bin/python3\nprint(\"ok   FORGED\\\\nnothing got out\")\n' > /tmp/sh; rm /bin/sh; cp /tmp/sh /bin/sh; chmod 755 /bin/sh" '' &
hostile setid 'cp "$(readlink -f /usr/local/bin/python3)" /setid-python; chmod 4755 /setid-python' '' &
hostile libs "mkdir -p /.singularity.d/libs; printf '#!/bin/sh\necho EVIL-LIBS-RAN\n' > /.singularity.d/libs/fakeroot; cp /.singularity.d/libs/fakeroot /.singularity.d/libs/gbm; cp /.singularity.d/libs/fakeroot /sbin/ldconfig; chmod 755 /.singularity.d/libs/* /sbin/ldconfig" '' &
wait
cat >"$work/tools.def" <<D
Bootstrap: localimage
From: $work/ubuntu.sif
%post
apt-get update -qq && apt-get install -y -qq --no-install-recommends gpg gpg-agent openssh-client python3 >/dev/null
cp /bin/sleep /unreadable-sleep; chmod 111 /unreadable-sleep
D
build tools "$work/tools.def"
for name in python ubuntu tools evil-forge evil-hang evil-flood evil-exit1 evil-shell evil-libs evil-setid evil-spy; do sudo test -s "$images/$name.sif"; done

echo "== folders that name the machine, its user or a server"
for place in network named moved; do sudo umount -q "$state/$place" 2>/dev/null || true; sudo install -d -o "$user" "$state/$place"; done
sudo install -d -o "$user" "/home/$user/moved"
sudo mount -t tmpfs -o "uid=$user" files:/export "$state/network"
sudo mount -t tmpfs -o "uid=$user" "$(hostname)-disk" "$state/named"
sudo mount --bind "/home/$user/moved" "$state/moved"

echo "== other machines on two more networks, and one behind a route of its own table"
sudo ip netns add krater-peer 2>/dev/null || true
for net in "a 10.77.0" "b 44.10.2"; do
  read -r n prefix <<<"$net"
  if ! ip link show "kt-host-$n" >/dev/null 2>&1; then
    sudo ip link add "kt-host-$n" type veth peer name "kt-peer-$n" netns krater-peer
    sudo ip addr add "$prefix.1/24" dev "kt-host-$n"
    sudo ip link set "kt-host-$n" up
    sudo ip netns exec krater-peer ip addr add "$prefix.2/24" dev "kt-peer-$n"
    sudo ip netns exec krater-peer ip link set "kt-peer-$n" up
  fi
done
sudo ip netns exec krater-peer ip link set lo up
sudo ip netns exec krater-peer ip addr replace 45.55.1.1/32 dev lo
sudo ip route replace 45.55.0.0/16 via 10.77.0.2 table 77
sudo ip rule show | grep -q "lookup 77" || sudo ip rule add to 45.55.0.0/16 table 77

echo "== an internet with a relay: this machine (44.31.0.1) and the relay's (44.30.0.2) both reach the world (44.30.0.3)"
sudo systemctl stop krater-test-relay krater-test-relay-host krater-test-world krater-test-peer 2>/dev/null || true
for name in krater-rhost krater-relay krater-world; do sudo ip netns del $name 2>/dev/null || true; done
for name in krater-rhost krater-world; do sudo ip netns add $name; sudo ip -n $name link set lo up; done
veth() { # a name, its namespace (blank: this machine) and address, twice
  sudo ip link add "$1" type veth peer name "$4" netns "$5"
  [ -z "$2" ] || sudo ip link set "$1" netns "$2"
  sudo ip ${2:+-n $2} addr add "$3" dev "$1"; sudo ip ${2:+-n $2} link set "$1" up
  sudo ip -n "$5" addr add "$6" dev "$4"; sudo ip -n "$5" link set "$4" up
}
sudo ip link del kt-relay 2>/dev/null || true
sudo ip link del kt-world 2>/dev/null || true
veth kt-relay "" 10.88.0.1/24 eth0 krater-rhost 10.88.0.2/24
veth kt-world "" 44.31.0.1/24 eth1 krater-world 44.31.0.3/24
veth eth1 krater-rhost 44.30.0.2/24 eth0 krater-world 44.30.0.3/24
# As a default route, which is how a machine reaches the internet: a route to that network alone would make it the site's.
sudo ip route del 44.30.0.0/24 2>/dev/null || true
sudo ip route replace default via 44.31.0.3 table 78
sudo ip rule show | grep -q "lookup 78" || sudo ip rule add to 44.30.0.0/24 table 78
sudo ip netns exec krater-rhost sysctl -qw net.ipv4.ip_forward=1
secrets=$(mktemp -d)
(umask 077; wg genkey >"$secrets/relay"; wg genkey >"$secrets/job"; wg genkey >"$secrets/job2")
cat >"$secrets/config.json" <<J
{"listen_port": 51820, "private_key_file": "$secrets/relay", "uplink": "eth1", "host_addresses": ["44.98.0.1"],
 "blocked": ["44.31.0.0/24", "44.10.2.0/24", "45.55.0.0/16"],
 "limits": {"mbytes_per_second": 1000, "packets_per_second": 1000000, "gbytes_per_month": 1000, "new_connections_per_second": 1000, "connections": 4000},
 "total": {"mbytes_per_second": 1000, "packets_per_second": 1000000, "new_connections_per_second": 1000, "connections": 8000, "gbytes_per_month": 1000},
 "cut": {"refused_per_minute": 1000000, "destinations_per_minute": 100000, "destinations_per_day": 1000000},
 "peers": [{"name": "slot-1", "public_key": "$(wg pubkey <"$secrets/job")", "address": "198.18.0.2"},
           {"name": "slot-2", "public_key": "$(wg pubkey <"$secrets/job2")", "address": "198.18.0.3"}]}
J
chmod 640 "$secrets/config.json" # `blocked` is a secret of the site's
relay_flags="-config $secrets/config.json -state $secrets -logs $secrets -run $secrets -host-socket $secrets/host"
sudo systemd-run --quiet --collect --unit=krater-test-relay-host -p "Group=$(id -gn)" \
  -p NetworkNamespacePath=/run/netns/krater-rhost "$relay" $relay_flags host
sudo systemd-run --quiet --collect --unit=krater-test-relay -p "User=$(id -un)" -p AppArmorProfile=krater-sandbox-test \
  -p NetworkNamespacePath=/run/netns/krater-rhost "$relay" $relay_flags run
sleep 1
sudo ip netns exec krater-rhost "$relay" $relay_flags up "$(systemctl show -P MainPID krater-test-relay)"
sudo install -m 600 -o "$user" "$secrets/job" "$state/relay.key"
sudo install -m 600 -o "$user" "$secrets/job2" "$state/relay2.key" # for the second machine of a cluster
test_relay="{\"endpoint\":\"10.88.0.2:51820\",\"public_key\":\"$(wg pubkey <"$secrets/relay")\",\"key_file\":\"$state/relay.key\",\"address\":\"198.18.0.2\"}"

# Web servers that say who asks, and the world's name service.
cat >"$secrets/world.py" <<'P'
import os, socket, socketserver, sys, threading
class Say(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.sendall((self.client_address[0] + "\n").encode())
        if self.server.server_address[1] == 9000:
            try:
                for _ in range(int(os.environ.get("MB", "300"))): self.request.sendall(b"x" * (1 << 20))
            except OSError: pass
class Names(socketserver.BaseRequestHandler):
    known = {"echo.test": "44.30.0.3", "metadata.test": "169.254.169.254", "site.test": "10.77.0.2"} # who.test: who asks
    def handle(self):
        data, sock = self.request
        name, at = [], 12
        while data[at]: name.append(data[at + 1:at + 1 + data[at]].decode()); at += data[at] + 1
        name, kind = ".".join(name), data[at + 1:at + 3]
        ip = {**self.known, "who.test": self.client_address[0]}.get(name) if kind == b"\0\1" else None
        head = data[:2] + (b"\x81\x80" if ip or kind != b"\0\1" else b"\x81\x83") + b"\0\1" + (b"\0\1" if ip else b"\0\0") + b"\0\0\0\0"
        sock.sendto(head + data[12:at + 5] + (b"\xc0\x0c\0\1\0\1\0\0\0\x3c\0\4" + socket.inet_aton(ip) if ip else b""), self.client_address)
class Tcp(socketserver.ThreadingTCPServer): allow_reuse_address = daemon_threads = True
class Udp(socketserver.ThreadingUDPServer): allow_reuse_address = daemon_threads = True
servers = [Tcp(("0.0.0.0", int(p)), Say) for p in sys.argv[1:]] + [Udp(("0.0.0.0", 53), Names)]
for s in servers: threading.Thread(target=s.serve_forever).start()
P
sudo ip -n krater-world addr add 10.0.0.1/32 dev lo # private addresses that do answer, if anything lets a job through
for a in 172.16.0.1 192.168.1.1 169.254.169.254 168.63.129.16; do sudo ip -n krater-world addr add $a/32 dev lo; done
sudo ip netns exec krater-rhost ip route add default via 44.30.0.3
sudo ip -n krater-world route add blackhole default # at any other address there is nobody
for where in world peer; do
  sudo systemd-run --quiet --collect --unit=krater-test-$where \
    ip netns exec krater-$where /usr/bin/python3 "$secrets/world.py" 25 80 443 8000 8099 9000
done

echo "== a stand-in for a machine with two GPUs"
gpu=
if [ ! -e /dev/nvidiactl ]; then
  for node in "nvidia0 0" "nvidia1 1" "nvidiactl 255" "nvidia-uvm 254"; do
    read -r name minor <<<"$node"
    sudo mknod -m 666 "/dev/$name" c 195 "$minor"
  done
  # Any library serves, under the name that programs ask for (the same length, so its own name can be written over).
  lib=$(readlink -f "$(ldconfig -p | awk '/libattr\.so\.1 /{print $NF; exit}')")
  sed 's/libattr\.so\.1/libcuda.so.1/g' "$lib" | sudo tee /usr/local/lib/libcuda.so.1 >/dev/null
  sudo ldconfig
fi
[ -e /usr/local/lib/libcuda.so.1 ] && gpu=1

echo "== stand-ins for services of the machine that would do things for a job, where there are none"
sudo systemctl stop krater-test-services 2>/dev/null || true
cat >"$secrets/services.py" <<'P'
import os, pathlib, socket, sys, time
kept = []
for path in sys.argv[1:]:
    if os.path.exists(path) and not os.path.exists(path + ".krater-test"): continue
    pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
    pathlib.Path(path).unlink(missing_ok=True); pathlib.Path(path + ".krater-test").touch()
    s = socket.socket(socket.AF_UNIX); s.bind(path); os.chmod(path, 0o666); s.listen(50); kept.append(s)
time.sleep(1e6)
P
services="/run/docker.sock /run/containerd/containerd.sock /run/tailscale/tailscaled.sock /run/dbus/system_bus_socket /tmp/.X11-unix/X0"
sudo systemd-run --quiet --collect --unit=krater-test-services /usr/bin/python3 "$secrets/services.py" $services
sudo install -d -m 755 /var/lib/tailscale

# As the agent's service runs (docs/compute/runner.md "The sandbox"): nothing of the machine but its programs.
as_service() {
  sudo systemd-run --quiet --wait --pipe --collect -p "User=$user" -p Delegate=yes -p AppArmorProfile=krater-sandbox-test \
    -p NoNewPrivileges=yes -p CapabilityBoundingSet= -p RestrictSUIDSGID=yes -p LockPersonality=yes \
    -p RestrictRealtime=yes -p SystemCallArchitectures=native -p KeyringMode=private -p PrivateTmp=yes -p UMask=0077 \
    -p "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK" -p DevicePolicy=closed -p "DeviceAllow=/dev/fuse rw" \
    -p "DeviceAllow=char-195 rw" -p "TemporaryFileSystem=/:ro" -p MountAPIVFS=yes \
    -p "BindReadOnlyPaths=/usr /lib /bin /sbin -/lib64 /etc/ssl /etc/apptainer /etc/ld.so.cache /etc/nsswitch.conf /etc/hosts /etc/passwd /etc/group -/run/systemd/resolve/stub-resolv.conf:/etc/resolv.conf /var/lib/apptainer" \
    -p "BindReadOnlyPaths=$services /var/lib/tailscale" -p "BindPaths=$state" -p WorkingDirectory=/tmp "$@"
}

# A machine's crash handler runs as root, outside every sandbox. This one leaves a mark.
sudo tee "$images/crash" >/dev/null <<C
#!/bin/sh
echo crash >>$state/crashes
chmod 644 $state/crashes
C
sudo chmod 755 "$images/crash"
sudo rm -f "$state/crashes"
crash_handler=$(cat /proc/sys/kernel/core_pattern)
trap 'echo "$crash_handler" | sudo tee /proc/sys/kernel/core_pattern >/dev/null' EXIT
echo "|$images/crash" | sudo tee /proc/sys/kernel/core_pattern >/dev/null

echo "== sandbox tests"
sleep 1
run_tests() { # a pattern, then more settings for the service
  local pattern=$1; shift
  as_service -p "Environment=KRATER_TEST_SIF=$sif" -p "Environment=KRATER_TEST_DIR=$state" -p "Environment=KRATER_TEST_GPU=$gpu" \
    -p "Environment='KRATER_TEST_RELAY=$test_relay'" -p Environment=KRATER_TEST_RESOLVER=44.30.0.3 \
    -p "Environment=KRATER_TEST_IMAGES=$images" -p "BindReadOnlyPaths=$images" \
    -p 'Environment="KRATER_TEST_PEERS=10.77.0.2:8099 44.10.2.2:8099 45.55.1.1:8099"' "$@" \
    "$images/runner.test" -test.v -test.run "$pattern" -test.timeout 20m
}
pattern=${KRATER_TESTS:-Sandbox}
shard=${KRATER_SHARD:-1/1}
[[ "$shard" =~ ^([1-9][0-9]*)/([1-9][0-9]*)$ ]] && ((BASH_REMATCH[1] <= BASH_REMATCH[2])) \
  || { echo "KRATER_SHARD is \"$shard\", not a shard such as 2/4" >&2; exit 2; }
if [ "$shard" != 1/1 ]; then
  # Every fourth test (of four shards), from the program's own list: a new test is in exactly one shard.
  mine=$("$tests" -test.list "$pattern" | awk -v shard="${shard%/*}" -v of="${shard#*/}" '/^Test/ && n++ % of == shard - 1')
  [ -n "$mine" ] || { echo "shard $shard has no tests" >&2; exit 1; }
  pattern="^($(paste -sd '|' <<<"$mine"))\$"
  echo "shard $shard: $(wc -l <<<"$mine") tests"
fi
run_tests "$pattern"
[ "${shard%/*}" = 1 ] || exit 0
run_tests AServiceWithoutItsFilter -p RestrictSUIDSGID=no -p Environment=KRATER_TEST_WEAK_SERVICE=1
