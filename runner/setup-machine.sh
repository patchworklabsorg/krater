#!/usr/bin/env bash
# Prepares a partner's machine for Krater's jobs, or removes that again (docs/compute/partner.md "Setting up a machine").
# Run it as root, once, and again for each update. It says what it will change and asks first. It changes no firewall,
# opens no port (the agent does, on private addresses, if Patchwork turns on passing models between machines), gives nobody sudo rights, and doesn't start the service.
#
#   sudo bash setup-machine.sh install --runner <krater-runner> --sha256 <its sum> [--config <file>] [--token <file>]
#   sudo bash setup-machine.sh remove [--purge]
#
#   --updates <on|off>  get new releases of the agent from Krater without a person (off until it is asked for; an update
#                   keeps the choice). Only the agent's program changes in this way, never what runs as root
#   --staging       install or remove the second agent, which works for Krater's staging while production lends it the
#                   machine. It has an account, a folder, a configuration, a token and a program of its own. Production's
#                   agent must be there first
#   --user <name>   the account that jobs run as (default krater-agent, made if it isn't there). Never a person's, and
#                   never one with sudo rights or a group that gives root
#   --yes           don't ask
#   --purge         also remove the agent's folder: the machine's keys for the relay, images, and projects' shared files
set -euo pipefail

main=krater-agent staging=
name=$main
for each in "$@"; do [ "$each" != --staging ] || { staging=1; name=$main-staging; }; done
share=/var/lib/$main-share lending=/run/$main-share.lending # what the helper says, and that the machine is lent now
sharer=/etc/systemd/system/$main-share.service
etc=/etc/$name state=/var/lib/$name bin=/usr/local/libexec/$name
updates=/etc/systemd/system/$name-update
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
runner= sum= config= token= user= yes= purge= auto=
while [ $# -gt 0 ]; do
  case "$1" in
    --yes) yes=1; shift; continue ;;
    --purge) purge=1; shift; continue ;;
    --staging) shift; continue ;;
    --runner | --sha256 | --config | --token | --user | --updates) [ $# -ge 2 ] || stop "$1 needs a value" ;;
    *) stop "unknown option $1" ;;
  esac
  case "$1" in
    --runner) runner=$2 ;; --sha256) sum=$2 ;; --config) config=$2 ;; --token) token=$2 ;; --user) user=$2 ;;
    --updates) auto=$2 ;;
  esac
  shift 2
done
[ "$(id -u)" = 0 ] || stop "run it as root"
case "$auto" in on | off) ;; '') if [ -e "$updates.timer" ]; then auto=on; else auto=off; fi ;; *) stop "--updates is on or off" ;; esac
# An update keeps the account of the first time.
[ -n "$user" ] || user=$(sed -n 's/^User=//p' "$unit" 2>/dev/null || true)
[ -n "$user" ] || user=$name
if [ -z "$staging" ] && [ "$action" = remove ] && [ -e "$sharer" ]; then
  stop "the agent for staging is here too: remove it first, with --staging"
fi

if [ "$action" = remove ]; then
  sure "Stop $name and remove its service, configuration and token${purge:+, and all of $state}?"
  systemctl disable --now $name-update.timer 2>/dev/null || true
  systemctl stop $name-update.service 2>/dev/null || true # first: it could start the agent again
  if [ -n "$staging" ]; then # it ends the loan. Without its answer, production's agent knows that nobody else is here
    systemctl disable --now $main-share.service 2>/dev/null || true
    rm -rf "$sharer" "$lending" "/usr/local/libexec/$main-share"
  fi
  systemctl disable --now $name.service $name-devices.service $name-account.service 2>/dev/null || true
  if [ -e "$apparmor" ]; then apparmor_parser -R "$apparmor" 2>/dev/null || true; fi
  rm -rf "$updates.service" "$updates.timer" "$state-update" "$unit" "$devices" "$account" "$apparmor" "$modules" "$etc" "$bin"
  [ -z "$staging" ] || rm -f "$share/answer" # last: the machine is production's alone from here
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
[ "$auto" = off ] || command -v python3 >/dev/null || stop "--updates on needs python3"
if [ -n "$staging" ]; then
  owner=$(sed -n 's/^User=//p' "/etc/systemd/system/$main.service" 2>/dev/null || true)
  [ -n "$owner" ] && grep -q "$share" "/etc/systemd/system/$main.service" ||
    stop "production's agent must be there first, from this script: run it without --staging"
  [ "$user" != "$owner" ] || stop "$user is the account of production's agent: staging's needs another, or it could read all of its files"
