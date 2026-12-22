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

    def test_setup_preserves_other_hooks_and_trust_and_is_idempotent(self):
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
