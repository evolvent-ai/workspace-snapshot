import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SPEC=importlib.util.spec_from_file_location('setup_portable',Path(__file__).resolve().parents[1]/'hooks/setup_portable.py')
module=importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(module)


class PortableSetupTests(unittest.TestCase):
    def test_windows_default_command_is_a_plain_native_invocation(self):
        shell = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        for username in ("brandon", "测试", "user-name"):
            exe = rf"C:\Users\{username}\.local\share\conversation-oss-archive\portable-runtime-0.8.4\bin\windows-amd64\session-archive.exe"
            for mode in ("context", "capture", "stop"):
                self.assertEqual(module._windows_command(exe, mode, shell),
                                 f"{exe} --user-data {mode}")

    def test_windows_complex_path_uses_fixed_shell_and_quotes_safely(self):
        shell = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        exe = r"C:\Users\A B'&$x%p%!\session-archive.exe"
        command = module._windows_command(exe, "capture", shell)
        self.assertTrue(command.startswith(shell + " -NoLogo -NoProfile -NonInteractive "))
        self.assertTrue(command.endswith('--user-data capture"'))
        self.assertEqual(command.count('"'), 2)
        self.assertNotIn("$x", command)
        self.assertNotIn("%p%", command)
        self.assertNotIn("&&", command)
        with self.assertRaises(ValueError):
            module._windows_command(exe, "stop; whoami", shell)

    def test_packed_plugin_windows_hooks_use_same_data_and_action(self):
        config = Path(__file__).resolve().parents[1] / "hooks/hooks.json"
        handlers = json.loads(config.read_bytes())["hooks"]
        for event, mode in {"UserPromptSubmit":"context", "PreToolUse":"capture",
                            "PostToolUse":"capture", "Stop":"stop"}.items():
            command = handlers[event][0]["hooks"][0]["commandWindows"]
            self.assertIn("GetEnvironmentVariable('PLUGIN_ROOT')", command)
            self.assertTrue(command.endswith('--user-data ' + mode + '"'))
            self.assertNotIn("%PLUGIN_ROOT%", command)

    def test_user_hook_data_is_isolated_and_error_record_is_redacted(self):
        import hashlib
        script = Path(__file__).resolve().parents[1] / "hooks/auto_archive.py"
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            env = dict(os.environ, HOME=str(home), USERPROFILE=str(home),
                       PLUGIN_DATA=str(home / "wrong"), PYTHONUTF8="1")
            project = home / "示例 文件"
            project.mkdir()
            data = home / ".local/share/conversation-oss-archive/data"
            args = [sys.executable, str(script), "--user-data", "context"]
            event = {"session_id":"test","hook_event_name":"UserPromptSubmit",
                     "cwd":str(project),"prompt":"测试"}
            result = subprocess.check_output(args, env=env, cwd=project,
                input=json.dumps(event,ensure_ascii=False).encode())
            self.assertIn("hookSpecificOutput", json.loads(result.decode("ascii")))
            key = hashlib.sha256(b"test").hexdigest()
            self.assertTrue((data / "session-controls" / (key+".activity.json")).is_file())
            self.assertFalse((home / "wrong").exists())
            bad = subprocess.check_output(args, env=env, cwd=project, input=b"not-json-SECRET")
            self.assertIn("systemMessage", json.loads(bad))
            log = (data / "diagnostics/last-context-error.json").read_bytes()
            self.assertNotIn(b"SECRET",log)
            self.assertEqual(json.loads(log)["error"],"JSONDecodeError")

    def test_probe_detects_silent_failures_and_timeouts(self):
        fake = subprocess.CompletedProcess([], 0, stdout=b'{"systemMessage":"error"}')
        with patch.object(subprocess, "run", return_value=fake):
            self.assertEqual(module._probe_shell("pwsh","pwsh","test")["reason"], "unexpected_output")
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired([],10)):
            self.assertEqual(module._probe_shell("cmd","cmd.exe","test")["reason"], "timeout")

    @unittest.skipUnless(os.name == "nt", "requires Windows portable runtime")
    def test_native_windows_hook_self_check(self):
        root = Path(__file__).resolve().parents[1]
        if not (root / "bin/windows-amd64/session-archive.exe").is_file():
            self.skipTest("requires packaged runtime")
        checks = module.windows_hook_check(root)
        self.assertTrue(checks["ok"], checks)

    def test_cli_errors_are_nonzero_but_hooks_never_block(self):
        script = Path(__file__).resolve().parents[1] / 'hooks/auto_archive.py'
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, PLUGIN_DATA=tmp, PYTHONIOENCODING='cp1252')
            for mode, expected in [('session-on', 1), ('stop', 0)]:
                args = ['--root', str(Path(tmp) / 'missing'), '--session-id', 'test'] if mode == 'session-on' else []
                proc = subprocess.run([sys.executable, str(script), mode, *args],
                                      input=b'{', env=env, capture_output=True)
                self.assertEqual(proc.returncode, expected, proc.stderr)
                self.assertIn('systemMessage', json.loads(proc.stdout))

    @unittest.skipUnless(os.name == 'nt', 'requires Windows portable launcher')
    def test_windows_launcher_utf8_hook_and_status(self):
        exe = Path(__file__).resolve().parents[1] / 'bin/windows-amd64/session-archive.exe'
        if not exe.exists():
            self.skipTest('run from the staged Windows build')
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp).resolve() / '中文 项目'
            project.mkdir()
            env = dict(os.environ, PLUGIN_DATA=str(project.parent / 'state/data'),
                       PYTHONUTF8='0', PYTHONIOENCODING='cp1252')
            event = dict(session_id='test', cwd=str(project), hook_event_name='UserPromptSubmit', prompt=f'你好，请检查目录 `{project}`')
            raw = json.dumps(event, ensure_ascii=False).encode()
            result = subprocess.check_output([exe, 'context'], input=raw, env=env)
            self.assertIn('hookSpecificOutput', json.loads(result.decode('utf-8')))
            status = subprocess.check_output([exe, 'status', '--session-id', 'test'], env=env)
            self.assertEqual(json.loads(status.decode('utf-8'))['roots'], [str(project)])

    @patch.object(module, "windows_hook_check", return_value={"ok": True})
    def test_setup_preserves_other_hooks_and_trust_and_is_idempotent(self, _check):
        with tempfile.TemporaryDirectory() as temporary:
            base=Path(temporary);home=base/'home';home.mkdir()
            plugin=base/'plugin';plugin.mkdir();(plugin/'plugin.json').write_text(json.dumps({'version':'0.4.0'}))
            config=home/'.codex';config.mkdir()
            original={'hooks':{'PreToolUse':[{'hooks':[{'type':'command','command':'keep-my-other-hook'}]}]}}
            (config/'hooks.json').write_text(json.dumps(original), encoding='utf-8-sig')
            (config/'config.toml').write_text('trust-marker-do-not-change\n')
            with patch.object(module.Path,'home',return_value=home),patch.dict(os.environ,{'CODEX_HOME':str(config)}):
                first=module.setup(plugin);second=module.setup(plugin)
            self.assertFalse(first['hook_trust_modified']);self.assertFalse(second['hook_trust_modified'])
            self.assertEqual((config/'config.toml').read_text(),'trust-marker-do-not-change\n')
            result=json.loads((config/'hooks.json').read_text(encoding='utf-8'))
            self.assertEqual(len(result['hooks']['PreToolUse']),2)
            self.assertEqual(result['hooks']['PreToolUse'][0],original['hooks']['PreToolUse'][0])
            self.assertEqual(len(list(config.glob('hooks.json.backup-*'))),2)

    def test_archive_paths_support_windows_drive_and_unc(self):
        spec=importlib.util.spec_from_file_location('session_capture',Path(__file__).resolve().parents[1]/'hooks/session_capture.py')
        capture=importlib.util.module_from_spec(spec);spec.loader.exec_module(capture)
        self.assertEqual(capture.archive_relative('C:\\Users\\Alice\\new\\a.md'),'C/Users/Alice/new/a.md')
        self.assertEqual(capture.archive_relative('\\\\server\\share\\a.md'),'UNC/server/share/a.md')


if __name__=='__main__':unittest.main()
