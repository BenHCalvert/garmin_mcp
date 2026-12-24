# Garmin MCP add-on

Runs the Garmin MCP server beside Home Assistant so Claude can use it from your phone.

## Who can reach it

- **Claude's servers:** only the pages Claude needs, and no Garmin data without a sign-in.
- **Your Tailscale devices:** the only place the sign-in page opens.
- **Everyone else:** "Forbidden" on every page.

The add-on can't reach Home Assistant, the Pi, cameras or anything else on your home network. It blocks itself at startup and refuses to run if it can't.

## Set up

1. Install Tailscale on the phone or computer you'll connect from, and turn it on.
2. On the **Configuration** tab, fill in:
   - `garmin_email` and `garmin_password`: your Garmin Connect login
   - `mcp_password`: a new password, 12 characters or more. Don't reuse one.
   - For a second person, the four `second_...` fields. Each person needs a different `mcp_password`, because that's how the server knows whose Garmin to open.
3. Start the add-on and open the **Log** tab.
4. Open the Tailscale login link in the log and sign in.
5. If the log shows a second link to turn on Funnel, open it and approve.
6. Wait for `Ready. Add this URL to Claude: https://....ts.net/mcp`. The first start can take a few minutes.
7. In Claude, go to **Customize > Connectors**, add a custom connector, and paste that URL. If it asks how to register, pick **Register automatically**. Sign in with your own `mcp_password`, with Tailscale on.
8. In the Tailscale admin console, open the menu for the `garmin-mcp` machine and choose **Disable key expiry**. Otherwise it drops offline when its key expires.
9. On the add-on's **Info** tab, turn on **Start on boot** and **Watchdog**. Leave **Auto update** off, so new code only runs when you choose.

Tailscale only has to be on while you connect. After that, Claude works without it.

## Check it from outside

On a phone with Wi-Fi **and** Tailscale off, open the add-on's address in a browser, with and without `/login` at the end. You should see "Forbidden", or a note to turn on Tailscale. If you see a password box, stop the add-on.

## Gemini

Turn on `allow_gemini` to also let Google's servers through the same way. Add the URL at gemini.google.com under **Settings > Connected Apps > Custom apps**, on a computer with Tailscale on. This hasn't been tested against Gemini itself.

## If Garmin sign-in fails

Garmin sometimes blocks a scripted login, and an account with two-step verification can't finish one here. Reuse a login from a laptop:

1. On the laptop, run `python server.py` in a terminal once if you haven't signed in recently.
2. Copy the contents of `~/.garmin_tokens/<your email>/garmin_tokens.json`.
3. Paste it into `garmin_tokens` (or `second_garmin_tokens`) and restart the add-on.

## Good to know

- Changing someone's `mcp_password` signs out that person only.
- Five wrong passwords lock sign-in for 10 minutes. Existing connections keep working.
- Anyone who can open this add-on's settings or its backups can get the Garmin logins, so protect your Home Assistant login.
