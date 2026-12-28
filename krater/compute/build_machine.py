#!/usr/bin/env python3
"""Build one approved definition file into a SIF, on a new amd64 Ubuntu 24.04 machine that is deleted afterwards.

Run as root on that machine, from the command that Krater shows (docs/compute/definition-files.md, "Build by hand"):

    sudo python3 krater-build.py https://krater.example

Or, on a machine that Krater rented (`krater.compute.auto_build`), from its first boot's script and with nobody there:

    python3 krater-build.py auto https://krater.example /root/krater-ticket

It uses only Python's standard library, because Krater serves this file as it is. The definition file's `%post` runs any
code its author likes. What this script does about that:

- `%post` runs as a user without root, in a PID namespace that ends with the build, so nothing it starts lives on.
- The firewall refuses private, link-local and metadata addresses. The script checks it before the build and after.
- The build ticket isn't on the machine during the build. A short-lived process asks for it before, to fetch the text,
  and another asks for it again after, to upload. With `auto` it is, but only in this process's memory, which the
  build's user can't read: every copy on the disk is deleted first.

A `%post` that breaks out of all of this to root can cheat the check after the build too. That's why the machine has no
credential, no cloud role and no private network, and why it is deleted."""

from __future__ import annotations

import contextlib
import getpass
import glob
import hashlib
import http.client
import ipaddress
import json
import os
import platform
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import BinaryIO

