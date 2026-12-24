#!/usr/bin/env python3
"""Proves the relay's rules with real traffic, on a disposable Linux machine, as root:

    KRATER_DISPOSABLE=1 python3 test_relay.py ./krater-relay

It makes a small internet of network namespaces: a host that has other services (public, on a tailnet, in a container
with a published port), the relay on it, a world of servers, and two jobs. Each protection is tested twice: with it the
attack must fail, and with its rules taken out the same attack must work, or the test proves nothing. Where both the
relay's own rules and the host's hold an attack back, each must do it alone. The relay runs as krater-relay.service
says, with other names.
"""

# Long lines are small programs and rules in strings; each check runs at once, so it sees the loop's value; a file that
# this leaves open closes when the test ends.
# ruff: noqa: E501, B023, SIM115

import glob
import json
import os
import pwd
import shutil
import signal
import subprocess
import sys
import time

PREFIX = "krt-"
WORLD, HOST = "44.30.0.3", "44.30.0.2"
JOBS = {"a": "198.18.0.2", "b": "198.18.0.3"}
SERVICES = {"tailnet": "100.100.0.5", "container": "172.18.0.2", "second network": "45.60.0.2"}
TRANSLATED = "44.98.0.1"  # the host's public address at a provider that translates it: the host doesn't have it
HOLD, OPEN = "hook forward priority filter - 10; policy drop;", "hook forward priority filter - 10; policy accept;"
NAME = "krt-relay"
program, folder, state_dir, logs, runs = (
    f"/usr/local/bin/{NAME}",
    "/run/krt",
    f"/var/lib/{NAME}",
    f"/var/log/{NAME}",
    f"/run/{NAME}",
)
bad = f"/usr/local/lib/{NAME}-bad"  # not in /run, where nothing can be executed
HELLO, READY, OPEN_TO_JOBS = "krater-relay hello 1", "krater-relay ready 1", "krater-relay open 1"
SITE, NOBODY = "44.99.0.1", "44.97.0.1"  # the first is in `blocked`; at the second there is no one
docker_dir, host_dir = "/var/lib/krt-docker", f"/run/{NAME}-host"
failed, docker = 0, []


def sh(command, check=True, **kw):
    r = subprocess.run(command, shell=True, capture_output=True, text=True, **kw)
    if check and r.returncode:
        raise RuntimeError(f"{command}\n{r.stderr}")
    return r.stdout


def ns(name, command, check=True, **kw):
    return sh(
        (f"nsenter --net=/proc/{inner()}/ns/net " if name == "relay" else f"ip netns exec {PREFIX}{name} ") + command,
        check,
        **kw,
    )


def inner():
    main = sh(f"systemctl show -P MainPID {NAME}").strip()
    return int(sh(f"cat /proc/{main}/task/*/children").split()[0])


SERVER = r"""
import resource, socket, threading, sys, time
resource.setrlimit(resource.RLIMIT_NOFILE, (65536, 65536))  # it never learns that some connections ended
def serve(port):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("0.0.0.0", port)); s.listen(2000)
    def answer(c, peer):
        try:
            c.sendall(f"{peer[0]} {peer[1]}\n".encode())
            if port == 9000:
                while True: c.sendall(b"x" * (1 << 20))  # until the client leaves
            if port == 9001:
                while c.recv(1 << 20): pass
            c.recv(1)
        except OSError: pass
        c.close()
    while True:
        c, peer = s.accept(); threading.Thread(target=answer, args=(c, peer), daemon=True).start()
def flood(s, peer):
    end = time.time() + 5
    while time.time() < end: s.sendto(b"x" * 1100, peer)
def echo(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("0.0.0.0", port))
    while True:
        data, peer = s.recvfrom(2000)
        if data == b"flood": threading.Thread(target=flood, args=(s, peer)).start()
        else: s.sendto(peer[0].encode(), peer)
for port in (22, 25, 445, 8000, 9000, 9001): threading.Thread(target=serve, args=(port,)).start()
for port in (53, 443, 1900): threading.Thread(target=echo, args=(port,)).start()
"""
HOLD_PORT = """
import socket, time
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
while True:  # the link that was just stopped can still have it
    try: s.bind(("", 51820)); break
    except OSError: time.sleep(0.02)
print("held"); time.sleep(3)
"""
MOVE = r"""
import os, socket, struct
name = b"evil0\0"
put = lambda kind, value: struct.pack("=HH", 4 + len(value), kind) + value + b"\0" * (-len(value) % 4)
body = struct.pack("=BxHiII", 0, 0, 0, 0, 0) + put(3, name) + put(19, struct.pack("=I", 1))  # IFLA_IFNAME, IFLA_NET_NS_PID
s = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 0)
s.send(struct.pack("=IHHII", 16 + len(body), 16, 5, 1, 0) + body)  # RTM_NEWLINK, request and acknowledge
error = -struct.unpack("=i", s.recv(4096)[16:20])[0]
print("MOVED" if not error else type(OSError(error, "")).__name__)
"""
CLIENT = r"""
import socket, struct, sys, time
what, host, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
if what == "ask":
    c = socket.create_connection((host, port), 1); c.settimeout(1); print(c.makefile().readline().strip())
elif what == "udp":
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); c.settimeout(1); c.connect((host, port)); c.send(b"?"); print(c.recv(99).decode())
elif what == "hello":
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); c.settimeout(3); c.connect((host, port)); c.send(sys.argv[4].encode()); print(c.recv(99).decode())
elif what == "busy hellos":  # hellos all the time, from a slot whose other connections never rest
    def upload():
        while time.time() < end:
            try:
                c = socket.create_connection((host, 9001), 2); c.settimeout(0.2)
                while time.time() < end: c.send(b"x" * 65536)
            except OSError: pass
    def ask():
        c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); c.connect((host, 53))
        while time.time() < end:
            try: c.send(b"?")
            except OSError: pass
            time.sleep(0.0005)
    import threading
    end = time.time() + 20
    for f in (upload, upload, upload, ask, ask): threading.Thread(target=f).start()
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); c.connect(("198.18.0.1", port))
    while time.time() < end: c.send(sys.argv[4].encode()); time.sleep(0.1)
elif what == "names":  # so many questions at once, and how many answers
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); c.settimeout(1); c.connect((host, port)); ok = 0
    for _ in range(int(sys.argv[4])): c.send(b"?")
    try:
        while c.recv(99): ok += 1
    except OSError: print(ok)
elif what == "flood":  # packets that nobody asked for, for five seconds
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); c.connect((host, port)); end = time.time() + 5; data = b"x" * int(sys.argv[4])
    while time.time() < end:
        for _ in range(100):
            try: c.send(data)
            except OSError: pass
elif what == "spray":  # the same from many ports
    many = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(200)]; end = time.time() + 5
    for c in many: c.connect((host, port))
    while time.time() < end:
        for c in many:
            try: c.send(b"x" * 100)
            except OSError: pass
elif what == "six":
    c = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM); c.connect((host, port))
    for _ in range(50): c.send(b"x")
elif what == "ghosts":  # ends each connection with a packet that the relay sees and the host doesn't
    ok, left = 0, int(sys.argv[4])
    while left > 0:
        many = []
        for _ in range(min(left, 10)):
            try: c = socket.create_connection((host, port), 0.1)
            except OSError: continue
            many.append(c); c.settimeout(1); c.recv(99)
        time.sleep(0.1)  # all is acknowledged now, so the server sends nothing more that the job would answer
        for c in many:
            c.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, 1); c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            c.close(); ok += 1
        left -= 10
    print(ok)
elif what == "ask for a flood":
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); c.connect((host, port)); end = time.time() + 5; c.settimeout(5); c.send(b"flood")
    while time.time() < end: c.recv(2000)
elif what == "hold":  # connections that stay open and silent
    many = [socket.create_connection((host, port), 2) for _ in range(int(sys.argv[4]))]; print("open", flush=True); time.sleep(20)
elif what == "upload":
    c = socket.create_connection((host, port), 2); c.settimeout(5); n, start = 0, time.time()
    while time.time() < start + 4: n += c.send(b"x" * 65536)
    print(int(n / 4e6))
elif what == "speed":
    seconds = float(sys.argv[4]) if len(sys.argv) > 4 else 4
    c = socket.create_connection((host, port), 2); c.settimeout(5); n, start, end = 0, time.time(), time.time() + seconds
    while time.time() < end:
        got = len(c.recv(1 << 20))
        if not got: break
        n += got
    print(int(n / (time.time() - start) / 1e6))
elif what == "burst":  # so many at once, and how many of them got through
    many = [socket.socket() for _ in range(int(sys.argv[4]))]
    for s in many:
        s.setblocking(False)
        s.connect_ex((host, port))
    time.sleep(0.8)
    ok = 0
    for s in many:
        try: s.getpeername(); ok += 1
        except OSError: pass
    print(ok)
elif what == "look":  # what a job can tell about an address
    seen = []
    for kind, port in ((1, 8000), (1, 25), (2, 53), (2, 443)):
        c = socket.socket(socket.AF_INET, kind); c.settimeout(1); begin = time.time()
        try: c.connect((host, port)); c.send(b"?"); c.recv(99); word = "answer"
        except OSError as e: word = type(e).__name__ + str(e.errno)
        seen.append(f"{kind}:{port} {word} {'late' if time.time() - begin > 0.5 else 'at once'}")
    print(", ".join(seen))
elif what == "beside":  # how many of 8 connections work beside so many tries at another address
    tries = [socket.socket() for _ in range(int(sys.argv[4]))]
    for s in tries: s.setblocking(False); s.connect_ex((sys.argv[5], port)); time.sleep(float(sys.argv[6]))
    many = [socket.socket() for _ in range(8)]
    for s in many: s.setblocking(False); s.connect_ex((host, port))
    time.sleep(0.8); ok = 0
    for s in many:
        try: s.getpeername(); ok += 1
        except OSError: pass
    print(ok)
elif what == "scan":
    ok = 0
    for i in range(1, int(sys.argv[4])):
        try: socket.create_connection((host + str(i), port), 0.5).close(); ok += 1
        except OSError: pass
    print(ok)
"""


