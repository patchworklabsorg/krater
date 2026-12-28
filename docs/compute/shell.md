# A shell in a running job

A member can open a terminal in their own running job on a partner machine, to see why it does what it does. It is a
debug tool, not a machine to work on: partner machines have no boxes.

It is off until an admin turns it on ("Turning it on" below).

**Not all of it is in this repository yet.** The runner's and the machine agent's part come with
[#314](https://github.com/patchworklabsorg/krater/pull/314) and
[#323](https://github.com/patchworklabsorg/krater/pull/323). Until machines have that agent, no job has a shell, and
`krater ssh` and the job's page say that the machine's agent is too old.

## The rules

**Who.** The member who queued the job, as long as they are on the project's team. An admin can in any team's job, with a
reason. The team sees that: on the job's page, in its history, and in the project's Slack channel. Nobody else can, the
rest of the team included. Each session, each end and each refusal is an audit event. Krater keeps who, when, for how
long, from which key, how many bytes, and why it ended. It never records what was typed or shown.

**Which jobs.** Any job, in any project, on a provider whose jobs can have a shell. There is nothing to ask for when it is
queued, and a job never waits for a machine that can have one. An admin can stop shells for a project. Krater decides when
the job starts on a machine, since the sandbox is made with a shell or without one. So a job that started before shells
were on, or on a machine that wasn't ready for them, has none until it starts again. `krater ssh` and the page say which.

**No root and no `sudo`.** That is fixed, and no setting changes it.

**The limits.** An admin changes them for each provider on `/admin/compute`:

| Limit | Default | Most |
| --- | --- | --- |
| A session | 60 minutes | 8 hours |
| Without typing | 10 minutes | 60 minutes |
| The data of a session, both ways together | 1 GB | 100 GB |

How long the job itself may run doesn't change: its own runtime and spend cap hold, with a shell or without. A limit that
began when somebody opens a shell would end the long run that they came to look at.

One session at a time is fixed. The same person who opens another one takes over from their first.

**A job on several machines** has one shell for the whole job. It opens on machine 1, or on the one that `--machine`
names, and the page and the CLI say which. It ends when that machine is replaced, or when the job's machines start
another round.

**When access ends, the session ends.** Krater looks at each heartbeat of the job, every 15 seconds while a
shell is open, and stops naming the session when: the person left the team, an admin turned shells off for the project or the provider, the site no longer
agrees, or the key was taken off the account. Each minute the worker asks Weave again about the person. If Weave can't
answer for a while, the session ends too.

## Turning it on

All of these are needed, in this order. Projects need nothing: an admin can stop shells for one under **Compute settings
for this project**, with a reason, and only an admin who isn't on its team can allow them again.

1. **The gateway** runs, and the proxy sends its two addresses there ("The gateway" below).
2. **The machine's agent** has its
   part of this (1.8.0), and its [escape test with a shell](partner.md#the-machine-agent) passed.
3. **The partner agreed**: `"shells": true` for the site in the [sites file](partner.md#the-sites-file).
4. **The provider**: an admin ticks "Shells in running jobs" on `/admin/compute`, with a reason.

Without the first, a shell is offered and then doesn't open, so turn on the last only when the gateway runs. The third or
the last turned off stops new sessions and ends the open ones. The jobs go on.

## The way to the shell

```
member's ssh -- krater CLI -- gateway -- runner (host) -- one socket pair -- helper -- terminal -- shell
                                                          |------------- the job's sandbox -------------|
```

- The connection is ssh from end to end. The member's own `ssh` speaks to the **helper**, a small ssh server in the
  sandbox. The runner and the gateway copy bytes that they can't read.
- The runner calls out to Krater. The machine opens no port, and the sandbox's network rules stay as they are: the job has
  no new way to anywhere.
- The runner always calls its own Krater address. No answer can send it to another one.

## On the machine

**The sandbox is the job's.** The guard starts the helper after all its checks, right before it becomes the job's command.
So the helper has the same user, namespaces, system call filter and limits. There is no root and no `sudo`, and no
setting for it: the job's user can't become another one (`no_new_privs`, and no capability).

**What a job that can have a shell has more than another:** a private `devpts` at `/dev/pts`, and one open socket to the runner. The
system call filter is the same. The guard and the host both check, before the job starts:

- the terminals are not the machine's own, and nobody else's are there;
- the kernel's limit on them is there (`max=128`). A machine has a few thousand terminals for everybody. Without this
  limit, one job could take the last one, and nobody could open a shell on the machine. Apptainer has no setting for it, so
  the runner sets it from outside while the guard waits. The job can't change it;
- a job that can't have one has no terminals at all, as before.

**Nothing that the sandbox says is trusted.** The job runs as the same user as the helper, so it can end the helper or
answer in its place. Then only its own shell breaks. A frame that can't be read, or many bytes that belong to no session,
turn the shell off for the rest of the job. The job goes on.

**Who may enter.** Krater names the session, with the member's public keys, in its answer to a heartbeat. The helper takes
only those keys. The member's `ssh` checks the host key, which the runner made for this job and reported to Krater.

**What the shell does not do:** port forwarding, X11, agent forwarding, `sftp`, or a second shell in one connection.

**Limits.** The runner, outside the sandbox, enforces those that protect something:

| Limit | Where |
| --- | --- |
| The time of a session | runner |
| The bytes of a session, and 1 MB a second | runner |
| Krater ends it, or a member loses access: at the next heartbeat | runner |
| No answer from Krater for 2 minutes | runner |
| Nothing typed for too long | helper; and the runner when no byte at all came from the member |

Only the helper can see typing, because the runner sees nothing but encrypted bytes. So a job could switch off its own
idle limit. It can't switch off the others.

**The end.** When the job ends, moves to another machine or is stopped, the session ends with it. The sandbox's processes
end as a whole, with everything that was started in the shell. The runner reports each end with its reason and its bytes.

## The runner's calls

| | |
| --- | --- |
| Answer to `/start` | `"shell": {"offered": true}`, or nothing: then the runner does all as it did before shells |
| How often | a heartbeat each minute as for any job, and every 15 seconds while a shell is open. So a shell opens within about a minute |
| Heartbeat | `"shell": {"ready": true, "host_key": "ssh-ed25519 ..."}` |
| Answer to it | `"shell": {"session": {"id", "ticket", "keys", "ends_in", "idle_seconds", "max_bytes"}}`, or `null` for none. A session that is no longer named ends |
| `GET /runner/v1/shell` | a WebSocket at the gateway, with the ticket in the `Authorization` header |
| `POST /runner/v1/shell/ended` | `{"session", "reason", "bytes_in", "bytes_out"}` |

Reasons: `logout`, `idle`, `time`, `bytes`, `revoked`, `no_contact`, `job_ended`, `lost`, `failed`.

## The gateway

`gateway/` is a small Go program that joins the two sides. Each side comes with a ticket in the `Authorization` header:

| Side | Address | Where the ticket comes from |
| --- | --- | --- |
| member | `/shell/v1/connect` | the answer to `POST /api/v1/jobs/{id}/shell` |
| runner | `/runner/v1/shell` | the answer to a heartbeat |

The gateway gives the ticket to the portal (`POST /shell/v1/accept`, `{"side"}`), which uses it up and answers
`{"session", "ends_in"}`. The two sides with the same session get each other's messages. A ticket works once, for one side,
for two minutes. The gateway has no database and no secret, and can't read what goes through, which is ssh. So one that is
taken over could end sessions and see when somebody types. It couldn't open a shell: the member's `ssh` checks the job's
host key, and the job takes only the member's own keys.

It ends a session when one side is gone, a minute after the session's time, and when one side is alone for two minutes. It
passes the runner's reason on, so the member's CLI can say why.

**Running it.** The program is in the app's image. It needs no database, no volume and none of the app's settings:

```
/app/gateway/dist/krater-gateway
KRATER_GATEWAY_PORTAL_URL=http://portal:8000   # the portal, inside the server
KRATER_GATEWAY_LISTEN=:8022                    # the default
```

- Run exactly one. Two wouldn't know of each other's sessions.
- The proxy in front of Krater sends these two addresses there, on Krater's own name, with WebSocket upgrades, and with at
  least 60 seconds for a quiet connection (the gateway sends a ping every 30): `/shell/v1/connect` and
  `/runner/v1/shell`, exactly. Everything else under `/shell/` and `/runner/` stays with the portal. `/shell/v1/accept`
  needs no way in from outside.
- When it restarts, open sessions end. The jobs go on.

Without it nothing else breaks: `krater ssh` says that the gateway doesn't answer.

## Tests

- `runner/shell_test.go`: the frames (also with a fuzzer), the limits, and a sandbox that lies.
- `runner/shell_linux_test.go`, with real Apptainer: a shell in a running job, other keys, forwarding, the end of a job,
  terminals that are not the job's own, and a job that takes all the terminals it can.
- `gateway/main_test.go`: who gets in, that sessions don't mix, and each way that one ends.
- `krater-runner sandbox-check --shell`: the [escape test](runner.md#the-escape-test) with a shell. It makes the same attempts,
  then opens a shell through the real helper and tries to get out of there too. The agent runs it on each machine
  ([partner.md](partner.md#the-machine-agent)), and no job has a shell on a machine that hasn't passed.
