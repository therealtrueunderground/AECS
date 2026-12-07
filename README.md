# AECS

I built AECS to make my coding agent show its work before it calls a task done. I give it a plan, checks, and a budget. AECS runs the checks, keeps the results in SQLite, and stops when the budget runs out.

## Try it

The CLI runs on Python 3.9 or newer. From the repo root:

```sh
python3 -m aecs --help
```

I use AECS from Hermes. To install the plugin in the default profile:

```sh
python3 tools/install_native.py --home "$HOME/.hermes"
hermes plugins enable aecs-native --no-allow-tool-override
```

Add your project's absolute path and the commands AECS may run under `plugins.entries.aecs-native.settings.projects`. Use `gpt-6.2-sol` with `openai-codex` and no fallback. Restart the Hermes gateway to load the plugin.

Start a message with `AECS:`. Review the draft with `/aecs plan 1` and start it with `/aecs confirm <digest>`. Use `/aecs status` to check progress, and `/aecs pause` or `/aecs resume` to stop and pick up later.

The plugin runs with your user permissions. Only give it projects and commands you trust.