def client(where, *args):
    r = subprocess.run(["ip", "netns", "exec", PREFIX + where, "python3", "-", *map(str, args)],
                       input=CLIENT, text=True, capture_output=True)  # fmt: skip
    return r.stdout.strip()


def both(*args):
    many = [subprocess.Popen(["ip", "netns", "exec", PREFIX + w, "python3", "-c", CLIENT, *map(str, args)], text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) for w in JOBS]  # fmt: skip
    return sum(int(p.communicate()[0] or 0) for p in many)


def clean():
    for line in sh("ip netns list").splitlines():
        name = line.split()[0]
        if name.startswith(PREFIX):
            sh(f"ip netns pids {name} | xargs -r kill -9", False)
            sh(f"ip netns del {name}")


def join(name, address, device, switch):
    port = f"p-{name}-{device[-1]}"
    ns(name, f"ip link add {device} type veth peer name {port}")
    ns(name, f"ip link set {port} netns {PREFIX}{switch}")
    ns(name, f"ip addr add {address} dev {device}")
    ns(name, f"ip link set {device} up")
    ns(switch, f"ip link set {port} master br0 up")


def serve(*names):
    for name in names:
        subprocess.Popen(["ip", "netns", "exec", PREFIX + name, "python3", "-c", SERVER], start_new_session=True)


def key():
    private = sh("wg genkey").strip()
    return private, sh("wg pubkey", input=private).strip()


def network():
    clean()
    for name in ("sw", "lan", "docker", "host", "world", "inside", "box", "a", "b"):
        sh(f"ip netns add {PREFIX}{name}")
        ns(name, "ip link set lo up")
    for switch in ("sw", "lan", "docker"):
        ns(switch, "ip link add br0 type bridge")
        ns(switch, "ip link set br0 up")
    join("host", HOST + "/24", "eth0", "sw")
    join("world", WORLD + "/24", "eth0", "sw")
    join("a", "44.30.0.11/24", "eth0", "sw")
    join("b", "44.30.0.12/24", "eth0", "sw")
    for name, address in (("host", "fd44::2"), ("a", "fd44::11")):
        ns(name, f"ip addr add {address}/64 dev eth0 nodad")
    # What else the host has. The second network has public numbers: only the interface tells that it is the host's own.
    join("host", "45.60.0.1/24", "eth1", "lan")
    join("inside", "45.60.0.2/24", "eth1", "lan")
    join("host", "172.18.0.1/16", "eth2", "docker")
    join("box", "172.18.0.2/16", "eth2", "docker")
    ns("host", "ip link add ts0 type dummy")
    ns("host", f"ip addr add {SERVICES['tailnet']}/32 dev ts0")
    ns("host", "ip link set ts0 up")
    ns("host", "sysctl -qw net.ipv4.ip_forward=1")
    ns("host", "nft -f -", input="table ip published { chain pre { type nat hook prerouting priority dstnat; "
       f"ip daddr {HOST} tcp dport 8443 dnat to {SERVICES['container']}:8000\n}}\n}}\n")  # fmt: skip
    ns("inside", "ip route add default via 45.60.0.1")
    ns("box", "ip route add default via 172.18.0.1")
    for address in ("10.8.8.8", "44.99.0.1", TRANSLATED):
        ns("world", f"ip addr add {address}/32 dev lo")
        ns("host", f"ip route add {address} via {WORLD}")
    ns("host", f"ip route add {NOBODY} via {WORLD}")
    ns("world", f"ip route add blackhole {NOBODY}")
    ns("world", "ip route add local 44.50.0.0/24 dev lo")  # many addresses, for a scan
    ns("host", f"ip route add 44.50.0.0/24 via {WORLD}")
    ns("world", f"ip route add 198.18.0.0/15 via {HOST}")
    serve("world", "inside", "box", "host", "b")


