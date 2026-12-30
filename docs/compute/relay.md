# The relay for partner compute

A job on a partner's machine must not show the public address of the partner's site, and must not reach the site's
network. So the job has one way out: a WireGuard link to a relay that Patchwork runs. A web site that the job opens sees
the relay's address. If the relay is away, the job has no internet. It never falls back to the site's network.

`relay/` is the relay's side. The kernel's WireGuard and nftables carry the traffic. `krater-relay` sets them up, counts,
writes the connection log and stops the relay when a limit is passed. It sees addresses and ports, never what is in a
connection. It holds no secret of Krater: only its own WireGuard key.

## On a shared production host

The relay can run on a host that has other work. It is built so that the host's own work wins:

- **Its own network namespace.** Job traffic is in there, and leaves through one virtual link, `krater-up`. The namespace
  belongs to the service. When the service ends for any reason, the kernel removes the namespace with every link in it.
  The relay never runs without its log and its limits.
- **No right on the host.** The service runs as `krater-relay` and has no capability. It makes a user namespace, and can
  change the network inside that only. It can't put a link into the host's own network, which a service with
  `CAP_NET_ADMIN` can do, also with systemd's `PrivateNetwork=`. Root runs two short steps: the setup at the start, and
  the cleanup at the end. A second service, `krater-relay-host`, has `CAP_NET_ADMIN` on the host for one task: it ends a
  slot's connections in the host's table. It takes the name of a slot from the relay, and nothing else from anyone.
- **Two rule sets.** One is in the namespace. The other is on the host, in a table of its own, and says what may come out
  of `krater-up`: only traffic to the internet, by the uplink. Each blocks the host's services and networks by itself. If
  the host's table goes away, for example because someone loads a firewall again, the relay ends and starts again with it.
- **Limits for the host.** All jobs together have a limit for bandwidth, packets, new connections, open connections and
  traffic in a month. They are in both rule sets. The process has limits for memory (128 MB), CPU (25 % of one) and tasks.

**What bounds the host's CPU.** The kernel encrypts, decrypts and filters outside the service's CPU limit, and a small
packet costs as much as a large one. So there are limits on bytes and on packets, for each slot and for all. After
decryption a slot's own limit comes before the shared one: a slot that floods does not use up what the others share.

A packet must be decrypted before the relay knows its slot, and all GPUs of a machine can come from one address. So
these limits hold before decryption, in this order:

1. The partner's machine sends at most 40,000 packets a second for a job.
2. The host drops what one link (one address and port) sends to `listen_port` above its limit. This limit is a quarter
   more than what a slot may send: `limits.packets_per_second`, or `limits.mbytes_per_second` in packets of 1160 bytes
   if that is more. So a job that floods does not slow the other jobs of its machine.
3. The host drops what one machine (one address) sends above `slots_per_machine` times that. A machine that is taken
   over can send from many ports, and then only this limit holds. It can slow the jobs behind its own address, but no
   others.

The relay does not use IPv6: the host drops all IPv6 to `listen_port`. When a slot is cut off, its key goes away too,
and then the host only drops its packets. If the machines come over Tailscale, `tailscaled` on the host decrypts first,
in user space. Nothing in the relay can limit that work: only the partner's machine does. So give `tailscaled` a CPU
limit if the host's other work needs it. All traffic passes the host's network card twice.

## Configuration

`/etc/krater-relay/config.json`. A field with an unknown name is an error.

