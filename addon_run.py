"""Home Assistant add-on entry point: Tailscale Funnel in front of the Garmin MCP server.

This script is the only thing that runs as root, and nothing on the network talks to
it. It fences the container off from the home network, then starts the two
network-facing processes as separate users with no privileges:
  tail - Tailscale
  web  - the Garmin MCP server
"""

import hashlib
import ipaddress
import json
import os
import pwd
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

from remote_auth import MIN_PASSWORD_LENGTH, hash_password

DATA = Path(os.getenv("ADDON_DATA", "/data"))
RUN = Path(os.getenv("ADDON_RUN", "/run/garmin"))
APP = Path(__file__).resolve().parent
SOCKET = RUN / "tailscaled.sock"
PORT = os.getenv("MCP_PORT", "8000")
HOSTNAME = "garmin-mcp"
CERT_TRIES, CERT_TIMEOUT, CERT_PAUSE = 3, 300, 60
HOME_ASSISTANT_DNS = "172.30.32.3"
PRIVATE_NETWORKS = {
    "-4": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10", "224.0.0.0/4"],
    "-6": ["::/0"],
}
# Everything the gateway is blocked for: TCP, UDP and ping for everyone, and any protocol for non-root users.
GATEWAY_BLOCKS = [["ipproto", "tcp"], ["ipproto", "udp"], ["ipproto", "icmp"], ["uidrange", "1-4294967294"]]


def log(message: str) -> None:
    print(f"[garmin] {message}", flush=True)


def stop(message: str) -> None:
    sys.exit(f"[garmin] {message}")


def as_user(user: str) -> list[str]:
    """Command prefix that drops root, every capability, and any way to get them back."""
    return ["setpriv", f"--reuid={user}", f"--regid={user}", "--clear-groups", "--no-new-privs",
            "--inh-caps=-all", "--bounding-set=-all", "--"]


def base_env() -> dict[str, str]:
    """A clean environment. The add-on's own Home Assistant token must not be passed on."""
    return {k: v for k, v in os.environ.items() if k in ("PATH", "TZ", "LANG", "SSL_CERT_FILE")}


