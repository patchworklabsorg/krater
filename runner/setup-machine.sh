#!/usr/bin/env bash
# Prepares a partner's machine for Krater's jobs, or removes that again (docs/compute/partner.md "Setting up a machine").
# Run it as root, once, and again for each update. It says what it will change and asks first. It opens no port, changes
# no firewall, gives nobody sudo rights, and doesn't start the service.
#
#   sudo bash setup-machine.sh install --runner <krater-runner> --sha256 <its sum> [--config <file>] [--token <file>]
#   sudo bash setup-machine.sh remove [--purge]
#
#   --user <name>   the account that jobs run as (default krater-agent, made if it isn't there). Never a person's, and
#                   never one with sudo rights or a group that gives root
#   --yes           don't ask
#   --purge         also remove the agent's folder: the machine's keys for the relay, images, and projects' shared files
set -euo pipefail

name=krater-agent
etc=/etc/$name state=/var/lib/$name bin=/usr/local/libexec/$name
unit=/etc/systemd/system/$name.service devices=/etc/systemd/system/$name-devices.service
account=/etc/systemd/system/$name-account.service
apparmor=/etc/apparmor.d/$name modules=/etc/modules-load.d/$name.conf
apptainer=1.6.1
case "$(dpkg --print-architecture 2>/dev/null)" in
  amd64) apptainer_sum=e1354c1906e464874c569f1403d9cca52d9e829abd10238344910a4b493e3586 ;;
  arm64) apptainer_sum=5e75192a94f15b11049907c62d4729a0eb0bf09fb32ac91294590288f8f0aab1 ;;
  *) apptainer_sum= ;;
esac

stop() { echo "$name: $*" >&2; exit 1; }
sure() {
  [ -n "$yes" ] && return
  read -r -p "$1 [y/N] " answer </dev/tty || answer=
  [ "$answer" = y ] || stop "nothing was changed"
}
tmp=
trap '[ -z "$tmp" ] || rm -rf "$tmp"' EXIT # it can hold the token
changed=
put() { # path, mode, group; the content comes on stdin. Writes only what is different.
  local new=$tmp/new; cat >"$new"
  if ! cmp -s "$new" "$1" || [ "$(stat -c '%a %U:%G' "$1")" != "$2 root:$3" ]; then
    install -D -m "$2" -o root -g "$3" "$new" "$1"
    echo "  wrote $1"; changed=1
  fi
}

action=${1:-}; shift || true
runner= sum= config= token= user= yes= purge=
while [ $# -gt 0 ]; do
  case "$1" in
    --yes) yes=1; shift; continue ;;
    --purge) purge=1; shift; continue ;;
    --runner | --sha256 | --config | --token | --user) [ $# -ge 2 ] || stop "$1 needs a value" ;;
    *) stop "unknown option $1" ;;
  esac
  case "$1" in
    --runner) runner=$2 ;; --sha256) sum=$2 ;; --config) config=$2 ;; --token) token=$2 ;; --user) user=$2 ;;
  esac
  shift 2
done
[ "$(id -u)" = 0 ] || stop "run it as root"
# An update keeps the account of the first time.
[ -n "$user" ] || user=$(sed -n 's/^User=//p' "$unit" 2>/dev/null || true)
[ -n "$user" ] || user=krater-agent

if [ "$action" = remove ]; then
  sure "Stop $name and remove its service, configuration and token${purge:+, and all of $state}?"
  systemctl disable --now $name.service $name-devices.service $name-account.service 2>/dev/null || true
  if [ -e "$apparmor" ]; then apparmor_parser -R "$apparmor" 2>/dev/null || true; fi
  rm -rf "$unit" "$devices" "$account" "$apparmor" "$modules" "$etc" "$bin"
  [ -z "$purge" ] || rm -rf "$state" 2>/dev/null || true # a disk that is mounted there is emptied, and its folder stays
  systemctl daemon-reload
  echo "Removed. Still here:"
  if [ -z "$purge" ]; then
    echo "  $state (remove it with --purge)"
  elif [ -e "$state" ]; then
    echo "  $state, with $(find "$state" -mindepth 1 | wc -l) files in it: something is mounted there. Unmount it, then remove the folder"
  fi
  echo "  the account $user, if this script made it: userdel $user"
  echo "  the packages apptainer, wireguard-tools, nftables and iproute2"
  exit 0