def relay(command, check=True):
    return ns("host", f"{program} -config {folder}/config.json -state {state_dir} {command}", check)


def install(built):
    """The unit as it is, but for the names, the folders, and the namespace that stands in for the host's own."""
    clean_unit()
    os.makedirs(folder)
    shutil.copy(built, program)
    os.chmod(program, 0o755)
    here = os.path.dirname(os.path.abspath(__file__))
    for own in ("", "-host"):
        unit = open(f"{here}/krater-relay{own}.service").read()
        flags = f"-config {folder}/config.json -state {state_dir} -logs {logs} -run {runs} -host-socket {host_dir}/socket -every 500ms"
        for this, that in (
            ("/usr/local/bin/krater-relay ", f"{program} {flags} "),
            ("User=krater-relay\n", "User=nobody\n"),
            ("Group=krater-relay\n", "Group=nogroup\n"),
            ("krater-relay-host", f"{NAME}-host"),
            ("krater-relay.service", f"{NAME}.service"),
            ("=krater-relay\n", f"={NAME}\n"),
            ("RestartSec=10\n", "RestartSec=2\n"),
            ("StartLimitBurst=5", "StartLimitBurst=1000"),
            ("[Service]\n", f"[Service]\nNetworkNamespacePath=/run/netns/{PREFIX}host\n"),
            # Without a rule there is more to log than the service is made for.
            ("CPUQuota=25%", "CPUQuota=200%"),
        ):
            unit = unit.replace(this, that)
        assert own or "CPUQuota=200%" in unit
        with open(f"/run/systemd/system/{NAME}{own}.service", "w") as f:
            f.write(unit)
    sh("systemctl daemon-reload")
    if os.path.exists("/sys/kernel/security/apparmor/policy"):
        with open(f"{here}/krater-relay.apparmor") as f:
            sh("apparmor_parser -r", input=f.read().replace("krater-relay", NAME))


def clean_unit():
    sh(f"systemctl stop {NAME} {NAME}-host", False)
    shutil.rmtree(f"/run/systemd/system/{NAME}.service.d", ignore_errors=True)
    for path in (f"/run/systemd/system/{NAME}.service", f"/run/systemd/system/{NAME}-host.service", program):
        if os.path.exists(path):
            os.unlink(path)
    for path in (folder, state_dir, logs, runs, docker_dir, bad):
        shutil.rmtree(path, ignore_errors=True)


def said():
    sh("journalctl --sync")
    return sh(f"journalctl -u {NAME} -o cat --since @{started}")


def alerts():
    return " ".join(line for line in said().splitlines() if "ALERT" in line)


def wait_for(what, seconds=5):
    end = time.time() + seconds
    while not (ok := what()) and time.time() < end:
        time.sleep(0.1)
    return ok


def start(total=None, cut=None, state=None, iptables=False, one_machine=False, **limits):
    """A relay with these limits; without any, ones so high that they don't hold back a test of something else."""
    global started
    sh(f"systemctl stop {NAME}")
    keys = {name: key() for name in ("relay", *JOBS)}
    nobody = pwd.getpwnam("nobody")

    def private(name, text, owner=nobody):
        with open(f"{folder}/{name}", "w", opener=lambda p, f: os.open(p, f, 0o600)) as f:
            f.write(text)
        os.chown(f"{folder}/{name}", owner.pw_uid, owner.pw_gid)

    private("key", keys["relay"][0], pwd.getpwnam("root"))
    high = {
        "mbytes_per_second": 1000,
        "packets_per_second": 1000000,
        "new_connections_per_second": 1000,
        "connections": 4000,
    }
    config = {
        "listen_port": 51820, "private_key_file": f"{folder}/key", "uplink": "eth0", "blocked": ["44.99.0.0/24"], "host_addresses": [TRANSLATED],
        "limits": high | {"gbytes_per_month": 1000} | limits, "total": high | {"connections": 8000, "gbytes_per_month": 1000} | (total or {}),
        "cut": {"refused_per_minute": 100000, "destinations_per_minute": 10000} | (cut or {}), "iptables": iptables,
        "peers": [{"name": f"slot-{n}", "public_key": keys[n][1], "address": a} for n, a in JOBS.items()],
    }  # fmt: skip
    private("config.json", json.dumps(config))
    os.chown(f"{folder}/config.json", 0, nobody.pw_gid)
    os.chmod(f"{folder}/config.json", 0o640)
    for path in (state_dir, logs):
        shutil.rmtree(path, ignore_errors=True)
    if state:
        os.makedirs(state_dir)
        with open(f"{state_dir}/state.json", "w") as f:
            json.dump(state, f)
    relay("check")
    started = time.time()
    sh(f"systemctl reset-failed {NAME}", False)
    sh(f"systemctl start {NAME}")
    ns("host", "ip route replace 198.18.0.0/15 via 169.254.198.2")
    for name, address in JOBS.items():
        ns(name, "ip link del wg0", False)
        # A link sends from the namespace where it was made: two links can so come from one address.
        ns("a" if one_machine else name, "ip link add wgnew type wireguard")
        ns("a" if one_machine else name, f"ip link set wgnew netns {PREFIX}{name} name wg0")
        ns(name, "wg setconf wg0 /dev/stdin", input=f"[Interface]\nPrivateKey={keys[name][0]}\n[Peer]\n"
           f"PublicKey={keys['relay'][1]}\nAllowedIPs=0.0.0.0/0\nEndpoint={HOST}:51820\nPersistentKeepalive=5\n")  # fmt: skip
        ns(name, f"ip addr add {address}/32 dev wg0")
        ns(name, "ip link set wg0 mtu 1200 up")
        # All but the tunnel itself goes through the tunnel, to the host's own address too.
        ns(name, "ip rule del pref 10", False)
        ns(name, "ip rule del pref 11", False)
        ns(name, "ip rule add pref 10 ipproto udp dport 51820 table main")
        ns(name, f"ip rule add pref 11 from {address} table 7")
        ns(name, "ip rule del pref 12", False)
        ns(name, "ip rule add pref 12 from 0.0.0.0/32 table 7")
        ns(name, f"ip route replace default dev wg0 src {address} table 7")
    for name in JOBS:
        if not wait_for(lambda: client(name, "hello", "198.18.0.1", 51821, HELLO) == READY):
            sys.exit(f"the relay doesn't answer slot-{name}: {said()}")


