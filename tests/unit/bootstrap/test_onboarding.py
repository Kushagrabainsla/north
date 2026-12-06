"""Unit tests for the first-run bootstrap (bootstrap/onboarding.py)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

import bootstrap.onboarding as onboarding
from bootstrap.onboarding import (
    _clean_fact,
    _discover_files,
    _extract_unified,
    _load_progress,
    _read_text,
    _save_progress,
    run_bootstrap_if_needed,
)
from bootstrap.schema import FactTopic
from bootstrap.survey import survey_files
from inference.base import InferenceRouter
from inference.models import (
    CompletionRequest,
    CompletionResponse,
    EmbedRequest,
    EmbedResponse,
    ModelGroup,
    ToolCallRequest,
    ToolCallResponse,
    TranscriptionRequest,
    TranscriptionResponse,
)
from memory import LocalMemoryGateway, SQLiteContextStore
from memory.facts import FactStore


class _FakeRouter(InferenceRouter):
    """Minimal InferenceRouter stub returning a canned JSON payload.

    With *payloads*, returns one payload per call in order (cycling on the
    last) so different files can yield different facts.
    """

    def __init__(self, payload: object = None, payloads: list[object] | None = None) -> None:
        self._payload = payload
        self._payloads = payloads or []
        self._i = 0

    def _render(self) -> str:
        if self._payloads:
            chosen = self._payloads[min(self._i, len(self._payloads) - 1)]
            self._i += 1
            return json.dumps(chosen)
        return json.dumps(self._payload)

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(text=self._render(), model_used="fake", tokens_in=0, tokens_out=0, cost_usd=0.0)

    async def transcribe(self, request: TranscriptionRequest) -> TranscriptionResponse:  # pragma: no cover
        raise NotImplementedError

    async def refresh_catalog(self) -> None:  # pragma: no cover
        raise NotImplementedError

    def models_by_capability(self) -> dict[str, ModelGroup]:  # pragma: no cover
        raise NotImplementedError

    async def complete_with_tools(
        self,
        request: ToolCallRequest,
        token_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> ToolCallResponse:  # pragma: no cover
        raise NotImplementedError

    async def embed(self, request: EmbedRequest) -> EmbedResponse:  # pragma: no cover
        raise NotImplementedError


_TOPICS = frozenset(t.value for t in FactTopic)


class _FakeFactStore(FactStore):
    def __init__(self, bootstrap_count: int = 0, other_count: int = 0) -> None:
        self._bootstrap_count = bootstrap_count
        self._other_count = other_count
        self.added: list[tuple[str, str]] = []
        self.details: list[dict] = []
        self._seen: set[tuple[str, str]] = set()
        # Minimal setup for parent class
        self._db_path = Path(":memory:")
        self._embed_fn = lambda x: []

    async def count(self, category: str | None = None) -> int:
        if category == "bootstrap":
            return self._bootstrap_count
        return self._bootstrap_count + self._other_count + len(self.added)

    async def count_in_categories(self, categories) -> int:
        # Bootstrap files facts under a topic, so its own count spans the topic
        # set. `other_count` stands in for facts learned in conversation, which
        # are filed elsewhere and must not look like a completed bootstrap.
        return self._bootstrap_count

    async def add_fact(self, content: str, category: str = "user", **details) -> bool:
        # Mirrors FactStore.add_fact: exact-match dedup lives in the store,
        # and the call returns whether a new row was actually inserted.
        self.details.append(details)
        key = (content, category)
        if key in self._seen:
            return False
        self._seen.add(key)
        self.added.append((content, category))
        return True

    async def render_profile(self, **_kwargs) -> str:
        return ""


def _gateway(store: FactStore | None, tmp_path: Path) -> LocalMemoryGateway:
    """The door onboarding writes through, over the fake fact store."""
    return LocalMemoryGateway(SQLiteContextStore(tmp_path / "memory.db"), store)


# Long enough to survive the survey, which skips files with no real content.
_DOCUMENT_TEXT = (
    "Kushagra Bainsla is a graduate student at San Jose State University studying "
    "computer science. Employment: software engineer at an infrastructure company, "
    "working on distributed systems and scheduling. Education: MS in progress, GPA 4.0. "
    "Skills include Python, Go, and Kubernetes. Recurring commitments: a weekly lab "
    "meeting every Tuesday and a monthly budget review.\n"
)


def _fake_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))


@pytest.fixture(autouse=True)
def _pin_user_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Say who the fixture documents are about, instead of asking the machine.

    The survey keeps a file when it looks like it is about *this* user, and it
    learns who that is from the system account (`_get_user_tokens`). So these
    tests passed on a laptop whose account is "Kushagra Bainsla" and failed on CI,
    where it is "runner": the resume read as somebody else's, nothing survived the
    survey, and bootstrap marked itself done without ever calling a model - which
    is exactly what the rate-limit test asserts must not happen.
    """
    monkeypatch.setattr(onboarding, "_get_user_tokens", lambda: {"kushagra", "bainsla"})