fi
[ "$action" = install ] || { sed -n '2,/^set /p' "$0" | sed '$d; s/^# \{0,1\}//'; exit 1; }

# --- what must be true before anything changes ---
. /etc/os-release
[ "$ID $VERSION_ID" = "ubuntu 24.04" ] || stop "this is $PRETTY_NAME; only Ubuntu 24.04 is tested"
[ -n "$apptainer_sum" ] || stop "there is no Apptainer package for this kind of processor"
[ "$(stat -f -c %T /sys/fs/cgroup)" = cgroup2fs ] || stop "this machine doesn't use cgroup v2 alone"
[ -x /usr/bin/nvidia-smi ] || stop "there is no /usr/bin/nvidia-smi: install the GPU driver first"
[ -f "$runner" ] || stop "--runner must name the krater-runner program"
# What is checked is what is installed: a copy that only root can change.
tmp=$(mktemp -d)
cp -- "$runner" "$tmp/runner"
echo "$sum  $tmp/runner" | sha256sum -c --status 2>/dev/null || stop "$runner doesn't have the sum that --sha256 gives"
# The service gets the file itself: with systemd-resolved that is the one that names its stub.
resolv=$(realpath -e /etc/resolv.conf 2>/dev/null) && grep -q '^nameserver' "$resolv" ||
  stop "/etc/resolv.conf names no name server here, so the agent couldn't find Krater. Repair that first"
[ -z "$config" ] || [ -f "$config" ] || stop "$config isn't there"
[ -z "$token" ] || [ -f "$token" ] || stop "$token isn't there"
[[ "$user" =~ ^[a-z_][a-z0-9_-]*$ ]] || stop "$user isn't a plain account name"
# Jobs never run as an account that is a person's or that can become root. The service runs the same check as root
# before each start, so rights that someone gives the account later stop it too.
cat >"$tmp/check-account" <<'P'
#!/bin/bash
# Refuses an account that can become root, or that is a person's (setup-machine.sh). runner/agent_linux.go has the same
# groups. What can't be read is refused.
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
user=$1
refuse() {
  echo "krater-agent: jobs can't run as $user, because $1, and a job that got out of the sandbox would have that account's" \
    "rights. Leave --user out, and setup-machine.sh makes an account of its own (if this machine was set up with $user," \
    "run 'setup-machine.sh remove --purge' first)." >&2
  exit 1
}
entry=$(getent passwd "$user") && [ -n "$entry" ] || refuse "nothing is known about it"
IFS=: read -r _ _ uid _ _ _ shell <<<"$entry"
[ "$uid" != 0 ] || refuse "it is root"
case "$shell" in
  */nologin | */false) ;;
  *) [ "$uid" -lt 1000 ] || refuse "it is a person's account" ;;
esac
groups=$(id -Gn "$user") && ids=$(id -G "$user") || refuse "its groups can't be read"
for g in $groups; do
  case "$g" in
    sudo | admin | wheel | adm | root | docker | lxd | incus | libvirt | kvm | disk | shadow | systemd-journal)
      refuse "it is in the group $g, which gives root or the files of the machine" ;;
  esac
done
case "$ids" in
  *' '* | 0) refuse "it is in more groups than its own ($groups)" ;;
esac
if command -v sudo >/dev/null; then
  rules=$(sudo -n -l -U "$user" 2>/dev/null)
  case "$rules" in
    *$'\n'*) refuse "it has sudo rights" ;;
    "User $user is not allowed to run sudo on "*) ;;
    *) refuse "its sudo rights can't be read" ;;
  esac
fi
P
if id "$user" >/dev/null 2>&1; then bash "$tmp/check-account" "$user" || exit 1; fi
# A job can read which disk its folder is on. The runner looks for the machine's name there, but can't know the account's.
if [ "$user" != krater-agent ] && findmnt -no SOURCE,FSROOT,OPTIONS -T /var/lib | grep -qiF -- "$user"; then
  stop "the disk of /var/lib has the account's name in its own name, and a job could read it. Use another account"
