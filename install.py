#!/usr/bin/env python3
"""Install, update, uninstall, or bundle codesage-orchestrator.

  python3 install.py                                    # interactive
  python3 install.py --target ../app --plan plus --yes  # non-interactive
  python3 install.py --target ../app --dry-run          # show what would change
  python3 install.py update --target ../app --plan plus
  python3 install.py uninstall --target ../app --yes
  python3 install.py global --plan plus --yes
  python3 install.py bundle --plan plus --output sage-orchestrator-plus.zip
  python3 install.py doctor --target ../app             # validate an install
  python3 install.py doctor --target ../app --fix       # repair it from the recorded plan
  python3 install.py models                             # list models you can pick

  # pick the orchestrator and subagent models yourself (optionally MODEL:EFFORT)
  python3 install.py --target ../app --orchestrator sol --workers luna:low --yes

  # add your own subagent role (see guides/custom-roles.md)
  python3 install.py update --target ../app --role roles/docs.md --yes

Standard library only; Python 3.8+.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLANS = {
    "pro": "GPT-6 Astra (medium) orchestrates, GPT-5.6 Luna (max) executes, Astra (low) reviews",
    "plus": "GPT-5.6 Luna (max) orchestrates, Luna (medium) executes, Astra (low) reviews",
    "lite": "GPT-5.6 Luna (medium) orchestrates, Luna (low) executes, Luna (medium) reviews",
}
COMPONENTS = {
    "codex": ".codex/  (config.toml + role files)",
    "skill": ".agents/ (sage-orchestrator skill)",
    "agents-md": "AGENTS.md (orchestration block, merged into any existing file)",
}
ROLES = ("scout", "builder", "verifier", "scholar", "critic")
READ_ONLY_ROLES = {"scout", "scholar", "critic"}
SKILL_REL = Path(".agents/skills/sage-orchestrator/SKILL.md")
MANIFEST_REL = Path(".codesage-orchestrator/manifest.json")
BEGIN = "<!-- codesage-orchestrator:begin -->"
END = "<!-- codesage-orchestrator:end -->"
GLOBAL_MANIFEST_REL = Path("codesage-orchestrator/manifest.json")
ROOT_CONFIG_KEYS = ("model", "model_reasoning_effort", "approval_policy", "sandbox_mode")
AGENTS_CONFIG_KEYS = (
    "enabled",
    "max_concurrent_threads_per_session",
    "default_subagent_model",
    "default_subagent_reasoning_effort",
)

MODEL_SLOTS = {
    "root": ("orchestrator", "root agent: plans, delegates, integrates, verifies"),
    "workers": ("workers", "subagents: scout, builder, verifier, scholar"),
    "critic": ("critic", "subagent: independent review"),
}
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")
# Used when Codex has not written ~/.codex/models_cache.json yet.
FALLBACK_MODELS = {
    "gpt-6-astra": (("low", "medium", "high", "xhigh", "max", "ultra"), "low"),
    "gpt-6-sol": (("low", "medium", "high", "xhigh", "max", "ultra"), "medium"),
    "gpt-6-luna": (("low", "medium", "high", "xhigh", "max"), "medium"),
    "gpt-5.6-sol": (("low", "medium", "high", "xhigh", "max", "ultra"), "low"),
    "gpt-5.6-terra": (("low", "medium", "high", "xhigh", "max", "ultra"), "medium"),
    "gpt-5.6-luna": (("low", "medium", "high", "xhigh", "max"), "medium"),
    "gpt-5.5": (("low", "medium", "high", "xhigh"), "medium"),
}

BANNER = r"""
   ___          _        ____
  / __\___   __| | ___  / ___|  __ _  __ _  ___
 / /  / _ \ / _` |/ _ \ \___ \ / _` |/ _` |/ _ \
/ /__| (_) | (_| |  __/  ___) | (_| | (_| |  __/
\____/\___/ \__,_|\___| |____/ \__,_|\__, |\___|
     o r c h e s t r a t o r         |___/
"""


class SetupError(Exception):
    pass


# --------------------------------------------------------------------------- prompts


def interactive() -> bool:
    return sys.stdin.isatty()


def ask(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        raise SetupError("input ended before setup was complete") from None


def confirm(prompt: str, default: bool) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    while True:
        answer = ask(f"{prompt} {suffix} ").strip().lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("Please answer y or n.")


def choose_plan() -> str:
    names = list(PLANS)
    print("Plan:")
    for i, name in enumerate(names, 1):
        print(f"  {i}) {name:<5} {PLANS[name]}")
    while True:
        answer = ask(f"Select plan [1-{len(names)}] (default 1): ").strip().lower()
        if not answer:
            return names[0]
        if answer in PLANS:
            return answer
        if answer.isdigit() and 1 <= int(answer) <= len(names):
            return names[int(answer) - 1]
        print("Please pick one of the listed plans.")


def choose_from(prompt: str, options: list[str], default: str) -> str:
    while True:
        answer = ask(f"{prompt} (default {default}): ").strip()
        if not answer:
            return default
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1]
        return answer


def choose_models(plan: str, current: dict) -> dict:
    """Ask for a model and effort per slot. Return only the slots that differ from the plan."""
    catalog, source = available_models()
    slugs = list(catalog)
    print(f"\nModels ({source}):")
    for i, slug in enumerate(slugs, 1):
        efforts, _ = catalog[slug]
        print(f"  {i}) {slug:<16} {', '.join(efforts)}")
    print("Pick by number, full name, or short name (sol, luna, astra, ...).\n")
    chosen = dict(current)
    for slot, (label, blurb) in MODEL_SLOTS.items():
        default_model, plan_effort = effective_models(plan, chosen)[slot]
        while True:
            try:
                model = resolve_model(choose_from(f"{label.capitalize()} model - {blurb}", slugs, default_model), catalog)
                efforts = catalog.get(model, (EFFORTS, None))[0]
                fallback = default_effort(model, (default_model, plan_effort), catalog)
                effort = choose_from(f"{label.capitalize()} reasoning effort [{', '.join(efforts)}]", list(efforts), fallback)
                chosen[slot] = [model, check_effort(model, effort, catalog)]
                break
            except SetupError as exc:
                print(f"  {exc}")
    return {slot: pair for slot, pair in chosen.items() if tuple(pair) != tuple(effective_models(plan, {})[slot])}


# --------------------------------------------------------------------------- models


def build_profiles_module():
    sys.path.insert(0, str(HERE / "scripts"))
    try:
        import build_profiles
    finally:
        sys.path.pop(0)
    return build_profiles


def available_models() -> tuple[dict[str, tuple[tuple[str, ...], str]], str]:
    """Return {slug: (efforts, default_effort)} from Codex's model cache, or a built-in list."""
    cache = codex_home() / "models_cache.json"
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        entries = data.get("models", []) if isinstance(data, dict) else data
        models = {}
        for entry in entries:
            slug = entry.get("slug")
            if not isinstance(slug, str) or entry.get("visibility") == "hide":
                continue
            efforts = tuple(
                level["effort"]
                for level in entry.get("supported_reasoning_levels", [])
                if isinstance(level, dict) and isinstance(level.get("effort"), str)
            ) or EFFORTS
            default = entry.get("default_reasoning_level")
            models[slug] = (efforts, default if default in efforts else efforts[0])
        if models:
            return models, f"from {cache}"
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return dict(FALLBACK_MODELS), "built-in list; run Codex once to load your account's models"


def model_version(slug: str) -> tuple[int, ...]:
    match = re.match(r"^[a-z]+-(\d+(?:\.\d+)*)", slug)
    return tuple(int(part) for part in match.group(1).split(".")) if match else ()


def resolve_model(name: str, catalog: dict) -> str:
    """Accept a full slug or a family name like 'sol'; a family resolves to its newest version."""
    name = name.strip().lower()
    if not name:
        raise SetupError("model name cannot be empty")
    if name in catalog:
        return name
    family = [slug for slug in catalog if slug.endswith("-" + name)]
    if family:
        return max(family, key=model_version)
    if re.match(r"^[a-z0-9][a-z0-9._-]*-[a-z0-9._-]+$", name):
        print(f"Warning: {name} is not in the known model list; using it as given.", file=sys.stderr)
        return name
    raise SetupError(f"unknown model {name!r}. Known: {', '.join(catalog)}")


def default_effort(model: str, current: tuple[str, str], catalog: dict) -> str:
    """Keep the current effort when the model is unchanged; otherwise use the model's Codex default."""
    current_model, current_effort = current
    efforts, default = catalog.get(model, (EFFORTS, current_effort))
    if model == current_model and current_effort in efforts:
        return current_effort
    return default if default in efforts else current_effort


def check_effort(model: str, effort: str, catalog: dict) -> str:
    effort = effort.strip().lower()
    allowed = catalog.get(model, (EFFORTS, None))[0]
    if effort not in allowed:
        raise SetupError(f"{model} does not support reasoning effort {effort!r}. Choose from: {', '.join(allowed)}")
    return effort


def effective_models(plan: str, overrides: dict | None) -> dict[str, tuple[str, str]]:
    profile = build_profiles_module().PROFILES[plan]
    models = {slot: tuple(profile[slot]) for slot in MODEL_SLOTS}
    for slot, pair in (overrides or {}).items():
        models[slot] = tuple(pair)
    return models


def models_from_args(args: argparse.Namespace, plan: str, saved: dict | None) -> dict:
    """Merge --orchestrator/--workers/--critic over saved choices. Return only non-plan slots."""
    overrides = {} if getattr(args, "default_models", False) else {
        slot: list(pair) for slot, pair in (saved or {}).items() if slot in MODEL_SLOTS
    }
    specs = {slot: getattr(args, MODEL_SLOTS[slot][0], None) for slot in MODEL_SLOTS}
    if any(specs.values()):
        catalog, _ = available_models()
        plan_models = effective_models(plan, overrides)
        for slot, spec in specs.items():
            if not spec:
                continue
            name, _, effort = spec.partition(":")
            model = resolve_model(name, catalog)
            if model != name.strip().lower():
                print(f"{MODEL_SLOTS[slot][0].capitalize()}: {name} -> {model}")
            if not effort:
                effort = default_effort(model, plan_models[slot], catalog)
            overrides[slot] = [model, check_effort(model, effort, catalog)]
    base = effective_models(plan, {})
    return {slot: pair for slot, pair in overrides.items() if tuple(pair) != base[slot]}


def describe(plan: str, overrides: dict | None, roles: dict | None = None) -> str:
    if not overrides:
        text = f"{plan} - {PLANS[plan]}"
    else:
        models = effective_models(plan, overrides)
        root, workers, critic = (f"{m} ({e})" for m, e in (models["root"], models["workers"], models["critic"]))
        text = f"{plan} with custom models - {root} orchestrates, {workers} executes, {critic} reviews"
    if roles:
        text += f"; custom roles: {', '.join(sorted(roles))}"
    return text


# --------------------------------------------------------------------------- custom roles

ROLE_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
ROLE_KEYS = ("name", "description", "sandbox", "model", "blurb", "use")


def parse_role_file(path: Path) -> tuple[str, dict]:
    """Read a custom role: front matter (key: value lines between --- fences), then the prompt.

    Returns (name, spec) where spec["model"] is "workers", "critic", or [model, effort].
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise SetupError(f"cannot read role file {path}: {exc}") from None
    text = text.replace("\r\n", "\n")
    meta: dict[str, str] = {}
    body = text
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end == -1:
            raise SetupError(f"{path}: front matter has no closing ---")
        for number, line in enumerate(text[4:end].splitlines(), 2):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, sep, value = line.partition(":")
            key = key.strip().lower()
            if not sep or key not in ROLE_KEYS:
                raise SetupError(f"{path}:{number}: expected one of {', '.join(ROLE_KEYS)} as 'key: value'")
            meta[key] = value.strip().strip("\"'")
        body = text[end + 4 :].split("\n", 1)[1] if "\n" in text[end + 4 :] else ""
    name = (meta.get("name") or path.stem).strip().lower()
    if not ROLE_NAME.match(name):
        raise SetupError(f"{path}: role name {name!r} must be lowercase letters, digits, - or _, starting with a letter")
    if name in ROLES or name == "root":
        raise SetupError(f"{path}: {name!r} is a built-in role; pick another name")
    description = meta.get("description", "")
    if not description:
        raise SetupError(f"{path}: 'description' is required; Codex shows it when choosing a role")
    sandbox = meta.get("sandbox", "read-only")
    if sandbox not in ("read-only", "workspace-write"):
        raise SetupError(f"{path}: sandbox must be read-only or workspace-write, not {sandbox!r}")
    instructions = body.strip("\n")
    if not instructions.strip():
        raise SetupError(f"{path}: the role prompt (text after the front matter) is empty")
    if '"""' in instructions:
        raise SetupError(f'{path}: the role prompt must not contain """')
    model_spec = meta.get("model", "workers").strip().lower()
    if model_spec in ("workers", "critic"):
        model: str | list = model_spec
    else:
        catalog, _ = available_models()
        model_name, _, effort = model_spec.partition(":")
        resolved = resolve_model(model_name, catalog)
        effort = effort or catalog.get(resolved, (EFFORTS, "medium"))[1]
        model = [resolved, check_effort(resolved, effort, catalog)]
    spec = {
        "description": description,
        "sandbox": sandbox,
        "model": model,
        "blurb": meta.get("blurb") or "custom role",
        "use": meta.get("use") or description.rstrip("."),
        "instructions": instructions + "\n",
    }
    return name, spec


def roles_from_args(args: argparse.Namespace, saved: dict | None) -> dict:
    """Saved custom roles, plus --role files (added or replaced), minus --drop-role names."""
    roles = {name: spec for name, spec in (saved or {}).items() if isinstance(spec, dict)}
    for raw in getattr(args, "role", None) or []:
        name, spec = parse_role_file(Path(raw).expanduser())
        print(f"Custom role {name}: {'replacing saved definition' if name in roles else 'added'}")
        roles[name] = spec
    for name in getattr(args, "drop_role", None) or []:
        name = name.strip().lower()
        if roles.pop(name, None) is None:
            raise SetupError(f"no custom role named {name!r} to drop. Saved: {', '.join(roles) or 'none'}")
        print(f"Custom role {name}: dropped")
    return roles


def resolved_roles(plan: str, overrides: dict | None, roles: dict | None) -> dict:
    """Custom roles with model slot references replaced by concrete (model, effort) pairs."""
    models = effective_models(plan, overrides)
    resolved = {}
    for name, spec in (roles or {}).items():
        model = spec["model"]
        pair = models[model] if model in ("workers", "critic") else tuple(model)
        resolved[name] = {**spec, "model": pair}
    return resolved


def profile_files(plan: str, overrides: dict | None = None, roles: dict | None = None) -> dict[Path, bytes]:
    """The plan's files keyed by path relative to profiles/<plan>/, with model overrides and custom roles applied."""
    if not overrides and not roles:
        source = HERE / "profiles" / plan
        if not source.is_dir():
            raise SetupError(f"setup source is missing: {source}")
        return {p.relative_to(source): p.read_bytes() for p in sorted(source.rglob("*")) if p.is_file()}
    builder = build_profiles_module()
    profile = dict(builder.PROFILES[plan])
    for slot, pair in effective_models(plan, overrides).items():
        profile[slot] = pair
    if overrides:
        profile["note"] = "Custom models chosen at install time on top of the " + plan + " plan."
    profile["custom_roles"] = resolved_roles(plan, overrides, roles)
    try:
        rendered = builder.render_plan(plan, profile)
    except ValueError as exc:
        raise SetupError(str(exc)) from None
    return {rel: text.encode("utf-8") for rel, text in rendered.items()}


# --------------------------------------------------------------------------- planning


class Change:
    def __init__(self, kind: str, dest: Path, data: bytes, component: str):
        self.kind = kind  # create | update | merge | same
        self.dest = dest
        self.data = data
        self.component = component


class Removal:
    def __init__(self, path: Path, expected_hash: str | None = None, label: str | None = None):
        self.path = path
        self.expected_hash = expected_hash
        self.label = label or str(path)


def check_path_safe(target: Path, dest: Path) -> None:
    """Refuse to write through symlinks or over mismatched file types."""
    current = target
    for part in dest.relative_to(target).parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise SetupError(f"refusing to write through symbolic link: {current}")
        if current.exists() and not current.is_dir():
            raise SetupError(f"expected a directory but found a file: {current}")
    if dest.is_symlink():
        raise SetupError(f"refusing to replace symbolic link: {dest}")
    if dest.exists() and not dest.is_file():
        raise SetupError(f"expected a file but found something else: {dest}")


def plan_tree(target: Path, files: dict[Path, bytes], prefix: Path, dest_root: Path, component: str) -> list[Change]:
    selected = sorted(rel for rel in files if rel.parts[: len(prefix.parts)] == prefix.parts)
    if not selected:
        raise SetupError(f"setup source is missing: {prefix}")
    changes = []
    for rel in selected:
        dest = dest_root / rel.relative_to(prefix)
        check_path_safe(target, dest)
        data = files[rel]
        if not dest.exists():
            kind = "create"
        elif dest.read_bytes() == data:
            kind = "same"
        else:
            kind = "update"
        changes.append(Change(kind, dest, data, component))
    return changes


def merge_agents_md(existing: str | None, block: str) -> str:
    if existing is None:
        return block + "\n"
    newline = "\r\n" if "\r\n" in existing else "\n"
    block = block.replace("\n", newline)
    start, end = existing.find(BEGIN), existing.find(END)
    if start != -1 and end > start:
        return existing[:start] + block + existing[end + len(END) :]
    return existing.rstrip("\r\n") + newline * 2 + block + newline


def plan_agents_md(target: Path) -> list[Change]:
    dest = target / "AGENTS.md"
    check_path_safe(target, dest)
    block = (HERE / "AGENTS.md").read_text(encoding="utf-8").strip("\n")
    if not dest.exists():
        return [Change("create", dest, merge_agents_md(None, block).encode("utf-8"), "agents-md")]
    raw = dest.read_bytes()
    try:
        existing = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SetupError(f"{dest} is not UTF-8; add the block from AGENTS.md by hand") from None
    merged = merge_agents_md(existing, block)
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    data = bom + merged.encode("utf-8")
    return [Change("same" if data == raw else "merge", dest, data, "agents-md")]


def build_changes(
    target: Path, plan: str, components: list[str], models: dict | None = None, roles: dict | None = None
) -> list[Change]:
    files = profile_files(plan, models, roles)
    changes: list[Change] = []
    if "codex" in components:
        changes += plan_tree(target, files, Path("codex"), target / ".codex", "codex")
    if "skill" in components:
        changes += plan_tree(target, files, Path("agents"), target / ".agents", "skill")
    if "agents-md" in components:
        changes += plan_agents_md(target)
    return changes


def apply(changes: list[Change]) -> None:
    for change in changes:
        if change.kind == "same":
            continue
        change.dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = change.dest.with_name(change.dest.name + ".codesage-tmp")
        check_path_safe(change.dest.parent, tmp)
        tmp.write_bytes(change.data)
        os.replace(tmp, change.dest)


def file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def manifest_path(target: Path) -> Path:
    return target / MANIFEST_REL


def global_manifest_path() -> Path:
    return codex_home() / GLOBAL_MANIFEST_REL


def read_manifest(path: Path) -> dict:
    if not path.exists():
        return {}
    if path.is_symlink() or not path.is_file():
        raise SetupError(f"refusing to read an unsafe manifest path: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SetupError(f"manifest does not contain valid JSON: {path} ({exc})") from None
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("files", {}), dict):
        raise SetupError(f"unsupported or malformed manifest: {path}")
    return data


def write_manifest(path: Path, data: dict, safety_root: Path) -> None:
    check_path_safe(safety_root, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".codesage-tmp")
    check_path_safe(safety_root, tmp)
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def update_project_manifest(
    target: Path,
    plan: str,
    original_changes: list[Change],
    components: list[str],
    replace_updates: bool,
    agents_md_created: bool,
    existed_before: dict[str, bool],
    models: dict | None = None,
    roles: dict | None = None,
    removed: list[str] | None = None,
    refreshed: set[str] | None = None,
) -> None:
    path = manifest_path(target)
    existing = read_manifest(path)
    files = dict(existing.get("files", {}))
    pristine = lambda key: key in (refreshed or ())  # noqa: E731
    for key in removed or []:
        files.pop(key, None)
    if "agents-md" in components:
        files.pop("AGENTS.md", None)
    for change in original_changes:
        if change.component not in components or change.component == "agents-md":
            continue
        relative = str(change.dest.relative_to(target))
        if change.kind in ("create", "same") or (change.kind == "update" and (replace_updates or pristine(relative))):
            previous = files.get(relative, {})
            if not isinstance(previous, dict):
                previous = {}
            remove_if_pristine = previous.get("remove_if_pristine")
            if remove_if_pristine is None:
                remove_if_pristine = not existed_before.get(relative, True)
            files[relative] = {
                "component": change.component,
                "sha256": file_hash(change.data),
                "remove_if_pristine": remove_if_pristine,
            }

    data = {
        "version": 1,
        "scope": "project",
        "plan": plan,
        "files": files,
    }
    if models:
        data["models"] = models
    if roles:
        data["roles"] = roles
    if "agents-md" in components:
        data["agents_md"] = True
        data["agents_md_created"] = existing.get("agents_md_created", agents_md_created)
    else:
        for key in ("agents_md", "agents_md_created"):
            if key in existing:
                data[key] = existing[key]
    write_manifest(path, data, target)


def update_global_manifest(
    plan: str,
    original_changes: list[Change],
    replace_updates: bool,
    existed_before: dict[str, bool],
    config_created: bool,
    models: dict | None = None,
    roles: dict | None = None,
    removed: list[str] | None = None,
    refreshed: set[str] | None = None,
) -> None:
    path = global_manifest_path()
    existing = read_manifest(path)
    files = dict(existing.get("files", {}))
    for key in removed or []:
        files.pop(key, None)
    for change in original_changes:
        absolute = str(change.dest)
        if (
            change.component == "config"
            or change.kind in ("create", "same")
            or (change.kind == "update" and (replace_updates or absolute in (refreshed or ())))
        ):
            previous = files.get(absolute, {})
            if not isinstance(previous, dict):
                previous = {}
            remove_if_pristine = previous.get("remove_if_pristine")
            if remove_if_pristine is None:
                if change.component == "config":
                    remove_if_pristine = existing.get("config_created", config_created)
                else:
                    remove_if_pristine = not existed_before.get(absolute, True)
            files[absolute] = {
                "component": change.component,
                "sha256": file_hash(change.data),
                "remove_if_pristine": remove_if_pristine,
            }
    data = {
        "version": 1,
        "scope": "global",
        "plan": plan,
        "files": files,
        "config_created": existing.get("config_created", config_created),
    }
    if models:
        data["models"] = models
    if roles:
        data["roles"] = roles
    write_manifest(path, data, codex_home())


def remove_empty_parents(path: Path, stop: Path) -> None:
    current = path.parent
    while current != stop and current != current.parent:
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def remove_agents_block(path: Path, created_by_installer: bool = False) -> tuple[bool, bool]:
    """Remove the marked block. Return (changed, file_removed)."""
    if not path.is_file() or path.is_symlink():
        return False, False
    raw = path.read_bytes()
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    try:
        existing = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False, False
    start, end = existing.find(BEGIN), existing.find(END)
    if start == -1 or end < start:
        return False, False
    end += len(END)
    before, after = existing[:start], existing[end:]
    newline = "\r\n" if "\r\n" in existing else "\n"
    before, after = before.rstrip("\r\n"), after.lstrip("\r\n")
    if before and after:
        cleaned = before + newline * 2 + after
    elif before:
        cleaned = before + newline
    else:
        cleaned = after
    if created_by_installer and not cleaned.strip():
        path.unlink()
        return True, True
    check_path_safe(path.parent, path)
    tmp = path.with_name(path.name + ".codesage-tmp")
    check_path_safe(path.parent, tmp)
    tmp.write_bytes(bom + cleaned.encode("utf-8"))
    os.replace(tmp, path)
    return True, False


def hash_matches(path: Path, expected_hash: str | None) -> bool:
    if not expected_hash or path.is_symlink() or not path.is_file():
        return False
    try:
        return file_hash(path.read_bytes()) == expected_hash
    except OSError:
        return False


def split_updates(changes: list[Change], manifest: dict, key_of) -> tuple[list[Change], list[Change]]:
    """Split changed files into (pristine, edited). Pristine ones still match the hash the installer
    recorded, so refreshing them loses nothing; edited ones need --overwrite."""
    recorded = manifest.get("files") or {}
    pristine, edited = [], []
    for change in changes:
        if change.kind != "update":
            continue
        metadata = recorded.get(key_of(change))
        if isinstance(metadata, dict) and hash_matches(change.dest, metadata.get("sha256")):
            pristine.append(change)
        else:
            edited.append(change)
    return pristine, edited


def stale_removals(manifest: dict, produced: set[str], components: list[str], to_path) -> list[Removal]:
    """Pristine managed files that the new install no longer produces (for example a dropped custom role)."""
    removals = []
    for key, metadata in (manifest.get("files") or {}).items():
        if not isinstance(key, str) or not isinstance(metadata, dict) or key in produced:
            continue
        if metadata.get("component") not in components or metadata.get("remove_if_pristine", True) is False:
            continue
        path = to_path(key)
        if path is not None and hash_matches(path, metadata.get("sha256")):
            removals.append(Removal(path, metadata.get("sha256"), key))
    return removals


def apply_removals(removals: list[Removal], stop_for) -> list[str]:
    removed = []
    for removal in removals:
        if hash_matches(removal.path, removal.expected_hash):
            removal.path.unlink()
            remove_empty_parents(removal.path, stop_for(removal.path))
            removed.append(removal.label)
    return removed


# --------------------------------------------------------------------------- install


def resolve_target(raw: str | None) -> Path:
    if not raw:
        if not interactive():
            raise SetupError("--target is required when not running interactively")
        raw = ask("Target project path: ").strip()
    if not raw:
        raise SetupError("target path cannot be empty")
    target = Path(raw).expanduser()
    if not target.is_dir():
        raise SetupError(f"target must be an existing directory: {raw}")
    target = target.resolve()
    if target == HERE:
        raise SetupError("target must be a different directory from this setup repository")
    return target


def run_project_install(args: argparse.Namespace, action: str = "install") -> int:
    """action: install, update, or fix (doctor --fix; behaves like a quiet update)."""
    reuse = action in ("update", "fix")
    if interactive() and not args.yes:
        print(BANNER)
    target = resolve_target(args.target)

    plan = args.plan
    project_manifest = read_manifest(manifest_path(target))
    if plan is None:
        if reuse:
            plan = project_manifest.get("plan") or matching_plan(target) or "pro"
        else:
            plan = choose_plan() if interactive() and not args.yes else "pro"
    models = pick_models(args, plan, project_manifest.get("models"), action)
    roles = roles_from_args(args, project_manifest.get("roles"))

    if getattr(args, "only", None):
        components = [c.strip() for c in args.only.split(",") if c.strip()]
        unknown = [c for c in components if c not in COMPONENTS]
        if unknown:
            raise SetupError(f"unknown component(s): {', '.join(unknown)}. Choose from: {', '.join(COMPONENTS)}")
    elif interactive() and not args.yes:
        components = [c for c, label in COMPONENTS.items() if confirm(f"Install {label}?", True)]
    else:
        components = list(COMPONENTS)
    if not components:
        print("Nothing selected.")
        return 0

    changes = build_changes(target, plan, components, models, roles)
    original_changes = list(changes)
    existed_before = {
        str(change.dest.relative_to(target)): change.dest.exists() or change.dest.is_symlink()
        for change in original_changes
        if change.component != "agents-md"
    }
    produced = {str(change.dest.relative_to(target)) for change in original_changes}
    removals = stale_removals(project_manifest, produced, components, lambda key: target / key)
    symbols = {"create": "+", "update": "!", "merge": "~", "same": "="}
    label = {"update": "Update", "fix": "Fix"}.get(action, "Target")
    print(f"\n{label}: {target}\nPlan:   {describe(plan, models, roles)}\n")
    for change in changes:
        print(f"  {symbols[change.kind]} {change.dest.relative_to(target)}")
    for removal in removals:
        print(f"  - {removal.label}")
    print("\n  + new   ! overwrite changed file   ~ merge block into AGENTS.md   - remove   = unchanged\n")

    refresh, updates = split_updates(changes, project_manifest, lambda c: str(c.dest.relative_to(target)))
    if refresh:
        print(f"{len(refresh)} file(s) marked '!' are unedited installer output and will be refreshed.")
    if args.dry_run:
        print("Dry run: nothing was written.")
        return 0

    replace_updates = bool(args.overwrite)
    if updates and not args.overwrite:
        if interactive() and not args.yes:
            replace_updates = confirm(f"Overwrite the {len(updates)} file(s) you edited?", False)
        else:
            replace_updates = False
        if not replace_updates:
            print(f"Keeping {len(updates)} existing file(s). Re-run with --overwrite to replace them.")
            changes = [c for c in changes if c not in updates]

    pending = [c for c in changes if c.kind != "same"]
    manifest_args = (target, plan, original_changes, components, replace_updates)
    if not pending and not removals:
        update_project_manifest(
            *manifest_args, not (target / "AGENTS.md").exists(), existed_before, models, roles
        )
        print("Already up to date.")
        return 0
    count = len(pending) + len(removals)
    if interactive() and not args.yes and not confirm(f"Write {count} change(s)?", True):
        print("Cancelled. Nothing was written.")
        return 1

    agents_md_created = not (target / "AGENTS.md").exists()
    apply(pending)
    removed = apply_removals(removals, lambda path: target)
    refreshed = {str(c.dest.relative_to(target)) for c in refresh}
    update_project_manifest(*manifest_args, agents_md_created, existed_before, models, roles, removed, refreshed)
    print(f"Done. Wrote {len(pending)} file(s)" + (f", removed {len(removed)}." if removed else "."))
    if action != "fix":
        print(f"Next: python3 {Path(__file__).name} doctor --target {target}")
        print("Then trust the project in Codex and start it from the target directory.")
    return 0


# --------------------------------------------------------------------------- doctor


def load_toml(path: Path):
    try:
        import tomllib  # Python 3.11+
    except ImportError:
        return None
    with path.open("rb") as fh:
        return tomllib.load(fh)


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def profile_config_assignments(text: str) -> tuple[dict[str, str], dict[str, str]]:
    """Extract the scalar settings this kit owns without requiring tomllib."""
    root: dict[str, str] = {}
    agents: dict[str, str] = {}
    section = "root"
    wanted_root, wanted_agents = set(ROOT_CONFIG_KEYS), set(AGENTS_CONFIG_KEYS)
    for line in text.splitlines():
        header = re.match(r"^\s*\[([^\]]+)\]\s*$", line)
        if header:
            section = header.group(1)
            continue
        match = re.match(r"^\s*([A-Za-z0-9_-]+)\s*=\s*(.*?)\s*$", line)
        if not match:
            continue
        key, value = match.groups()
        if section == "root" and key in wanted_root:
            root[key] = value
        elif section == "agents" and key in wanted_agents:
            agents[key] = value
    missing = wanted_root - root.keys() | wanted_agents - agents.keys()
    if missing:
        raise SetupError(f"profile config is missing expected settings: {', '.join(sorted(missing))}")
    return root, agents


def replace_config_section(text: str, section: str, assignments: dict[str, str], newline: str) -> str:
    """Replace owned scalar keys in one TOML section while preserving other text."""
    lines = text.splitlines(keepends=True)
    if section == "root":
        start, end = 0, next((i for i, line in enumerate(lines) if re.match(r"^\s*\[\[?[^\]]+\]\]?", line)), len(lines))
    else:
        header = re.compile(rf"^\s*\[{re.escape(section)}\]\s*$")
        start = next((i for i, line in enumerate(lines) if header.match(line.rstrip("\r\n"))), -1)
        if start == -1:
            suffix = "" if not text or text.endswith(("\n", "\r")) else newline
            return text + suffix + f"[{section}]" + newline + "".join(
                f"{key} = {value}{newline}" for key, value in assignments.items()
            )
        end = next(
            (i for i in range(start + 1, len(lines)) if re.match(r"^\s*\[\[?[^\]]+\]\]?", lines[i])),
            len(lines),
        )

    found: set[str] = set()
    output: list[str] = []
    for line in lines[:start]:
        output.append(line)
    if section != "root":
        output.extend(lines[start : start + 1])
    for line in lines[start if section == "root" else start + 1 : end]:
        match = re.match(r"^(\s*)([A-Za-z0-9_-]+)\s*=\s*.*?(\r?\n)?$", line)
        if match and match.group(2) in assignments:
            key = match.group(2)
            if key in found:
                continue
            output.append(f"{match.group(1)}{key} = {assignments[key]}{newline}")
            found.add(key)
        else:
            output.append(line)
    missing = [key for key in assignments if key not in found]
    if missing:
        if output and not output[-1].endswith(("\n", "\r")):
            output.append(newline)
        output.extend(f"{key} = {assignments[key]}{newline}" for key in missing)
    output.extend(lines[end:])
    return "".join(output)


def merge_global_config(existing: str, profile: str) -> str:
    root, agents = profile_config_assignments(profile)
    newline = "\r\n" if "\r\n" in existing else "\n"
    merged = replace_config_section(existing, "root", root, newline)
    return replace_config_section(merged, "agents", agents, newline)


def backup_path(path: Path) -> Path:
    candidate = path.with_name(path.name + ".codesage-backup")
    index = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = path.with_name(path.name + f".codesage-backup.{index}")
        index += 1
    return candidate


def backup_file(path: Path) -> Path:
    destination = backup_path(path)
    check_path_safe(path.parent, destination)
    shutil.copy2(path, destination)
    return destination


def matching_plan(target: Path, models: dict | None = None, roles: dict | None = None) -> str | None:
    for plan in PLANS:
        try:
            files = profile_files(plan, models, roles)
        except (SetupError, KeyError):
            continue
        if all(
            (target / ("." + str(rel))).is_file() and (target / ("." + str(rel))).read_bytes() == data
            for rel, data in files.items()
        ):
            return plan
    return None


def build_global_changes(plan: str, models: dict | None = None, roles: dict | None = None) -> list[Change]:
    files = profile_files(plan, models, roles)
    home = Path.home()
    codex_root = codex_home()
    changes = plan_tree(codex_root, files, Path("codex") / "agents", codex_root / "agents", "codex")
    changes += plan_tree(home, files, Path("agents"), home / ".agents", "skill")

    config_path = codex_root / "config.toml"
    check_path_safe(codex_root, config_path)
    profile_config = files[Path("codex") / "config.toml"].decode("utf-8")
    if config_path.exists():
        try:
            existing_config = config_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise SetupError(f"{config_path} is not UTF-8; merge the plan settings by hand") from None
        merged_config = merge_global_config(existing_config, profile_config)
        data = merged_config.encode("utf-8")
        kind = "same" if data == config_path.read_bytes() else "update"
    else:
        data = profile_config.encode("utf-8")
        kind = "create"
    changes.append(Change(kind, config_path, data, "config"))
    return changes


def run_global_install(args: argparse.Namespace, action: str = "global") -> int:
    if interactive() and not args.yes:
        print(BANNER)
    existing_manifest = read_manifest(global_manifest_path())
    plan = args.plan
    if plan is None:
        if action == "update":
            plan = existing_manifest.get("plan") or "pro"
        else:
            plan = choose_plan() if interactive() and not args.yes else "pro"
    models = pick_models(args, plan, existing_manifest.get("models"), action)
    roles = roles_from_args(args, existing_manifest.get("roles"))

    changes = build_global_changes(plan, models, roles)
    original_changes = list(changes)
    existed_before = {str(change.dest): change.dest.exists() or change.dest.is_symlink() for change in original_changes}
    config_created = not (codex_home() / "config.toml").exists()
    produced = {str(change.dest) for change in original_changes}
    removals = stale_removals(
        existing_manifest, produced, ["codex", "skill"], lambda key: Path(key) if safe_global_file(Path(key)) else None
    )
    print(f"\nGlobal setup\nPlan:   {describe(plan, models, roles)}\n")
    symbols = {"create": "+", "update": "!", "same": "=", "config": "~"}
    for change in changes:
        symbol = "~" if change.component == "config" and change.kind == "update" else symbols[change.kind]
        print(f"  {symbol} {change.dest}")
    for removal in removals:
        print(f"  - {removal.label}")
    print("\n  + new   ! overwrite changed role/skill file   ~ merge global config   - remove   = unchanged\n")

    if args.dry_run:
        print("Dry run: nothing was written.")
        return 0

    refresh, updates = split_updates(
        [c for c in changes if c.component != "config"], existing_manifest, lambda c: str(c.dest)
    )
    replace_updates = bool(args.overwrite)
    if updates and not args.overwrite:
        if interactive() and not args.yes:
            replace_updates = confirm(f"Overwrite the {len(updates)} role/skill file(s) you edited?", False)
        if not replace_updates:
            print(f"Keeping {len(updates)} existing role/skill file(s). Re-run with --overwrite to replace them.")
            changes = [c for c in changes if c not in updates]

    pending = [c for c in changes if c.kind != "same"]
    if not pending and not removals:
        update_global_manifest(plan, original_changes, replace_updates, existed_before, config_created, models, roles)
        print("Already up to date.")
        return 0
    if interactive() and not args.yes and not confirm(f"Write {len(pending) + len(removals)} global change(s)?", True):
        print("Cancelled. Nothing was written.")
        return 1

    config_change = next((c for c in pending if c.component == "config"), None)
    if config_change is not None and config_change.kind == "update":
        backup = backup_file(config_change.dest)
        print(f"Backed up existing config to {backup}")
    apply(pending)
    removed = apply_removals(removals, global_stop)
    refreshed = {str(c.dest) for c in refresh}
    update_global_manifest(
        plan, original_changes, replace_updates, existed_before, config_created, models, roles, removed, refreshed
    )
    print(f"Done. Wrote {len(pending)} global file(s)" + (f", removed {len(removed)}." if removed else "."))
    print("Launch Codex from a project and invoke $sage-orchestrator when needed.")
    return 0


def legacy_project_removals(target: Path) -> list[Removal]:
    removals: list[Removal] = []
    seen: set[Path] = set()
    for plan in PLANS:
        profile = HERE / "profiles" / plan
        for source_root, destination_root in (
            (profile / "codex", target / ".codex"),
            (profile / "agents", target / ".agents"),
        ):
            if not source_root.is_dir():
                continue
            for source in source_root.rglob("*"):
                if not source.is_file():
                    continue
                destination = destination_root / source.relative_to(source_root)
                if destination in seen or destination.is_symlink() or not destination.is_file():
                    continue
                try:
                    check_path_safe(target, destination)
                    matches = destination.read_bytes() == source.read_bytes()
                except (OSError, SetupError):
                    continue
                if matches:
                    removals.append(Removal(destination, file_hash(source.read_bytes()), str(destination.relative_to(target))))
                    seen.add(destination)
    return removals


def project_removals(target: Path, manifest: dict) -> tuple[list[Removal], dict[str, dict]]:
    if not manifest:
        return legacy_project_removals(target), {}
    if manifest.get("scope") not in (None, "project"):
        raise SetupError("project uninstall found a global manifest")
    removals: list[Removal] = []
    remaining: dict[str, dict] = {}
    for relative, metadata in manifest.get("files", {}).items():
        if not isinstance(relative, str) or not isinstance(metadata, dict):
            continue
        destination = target / relative
        try:
            destination.relative_to(target)
            check_path_safe(target, destination)
        except (ValueError, SetupError):
            remaining[relative] = metadata
            continue
        if metadata.get("remove_if_pristine", True) is False:
            print(f"Keeping pre-existing file: {destination}")
            continue
        expected = metadata.get("sha256")
        if destination.is_symlink():
            print(f"Keeping symlink: {destination}")
            remaining[relative] = metadata
        elif not destination.exists():
            continue
        elif hash_matches(destination, expected):
            removals.append(Removal(destination, expected, relative))
        else:
            print(f"Keeping modified file: {destination}")
            remaining[relative] = metadata
    return removals, remaining


def run_project_uninstall(args: argparse.Namespace) -> int:
    target = resolve_target(args.target)
    manifest_file = manifest_path(target)
    manifest = read_manifest(manifest_file)
    removals, remaining = project_removals(target, manifest)
    agents_file = target / "AGENTS.md"
    has_agents_block = False
    if agents_file.is_file() and not agents_file.is_symlink():
        try:
            content = agents_file.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            content = ""
        has_agents_block = BEGIN in content and END in content and content.find(END) >= content.find(BEGIN)

    if not removals and not has_agents_block:
        print(f"No removable codesage-orchestrator files found in {target}.")
        return 0
    for removal in removals:
        print(f"  - {removal.label}")
    if has_agents_block:
        print(f"  - orchestration block in {agents_file.relative_to(target)}")
    if args.dry_run:
        print("Dry run: nothing was removed.")
        return 0
    count = len(removals) + int(has_agents_block)
    if interactive() and not args.yes and not confirm(f"Remove {count} codesage-orchestrator item(s)?", False):
        print("Cancelled. Nothing was removed.")
        return 1

    removed = 0
    for removal in removals:
        if hash_matches(removal.path, removal.expected_hash):
            removal.path.unlink()
            remove_empty_parents(removal.path, target)
            removed += 1
        else:
            remaining[str(removal.path.relative_to(target))] = manifest.get("files", {}).get(
                str(removal.path.relative_to(target)), {}
            )

    block_removed = False
    if has_agents_block:
        check_path_safe(target, agents_file)
        changed, file_removed = remove_agents_block(
            agents_file,
            bool(manifest.get("agents_md_created")),
        )
        block_removed = changed
        if file_removed:
            remove_empty_parents(agents_file, target)

    if manifest:
        if block_removed:
            remaining_agents = False
        else:
            remaining_agents = has_agents_block
        if remaining or remaining_agents:
            updated = {
                "version": 1,
                "scope": "project",
                "plan": manifest.get("plan", "pro"),
                "files": remaining,
            }
            for key in ("models", "roles"):
                if manifest.get(key):
                    updated[key] = manifest[key]
            if remaining_agents:
                updated["agents_md"] = True
                updated["agents_md_created"] = manifest.get("agents_md_created", False)
            write_manifest(manifest_file, updated, target)
        elif manifest_file.exists():
            check_path_safe(target, manifest_file)
            manifest_file.unlink()
            remove_empty_parents(manifest_file, target)

    print(f"Removed {removed + int(block_removed)} codesage-orchestrator item(s).")
    return 0


def global_stop(path: Path) -> Path:
    """The directory where empty-parent cleanup stops for a global file."""
    try:
        path.relative_to(Path.home() / ".agents")
    except ValueError:
        return codex_home()
    return Path.home()


def safe_global_file(path: Path) -> bool:
    if not path.is_absolute() or path.is_symlink():
        return False
    for root in (codex_home(), Path.home() / ".agents"):
        try:
            path.relative_to(root)
        except ValueError:
            continue
        return True
    return False


def legacy_global_removals() -> list[Removal]:
    removals: list[Removal] = []
    seen: set[Path] = set()
    home, codex_root = Path.home(), codex_home()
    for plan in PLANS:
        profile = HERE / "profiles" / plan
        for source_root, destination_root in (
            (profile / "codex" / "agents", codex_root / "agents"),
            (profile / "agents", home / ".agents"),
            (profile / "codex", codex_root),
        ):
            if not source_root.is_dir():
                continue
            for source in source_root.rglob("*"):
                if not source.is_file():
                    continue
                destination = destination_root / source.relative_to(source_root)
                if destination in seen or not safe_global_file(destination) or not destination.is_file():
                    continue
                try:
                    matches = destination.read_bytes() == source.read_bytes()
                except OSError:
                    continue
                if matches:
                    removals.append(Removal(destination, file_hash(source.read_bytes()), str(destination)))
                    seen.add(destination)
    return removals


def run_global_uninstall(args: argparse.Namespace) -> int:
    manifest_file = global_manifest_path()
    manifest = read_manifest(manifest_file)
    if manifest and manifest.get("scope") not in (None, "global"):
        raise SetupError("global uninstall found a project manifest")

    removals: list[Removal] = []
    remaining: dict[str, dict] = {}
    if manifest:
        for absolute, metadata in manifest.get("files", {}).items():
            if not isinstance(absolute, str) or not isinstance(metadata, dict):
                continue
            destination = Path(absolute)
            if metadata.get("remove_if_pristine", True) is False:
                print(f"Keeping pre-existing file: {destination}")
                continue
            if not safe_global_file(destination):
                remaining[absolute] = metadata
            elif destination.is_symlink():
                print(f"Keeping symlink: {destination}")
                remaining[absolute] = metadata
            elif not destination.exists():
                continue
            elif hash_matches(destination, metadata.get("sha256")):
                removals.append(Removal(destination, metadata.get("sha256"), absolute))
            else:
                print(f"Keeping modified file: {destination}")
                remaining[absolute] = metadata
    else:
        removals = legacy_global_removals()

    if not removals:
        print("No removable global codesage-orchestrator files found.")
        return 0
    for removal in removals:
        print(f"  - {removal.label}")
    if args.dry_run:
        print("Dry run: nothing was removed.")
        return 0
    if interactive() and not args.yes and not confirm(f"Remove {len(removals)} global file(s)?", False):
        print("Cancelled. Nothing was removed.")
        return 1

    removed = 0
    for removal in removals:
        if hash_matches(removal.path, removal.expected_hash):
            removal.path.unlink()
            remove_empty_parents(removal.path, global_stop(removal.path))
            removed += 1
        else:
            remaining[str(removal.path)] = manifest.get("files", {}).get(str(removal.path), {})
    if manifest:
        if remaining:
            updated = {"version": 1, "scope": "global", "plan": manifest.get("plan", "pro"), "files": remaining}
            for key in ("models", "roles"):
                if manifest.get(key):
                    updated[key] = manifest[key]
            write_manifest(manifest_file, updated, codex_home())
        elif manifest_file.exists():
            check_path_safe(codex_home(), manifest_file)
            manifest_file.unlink()
            remove_empty_parents(manifest_file, codex_home())
    print(f"Removed {removed} global file(s).")
    return 0


def run_bundle(args: argparse.Namespace) -> int:
    plan = args.plan or "pro"
    models = models_from_args(args, plan, None)
    roles = roles_from_args(args, None)
    skill_prefix = Path("agents") / "skills" / "sage-orchestrator"
    source = HERE / "profiles" / plan / skill_prefix
    output = Path(args.output or f"sage-orchestrator-{plan}.zip").expanduser()
    if output.exists() or output.is_symlink():
        if output.is_symlink():
            raise SetupError(f"refusing to replace symbolic link: {output}")
        if not output.is_file():
            raise SetupError(f"bundle output is not a regular file: {output}")
        if not args.overwrite:
            raise SetupError(f"bundle already exists: {output}; pass --overwrite to replace it")
    if args.dry_run:
        print(f"Would create {output} containing {source.relative_to(HERE)}/ ({describe(plan, models, roles)})")
        return 0
    files = {
        rel.relative_to(skill_prefix): data
        for rel, data in profile_files(plan, models, roles).items()
        if rel.parts[: len(skill_prefix.parts)] == skill_prefix.parts
    }
    if not files:
        raise SetupError(f"skill source is missing: {source}")
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        output.unlink()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for rel in sorted(files):
            archive.writestr((Path("sage-orchestrator") / rel).as_posix(), files[rel])
    print(f"Created {output} with the sage-orchestrator skill.")
    return 0


def doctor_checks(target: Path) -> list[tuple[str, str]]:
    """Return (status, message) pairs; status is ok, warn, or FAIL."""
    results: list[tuple[str, str]] = []
    ok = lambda msg: results.append(("ok", msg))  # noqa: E731
    warn = lambda msg: results.append(("warn", msg))  # noqa: E731
    fail = lambda msg: results.append(("FAIL", msg))  # noqa: E731
    have_toml = load_toml(HERE / "profiles" / "pro" / "codex" / "config.toml") is not None
    if not have_toml:
        warn("Python 3.11+ is needed to parse TOML; only file presence was checked")

    try:
        manifest = read_manifest(manifest_path(target))
    except SetupError as exc:
        fail(str(exc))
        manifest = {}
    custom = manifest.get("models")
    roles = manifest.get("roles") or {}

    config_path = target / ".codex" / "config.toml"
    if not config_path.is_file():
        fail(".codex/config.toml is missing")
    elif have_toml:
        try:
            config = load_toml(config_path)
        except Exception as exc:  # tomllib.TOMLDecodeError
            fail(f".codex/config.toml does not parse: {exc}")
        else:
            agents = config.get("agents", {})
            if agents.get("enabled") is True:
                ok(f"root model {config.get('model', '?')} / {config.get('model_reasoning_effort', '?')}, agents enabled")
            else:
                fail(".codex/config.toml: [agents] enabled is not true, so subagents cannot spawn")

    expected_sandbox = {role: "read-only" for role in READ_ONLY_ROLES}
    expected_sandbox.update({name: spec.get("sandbox") for name, spec in roles.items() if isinstance(spec, dict)})
    for role in (*ROLES, *roles):
        path = target / ".codex" / "agents" / f"{role}.toml"
        tag = " (custom)" if role in roles else ""
        if not path.is_file():
            fail(f".codex/agents/{role}.toml is missing{tag}")
            continue
        if not have_toml:
            continue
        try:
            spec = load_toml(path)
        except Exception as exc:
            fail(f".codex/agents/{role}.toml does not parse: {exc}")
            continue
        problems = []
        if spec.get("name") != role:
            problems.append(f"name is {spec.get('name')!r}")
        if not spec.get("model"):
            problems.append("no model pinned")
        if not spec.get("developer_instructions"):
            problems.append("no developer_instructions")
        want = expected_sandbox.get(role)
        if want == "read-only" and spec.get("sandbox_mode") != "read-only":
            problems.append(f"sandbox_mode is {spec.get('sandbox_mode')!r}, expected 'read-only'")
        if problems:
            fail(f"{role}{tag}: " + "; ".join(problems))
        else:
            ok(f"{role:<8} {spec['model']} / {spec.get('model_reasoning_effort', 'default')} ({spec.get('sandbox_mode')}){tag}")

    if (target / SKILL_REL).is_file():
        ok("sage-orchestrator skill installed")
    else:
        warn(f"{SKILL_REL} is missing; invoke-by-name ($sage-orchestrator) will not work")

    agents_md = target / "AGENTS.md"
    block = (HERE / "AGENTS.md").read_text(encoding="utf-8").strip("\n")
    agents_text = agents_md.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n") if agents_md.is_file() else ""
    if BEGIN not in agents_text:
        warn("AGENTS.md has no orchestration block")
    elif block not in agents_text:
        warn("AGENTS.md orchestration block is out of date")
    else:
        ok("AGENTS.md contains the orchestration block")

    plan = matching_plan(target, custom, roles) if (custom or roles) else None
    if plan:
        ok(f"installed files match {describe(plan, custom, roles)}")
    elif not (custom or roles) and (plan := matching_plan(target)):
        ok(f"installed files match the '{plan}' profile exactly")
    elif config_path.is_file():
        warn("installed files differ from every bundled profile (customized, or from an older release)")

    global_config = codex_home() / "config.toml"
    if have_toml and global_config.is_file():
        try:
            projects = load_toml(global_config).get("projects", {})
        except Exception:
            projects = {}
        trust = projects.get(str(target), {}).get("trust_level")
        if trust == "trusted":
            ok("project is trusted in Codex, so .codex/ will be loaded")
        else:
            warn("project is not marked trusted in Codex; project .codex/ config is ignored until you trust it")
    return results


def print_doctor(results: list[tuple[str, str]], target: Path) -> int:
    for status, message in results:
        print(f"[{status:>4}] {message}")
    failed = sum(1 for status, _ in results if status == "FAIL")
    print(f"\n{'FAILED' if failed else 'Healthy'}: {failed} failure(s), "
          f"{sum(1 for s, _ in results if s == 'warn')} warning(s) in {target}")
    return 1 if failed else 0


# Doctor findings that rewriting files cannot change.
UNFIXABLE = ("not marked trusted", "Python 3.11+ is needed")


def run_doctor(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="install.py doctor", description="Validate an installed project.")
    parser.add_argument("--target", default=".", help="project directory (default: current directory)")
    parser.add_argument("--fix", action="store_true", help="restore missing or outdated files from the recorded plan")
    parser.add_argument("--overwrite", action="store_true", help="with --fix: also replace files you edited")
    parser.add_argument("--dry-run", action="store_true", help="with --fix: show the repairs without writing")
    args = parser.parse_args(argv)
    if (args.overwrite or args.dry_run) and not args.fix:
        parser.error("--overwrite and --dry-run only apply with --fix")
    target = Path(args.target).expanduser().resolve()

    results = doctor_checks(target)
    status = print_doctor(results, target)
    if not args.fix:
        if any(s != "ok" and not any(text in m for text in UNFIXABLE) for s, m in results):
            print(f"Repair with: python3 {Path(__file__).name} doctor --target {target} --fix")
        return status

    installed = manifest_path(target).is_file() or (target / ".codex").is_dir() or (target / SKILL_REL).is_file()
    if not installed:
        print(f"\nNothing to fix: codesage-orchestrator is not installed in {target}. Install it first.")
        return status
    if all(s == "ok" or any(text in m for text in UNFIXABLE) for s, m in results):
        print("\nNothing that --fix can repair.")
        if any("not marked trusted" in m for _, m in results):
            print("Trust the project by opening it in Codex once and accepting the trust prompt.")
        return status
    print("\n--- fix " + "-" * 60)
    fix_args = argparse.Namespace(
        target=str(target), plan=None, only=None, yes=True, overwrite=args.overwrite, dry_run=args.dry_run,
        default_models=False, role=None, drop_role=None, **{flag: None for flag, _ in MODEL_SLOTS.values()},
    )
    run_project_install(fix_args, action="fix")
    if args.dry_run:
        return status
    print("\n--- after fix " + "-" * 54)
    results = doctor_checks(target)
    status = print_doctor(results, target)
    if any("not marked trusted" in message for _, message in results):
        print("Trust can't be fixed from here: open the project in Codex once and accept the trust prompt.")
    if any("differ from every bundled profile" in message for _, message in results) and not args.overwrite:
        print("Some files still differ because you edited them. Add --overwrite to replace them.")
    return status


# --------------------------------------------------------------------------- main


def add_model_options(parser: argparse.ArgumentParser, persistent: bool = True) -> None:
    group = parser.add_argument_group(
        "models",
        "Override the plan's models. MODEL is a full name (gpt-6-sol) or a family (sol, luna, astra), "
        "which picks the newest version; add :EFFORT to set reasoning effort. See: install.py models",
    )
    for slot, (flag, blurb) in MODEL_SLOTS.items():
        group.add_argument(f"--{flag}", metavar="MODEL[:EFFORT]", help=blurb)
    if persistent:
        group.add_argument(
            "--default-models",
            action="store_true",
            help="drop model choices saved by an earlier install and use the plan's models",
        )


def add_role_options(parser: argparse.ArgumentParser, persistent: bool = True) -> None:
    group = parser.add_argument_group(
        "custom roles",
        "Add your own subagent roles next to scout, builder, verifier, scholar, and critic. "
        "A role file is Markdown: front matter (description, sandbox, model, blurb, use) and then the prompt. "
        "See guides/custom-roles.md",
    )
    group.add_argument("--role", action="append", metavar="FILE", help="add or replace a custom role (repeatable)")
    if persistent:
        group.add_argument("--drop-role", action="append", metavar="NAME", help="remove a saved custom role (repeatable)")


def pick_models(args: argparse.Namespace, plan: str, saved: dict | None, action: str) -> dict:
    models = models_from_args(args, plan, saved)
    flags_given = any(getattr(args, flag, None) for flag, _ in MODEL_SLOTS.values())
    if interactive() and not args.yes and not flags_given and action != "update":
        if confirm("Choose the orchestrator and subagent models yourself?", False):
            models = choose_models(plan, models)
    return models


def run_models(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="install.py models", description="List models you can assign to each slot.")
    parser.parse_args(argv)
    catalog, source = available_models()
    print(f"Models ({source}):\n")
    for slug, (efforts, default) in catalog.items():
        print(f"  {slug:<16} default {default:<7} efforts: {', '.join(efforts)}")
    print("\nPlan defaults (orchestrator / workers / critic):\n")
    for plan in PLANS:
        models = effective_models(plan, {})
        print(f"  {plan:<5} " + "  /  ".join(f"{m}:{e}" for m, e in models.values()))
    print("\nExample: python3 install.py --target ../app --plan plus --orchestrator sol --workers luna:low --yes")
    return 0


def add_project_options(parser: argparse.ArgumentParser, include_only: bool = True) -> None:
    parser.add_argument("--target", help="existing project directory")
    parser.add_argument("--plan", choices=list(PLANS), help="profile to install (default: pro)")
    if include_only:
        parser.add_argument("--only", metavar="LIST", help=f"comma-separated components: {', '.join(COMPONENTS)}")
    parser.add_argument("--yes", "-y", action="store_true", help="no prompts; never overwrites changed files")
    parser.add_argument("--overwrite", action="store_true", help="replace existing files that differ")
    parser.add_argument("--dry-run", action="store_true", help="show the changes without writing")
    add_model_options(parser)
    add_role_options(parser)


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["doctor"]:
            return run_doctor(argv[1:])
        if argv[:1] == ["models"]:
            return run_models(argv[1:])
        if argv[:1] == ["global"]:
            parser = argparse.ArgumentParser(
                prog="install.py global",
                description="Install the selected plan into your global Codex configuration.",
            )
            parser.add_argument("--plan", choices=list(PLANS), help="profile to install (default: pro)")
            parser.add_argument("--yes", "-y", action="store_true", help="no prompts")
            parser.add_argument("--overwrite", action="store_true", help="replace changed role and skill files")
            parser.add_argument("--dry-run", action="store_true", help="show the changes without writing")
            add_model_options(parser)
            add_role_options(parser)
            return run_global_install(parser.parse_args(argv[1:]))
        if argv[:1] == ["update"]:
            parser = argparse.ArgumentParser(prog="install.py update", description="Update a project or global installation safely.")
            add_project_options(parser)
            parser.add_argument("--global", dest="global_scope", action="store_true", help="update the global installation")
            args = parser.parse_args(argv[1:])
            if args.global_scope:
                return run_global_install(args, action="update")
            return run_project_install(args, action="update")
        if argv[:1] == ["uninstall"]:
            parser = argparse.ArgumentParser(prog="install.py uninstall", description="Remove a project or global installation safely.")
            parser.add_argument("--target", help="existing project directory")
            parser.add_argument("--global", dest="global_scope", action="store_true", help="remove the global installation")
            parser.add_argument("--yes", "-y", action="store_true", help="no prompts")
            parser.add_argument("--dry-run", action="store_true", help="show what would be removed")
            args = parser.parse_args(argv[1:])
            if args.global_scope:
                return run_global_uninstall(args)
            return run_project_uninstall(args)
        if argv[:1] == ["bundle"]:
            parser = argparse.ArgumentParser(prog="install.py bundle", description="Create a shareable skill ZIP bundle.")
            parser.add_argument("--plan", choices=list(PLANS), default="pro", help="profile whose skill to bundle")
            parser.add_argument("--output", help="output ZIP path (default: sage-orchestrator-<plan>.zip)")
            parser.add_argument("--overwrite", action="store_true", help="replace an existing ZIP")
            parser.add_argument("--dry-run", action="store_true", help="show what would be bundled")
            add_model_options(parser, persistent=False)
            add_role_options(parser, persistent=False)
            return run_bundle(parser.parse_args(argv[1:]))
        parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
        add_project_options(parser)
        return run_project_install(parser.parse_args(argv))
    except SetupError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
