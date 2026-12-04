from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import get_session
from app.hubspot import SampleSource
from app.main import app, get_llm, get_source
from app.models import Base
from app.sync import sync_deals


@pytest.fixture
def session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(engine, expire_on_commit=False)
    with Session() as s:
        yield s


@pytest.fixture
def loaded(session):
    sync_deals(session, SampleSource())
    return session


class FakeLLM:
    """Plays back scripted model responses and records what it was sent."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.script.pop(0)


def tool_use(name, input, id="tu_1"):
    return SimpleNamespace(
        stop_reason="tool_use",
        content=[SimpleNamespace(type="tool_use", id=id, name=name, input=input)],
    )


def final(text):
    return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=text)])


@pytest.fixture
def client_factory(loaded):
    def make(llm=None):
        app.dependency_overrides[get_session] = lambda: loaded
        app.dependency_overrides[get_source] = lambda: SampleSource()
        app.dependency_overrides[get_llm] = lambda: llm
        return TestClient(app)

    yield make
    app.dependency_overrides.clear()