fi
have=$(apptainer version 2>/dev/null || true)
[ -z "$have" ] || [ "$have" = "$apptainer" ] || stop "Apptainer $have is installed, and the sandbox is tested with $apptainer only. Someone may use $have: agree on it with them, then remove it and run this again"

echo "This prepares the machine for Krater's jobs. It will:"
[ -n "$have" ] || echo "  - install Apptainer $apptainer from its GitHub release, checked by its SHA-256"
echo "  - install wireguard-tools, nftables and iproute2 from Ubuntu, where they are missing"
if id "$user" >/dev/null 2>&1; then echo "  - run jobs as the account $user, which is there"; else echo "  - make the account $user, without a password or a shell"; fi
echo "  - write $etc, $bin, $state, $apparmor, $modules"
echo "  - write the services $name, $name-devices and $name-account, and have them start with the machine"
echo "Ubuntu lets only programs with an AppArmor profile for it make user namespaces. With the new profile the service may,"
echo "and so may any local user who enters the profile (aa-exec). User namespaces give more of the kernel to attack."
echo "It changes no firewall and opens no port."
sure "Go on?"

# --- packages ---
if [ -z "$have" ]; then
  deb=$tmp
  curl -fsSL --proto '=https' -o "$deb/apptainer.deb" \
    "https://github.com/apptainer/apptainer/releases/download/v$apptainer/apptainer_${apptainer}_$(dpkg --print-architecture).deb"
  echo "$apptainer_sum  $deb/apptainer.deb" | sha256sum -c --quiet || stop "the Apptainer package isn't the one we know"
