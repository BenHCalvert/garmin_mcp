"""Home Assistant add-on entry point: Tailscale Funnel in front of the Garmin MCP server."""

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

DATA = Path(os.getenv("ADDON_DATA", "/data"))
APP = Path(__file__).resolve().parent
SOCKET = os.getenv("TAILSCALE_SOCKET", "/tmp/tailscaled.sock")
PORT = os.getenv("MCP_PORT", "8000")
HOSTNAME = "garmin-mcp"


def log(message: str) -> None:
    print(f"[garmin] {message}", flush=True)


def tailscale(*args: str) -> list[str]:
    return ["tailscale", f"--socket={SOCKET}", *args]


def save_pasted_tokens(options: dict, token_store: Path) -> None:
    """Write pasted Garmin tokens once, so a restart never overwrites refreshed ones."""
    pasted = (options.get("garmin_tokens") or "").strip()
    if not pasted:
        return
    marker = DATA / "pasted_tokens.sha256"
    digest = hashlib.sha256(pasted.encode()).hexdigest()
    if marker.exists() and marker.read_text() == digest:
        return
    try:
        json.loads(pasted)
    except ValueError:
        log("garmin_tokens isn't valid JSON, so I ignored it. Paste the whole garmin_tokens.json file.")
        return
    folder = token_store / options["garmin_email"]
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "garmin_tokens.json"
    target.write_text(pasted)
    target.chmod(0o600)
    marker.write_text(digest)
    log("Saved the pasted Garmin tokens.")


def wait_for_socket(daemon: subprocess.Popen) -> None:
    for _ in range(60):
        if Path(SOCKET).exists():
            return
        if daemon.poll() is not None:
            break
        time.sleep(0.5)
    sys.exit("[garmin] Tailscale didn't start.")


def main() -> None:
    options = json.loads((DATA / "options.json").read_text())
    for key in ("garmin_email", "mcp_password"):
        if not options.get(key):
            sys.exit(f"[garmin] Fill in {key} on the Configuration tab, then start again.")
    if len(options["mcp_password"]) < 12:
        sys.exit("[garmin] mcp_password must be at least 12 characters.")

    token_store = DATA / "garmin_tokens"
    save_pasted_tokens(options, token_store)
    env = {
        **os.environ,
        "GARMIN_EMAIL": options["garmin_email"],
        "GARMIN_PASSWORD": options.get("garmin_password") or "",
        "GARMIN_TOKEN_STORE": str(token_store),
        "PYTHONPATH": str(APP),
    }

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    children: list[subprocess.Popen] = []
    try:
        state_dir = DATA / "tailscale"
        state_dir.mkdir(parents=True, exist_ok=True)
        Path(SOCKET).unlink(missing_ok=True)
        daemon = subprocess.Popen(
            ["tailscaled", "--tun=userspace-networking", f"--statedir={state_dir}", f"--socket={SOCKET}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        children.append(daemon)
        wait_for_socket(daemon)

        log("Connecting to Tailscale. On first start, open the login link that appears below.")
        subprocess.run(tailscale("up", "--reset", f"--hostname={HOSTNAME}"), check=True)
        status = json.loads(subprocess.run(tailscale("status", "--json"), check=True, capture_output=True).stdout)
        public_url = "https://" + status["Self"]["DNSName"].rstrip(".")

        log("Signing in to Garmin...")
        check = [sys.executable, "-c", "import server; server._get_client(); print('[garmin] Garmin sign-in worked.')"]
        try:
            result = subprocess.run(check, env=env, cwd=APP, timeout=120, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            output = result.stdout.strip().splitlines()
            log("Garmin sign-in worked." if result.returncode == 0 else
                f"Garmin sign-in failed: {output[-1] if output else 'no details'}. See 'If Garmin sign-in fails' in the docs.")
        except subprocess.TimeoutExpired:
            log("Garmin sign-in timed out. See 'If Garmin sign-in fails' in the docs.")

        server = subprocess.Popen(
            [sys.executable, str(APP / "server.py")],
            env={
                **env,
                "MCP_TRANSPORT": "streamable-http",
                "MCP_HOST": "127.0.0.1",
                "MCP_PORT": PORT,
                "MCP_PUBLIC_URL": public_url,
                "MCP_PASSWORD": options["mcp_password"],
                "MCP_AUTH_STATE": str(DATA / "auth.json"),
            },
            cwd=APP,
        )
        children.append(server)

        log("Opening the public address. If Tailscale asks you to turn on Funnel, open its link below.")
        subprocess.run(tailscale("funnel", "--bg", "--yes", f"http://127.0.0.1:{PORT}"), check=True)
        log(f"Ready. Add this URL to Claude: {public_url}/mcp")

        while all(child.poll() is None for child in children):
            time.sleep(2)
        sys.exit("[garmin] A process stopped, so the add-on is stopping too.")
    except subprocess.CalledProcessError as e:
        sys.exit(f"[garmin] Tailscale command failed: {' '.join(map(str, e.cmd[2:]))}")
    finally:
        for child in reversed(children):
            child.terminate()


if __name__ == "__main__":
    main()
