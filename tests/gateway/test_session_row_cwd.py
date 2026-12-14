"""Session-row ``cwd`` is row metadata, split from the execution cwd: the classic CLI records what
main's own lazy create stamped (``row_cwd``: the launch dir, or none for ``/new`` and
unscoped ``--create-if-missing``) while the frozen policy keeps the directory its tools run in."""
from types import SimpleNamespace

import pytest


def _authority_fixture(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None)
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    return store, runner


@pytest.mark.asyncio
async def test_row_cwd_is_recorded_apart_from_the_execution_cwd(tmp_path, monkeypatch):
    from gateway.session_authority import initialize_session_authority
    from gateway.session_controls import AuthorityConnection
    from gateway.session_local import create_local_session
    from gateway.session_policy import restore_policy

    store, runner = _authority_fixture(tmp_path, monkeypatch)
    authority = await initialize_session_authority(runner, profile_id='fixture', instance_id='owner')
    actor = AuthorityConnection(authority, object(), {'user_id': 'human', 'profile_id': 'fixture'}).actor
    work = tmp_path / 'repo' / '.worktrees' / 'wt'
    work.mkdir(parents=True)
    try:
        rows = {}
        for name, extra in (('default', {}), ('blank', {'row_cwd': ''}),
                            ('repo', {'row_cwd': str(tmp_path / 'repo')})):
            ref = create_local_session(authority, actor, {'request_id': name, 'source': 'cli', 'cwd': str(work),
                                                          'model': 'm', 'toolsets': [], **extra})
            receipt = authority.persistence.bindings.receipt(ref.session_id)
            policy = restore_policy(receipt.policy)
            assert policy.cwd == str(work)  # the tools still run in the launch/worktree dir
            rows[name] = authority.persistence.sessions.get(receipt.entry['session_id']).cwd
        assert rows == {'default': str(work), 'blank': None, 'repo': str(tmp_path / 'repo')}
        with pytest.raises(Exception):
            create_local_session(authority, actor, {'request_id': 'bad', 'source': 'cli', 'cwd': str(work),
                                                    'model': 'm', 'toolsets': [], 'row_cwd': 'relative/dir'})
    finally:
        store.close_all_db_handles()


@pytest.mark.parametrize('tui', [False, True], ids=['classic', 'tui'])
@pytest.mark.parametrize('backend, explicit, configured', [
    ('local', True, False), ('local', False, False), ('docker', True, False),
    pytest.param('docker', True, True, id='config-only-docker'),
    pytest.param('local', True, True, id='config-local-symlink'),
])
def test_titled_chat_restores_only_explicit_local_folder(tmp_path, monkeypatch, backend, explicit, configured, tui):
    import asyncio
    import os
    from pathlib import Path

    from gateway.session_authority import initialize_session_authority
    from gateway.session_controls import AuthorityConnection
    from hermes_cli import gateway_session_store, main
    from hermes_cli._parser import build_top_level_parser

    target = tmp_path / 'chosen folder'
    target.mkdir()
    monkeypatch.chdir(tmp_path)
    store, runner = _authority_fixture(tmp_path, monkeypatch)
    loop = asyncio.Runner()
    try:
        authority = loop.run(initialize_session_authority(runner, profile_id='fixture', instance_id='owner'))
        connection = AuthorityConnection(authority, object(), {'user_id': 'human', 'profile_id': 'fixture'})

        selected = target
        if configured:
            monkeypatch.delenv('TERMINAL_ENV', raising=False)
            (Path(os.environ['HERMES_HOME']) / 'config.yaml').write_text(
                f'terminal:\n  backend: {backend}\n', encoding='utf-8')
            # Replay main's import-time config bridge after gateway imports, without a project env file.
            assert 'TERMINAL_ENV' not in os.environ
            main.load_hermes_dotenv()
            assert os.environ.get('TERMINAL_ENV') == backend
            if backend == 'local':
                if os.name == 'nt':
                    pytest.skip('Directory symlinks require privileges on Windows')
                selected = tmp_path / 'folder link'
                selected.symlink_to(target, target_is_directory=True)
        else:
            monkeypatch.setenv('TERMINAL_ENV', backend)
        monkeypatch.setenv('TERMINAL_CWD', str(tmp_path))

        # Bridge only the transport: let the real gateway write and the CLI reader restore.
        launch = {}

        def call(method, **params):
            assert method == 'session.create'
            launch.update(params, process_cwd=os.getcwd())
            params.update(model='m', toolsets=[])
            return loop.run(connection.create(None, params))

        client = SimpleNamespace(client_env=dict, call=call)
        monkeypatch.setattr(gateway_session_store, 'session_store', lambda: client)
        parser, _, _ = build_top_level_parser()
        argv = ['chat', '-c', 'New thread', '--create-if-missing']
        if explicit:
            argv.extend(['--in', selected.name])
        args = parser.parse_args(argv)
        main._resolve_chat_session_args(args, use_tui=tui)
        if explicit:
            assert Path.cwd() == target.resolve()
            assert launch['cwd'] == launch['process_cwd'] == str(target.resolve())
        loop.run(connection.close())
        row = authority.persistence.sessions.get(args.resume)
        assert row.title == 'New thread'
        assert row.created_source == 'cli'
        monkeypatch.chdir(tmp_path)
        if selected != target:
            selected.unlink()  # Restore the physical folder even after the alias disappears.
        monkeypatch.delenv('TERMINAL_CWD', raising=False)
        resume = parser.parse_args(['chat', '--resume', 'New thread'])
        main._resolve_chat_session_args(resume, use_tui=tui)
        assert resume.resume == args.resume
        scoped = explicit and backend == 'local'
        assert (row.cwd, Path.cwd()) == (
            str(target.resolve()) if scoped else None, (target if scoped else tmp_path).resolve(),
        )
    finally:
        loop.close()
        store.close_all_db_handles()


def test_canonical_create_contract_accepts_row_cwd():
    from tui_gateway.contracts.registry import CANONICAL_METHODS, canonical_param_problems
    contract = CANONICAL_METHODS['session.create']
    assert not canonical_param_problems(contract, {'source': 'cli', 'row_cwd': ''})
