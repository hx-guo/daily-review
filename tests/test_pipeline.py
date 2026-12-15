import json
import re

import pytest

from gdr.models import IngestDay, Paper, RelevanceScore, make_item
from gdr.pipeline import (PartialFailure, enrich_seen, paper_dates,
                          repair_decisions, sync)
from gdr.sources.base import Source
from gdr.store import Store


class StubSource(Source):
    def __init__(self, papers):
        self._papers = papers

    def fetch(self, date):
        return list(self._papers)

    def fetch_recent(self, end_date, days):
        return list(self._papers)


def _paper(pid, title=None, published="2026-07-16", source="arxiv", doi=None,
           external_ids=None, pubdate=""):
    # Distinct per pid by default: paper_keys includes a normalised-title
    # identity, so a shared literal title would make unrelated fixture papers
    # collide as "the same paper" via title alone.
    return Paper(id=pid, source=source, title=title or f"GRB {pid}", authors=["A"],
                 abstract="abstract " * 40, categories=["astro-ph.HE"],
                 published=published, url=f"https://arxiv.org/abs/{pid}", doi=doi,
                 external_ids=external_ids or {}, pubdate=pubdate)


def _keyed_llm(fake_llm_factory, editorial="reject"):
    def editorial_response(user):
        paper_id = re.search(r"paper_id=([^ ]+)", user).group(1)
        if "第二位、更加怀疑" in user:
            return json.dumps({"paper_id": paper_id, "decision": "headline",
                               "title": "T", "evidence": "E", "impact": "I",
                               "reason": "R", "watchlist": ["w"]})
        return json.dumps({"paper_id": paper_id, "decision": editorial,
                           "reason": "理由。"})

    return fake_llm_factory({
        "主题标签与相关层级是两个独立判断": json.dumps({
            "layer": "core", "score": 90, "tags": ["GRB"], "relation": "direct",
            "core_path": "science", "evidence": "GRB 是主要研究对象", "reason": "核心"}),
        "综述卡片": json.dumps({"title_zh": "标题", "team": "A 等", "tldr": "t",
                              "review": "r", "highlight": "h", "relation": "—"}),
        "只复核下面这一篇文献": editorial_response,
        "第二位、更加怀疑": editorial_response,
    })


def _sync(store, papers, llm, run_date="2026-07-18"):
    return sync(run_date, StubSource(papers), llm, store,
                fetch_fulltext=lambda p, **k: "BODY", max_workers=2,
                fetch_dates=False, sleep=lambda s: None)


def test_sync_writes_one_file_keyed_by_the_run_date(tmp_path, fake_llm_factory):
    store = Store(tmp_path / "data")

    affected = _sync(store, [_paper("arxiv:1", published="2026-07-14"),
                             _paper("arxiv:1", published="2026-07-14")], # dup
                     _keyed_llm(fake_llm_factory))

    assert affected == ["2026-07-18"]
    assert store.list_ingest_dates() == ["2026-07-18"]
    day = store.load_ingest("2026-07-18")
    assert len(day.items) == 1                              # deduped
    assert day.items[0]["dates"]["ingested"] == "2026-07-18"
    assert day.items[0]["dates"]["preprint"] == "2026-07-14"
    assert day.items[0]["archive_date"] == "2026-07-14"     # archive axis is the paper's own date
    assert day.items[0]["decision"]["level"] == "reject"


def test_backfill_only_pays_for_the_new_paper(tmp_path, fake_llm_factory):
    """The whole point: adding 1 paper to a big day must not re-review the day."""
    store = Store(tmp_path / "data")
    old = [_paper(f"arxiv:{i}", published="2026-07-14") for i in range(8)]
    _sync(store, old, _keyed_llm(fake_llm_factory), run_date="2026-07-18")
    before = {p: (tmp_path / "data" / "ingest" / f"{p}.json").read_bytes()
              for p in store.list_ingest_dates()}

    llm = _keyed_llm(fake_llm_factory)
    _sync(store, old + [_paper("arxiv:new", published="2026-07-14")], llm,
          run_date="2026-07-19")

    editorial = [c for c in llm.calls if "只复核下面这一篇文献" in c["user"]]
    assert len(editorial) == 1                    # only the new paper was reviewed
    assert store.list_ingest_dates() == ["2026-07-18", "2026-07-19"]
    for date, blob in before.items():
        assert (tmp_path / "data" / "ingest" / f"{date}.json").read_bytes() == blob