def owned_dir(path: Path, user: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    account = pwd.getpwnam(user)
    for item in (path, *path.rglob("*")):
        os.chown(item, account.pw_uid, account.pw_gid, follow_symlinks=False)
    path.chmod(0o700)
    return path


# ── Network fence ─────────────────────────────────────────────────────────────

def ip(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["ip", *args], check=check, capture_output=True, text=True)


def fence_network() -> None:
    """Block this container from reaching anything private: the Pi, Home Assistant, cameras, the router.

    Only the internet and Home Assistant's DNS server stay reachable.

    The gateway (the Pi) is blocked by rules instead of an unreachable route. With a route,
    Linux also ignores the Pi's ARP requests ("who has this address?") when rp_filter is on,
    as it is on Home Assistant OS, and the add-on drops offline whenever the Pi asks.
    """
    gateway = next((r["gateway"] for r in json.loads(ip("-4", "-j", "route", "show", "default").stdout)), None)
    if gateway:
        # Rules first, so there's no moment when the gateway is reachable. ARP matches neither kind.
        for match in GATEWAY_BLOCKS:
            ip("-4", "rule", "add", "pref", "10", "to", f"{gateway}/32", *match, "unreachable")
    for family, private in PRIVATE_NETWORKS.items():
        routes = json.loads(ip(family, "-j", "route", "show").stdout or "[]")
        if family == "-6" and not routes:
            continue
        dns = ipaddress.ip_address(HOME_ASSISTANT_DNS)
        connected = [ipaddress.ip_network(r["dst"]) for r in routes
                     if r["dst"] != "default" and r.get("type", "unicast") == "unicast"]
        for network in connected:
            if family == "-4" and dns in network:
                device = next(r["dev"] for r in routes if r["dst"] == str(network))
                ip("-4", "route", "replace", f"{dns}/32", "dev", device)
            if family == "-4" and gateway and ipaddress.ip_address(gateway) in network:
                device = next(r["dev"] for r in routes if r["dst"] == str(network))
                ip("-4", "route", "replace", f"{gateway}/32", "dev", device)
            # Two halves are more specific than the connected route, so they win.
            if network.num_addresses > 1:
                private = private + [str(half) for half in network.subnets()]
            elif network.network_address != dns:
                ip(family, "route", "del", str(network))
        for network in private:
            ip(family, "route", "replace", "unreachable", network, "metric", "1")

    for target in filter(None, (gateway, "192.168.0.1", "192.168.1.1", "10.0.0.1", "172.30.32.1", "172.30.32.2")):
        for match in GATEWAY_BLOCKS:
            # `ip route get` takes one user, not a range.
            flow = ["uid", match[1].split("-")[0]] if match[0] == "uidrange" else match
            if ip("route", "get", target, *flow, check=False).returncode == 0:
                stop(f"Couldn't block access to {target}, so I'm not starting.")
    for target in ("2606:4700:4700::1111", "fd0c:ac1e:2100::1", "fe80::1"):
        if ip("-6", "route", "get", target, check=False).returncode == 0:
            stop("Couldn't block IPv6, so I'm not starting.")
    if ip("route", "get", "1.1.1.1", check=False).returncode != 0:
        stop("No route to the internet.")


# ── People ────────────────────────────────────────────────────────────────────

def read_people(options: dict) -> list[dict]:
    people = []
    for prefix in ("", "second_"):
        person = {key: (options.get(prefix + key) or "").strip()
                  for key in ("garmin_email", "garmin_password", "mcp_password", "garmin_tokens")}
        if prefix and not any(person.values()):
            continue
        for key in ("garmin_email", "mcp_password"):
            if not person[key]:
                stop(f"Fill in {prefix}{key} on the Configuration tab, then start again.")
        if len(person["mcp_password"]) < MIN_PASSWORD_LENGTH:
            stop(f"{prefix}mcp_password must be at least {MIN_PASSWORD_LENGTH} characters.")
        if person["mcp_password"] == person["garmin_password"]:
            stop(f"{prefix}mcp_password must be different from the Garmin password.")
        person["garmin_email"] = person["garmin_email"].lower()
        if "/" in person["garmin_email"] or person["garmin_email"].startswith("."):
            stop(f"{prefix}garmin_email isn't an email address.")
        people.append(person)
    if len({p["garmin_email"] for p in people}) < len(people):
        stop("Both people have the same Garmin email.")
    if len({p["mcp_password"] for p in people}) < len(people):
        stop("Each person needs a different mcp_password. It's how the server tells you apart.")
    return people


def hashed_users(people: list[dict]) -> dict[str, dict[str, str]]:
    """The web process only ever sees password hashes."""
    salt_file = DATA / "password_salt"
    if not salt_file.exists():
        salt_file.touch(0o600)
        salt_file.write_text(secrets.token_hex(16))
    salt = salt_file.read_text()
    return {p["garmin_email"]: {"salt": salt, "hash": hash_password(p["mcp_password"], salt)} for p in people}


def save_pasted_tokens(person: dict, web_dir: Path) -> None:
    """Write pasted Garmin tokens once, so a restart never overwrites refreshed ones."""
    pasted = person["garmin_tokens"]
    if not pasted:
        return
    digest = hashlib.sha256(pasted.encode()).hexdigest()
    marker = DATA / f"pasted_{hashlib.sha256(person['garmin_email'].encode()).hexdigest()[:16]}"
    if marker.exists() and marker.read_text() == digest:
        return
    try:
        json.loads(pasted)
    except ValueError:
        log(f"The Garmin tokens for {person['garmin_email']} aren't valid JSON. Paste the whole garmin_tokens.json file.")
        return
    folder = web_dir / "garmin_tokens" / person["garmin_email"]
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "garmin_tokens.json"
    target.unlink(missing_ok=True)
    target.touch(0o600)
    target.write_text(pasted)
    marker.write_text(digest)
    log(f"Saved the pasted Garmin tokens for {person['garmin_email']}.")


def garmin_sign_in(person: dict, env: dict[str, str]) -> None:
    """Sign in once, in a short-lived process. The long-running server gets tokens, never the password."""
    script = "import os, server; server._login(os.environ['GARMIN_EMAIL'], os.environ.get('GARMIN_PASSWORD') or None)"
    email = person["garmin_email"]
    try:
        result = subprocess.run(
            [*as_user("web"), sys.executable, "-c", script],
            env={**env, "GARMIN_EMAIL": email, "GARMIN_PASSWORD": person["garmin_password"]},
            cwd=APP, timeout=120, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        lines = result.stdout.strip().splitlines()
        if result.returncode == 0:
            log(f"Garmin sign-in worked for {email}.")
        else:
            log(f"Garmin sign-in failed for {email}: {lines[-1] if lines else 'no details'}. "
                "See 'If Garmin sign-in fails' in the docs.")
    except subprocess.TimeoutExpired:
        log(f"Garmin sign-in timed out for {email}. See 'If Garmin sign-in fails' in the docs.")


# ── Tailscale ─────────────────────────────────────────────────────────────────

def tailscale(*args: str) -> list[str]:
    return [*as_user("tail"), "tailscale", f"--socket={SOCKET}", *args]


def wait_for_socket(daemon: subprocess.Popen) -> None:
    for _ in range(60):
        if SOCKET.exists():
            return
        if daemon.poll() is not None:
            break
        time.sleep(0.5)
    stop("Tailscale didn't start.")


def get_certificate(host: str, env: dict[str, str]) -> bool:
    """Get the HTTPS certificate before anyone connects.

    A visitor's connection only waits a minute, and Tailscale before 1.108 drops a
    half-finished request when that visitor gives up, so a slow first one never finishes.
    This request has longer. Tailscale keeps the private key; only the public part is printed.
    """
    log("Getting the HTTPS certificate. The first one can take a few minutes.")
    # Few tries, spaced out: Let's Encrypt locks a name out after 5 failures in an hour.
    for attempt in range(1, CERT_TRIES + 1):
        try:
            result = subprocess.run(tailscale("cert", "--cert-file=-", host), env=env, timeout=CERT_TIMEOUT,
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True)
            if result.returncode == 0:
                return True
            lines = result.stderr.strip().splitlines()
            reason = lines[-1] if lines else "no details"
        except subprocess.TimeoutExpired:
            reason = "timed out"
        log(f"Certificate try {attempt} of {CERT_TRIES} failed: {reason}")
        if attempt < CERT_TRIES:
            time.sleep(CERT_PAUSE)
    return False


def main() -> None:
    os.umask(0o077)
    options_file = DATA / "options.json"
    options = json.loads(options_file.read_text())
    people = read_people(options)
    options_file.chmod(0o600)
    DATA.chmod(0o711)  # the two users can pass through to their own folder, not list or read the rest
    try:
        fence_network()
    except subprocess.CalledProcessError as e:
        stop(f"Couldn't block this add-on from your home network, so I'm not starting: {e.stderr.strip()}")
    log("Blocked this add-on from reaching your home network.")

    tail_dir, web_dir = owned_dir(DATA / "tailscale", "tail"), DATA / "web"
    owned_dir(RUN, "tail")
    for person in people:
        save_pasted_tokens(person, web_dir)
    owned_dir(web_dir, "web")
    env = {**base_env(), "HOME": str(web_dir), "GARMIN_TOKEN_STORE": str(web_dir / "garmin_tokens")}
    tail_env = {**base_env(), "HOME": str(tail_dir)}

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    children: list[subprocess.Popen] = []
    try:
        SOCKET.unlink(missing_ok=True)
        daemon = subprocess.Popen(
            [*as_user("tail"), "tailscaled", "--tun=userspace-networking", f"--statedir={tail_dir}",
             f"--socket={SOCKET}", "--no-logs-no-support"],
            env=tail_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        children.append(daemon)
        wait_for_socket(daemon)

        log("Connecting to Tailscale. On first start, open the login link that appears below.")
        subprocess.run(tailscale("up", "--reset", f"--hostname={HOSTNAME}"), env=tail_env, check=True)
        status = subprocess.run(tailscale("status", "--json"), env=tail_env, check=True, capture_output=True)
        public_url = "https://" + json.loads(status.stdout)["Self"]["DNSName"].rstrip(".")

        log("Signing in to Garmin...")
        for person in people:
            garmin_sign_in(person, env)

        server = subprocess.Popen(
            [*as_user("web"), sys.executable, str(APP / "server.py")],
            env={
                **env,
                "MCP_TRANSPORT": "streamable-http",
                "MCP_HOST": "127.0.0.1",
                "MCP_PORT": PORT,
                "MCP_PUBLIC_URL": public_url,
                "MCP_USERS": json.dumps(hashed_users(people)),
                "MCP_AUTH_STATE": str(web_dir / "auth.json"),
                "MCP_ALLOW_GEMINI": "1" if options.get("allow_gemini") else "0",
            },
            cwd=APP,
        )
        children.append(server)

        log("Opening the address for Claude. If Tailscale asks you to turn on Funnel, open its link below.")
        subprocess.run(tailscale("funnel", "--bg", "--yes", f"http://127.0.0.1:{PORT}"), env=tail_env, check=True)
        if get_certificate(public_url.removeprefix("https://"), tail_env):
            log(f"Ready. Add this URL to Claude: {public_url}/mcp")
        else:
            # Keep running: stopping would make Watchdog restart it and use up more tries.
            log("Not ready: no HTTPS certificate, so Claude can't connect. Wait an hour, then restart the add-on.")

        while all(child.poll() is None for child in children):
            time.sleep(2)
        stop("A process stopped, so the add-on is stopping too.")
    except subprocess.CalledProcessError as e:
        stop(f"Command failed: {' '.join(map(str, e.cmd))}")
    finally:
        for child in reversed(children):
            child.terminate()


if __name__ == "__main__":
    main()
