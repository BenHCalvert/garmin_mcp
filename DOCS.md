# Garmin MCP add-on

Runs the Garmin MCP server beside Home Assistant and gives it a public HTTPS address through Tailscale Funnel. Only this server is exposed. Home Assistant isn't.

## Set up

1. On the **Configuration** tab, fill in:
   - `garmin_email` and `garmin_password`: your Garmin Connect login
   - `mcp_password`: a new password, 12 characters or more, that you'll type when connecting Claude. Don't reuse one.
2. Start the add-on and open the **Log** tab.
3. Open the Tailscale login link in the log and sign in. A free account works.
4. If the log shows a second link to turn on Funnel, open it and approve.
5. Wait for `Ready. Add this URL to Claude: https://....ts.net/mcp`. The first start can take a few minutes while Tailscale issues the certificate.
6. In Claude, go to **Customize > Connectors**, add a custom connector, and paste that URL. If it asks how to register, pick **Register automatically**. Sign in with your `mcp_password`.
7. In the Tailscale admin console, open the menu for the `garmin-mcp` machine and choose **Disable key expiry**. Otherwise it drops offline when its key expires.
8. On the add-on's **Info** tab, turn on **Start on boot** and **Watchdog**.

## If Garmin sign-in fails

Garmin sometimes blocks a scripted login, and an account with two-step verification can't finish one here. Reuse a login from your laptop:

1. On the laptop, run `python server.py` in a terminal once if you haven't signed in recently.
2. Copy the contents of `~/.garmin_tokens/<your email>/garmin_tokens.json`.
3. Paste it into `garmin_tokens` on the Configuration tab (under optional settings) and restart the add-on.

## Good to know

- Changing `mcp_password` signs Claude out. Connect again with the new one.
- Five wrong passwords lock sign-in for 10 minutes. Existing connections keep working.
- Home Assistant backups of this add-on include your Garmin login, so keep them private.