def test_an_ads_paper_publishes_on_its_pubdate_not_the_day_ads_indexed_it(tmp_path):
    """A 2025-03 journal paper that ADS indexes in 2026-08 must not be dated
    2026-08: that would print the wrong 刊出 date and, with no preprint and no
    Crossref answer, archive it onto the wrong day for good."""
    paper = _paper("ads:1", source="ads", published="2026-08-05",
                   pubdate="2025-03-00")

    dates = paper_dates(paper, "2026-08-05", fetch_dates=False)

    assert dates["published"] == "2025-03"          # month precision preserved
    assert dates["published_precision"] == "month"
    assert dates["published_source"] == "ads-pubdate"


def test_an_ads_paper_with_no_pubdate_gets_no_published_date(tmp_path):
    """Better an empty field than a date the source never gave."""
    paper = _paper("ads:2", source="ads", published="2026-08-05")

    dates = paper_dates(paper, "2026-08-05", fetch_dates=False)

    assert dates["published"] == ""
    assert dates["published_precision"] == ""
    assert dates["published_source"] == ""


def test_a_second_sync_on_the_same_date_keeps_what_the_first_one_stored(
        tmp_path, fake_llm_factory):
    """Re-running a date (`gh workflow run`, GitHub's "re-run failed jobs", a
    second `run_daily.py --date`) must ADD to that day's file. The run only holds
    the papers that were fresh this time, so an unconditional write would drop the
    rest of the day -- and those papers stay in the seen index, so `sync` would
    never refetch them and `enrich_seen` could never locate them again."""
    store = Store(tmp_path / "data")
    first = [_paper(f"arxiv:{i}", published="2026-07-14") for i in range(3)]
    _sync(store, first, _keyed_llm(fake_llm_factory), run_date="2026-07-18")

    _sync(store, first + [_paper("arxiv:late", published="2026-07-14")],
          _keyed_llm(fake_llm_factory), run_date="2026-07-18")

    assert store.list_ingest_dates() == ["2026-07-18"]
    stored = store.load_ingest("2026-07-18").items
    assert sorted(it["paper"].id for it in stored) == [
        "arxiv:0", "arxiv:1", "arxiv:2", "arxiv:late"]


def test_enrich_merges_journal_dates_into_an_already_stored_paper(tmp_path):
    store = Store(tmp_path / "data")
    item = make_item(_paper("arxiv:1"), RelevanceScore(90, [], "core", "r"), None,
                     dates={"preprint": "2026-03-12", "ingested": "2026-07-18"})
    store.save_ingest(IngestDay("2026-07-18", [item]))
    store.mark_seen(["arxiv:1", "doi:10.1/x"], "2026-07-18")

    journal = _paper("ads:2026ApJ", source="ads", doi="10.1/x",
                     external_ids={"arxiv": "1", "doi": "10.1/x",
                                   "ads": "2026ApJ"},
                     published="2026-07-16", pubdate="2026-07-08")
    n = enrich_seen([journal], store, fetch_dates=False)

    stored = store.load_ingest("2026-07-18").items[0]
    assert n == 1
    assert stored["paper"].doi == "10.1/x"
    assert stored["paper"].external_ids["ads"] == "2026ApJ"
    assert stored["archive_date"] == "2026-03-12"        # archive day never moves
    assert stored["decision"] is None                    # never re-reviewed
    # The ADS record states its own publication date, so the merge lands one even
    # without Crossref -- and it is the journal's date, not the ADS entry day.
    assert stored["dates"]["published"] == "2026-07-08"
    assert stored["dates"]["published_precision"] == "day"
    assert stored["dates"]["published_source"] == "ads-pubdate"


def _explode(*args, **kwargs):
    raise AssertionError("enrich_seen must not hit the network here")