fi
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
if [ "$user" != "$name" ] && findmnt -no SOURCE,FSROOT,OPTIONS -T /var/lib | grep -qiF -- "$user"; then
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
if [ "$auto" = on ]; then
  echo "  - look every hour for a new release of the agent at Krater, and install it without a question. Its program runs as"
  echo "    $user. Nothing that comes in this way runs as root"
else
  echo "  - install no new release of the agent by itself (--updates on changes that)"
fi
if [ -n "$staging" ]; then
  echo "  - write the service $main-share, which runs as root. It starts and stops $name when production's agent asks,"
  echo "    and removes staging's images, models and shared files each time that the machine goes back"
fi
echo "Ubuntu lets only programs with an AppArmor profile for it make user namespaces. With the new profile the service may,"
echo "and so may any local user who enters the profile (aa-exec). User namespaces give more of the kernel to attack."
echo "It changes no firewall and opens no port. The agent listens on one TCP port of the machine's private addresses only if"
echo "Patchwork turns on that your machines pass models on to each other."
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
install -d -m 755 "$etc" "$bin" "$share"
# What a person installs counts: no update that runs now, or that was cut short, puts another program in its place.
systemctl stop $name-update.timer $name-update.service 2>/dev/null || true
rm -f "$state-update/trying" "$state-update/later" "$state-update/bad" "$state-update/waiting"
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

# Staging's agent sees its own folder and configuration where every agent has them, and nothing of production's. It runs
# only while the machine is lent, and ends with the service that lends it.
only='' places="$etc/config.json -$share" folder=$state
if [ -n "$staging" ]; then
  only="BindsTo=$main-share.service
After=$main-share.service
AssertPathExists=$lending"
  places=$etc/config.json:/etc/$main/config.json folder=$state:/var/lib/$main
fi
put "$unit" 644 root <<U
# Runs Krater's jobs on this machine (docs/compute/partner.md "The machine agent"). A job is treated as hostile: do not
# take a setting away. The runner checks the important ones before each job, and refuses to run without them.
[Unit]
Description=Krater partner compute agent
Wants=network-online.target
After=network-online.target $name-devices.service $name-account.service systemd-modules-load.service systemd-resolved.service
Requires=$name-devices.service $name-account.service
StartLimitIntervalSec=0
$only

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
BindReadOnlyPaths=$etc/passwd:/etc/passwd $etc/group:/etc/group $etc/hosts:/etc/hosts $places
BindPaths=$folder
# ProtectKernelTunables, ProtectProc and their like are not here: with them the kernel refuses the sandbox its own /proc.

$([ -n "$staging" ] || printf '[Install]\nWantedBy=multi-user.target')
U
if [ -n "$staging" ]; then
  put "/usr/local/libexec/$main-share/share" 755 root <<'P'
