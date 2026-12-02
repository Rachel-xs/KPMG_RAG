import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Settings that select or trace the retriever. A developer's .env or shell often sets them for real runs
# (README: RAG_BACKEND=chroma, RAG_CHROMA_DIR=...); tests must not pick them up.
_LOCAL_SETTINGS = ("RAG_", "LANGSMITH_", "LANGCHAIN_TRACING_V2")


@pytest.fixture(scope="session", autouse=True)
def _ignore_local_env():
    """Run the test session as on a fresh clone: no .env, no RAG_* / LangSmith settings from the shell.

    Found in the 12/2 outside reproduction: with RAG_BACKEND=chroma in .env, rag.config.load_config() put it back
    into os.environ after a test had removed it, so a contract test meant for a temporary custom index ran on the
    real Chroma index. Cleared once per session, so fixtures and tests can still set what they need.
    """
    import rag.config

    mp = pytest.MonkeyPatch()
    mp.setattr(rag.config, "_load_dotenv", lambda path: None)
    for key in list(os.environ):
        if key.startswith(_LOCAL_SETTINGS):
            mp.delenv(key, raising=False)
    yield
    mp.undo()