def test_enrich_asks_for_nothing_when_the_journal_dates_are_already_complete(
        tmp_path, monkeypatch):
    """Around 160 already-seen papers pass through here on every run. One whose
    five journal fields are all filled has nothing left to learn, so it must cost
    no request at all -- not even with fetching enabled."""
    monkeypatch.setattr("gdr.pipeline.fetch_crossref_dates", _explode)
    monkeypatch.setattr("gdr.pipeline.fetch_arxiv_v1_date", _explode)
    store = Store(tmp_path / "data")
    item = make_item(_paper("arxiv:1", doi="10.1/x"),
                     RelevanceScore(90, [], "core", "r"), None,
                     dates={"preprint": "2026-03-12", "accepted": "2026-06-21",
                            "published": "2026-07-08", "published_precision": "day",
                            "published_source": "crossref-online",
                            "received": "2026-02-26", "ingested": "2026-07-18"})
    store.save_ingest(IngestDay("2026-07-18", [item]))
    store.mark_seen(["arxiv:1"], "2026-07-18")

    assert enrich_seen([_paper("arxiv:1", doi="10.1/x")], store) == 1


def test_enrich_never_looks_up_the_preprint_date(tmp_path, monkeypatch):
    """The arXiv v1 lookup is pure waste on this path: `archive_date` is fixed at
    first ingest and never recomputed, so a preprint date learned now could only
    contradict it -- it is excluded from the merge, and always was."""
    monkeypatch.setattr("gdr.pipeline.fetch_arxiv_v1_date", _explode)
    monkeypatch.setattr("gdr.pipeline.fetch_crossref_dates",
                        lambda doi, **kw: {"published": "2026-07-08",
                                           "published_precision": "day",
                                           "published_source": "crossref-online"})
    store = Store(tmp_path / "data")
    item = make_item(_paper("arxiv:1", doi="10.1/x"),
                     RelevanceScore(90, [], "core", "r"), None,
                     dates={"preprint": "2026-03-12", "ingested": "2026-07-18"})
    store.save_ingest(IngestDay("2026-07-18", [item]))
    store.mark_seen(["arxiv:1"], "2026-07-18")

    incoming = _paper("ads:2026ApJ", source="ads", doi="10.1/x",
                      external_ids={"arxiv": "1", "doi": "10.1/x"})
    assert enrich_seen([incoming], store) == 1

    stored = store.load_ingest("2026-07-18").items[0]
    assert stored["dates"]["published"] == "2026-07-08"   # Crossref still merged
    assert stored["dates"]["preprint"] == "2026-03-12"    # ...and untouched
    assert stored["archive_date"] == "2026-03-12"


def test_enrich_does_not_rewrite_the_file_when_nothing_changed(tmp_path):
    store = Store(tmp_path / "data")
    item = make_item(_paper("arxiv:9"), RelevanceScore(90, [], "core", "r"), None,
                     dates={"preprint": "2026-03-12", "ingested": "2026-07-18"})
    store.save_ingest(IngestDay("2026-07-18", [item]))
    store.mark_seen(["arxiv:9"], "2026-07-18")

    rewrites = []
    original_save = store.save_ingest

    def spy(day):
        rewrites.append(day.ingested)
        return original_save(day)

    store.save_ingest = spy

    same_paper = _paper("arxiv:9")   # nothing new: same id, no doi/external_ids/dates to add
    n = enrich_seen([same_paper], store, fetch_dates=False)

    assert n == 1          # still matched an already-stored paper
    assert rewrites == []  # ...but nothing changed, so the file was never rewritten


def test_failed_decision_still_stores_the_paper_and_is_repaired_next_run(
        tmp_path, fake_llm_factory):
    store = Store(tmp_path / "data")
    broken = fake_llm_factory({
        "主题标签与相关层级是两个独立判断": json.dumps({
            "layer": "core", "score": 90, "tags": ["GRB"], "relation": "direct",
            "core_path": "science", "evidence": "e", "reason": "核心"}),
        "综述卡片": json.dumps({"title_zh": "标题", "team": "A", "tldr": "t",
                              "review": "r", "highlight": "h", "relation": "—"}),
        "只复核下面这一篇文献": "not json",
    })

    sync("2026-07-18", StubSource([_paper("arxiv:1")]), broken, store,
         fetch_fulltext=lambda p, **k: "BODY", max_workers=1, fetch_dates=False,
         sleep=lambda s: None)

    stored = store.load_ingest("2026-07-18").items[0]
    assert stored["decision"] is None
    assert stored["review_attempts"] == 1
    assert stored["decision_final"] is False

    repaired = repair_decisions(store, _keyed_llm(fake_llm_factory))

    assert repaired == 1
    assert store.load_ingest("2026-07-18").items[0]["decision"]["level"] == "reject"


