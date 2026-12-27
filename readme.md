# Penzer CLI

Penzer CLI is a Linux-friendly terminal agent that helps you work from the shell. It can reason through tasks, use tools, remember what it learns, and keep working across sessions.

If you want an AI assistant for the terminal, this project is built for that. It works on Linux and gives you a simple `penzer` command to start it.

---

## What it does

- Runs as an interactive AI terminal assistant
- Uses local or cloud LLM settings
- Keeps memory across tasks
- Can use tools and plugins
- Prompts for credentials if nothing is configured yet
- Works well in Linux environments

---

## Install on Linux

### Install using the project setup script

Python 3.10 or later is required.

```bash
git clone https://github.com/HuzaifaAshraf13/PENZER-CLI
cd PENZER-CLI
chmod +x setup.sh
./setup.sh
```

This creates the local virtual environment, installs the project dependencies,
and adds the `penzer` launcher to your user bin directory. The setup script
does not install a model provider or external browser/sandbox binaries.

Then run:

```bash
penzer
```

### If `penzer` is not found

```bash
source ~/.bashrc
penzer
```

If the command still does not appear, run:

```bash
export PATH="$HOME/.local/bin:$PATH"
penzer
```

---

## First run

When you start Penzer for the first time, it checks whether you already configured a model.

If not, it asks you to choose one of these:

1. Local server URL
2. API key + API URL
3. Exit

Example:

```text
LLM configuration required.
Choose how you want to configure Penzer:
  1 Use a local server URL
  2 Enter API key and API URL
  3 Exit
```

This is much easier for new users than failing with a crash.

---

## Configure with a cloud API

For live model usage through OpenRouter, create an OpenRouter API key and
create a `.env` file in the project root:

```bash
touch .env
```

Add these settings:

```env
LLM_API_KEY="your-openrouter-api-key"
LLM_API_URL="https://openrouter.ai/api/v1"
LLM_MODEL="openai/gpt-4o-mini"
```

Choose a model available to your OpenRouter account. OpenRouter credentials
are required when using OpenRouter; keep the `.env` file private and never
commit the key. Penzer can also use other supported OpenAI-compatible/cloud
endpoints or a local server.

Optional — tiered model routing. Mechanical helper calls (history
compaction today; see `agent/penzermodule/context.py`) can use a cheaper
model id on the same provider/endpoint instead of always paying for
`LLM_MODEL`. Leave unset and nothing changes:

```env
LLM_MODEL_MID="gpt-4o-mini"
LLM_MODEL_LOW="gpt-4o-nano"
```

Optional — provider fallback profiles:

```env
PENZER_FALLBACK_MODELS="openai/gpt-4o-mini,anthropic/claude-3.5-sonnet"
```

`PENZER_FALLBACK_MODELS` tries alternate model IDs at the configured provider.
`PENZER_MODEL_PROFILES` can define named model profiles; profile credentials
must be kept out of source control.

---

## Configure with a local model

If you have a local OpenAI-compatible server running, add:

```env
LOCAL_SERVER_URL="http://localhost:8000"
```

Common examples:

- llama.cpp / vLLM: `http://localhost:8000`
- Ollama: `http://localhost:11434`
- LM Studio: `http://localhost:1234`

---

## In-app credential commands

Inside Penzer, you can also configure credentials with:

```text
apikey show
apikey set <LLM_API_KEY> <LLM_API_URL>
apikey local <LOCAL_SERVER_URL>
```

Example:

```bash
apikey set my-key https://api.openai.com/v1
apikey local http://localhost:8000
```

---

## Browser automation

Browser automation requires Google Chrome or Chromium installed on the host.
The Python `cdpify` client is installed from `requirements.txt`; the browser
binary is an external system requirement. For Debian/Ubuntu, install a
Chromium package available for your release, or install Google Chrome using
Google's official instructions. Confirm the binary is discoverable on `PATH`.

**Features:**
- Chrome DevTools Protocol via cdpify
- Headless or optional visible Chrome control (search, open, navigate)
- Element snapshots with refs (@e1, @e2, etc.)
- CDP mouse clicks, text input, key presses, screenshots, and content extraction
- Page evaluation (JavaScript)
- Persistent per-session Chrome profiles for cookies and sign-ins
- Automatic element detection (buttons, links, inputs, clickable)

Profiles are stored under `data/browser_profiles/<session_id>` by default. Set
`PENZER_BROWSER_PROFILE_ROOT` to change the profile root. Chrome runs headless
by default; set `PENZER_BROWSER_HEADLESS=0` in a graphical session to show the
browser and handle user-assisted login or site challenges. Profiles contain
cookies and other site data, so keep them private. These options do not bypass
site access controls.

## Sandboxed plugin execution

Plugin tools execute in a Bubblewrap (`bwrap`) sandbox. Install Bubblewrap
using your distribution's package manager (for example, `sudo apt install
bubblewrap` on Debian/Ubuntu). Penzer fails closed when Bubblewrap is
unavailable; plugin code is not run unsandboxed.

## Release-candidate environment limitations

- Cloud model requests require valid provider credentials and network access.
- OpenRouter and alternate-provider behavior may vary by account, model
  availability, rate limits, and provider API compatibility.
- Browser automation requires a usable Chrome/Chromium installation; it may
  also depend on network access and the target site's behavior.
- Plugin execution requires Bubblewrap support from the host kernel and
  installation. It is disabled rather than run without that sandbox.
- Local-model use is supported when a compatible local server is configured;
  it does not require OpenRouter credentials.

---

## Main commands

```text
help          Show available commands
clear         Clear the terminal screen
plugins       List available plugin tools
doctor        Show startup health diagnostics
state         Show current execution state
memory        Show saved facts and memory state
checkpoints   Show saved checkpoints
resume        Resume the last interrupted task
tasks         Show durable task records
pause         Pause the active task
cancel        Cancel the active task
queue         Show or queue an instruction
workflow      List workflows or run: workflow run <id> <goal>
export        Export a session to JSON or Markdown
attach        Attach a local file
logs          Browse durable execution events
plugin        Scaffold a plugin
capabilities  Start or stop optional capabilities
knowledge     Show knowledge provenance and retrieval audits
update        Check for updates
exit          Exit Penzer
```

---

## Project structure

```text
PENZER-CLI/
├── cli.py                  # Main CLI entry point
├── config.py               # Settings and validation
├── version.py              # Version info and update helpers
├── setup.py                # Setup metadata
├── requirements.txt        # Python dependencies
├── .env                    # Local runtime config
├── agent/                  # Agent logic and LLM flow
├── session/                # Memory and state history
├── tools/                  # Tools and plugins
├── logs/                   # Log files
├── evals/                  # Unit and replay evaluation suites
└── env/                    # Local virtual environment
```

---

## Troubleshooting

If `penzer` is not found:

```bash
export PATH="$HOME/.local/bin:$PATH"
penzer
```

If you are working from the repo itself:

```bash
source env/bin/activate
penzer
```

If you want to check startup health inside the app:

```bash
penzer
# then type: doctor
```

---

## Notes

- The project is built for Linux use.
- It supports both local and API-based model configuration.
- It now asks the user for credentials instead of crashing when no config exists.
- The supported Linux install method is the project `setup.sh` script.

---

## Author

Huzaifa Ashraf

