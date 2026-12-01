import pytest
from cryptography.fernet import Fernet

from eden.audit import AuditLog
from eden.config import Settings
from eden.db import Database
from eden.egress import EgressClient
from eden.gateway import PolicyGateway
from eden.llm.types import Completion, ProviderError, ToolCall
from eden.memory import MemoryStore
from eden.security import Vault
from eden.services import Services
from eden.todos import TodoStore
from eden.tools import builtin, spotify
from eden.tools.base import ToolRegistry
from eden.users import UserStore

PASS = "correct horse battery"


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path, master_key=Fernet.generate_key().decode(), gemini_api_key="g", openai_api_key="o")


@pytest.fixture
def services(settings):
    db = Database(settings.db_path)
    s = Services(settings=settings, db=db, users=UserStore(db, max_failed=3), memory=MemoryStore(db),
                 audit=AuditLog(db), vault=Vault(settings.master_key), http=EgressClient(settings.allowed_hosts))
    s.spotify = spotify.SpotifyService(s)
    s.todos = TodoStore(db)
    return s


@pytest.fixture
def registry():
    r = ToolRegistry()
    builtin.register(r)
    spotify.register(r)
    return r


@pytest.fixture
def gateway(registry, services):
    return PolicyGateway(registry, services)


@pytest.fixture
def owner(services):
    return services.users.create_user("ada", "Ada", "owner", PASS)


@pytest.fixture
def family(services):
    return services.users.create_user("bola", "Bola", "family", PASS)


@pytest.fixture
def guest(services):
    return services.users.create_user("gue", "Guest", "guest", PASS)


class FakeProvider:
    """Scripted provider: each item is a Completion or a ProviderError to raise."""

    def __init__(self, name, script, available=True):
        self.name, self.script, self._available, self.calls = name, list(script), available, []

    @property
    def available(self):
        return self._available

    async def complete(self, system, messages, tools):
        self.calls.append({"system": system, "messages": list(messages), "tools": tools})
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def text(provider, t):
    return Completion(text=t, tool_calls=[], raw=None, provider=provider)


def call(provider, name, args, cid="c1"):
    return Completion(text="", tool_calls=[ToolCall(cid, name, args)], raw={"fake": True}, provider=provider)
