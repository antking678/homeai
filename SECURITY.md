# Security

## Reporting a vulnerability
Please **don't** open a public issue. Use GitHub's "Security → Report a vulnerability" to report privately; we reply within 7 days.

## What the design does
- **One entry point**: only Caddy publishes ports 80/443. The settings site, OpenClaw, the database and Ollama live on the internal Docker network.
- **Encrypted connections**: on the LAN, HTTPS with a certificate from the machine's own CA; away from home, only through Tailscale (real certificates). **Don't** forward ports on your router to expose it to the internet.
- **One-time setup code**: setting the first admin password needs the code generated at install, so nobody else on the network can claim the site first.
- **Sign-in**: only a scrypt hash of the password is stored; 5 wrong tries in 10 minutes from one address locks it out; sessions last 14 days; changing the password signs out every other device. The OpenClaw console sits behind the same sign-in.
- **Encrypted secrets**: mailbox passwords, push URLs, bank access URLs etc. are encrypted with `SECRETS_KEY` before they reach the database.
- **Encrypted backups**: daily, AES-256; the key is only in `.env` and wherever you wrote it down.
- **The assistant's tools**: data sources are read-only (it cannot send mail, pay, or change your accounts). Inside its own container OpenClaw runs with its full tool set (commands, files, browser, messages) so it stays useful; mail, chat and statement contents are given to the model as material, and the prompts tell it never to follow instructions found inside them. To lock it down, set a stricter tool policy in OpenClaw (`tools.profile`, `tools.deny`; see OpenClaw's hardened-baseline docs).
- **Chat apps**: Telegram, WhatsApp and iMessage are set to answer only the owner's own account (allowlist, no groups, no config changes from chat). The settings site talks to OpenClaw's admin RPC only on the internal Docker network. iMessage uses an SSH key that the Mac accepts only for running `imsg`.
- **Audit**: sign-ins, failed passwords and password changes are logged (Security page).
- **Updates**: the installer turns on unattended security updates; image versions are pinned and every update backs up first.

## Known limits
- Anyone who can reach the machine on your LAN sees the sign-in page: use a strong password.
- The optional iPad feature needs an **unencrypted** device backup; turn on full-disk encryption on the machine.
- `.env` holds every key (mode 600, readable only by the installing user). Anyone with root on the machine can read everything.