# --- _clean_fact -----------------------------------------------------------


def test_clean_fact_extracts_fact_key() -> None:
    assert _clean_fact({"fact": "  User saves $10k  ", "source": "x"}) == "User saves $10k"


def test_clean_fact_accepts_alternate_keys() -> None:
    assert _clean_fact({"content": "User likes keto"}) == "User likes keto"
    assert _clean_fact({"text": "User runs daily"}) == "User runs daily"


def test_clean_fact_dict_without_fact_is_none() -> None:
    assert _clean_fact({"source": "x"}) is None


def test_clean_fact_plain_values() -> None:
    assert _clean_fact("  User saves  ") == "User saves"
    assert _clean_fact(123) is None  # raw numbers are not facts about the user
    assert _clean_fact("") is None
    assert _clean_fact(None) is None


def test_clean_fact_keeps_real_facts() -> None:
    assert _clean_fact("User's monthly income is $6,000") == "User's monthly income is $6,000"
    assert _clean_fact("Kushagra interned at LinkedIn on a checkpoint-restore system") is not None
    assert _clean_fact("His graduate degree objective has not yet been completed") is not None


def test_clean_fact_drops_absence_statements() -> None:
    assert _clean_fact("User has not explicitly stated their health conditions") is None
    assert _clean_fact("Aishwarya Singh's taxable income is not mentioned in the provided file") is None
    assert _clean_fact("No information is available about the user's pets") is None


def test_clean_fact_drops_identification_numbers() -> None:
    assert _clean_fact("User's I-94 admission record number is 010402233A5") is None
    assert _clean_fact("The user's passport number is P1234567") is None


def test_clean_fact_drops_non_user_facts() -> None:
    assert _clean_fact("The I-9 Service Center handled the receipt") is None
    assert _clean_fact("Real Tucson resources: Sun Tran Route 8, 211 Arizona") is None
    assert _clean_fact("Participant check-in: 4-screen conversational flow") is None


# --- _extract_unified --------------------------------------------------------


