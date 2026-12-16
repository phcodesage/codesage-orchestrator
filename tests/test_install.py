import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

try:
    import tomllib  # noqa: F401
    HAVE_TOML = True
except ImportError:  # Python < 3.11: doctor only checks file presence
    HAVE_TOML = False

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "install.py"


def run(*args, stdin="", env=None):
    return subprocess.run(
        [sys.executable, str(INSTALLER), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
    )


class InstallTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.target = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def install(self, *extra):
        result = run("--target", str(self.target), "--yes", *extra)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_fresh_install_writes_all_components(self):
        self.install("--plan", "plus")
        self.assertEqual(
            (self.target / ".codex" / "config.toml").read_bytes(),
            (ROOT / "profiles" / "plus" / "codex" / "config.toml").read_bytes(),
        )
        for role in ("scout", "builder", "verifier", "scholar", "critic"):
            self.assertTrue((self.target / ".codex" / "agents" / f"{role}.toml").is_file())
        self.assertTrue((self.target / ".agents" / "skills" / "sage-orchestrator" / "SKILL.md").is_file())
        self.assertIn("codesage-orchestrator:begin", (self.target / "AGENTS.md").read_text())
        manifest = json.loads((self.target / ".codesage-orchestrator" / "manifest.json").read_text())
        self.assertEqual(manifest["plan"], "plus")
        self.assertIn(str(Path(".codex/config.toml")), manifest["files"])

    def test_reinstall_is_a_no_op(self):
        self.install()
        self.assertIn("Already up to date", self.install().stdout)

    def test_dry_run_writes_nothing(self):
        result = self.install("--dry-run")
        self.assertIn("+ .codex", result.stdout.replace(os.sep, "/"))
        self.assertEqual(list(self.target.iterdir()), [])

    def test_only_limits_components(self):
        self.install("--only", "skill")
        self.assertTrue((self.target / ".agents").is_dir())
        self.assertTrue((self.target / ".codesage-orchestrator" / "manifest.json").is_file())
        self.assertFalse((self.target / ".codex").exists())

    def test_changed_files_are_kept_unless_overwrite(self):
        self.install()
        config = self.target / ".codex" / "config.toml"
        config.write_text("# my edits\n")
        self.assertIn("Keeping 1 existing file", self.install().stdout)
        self.assertEqual(config.read_text(), "# my edits\n")
        self.install("--overwrite")
        self.assertEqual(config.read_bytes(), (ROOT / "profiles" / "pro" / "codex" / "config.toml").read_bytes())

    def test_agents_md_is_appended_then_updated_in_place(self):
        agents_md = self.target / "AGENTS.md"
        agents_md.write_text("# My project\n\nKeep tests green.\n")
        self.install()
        first = agents_md.read_text()
        self.assertTrue(first.startswith("# My project\n\nKeep tests green.\n\n<!-- codesage"))

        # Simulate an older block and make sure it is replaced, not duplicated.
        agents_md.write_text(first.replace("For non-trivial", "OLD TEXT. For non-trivial") + "\nFooter\n")
        self.install()
        second = agents_md.read_text()
        self.assertEqual(second.count("codesage-orchestrator:begin"), 1)
        self.assertNotIn("OLD TEXT", second)
        self.assertTrue(second.endswith("\nFooter\n"))

    def test_crlf_agents_md_keeps_line_endings(self):
        agents_md = self.target / "AGENTS.md"
        agents_md.write_bytes(b"# Windows project\r\n")
        self.install()
        data = agents_md.read_bytes()
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))

    @unittest.skipIf(os.name == "nt", "symlinks need extra privileges on Windows")
    def test_refuses_to_write_through_symlinks(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        (self.target / ".codex").symlink_to(outside.name, target_is_directory=True)
        result = run("--target", str(self.target), "--yes")
        self.assertEqual(result.returncode, 1)
        self.assertIn("symbolic link", result.stderr)
        self.assertEqual(list(Path(outside.name).iterdir()), [])

    def test_rejects_setup_repo_and_missing_target(self):
        self.assertIn("different directory", run("--target", str(ROOT), "--yes").stderr)
        self.assertIn("existing directory", run("--target", str(self.target / "nope"), "--yes").stderr)
        self.assertIn("--target is required", run("--yes").stderr)

    def test_doctor_reports_healthy_install_and_catches_problems(self):
        env = dict(os.environ, CODEX_HOME=str(self.target / "codex-home"))
        doctor = lambda: subprocess.run(  # noqa: E731
            [sys.executable, str(INSTALLER), "doctor", "--target", str(self.target)],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(doctor().returncode, 1)

        self.install("--plan", "pro")
        result = doctor()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("match the 'pro' profile", result.stdout)

        (self.target / ".codex" / "agents" / "critic.toml").unlink()
        result = doctor()
        self.assertEqual(result.returncode, 1)
        self.assertIn("critic.toml is missing", result.stdout)

    def test_update_uses_recorded_plan_and_preserves_edits(self):
        self.install("--plan", "plus")
        skill = self.target / ".agents" / "skills" / "sage-orchestrator" / "SKILL.md"
        skill.write_text(skill.read_text() + "\n# local note\n")
        result = run("update", "--target", str(self.target), "--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Keeping 1 existing file", result.stdout)
        self.assertIn("# local note", skill.read_text())

    def test_uninstall_removes_pristine_install(self):
        self.install("--plan", "plus")
        result = run("uninstall", "--target", str(self.target), "--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(self.target.iterdir()), [])

    def test_uninstall_preserves_modified_files(self):
        self.install()
        config = self.target / ".codex" / "config.toml"
        config.write_text(config.read_text() + "\n# local setting\n")
        result = run("uninstall", "--target", str(self.target), "--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(config.is_file())
        self.assertIn("local setting", config.read_text())
        self.assertFalse((self.target / ".agents").exists())
        self.assertTrue((self.target / ".codesage-orchestrator" / "manifest.json").is_file())

    def test_uninstall_preserves_preexisting_project_config(self):
        codex = self.target / ".codex"
        codex.mkdir()
        config = codex / "config.toml"
        config.write_text((ROOT / "profiles" / "pro" / "codex" / "config.toml").read_text())
        self.install("--overwrite")
        result = run("uninstall", "--target", str(self.target), "--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(config.is_file())
        self.assertEqual(config.read_text(), (ROOT / "profiles" / "pro" / "codex" / "config.toml").read_text())

    def test_global_install_merges_config_and_uninstall_preserves_it(self):
        home = Path(self._tmp.name) / "home"
        codex_home = home / ".codex"
        codex_home.mkdir(parents=True)
        config = codex_home / "config.toml"
        config.write_text(
            'model = "old-model"\n'
            "custom_flag = true\n\n"
            "[agents]\n"
            "enabled = false\n"
        )
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), CODEX_HOME=str(codex_home))
        result = run("global", "--plan", "lite", "--yes", env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        merged = config.read_text()
        self.assertIn('model = "gpt-5.6-luna"', merged)
        self.assertIn("custom_flag = true", merged)
        self.assertIn("enabled = true", merged)
        self.assertTrue((codex_home / "agents" / "scout.toml").is_file())
        self.assertTrue((home / ".agents" / "skills" / "sage-orchestrator" / "SKILL.md").is_file())
        self.assertTrue((codex_home / "codesage-orchestrator" / "manifest.json").is_file())
        result = run("update", "--global", "--yes", env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Already up to date", result.stdout)

        result = run("uninstall", "--global", "--yes", env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(config.is_file())
        self.assertIn("custom_flag = true", config.read_text())
        self.assertFalse((codex_home / "agents").exists())
        self.assertFalse((home / ".agents").exists())

    def test_bundle_contains_skill_directory(self):
        output = self.target / "sage-orchestrator-plus.zip"
        result = run("bundle", "--plan", "plus", "--output", str(output))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with zipfile.ZipFile(output) as archive:
            self.assertEqual(archive.namelist(), ["sage-orchestrator/SKILL.md"])


class ModelSelectionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.target = base / "app"
        self.target.mkdir()
        codex_home = base / "codex-home"
        codex_home.mkdir()
        levels = lambda *names: [{"effort": name} for name in names]  # noqa: E731
        cache = {
            "models": [
                {"slug": "gpt-6-sol", "default_reasoning_level": "medium",
                 "supported_reasoning_levels": levels("low", "medium", "high", "ultra")},
                {"slug": "gpt-6-luna", "default_reasoning_level": "medium",
                 "supported_reasoning_levels": levels("low", "medium", "max")},
                {"slug": "gpt-5.6-sol", "default_reasoning_level": "low",
                 "supported_reasoning_levels": levels("low", "medium")},
                {"slug": "gpt-5.6-luna", "default_reasoning_level": "medium",
                 "supported_reasoning_levels": levels("low", "medium", "max")},
                {"slug": "gpt-6-astra", "default_reasoning_level": "low",
                 "supported_reasoning_levels": levels("low", "medium")},
                {"slug": "gpt-hidden", "visibility": "hide", "supported_reasoning_levels": levels("low")},
            ]
        }
        (codex_home / "models_cache.json").write_text(json.dumps(cache))
        self.env = dict(os.environ, CODEX_HOME=str(codex_home))

    def run_ok(self, *args):
        result = run(*args, env=self.env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def model_of(self, rel):
        text = (self.target / rel).read_text()
        return [line for line in text.splitlines() if line.startswith("model")]

    def test_family_names_resolve_to_newest_and_use_model_default_effort(self):
        result = self.run_ok("--target", str(self.target), "--plan", "plus",
                             "--orchestrator", "sol", "--workers", "luna:low", "--yes")
        self.assertIn("sol -> gpt-6-sol", result.stdout)
        self.assertEqual(self.model_of(".codex/config.toml"),
                         ['model = "gpt-6-sol"', 'model_reasoning_effort = "medium"'])
        self.assertEqual(self.model_of(".codex/agents/builder.toml"),
                         ['model = "gpt-6-luna"', 'model_reasoning_effort = "low"'])
        # Critic keeps the plan's choice when not overridden.
        self.assertEqual(self.model_of(".codex/agents/critic.toml"),
                         ['model = "gpt-6-astra"', 'model_reasoning_effort = "low"'])
        config = (self.target / ".codex" / "config.toml").read_text()
        self.assertIn('default_subagent_model = "gpt-6-luna"', config)
        skill = (self.target / ".agents" / "skills" / "sage-orchestrator" / "SKILL.md").read_text()
        self.assertIn("gpt-6-sol", skill)
        manifest = json.loads((self.target / ".codesage-orchestrator" / "manifest.json").read_text())
        self.assertEqual(manifest["models"], {"root": ["gpt-6-sol", "medium"], "workers": ["gpt-6-luna", "low"]})

    def test_update_reuses_saved_models_until_reset(self):
        self.run_ok("--target", str(self.target), "--plan", "lite", "--orchestrator", "gpt-5.6-sol", "--yes")
        self.assertIn("Already up to date", self.run_ok("update", "--target", str(self.target), "--yes").stdout)
        doctor = self.run_ok("doctor", "--target", str(self.target))
        self.assertIn("lite with custom models", doctor.stdout)
        self.run_ok("update", "--target", str(self.target), "--default-models", "--overwrite", "--yes")
        self.assertEqual(
            (self.target / ".codex" / "config.toml").read_bytes(),
            (ROOT / "profiles" / "lite" / "codex" / "config.toml").read_bytes(),
        )
        manifest = json.loads((self.target / ".codesage-orchestrator" / "manifest.json").read_text())
        self.assertNotIn("models", manifest)

    def test_choosing_plan_models_explicitly_matches_bundled_profile(self):
        self.run_ok("--target", str(self.target), "--plan", "plus", "--workers", "gpt-5.6-luna:medium", "--yes")
        self.assertEqual(
            (self.target / ".codex" / "config.toml").read_bytes(),
            (ROOT / "profiles" / "plus" / "codex" / "config.toml").read_bytes(),
        )

    def test_rejects_unsupported_effort_and_unknown_family(self):
        result = run("--target", str(self.target), "--orchestrator", "sol:max", "--yes", env=self.env)
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not support reasoning effort 'max'", result.stderr)
        result = run("--target", str(self.target), "--workers", "nova", "--yes", env=self.env)
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown model 'nova'", result.stderr)
        self.assertEqual(list(self.target.iterdir()), [])

    def test_models_command_lists_cache_without_hidden_models(self):
        result = self.run_ok("models")
        self.assertIn("gpt-6-sol", result.stdout)
        self.assertNotIn("gpt-hidden", result.stdout)

    def test_bundle_applies_model_overrides(self):
        output = self.target / "skill.zip"
        self.run_ok("bundle", "--plan", "lite", "--orchestrator", "sol", "--output", str(output))
        with zipfile.ZipFile(output) as archive:
            self.assertIn("gpt-6-sol", archive.read("sage-orchestrator/SKILL.md").decode())


DOCS_ROLE = """---
description: Writes and updates user-facing documentation for a finished change.
sandbox: workspace-write
model: critic
blurb: documentation
use: README and guide updates after a change lands
---
You are docs, a documentation subagent.

Edit only the documentation files named in your contract.
"""


class CustomRoleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.target = base / "app"
        self.target.mkdir()
        self.role = base / "docs.md"
        self.role.write_text(DOCS_ROLE)
        self.env = dict(os.environ, CODEX_HOME=str(base / "codex-home"))

    def run_ok(self, *args):
        result = run(*args, env=self.env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def manifest(self):
        return json.loads((self.target / ".codesage-orchestrator" / "manifest.json").read_text())

    def test_role_is_rendered_saved_and_doctored(self):
        self.run_ok("--target", str(self.target), "--plan", "plus", "--role", str(self.role), "--yes")
        role = (self.target / ".codex" / "agents" / "docs.toml").read_text()
        self.assertIn('name = "docs"', role)
        self.assertIn('model = "gpt-6-astra"', role)  # follows the plan's critic slot
        self.assertIn('sandbox_mode = "workspace-write"', role)
        self.assertIn("You are docs, a documentation subagent.", role)
        skill = (self.target / ".agents" / "skills" / "sage-orchestrator" / "SKILL.md").read_text()
        self.assertRegex(skill, r"\ndocs\s+gpt-6-astra\s+low\s+documentation")
        self.assertIn("| `docs` | workspace-write | README and guide updates after a change lands |", skill)
        self.assertEqual(self.manifest()["roles"]["docs"]["model"], "critic")

        doctor = self.run_ok("doctor", "--target", str(self.target))
        if HAVE_TOML:
            self.assertIn("(custom)", doctor.stdout)
        self.assertIn("custom roles: docs", doctor.stdout)
        # The saved role survives an update without --role.
        self.assertIn("Already up to date", self.run_ok("update", "--target", str(self.target), "--yes").stdout)

    def test_role_follows_slot_when_models_change(self):
        self.run_ok("--target", str(self.target), "--plan", "plus", "--role", str(self.role), "--yes")
        self.run_ok("update", "--target", str(self.target), "--critic", "gpt-5.6-luna:low", "--yes")
        self.assertIn('model = "gpt-5.6-luna"', (self.target / ".codex" / "agents" / "docs.toml").read_text())

    def test_drop_role_removes_files_and_refreshes_skill(self):
        self.run_ok("--target", str(self.target), "--plan", "plus", "--role", str(self.role), "--yes")
        result = self.run_ok("update", "--target", str(self.target), "--drop-role", "docs", "--yes")
        self.assertIn("removed 1", result.stdout)
        self.assertFalse((self.target / ".codex" / "agents" / "docs.toml").exists())
        self.assertNotIn("roles", self.manifest())
        self.assertIn("match the 'plus' profile exactly", self.run_ok("doctor", "--target", str(self.target)).stdout)

    def test_drop_role_keeps_edited_role_file(self):
        self.run_ok("--target", str(self.target), "--role", str(self.role), "--yes")
        docs = self.target / ".codex" / "agents" / "docs.toml"
        docs.write_text(docs.read_text() + "# mine\n")
        self.run_ok("update", "--target", str(self.target), "--drop-role", "docs", "--yes")
        self.assertIn("# mine", docs.read_text())

    def test_uninstall_removes_custom_role(self):
        self.run_ok("--target", str(self.target), "--role", str(self.role), "--yes")
        self.run_ok("uninstall", "--target", str(self.target), "--yes")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_invalid_roles_are_rejected_before_writing(self):
        cases = {
            "scout.md": ("---\ndescription: x\n---\nprompt\n", "built-in role"),
            "nodesc.md": ("---\nsandbox: read-only\n---\nprompt\n", "'description' is required"),
            "danger.md": ("---\ndescription: x\nsandbox: danger-full-access\n---\nprompt\n", "sandbox must be"),
            "empty.md": ("---\ndescription: x\n---\n\n", "prompt (text after the front matter) is empty"),
            "Bad Name.md": ("---\ndescription: x\n---\nprompt\n", "must be lowercase"),
            "typo.md": ("---\ndescripton: x\n---\nprompt\n", "expected one of"),
            "quotes.md": ('---\ndescription: x\n---\nuse """ here\n', 'must not contain """'),
        }
        for name, (text, message) in cases.items():
            with self.subTest(name):
                path = Path(self._tmp.name) / name
                path.write_text(text)
                result = run("--target", str(self.target), "--role", str(path), "--yes", env=self.env)
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
        self.assertEqual(list(self.target.iterdir()), [])
        result = run("--target", str(self.target), "--drop-role", "ghost", "--yes", env=self.env)
        self.assertIn("no custom role named 'ghost'", result.stderr)

    def test_explicit_model_and_bundle(self):
        role = Path(self._tmp.name) / "migrator.md"
        role.write_text("---\ndescription: Runs schema migrations.\nmodel: gpt-5.6-luna:max\n---\nYou are migrator.\n")
        self.run_ok("--target", str(self.target), "--role", str(role), "--yes")
        text = (self.target / ".codex" / "agents" / "migrator.toml").read_text()
        self.assertIn('model_reasoning_effort = "max"', text)
        self.assertIn('sandbox_mode = "read-only"', text)  # the safe default
        output = Path(self._tmp.name) / "skill.zip"
        self.run_ok("bundle", "--plan", "lite", "--role", str(role), "--output", str(output))
        with zipfile.ZipFile(output) as archive:
            self.assertIn("| `migrator` | read-only |", archive.read("sage-orchestrator/SKILL.md").decode())


class DoctorFixTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.target = Path(self._tmp.name) / "app"
        self.target.mkdir()
        self.env = dict(os.environ, CODEX_HOME=str(Path(self._tmp.name) / "codex-home"))

    def doctor(self, *extra):
        return run("doctor", "--target", str(self.target), *extra, env=self.env)

    def break_install(self):
        result = run("--target", str(self.target), "--plan", "lite", "--yes", env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        (self.target / ".codex" / "agents" / "critic.toml").unlink()
        agents_md = self.target / "AGENTS.md"
        agents_md.write_text(agents_md.read_text().replace("For non-trivial", "OLD. For non-trivial"))
        scout = self.target / ".codex" / "agents" / "scout.toml"
        scout.write_text(scout.read_text().replace('"read-only"', '"workspace-write"'))

    def test_doctor_suggests_fix_and_flags_stale_agents_block(self):
        self.break_install()
        result = self.doctor()
        self.assertEqual(result.returncode, 1)
        self.assertIn("orchestration block is out of date", result.stdout)
        self.assertIn("--fix", result.stdout)

    def test_fix_dry_run_writes_nothing(self):
        self.break_install()
        result = self.doctor("--fix", "--dry-run")
        self.assertIn("+ .codex/agents/critic.toml", result.stdout.replace(os.sep, "/"))
        self.assertIn("Dry run", result.stdout)
        self.assertFalse((self.target / ".codex" / "agents" / "critic.toml").exists())

    def test_fix_restores_managed_files_and_keeps_edits(self):
        self.break_install()
        result = self.doctor("--fix")
        if HAVE_TOML:
            self.assertEqual(result.returncode, 1, result.stdout)  # the edited scout still fails
        self.assertTrue((self.target / ".codex" / "agents" / "critic.toml").is_file())
        self.assertNotIn("OLD.", (self.target / "AGENTS.md").read_text())
        self.assertIn("Add --overwrite", result.stdout)

        result = self.doctor("--fix", "--overwrite")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(
            (self.target / ".codex" / "agents" / "scout.toml").read_bytes(),
            (ROOT / "profiles" / "lite" / "codex" / "agents" / "scout.toml").read_bytes(),
        )

    def test_fix_refuses_empty_directory(self):
        result = self.doctor("--fix")
        self.assertIn("Nothing to fix", result.stdout)
        self.assertEqual(list(self.target.iterdir()), [])

    def test_fix_only_flags_need_fix(self):
        result = self.doctor("--overwrite")
        self.assertEqual(result.returncode, 2)
        self.assertIn("only apply with --fix", result.stderr)


class PristineRefreshTests(unittest.TestCase):
    def test_update_refreshes_unedited_files_without_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            self.assertEqual(run("--target", tmp, "--plan", "lite", "--yes").returncode, 0)
            # Switching plans changes every role file, but none were edited, so no --overwrite is needed.
            result = run("update", "--target", tmp, "--plan", "plus", "--yes")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("unedited installer output and will be refreshed", result.stdout)
            self.assertNotIn("Keeping", result.stdout)
            self.assertEqual(
                (target / ".codex" / "config.toml").read_bytes(),
                (ROOT / "profiles" / "plus" / "codex" / "config.toml").read_bytes(),
            )
            self.assertIn("Already up to date", run("update", "--target", tmp, "--yes").stdout)


if __name__ == "__main__":
    unittest.main()