#!/bin/bash
# Lends this machine to staging's agent and takes it back (docs/compute/partner.md "Shared with staging"). It runs as
# root, because it starts and stops a service. Production's agent asks, in a file: `<id> lend` or `<id> home`, with a new
# id for each ask. The answer has the same id: `lent`, `returning` or `home`. `home` says that no process of staging's is
# left. An answer to an older ask says nothing about the last one, so production's agent never takes a job too soon.
set -uo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
main=krater-agent other=krater-agent-staging
ask=/var/lib/$main/lend state=/var/lib/$other own=/var/lib/$main-share lending=/run/$main-share.lending
stale=150 # seconds: production's agent renews its ask, and one that doesn't has stopped or hangs
say() { echo "$main-share: $*"; }
user_of() { systemctl show -P User "$1.service"; }
runs() { case "$(systemctl show -P ActiveState "$1.service")" in active | activating | reloading) ;; *) return 1 ;; esac; }
said='' stuck=''
answer() {
  [ "$said" != "$1" ] || return 0
  printf '%s\n' "$1" >"$own/answer.new" && chmod 644 "$own/answer.new" && mv -f "$own/answer.new" "$own/answer" && said=$1
}
# With the rights of the agent whose folder it is: a link there leads to nothing that it couldn't read itself.
read_ask() { timeout -k 1 5 setpriv --reuid "$(user_of $main)" --regid "$(id -g "$(user_of $main)")" --clear-groups head -c 64 "$ask" 2>/dev/null | head -n 1; }
fresh() {
  local at age
  at=$(stat -c %Y "$ask" 2>/dev/null) || return 1
  age=$(($(date +%s) - at))
  [ $age -le $stale ] && [ $age -ge -60 ]
}
# systemd counts a service as over also when a process in the kernel doesn't end: such a one can still have a GPU.
empty() { ! runs $other && ! pgrep -u "$(user_of $other)" >/dev/null; }
take_back() {
  rm -f "$lending"
  systemctl stop $other.service
  if ! empty; then
    [ -n "$stuck" ] || say "a process of staging's doesn't end: the machine isn't production's until it does"
    stuck=1
    return 1
  fi
  stuck=
  # What it kept may fill the disk that production counts on. Its token, keys and list of jobs stay.
  local each
  for each in images models shared shared-used clusters clusters-used check runners; do rm -rf --one-file-system "${state:?}/$each"; done
  [ -L "$state/jobs" ] || find "$state/jobs" -xdev -mindepth 2 -maxdepth 2 ! -name agent.json -exec rm -rf --one-file-system {} + 2>/dev/null
  return 0
}
until take_back; do sleep 5; done
answer "none home"
lent=none over=none # the ask that staging's agent was started for, and the last loan that ended
while sleep 2; do
  id=none want=home
  if [[ "$(read_ask)" =~ ^([0-9a-f]{16})\ (lend|home)$ ]]; then id=${BASH_REMATCH[1]} want=${BASH_REMATCH[2]}; fi
  if [ "$want" = lend ]; then
    if [ "$id" = "$over" ]; then want=home
    elif ! fresh || ! runs $main; then say "production's agent is silent, so the loan ends"; want=home
    elif [ "$id" = "$lent" ] && ! runs $other; then say "staging's agent was stopped, so the loan ends"; want=home
    fi
  fi
  if [ "$want" = lend ]; then
    if [ "$id" != "$lent" ]; then
      answer "$id lent" # before the start
      : >"$lending"
      systemctl reset-failed $other.service 2>/dev/null
      systemctl start $other.service || say "staging's agent doesn't start"
      lent=$id
      say "lent to staging"
    fi
  elif [ "$said" != "$id home" ]; then
    [ "$lent" = none ] || say "taking the machine back from staging"
    answer "$id returning"
    take_back || continue
    [ "$lent" = none ] || say "the machine is production's again"
    lent=none over=$id
    answer "$id home"
  fi
done
P
  put "$sharer" 644 root <<U
[Unit]
Description=Lends this machine to Krater's staging and takes it back

[Service]
ExecStart=/usr/local/libexec/$main-share/share
ExecStopPost=-/bin/rm -f $lending
Restart=always
RestartSec=5
ProtectHome=yes
PrivateTmp=yes
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
U
fi
# --- updates without a person ---
# This program runs as root, so a release never brings a new one: a release with another setup-machine.sh waits for a person.
if [ "$auto" = on ]; then
  put "$bin/update" 755 root <<'P'