fi
missing=()
for p in wireguard-tools nftables iproute2; do dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p"); done
if [ -z "$have" ] || [ ${#missing[@]} -gt 0 ]; then
  apt-get update -qq
  # Ubuntu's nftables package brings a firewall service, which stays off.
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "${missing[@]}" ${deb:+"$deb/apptainer.deb"} >/dev/null
  echo "  installed: ${missing[*]} ${deb:+apptainer $apptainer}"
fi

# --- the account and its folders ---
if ! id "$user" >/dev/null 2>&1; then
  useradd --system --home-dir "$state" --no-create-home --shell /usr/sbin/nologin "$user"
  echo "  made the account $user"
fi
bash "$tmp/check-account" "$user" || exit 1 # a rule can have been waiting for the name
group=$(id -gn "$user")
install -d -m 700 -o "$user" -g "$group" "$state"
install -d -m 755 "$etc" "$bin"
put "$bin/krater-runner" 755 root <"$tmp/runner"
put "$bin/check-account" 755 root <"$tmp/check-account"

# Ubuntu lets only programs with a profile that says so make user namespaces. This one is for the agent's service, but any
# local user can enter it too (aa-exec -p $name), and make user namespaces with it.
put "$apparmor" 644 root <<P
abi <abi/4.0>,
include <tunables/global>
profile $name flags=(unconfined) {
  userns,
}
P
apparmor_parser -r "$apparmor"
put "$modules" 644 root <<P
wireguard
nf_tables
nf_conntrack
P
while read -r m; do modprobe "$m"; done <"$modules"

# In the service's own view of the machine, these stand in for the real files, which name people and hosts.
put "$etc/passwd" 644 root <<P
root:x:0:0::/:/usr/sbin/nologin
krater:x:$(id -u "$user"):$(id -g "$user")::/nonexistent:/usr/sbin/nologin
P
put "$etc/group" 644 root <<P
root:x:0:
krater:x:$(id -g "$user"):
P
put "$etc/hosts" 644 root <<<"127.0.0.1 localhost"

[ -z "$config" ] || put "$etc/config.json" 640 "$group" <"$config"
[ -z "$token" ] || put "$etc/token" 600 root <"$token"

put "$devices" 644 root <<U
# The GPUs' device files, which nothing makes at boot on a machine without a screen.
[Unit]
Description=Device files for $name

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/nvidia-smi -L
ExecStart=-/usr/bin/nvidia-modprobe -c 0 -u
StandardOutput=null
U

put "$account" 644 root <<U
# Runs before each start of the agent, as root, because the agent's service sees neither the machine's groups nor its
# sudo rules. When it fails, the agent doesn't start.
[Unit]
Description=Check of the account that $name runs as

[Service]
Type=oneshot
ExecStart=$bin/check-account $user
U

put "$unit" 644 root <<U
# Runs Krater's jobs on this machine (docs/compute/partner.md "The machine agent"). A job is treated as hostile: do not
# take a setting away. The runner checks the important ones before each job, and refuses to run without them.
[Unit]
Description=Krater partner compute agent
Wants=network-online.target
After=network-online.target $name-devices.service $name-account.service systemd-modules-load.service systemd-resolved.service
Requires=$name-devices.service $name-account.service
StartLimitIntervalSec=0

[Service]
User=$user
ExecStart=$bin/krater-runner agent
LoadCredential=token:$etc/token
Restart=always
RestartSec=30
# The agent stops its jobs, and each may save for 3.5 minutes. Then all that is left ends.
KillMode=mixed
TimeoutStopSec=330
UMask=0077
WorkingDirectory=/tmp
# Jobs get cgroups inside this service's, so nothing of them outlives it.
Delegate=yes
AppArmorProfile=$name
NoNewPrivileges=yes
CapabilityBoundingSet=
RestrictSUIDSGID=yes
RestrictRealtime=yes
LockPersonality=yes
KeyringMode=private
SystemCallArchitectures=native
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
DevicePolicy=closed
DeviceAllow=/dev/fuse rw
DeviceAllow=char-nvidia* rw
# The service sees the machine's programs and its own folders. No home, no other service's files or sockets.
TemporaryFileSystem=/:ro
MountAPIVFS=yes
PrivateTmp=yes
BindReadOnlyPaths=/usr /lib /bin /sbin -/lib64 /etc/ssl /etc/apptainer /etc/ld.so.cache /etc/nsswitch.conf /var/lib/apptainer
BindReadOnlyPaths=$resolv:/etc/resolv.conf -/run/systemd/sessions
BindReadOnlyPaths=$etc/passwd:/etc/passwd $etc/group:/etc/group $etc/hosts:/etc/hosts $etc/config.json
BindPaths=$state
# ProtectKernelTunables, ProtectProc and their like are not here: with them the kernel refuses the sandbox its own /proc.

[Install]
WantedBy=multi-user.target
U
systemctl daemon-reload
systemctl enable -q $name.service

# --- what is left for a person ---
echo
lack=
[ -e "$etc/config.json" ] || lack="the configuration (--config)"
[ -e "$etc/token" ] || lack="${lack:+$lack and }the site's token (--token)"
if [ -n "$lack" ]; then
  echo "Still missing: $lack. Run this again to add it."
  exit 0
fi
echo "Networks that this machine has routes to:"
ip -br route show table all 2>/dev/null | awk '$1 !~ /^(local|broadcast|multicast|default|127|ff00|::1|fe80)/ {print "  " $1}' | sort -u
echo "Name every other network of the site in site_networks in $etc/config.json, and the public address that the internet"
echo "sees: the machine can't see those by itself. Give Patchwork the public ones of all these, in private: the relay must"
echo "refuse them, and until then this machine takes no job."
echo
echo "What the agent finds:"
# With the service's own account and view of the machine: its settings are in the unit from User= to [Install].
view=()
while read -r line; do view+=(-p "$line"); done < <(sed -n '/^User=/p; /^KillMode=/,/^\[Install\]/{/^[A-Z][A-Za-z]*=/p}' "$unit")
as_agent() { systemd-run --quiet --collect --wait --pipe "${view[@]}" "$bin/krater-runner" agent "$@" </dev/null; }
systemctl start $name-devices.service
as_agent --check || stop "the configuration isn't right yet"
echo
echo "This machine's places at the relay. Send these lines to Patchwork: they are public."
as_agent --keys
echo
if [ -n "$changed" ] && systemctl is-active -q $name.service; then
  echo "$name runs with what it had. Jobs on it save and move when you restart it: systemctl restart $name"
elif ! systemctl is-active -q $name.service; then
  echo "Start it when Patchwork has the lines above: systemctl start $name. Then: journalctl -fu $name -u $name-account"
fi
