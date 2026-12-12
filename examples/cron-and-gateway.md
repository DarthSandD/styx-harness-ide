# Cron and gateway examples

Cron jobs are data in the profile cron directory. Add one from
the CLI; the schedule is a five-field cron expression in local
time.

    styx profile create ops
    styx --profile ops cron add morning-check \
      --schedule "0 9 * * 1-5" \
      --prompt "Check the workspace status and summarize risks" \
      --workspace /path/to/workspace \
      --delivery file

Unattended policy: exact approvals deny and are recorded in the
run history and the delivery file. Pre-authorize only narrow
actions, for example one report file:

    styx --profile ops cron add nightly-report \
      --schedule "30 23 * * *" \
      --prompt "Write the nightly report to report.md" \
      --allow-rule "Write(report.md)" \
      --delivery gateway \
      --delivery-target "telegram:123456789"

Supervision, pick one:

    styx --profile ops cron daemon
    # or, from system cron or a systemd timer:
    styx --profile ops cron tick

Gateway delivery needs the bot token in the environment. It is
never read from a config file:

    STYX_TELEGRAM_TOKEN=... styx --profile ops gateway telegram pair
    STYX_TELEGRAM_TOKEN=... styx --profile ops gateway telegram run

Send the pairing code to the bot as `pair <code>`. After that,
tasks run under the paired profile, and exact approvals arrive
in chat with a hash: reply `approve <hash>` or `deny <hash>`.

WhatsApp is not implemented. It needs Meta business platform
credentials and a public webhook endpoint, or a linked-device
protocol stack; neither is a standard-library path. The adapter
seam and webhook payload validation exist, and
`styx gateway whatsapp status` says so plainly.
