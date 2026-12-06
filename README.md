# HomeAI

A private AI assistant that runs on a computer in your own home. Your e-mail, bank and card transactions and messages stay on your machine; the assistant sorts them, reminds you of things, writes a morning brief and pushes it to your phone.

- **Assistant**: built on [OpenClaw](https://github.com/openclaw/openclaw). Use a free model on your own graphics card, or a cloud model (OpenRouter, OpenAI, Anthropic, DeepSeek …).
- **Settings site**: connect mailboxes, bank sync (SimpleFIN) or downloaded statements (OFX/QFX/CSV), and phone pushes; name your assistant, set its manner and rules; see tasks, records and money. No config files to edit.
- **Chat**: talk to the assistant from any browser, or from Telegram, WhatsApp or iMessage (only your own account can reach it).
- **Secure by default**: one HTTPS entry point, a one-time setup code, encrypted secrets, encrypted daily backups. See [SECURITY.md](SECURITY.md).
- **Languages**: English and 中文 (switch at the bottom of the menu).

## What you need
- An always-on computer with Ubuntu 22.04+ or Debian 12+, 8 GB+ RAM, 40 GB free disk.
- Optional: an NVIDIA card with 8 GB+ VRAM for local models. Without one, use a cloud model.

## Install
```bash
curl -fsSL https://raw.githubusercontent.com/antking678/homeai/main/install.sh | bash
```
At the end it shows the site address and a **setup code**. Open the address on a phone or computer on the same network, enter the code, choose your admin password, then follow the Help pages to connect your data.

Options: `--with-tailscale` (access away from home), `--with-netsetup` (a machine that moves between networks), `--with-ipad` (read WeChat history from your own iPad backup), `--lang zh` (Chinese installer, site and assistant; automatic on a Chinese system).

## Day to day
```
homeai status          # services, addresses, last backup
homeai update          # update (backs up first)
homeai backup          # back up now
homeai restore <file>  # restore from a backup
homeai reset-password  # forgot the password
homeai help
```

## Principles
- **Personal accounts only.** Don't connect work mailboxes or work chat.
- Every data source is read-only; the assistant cannot message other people or move money.
- Optional features that read message history are off by default and meant only for your own devices.

## License
MIT