async def test_extract_facts_cleans_dict_payload(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("content", encoding="utf-8")
    router = _FakeRouter(
        {
            "facts": [
                {"content": "User A", "subject": "user", "confidence": 0.9},
                {"content": "User B", "subject": "user", "confidence": 0.8},
                {"content": "User C", "subject": "user", "confidence": 0.7},
            ]
        }
    )
    result = (await _extract_unified(path, router))[0]
    assert len(result) == 3
    assert result[0]["content"] == "User A"
    assert result[1]["content"] == "User B"
    assert result[2]["content"] == "User C"
    # Check provenance fields
    for cand in result:
        assert cand["subject"] == "user"
        assert "source_path" in cand
        assert "source_hash" in cand
        assert "source_mtime" in cand


async def test_extract_facts_strips_markdown_fences(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("content", encoding="utf-8")

    # With structured output (response_schema), providers don't wrap in markdown fences.
    # This test verifies the new behavior works correctly - no fence stripping needed.
    router = _FakeRouter(
        {
            "facts": [
                {"content": "User fact one", "subject": "user", "confidence": 0.9},
                {"content": "User fact two", "subject": "user", "confidence": 0.8},
            ]
        }
    )
    result = (await _extract_unified(path, router))[0]
    assert len(result) == 2
    assert result[0]["content"] == "User fact one"
    assert result[1]["content"] == "User fact two"


async def test_extract_facts_non_json_returns_empty(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("content", encoding="utf-8")

    class _GarbageRouter(_FakeRouter):
        def _render(self) -> str:
            return "not json at all"

    assert (await _extract_unified(path, _GarbageRouter({"facts": []})))[0] == []


async def test_extract_facts_empty_file_returns_empty(tmp_path: Path) -> None:
    path = tmp_path / "empty.txt"
    path.write_text("   ", encoding="utf-8")
    router = _FakeRouter(["should never be called"])
    assert (await _extract_unified(path, router))[0] == []


# --- _read_text ------------------------------------------------------------


def test_read_text_pdf_uses_pypdf(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pytest.importorskip("pypdf")
    import pypdf

    class _FakePage:
        def extract_text(self) -> str:
            return "Hello bootstrap"

    class _FakeReader:
        def __init__(self, stream: str) -> None:
            self.pages = [_FakePage(), _FakePage()]

    monkeypatch.setattr(pypdf, "PdfReader", _FakeReader)
    path = tmp_path / "doc.pdf"
    path.write_bytes(b"%PDF-1.4 fake")
    # Regression guard: the PDF branch must import pypdf (it previously
    # imported pymupdf, which is not a dependency -> all PDFs were skipped).
    assert _read_text(path) == "Hello bootstrap\nHello bootstrap"


def test_read_text_pdf_missing_library_returns_empty(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import builtins

    real_import = builtins.__import__

    def _block_pypdf(name: str, *args: object, **kwargs: object) -> object:
        if name == "pypdf":
            raise ImportError("blocked for test")
        return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "__import__", _block_pypdf)
    path = tmp_path / "doc.pdf"
    path.write_bytes(b"%PDF-1.4 fake")
    assert _read_text(path) == ""


def test_read_text_docx(tmp_path: Path) -> None:
    pytest.importorskip("docx")
    from docx import Document

    path = tmp_path / "doc.docx"
    doc = Document()
    doc.add_paragraph("Keto meal plan")
    doc.add_paragraph("Second line")
    doc.save(str(path))
    assert _read_text(path) == "Keto meal plan\nSecond line"


def test_read_text_plain(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("line one\nline two", encoding="utf-8")
    assert _read_text(path) == "line one\nline two"


# --- _discover_files -------------------------------------------------------


def test_discover_files_skips_north_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    north = home / "Desktop" / "projects" / "north"
    (north / "skills" / "builtin").mkdir(parents=True)
    (north / "README.md").write_text("north readme", encoding="utf-8")
    (north / "skills" / "builtin" / "SKILL.md").write_text("skill", encoding="utf-8")
    other_readme = home / "Desktop" / "projects" / "other" / "README.md"
    other_readme.parent.mkdir(parents=True)
    other_readme.write_text("other", encoding="utf-8")
    # Non-README files inside project repos (AI-system docs, skill files,
    # build artifacts) are not personal facts — recursion into projects is
    # skipped; only README.md passes are collected.
    leak = home / "Desktop" / "projects" / "system_prompts_leaks" / "OpenAI" / "gpt.md"
    leak.parent.mkdir(parents=True)
    leak.write_text("system prompt", encoding="utf-8")
    notes = home / "Documents" / "notes.txt"
    notes.parent.mkdir(parents=True)
    notes.write_text("notes", encoding="utf-8")
    _fake_home(monkeypatch, home)

    paths = {str(p) for p in _discover_files()}
    assert str(north / "README.md") not in paths
    assert str(north / "skills" / "builtin" / "SKILL.md") not in paths
    assert str(home / "Desktop" / "projects" / "other" / "README.md") in paths
    assert str(leak) not in paths
    assert str(home / "Documents" / "notes.txt") in paths


def test_discover_files_skips_hidden_and_junk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    hidden = home / "Documents" / ".config" / "x.txt"
    hidden.parent.mkdir(parents=True)
    hidden.write_text("hidden", encoding="utf-8")
    junk = home / "Documents" / "node_modules" / "y.txt"
    junk.parent.mkdir(parents=True)
    junk.write_text("junk", encoding="utf-8")
    _fake_home(monkeypatch, home)
    assert _discover_files() == []


# --- run_bootstrap_if_needed -----------------------------------------------


async def test_bootstrap_skips_when_marker_exists(tmp_path: Path) -> None:
    north_home = tmp_path / "north_home"
    north_home.mkdir()
    (north_home / ".bootstrapped").touch()
    store = _FakeFactStore(bootstrap_count=0)
    router = _FakeRouter(["never"])
    await run_bootstrap_if_needed(_gateway(store, tmp_path), router, north_home)
    assert store.added == []


async def test_bootstrap_skips_when_facts_exist_and_no_progress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    (home / "Documents" / "a.txt").write_text(_DOCUMENT_TEXT, encoding="utf-8")
    _fake_home(monkeypatch, home)
    north_home = tmp_path / "north_home"
    north_home.mkdir()
    store = _FakeFactStore(bootstrap_count=7)
    router = _FakeRouter(["never"])
    await run_bootstrap_if_needed(_gateway(store, tmp_path), router, north_home)
    assert store.added == []
    assert (north_home / ".bootstrapped").exists()


async def test_bootstrap_runs_when_only_user_facts_exist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Facts learned from conversation must not block a first-ever bootstrap.
    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    (home / "Documents" / "a.txt").write_text(_DOCUMENT_TEXT, encoding="utf-8")
    _fake_home(monkeypatch, home)
    north_home = tmp_path / "north_home"
    north_home.mkdir()
    store = _FakeFactStore(bootstrap_count=0, other_count=12)
    router = _FakeRouter({"facts": [{"content": "User fact A", "subject": "user", "confidence": 0.9}]})
    await run_bootstrap_if_needed(_gateway(store, tmp_path), router, north_home)
    assert len(store.added) == 1
    assert (north_home / ".bootstrapped").exists()


async def test_bootstrap_resumes_interrupted_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    (home / "Documents" / "a.txt").write_text(_DOCUMENT_TEXT, encoding="utf-8")
    (home / "Documents" / "b.txt").write_text(_DOCUMENT_TEXT + "Second document.", encoding="utf-8")
    _fake_home(monkeypatch, home)
    north_home = tmp_path / "north_home"
    north_home.mkdir()
    # Simulate an interrupted run: a.txt already checkpointed, b.txt pending.
    _save_progress(north_home, [str((home / "Documents" / "a.txt").resolve())])
    store = _FakeFactStore(bootstrap_count=3)
    router = _FakeRouter({"facts": [{"content": "User likes B", "subject": "user", "confidence": 0.9}]})
    await run_bootstrap_if_needed(_gateway(store, tmp_path), router, north_home)
    assert len(store.added) == 1
    assert store.added[0][0] == "User likes B"
    assert store.added[0][1] in _TOPICS
    assert (north_home / ".bootstrapped").exists()
    assert not (north_home / ".bootstrap_progress.json").exists()


async def test_bootstrap_fresh_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    (home / "Documents" / "a.txt").write_text(_DOCUMENT_TEXT, encoding="utf-8")
    (home / "Documents" / "b.txt").write_text(_DOCUMENT_TEXT + "Second document.", encoding="utf-8")
    _fake_home(monkeypatch, home)
    north_home = tmp_path / "north_home"
    north_home.mkdir()
    store = _FakeFactStore(bootstrap_count=0)
    router = _FakeRouter(
        payloads=[
            {"facts": [{"content": "User fact A", "subject": "user", "confidence": 0.9}]},
            {"facts": [{"content": "User fact B", "subject": "user", "confidence": 0.8}]},
        ]
    )
    await run_bootstrap_if_needed(_gateway(store, tmp_path), router, north_home)
    assert len(store.added) == 2
    assert all(category in _TOPICS for _, category in store.added)
    # A file's facts carry their source and leave dating to the one-time pass.
    assert all(d["dates_checked"] is False and d["source_path"] for d in store.details)
    assert (north_home / ".bootstrapped").exists()
    assert not (north_home / ".bootstrap_progress.json").exists()


async def test_bootstrap_dedups_identical_facts_within_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Two files that yield the same fact (e.g. repeated copies of one PDF)
    # must store it once. Bootstrap forwards every extracted fact to the
    # store and adds no dedup of its own — FactStore's exact-match dedup
    # (which needs no embeddings) collapses the duplicates.
    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    (home / "Documents" / "a.txt").write_text(_DOCUMENT_TEXT, encoding="utf-8")
    (home / "Documents" / "b.txt").write_text(_DOCUMENT_TEXT + "Second document.", encoding="utf-8")
    _fake_home(monkeypatch, home)
    north_home = tmp_path / "north_home"
    north_home.mkdir()
    store = _FakeFactStore(bootstrap_count=0)
    router = _FakeRouter({"facts": [{"content": "User fact A", "subject": "user", "confidence": 0.9}]})
    await run_bootstrap_if_needed(_gateway(store, tmp_path), router, north_home)
    assert len(store.added) == 1
    assert store.added[0][0] == "User fact A"
    assert store.added[0][1] in _TOPICS


async def test_bootstrap_no_candidate_files_marks_done(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _fake_home(monkeypatch, home)
    north_home = tmp_path / "north_home"
    north_home.mkdir()
    store = _FakeFactStore(bootstrap_count=0)
    await run_bootstrap_if_needed(_gateway(store, tmp_path), _FakeRouter([]), north_home)
    assert (north_home / ".bootstrapped").exists()


async def test_bootstrap_none_fact_store(tmp_path: Path) -> None:
    north_home = tmp_path / "north_home"
    north_home.mkdir()
    await run_bootstrap_if_needed(_gateway(None, tmp_path), _FakeRouter([]), north_home)
    assert not (north_home / ".bootstrapped").exists()


# --- progress helpers ------------------------------------------------------


def test_progress_roundtrip(tmp_path: Path) -> None:
    north_home = tmp_path / "north_home"
    north_home.mkdir()
    completed = [
        {"path": "/a", "hash": "h1", "mtime": 1.0, "status": "completed"},
        {"path": "/b", "hash": "h2", "mtime": 2.0, "status": "completed"},
        {"path": "/c", "hash": "h3", "mtime": 3.0, "status": "completed"},
    ]
    _save_progress(north_home, completed)
    assert _load_progress(north_home) == completed


def test_progress_absent_is_none(tmp_path: Path) -> None:
    assert _load_progress(tmp_path) is None


def test_progress_corrupt_is_none(tmp_path: Path) -> None:
    path = tmp_path / ".bootstrap_progress.json"
    path.write_text("{not json", encoding="utf-8")
    assert _load_progress(tmp_path) is None


def test_rank_prefers_dense_small_files_over_huge_labs() -> None:
    """A small resume (.md) must outrank a huge lab dump (.pdf) within the same group."""
    from pathlib import Path as _P

    from bootstrap.onboarding import _rank_file

    home = _P.home()
    resume = home / "Documents" / "resume.md"
    lab = home / "Documents" / "lab05_complex.pdf"

    # Use monkeypatched-free comparison via stub files' attributes only.
    class _Stub:
        def __init__(self, p: _P, size: int) -> None:
            self._p = p
            self._size = size

        def resolve(self):
            return self._p

        @property
        def suffix(self):
            return self._p.suffix

        @property
        def stem(self):
            return self._p.stem

        def stat(self):
            import os

            return os.stat_result((0, 0, 0, 0, 0, 0, self._size, 0, 0, 0))

        def relative_to(self, other):
            return self._p.relative_to(other)

    r_resume = _rank_file(_Stub(resume, 200), "documents")
    r_lab = _rank_file(_Stub(lab, 3_000_000), "documents")
    # Lower tuple = higher priority.
    assert r_resume < r_lab


def test_denylist_skips_lab_and_key_files() -> None:
    """Files whose names contain noisy fragments must be excluded from discovery."""
    from bootstrap.onboarding import _DENY_PATH_FRAGMENTS

    bad = ["lab05_notes.txt", "alicePriv.txt", "complex.json", "system_prompts_leaks.md"]
    for name in bad:
        assert any(frag in name.lower() for frag in _DENY_PATH_FRAGMENTS), name


async def test_extract_profile_parses_sections(tmp_path: Path) -> None:
    """Extraction returns domain-grouped facts + a markdown summary."""

    payload = {
        "education": ["The user is a student at San Jose State University"],
        "jobs": ["The user is seeking software engineering roles"],
        "skills": ["Python", "SQL"],
        "finances": [],
        "health": [],
        "schedule": [],
        "preferences": [],
        "projects": ["The user maintains the north agent framework"],
    }
    router = _FakeRouter(payload=payload)
    src = tmp_path / "resume.md"
    src.write_text("Kushagra Bainsla")
    facts, md = await _extract_unified(src, router)
    contents = {f["content"] for f in facts}
    assert "The user is a student at San Jose State University" in contents
    assert "The user maintains the north agent framework" in contents
    assert "## Education" in md
    assert "## Projects" in md


# --- New Hardened ROI Triage Tests -----------------------------------------


def test_token_boundary_prevents_substring_false_positives() -> None:
    """Words like 'recv' or 'opencv' must NOT match 'cv'; 'syntax' must NOT match 'tax'."""
    from bootstrap.onboarding import _rank_file

    home = Path.home()
    recv_file = home / "Downloads" / "recv.txt"
    cv_file = home / "Downloads" / "my_cv.pdf"

    class _Stub:
        def __init__(self, p: Path, size: int = 1000) -> None:
            self._p = p
            self._size = size

        def resolve(self):
            return self._p

        @property
        def suffix(self):
            return self._p.suffix

        @property
        def stem(self):
            return self._p.stem

        def stat(self):
            import os

            return os.stat_result((0, 0, 0, 0, 0, 0, self._size, 0, 0, 0))

        def relative_to(self, other):
            return self._p.relative_to(other)

    rank_recv = _rank_file(_Stub(recv_file), "downloads", user_tokens=set())
    rank_cv = _rank_file(_Stub(cv_file), "downloads", user_tokens=set())

    # CV file has lower rank tuple (higher priority)
    assert rank_cv < rank_recv


def test_user_identity_boosts_user_named_resumes() -> None:
    """A file named 'Kushagra_Bainsla.pdf' must receive identity boost over generic notes."""
    from bootstrap.onboarding import _rank_file

    home = Path.home()
    user_file = home / "Downloads" / "Kushagra_Bainsla.pdf"
    generic_file = home / "Downloads" / "notes.txt"

    class _Stub:
        def __init__(self, p: Path, size: int = 1000) -> None:
            self._p = p
            self._size = size

        def resolve(self):
            return self._p

        @property
        def suffix(self):
            return self._p.suffix

        @property
        def stem(self):
            return self._p.stem

        def stat(self):
            import os

            return os.stat_result((0, 0, 0, 0, 0, 0, self._size, 0, 0, 0))

        def relative_to(self, other):
            return self._p.relative_to(other)

    user_tokens = {"kushagra", "bainsla"}
    rank_user_file = _rank_file(_Stub(user_file), "downloads", user_tokens=user_tokens)
    rank_generic = _rank_file(_Stub(generic_file), "downloads", user_tokens=user_tokens)

    # rank_user_file must be Group 0 with lower rank tuple
    assert rank_user_file[0] == 0
    assert rank_user_file < rank_generic


@pytest.mark.parametrize("kind", ["all models limited", "provider down", "no network"])
async def test_bootstrap_pauses_without_marker_on_rate_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    """When a model or the network is missing, bootstrap must NOT mark done (issue #131: each resource)."""
    from inference.exceptions import AllModelsRateLimitedError, ProviderUnavailableError

    error = {
        "all models limited": AllModelsRateLimitedError("All models busy"),
        "provider down": ProviderUnavailableError("502 from the provider"),
        "no network": ConnectionError("network is unreachable"),
    }[kind]

    class _RateLimitedRouter(_FakeRouter):
        async def complete(self, request: CompletionRequest) -> CompletionResponse:
            raise error

    # The waits between tries are not what this test checks: with them it took 21 s.
    monkeypatch.setattr("bootstrap.onboarding._RETRY_BACKOFF_SECONDS", 0.0)

    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    (home / "Documents" / "resume.md").write_text(_DOCUMENT_TEXT, encoding="utf-8")
    _fake_home(monkeypatch, home)

    north_home = tmp_path / "north_home"
    north_home.mkdir()
    store = _FakeFactStore(bootstrap_count=0)

    await run_bootstrap_if_needed(_gateway(store, tmp_path), _RateLimitedRouter(), north_home)

    # Must NOT have written .bootstrapped
    assert not (north_home / ".bootstrapped").exists()
    assert store.added == []


def test_survey_caps_repeated_versions_of_one_document(tmp_path: Path) -> None:
    """Seven versions of a resume are one document, and must not cost seven calls.

    Discovery deliberately hands over a pool without deduplicating - names alone
    cannot tell a variant from a different document - so the cap is the survey's
    job and is asserted here rather than on _discover_files.
    """
    paths = []
    for index in range(7):
        path = tmp_path / f"Kushagra_Bainsla_Resume_{2020 + index}.pdf"
        path.write_text(f"{_DOCUMENT_TEXT}\nVersion {index}.", encoding="utf-8")
        paths.append(path)

    report = survey_files(
        paths,
        read_text=lambda p: p.read_text(encoding="utf-8"),
        user_tokens={"kushagra", "bainsla"},
        budget=25,
    )

    assert [item.family for item in report.kept] == ["resume", "resume"]
    assert report.drop_reasons["surplus resume"] == 5


def test_startup_resumes_only_a_run_the_person_started(tmp_path: Path) -> None:
    assert not onboarding.bootstrap_paused(tmp_path)  # never started: wait for the person
    (tmp_path / onboarding._PROGRESS_FILE).write_text("[]")
    assert onboarding.bootstrap_paused(tmp_path)  # started and paused: finish it
    (tmp_path / onboarding._BOOTSTRAPPED_MARKER).write_text("done")
    assert not onboarding.bootstrap_paused(tmp_path)  # finished