def test_repair_gives_up_after_the_configured_number_of_rounds(
        tmp_path, fake_llm_factory):
    store = Store(tmp_path / "data")
    item = make_item(_paper("arxiv:1"), RelevanceScore(90, [], "core", "r"), None,
                     dates={"ingested": "2026-07-18"})
    item["review_attempts"] = 2
    store.save_ingest(IngestDay("2026-07-18", [item]))
    broken = fake_llm_factory({"只复核下面这一篇文献": "not json"})

    assert repair_decisions(store, broken, sleep=lambda s: None) == 0

    stored = store.load_ingest("2026-07-18").items[0]
    assert stored["review_attempts"] == 3
    assert stored["decision_final"] is True

    # never tried again -- and defensively stubbed so a future regression here
    # fails fast instead of burning ~151s of real editorial backoff.
    assert repair_decisions(store, broken, sleep=lambda s: None) == 0


def test_sync_skips_already_seen_without_reprocessing(tmp_path, fake_llm_factory):
    store = Store(tmp_path / "data")
    store.mark_seen(["arxiv:1"], "2026-07-17")
    llm = _keyed_llm(fake_llm_factory)

    assert _sync(store, [_paper("arxiv:1")], llm) == []
    assert not any("综述卡片" in c["user"] for c in llm.calls)


def test_sync_does_not_duplicate_a_paper_already_stored_but_not_yet_marked_seen(
        tmp_path, fake_llm_factory):
    """Simulates a crash between save_ingest() and mark_seen(): the paper is
    already on disk, but the seen index was never updated to reflect it. The
    next sync must not treat it as brand new -- no reprocessing, no second
    stored copy."""
    store = Store(tmp_path / "data")
    paper = _paper("arxiv:1", published="2026-07-14")
    item = make_item(paper, RelevanceScore(90, [], "core", "r"), None,
                     dates={"ingested": "2026-07-18"})
    store.save_ingest(IngestDay("2026-07-18", [item]))
    # seen index deliberately left untouched -- this is the crash state.

    llm = _keyed_llm(fake_llm_factory)
    affected = _sync(store, [paper], llm, run_date="2026-07-19")

    assert affected == []
    assert store.list_ingest_dates() == ["2026-07-18"]   # no second copy written
    assert llm.calls == []                                # not reprocessed at all
    # ...and it is now in the seen index, pointing at the file that holds it:
    # without that dated entry enrich_seen could never locate it, so the paper
    # would be safe from re-review but frozen without its journal dates.
    assert store.locate("arxiv:1") == "2026-07-18"


def test_sync_marks_a_stored_but_unseen_paper_seen_with_its_stored_day(
        tmp_path, fake_llm_factory):
    """Same crash state, but with the one-time identity migration already done —
    so it is the stored-papers guard, not `ensure_seen_identities`, that catches
    the paper. It must still come out of the run locatable."""
    store = Store(tmp_path / "data")
    store.ensure_seen_identities()          # an earlier run already migrated
    paper = _paper("arxiv:1", published="2026-07-14")
    item = make_item(paper, RelevanceScore(90, [], "core", "r"), None,
                     dates={"preprint": "2026-07-14", "ingested": "2026-07-18"})
    store.save_ingest(IngestDay("2026-07-18", [item]))

    llm = _keyed_llm(fake_llm_factory)
    assert _sync(store, [paper], llm, run_date="2026-07-19") == []

    assert llm.calls == []
    assert store.locate("arxiv:1") == "2026-07-18"


class _DeadLLM:
    """Every call fails the way opencode's RegionError did on 2026-08-03."""

    def complete(self, *a, **k):
        raise RuntimeError("Error code: 403 - RegionError")