#!/bin/bash
# Installs the agent that Krater serves, when it is another version (docs/compute/partner.md "Updates without a person").
# It runs as root, and nothing that it downloads does.
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
umask 077
name=$(basename "$(dirname "$0")") # krater-agent, or the one for staging
bin=/usr/local/libexec/$name etc=/etc/$name own=/var/lib/$name-update
at=$bin/krater-runner
busy_for=720 again_after=360 # minutes
wait=${KRATER_UPDATE_WAIT:-1200} # seconds for the escape test
holds="the sandbox holds: this machine takes jobs" unsafe="THIS MACHINE CAN'T RUN JOBS SAFELY" # runner/agentjob.go says them
say() { echo "$name-update: $*"; }
sum_of() { sha256sum <"$1" | cut -d' ' -f1; }
# An agent that crashes again and again is "activating" most of the time, and may need the update most.
wanted() { case "$(systemctl show -P ActiveState $name.service)" in active | activating | reloading) ;; *) return 1 ;; esac; }
# What this start of the service said, not what another agent said before.
start_of() { systemctl show -P InvocationID $name.service; }
log() { journalctl "_SYSTEMD_INVOCATION_ID=$(start_of)" -o cat --no-pager 2>/dev/null || true; }
# Why the agent must be left alone now; blank: no reason. While it stops itself for a person at the machine, it runs no
# escape test, so no update could pass.
hands_off() {
  wanted || { echo "the agent doesn't run"; return; }
  [ ! -e /var/lib/$name/pause ] || { echo "the machine is paused"; return; }
  log | sed -n 's/.*what keeps this machine from jobs: //p' | tail -n 1 | grep -v -e '^nothing' -e '^it is lent' || true
}
working() { # also when the GPUs can't be asked. A job has its folder from its download to its end
  local programs
  programs=$(timeout -k 5 60 nvidia-smi --query-compute-apps=pid --format=csv,noheader) || return 0
  [ -n "$programs$(ls -A /var/lib/$name/jobs 2>/dev/null)" ]
}
place() { # a program: puts it where the agent's is, in one step
  install -m 755 -o root -g root "$1" "$at.new"
  sync "$at.new"
  mv -f "$at.new" "$at"
}
put_back() {
  cp -f "$own/trying" "$own/later"; touch "$own/later"
  place "$own/before"
  # try: whoever stopped the service meanwhile wants it off. If it fails, the next look does all this again.
  systemctl try-restart $name.service || return 0
  rm -f "$own/trying" # last, so that an end in the middle of this is seen too
}
mkdir -p "$own"

# An update that was cut short, for example by a reboot: nobody saw its test.
if [ -e "$own/trying" ]; then
  put_back # also when its file is there already: the service can still run the other one
  say "the last update didn't get to its end: the old program is back"
  exit 0
fi

why=$(hands_off)
[ -z "$why" ] || { say "$why, so nothing is updated"; exit 0; }

url=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["krater_url"].rstrip("/"))' "$etc/config.json")
get() { curl -fsS --proto '=https' --connect-timeout 20 --max-time "$1" --max-filesize "$2" -o "$3" "$url/runner/v1/$4"; }
get 60 10000 "$own/release" agent || { say "Krater doesn't say which release it has"; exit 0; }
release=$(python3 -I - "$own/release" <<'J'
import json, re, sys
r = json.load(open(sys.argv[1]))
ok = re.fullmatch(r"[0-9]+(\.[0-9]+){2}", r["version"]) and all(re.fullmatch("[0-9a-f]{64}", r[k]) for k in ("sha256", "setup_sha256"))
print(r["version"], r["sha256"], r["setup_sha256"]) if ok else sys.exit("the answer can't be read")
J
) || { say "Krater's answer can't be read"; exit 1; }
read -r version sum setup <<<"$release"

# Which version is here is what this script wrote down. The program isn't asked: it runs in its service only, which hides
# the machine from it. One that a person installed has no version here, and is replaced unless it is the same file.
now=$(sum_of "$at") have='' of=''
[ "$now" != "$sum" ] || echo "$version $sum" >"$own/installed"
[ ! -e "$own/installed" ] || read -r have of <"$own/installed" || true
[ "$of" = "$now" ] || have=
[ "$have" != "$version" ] || { rm -f "$own/waiting"; exit 0; }
if [ "$setup" != "$(cat "$bin/setup-sum")" ]; then
  say "agent $version has another setup-machine.sh, so A PERSON MUST INSTALL IT. This machine goes on with ${have:-what it has}"
  exit 0
fi
if grep -qsx "$sum" "$own/bad"; then say "agent $version failed here before: it is not tried again"; exit 0; fi
if grep -qsx "$sum" "$own/later" && [ -z "$(find "$own/later" -mmin +$again_after)" ]; then exit 0; fi

