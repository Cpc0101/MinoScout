"""Version and help come from the installed binary, not a guessed upstream release."""
from __future__ import annotations
import hashlib
import json
import re

from mino_scout.plugins.cli_bridge import _arguments, _read_command
from mino_scout.plugins.host_exec import HostExecError, run_entry
from mino_scout.plugins.state import plugin_dir


def capabilities(node_id, plugin_id, params):
    if plugin_id not in {'feishu', 'meego'}:
        raise ValueError('cli_plugin_invalid')
    if set(params) - {'action', 'command'}:
        raise ValueError('cli_capabilities_arguments_invalid')
    command = params.get('command') or ['help']
    _arguments({'command': command, 'options': {'help': True}, 'mode': 'read'})
    root = plugin_dir('cli', plugin_id)
    try:
        version = run_entry(root, 'invoke', ['--version'], timeout_sec=15,
                            node_id=node_id, kind='cli', plugin_id=plugin_id)
        argv = ['--help'] if command == ['help'] else [*command, '--help']
        help_result = run_entry(root, 'invoke', argv, timeout_sec=15,
                                node_id=node_id, kind='cli', plugin_id=plugin_id)
    except HostExecError:
        return {'ok': False, 'status': 422, 'reason_code': 'cli_capabilities_unavailable',
                'summary': '当前节点的 CLI 入口不可用；未执行业务命令', 'retryable': False}
    help_text = str(help_result.get('stdout') or help_result.get('stderr') or '')
    actual = str(version.get('stdout') or version.get('stderr') or '').strip()[:256]
    reported = help_result.get('code') == 0 and bool(help_text)
    options = sorted(set(re.findall(r'(?<![\w-])--([a-z][a-z0-9-]*)', help_text)))
    contract = {'plugin': plugin_id, 'bridge_version': 1, 'command': command,
        'cli_version': actual if version.get('code') == 0 else None,
        'command_supported': reported, 'options': options, 'help': help_text,
        'help_complete': not (help_result.get('stdout_truncated') or help_result.get('stderr_truncated')),
        'read_command': _read_command(command, {}),
        'invocation': {'query_tool': 'cli_query', 'write_tool': 'cli_execute',
            'options_format': 'long_flag_names_without_dashes', 'local_files': False,
            'identity': 'user|bot' if plugin_id == 'feishu' else 'node_configuration'},
        'version_policy': 'installed_binary_help_is_authoritative', 'test_result': 'not_executed'}
    contract['schema_hash'] = hashlib.sha256(json.dumps(contract, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {'ok': reported, 'status': 200 if reported else 422, **contract,
            'summary': '已读取当前 CLI 的命令契约' if reported else '当前 CLI 不支持该命令或无法读取帮助'}
