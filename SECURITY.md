# Security

Please report problems privately through this repository's **Security** tab, using
**Report a vulnerability**. Do not open a public issue for them.

## What to know before you use it

- A task config is a command line that will be run as you, repeatedly and unattended.
  Register only configs you wrote or have read. Anyone who can write to the registry
  directory can run commands as the task owner.
- `--dangerously-skip-permissions` in a registered command lets the resumed Claude
  Code session act without asking. It is off unless you put it there.
- Worker output is saved under the registry's `runs/` directory and may contain
  private data. Do not put tokens or passwords in a command line or a config.
- `install --system` runs as root and works inside a directory the task owner can
  write to. Use it only when you trust that account and what runs under it.
