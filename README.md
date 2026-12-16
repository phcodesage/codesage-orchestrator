# codesage-orchestrator

A drop-in multi-agent setup for [OpenAI Codex](https://github.com/openai/codex).
A strong root agent plans, delegates, integrates, and verifies. Five named
subagents do bounded work: **scout** maps code, **builder** implements,
**verifier** tests, **scholar** checks external facts, and **critic** reviews.

```text
                     root (orchestrator)
             plans · decides · integrates · verifies
                              │
      ┌───────────┬───────────┼───────────┬───────────┐
    scout      scholar     builder     verifier     critic
  read-only   read-only    writes      tests       read-only
    map        facts      one scope   evidence   independent
                                                    review
```

By [@phcodesage](https://github.com/phcodesage). Inspired by and partly adapted
from [donvito/codex-astra-luna-orchestrator](https://github.com/donvito/codex-astra-luna-orchestrator)
(see [NOTICE](NOTICE)).

## Support

If codesage-orchestrator is useful to you, you can support its development through
[GitHub Sponsors](https://github.com/sponsors/phcodesage) or
[Buy Me a Coffee](https://www.buymeacoffee.com/phcodesagep).

## What's different

- **Three plans generated from one source.** `pro`, `plus`, and `lite` are built by
  `scripts/build_profiles.py`, so model choices, role prompts, and the skill text never drift. CI fails if
  `profiles/` is stale.
- **One cross-platform installer.** `install.py` holds all the logic. `setup.sh` and `setup.ps1` are
  ten-line wrappers. It supports non-interactive flags, `--dry-run`, and per-component installs.
- **Safe re-runs.** Unchanged files are skipped, and changed files are kept unless you pass `--overwrite`. It never
  writes through symlinks. The `AGENTS.md` block sits between markers, so updates replace it in place
  instead of appending duplicates.
- **`doctor` command.** Validates the installed TOML, role pins, read-only sandboxes, and the `AGENTS.md`
  block. It also tells you whether the files match a bundled plan and whether Codex actually trusts the
  project (untrusted projects ignore `.codex/`). `doctor --fix` repairs what it finds.
- **Custom roles.** Add your own subagents (docs, migrations, …) from a Markdown file. They are generated,
  installed, checked, and uninstalled like the built-in five.
- **Token and cost reports.** `scripts/token_usage.py` pre-filters rollout lines before parsing, adds CSV
  output, estimates cost from your own price file, and compares two runs side by side.
- **Tighter orchestration skill.** It covers a solo-vs-orchestrate triage, a six-line delegation contract,
  a protocol for merging parallel builders, a retry and escalation budget, a stop rule for fix and verify
  loops, and a pre-answer checklist.

## Plans

| | `pro` | `plus` | `lite` |
|---|---|---|---|
| root | GPT-6 Astra · medium | GPT-5.6 Luna · max | GPT-5.6 Luna · medium |
| scout, builder, verifier, scholar | GPT-5.6 Luna · max | GPT-5.6 Luna · medium | GPT-5.6 Luna · low |
| critic | GPT-6 Astra · low | GPT-6 Astra · low | GPT-5.6 Luna · medium |
| concurrent subagents | 4 | 3 | 2 |
| pick it when | quality first | most Plus users | routine work, near a rate limit |

None of these fit? [Pick the models yourself](#choose-your-own-models), for example Sol as the
orchestrator and Luna for every subagent.

The root is the biggest token consumer in any orchestrated session, since it stays in the loop and
re-reads its context every turn. Moving the root to a cheaper model therefore saves the most. See
[guides/token-usage.md](guides/token-usage.md).

## Install

Requires Python 3.8+ (3.11+ for full `doctor` validation) and an existing target project.

```bash
git clone https://github.com/phcodesage/codesage-orchestrator.git
cd codesage-orchestrator

./setup.sh                                   # interactive (macOS / Linux)
./setup.sh --target ../my-app --plan plus --yes
./setup.sh --target ../my-app --dry-run      # preview only

python3 install.py update --target ../my-app --plan plus --yes
python3 install.py update --global --yes
python3 install.py uninstall --target ../my-app --yes
python3 install.py global --plan plus --yes
python3 install.py uninstall --global --yes
python3 install.py bundle --plan plus --output sage-orchestrator-plus.zip
```

Windows:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1 --target ..\my-app --plan plus --yes
```

You can also call `python3 install.py ...` directly on any OS.

| Flag | Meaning |
|---|---|
| `--target PATH` | project to install into (prompted if omitted) |
| `--plan pro\|plus\|lite` | plan to install (default `pro`) |
| `--only codex,skill,agents-md` | install a subset |
| `--yes` | no prompts; changed files are kept |
| `--overwrite` | replace files that differ from the plan |
| `--dry-run` | print `+ new`, `! overwrite`, `~ merge`, and `= unchanged` without writing |
| `--orchestrator MODEL[:EFFORT]` | root model, overriding the plan |
| `--workers MODEL[:EFFORT]` | model for scout, builder, verifier, and scholar |
| `--critic MODEL[:EFFORT]` | model for the critic |
| `--default-models` | forget saved model choices and use the plan's models again |
| `--role FILE` | add or replace a [custom role](guides/custom-roles.md) (repeatable) |
| `--drop-role NAME` | remove a saved custom role (repeatable) |

What lands in the target:

```text
my-app/
├── .codex/
│   ├── config.toml            root model + [agents] settings
│   └── agents/                scout, builder, verifier, scholar, critic (.toml)
├── .agents/skills/sage-orchestrator/SKILL.md
└── AGENTS.md                  orchestration block (merged, never clobbered)
```

Then check it:

```bash
python3 install.py doctor --target ../my-app
python3 install.py doctor --target ../my-app --fix --dry-run   # preview repairs
python3 install.py doctor --target ../my-app --fix             # restore missing or outdated files
```

`--fix` reinstalls from the plan, models, and custom roles recorded in the manifest. It restores missing
files and refreshes an outdated `AGENTS.md` block or files you have not edited. It keeps files you
changed unless you add `--overwrite`. It cannot trust the project for you; do that in Codex.

Codex only loads project-scoped `.codex/` for **trusted** projects. Open Codex in the project once and
trust it. `doctor` warns you if you haven't.

The installer records the files it manages in `.codesage-orchestrator/manifest.json`. `update` uses the
recorded plan when `--plan` is omitted. It refreshes managed files you have not touched, preserves files you
edited unless `--overwrite` is passed, removes managed files the new setup no longer needs (such as a
dropped custom role) if they are unedited, and updates the orchestration block in place. `uninstall` removes only pristine managed files and always
preserves modified files. The manifest is removed when the installation is fully removed.

## Choose your own models

![Picking Sol as the orchestrator and Luna as the workers](model-picker-demo.gif)

A plan is a starting point. Use these flags to override the orchestrator, the workers, or the critic:

```bash
python3 install.py models          # models Codex offers your account, with their reasoning efforts

# Sol orchestrates, Luna does the work at low effort, critic stays as the plan set it
python3 install.py --target ../my-app --plan plus --orchestrator sol --workers luna:low --yes
python3 install.py global --plan lite --orchestrator sol --workers luna --yes
```

- `MODEL` can be a full name (`gpt-5.6-sol`) or a family (`sol`, `luna`, `astra`, `terra`). A family
  resolves to the newest version Codex lists, and the installer prints what it resolved to.
- Add `:EFFORT` to set reasoning effort. Without it, a changed model gets its Codex default effort, and an
  unchanged model keeps the plan's effort. Efforts a model doesn't support are rejected.
- The model list comes from `~/.codex/models_cache.json`. If Codex hasn't written that file yet, the
  installer uses a built-in list.
- Interactive setup (`./setup.sh`) asks *"Choose the orchestrator and subagent models yourself?"* after
  you pick a plan.
- Your choices are saved in the manifest. `update` keeps them until you pass new flags or
  `--default-models`. `doctor` reports the install as `<plan> with custom models`.
- Role files, `[agents] default_subagent_*`, and the skill's topology table are all generated from the
  models you choose, so they stay in sync.

## Add your own roles

```bash
python3 install.py update --target ../my-app --role roles/docs.md --yes
```

A role file is Markdown: front matter with `description`, `sandbox`, and `model` (`workers`, `critic`, or
`MODEL[:EFFORT]`), then the prompt. The role gets its own `.codex/agents/docs.toml` and a row in the skill's
tables, and it is saved in the manifest so later updates keep it. See [guides/custom-roles.md](guides/custom-roles.md).

## Global setup

To make the selected plan available across projects, use:

```bash
python3 install.py global --plan plus --yes
```

This installs role files under `~/.codex/agents/`, the skill under `~/.agents/skills/`, and merges the
selected root and `[agents]` settings into `~/.codex/config.toml`. When an existing global config changes,
the installer creates a `.codesage-backup` copy first. To remove the global files later:

```bash
python3 install.py uninstall --global --yes
```

Global uninstall also preserves files whose contents changed after installation.

## Share the skill

Create a ZIP containing only the reusable skill instructions:

```bash
python3 install.py bundle --plan plus --output sage-orchestrator-plus.zip
```

The ZIP contains `sage-orchestrator/SKILL.md`. It is useful for sharing or uploading the skill separately;
the full multi-agent setup still requires the `.codex/` role files and configuration installed into a
Codex project.

## Use

Codex picks up the skill automatically for multi-file work. You can also invoke it explicitly:

```text
$sage-orchestrator

Add CSV export to the invoices page.
Scout the API route and the React table first, then one builder per side,
verifier for the export endpoint, and critic on the final diff.
```

## Troubleshooting

- **Root runs on your global model, not the plan's.** The project is not trusted yet. Codex loads skills in
  untrusted projects, but ignores project `.codex/config.toml` until trust is saved. A one-off
  `-c projects."<path>".trust_level="trusted"` override does not count. Open the project in Codex once and accept
  the trust prompt, then run `doctor`.
- **`--yolo` / `--dangerously-bypass-approvals-and-sandbox`** gives every subagent full access, including
  scout, scholar, and critic, which the role files mark read-only. Use it only in disposable or sandboxed checkouts.
- **"Full-history forked agents inherit the parent agent type"** means the root spawned a named role with
  `fork_context: true`. The skill tells it not to. Codex retries on its own, but update the skill if you edited it.

## Measure token usage

```bash
scripts/token_usage.py sessions --date 2026-09-12          # orchestrated sessions that day
scripts/token_usage.py report                              # newest session with subagents
scripts/token_usage.py report 01a0954b --format csv > run.csv
scripts/token_usage.py compare 01a0954b 7c3e2f10                # plus vs lite on the same prompt
scripts/token_usage.py --prices prices.json report             # add an estimated cost column
```

Costs come from a price file you maintain (default `~/.codex/codesage-prices.json`). No prices are built
in. See [guides/token-usage.md](guides/token-usage.md#estimated-cost).

It reads the rollout logs Codex already writes to `~/.codex/sessions` (or `$CODEX_HOME/sessions`) and never
modifies them.

## Customize

Don't hand-edit `profiles/`, because it is generated.

1. Change models, efforts, or concurrency in `PROFILES`, or role sandboxes and descriptions in `ROLES`, in
   [`scripts/build_profiles.py`](scripts/build_profiles.py).
2. Change role prompts in [`templates/roles/`](templates/roles) or the skill in [`templates/skill.md`](templates/skill.md).
3. Run `python3 scripts/build_profiles.py`, then `python3 -m unittest discover -s tests`.

For global (all projects) setup and per-task presets, see [guides/profiles.md](guides/profiles.md).

## Contributing

Issues and PRs are welcome. Keep the installer and scripts standard-library only, regenerate profiles, and
make sure `python3 -m unittest discover -s tests` passes.

## License

[Apache License 2.0](LICENSE). Copyright 2026 phcodesage. See [NOTICE](NOTICE) for attribution.