# Jobs save and move when the agent stops, so a machine that is never idle gets its update too, only later. A still newer
# release doesn't begin the wait again.
wait_for_jobs() {
  working || return 0
  [ -e "$own/waiting" ] || touch "$own/waiting"
  [ -n "$(find "$own/waiting" -mmin +$busy_for)" ] || { say "agent $version waits until no job is here"; exit 0; }
}
wait_for_jobs

get 900 200000000 "$own/new" krater-runner || { say "the program didn't come"; exit 0; }
# A deploy between the two answers gives another sum. The next look gets both again.
[ "$(sum_of "$own/new")" = "$sum" ] || { rm -f "$own/new"; say "the program isn't the one that Krater named: nothing was changed"; exit 0; }
why=$(hands_off) # the download can take long
[ -z "$why" ] || { say "$why, so nothing is updated"; exit 0; }
wait_for_jobs

say "updating the agent from ${have:-an unknown version} to $version"
before=$(start_of) held=$(log | grep -oF -e "$holds" -e "$unsafe" | tail -n 1 || true) # the last test of the old agent
cp -f "$at" "$own/before"
echo "$sum" >"$own/trying"
sync -f "$own"
place "$own/new"
rm -f "$own/new" "$own/waiting"
systemctl try-restart $name.service || true
result="no result of the escape test in time"
end=$((SECONDS + wait))
while [ $SECONDS -lt $end ]; do
  sleep 5
  wanted || { result="the service was stopped"; break; }
  [ "$(start_of)" != "$before" ] || continue # the old agent still runs: the restart failed
  case "$(log)" in
    *"$holds"*)
      echo "$version $sum" >"$own/installed"
      rm -f "$own/trying" "$own/later" "$own/bad"
      say "agent $version runs, and the sandbox holds"
      exit 0 ;;
    *"$unsafe"*)
      result="the sandbox didn't hold"
      # Where the old agent's didn't either, the reason can be the machine.
      [ "$held" = "$unsafe" ] || echo "$sum" >"$own/bad"
      break ;;
  esac
done
put_back
say "AGENT $version DIDN'T PASS ($result): the old program is back"
exit 1
P
  sha256sum <"$0" | cut -d' ' -f1 | put "$bin/setup-sum" 644 root
  put "$updates.service" 644 root <<U
[Unit]
Description=Look for a new release of $name
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=$bin/update
# The agent's stop, its test, and the same once more to go back.
TimeoutStartSec=3600
StateDirectory=$name-update
StateDirectoryMode=0700
ProtectSystem=strict
ReadWritePaths=$bin
ProtectHome=yes
PrivateTmp=yes
NoNewPrivileges=yes
U
  put "$updates.timer" 644 root <<U
[Unit]
Description=Look every hour for a new release of $name

[Timer]
OnCalendar=hourly
# So that a site's machines don't all stop at once.
RandomizedDelaySec=50min

[Install]
WantedBy=timers.target
U
else
  systemctl disable --now $name-update.timer 2>/dev/null || true
  rm -f "$updates.service" "$updates.timer" "$bin/update" "$bin/setup-sum"
fi
systemctl daemon-reload
if [ -n "$staging" ]; then
  systemctl enable -q $main-share.service
  systemctl restart $main-share.service # a loan ends with it, and staging's agent starts with the new program next time
else
  systemctl enable -q $name.service
fi
[ "$auto" = off ] || systemctl enable -q --now $name-update.timer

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
if [ -n "$staging" ]; then
  echo "$name starts by itself when production's Krater lends this machine, and an admin of staging must approve it once"
  echo "(journalctl -u $name | grep fingerprint). Nobody else starts it. To see the loans: journalctl -fu $main-share"
elif [ -n "$changed" ] && systemctl is-active -q $name.service; then
  echo "$name runs with what it had. Jobs on it save and move when you restart it: systemctl restart $name"
elif ! systemctl is-active -q $name.service; then
  echo "Start it when Patchwork has the lines above: systemctl start $name. Then: journalctl -fu $name -u $name-account"
fi
