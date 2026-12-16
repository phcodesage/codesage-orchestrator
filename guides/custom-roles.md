# Custom roles

The five built-in roles cover most work. When a project has a recurring job that deserves its own
prompt, such as docs updates, database migrations, or accessibility checks, add a custom role. The
installer handles it like a built-in role. It renders `.codex/agents/<name>.toml`, adds the role to the
skill's topology and roles tables, records it in the manifest, checks it in `doctor`, and removes it on
`uninstall`.

## Write a role file

A role file is Markdown. It has front matter between `---` fences, then the role's prompt:

```markdown
---
description: Writes and updates user-facing documentation for a finished change.
sandbox: workspace-write
model: workers
blurb: documentation
use: README, guides, and changelog updates after a change lands
---
You are docs, a documentation subagent.

You update only the documentation files named in your contract. Match the
existing tone and structure. Never edit application code.

Report:
1. Files changed
2. What each change says, in one line
3. Anything in the change you could not document, and why
```

| Key | Required | Meaning |
|---|---|---|
| `name` | no | Role name. Defaults to the file name (`docs.md` gives `docs`). Lowercase letters, digits, `-`, `_`. Must not be a built-in role. |
| `description` | yes | Shown by Codex when choosing a role. |
| `sandbox` | no | `read-only` (default) or `workspace-write`. `danger-full-access` is refused. |
| `model` | no | `workers` (default) or `critic` to follow that slot, including later `--workers`/`--critic` changes. Or a pinned `MODEL[:EFFORT]`, e.g. `luna:low`. |
| `blurb` | no | A few words for the skill's topology table. |
| `use` | no | The "Use it for" cell in the skill's roles table. Defaults to the description. |

The prompt must not contain `"""`, because it is stored in a TOML multi-line string.

## Add, change, and drop roles

```bash
python3 install.py --target ../my-app --plan plus --role roles/docs.md --yes   # fresh install with a role
python3 install.py update --target ../my-app --role roles/docs.md --yes        # add, or replace after editing the file
python3 install.py update --target ../my-app --drop-role docs --yes            # remove it again
python3 install.py global --role roles/docs.md --yes                           # global setup works the same way
python3 install.py bundle --plan plus --role roles/docs.md                     # bundled skill lists the role too
```

`--role` and `--drop-role` can be repeated. The role's definition is saved in the manifest, so a later
`update` keeps it without `--role`. You do not need to keep the source file. Dropping a role deletes its
`.toml` only if you have not edited it.

## Tips

- Give a custom role one narrow job with a fixed report format, like the built-in role prompts in
  `templates/roles/`. Vague roles make the root's delegation decisions worse.
- Prefer `read-only` unless the role must write. The skill's one-writer-per-file rule applies to
  custom roles as well.
- Use `model: workers` unless the role needs a different model. Then the role follows the plan
  when you switch models.
