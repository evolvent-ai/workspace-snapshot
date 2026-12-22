"""Windows release check. Synthetic profiles and local storage, no OSS credentials."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import zipfile


def check(stage, home, shells):
    home.mkdir()
    project = home / "工程 L1P02"
    project.mkdir()
    sample = project / "示例 文件.txt"
    sample.write_bytes(b"test")
    cli = stage / "bin/windows-amd64/session-archive.exe"
    env = dict(
        os.environ,
        HOME=str(home),
        USERPROFILE=str(home),
        CODEX_HOME=str(home / ".codex"),
        PYTHONIOENCODING="cp1252",
        PYTHONUTF8="0",
        CONVERSATION_OSS_CREDENTIAL_FILE=str(home / "missing"),
    )
    for k in [
        "PLUGIN_DATA",
        "CLAUDE_PLUGIN_DATA",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
    ]:
        env.pop(k, None)

    def run(*args):
        raw = subprocess.check_output([cli, *args], cwd=project, env=env, timeout=120)
        return json.loads(raw)

    setup = run("setup")
    assert setup["hook_self_test"]["ok"] and not setup["credentials_ready"], setup
    assert run("hook-check")["ok"]
    hooks = json.loads(Path(setup["hooks_file"]).read_bytes())["hooks"]
    for name, shell in shells.items():
        sid = "sample-" + name
        trace = home / (sid + ".jsonl")
        trace.write_bytes(
            (json.dumps(dict(type="session_meta", payload={"id": sid})) + "\n").encode()
        )
        for event in ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
            handler = hooks[event][0]["hooks"][0]
            command = handler["command"]
            args = (
                f'"{shell}" /C "{command}"'
                if name == "cmd"
                else [str(shell), "-NoProfile", "-Command", command]
            )
            payload = dict(
                session_id=sid,
                turn_id="first",
                cwd=str(project),
                transcript_path=str(trace),
                hook_event_name=event,
            )
            if event == "UserPromptSubmit":
                payload.update(prompt="检查文件")
            if event in ("PreToolUse", "PostToolUse"):
                payload.update(tool_name="read_file", tool_input={"path": str(sample)})
            if event == "Stop":
                with trace.open("ab") as stream:
                    stream.write(
                        b'{"type":"event_msg","payload":{"turn_id":"first"}}\n'
                    )
            raw = subprocess.check_output(
                args,
                executable=str(shell),
                cwd=project,
                env=dict(env, PLUGIN_DATA=str(home / "wrong")),
                timeout=handler["timeout"],
                input=json.dumps(payload, ensure_ascii=False).encode(),
            )
            response = json.loads(raw)
            if event == "UserPromptSubmit":
                assert "hookSpecificOutput" in response, response
            elif event != "Stop":
                assert response == {}, response
            status = run("status", "--session-id", sid)
            assert status["initialized"] and not (home / "wrong").exists(), status
            if event != "UserPromptSubmit":
                assert status["roots"] == [str(sample.resolve())], status
            if event != "Stop":
                key = hashlib.sha256(sid.encode()).hexdigest()
                marker = (
                    Path(setup["runtime"]).parent
                    / "data/session-controls"
                    / (key + ".activity.json")
                )
                assert json.loads(marker.read_bytes())["event"] == event
            print("complex-path" if " " in home.name else "plain-path", name, event, "ok", flush=True)
        for _ in range(30):
            if status["state"] in ("uploaded", "error", "uploaded_partial"):
                break
            time.sleep(0.5)
            status = run("status", "--session-id", sid)
        assert (
            status["state"] == "uploaded" and status["progress"]["workspace_files"] == 1
        ), status


def main():
    assert os.name == "nt"
    system = Path(os.environ["SystemRoot"]) / "System32"
    shells = {
        "cmd": system / "cmd.exe",
        "powershell": system / "WindowsPowerShell/v1.0/powershell.exe",
        "pwsh": Path(os.environ["ProgramFiles"]) / "PowerShell/7/pwsh.exe",
    }
    root = Path(__file__).resolve().parents[1]
    payload = root / "plugins/workspace-snapshot/portable.zip"
    assert (
        hashlib.sha256(payload.read_bytes()).hexdigest()
        == json.loads(payload.with_name("PAYLOAD.json").read_bytes())["sha256"]
    )
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        stage = base / "stage"
        with zipfile.ZipFile(payload) as z:
            for n in z.namelist():
                if (
                    n.startswith(
                        (
                            "runtime/windows-amd64/",
                            "bin/windows-amd64/",
                            "vendor/",
                            "hooks/",
                            "skills/",
                            "tests/",
                        )
                    )
                    or n == "plugin.json"
                ):
                    z.extract(n, stage)
        assert not (stage / "config/oss-upload.json").exists()
        # The detached worker uses the normal queue with an offline uploader.
        (stage / "vendor/sitecustomize.py").write_text(
            """import sys
if 'upload-pending' in sys.argv:
    import snapshot_runtime, hashlib
    from pathlib import Path
    class Local:
        def __init__(self,*args): pass
        def put(self,path,key,sha): self.put_bytes(Path(path).read_bytes(),key,sha)
        def put_bytes(self,data,key,sha):
            assert hashlib.sha256(data).hexdigest()==sha
            (Path.home()/sha).write_bytes(data)
    snapshot_runtime.OSSUploader=Local
""",
            encoding="utf-8",
        )
        for username in ["sample-user", "中文 A & B's"]:
            check(stage, base / username, shells)
        env = dict(
            os.environ,
            PYTHONPATH=os.pathsep.join(
                str(stage / x) for x in ("vendor", "hooks", "tests")
            ),
            PYTHONUTF8="1",
            PYTHONDONTWRITEBYTECODE="1",
            CONVERSATION_OSS_PORTABLE_GIT="1",
        )
        # The runner launches this script from pwsh. Let Windows PowerShell
        # resolve Get-Acl from its own module tree during the ACL test.
        env.pop("PSMODULEPATH", None)
        subprocess.run(
            [
                stage / "runtime/windows-amd64/python/python.exe",
                "-m",
                "unittest",
                "test_portable_setup",
                "test_default_sessions",
                "test_auto_archive",
                "test_credential_package",
            ],
            cwd=stage,
            env=env,
            check=True,
        )


if __name__ == "__main__":
    main()