APPTAINER_VERSION = "1.6.1"
APPTAINER_URL = (
    f"https://github.com/apptainer/apptainer/releases/download/v{APPTAINER_VERSION}/"
    f"apptainer_{APPTAINER_VERSION}_amd64.deb"
)
#: Of that file, as GitHub's release page gives it.
APPTAINER_SHA256 = "e1354c1906e464874c569f1403d9cca52d9e829abd10238344910a4b493e3586"
PACKAGES = ("ca-certificates", "nftables", "uidmap")
#: Before each line that the build prints.
PREFIX = "[build] "
#: How much of a line follows it. Fixed and narrow: the size of the screen can change while the build runs.
WIDTH = 60
#: The exit code of a step that can be tried again.
RETRY = 3
BUILD_SECONDS = 3 * 60 * 60
#: With less than this free after a build that failed, the disk was the reason.
FULL_BYTES = 1 << 30
#: Seconds between the tries of an upload that nobody watches.
UPLOAD_WAITS = (60, 120, 300, 600)
USER = "krater-build"
WORK = "/var/lib/krater-build"
RESOLVERS = ("1.1.1.1", "9.9.9.9")
#: Where a build may not connect: this machine's networks and its cloud's services. 168.63.129.16 is Azure's.
BLOCKED_V4 = (
    *("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "168.63.129.16/32", "169.254.0.0/16", "172.16.0.0/12"),
    *("192.0.0.0/24", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/3"),
)
#: 64:ff9b::/96 and 2002::/16 lead to IPv4 addresses.
BLOCKED_V6 = ("64:ff9b::/96", "2002::/16", "fc00::/7", "fe80::/10", "ff00::/8")
METADATA = ("169.254.169.254", 80)
#: Azure's platform address (its agent's and DNS's), which serves the VM's own settings. Elsewhere a public address,
#: also refused by the firewall above.
PLATFORM = ("168.63.129.16", 80)
TABLE = "krater_build"
#: One whole part of an upload (`runner_api.PART_BYTES`).
TEST_BYTES = 64 << 20
RULES = f"""
table inet {TABLE} {{
  chain out {{
    type filter hook output priority -10; policy accept;
    oifname "lo" accept
    ct state established,related accept
    # How IPv6 finds its router and neighbours, on the link-local addresses refused below. An admin's session needs it.
    icmpv6 type {{ nd-router-solicit, nd-neighbor-solicit, nd-neighbor-advert }} accept
    ip daddr {{ {", ".join(BLOCKED_V4)} }} reject
    ip6 daddr {{ {", ".join(BLOCKED_V6)} }} reject
  }}
}}
"""


#: Where a first boot's script, with the ticket in it, is kept: by cloud-init, and by Azure's agent.
SCRIPT_COPIES = (
    "/var/lib/cloud/instances/*/user-data.txt*",
    "/var/lib/cloud/instances/*/vendor-data*.txt*",
    "/var/lib/cloud/instances/*/obj.pkl",
    "/var/lib/cloud/instances/*/scripts/*",
    "/var/lib/cloud/instances/*/cloud-config.txt",
    "/run/cloud-init/instance-data-sensitive.json",
    "/var/lib/waagent/ovf-env.xml",
    "/var/lib/waagent/CustomData",
)


class Stop(Exception):
    """The build can't go on. The message says what to do. `code` is for Krater, one of `auto_build.FAILURES`, when it
    says more than which step this is. `status` is Krater's answer, when that is why."""

    def __init__(self, message: str, *, code: str | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.code, self.status = code, status


def say(text: str) -> None:
    print(f"\n== {text}", flush=True)


def run(*command: str, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=True, **kwargs)


# -- The machine ----------------------------------------------------------------------------------------------------


def prepare() -> None:
    if os.geteuid() != 0:
        raise Stop("Run it with sudo.")
    if platform.machine() != "x86_64":
        raise Stop(f"This machine is {platform.machine()}. Krater's machines are amd64, so build on amd64.")
    if os.path.exists(WORK):
        raise Stop("This machine already ran a build. Use a new machine for each one.")
    say(f"Installing Apptainer {APPTAINER_VERSION}")
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    for wait in (15, 30, 60, 120, None):  # a new machine may still be updating itself
        try:
            run("apt-get", "update", "-qq", env=env)
            break
        except subprocess.CalledProcessError:
            if wait is None:
                raise
            time.sleep(wait)
    install = ("apt-get", "-o", "DPkg::Lock::Timeout=300", "install", "-y", "-qq", "--no-install-recommends")
    run(*install, *PACKAGES, env=env, stdout=subprocess.DEVNULL)
    package = "/root/apptainer.deb"
    urllib.request.urlretrieve(APPTAINER_URL, package)
    if (found := sha256_of(package)) != APPTAINER_SHA256:
        raise Stop(f"The Apptainer download has sha256 {found}, not {APPTAINER_SHA256}.")
    run(*install, package, env=env, stdout=subprocess.DEVNULL)
    run("useradd", "--create-home", "--home-dir", WORK, "--shell", "/usr/sbin/nologin", USER)
    os.chmod(WORK, 0o711)


def sha256_of(path: str) -> str:
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def block_private_networks() -> str:
    """Refuse the addresses a build may not reach. Returns the rules as the kernel lists them, for `check_network`."""
    say("Blocking private and metadata addresses")
    # The provider's own resolver is often on an address that is blocked next.
    if os.path.islink("/etc/resolv.conf"):
        os.unlink("/etc/resolv.conf")
    with open("/etc/resolv.conf", "w") as file:
        file.writelines(f"nameserver {address}\n" for address in RESOLVERS)
    run("nft", "-f", "-", input=RULES, text=True)
    rules = listed_rules()
    check_network(rules)
    return rules


def listed_rules() -> str:
    done = subprocess.run(["nft", "list", "ruleset"], capture_output=True, text=True, check=False)
    return done.stdout if done.returncode == 0 else ""


def check_network(expected: str) -> None:
    if not expected or listed_rules() != expected:
        raise Stop(
            "THE FIREWALL RULES CHANGED DURING THE BUILD, SO ITS %post GOT ROOT ON THIS MACHINE. Nothing was "
            "uploaded. Don't paste the ticket. Cancel the build in Krater, delete this machine, revoke the file's "
            "approval, and report it to the other admins.",
            code="firewall",
        )
    for address in (METADATA, PLATFORM):
        try:
            socket.create_connection(address, timeout=5).close()
        except OSError:
            continue
        raise Stop(
            "This machine still reaches its cloud's metadata address. Nothing was uploaded. Delete the machine.",
            code="metadata",
        )


# -- The build ------------------------------------------------------------------------------------------------------


def build(definition: str, sif: str) -> None:
    say(f"Building, for at most {BUILD_SECONDS // 3600} hours")
    import pwd  # Linux only: here, so that Krater and its tests also start on Windows

    user = pwd.getpwnam(USER)
    for name in ("cache", "tmp"):
        os.mkdir(f"{WORK}/{name}", 0o700)
        os.chown(f"{WORK}/{name}", user.pw_uid, user.pw_gid)
    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": WORK,
        "LANG": "C.UTF-8",
        "APPTAINER_CACHEDIR": f"{WORK}/cache",
        "APPTAINER_TMPDIR": f"{WORK}/tmp",
    }
    command = [
        # Its own PID namespace: when its first process ends, the kernel ends every other one, whatever its user.
        *("unshare", "--pid", "--ipc", "--fork", "--mount-proc"),
        *("setpriv", "--reuid", USER, "--regid", USER, "--init-groups", "--inh-caps=-all", "--"),
        *("apptainer", "build", "--arch", "amd64", sif, definition),
    ]
    started = time.monotonic()
    # No terminal: `%post` can't type into it. `show` prints its output.
    process = subprocess.Popen(
        command,
        cwd=WORK,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    printer = threading.Thread(target=show, args=(process.stdout,), daemon=True)
    printer.start()
    try:
        code = process.wait(timeout=BUILD_SECONDS)
    except subprocess.TimeoutExpired:
        raise Stop(
            f"The build took longer than {BUILD_SECONDS // 3600} hours. Nothing was uploaded.", code="too_long"
        ) from None
    finally:
        # The group, not only `unshare`: the namespace's first process is in it, and all of the namespace ends with it.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        end_user_processes()
        printer.join(timeout=10)  # the last lines say why a build failed
    if code != 0:
        full = shutil.disk_usage(WORK).free < FULL_BYTES
        raise Stop(
            "Apptainer couldn't build the file; its output is above. Nothing was uploaded.",
            code="disk_full" if full else None,
        )
    print(f"Built in {(time.monotonic() - started) / 60:.0f} minutes.")


def show(output: BinaryIO) -> None:
    """Print what the build says, each line of the screen after `[build]`, so it can't look like this script's own words
    or its ticket prompt. Only printable ASCII: nothing that moves the cursor."""
    column = 0
    while chunk := output.read1(65536):
        shown = []
        for byte in chunk:
            if byte == 0x0A:
                shown.append("\n" if column else PREFIX + "\n")
                column = 0
            elif byte == 0x09 or 0x20 <= byte < 0x7F:
                if column == WIDTH:
                    shown.append("\n")
                    column = 0
                shown.append((PREFIX if column == 0 else "") + (" " if byte == 0x09 else chr(byte)))
                column += 1
        print("".join(shown), end="", flush=True)
    if column:
        print(flush=True)


def end_user_processes() -> None:
    """A second pass over the build user, for a job it left with cron or at."""
    subprocess.run(["crontab", "-r", "-u", USER], capture_output=True, check=False) if shutil.which("crontab") else None
    for _ in range(50):
        if subprocess.run(["pkill", "-KILL", "-u", USER], check=False).returncode == 1:
            return  # none left
        time.sleep(0.1)
    raise Stop("The build left processes that don't end. Nothing was uploaded. Delete the machine.")


# -- Krater, with the ticket ----------------------------------------------------------------------------------------
# Each of these runs in a process of its own (`with_ticket`), so the ticket is gone from memory when it ends.


def with_ticket(action: str, *arguments: str, rules: str | None = None) -> None:
    """Until it works: a mistyped ticket or a short outage must not cost a build of hours. With `rules`, each try
    first checks that the network block still holds."""
    while True:
        if rules is not None:
            check_network(rules)
        code = subprocess.run([sys.executable, "-I", __file__, action, *arguments], check=False).returncode
        if code == 0:
            return
        if code != RETRY:
            raise Stop(f"The step {action!r} ended. Delete this machine.")
        print(
            "\nTry again below. If the ticket ended, start a new build of the same version in Krater, and use its "
            "ticket. Ctrl-C stops.",
            flush=True,
        )


def ask_ticket(word: str = "") -> str:
    known = f"[{word}] " if word else ""
    ticket = getpass.getpass(f"{known}Paste the build ticket (it stays hidden), then press Enter: ").strip()
    if not ticket:
        raise Stop("No ticket.")
    return ticket


# Cloudflare, in front of Krater, answers 403 (error 1010) to the name urllib gives itself.
USER_AGENT = "krater-build"


def call(url: str, ticket: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {ticket}", "User-Agent": USER_AGENT})
    if body is not None:
        request.data = json.dumps(body).encode()
        request.add_header("Content-Type", "application/json")
    for wait in (2, 10, 30, None):
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                said = json.load(exc).get("error", "")
            except (OSError, http.client.HTTPException, ValueError, AttributeError):
                said = ""
            if exc.code < 500 or wait is None:
                said = said or "It gave no reason, so something in front of Krater may have refused."
                raise Stop(f"Krater answered {exc.code}. {said}", status=exc.code) from None
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if wait is None:
                raise Stop(f"Krater didn't answer ({type(exc).__name__}).") from None
        time.sleep(wait)
    raise AssertionError


def fetch(base: str, path: str, ticket: str | None = None) -> None:
    ticket = ticket or ask_ticket()
    answer = call(f"{base}/build/v1/definition", ticket)
    content = answer["content"].encode()
    digest = hashlib.sha256(content).hexdigest()
    if digest != answer["sha256"]:
        raise Stop("The definition file doesn't have the sha256 that Krater gave.")
    with open(path, "wb") as file:
        file.write(content)
    os.chmod(path, 0o644)
    test_upload(base, ticket)
    print(f"Definition file sha256 {digest}. Compare it with the page in Krater.")


def test_upload(base: str, ticket: str) -> None:
    """Upload one whole part of nothing, as `upload` does hours later: a proxy that refuses `PUT`, or a body of that
    size, must stop the build before it starts. The real upload replaces it, and Krater deletes it with the build."""
    answer = call(f"{base}/build/v1/upload", ticket, {"size": TEST_BYTES})
    try:
        put(answer["parts"][0], bytes(TEST_BYTES))
    except Stop as exc:
        raise Stop(
            f"{exc}\nThe build didn't start: this machine couldn't upload a test part of {TEST_BYTES >> 20} MB to "
            "Krater's storage. Its public address must take PUT with bodies of that size (docs/compute/images.md)."
        ) from None
    print("A test upload to Krater's storage worked.")


def upload(base: str, path: str, built_from: str, word: str = "", ticket: str | None = None) -> None:
    # Not through a link: `%post` could make its output one to another file of this machine.
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as file:
        size = os.fstat(file.fileno()).st_size
        ticket = ticket or ask_ticket(word)
        # After a retry it can be the ticket of another build, which must be of the same text.
        if call(f"{base}/build/v1/definition", ticket)["sha256"] != sha256_of(built_from):
            raise Stop("This ticket is for another definition file than the one that was built here.")
        answer = call(f"{base}/build/v1/upload", ticket, {"size": size})
        etags, digest = [], hashlib.sha256()
        for number, url in enumerate(answer["parts"], start=1):
            chunk = file.read(answer["part_bytes"])
            digest.update(chunk)
            etags.append(put(url, chunk))
            print(f"\rUploaded part {number} of {len(answer['parts'])}", end="", flush=True)
    try:
        call(f"{base}/build/v1/complete", ticket, {"etags": etags})
    except Stop as exc:
        raise Stop(
            f"{exc}\nKrater may have the file all the same. Reload the version's page first: if this build is "
            "uploaded or ready there, press Ctrl-C and delete this machine."
        ) from None
    print(f"\nUploaded {size:,} bytes, sha256 {digest.hexdigest()}. Krater computes its own and shows it on the page.")


def put(url: str, chunk: bytes) -> str:
    for wait in (2, 10, 30, None):
        try:
            request = urllib.request.Request(url, data=chunk, method="PUT", headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=600) as response:
                if etag := response.headers["ETag"]:
                    return etag
                raise Stop("Storage's answer to a part has no ETag header. A proxy in front of it may remove it.")
        except (OSError, http.client.HTTPException) as exc:
            if wait is None:
                # Not the exception's own text: it can hold the URL, which lets its reader write this part.
                said = f"status {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
                raise Stop(f"Storage didn't take a part ({said}). Try again.") from None
            time.sleep(wait)
    raise AssertionError


# -- With nobody there ----------------------------------------------------------------------------------------------


def take_ticket(path: str) -> str:
    """Read the ticket and delete every copy of it on this machine's disk, before the build can look for one."""
    with open(path) as file:
        ticket = file.read().strip()
    for name in (path, *(each for pattern in SCRIPT_COPIES for each in glob.glob(pattern))):
        with contextlib.suppress(FileNotFoundError, IsADirectoryError):
            os.unlink(name)
    if not ticket:
        raise Stop("No ticket.")
    return ticket


def report(base: str, ticket: str, body: dict) -> None:
    """Tell Krater how far this is. Krater that doesn't answer stops nothing; one that refuses the ticket does: the
    build was cancelled, or the approval revoked."""
    try:
        call(f"{base}/build/v1/progress", ticket, body)
    except Stop as exc:
        if exc.status == 403:
            raise
        print(f"Couldn't report {body}: {exc}", flush=True)


def auto(base: str, ticket_file: str) -> int:
    """The whole build, without a person: every step once, and Krater hears which one it is and which one failed. It
    tries nothing again that a new machine would do better: Krater rents another one."""
    ticket = take_ticket(ticket_file)
    os.umask(0o022)  # the script that starts this hides its files, and the build's user must read what comes now
    definition, sif = "/root/krater.def", f"{WORK}/tmp/image.sif"
    step = "install"
    try:
        report(base, ticket, {"stage": "installing"})
        prepare()
        rules = block_private_networks()
        step = "fetch"
        report(base, ticket, {"stage": "fetching"})
        fetch(base, definition, ticket)
        shutil.copyfile(definition, f"{WORK}/krater.def")
        step = "build"
        report(base, ticket, {"stage": "building"})
        build(f"{WORK}/krater.def", sif)
        step = "upload"
        check_network(rules)
        report(base, ticket, {"stage": "uploading"})
        for wait in (*UPLOAD_WAITS, None):  # a short outage must not cost a build of hours
            try:
                check_network(rules)
                upload(base, sif, definition, ticket=ticket)
                break
            except Stop as exc:
                if wait is None or exc.code is not None or exc.status in (403, 422):
                    raise
                print(f"\n{exc}\nTrying again in {wait} seconds.", flush=True)
                time.sleep(wait)
    except (Stop, OSError, http.client.HTTPException, subprocess.SubprocessError, LookupError, ValueError) as exc:
        print(f"\nSTOPPED at {step!r}: {exc if isinstance(exc, Stop) else type(exc).__name__}", flush=True)
        status = getattr(exc, "status", None)
        if status != 403:
            code = "refused" if status == 422 else getattr(exc, "code", None) or step
            with contextlib.suppress(Stop):
                report(base, ticket, {"failed": code})
        return 1
    return 0


def main(arguments: list[str]) -> int:
    try:
        match arguments:
            case ["auto", base, ticket_file]:
                return auto(base.rstrip("/"), ticket_file)
            case ["fetch", base, path]:
                fetch(base, path)
            case ["upload", base, path, built_from, word]:
                upload(base, path, built_from, word)
            case [base] if base.startswith(("https://", "http://")):
                base = base.rstrip("/")
                prepare()
                rules = block_private_networks()
                definition, sif = "/root/krater.def", f"{WORK}/tmp/image.sif"
                with_ticket("fetch", base, definition)
                shutil.copyfile(definition, f"{WORK}/krater.def")
                word = secrets.token_hex(4)
                print(f"After the build, paste the ticket only at a prompt that starts with [{word}].", flush=True)
                build(f"{WORK}/krater.def", sif)
                say("Checking the network block, then uploading the file")
                with_ticket("upload", base, sif, definition, word, rules=rules)
                say("Done. Delete this machine now")
            case _:
                raise Stop("Give Krater's address, as in: sudo python3 krater-build.py https://krater.example")
    except Stop as exc:
        print(f"\nSTOPPED: {exc}", file=sys.stderr)
        return RETRY
    except (KeyboardInterrupt, EOFError):
        print("\nSTOPPED. Delete this machine.", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"\nSTOPPED: {exc.cmd[0]} failed. Nothing was uploaded.", file=sys.stderr)
        return 1
    return 0


def is_blocked(address: str) -> bool:
    """Whether the firewall refuses `address`. For the tests: the kernel reads `RULES` itself."""
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip  # ::ffff:10.0.0.1 leaves the machine as an IPv4 packet
    return any(ip in ipaddress.ip_network(net) for net in (BLOCKED_V4 if ip.version == 4 else BLOCKED_V6))


def _hang_up(number: int, frame: object) -> None:
    raise KeyboardInterrupt  # so that `build` ends what it started


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, _hang_up)
    signal.signal(signal.SIGTERM, _hang_up)
    sys.exit(main(sys.argv[1:]))