def report(ok, what, detail=""):
    global failed
    failed += not ok
    print("ok  " if ok else "FAIL", what, f"({detail})" if detail else "", flush=True)


always = {"relay": [], "host": []}  # rules that are out during a test of something else


def weaken(where, pieces):
    """Loads the rules again without these pieces: lines with them go, or (this, that) puts that in place of this."""
    rules = relay("rules" if where == "relay" else "host-rules")
    weak = rules
    for piece in always[where]:
        rules = weak = "\n".join(line for line in rules.splitlines() if piece not in line)
    for piece in pieces:
        if isinstance(piece, tuple):
            assert piece[0] in weak, piece
            weak = weak.replace(*piece)
        else:
            assert piece in weak, piece
            weak = "\n".join(line for line in weak.splitlines() if piece not in line)
    ns(where, "nft -f -", input=weak)
    return lambda: ns(where, "nft -f -", input=rules)


def protection(what, attack, relay_without=(), host_without=()):
    """`attack` says if it worked. The others are what holds it back, in the relay's own rules and in the host's."""
    for where in always:
        if always[where]:
            weaken(where, ())
    report(not attack(), "refused: " + what)
    if relay_without and host_without:
        for where, pieces in (("relay", relay_without), ("host", host_without)):
            back = weaken(where, pieces)
            report(not attack(), f"   also without the {where}'s rule")
            back()
    back = [weaken("relay", relay_without), weaken("host", host_without)]
    report(attack(), "   and it works without any")
    for f in back:
        f()


def asks(where, *args):
    return lambda: client(where, *args) != ""


def connections(where, address):
    """The connections that a slot (or all of the relay, on the host) has open there, each with its time left."""
    lines = ns(where, "conntrack -L -p tcp --state ESTABLISHED", False).splitlines()
    return [int(line.split()[2]) for line in lines if f"src={address} " in line.split("dport")[0]]


def beside(flood, *args):
    """How fast slot b is while slot a floods."""
    other = subprocess.Popen(
        ["ip", "netns", "exec", PREFIX + "a", "python3", "-c", CLIENT, *map(str, flood)], stderr=subprocess.DEVNULL
    )
    time.sleep(0.5)
    speed = int(client("b", *args) or 0)
    other.wait()
    return speed


if os.environ.get("KRATER_DISPOSABLE") != "1" or os.geteuid():
    sys.exit("On a disposable machine only, as root, with KRATER_DISPOSABLE=1.")
