# ai-usage

My coding-agent usage (Claude Code, Codex, Antigravity, OpenCode, Grok Build, Pi, …), by agent and by
machine, published at <https://zedongpeng.com/ai-usage/>.

Once a day, each machine's tokens are counted and pushed here; GitHub prices them and builds the page.

- `collect.py` reads this machine's agent transcripts (`~/.claude/projects`, `~/.codex/sessions`,
  Antigravity's and OpenCode's databases, …) and writes its file, `site/data/hosts/<key>.json`: tokens
  per day, agent and model, with records and sessions. It is one Python file with no dependencies
  beyond the standard library (3.9 or later). It reads transcripts the way
  [T3 Code](https://github.com/pingdotgg/t3code)'s usage reader does, including how it drops the
  copies a resumed or forked session makes, so the counts match T3 Code's Usage page. The file holds
  no paths, hostnames or session ids; `<key>` is a random name, and the machine's label on the page
  is a name I choose.
- Each run rescans from two days before the file's last day and keeps the days before that as they
  are, since Claude Code can prune old transcripts. `--since` rescans from an earlier day.
- A bucket keeps its tokens split by what sets a request's price: the rate name, the speed tier, the
  prompt size (a band, for models priced higher above a context length) and any cost the agent
  reported itself. `merge-usage.mjs` prices those parts with [LiteLLM](https://github.com/BerriAI/litellm)'s
  table, fetched when the page is built (`pricing.mjs` follows T3 Code's pricing), and adds the
  machines up into `site/data/usage.json`, which the page reads. It is built, not committed.
- `site/data/archive.json` is the frozen history of an earlier collector (15 October 2025 to
  2 November 2026, three machines). The merge takes every day up to its `untilDay` from the
  archive and every later day from the machines' files, so no day is counted twice. Buckets written
  by the T3-based exporter this replaced (to 19 November 2026) keep the cost it computed.
- `publish.sh` runs `collect.py` for this machine and for each machine listed in
  `~/.config/ai-usage/remotes`, then commits and pushes the files that changed. A listed machine is
  counted over ssh (`collect.py --remote`): the script goes in on stdin and the counts come back on
  stdout, so nothing is installed there and it needs no GitHub access, only Python 3.9 or later. A
  machine that does not answer is skipped, and the next run that reaches it rescans from its last
  counted day.
- `.github/workflows/pages.yml` builds and deploys `site/` every morning after the machines' runs,
  and when the page or the merge changes.

To add a machine that the publishing machine can reach over ssh, add a line to that machine's
`~/.config/ai-usage/remotes`: `<name> <ssh target> [python]`. Its file's key follows from its name.

To make a machine publish itself, clone this repo there and run `./install.sh <name>`. It saves the
name and installs a daily timer (systemd on Linux, launchd on macOS) that runs `publish.sh` at 04:00.
The key and name live in `~/.config/ai-usage/config`.

Costs are API list-price equivalents, not what a subscription bills.
