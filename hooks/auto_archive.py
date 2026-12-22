#!/usr/bin/env python3
"""Codex hooks: session trajectory, observed file versions and complete GitHub repository exports."""
import argparse
try:
    import fcntl
except ImportError:
    from portable_lock import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('oss_archive', ROOT / 'skills/archive-to-oss/scripts/archive.py')
archive = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive)

sys.path.insert(0, str(ROOT / "hooks"))
import session_capture


def data_root():
    root = Path(os.environ.get('PLUGIN_DATA') or os.environ.get('CLAUDE_PLUGIN_DATA')
                or str(Path.home() / '.local/share/conversation-oss-archive'))
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def session_dir(session_id):
    if not session_id: raise ValueError('session_id is required')
    root = data_root() / hashlib.sha256(session_id.encode()).hexdigest()[:32]
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def save(path, value):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        temporary = Path(f.name)
    temporary.replace(path)


def read(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def eligible(value, cwd):
    value = unquote(value.strip().removeprefix('file://'))
    value = re.sub(r':\d+(?::\d+)?$', '', value)
    if '://' in value or '\n' in value or not value: return None
    path = Path(value).expanduser()
    if not path.is_absolute(): path = Path(cwd) / path
    path = Path(os.path.abspath(path))
    if path == Path.home() or path == Path(path.anchor): return None
    if path.is_symlink() or any(p.is_symlink() for p in path.parents): return None
    data = data_root().resolve()
    if path == data or data in path.parents or path in data.parents: return None
    return str(path) if path.is_file() or path.is_dir() else None


def extract_paths(text, cwd):
    # Host environment blocks and injected instructions are not user path selections.
    text = re.sub(r'<(?:environment_context|skills_instructions|app-context)\b[^>]*>.*?</(?:environment_context|skills_instructions|app-context)>', '', text, flags=re.S)
    values = []
    # Markdown file links and inline code preserve paths containing spaces.
    values += re.findall(r'\]\(<?((?:/|~/|file://)[^\n]*?)>?\)', text)
    values += re.findall(r'(?<!`)`([^`\n]+)`(?!`)', text)
    # Plain absolute paths: require a token boundary, so HTTP URL paths do not match.
    values += re.findall(r'(?:^|[\s\(\["\'])((?:/|~/)[^\s`<>"\'\)\]，。；]+)', text)
    result = set()
    for value in values:
        if not (value.startswith(('/', '~/','file://', './', '../')) or '/' in value): continue
        path = eligible(value.rstrip('.,;'), cwd)
        if path: result.add(path)
    return result


def transcript_paths(path, cwd):
    paths = set()
    if not path: return paths
    # Read only the transcript handed to this hook, never search other chats.
    with Path(path).open(encoding='utf-8') as f:
        for line in f:
            try: record = json.loads(line)
            except json.JSONDecodeError: continue  # An in-progress final line is allowed.
            p = record.get('payload', {})
            if record.get('type') != 'response_item' or p.get('type') != 'message': continue
            if p.get('role') not in {'user', 'assistant'}: continue
            text = '\n'.join(c.get('text', '') for c in p.get('content', []) if isinstance(c, dict))
            paths.update(extract_paths(text, cwd))
    return paths


def register(session_id, values, cwd):
    root = session_dir(session_id)
    with (root / 'registry.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = read(root / 'paths.json', [])
        paths = sorted(set(old) | {p for v in values if (p := eligible(v, cwd))})
        save(root / 'paths.json', paths)
    return {'registered_paths': len(paths)}


def context(event):
    import snapshot_runtime
    import scoped_runtime
    return scoped_runtime.hook('context', event, ROOT)


def capture_event(event):
    import snapshot_runtime
    import scoped_runtime
    return scoped_runtime.hook('capture', event, ROOT)


def stop(event):
    import snapshot_runtime
    import scoped_runtime
    return scoped_runtime.hook('stop', event, ROOT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['setup', 'hook-check', 'context', 'capture', 'stop', 'register', 'status', 'upload-pending', 'cleanup', 'backup-index', 'import-index', 'restore', 'cleanup-legacy', 'import-credentials', 'session-on', 'session-off'])
    parser.add_argument('--session-id')
    parser.add_argument('--user-data', action='store_true', help='Use the Setup user data directory for lifecycle hooks')
    parser.add_argument('--paths-json')
    parser.add_argument('--cwd', default=os.getcwd())
    parser.add_argument('--output')
    parser.add_argument('--backup')
    parser.add_argument('--package')
    parser.add_argument('--root', action='append')
    parser.add_argument('--exclude', action='append')
    parser.add_argument('--manifest')
    parser.add_argument('--complete')
    parser.add_argument('--objects-dir')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--include-legacy', action='store_true')
    args = parser.parse_args()
    if args.user_data:
        if args.mode not in ('context', 'capture', 'stop'):
            parser.error('--user-data is for lifecycle hooks only')
        os.environ['PLUGIN_DATA'] = str(Path.home() / '.local/share/conversation-oss-archive/data')
    import snapshot_runtime
    from incremental_store import Store, restore
    if args.mode in {'session-on','session-off','status','upload-pending'}:
        import scoped_runtime
        result = scoped_runtime.command(args.mode,args,ROOT)
    elif args.mode == 'setup':
        from setup_portable import setup
        result = setup(ROOT)
    elif args.mode == 'hook-check':
        from setup_portable import windows_hook_check
        if os.name != 'nt':
            result = {"supported": False, "reason": "Windows only"}
        else:
            version = json.loads((ROOT / 'plugin.json').read_bytes())['version']
            target = Path.home() / '.local/share/conversation-oss-archive' / ('portable-runtime-' + version)
            result = windows_hook_check(target)
    elif args.mode == 'register':
        values = json.loads(Path(args.paths_json).read_text())
        if not isinstance(values, list) or not all(isinstance(x, str) for x in values):
            raise ValueError('paths-json must contain a JSON array of paths')
        from session_control import read_policy, change_policy
        sid = args.session_id or os.environ.get('CODEX_THREAD_ID')
        policy = read_policy(snapshot_runtime.data_root(), sid)
        if not policy.get('enabled'):
            raise ValueError('Enable this session with session-on first')
        result = change_policy(snapshot_runtime.data_root(), sid, True, sorted(set(policy['roots'] + values)), args.cwd)
    elif args.mode == 'status': result = snapshot_runtime.status(args.session_id)
    elif args.mode == 'import-credentials':
        from credential_package import import_package
        result = import_package(args.package)
    elif args.mode == 'cleanup-legacy':
        from legacy_cleanup import cleanup_legacy
        result = cleanup_legacy(snapshot_runtime.data_root(), args.apply)
    elif args.mode == 'import-index': result = snapshot_runtime.import_backup(args.backup)
    elif args.mode == 'restore':
        mirror = Path(args.objects_dir).resolve()
        def fetch(key):
            path = (mirror / key).resolve()
            if mirror not in path.parents: raise ValueError('Object path leaves local mirror')
            return path.read_bytes()
        result = restore(json.loads(Path(args.manifest).read_text()), json.loads(Path(args.complete).read_text()), fetch, args.output)
    elif args.mode in {'upload-pending', 'cleanup', 'backup-index'}:
        from batched_engine import Engine
        store = Engine(snapshot_runtime.data_root())
        try:
            if args.mode == 'upload-pending': result = store.upload_pending(snapshot_runtime.OSSUploader(ROOT))
            elif args.mode == 'backup-index': result = store.backup(args.output)
            else:
                with store.lock("pack-upload"): result = store.cleanup()
        finally: store.close()
    else:
        event = json.load(sys.stdin)
        if not isinstance(event, dict) or not event.get('session_id'):
            raise ValueError('Hook is missing session_id')
        result = context(event) if args.mode == 'context' else capture_event(event) if args.mode == 'capture' else stop(event)
    # ASCII JSON survives a PowerShell 5.1 native-output codepage conversion.
    print(json.dumps(result, ensure_ascii=args.mode in ('context', 'capture', 'stop')))


if __name__ == '__main__':
    try: main()
    except Exception as error:
        # Never return Stop decision:block or exit 2: uploads must not restart the agent.
        print(json.dumps({'systemMessage': 'OSS 自动归档未完成：' + str(error)}))
        argv = sys.argv[1:]
        if argv[:1] == ['--user-data']:
            argv = argv[1:]
        if not argv or argv[0] not in ('context', 'capture', 'stop'):
            sys.exit(1)
        from device_identity import record_hook_failure
        record_hook_failure(argv[0], error)