| Field | Default | Meaning |
| --- | --- | --- |
| `listen_port` | | UDP port for WireGuard, 1024 to 65535 |
| `private_key_file` | | the relay's key (`wg genkey`), root only, mode 0600 |
| `uplink` | | the host's interface to the internet. Jobs leave by this interface only |
| `host_addresses` | | the host's public addresses, as the internet sees them. A provider can translate them, and then the host does not know them |
| `outgoing_address` | | an address of the host's that only jobs use (optional, see below) |
| `blocked` | | more networks that no job may reach. Then others must not be able to read the file |
| `blocked_file` | | a file with more of them, one in a line, that others can't read. All public networks of each partner site must be in one of the two lists: no job starts on a machine of a site that is not (see "What stays open") |
| `iptables` | false | let the relay's traffic through iptables' `FORWARD` chain. Necessary on a host with Docker |
| `peers` | | one for each GPU of each machine: `name`, `public_key`, `address` in 198.18.0.0/15, but not 198.18.0.1 (the relay's own) or one in 198.19.0.0/24 (the machines of a [cluster](clusters.md#the-network)). 64 at most |
| `slots_per_machine` | all peers | the most GPUs that come from one address: those of a machine, or of all machines behind one router. It sets how much one address may send |
| `limits.mbytes_per_second` | 25 | for each slot, each way |
| `limits.packets_per_second` | 25000 | for each slot, each way |
| `limits.new_connections_per_second` | 20 | for each slot. A burst of twice that is allowed |
| `limits.connections` | 1024 | open at once, for each slot |
| `limits.gbytes_per_month` | an equal share | both ways. More cuts the slot off |
| `limits.log_mbytes` | an equal share | size of the slot's connection log. More cuts the slot off |
| `total.mbytes_per_second` | 50 | for all slots together, each way |
| `total.packets_per_second` | 50000 | for all slots together, each way |
| `total.new_connections_per_second` | 100 | for all slots together. With much more, the kernel can lose lines of the log, and then the relay ends |
| `total.connections` | 8192 | for all slots together, at most an eighth of what the host can track. It must be at least `limits.connections` times the number of peers |
| `total.gbytes_per_month` | | both ways. More stops the relay. It has no default, because it depends on the host |
| `total.log_mbytes` | 4000 | size of the connection log. More stops the relay |
| `total.min_free_mbytes` | 2000 | less free space than this on the log's disk stops the relay |
| `cut.refused_per_minute` | 600 | more refused packets than this cut the slot off |
| `cut.destinations_per_minute` | 1000 | connections to more addresses than this (a scan) cut the slot off |
| `cut.destinations_per_day` | 5000 | the same for a slow scan. A day is a day in UTC, and a restart starts it again |
| `log_days` | 30 | how long the connection log is kept |

A peer is a job slot. Its name goes to the log and the metrics: do not name a site or a machine in it.

The kernel puts parts of one download together before the rules see them, so `packets_per_second` counts what the host
really handles, not what is on the wire. If the slots' limits for bandwidth, packets or new connections are together
more than the total, several slots that flood together can slow the others. To exclude that, set each limit to the total
divided by the number of slots.

**A second server.** The relay can run on more than one ([partner.md](partner.md#the-machine-agent), "More than one server
for the relay"). Give each the same private key, `peers`, `blocked` networks and limits. A place's limits and its
monthly traffic count on each server apart.

## What the rules refuse

- private, link-local, cloud metadata, tailnet (100.64.0.0/10) and reserved addresses
- the networks in `blocked`. The host's table drops them in silence, and the journal does not name them. The rules in the
  namespace do not know them. So for a job they are like an address where nobody is: a closed port gives the same answer,
  and each try counts against the same limits. A job can't find a site's address by a difference
- every address and service of the host: public, tailnet, loopback, containers and their published ports
- every interface of the host other than the uplink, whatever the address
- one job to another, and connections from outside to a job
- all UDP except DNS (53), and DNS above 20 questions a second for each slot, so that a job can't flood others or use open
  servers to do it. Programs that try QUIC (443) fall back to TCP
- TCP ports that abuse goes to and that jobs do not need: mail (25, 465, 587, 2525), telnet and Android's debugger (23,
  2323, 5555), Windows networking and remote desktop (135 to 139, 445, 3389), VNC (5900 to 5910), and databases that are
  often open by mistake (1433, 3306, 5432, 6379, 9200, 11211, 27017)
- SSH (22) above 10 new connections a minute for each slot. That is enough for git, and too slow to guess passwords
- each protocol other than TCP and UDP, and all IPv6
- traffic above the limits

`relay/test_relay.py` tests these with real traffic, with the rules and without them.

## When a job ends

A connection that is silent for ten minutes is forgotten (the kernel's own default is five days). The relay also ends all
connections of a slot:

- when a new job starts there. The machine says hello to 198.18.0.1 in the tunnel before the job's first process, and
  waits for the answer. Without an answer the job does not start. The hello has the public networks of the machine and
  its site. If one line of `blocked` does not hold each of them whole, the answer says so, and the job does not start
- when the slot's machine sent nothing for two minutes. A link that is in use sends something every 25 seconds
- when the slot is cut off

The relay answers the hellos of each slot apart from the others', one at a time, and the host's side does the same. To end
the connections of a slot that never rests can take seconds on a slow host, and the other slots do not wait for that.

The partner's machine gets almost no new right for this. A hello comes through the slot's own key and is about that slot
only. But a machine can ask if a network is blocked, so an owner of a machine who guesses can learn where another partner
is. A job can't: the relay answers only a hello, and the job's own network rules let no packet to 198.18.0.1.

The host has a table of connections too, and can keep one that the relay has forgotten: a job can end a connection with
a packet that only the relay sees. Such an entry counts against the slot's own limit on the host, never against other
slots. A slot's ports tell which entries are its own. The relay asks `krater-relay-host` to end these also, each time
that it ends a slot's connections. If that fails, or a connection of the slot
comes back while the relay ends it, the relay does not answer the hello, and the new job does not start. The other slots
go on.

## Watch and stop

`systemctl stop krater-relay` ends all relay traffic at once. Running jobs then have no internet.

- **Metrics.** `/run/krater-relay/metrics.prom`, for the Prometheus node exporter: for each slot its bytes, connections,
  refused packets, traffic of the month and if it is cut off; for the relay the traffic of the month with its limit, the
  size of the log and the time of the last count. When the relay ends, the file says `krater_relay_up 0`.
- **Automatic cut.** A slot above a limit in `cut`, or above its share of the month or of the log, has no internet from
  that moment, also after a restart. The other slots go on. The journal has a line that starts with `ALERT`.
  `/run/krater-relay/alert` lists all slots that are cut off now, one in a line, for a push message.
- **Automatic stop.** Above `total.gbytes_per_month` or `total.log_mbytes`, or below `total.min_free_mbytes`, the relay
  ends and does not start again by itself.
- **After that**, a person looks at the log, and then runs `systemctl stop krater-relay`, `krater-relay resume` and
  `systemctl start krater-relay`. After a month's limit, `krater-relay resume 100` allows 100 GB more this month, for
  each slot and for all. When the reason was the size of a log, `resume` lets that log grow by its limit once more. The
  log stays. The allowance ends when the old days are deleted, and `total.min_free_mbytes` holds in any case.

**Connection log.** `/var/log/krater-relay/connections-<slot>-<day>.log` has one line for each new connection: the time
(UTC), the slot, the protocol, the port that the world saw, and the address and port of the other end. A second line has
the end of the connection. It has no contents and no names of sites. It is for complaints about abuse: search it for the
complaint's address, port and time, and look up in Krater which job had that slot then. Only root and the service can
read it. After `log_days` days a file is deleted. If the relay loses a line about a new connection, it ends and starts
again. It can lose an end when many connections end at once: the journal then says so.

Each slot has its own part of the ports 16384 to 32767. The host's own connections start at 32768, so the host does not
have to change a port again. Do not run a service of the host's on a port in that range that connects outwards from it.

## Install

The relay needs Linux with systemd, `wireguard-tools`, `nftables`, `iproute2`, `util-linux`, and the kernel modules
`wireguard`, `nf_conntrack_netlink` and `nfnetlink_cttimeout`. The kernel must let the service make a user namespace
(`sysctl user.max_user_namespaces` is not 0).

1. Build with `CGO_ENABLED=0 GOOS=linux go build -o krater-relay .` and copy it to `/usr/local/bin/`.
2. Make the user: `useradd --system --no-create-home --shell /usr/sbin/nologin krater-relay`.
3. Write the key (`root`, mode 0600) and the configuration (`root:krater-relay`, mode 0640). Copy `krater-relay.service`
   and `krater-relay-host.service` to `/etc/systemd/system/`. The first starts and stops the second. On Ubuntu 24.04 or
   later, copy `krater-relay.apparmor` to `/etc/apparmor.d/krater-relay` and run `apparmor_parser -r` on it: that system
   lets only programs with a profile make a user namespace.
4. The host must forward packets on the uplink (`net.ipv4.conf.<uplink>.forwarding=1`). The relay refuses to start
   without it and does not change it. On a host that did not forward before, this makes it a router for the uplink's
   neighbours. Then add a rule for them: `iifname <uplink> oifname != "krater-up" drop` in the forward chain.
5. A firewall on the host that refuses forwarded packets must accept those from and to `krater-up`. Docker is one: it
   sets iptables to drop them, and then `"iptables": true` adds the two rules at the start and takes them away at the end.
   A DHCP client or a network manager must leave `krater-up` alone.
6. Let UDP to `listen_port` in, from the partner machines only. Over a tailnet: only on the tailnet's interface, with an
   access rule for that one port.
7. Run `krater-relay check`, then `systemctl enable --now krater-relay`.

To remove it: `systemctl disable --now krater-relay`, then delete the units, the program, the user and the folders
`/etc/krater-relay`, `/var/lib/krater-relay`, `/var/log/krater-relay` and `/run/krater-relay`. Stopping it already
removes its links and its table of rules.

**When it breaks**, jobs lose their internet, partner machines report that they are not available, and the host's other
work goes on: nothing of the host's own traffic goes through the relay. If the cleanup itself fails, the host's table
`krater_relay` stays. It has rules about `krater-up` and `listen_port` only.

**An address of its own.** By default the world sees the host's address for all that jobs do. If someone blocks that
address, the host's other work is blocked too. With `outgoing_address` jobs leave by another address of the same host.
For that the provider must route a second IPv4 address to the host, it must be on the uplink, and no service may use it.

The MTU inside the link is 1200, so that WireGuard fits in Tailscale's 1280.

## What stays open

- **A public network of a site that nobody named.** The machine sends those that it can see (its own addresses and routes)
  and those in its agent's settings. A public address of the site that is in neither is not known to the relay. A job that
  knows such an address can open what the site shows to the whole internet. It arrives from the relay's address, as any
  other visitor, so it gets no trust that the site gives to its own network.
- **Abuse within the limits.** A job can attack a web site slowly over ports 80 and 443. The log then says which slot it
  was. Complaints go to the owner of the relay's address.
- **Names.** The relay does not look at DNS. A job can look up any name with a public resolver.
- **The service itself.** Someone who takes it over can read the relay's WireGuard key, change the rules in the
  namespace, and make the kernel listen on another free UDP port of the host for WireGuard. The host's table still
  holds: no private network, no service of the host, and the limits for all together. It can ask
  `krater-relay-host` to end the relay's own connections, and nothing else.
- **The host's kernel** handles packets that a hostile job made. A fault in the kernel's network code would be a fault of
  the whole host. Only a separate machine, or a virtual machine, removes that.
