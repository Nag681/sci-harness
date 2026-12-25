#!/usr/bin/env python3
"""Tests for install.py. Each test uses a throwaway HOME and a PATH with stub agent executables."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
INSTALL = HERE.parent / "install.py"
PY = sys.executable
NAME = "sci"
WINDOWS = os.name == "nt"
MARK = ".sci-install.json"


def isolated_env(home, path_dirs):
    """Environment with a throwaway home and only the given PATH entries, so real agents stay invisible."""
    env = {"HOME": str(home), "USERPROFILE": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
    if WINDOWS:
        for k in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP"):
            if os.environ.get(k):
                env[k] = os.environ[k]
        path_dirs = list(path_dirs) + [os.path.dirname(PY),
                                       os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32")]
    else:
        path_dirs = list(path_dirs) + ["/usr/bin", "/bin"]
    env["PATH"] = os.pathsep.join(str(d) for d in path_dirs)
    return env


class Home(object):
    def __init__(self, testcase, agents=("claude", "codex", "gemini", "agy")):
        self.root = Path(tempfile.mkdtemp(prefix="sci-install-"))
        testcase.addCleanup(shutil.rmtree, str(self.root), True)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for a in agents:
            if WINDOWS:
                (self.bin / (a + ".cmd")).write_text("@exit /b 0\r\n")
            else:
                stub = self.bin / a
                stub.write_text("#!/bin/sh\nexit 0\n")
                stub.chmod(0o755)
        self.home = self.root / "home"
        self.home.mkdir()

    def run(self, *args, script=INSTALL):
        p = subprocess.run([PY, str(script)] + list(args), env=isolated_env(self.home, [self.bin]),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                           timeout=120)
        if p.returncode != 0:
            raise AssertionError("install.py %s exited %d:\n%s" % (" ".join(args), p.returncode, p.stdout))
        return p.stdout

    def p(self, rel):
        return self.home / rel

    def json(self, rel):
        return json.loads(self.p(rel).read_text(encoding="utf-8"))

    def write_json(self, rel, data):
        self.p(rel).parent.mkdir(parents=True, exist_ok=True)
        self.p(rel).write_text(json.dumps(data, indent=2), encoding="utf-8")

    def assert_provides(self, testcase, rel):
        """rel holds the skill: a link to the installed copy, or (Windows without symlink rights) a marked copy."""
        dst, installed = self.p(rel), self.p(".local/share/agent-skills/" + NAME)
        if os.path.islink(str(dst)):
            testcase.assertEqual(os.path.realpath(str(dst)), os.path.realpath(str(installed)), rel)
        else:
            testcase.assertTrue(WINDOWS, "%s should be a symlink" % rel)
            testcase.assertTrue((dst / MARK).is_file(), rel)
        testcase.assertTrue((dst / "SKILL.md").is_file(), rel)


def our_commands(events):
    cmds = []
    for groups in events.values():
        for g in groups:
            for h in g.get("hooks", [g]):
                if "sci_hook.py" in h.get("command", ""):
                    cmds.append(h["command"])
    return cmds


class TestInstall(unittest.TestCase):
    def test_install_links_every_detected_agent_without_config_edits(self):
        h = Home(self)
        out = h.run()
        installed = h.p(".local/share/agent-skills/" + NAME)
        self.assertTrue((installed / "SKILL.md").is_file())
        self.assertTrue((installed / "scripts" / "sci.py").is_file())
        self.assertTrue((installed / MARK).is_file())
        for repo_only in ("tests", "docs", "install.sh", "install.ps1", ".github", ".gitattributes"):
            self.assertFalse((installed / repo_only).exists(), repo_only)
        for rel in (".claude/skills/" + NAME, ".agents/skills/" + NAME):
            h.assert_provides(self, rel)
        plugin = h.p(".gemini/config/plugins/" + NAME)
        self.assertEqual(json.loads((plugin / "plugin.json").read_text(encoding="utf-8"))["version"], "3.5.1")
        self.assertTrue((plugin / "skills" / NAME / "SKILL.md").is_file())
        self.assertFalse((plugin / "hooks.json").exists())
        self.assertFalse(h.p(".claude/settings.json").exists())
        self.assertFalse(h.p(".gemini/settings.json").exists())
        self.assertIn("--hooks", out)
        again = h.run()  # idempotent
        if os.path.islink(str(h.p(".claude/skills/" + NAME))):
            self.assertIn("already linked", again)
        h.assert_provides(self, ".claude/skills/" + NAME)
        self.assertFalse(h.p(".local/share/agent-skills/backups").exists())  # nothing of ours is backed up

    def test_only_and_dry_run(self):
        h = Home(self)
        out = h.run("--dry-run")
        self.assertIn("[dry-run]", out)
        self.assertEqual(list(h.home.iterdir()), [])
        h.run("--only", "claude")
        self.assertTrue(h.p(".claude/skills/" + NAME).exists())
        self.assertFalse(h.p(".agents/skills/" + NAME).exists())
        self.assertFalse(h.p(".gemini/config/plugins/" + NAME).exists())

    @unittest.skipIf(WINDOWS, "POSIX permissions and links")
    def test_settings_keep_their_permissions_and_links(self):
        h = Home(self, agents=("claude",))
        settings = h.p(".claude/settings.json")
        h.write_json(".claude/settings.json", {"env": {"API_TOKEN": "t"}})
        settings.chmod(0o600)
        h.run("--hooks")
        files = [settings] + list(h.p(".claude").glob("settings.json.bak-sci-*"))
        self.assertEqual([oct(f.stat().st_mode & 0o777) for f in files], ["0o600"] * 2)
        dotfile = h.root / "dotfiles-settings.json"
        dotfile.write_text('{"model": "haiku"}')
        settings.unlink()
        settings.symlink_to(dotfile)
        h.run("--hooks")
        self.assertTrue(settings.is_symlink())
        self.assertEqual(len(our_commands(json.loads(dotfile.read_text())["hooks"])), 4)
        h.run("--remove-hooks")
        self.assertTrue(settings.is_symlink())
        self.assertEqual(json.loads(dotfile.read_text()), {"model": "haiku"})

    def test_hooks_merge_with_user_hooks_and_uninstall_removes_only_ours(self):
        h = Home(self)
        user_hook = {"matcher": "Edit", "hooks": [{"type": "command", "command": "echo mine"}]}
        h.write_json(".claude/settings.json", {"model": "haiku", "hooks": {"PreToolUse": [user_hook]}})
        theirs = {"hooks": [{"command": "bash notify.sh session", "timeout": 10, "type": "command"}]}
        h.write_json(".codex/hooks.json", {"hooks": {"SessionStart": [theirs]}})
        h.p(".codex/config.toml").write_text("[features]\nhooks = true\n")
        h.run("--hooks")
        claude = h.json(".claude/settings.json")
        self.assertEqual(claude["model"], "haiku")
        self.assertIn(user_hook, claude["hooks"]["PreToolUse"])
        self.assertEqual(len(our_commands(claude["hooks"])), 4)
        self.assertEqual([g.get("matcher") for g in claude["hooks"]["PreToolUse"]], ["Edit", "Bash"])
        self.assertTrue(list(h.p(".claude").glob("settings.json.bak-sci-*")))
        codex = h.json(".codex/hooks.json")
        self.assertIn(theirs, codex["hooks"]["SessionStart"])
        self.assertEqual(len(our_commands(codex["hooks"])), 4)
        gemini = h.json(".gemini/settings.json")
        self.assertEqual(sorted(gemini["hooks"]), ["AfterAgent", "BeforeAgent", "BeforeTool", "SessionStart"])
        agy = h.json(".gemini/config/plugins/%s/hooks.json" % NAME)
        self.assertEqual(sorted(agy["sci-harness"]), ["PreInvocation", "PreToolUse", "SessionStart", "Stop"])
        h.run("--hooks")  # idempotent: no duplicates
        self.assertEqual(len(our_commands(h.json(".claude/settings.json")["hooks"])), 4)
        h.run()  # plain re-install keeps the hooks
        self.assertTrue(h.p(".gemini/config/plugins/%s/hooks.json" % NAME).exists())
        self.assertEqual(len(our_commands(h.json(".gemini/settings.json")["hooks"])), 4)
        self.assertIn("on (4 handlers)", h.run("--status"))
        h.run("--uninstall")
        claude = h.json(".claude/settings.json")
        self.assertEqual(claude, {"model": "haiku", "hooks": {"PreToolUse": [user_hook]}})
        self.assertEqual(h.json(".codex/hooks.json"), {"hooks": {"SessionStart": [theirs]}})
        self.assertNotIn("hooks", h.json(".gemini/settings.json"))
        for rel in (".claude/skills/" + NAME, ".agents/skills/" + NAME, ".gemini/config/plugins/" + NAME,
                    ".local/share/agent-skills/" + NAME):
            self.assertFalse(os.path.lexists(str(h.p(rel))), rel)

    def test_opencode_and_pi_hooks_are_a_file_that_imports_the_installed_copy(self):
        self.plugin_file("opencode", ".config/opencode/plugins/%s.js" % NAME, "opencode_plugin.mjs")
        self.plugin_file("pi", ".pi/agent/extensions/%s.js" % NAME, "pi_extension.mjs")

    def plugin_file(self, agent, path, module):
        h = Home(self, agents=(agent,))
        plugin = h.p(path)
        h.run()
        self.assertFalse(plugin.exists())  # no hooks unless asked for
        h.run("--hooks")
        text = plugin.read_text(encoding="utf-8")
        module = h.p(".local/share/agent-skills/%s/scripts/%s" % (NAME, module))
        self.assertTrue(module.is_file() and module.with_name("hook_client.mjs").is_file())
        self.assertIn("import sci from %s;" % json.dumps(module.as_uri()), text)
        argv = json.loads(re.search(r"export default sci\((.*)\);", text).group(1))
        self.assertTrue(Path(argv[0]).is_absolute(), argv)  # OpenCode's service may not have the terminal's PATH
        self.assertIn("on (plugin)", h.run("--status"))
        h.run()  # a plain re-install keeps it
        self.assertEqual(plugin.read_text(encoding="utf-8"), text)
        h.run("--remove-hooks")
        self.assertFalse(plugin.exists())
        self.assertTrue(h.p(".agents/skills/%s/SKILL.md" % NAME).exists())
        plugin.write_text("export default {};\n", encoding="utf-8")  # someone else's plugin of the same name
        self.assertIn("is not ours", h.run("--hooks"))
        h.run("--uninstall")
        self.assertEqual(plugin.read_text(encoding="utf-8"), "export default {};\n")

    def test_remove_hooks_keeps_skill(self):
        h = Home(self)
        h.run("--hooks")
        h.run("--remove-hooks")
        self.assertNotIn("hooks", h.json(".claude/settings.json"))
        self.assertFalse(h.p(".gemini/config/plugins/%s/hooks.json" % NAME).exists())
        self.assertTrue(h.p(".claude/skills/%s/SKILL.md" % NAME).exists())

    def test_installed_hook_commands_run(self):
        h = Home(self)
        h.run("--hooks")
        neutral = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, neutral, True)
        cmds = our_commands(h.json(".claude/settings.json")["hooks"]) + \
            our_commands(h.json(".gemini/settings.json")["hooks"])
        self.assertTrue(cmds)
        for cmd in cmds:
            self.assertNotIn("\\", cmd)  # one string that works in sh, bash, cmd.exe and PowerShell
            shells = [{"args": cmd, "shell": True}]  # /bin/sh, or cmd.exe on Windows
            if WINDOWS and (shutil.which("powershell") or shutil.which("pwsh")):
                ps = shutil.which("powershell") or shutil.which("pwsh")
                shells.append({"args": [ps, "-NoProfile", "-NonInteractive", "-Command", cmd], "shell": False})
            for how in shells:
                p = subprocess.run(how["args"], shell=how["shell"], input=json.dumps({"cwd": neutral}),
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                                   errors="replace", timeout=60)
                self.assertEqual(p.returncode, 0, (cmd, p.stdout))
                self.assertIn(p.stdout.strip(), ("", "{}"), (how, p.stdout))

    def test_replaces_old_versions_but_not_other_skills(self):
        h = Home(self)
        old_plugin = h.p(".gemini/config/plugins/" + NAME)
        (old_plugin / "skills" / NAME).mkdir(parents=True)
        (old_plugin / "plugin.json").write_text(json.dumps({"name": NAME, "version": "2.0.0"}))
        old_copy = h.p(".claude/skills/" + NAME)
        old_copy.mkdir(parents=True)
        (old_copy / "SKILL.md").write_text("---\nname: %s\nmetadata:\n  version: \"2.4.0\"\n---\nold\n" % NAME)
        other = h.p(".agents/skills/" + NAME)
        other.mkdir(parents=True)
        (other / "SKILL.md").write_text("---\nname: someone-elses-skill\n---\n")
        out = h.run()
        self.assertIn("SKIPPED", out)
        self.assertEqual((other / "SKILL.md").read_text(), "---\nname: someone-elses-skill\n---\n")
        h.assert_provides(self, ".claude/skills/" + NAME)
        backups = sorted(p.name for p in h.p(".local/share/agent-skills/backups").iterdir())
        self.assertEqual(len(backups), 2, backups)
        self.assertTrue(any(b.startswith("antigravity-plugin-") for b in backups))
        self.assertTrue((old_plugin / MARK).is_file())

    @unittest.skipIf(WINDOWS, "a mounted folder")
    def test_update_keeps_the_folder_that_a_sandbox_has_mounted(self):
        h = Home(self, agents=("pi",))
        h.run()
        installed = h.p(".local/share/agent-skills/" + NAME)
        (installed / "SKILL.md").write_text("an older version")
        (installed / "old" / "deep").mkdir(parents=True)
        (installed / "old" / "deep" / "gone.md").write_text("no longer part of the skill")
        mounted = os.open(str(installed), os.O_RDONLY)  # like a mount, it stays with the folder and not with its name
        self.addCleanup(os.close, mounted)
        h.run()
        self.assertIn("SKILL.md", os.listdir(mounted))
        self.assertEqual(sorted(os.listdir(mounted)), sorted(os.listdir(str(installed))))
        self.assertFalse((installed / "old").exists())
        self.assertEqual((installed / "SKILL.md").read_bytes(), (INSTALL.parent / "SKILL.md").read_bytes())
        self.assertEqual([p.name for p in installed.parent.iterdir()], [NAME])  # nothing is left beside it
        self.assertEqual([p for p in installed.rglob("*.new-sci")], [])

    def test_moves_an_install_under_the_old_name(self):
        h = Home(self)
        old = "software-engineer"
        src = h.root / "old-src"  # this repository as it was named before
        shutil.copytree(str(INSTALL.parent), str(src),
                        ignore=shutil.ignore_patterns(".git", ".github", ".sci", "tests", "__pycache__"))
        skill = src / "SKILL.md"
        skill.write_text(skill.read_text(encoding="utf-8").replace("name: %s\n" % NAME, "name: %s\n" % old, 1),
                         encoding="utf-8")
        h.run("--hooks", script=src / "install.py")
        self.assertIn(old, " ".join(our_commands(h.json(".claude/settings.json")["hooks"])))
        manual = h.p(".cursor/skills/" + old)  # copied by hand: only pointed out
        shutil.copytree(str(src), str(manual))
        other = h.p(".gemini/skills/" + old)  # someone else's skill with that name: left alone
        other.mkdir(parents=True)
        (other / "SKILL.md").write_text("---\nname: %s\n---\n" % old)

        h.run("--only", "claude")
        self.assertFalse(os.path.lexists(str(h.p(".claude/skills/" + old))))
        h.assert_provides(self, ".claude/skills/" + NAME)
        self.assertNotIn(old, " ".join(our_commands(h.json(".claude/settings.json")["hooks"])))
        self.assertTrue(h.p(".agents/skills/%s/SKILL.md" % old).is_file())  # the other agents keep working
        self.assertIn(old, " ".join(our_commands(h.json(".codex/hooks.json")["hooks"])))

        out = h.run()
        for rel in (".agents/skills/" + old, ".gemini/config/plugins/" + old, ".local/share/agent-skills/" + old):
            self.assertFalse(os.path.lexists(str(h.p(rel))), rel)
        for rel in (".claude/skills/" + NAME, ".agents/skills/" + NAME):
            h.assert_provides(self, rel)
        self.assertTrue(h.p(".gemini/config/plugins/%s/hooks.json" % NAME).is_file())  # hooks stay on
        for rel in (".claude/settings.json", ".codex/hooks.json", ".gemini/settings.json"):
            cmds = our_commands(h.json(rel)["hooks"])
            self.assertEqual(len(cmds), 4, rel)
            self.assertNotIn(old, " ".join(cmds), rel)
        notes = re.findall(r"note: (\S+) holds an older copy", out)
        self.assertEqual(len(notes), 1, out)
        self.assertIn("cursor", notes[0])
        self.assertFalse(h.p(".local/share/agent-skills/backups").exists())  # nothing of ours is backed up
        self.assertIn("old name %s" % old, h.run("--status"))

        h.run("--uninstall")
        self.assertTrue((manual / "SKILL.md").is_file())
        self.assertTrue((other / "SKILL.md").is_file())
        self.assertFalse(os.path.lexists(str(h.p(".claude/skills/" + NAME))))

    def test_codex_hooks_count_as_on_unless_its_config_turns_them_off(self):
        h = Home(self)
        out = h.run("--hooks")
        self.assertNotIn("turned off", out)
        self.assertIn("Codex skips new hooks until you trust them: start codex, type /hooks", out)
        self.assertIn("skipped until you trust them", h.run("--status"))
        h.p(".codex/config.toml").write_text("".join(
            '[hooks.state."%s:%s:0:0"]\ntrusted_hash = "sha256:0"\n\n' % (h.p(".codex/hooks.json"), e)
            for e in ("session_start", "user_prompt_submit", "pre_tool_use", "stop")), encoding="utf-8")
        self.assertNotIn("skipped until", h.run("--status"))
        status = h.run("--status")
        self.assertRegex(status, r"Codex .* on \(4 handlers\)\n")
        h.p(".codex/config.toml").write_text('model = "x"\n\n[features]\nhooks = false\n')
        self.assertIn("turned off: config.toml has [features] hooks = false", h.run("--status"))
        self.assertIn("Codex hooks are turned off in", h.run("--hooks"))

    def test_two_old_copies_backed_up_in_the_same_second_keep_both(self):
        h = Home(self, agents=("claude",))
        proj = h.root / "proj"
        for sub in (".claude/skills", ".agents/skills"):
            old = proj / sub / NAME
            old.mkdir(parents=True)
            (old / "SKILL.md").write_text("---\nname: %s\n---\nold copy in %s\n" % (NAME, sub))
        h.run("--project", str(proj))
        backups = sorted(h.p(".local/share/agent-skills/backups").iterdir())
        self.assertEqual(len(backups), 2, backups)
        self.assertEqual(sorted((b / "SKILL.md").read_text().splitlines()[-1] for b in backups),
                         ["old copy in .agents/skills", "old copy in .claude/skills"])
        for sub in (".claude/skills", ".agents/skills"):
            self.assertTrue((proj / sub / NAME / MARK).is_file(), sub)

    def test_copy_mode_and_project(self):
        h = Home(self, agents=("claude",))
        proj = h.root / "proj"
        proj.mkdir()
        h.run("--copy", "--project", str(proj))
        dst = h.p(".claude/skills/" + NAME)
        self.assertFalse(os.path.islink(str(dst)))
        self.assertTrue((dst / MARK).is_file())
        for sub in (".claude/skills", ".agents/skills"):
            self.assertTrue((proj / sub / NAME / "SKILL.md").is_file())
        h.run("--uninstall", "--project", str(proj))
        self.assertFalse(dst.exists())
        self.assertFalse((proj / ".claude/skills" / NAME).exists())


if __name__ == "__main__":
    unittest.main()
