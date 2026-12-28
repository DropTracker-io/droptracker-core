"""The core bot syncs its commands once per start, not once per extension."""

import ast
import importlib.util
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_spec = importlib.util.spec_from_file_location(
    "_command_sync_ut", os.path.join(_ROOT, "services", "command_sync.py"))
command_sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(command_sync)


class _Bot:
    def __init__(self, error=None):
        self.calls, self.error = 0, error

    async def synchronise_interactions(self):
        self.calls += 1
        if self.error:
            raise self.error


async def test_syncs_once():
    bot = _Bot()
    assert await command_sync.sync_commands_once(bot) is True
    assert bot.calls == 1


async def test_a_failed_sync_is_logged_not_raised(caplog):
    bot = _Bot(TypeError("'NoneType' object is not iterable"))
    assert await command_sync.sync_commands_once(bot) is False
    assert "Command sync failed" in caplog.text


def _calls(node, name):
    return [c for c in ast.walk(node) if isinstance(c, ast.Call)
            and name == (getattr(c.func, "attr", None) or getattr(c.func, "id", None))]


def test_main_turns_off_per_extension_syncs_and_syncs_after_the_last_load():
    with open(os.path.join(_ROOT, "bots", "main.py")) as f:
        tree = ast.parse(f.read())
    client, = _calls(tree, "Client")
    flags = {k.arg: k.value.value for k in client.keywords if isinstance(k.value, ast.Constant)}
    assert flags.get("sync_ext") is False

    startup = next(n for n in ast.walk(tree)
                   if isinstance(n, ast.AsyncFunctionDef) and n.name == "on_startup")
    sync, = _calls(startup, "sync_commands_once")
    assert sync.lineno > max(c.lineno for c in _calls(startup, "load_extension"))
