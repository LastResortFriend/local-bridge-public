# Local Bridge

Local Bridge connects a private GitHub repository to a Linux checkout. You submit a JSON command in a GitHub Issue. A worker on your computer checks the request, performs the operation, and posts the result on the same issue. The loopback dashboard shows workspaces, recent commands, verification output, and recovery state.

## Try it locally

You need Linux, Python 3.12 or newer with venv support, Git, and the GitHub CLI (`gh`). Node.js runs the optional browser-interface tests. The bridge itself uses the Python standard library. You can run the tests without signing in to GitHub or starting a worker.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install pytest ruff
.venv/bin/python -m pytest
```

## Connect your own private mailbox

Use a dedicated working copy. The worker can edit and push code and run the checkout's tests with your Linux account's permissions. Give write access to your mailbox only to people you trust with the code that runs on that machine. Each friend should use their own private repository and worker.

1. Get the starter into a fresh directory. If you received a Git bundle, run `git clone /path/to/local-bridge-starter.bundle local-bridge`. If you have access to the starter on GitHub, clone it into a directory named `local-bridge`. Enter that directory.
2. Sign in to your own GitHub account with `gh auth login`. For HTTPS Git authentication run `gh auth setup-git`. Rename the starter remote and create your own private repository. Choose an unused name in your account.

   ```bash
   git remote rename origin starter
   gh repo create my-local-bridge --private --source=. --remote=origin --push
   ```

3. Generate the registry from your new origin and current branch. This command creates one file and refuses to overwrite an existing registry. Review it and commit it to your personal mailbox.

   ```bash
   python3 -m scripts.configure_bridge
   git add config/workspaces.json
   git commit -m "Register my bridge checkout"
   git push -u origin HEAD
   ```

4. In the same checkout, create the virtual environment from **Try it locally** if needed. Start the worker in the foreground.

   ```bash
   .venv/bin/python scripts/local_bridge_fast_agent.py --repo .
   ```

   An owner-operated private repository with Issues enabled is required. The worker checks mailbox ownership and privacy, then accepts original, unedited issues authored by the authenticated owner. Use a new issue to correct a command. Git authentication uses the normal credential-free HTTPS or SSH origin. The worker requires a clean checkout and a matching branch.

5. In another terminal, enter the same checkout and submit a status request. Substitute your account and repository for `YOUR-LOGIN/my-local-bridge`.

   ```bash
   gh issue create --repo YOUR-LOGIN/my-local-bridge --title 'LBFAST status' --body '{"version":3,"op":"status"}'
   ```

   Open the issue URL. A successful worker response begins with **LBFAST RESULT** and includes the checkout branch and commit. The worker closes the issue when it finishes. Stop the foreground worker with Ctrl+C.

## Dashboard and commands

From the checkout, open a second terminal and start the dashboard.

```bash
.venv/bin/python -m scripts.lbfast_dashboard --repo .
```

Visit `http://127.0.0.1:8765`. Manual foreground runs can be healthy while the optional systemd service appears inactive. Add `--enable-console` to start the dashboard's prompt outbox if you have configured a provider.

| Issue operation | What you get |
| --- | --- |
| `status` | Current branch and commit for the selected workspace |
| `test` | Test results and the checkout state after verification. Use `"verify":"full"` for Ruff formatting, lint, and pytest. |
| `coordination` | Current claims and proposals |
| `claim`, `write`, `release` | A bounded write against the current commit, with a lease and a result receipt |
| `recipe` | A registered operation by name. Initial setup enables `inspect-status` and `full-verify`. |
| `advisor-status`, `ollama-status` | Provider configuration and availability |

Every issue title must begin with `LBFAST ` and every command needs `"version":3`. Use `tests/test_fast_workspaces.py` and `tests/test_fast_coordination.py` for worked examples of edits, claims, and recovery. To register another checkout, add its repository, branch, and path to `config/workspaces.json` in your personal repository. Registered paths must be separate checkouts below the control checkout's parent directory.

## Optional integrations

- **Ollama** uses a loopback service. The supplied config is disabled and has no selected model. Use `python3 -m scripts.bootstrap_ollama --help` to inspect setup options. Select your own installed model and digest before enabling local jobs.
- **DeepSeek** is disabled by default. To enable it, review the model and pricing assumptions and spending limits in `config/advisors.json`, provide your own credential through `DEEPSEEK_API_KEY` in the worker environment, then enable the configuration in your private mailbox. A consultation sends the prompt and selected tracked excerpts to the provider. Never commit a credential.
- **OpenCode** includes a Docker-based disposable workspace and an example job. A Linux Docker Engine with Compose, the pinned image's supported architecture (amd64), and a non-root host user are required for the container workflow. OpenCode recipes require explicit registration. Its provider configuration is separate from the bridge advisor.
- **systemd** user units are in `packaging/fast/`. They assume the checkout is at `~/Projects/local-bridge` and use its workspace registry. To run at login, copy the desired units to `~/.config/systemd/user/`, run `systemctl --user daemon-reload`, then enable the desired unit with `systemctl --user enable --now UNIT`.