def test_sync_fails_loudly_when_every_fresh_paper_fails(tmp_path):
    # A whole-pipeline outage must not look like a quiet day: on 2026-08-03
    # opencode started 403-ing the triage model, every paper was skipped by the
    # per-paper handler, and the workflow stayed green for 17 days.
    store = Store(tmp_path / "data")
    papers = [_paper("2608.1"), _paper("2608.2"), _paper("2608.3")]

    with pytest.raises(RuntimeError, match="403"):
        _sync(store, papers, _DeadLLM())


class _ForbiddenModelLLM:
    """HEPAI on 2026-12-07: the SDK text is a bare status, the reason is in the body."""

    def complete(self, *a, **k):
        exc = RuntimeError("Error code: 403")
        exc.body = {"detail": {"error": "api_key_model_forbidden"}}
        raise exc


def test_sync_outage_names_the_upstream_reason(tmp_path, capsys):
    store = Store(tmp_path / "data")
    papers = [_paper("2612.1"), _paper("2612.2")]

    with pytest.raises(RuntimeError, match="api_key_model_forbidden"):
        _sync(store, papers, _ForbiddenModelLLM())

    assert "api_key_model_forbidden" in capsys.readouterr().err


class _FlakyLLM:
    """Delegates, but fails every call that mentions one paper."""

    def __init__(self, inner, doomed):
        self._inner = inner
        self._doomed = [doomed] if isinstance(doomed, str) else list(doomed)

    def complete(self, *a, **k):
        blob = " ".join([str(x) for x in a] + [str(v) for v in k.values()])
        if any(d in blob for d in self._doomed):
            raise RuntimeError("boom")
        return self._inner.complete(*a, **k)


def test_sync_stores_the_survivors_when_only_one_paper_fails(tmp_path, fake_llm_factory):
    # The all-failed guard must not fire on ordinary per-paper flakiness.
    store = Store(tmp_path / "data")
    papers = [_paper("2608.1"), _paper("2608.2"), _paper("2608.3")]
    llm = _FlakyLLM(_keyed_llm(fake_llm_factory), "2608.2")

    _sync(store, papers, llm)

    stored = {it["paper"].id for it in store.load_ingest("2026-07-18").items}
    assert stored == {"2608.1", "2608.3"}


def test_sync_flags_a_partial_outage_after_storing_the_survivors(
        tmp_path, fake_llm_factory):
    # 2026-09-16: the account drained mid-run, 211 of 288 papers were lost, and
    # the run still went green because *some* papers made it. The survivors have
    # to reach disk, and the run still has to go red.
    store = Store(tmp_path / "data")
    papers = [_paper(f"2609.{i}") for i in range(10)]
    doomed = [f"2609.{i}" for i in range(6)]
    llm = _FlakyLLM(_keyed_llm(fake_llm_factory), doomed)

    with pytest.raises(PartialFailure) as caught:
        _sync(store, papers, llm)

    assert (caught.value.failed, caught.value.fresh) == (6, 10)
    stored = {it["paper"].id for it in store.load_ingest("2026-07-18").items}
    assert stored == {"2609.6", "2609.7", "2609.8", "2609.9"}


def test_sync_stays_quiet_when_too_few_papers_failed(tmp_path, fake_llm_factory):
    # 4 of 10 is over the ratio but under the absolute floor -- ordinary
    # flakiness on a thin day must not cry outage.
    store = Store(tmp_path / "data")
    papers = [_paper(f"2609.{i}") for i in range(10)]
    llm = _FlakyLLM(_keyed_llm(fake_llm_factory), [f"2609.{i}" for i in range(4)])

    _sync(store, papers, llm)

    assert len(store.load_ingest("2026-07-18").items) == 6


def test_sync_stays_quiet_when_the_failed_share_is_small(tmp_path, fake_llm_factory):
    # 5 of 40 clears the absolute floor but is well under the ratio.
    store = Store(tmp_path / "data")
    papers = [_paper(f"2609.{i:03d}") for i in range(40)]
    llm = _FlakyLLM(_keyed_llm(fake_llm_factory), [f"2609.{i:03d}" for i in range(5)])

    _sync(store, papers, llm)

    assert len(store.load_ingest("2026-07-18").items) == 35