print("kernel", os.uname().release + ",", sh("systemctl --version").split("\n")[0], flush=True)
network()
install(sys.argv[1])
try:
    start()
    seen = client("a", "ask", WORLD, 8000).split()
    report(seen[0] == HOST, "a web site sees the host's address", seen[0])
    report(client("a", "udp", WORLD, 53) == HOST, "names can be looked up")
    speed = int(client("a", "speed", WORLD, 9000) or 0)
    report(speed > 20, "a large download through MTU 1200 doesn't stall", f"{speed} MB/s")
    line = f"slot-a tcp port {seen[1]} to {WORLD} port 8000"
    text = wait_for(
        lambda: line in (log := "".join(open(p).read() for p in glob.glob(f"{logs}/connections-slot-a-*.log"))) and log
    )
    report(text, "the log says who connected where, with the port that the web site saw", line)
    report(not glob.glob(f"{logs}/connections-slot-b-*.log"), "   each slot in a file of its own")

    # What the service may do. The other way, a right that systemd gives in a namespace that systemd makes, is what it had.
    # Asked of the kernel itself: a newer `ip` looks the number of the namespace's process up in /proc first, and may not.
    os.makedirs(bad, exist_ok=True)
    with open(f"{bad}/move", "w") as f:
        f.write(MOVE)
    attack = f"ip link add evil0 type dummy; python3 {bad}/move"
    out = sh(f"nsenter -t {inner()} -U -n --preserve-credentials sh -c '{attack}'", False).strip()
    report(out == "PermissionError", "the service can't put a link into the host's namespace", out)
    out = sh("systemd-run -q --wait --pipe --collect -p User=nobody -p PrivateNetwork=yes -p AmbientCapabilities=CAP_NET_ADMIN "
             f"-p CapabilityBoundingSet=CAP_NET_ADMIN -p RestrictNamespaces=yes sh -c '{attack}'", False).strip()  # fmt: skip
    report(out == "MOVED", "   and it could with a right of the host's", out)
    sh("ip link del evil0", False)

    blocked, blocked_on_host = "ip daddr @blocked goto refuse", "ip daddr @blocked counter"
    private_on_host = "ip daddr @private counter"
    # A rule in the relay's own set would tell: this is what the tests below put there.
    telling = [("\t\tip daddr @blocked goto refuse", f"\t\tip daddr {SITE} drop\n\t\tip daddr @blocked goto refuse")]
    other_link, host_input = "oifname != ", 'iifname "krater-up" counter'
    protection("a private network behind the uplink", asks("a", "ask", "10.8.8.8", 8000), [blocked], [blocked_on_host])
    protection("a network from the configuration", asks("a", "ask", SITE, 8000), [], [private_on_host])
    site, nobody = client("a", "look", SITE, 0), client("a", "look", NOBODY, 0)
    report(site == nobody and "1:8000" in site, "   and it looks like an address where nobody is", site)
    back = weaken("relay", telling)
    report(client("a", "look", SITE, 0) != nobody, "   and not with a rule in the relay's own set")
    back()
    for address, silent in (("10.8.8.8", False), (SITE, True)):
        begin = time.time()
        client("a", "ask", address, 8000)
        report((time.time() - begin > 0.9) == silent, f"   {'no' if silent else 'a clear'} answer about {address}")
    protection("the host's public address", asks("a", "ask", HOST, 8000), [], [host_input])
    protection(
        "the host's public address that its provider translates",
        asks("a", "ask", TRANSLATED, 8000),
        [blocked],
        [blocked_on_host],
    )
    protection("the host's tailnet address", asks("a", "ask", SERVICES["tailnet"], 8000), [blocked], [host_input])
    protection("the host's end of the relay's link", asks("a", "ask", "169.254.198.1", 8000), [blocked], [host_input])
    protection(
        "a container of the host",
        asks("a", "ask", SERVICES["container"], 8000),
        [blocked],
        [blocked_on_host, other_link],
    )
    protection("a container's published port", asks("a", "ask", HOST, 8443), [], [blocked_on_host, other_link])
    protection("the host's second network", asks("a", "ask", SERVICES["second network"], 8000), [], [other_link])
    report(
        client("a", "ask", "127.0.0.1", 8000) == "",
        "refused: the host's loopback (a tunnel can't carry it: no counter-test)",
    )
    for port in (25, 445):
        protection(f"TCP port {port}", asks("a", "ask", WORLD, port), ["tcp dport { "])
    for port in (443, 1900):
        protection(f"UDP port {port}", asks("a", "udp", WORLD, port), ["udp dport != "])
    protection(
        "a flood of questions about names",
        lambda: int(client("a", "names", WORLD, 53, 400) or 0) > 200,
        ["update @names"],
    )
    protection(
        "ping",
        lambda: "1 received" in ns("a", f"ping -c1 -W1 {WORLD}", False),
        ["meta l4proto != ", ("meta l4proto { tcp, udp } masquerade to :16384-24575", "masquerade")],
        [
            "meta l4proto != { tcp, udp } counter",
            "update @slots_packets_up",
            "update @slots_up",
            ("meta l4proto { tcp, udp } masquerade to :16384-32767", "masquerade"),
        ],
    )
    protection("another job", asks("a", "ask", JOBS["b"], 8000), [(HOLD, OPEN)])
    protection("a job, from outside", asks("world", "ask", JOBS["b"], 8000), ["ct state != { established"],
               ["ct state != { established", "ip saddr != "])  # fmt: skip
    beside_it = subprocess.Popen(["nsenter", f"--net=/proc/{inner()}/ns/net", "python3", "-c", SERVER])
    time.sleep(0.5)
    accept = ("hook input priority filter - 10; policy drop;", "hook input priority filter - 10; policy accept;")
    protection("what runs beside the relay", asks("a", "ask", "169.254.198.2", 8000), [accept])
    protection("   on its address for hellos", asks("a", "ask", "198.18.0.1", 8000), [accept])
    beside_it.kill()
    beside_it.wait()
    # The rules are back before its last connection is quite over, so the kernel goes on with that for up to two minutes. It
    # keeps the namespace, and with it the host's port, although the relay is gone. The relay itself has no such connections.
    ns("relay", "ss -K state all '( sport = :8000 )'")
    left = ns("relay", "ss -Htan state all exclude listening")
    report(left == "", "   and nothing of it is left to hold the namespace", left)

    # A job that ended leaves nothing open.
    held = [subprocess.Popen(["ip", "netns", "exec", PREFIX + w, "python3", "-c", CLIENT, "hold", WORLD, "8000", "20"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL) for w in JOBS]  # fmt: skip
    for p in held:
        p.stdout.readline()
    left = connections("relay", JOBS["a"]) + connections("host", "169.254.198.2")
    report(
        len(left) >= 60 and max(left) <= 600,
        "a silent connection is forgotten in ten minutes",
        f"{len(left)} open, at most {max(left)} s",
    )
    report(client("a", "hello", "198.18.0.1", 51821, "something else") == "", "only a hello is answered")
    for networks, answer in (
        (f"{SITE}/32\n44.99.0.0/24", READY),
        (f"{SITE}/32\n45.1.0.0/16", OPEN_TO_JOBS),
        ("junk", OPEN_TO_JOBS),
    ):
        got = client("a", "hello", "198.18.0.1", 51821, f"{HELLO}\n{networks}")
        report(got == answer, "a hello with the site's networks tells if jobs can't reach them", repr(networks))
    report(client("a", "hello", "198.18.0.1", 51821, HELLO) == READY, "a hello is")
    count = {name: len(connections("relay", a)) for name, a in JOBS.items()}
    report(count["a"] == 0 and count["b"] >= 20, "   and it ends the slot's own connections only", str(count))
    count = len(connections("host", "169.254.198.2"))
    report(20 <= count < 40, "   in the host's table too", f"{count} are left there")
    report(
        wait_for(lambda: "slot-a end of tcp port " in open(glob.glob(f"{logs}/connections-slot-a-*.log")[0]).read()),
        "   the log has their end",
    )
    for p in held:
        p.kill()
    back = [weaken("relay", ['ct timeout set "idle"']), weaken("host", ['ct timeout set "idle"'])]
    held = subprocess.Popen(
        ["ip", "netns", "exec", PREFIX + "a", "python3", "-c", CLIENT, "hold", WORLD, "8000", "20"],
        stdout=subprocess.PIPE,
    )
    held.stdout.readline()
    report(max(connections("relay", JOBS["a"])) > 9000, "   and without the rule it would stay for days")
    held.kill()
    for f in back:
        f()

    slot_on_host = ["update @slots_down", "update @slots_up"]
    start(mbytes_per_second=8)
    protection(
        "more than a slot's bandwidth",
        lambda: int(client("a", "speed", WORLD, 9000) or 0) > 12,
        ["update @down"],
        slot_on_host,
    )
    # Packets that the kernel can't put together count one by one. Those for names have a limit of their own, so without it.
    small = "table ip arrived { counter n { }\n chain i { type filter hook input priority -300; udp %s 53 counter name n\n}\n}\n"
    ns("world", "nft -f -", input=small % "dport")
    for name in JOBS:
        ns(name, "nft -f -", input=small % "sport")

    def passed(senders, up):
        """Packets a second of a flood by these slots, or to them."""
        ends = ["world"] if up else senders
        for name in ends:
            ns(name, "nft reset counters table ip arrived")
        floods = [subprocess.Popen(["ip", "netns", "exec", PREFIX + w, "python3", "-c", CLIENT, *(("flood", WORLD, "53", "20") if up else
                                    ("ask for a flood", WORLD, "53"))], stderr=subprocess.DEVNULL) for w in senders]  # fmt: skip
        for p in floods:
            p.wait()
        return (
            sum(int(ns(name, "nft list counters table ip arrived").split("packets ")[1].split()[0]) for name in ends)
            / 5
        )

    always["relay"].append("update @names")
    start(packets_per_second=2000)
    for up in (True, False):
        protection(
            f"more than a slot's packets, {'up' if up else 'down'}",
            lambda: passed(["a"], up) > 4000,
            ["update @packets_"],
            ["update @slots_packets_"],
        )
    start(total={"mbytes_per_second": 8})
    each = ["limit rate over 8 mbytes"]
    protection("more than the host's share of bandwidth", lambda: both("speed", WORLD, 9000) > 14, each, each)
    start(total={"packets_per_second": 2000})
    each = [("\t\tlimit rate over 2000/second", "\t\tlimit rate over 1000000/second")]
    for up in (True, False):
        protection(
            f"more than the host's share of packets, {'up' if up else 'down'}",
            lambda: passed(["a", "b"], up) > 4000,
            each,
            each,
        )
    always["relay"].clear()
    # One slot that floods, one that works. The slot's own limit has to come first.
    start(mbytes_per_second=6, total={"mbytes_per_second": 12})
    up, down = (
        (["flood", WORLD, 53, 1100], "upload", WORLD, 9001),
        (["ask for a flood", WORLD, 53], "speed", WORLD, 9000),
    )
    slot_first = {
        "relay": [("\t\tip saddr @cut drop\n", "\t\tip saddr @cut drop\n\t\tlimit rate over 12 mbytes/second burst 3 mbytes drop\n")],
        "host": [("\t\tmeta l4proto { tcp, udp } update @slots_packets_down", "\t\tlimit rate over 12 mbytes/second burst 3 mbytes drop\n\t\tmeta l4proto { tcp, udp } update @slots_packets_down")],
    }  # fmt: skip
    for what, attack, where in (("uploads", up, "relay"), ("downloads", down, "host")):
        speed = beside(*attack)
        back = weaken(where, slot_first[where])
        slowed = beside(*attack)
        back()
        report(speed >= 3, f"a slot's {what} go on beside one that floods", f"{speed} MB/s of 6")
        report(slowed < speed * 0.6, "   and not if all share the first limit", f"{slowed} MB/s")

    # The host can't see into a packet before it is decrypted. Two links of one machine come from one address.
    start(packets_per_second=2000, mbytes_per_second=2, one_machine=True)
    flood = (["flood", WORLD, 53, 20], "speed", WORLD, 9000)
    speed = beside(*flood)
    shared = ("limit rate over 5000/second burst 1250", "limit rate over 2500/second burst 625")
    back = weaken("host", ["update @links", shared])
    slowed = beside(*flood)
    back()
    report(speed >= 1, "a slot goes on beside one that floods from the same machine", f"{speed} MB/s of 2")
    report(slowed < 1, "   and not if they share the machine's limit", f"{slowed} MB/s")

    start(packets_per_second=100, mbytes_per_second=1)  # 1129 packets a second for a link, and twice that for a machine
    ns(
        "host",
        "nft -f -",
        input="table inet arrived { counter ipv4 { }\n counter ipv6 { }\n chain i { type filter hook input priority 0; "
        "udp dport 51820 meta nfproto ipv4 counter name ipv4\n udp dport 51820 meta nfproto ipv6 counter name ipv6\n}\n}\n",
    )

    def arrived(what, to=HOST):
        """Packets of the attack that came through. The slots' own links use the same port over IPv4, and say something every
        few seconds: over IPv6 one packet counts, so each has a counter of its own."""
        ns("host", "nft reset counters table inet arrived")
        client("a", what, to, 51820, 100)
        family = "ipv6" if ":" in to else "ipv4"
        return int(ns("host", f"nft list counter inet arrived {family}").split("packets ")[1].split()[0])

    ns("a", "ip rule add pref 9 ipproto udp dport 51820 table main")
    protection("a link that floods the relay's port", lambda: arrived("flood") > 8000, [], ["update @links"])
    protection("a machine that floods it from many ports", lambda: arrived("spray") > 30000, [], ["update @machines"])
    protection("the relay's port over IPv6", lambda: arrived("six", "fd44::2") > 0, [], ["meta nfproto != ipv4"])
    ns("host", "nft delete table inet arrived")

    # At the limits that it has by default, jobs that open all they can don't make the log lose a line, which would end it.
    start(new_connections_per_second=20, total={"new_connections_per_second": 100})
    sh(f"systemctl set-property --runtime {NAME} CPUQuota=25%")
    before = sh(f"systemctl show -P MainPID {NAME}")
    opened = [both("burst", WORLD, 8000, 400) for _ in range(6)]
    report(
        sh(f"systemctl show -P MainPID {NAME}") == before and sum(opened) > 100,
        "the log keeps up with all that the jobs may open",
        str(opened),
    )
    sh(f"systemctl set-property --runtime {NAME} CPUQuota=200%")

    start(new_connections_per_second=5)
    protection(
        "many new connections at once",
        lambda: int(client("a", "burst", WORLD, 8000, 180) or 0) > 120,
        ["update @fresh"],
        ["update @slots_fresh"],
    )

    def told(tries, pause):
        """If tries at the site's address leave another trace in the slot's limits than tries at one where nobody is."""
        ok = {
            a: int(client("a", "beside", WORLD, 8000, tries, a, pause) or 0)
            for a in (SITE, NOBODY)
            if not time.sleep(3)
        }
        return ok[SITE] != ok[NOBODY] and max(ok.values()) > 6

    protection("finding the site's address by the limit for new connections", lambda: told(40, 0), telling)
    start(total={"new_connections_per_second": 10})
    each = ["limit rate over 10/second"]
    protection("many new connections of all slots", lambda: both("burst", WORLD, 8000, 100) > 120, each, each)
    start(connections=50)
    protection(
        "many open connections",
        lambda: int(client("a", "burst", WORLD, 8000, 180) or 0) > 120,
        ["add @open"],
        ["add @slots_open"],
    )
    protection("finding the site's address by the limit for open connections", lambda: told(60, 0.001), telling)

    # The relay forgets a connection when it sees its end, and the host may not see that. These count for their own slot.
    def hello(name):
        return client(name, "hello", "198.18.0.1", 51821, HELLO) == READY

    start(connections=50, total={"connections": 100})
    many = int(client("a", "ghosts", WORLD, 8000, 130) or 0)
    count = (len(connections("relay", JOBS["a"])), len(connections("host", "169.254.198.2")))
    report(
        many == 50 and count[0] == 0 and count[1] >= 50,
        "connections that only the host still has count for their slot",
        f"{many}, {count}",
    )
    report(client("b", "ask", WORLD, 8000).startswith(HOST), "   and the other slot has all of its own")
    report(client("a", "ask", WORLD, 8000) == "", "   a new job there would have no internet")
    jobs = []
    for _ in range(4):
        begin = time.time()
        jobs.append((hello("a") and time.time() - begin < 2, client("a", "ask", WORLD, 8000).startswith(HOST)))
        client("a", "ghosts", WORLD, 8000, 60)
        jobs.append((True, client("b", "ask", WORLD, 8000).startswith(HOST)))
    report(
        all(x and y for x, y in jobs),
        "   but its hello ends them: four short jobs in a row have it, and the other slot too",
        str(jobs),
    )
    hello("a")
    back = weaken("host", ["add @slots_open"])
    many = int(client("a", "ghosts", WORLD, 8000, 130) or 0)
    report(
        many > 60 and client("b", "ask", WORLD, 8000) == "",
        "   and without the rule one slot takes them all",
        str(many),
    )
    back()
    hello("a")
    before = sh(f"systemctl show -P MainPID {NAME}")
    os.rename(f"{host_dir}/socket", f"{host_dir}/away")
    report(not hello("a"), "   without an answer from the host's side a job doesn't start")
    os.rename(f"{host_dir}/away", f"{host_dir}/socket")
    report(
        wait_for(lambda: hello("a"), 30) and sh(f"systemctl show -P MainPID {NAME}") == before,
        "   and the relay goes on",
    )

    # A connection that goes on while the relay ends it comes back at once, so ending all can fail. That is the slot's own loss.
    start(connections=1024, total={"connections": 4096})
    sh(f"systemctl set-property --runtime {NAME} CPUQuota=25%")
    before = sh(f"systemctl show -P MainPID {NAME}")
    full = []
    for _ in range(3):  # all that a slot may have, to end at once, with the other slot's hello right behind
        opened = int(client("a", "ghosts", WORLD, 8000, 1000) or 0)
        first = subprocess.Popen(
            ["ip", "netns", "exec", PREFIX + "a", "python3", "-c", CLIENT, "hello", "198.18.0.1", "51821", HELLO],
            stdout=subprocess.DEVNULL,
        )
        time.sleep(0.03)
        begin = time.time()
        full.append((opened, round(time.time() - begin, 2) if hello("b") else 99))
        first.wait()
        time.sleep(0.6)
    report(
        all(n > 900 and t < 2 for n, t in full),
        "ending all that a slot may have open holds the other slot's hello up shortly",
        str(full),
    )
    noise = subprocess.Popen(
        ["ip", "netns", "exec", PREFIX + "a", "python3", "-c", CLIENT, "busy hellos", WORLD, "51821", HELLO]
    )
    waits = []
    while noise.poll() is None:
        begin = time.time()
        waits.append(round(time.time() - begin, 2) if hello("b") else 99)
        time.sleep(0.6)  # its own limit is two a second
    report(
        sh(f"systemctl show -P MainPID {NAME}") == before and max(waits) < 2,
        "a slot that says hello all the time beside connections that never rest ends nothing and holds nobody up",
        f"{len(waits)} hellos of the other slot, the slowest {max(waits):.2f} s",
    )
    sh(f"systemctl set-property --runtime {NAME} CPUQuota=200%")
    # The web site still has thousands of connections that ended here without its knowledge. A new one that gets the port of
    # one of them waits a second for its second try, and `ask` doesn't wait that long.
    ns("world", "ss -K state established '( sport = :8000 )'")

    start(connections=50, total={"connections": 100})
    ask = f'python3 -c \'import socket; socket.socket(socket.AF_UNIX).connect("{host_dir}/socket"); print("IN")\''
    report("IN" not in sh(f"runuser -u daemon -- {ask}", False) and "IN" in sh(f"runuser -u nobody -- {ask}"),
           "   only the relay can ask the host's side")  # fmt: skip

    always["relay"].append("add @open")
    always["host"].append("add @slots_open")
    start(connections=25, total={"connections": 50})
    protection(
        "many open connections of all slots",
        lambda: both("burst", WORLD, 8000, 100) > 120,
        ["\t\tct count over"],
        ["ct count over"],
    )
    always["relay"].clear()
    always["host"].clear()
    start()
    protection("many SSH connections", lambda: int(client("a", "burst", WORLD, 22, 60) or 0) > 30, ["update @ssh"])

    start(cut={"destinations_per_minute": 20})
    client("a", "scan", "44.50.0.", 8000, 60)
    report(wait_for(alerts) and client("a", "ask", WORLD, 8000) == "", "a slot that scans is cut off", alerts())
    report(client("b", "ask", WORLD, 8000).startswith(HOST), "   and the other one isn't")
    report(ns("relay", "wg show krater-relay peers").count("=") == 1, "   the host has no more work with what it sends")
    report("slot-a" in open(f"{runs}/alert").read(), "   there is a file to make a message from")
    wait_for(lambda: 'cut{slot="slot-a"} 1' in open(f"{runs}/metrics.prom").read())
    metrics = open(f"{runs}/metrics.prom").read()
    report(
        'krater_relay_cut{slot="slot-a"} 1' in metrics and WORLD not in metrics,
        "   and the metrics say so, without addresses",
    )
    sh(f"systemctl restart {NAME}")
    report(
        wait_for(lambda: client("b", "ask", WORLD, 8000).startswith(HOST), 20), "after a restart the other slot works"
    )
    report(
        client("a", "ask", WORLD, 8000) == ""
        and wait_for(lambda: ns("relay", "wg show krater-relay peers").count("=") == 1),
        "   and this one stays cut off",
    )

    # The kernel frees the port of an earlier start only a moment after its service ended.
    sh(f"systemctl stop {NAME}")
    held = subprocess.Popen(
        ["ip", "netns", "exec", PREFIX + "host", "python3", "-uc", HOLD_PORT], stdout=subprocess.PIPE, text=True
    )
    got = held.stdout.readline()
    begin = time.time()
    sh(f"systemctl start {NAME}")  # an error when it doesn't wait
    took = time.time() - begin
    report(
        got == "held\n" and took > 2 and wait_for(lambda: client("b", "ask", WORLD, 8000).startswith(HOST), 20),
        "a start waits for a port that is in use",
        f"{took:.1f} s, and {time.time() - begin:.1f} s to the first answer",
    )
    held.wait()

    # The service's folder is the service's: a link in it must not make root write somewhere else.
    sh(f"systemctl stop {NAME}")
    with open(f"{folder}/precious", "w") as f:
        f.write("untouched")
    sh(f"ln -s {folder}/precious {state_dir}/state.json.new")
    relay("resume", False)
    report(open(f"{folder}/precious").read() == "untouched", "`resume` follows no link of the service's")
    os.unlink(f"{state_dir}/state.json.new")
    relay("resume")
    sh(f"systemctl start {NAME}")
    report(wait_for(lambda: client("a", "ask", WORLD, 8000).startswith(HOST), 20), "   and lets the slot back")

    start(cut={"refused_per_minute": 20})
    client("a", "burst", WORLD, 25, 60)
    report(
        wait_for(alerts) and client("a", "ask", WORLD, 8000) == "",
        "a slot that knocks on closed doors is cut off",
        alerts(),
    )
    report(client("b", "ask", WORLD, 8000).startswith(HOST), "   and the other one isn't")

    # A log that is full: the slot is cut off, and `resume` alone lets it back, although the log stays.
    start(log_mbytes=1)
    full = f"{logs}/connections-slot-a-{time.strftime('%Y-%m-%d', time.gmtime())}.log"
    with open(full, "a") as f:
        f.write("x" * 1_100_000)
    shutil.chown(full, "nobody", "nogroup")
    report(wait_for(alerts) and client("a", "ask", WORLD, 8000) == "", "a slot whose log is full is cut off", alerts())
    sh(f"systemctl stop {NAME}")
    relay("resume")
    sh(f"systemctl start {NAME}")
    report(wait_for(lambda: client("a", "ask", WORLD, 8000).startswith(HOST), 20), "   and `resume` lets it back")
    time.sleep(2)
    report(
        client("a", "ask", WORLD, 8000).startswith(HOST) and os.path.getsize(full) > 1_100_000,
        "   for longer than to the next count, with its log",
    )

    month = time.strftime("%Y-%m", time.gmtime())
    start(gbytes_per_month=1, state={"month": month, "bytes": 0, "slots": {"slot-a": 990_000_000}})
    report(client("a", "ask", WORLD, 8000).startswith(HOST), "before the slot's share of the month is used")
    client("a", "speed", WORLD, 9000, 2)
    report(wait_for(alerts) and client("a", "ask", WORLD, 8000) == "", "   and after it", alerts())
    report(client("b", "ask", WORLD, 8000).startswith(HOST), "   the other slot goes on")
    start(total={"gbytes_per_month": 1}, state={"month": month, "bytes": 990_000_000})
    client("a", "speed", WORLD, 9000, 2)
    ended = wait_for(lambda: sh(f"systemctl is-active {NAME}", False).strip() == "failed", 8)
    report(ended, "the month's limit for all ends the relay", alerts())
    time.sleep(3)
    report(sh(f"systemctl is-active {NAME}", False).strip() == "failed", "   and it doesn't start again by itself")
    report(open(f"{runs}/metrics.prom").read() == "krater_relay_up 0\n", "   and the metrics say that it isn't there")

    # A cleanup that fails: the metrics must still say that the relay is away.
    os.makedirs(bad, exist_ok=True)
    os.makedirs(f"/run/systemd/system/{NAME}.service.d")
    with open(f"{bad}/nft", "w", opener=lambda p, f: os.open(p, f, 0o755)) as f:
        f.write('#!/bin/sh\n[ -n "$SERVICE_RESULT" ] && exit 1\nexec /usr/sbin/nft "$@"\n')
    unit = open(f"/run/systemd/system/{NAME}.service").read()
    posts = [line for line in unit.splitlines() if line.startswith("ExecStopPost=")]
    for order, says in ((posts, "krater_relay_up 0"), ((posts[1], posts[0]), "krater_relay_up 1")):
        with open(f"/run/systemd/system/{NAME}.service.d/bad.conf", "w") as f:
            f.write(
                f"[Service]\nEnvironment=PATH={bad}:/usr/sbin:/usr/bin:/sbin:/bin\nExecStopPost=\n"
                + "\n".join(order)
                + "\n"
            )
        sh("systemctl daemon-reload")
        start()
        wait_for(lambda: "krater_relay_up 1" in open(f"{runs}/metrics.prom").read())
        sh(f"systemctl stop {NAME}")
        metrics = open(f"{runs}/metrics.prom").read()
        report(
            says in metrics,
            "a cleanup that fails: the metrics say that the relay is away"
            if order is posts
            else "   and not in the other order",
        )
    shutil.rmtree(f"/run/systemd/system/{NAME}.service.d")
    sh("systemctl daemon-reload")

    # The relay doesn't go on without the host's table, or with a log that isn't complete. Newer kernels give it room for
    # thousands of events by themselves (4 MB), so this one gives what the older ones do, and a burst is too much for it.
    room = sh("sysctl -n net.core.rmem_max").strip()
    sh("sysctl -qw net.core.rmem_max=212992")
    start()
    ns("host", "nft delete table inet krater_relay")
    before = sh(f"systemctl show -P MainPID {NAME}")
    report(
        wait_for(lambda: sh(f"systemctl show -P MainPID {NAME}") != before),
        "the relay ends when the host's rules are gone",
    )
    report(wait_for(lambda: client("a", "ask", WORLD, 8000).startswith(HOST), 20), "   and starts again with them")
    before, reader = sh(f"systemctl show -P MainPID {NAME}"), inner()
    os.kill(reader, signal.SIGSTOP)
    client("a", "burst", WORLD, 8000, 900)
    os.kill(reader, signal.SIGCONT)
    report(
        wait_for(lambda: sh(f"systemctl show -P MainPID {NAME}") != before) and "lost new connections" in said(),
        "   also when the log lost a connection",
    )
    sh(f"sysctl -qw net.core.rmem_max={room}")

    # Docker has iptables drop what is forwarded, if it is what turned forwarding on.
    sh(f"systemctl stop {NAME}")
    ns("host", "sysctl -qw net.ipv4.ip_forward=0")
    docker.append(subprocess.Popen(["containerd", "-c", "/dev/null", "-a", f"{folder}/containerd", "--root", f"{docker_dir}/c", "--state", f"{folder}/c"],
                                   stderr=subprocess.DEVNULL))  # fmt: skip
    wait_for(lambda: os.path.exists(f"{folder}/containerd"))
    docker.append(subprocess.Popen(["nsenter", f"--net=/run/netns/{PREFIX}host", "dockerd", "--containerd", f"{folder}/containerd", "--data-root", docker_dir,
                                    "--exec-root", f"{folder}/d", "--pidfile", f"{folder}/docker.pid", "-H", f"unix://{folder}/docker"],
                                   stderr=subprocess.DEVNULL))  # fmt: skip
    drops = wait_for(lambda: "-P FORWARD DROP" in ns("host", "iptables -S FORWARD"), 30)
    report(drops, "Docker runs on the host, and drops what others forward")
    for on in (False, True):
        sh(f"systemctl stop {NAME}")
        config = json.load(open(f"{folder}/config.json")) | {"iptables": on}
        with open(f"{folder}/config.json", "w") as f:
            json.dump(config, f)
        sh(f"systemctl start {NAME}")
        works = wait_for(lambda: client("a", "ask", WORLD, 8000).startswith(HOST), 20 if on else 3)
        report(
            works == on,
            f"on a host with Docker, {'with' if on else 'without'} `iptables`, jobs {'have' if on else 'have no'} internet",
        )

    sh(f"systemctl stop {NAME}")
    left = ns("host", "nft list ruleset") + ns("host", "ip link")
    report("krater" not in left and "published" in left, "stopping leaves nothing on the host but what was there")
    ns("host", "sysctl -qw net.ipv4.conf.eth0.forwarding=0")
    refused = subprocess.run(
        f"ip netns exec {PREFIX}host {program} -config {folder}/config.json check",
        shell=True,
        capture_output=True,
        text=True,
    )
    report("doesn't forward" in refused.stderr, "a host that forwards nothing is refused, not changed")
except BaseException:
    print(said())
    raise
finally:
    for p in reversed(docker):
        p.terminate()
        p.wait()
    clean_unit()
    clean()
print("FAILED" if failed else "The relay holds.")
sys.exit(bool(failed))
