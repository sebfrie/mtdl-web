import re
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from conftest import FULL_EXTRACT
from fastapi.testclient import TestClient
from test_app import Internet, settings_for
from test_downloads import MediaServer, running_app

from mtdl_web.app import create_app
from mtdl_web.filmlist.parser import open_filmlist
from mtdl_web.filmlist.store import FilmStore, match_expression
from mtdl_web.models import Film, Scope
from mtdl_web.query import Query, parse
from mtdl_web.text import index_text, search_text


def test_the_examples_of_the_mediathekviewweb_help() -> None:
    assert parse("!ard !wdr #tatort >80") == Query(
        channels=(("ard",), ("wdr",)), topics=(("tatort",),), min_seconds=4800
    )
    assert parse("!zdfinfo #weltall #universum >30") == Query(
        channels=(("zdfinfo",),), topics=(("weltall",), ("universum",)), min_seconds=1800
    )
    assert parse("!tagesschau24 <10") == Query(channels=(("tagesschau24",),), max_seconds=600)
    assert parse("!ARD !NDR #sturm,der,liebe #rote,rosen") == Query(
        channels=(("ard",), ("ndr",)), topics=(("sturm", "der", "liebe"), ("rote", "rosen"))
    )
    assert parse("+Schokolade *Berlin Nachrichten") == Query(
        words=("nachrichten",), titles=(("schokolade",),), descriptions=(("berlin",),)
    )


def test_what_the_parser_leaves_out() -> None:
    assert parse("Das Gipfeltreffen") == Query(words=("das", "gipfeltreffen"))
    # empty selectors and bounds without a number fall away; ",," stays a word without letters (ignored by the search)
    assert parse("  ! # + * ,, > <abc >1,5 <inf") == Query(words=(",,",), min_seconds=90)
    assert parse(">1e400 <-5").min_seconds is None and parse("<-5").max_seconds is None
    assert parse(">99999999").min_seconds == 100_000 * 60
    assert Query().empty and parse("!!").empty is False and not parse(">0").empty


def test_exclusions() -> None:
    assert parse('#tatort -Münster mord -"Klare Sprache" >80') == Query(
        words=("mord",),
        topics=(("tatort",),),
        min_seconds=4800,
        excluded=(("words", "münster"),),
        excluded_phrases=(("words", "klare sprache"),),
    )
    assert parse('!zdf -!ZDFinfo -#sturm,der,liebe -#"Rote Rosen" -!"zdf"') == Query(
        channels=(("zdf",),),
        excluded=(("channels", "zdfinfo"), ("topics", "sturm,der,liebe")),
        excluded_phrases=(("topics", "rote rosen"), ("channels", "zdf")),
    )
    assert parse('-+Mord -*berlin -+"Folge 1" -*"im Studio"') == Query(
        excluded=(("titles", "mord"), ("descriptions", "berlin")),
        excluded_phrases=(("titles", "folge 1"), ("descriptions", "im studio")),
    )
    assert parse("-„klare sprache“ mord").excluded_phrases == (("words", "klare sprache"),)  # as phones type it
    assert parse('mord -"klare spr') == Query(
        words=("mord",), excluded_phrases=(("words", "klare spr"),)
    )  # still typing
    # a hyphen inside a word or on its own excludes nothing, neither do empty quotes
    assert parse('ku-damm nord - süd -"" -" "') == Query(words=("ku-damm", "nord", "-", "süd"))


def _has(text: str, words: tuple[str, ...]) -> bool:
    tokens = re.findall(r"[^\W_]+", index_text(text))
    return all(any(t.startswith(w) for t in tokens) for w in re.findall(r"[^\W_]+", search_text(" ".join(words))))


def _has_phrase(text: str, phrase: str) -> bool:
    tokens, wanted = (re.findall(r"[^\W_]+", search_text(t)) for t in (text, phrase))
    return any(tokens[i : i + len(wanted)] == wanted for i in range(len(tokens)))


def _oracle(films: list[Film], text: str) -> set[int]:
    """The syntax in plain Python, to cross-check FTS5 and SQL."""
    q = parse(text)
    fields = (("channel", q.channels), ("topic", q.topics), ("title", q.titles), ("description", q.descriptions))
    hits = set()
    for f in films:
        free = f.title if q.topics else f"{f.topic} {f.title}"
        if q.words and not _has(free, q.words):
            continue
        if not all(any(_has(getattr(f, field), g) for g in groups) for field, groups in fields if groups):
            continue
        if q.min_seconds is not None and (f.duration is None or f.duration < q.min_seconds):
            continue
        if q.max_seconds is not None and (f.duration is None or f.duration > q.max_seconds):
            continue
        places = {
            "words": (f.topic, f.title),
            "channels": (f.channel,),
            "topics": (f.topic,),
            "titles": (f.title,),
            "descriptions": (f.description,),
        }
        if any(_has(" ".join(places[at]), (word,)) for at, word in q.excluded):
            continue
        if any(_has_phrase(text, phrase) for at, phrase in q.excluded_phrases for text in places[at]):
            continue
        hits.add(f.id)
    return hits


@pytest.fixture
def store(tmp_path: Path) -> Iterator[FilmStore]:
    with FilmStore(tmp_path / "films.sqlite", index_description=True) as s, open_filmlist(FULL_EXTRACT) as reader:
        s.import_full(reader)
        yield s


QUERIES = [
    "#das,gipfeltreffen",
    "#gipfeltreffen !mdr",
    "#gipfeltreffen !ard !br",
    "!mdr das beste",
    "#werwölfe +folge,3",
    "#werwolfe +folge !br >20",
    "!3sat <5",
    "!arte.de",
    "!zdf",
    "*sträter",
    "gipfeltreffen >25 <31",
    "#phoenix #37,grad",
    "!nonsense",
    "das gipfeltreffen -dass",
    'das gipfeltreffen -"das gipfeltreffen"',
    'gipfeltreffen -"gipfeltreffen das"',
    "-gipfeltreffen",
    "!mdr -gipfeltreffen",
    "#gipfeltreffen -das -phoenix",
    'werwölfe -"folge 1"',
    '-"die größten rätsel der geschichte" werwölfe',
    '#das,gipfeltreffen -"jetzt wird\'s deep" -gesüßte',
    "gipfeltreffen -!mdr -!3sat",
    "!zdf -!zdfinfo",
    'gipfeltreffen -!"zdf"',
    "-!arte.de",
    "gipfeltreffen -#das,gipfeltreffen -!phoenix",
    'gipfeltreffen -#"das gipfeltreffen"',
    '-#"die größten rätsel der geschichte" werwölfe -folge',
    "gipfeltreffen -+gipfeltreffen",
    'werwölfe -+"folge 1" -+spezial',
    "#gipfeltreffen -*sträter",
    'gipfeltreffen -*"torsten sträter" -+best,of',
    "-*sträter -*könig -!zdf",
]


@pytest.mark.parametrize("text", QUERIES)
def test_local_search_agrees_with_plain_python(store: FilmStore, extract_films: list[Film], text: str) -> None:
    result = store.search(text, limit=1000)
    assert {f.id for f in result.films} == _oracle(extract_films, text), text
    assert result.total == len(result.films)


def test_selectors_on_the_reference_case(store: FilmStore) -> None:
    assert store.search("das gipfeltreffen").total == 35  # unchanged without selectors
    topic = store.search("#das,gipfeltreffen", limit=100).films
    assert len(topic) == 25 and {f.topic for f in topic} == {"Das Gipfeltreffen"}
    numbered = store.search("#das,gipfeltreffen +folge", limit=100).films
    assert numbered == [f for f in topic if _has(f.title, ("folge",))]
    assert {f.channel for f in store.search("!arte", limit=100).films} == {"ARTE.DE", "ARTE.FR"}
    assert {f.channel for f in store.search("!arte.de", limit=100).films} == {"ARTE.DE"}
    assert store.search("!nonsense").total == 0


def test_what_exclusions_leave_out(store: FilmStore) -> None:
    def titles(query: str, scope: Scope = "topic_title") -> set[str]:
        return {f.title for f in store.search(query, scope=scope, limit=1000).films}

    gone = titles("werwölfe") - titles('werwölfe -"folge 1"')
    assert gone and all(t.startswith("Folge 1:") for t in gone)  # whole words: "Folge 10" stays
    # the index holds "größten" and "wird's" several times over; the phrase still matches
    assert titles("größten") and not titles('größten -"größten rätsel"')
    assert titles("deep") - titles('deep -"wird\'s deep"') == {"Jetzt wird's deep (42)"}
    # exclusions look where the search looks
    assert not titles("#gipfeltreffen -gipfeltreffen") and titles("+folge -werwölfe", "title")
    assert len(titles("gipfeltreffen -sträter", "all")) < len(titles("gipfeltreffen -sträter"))


def test_channels_and_topics_can_be_left_out(store: FilmStore) -> None:
    def seen(query: str) -> tuple[set[str], set[str]]:
        films = store.search(query, limit=1000).films
        return {f.channel for f in films}, {f.topic for f in films}

    everything = seen("")
    assert {"ZDF", "ZDFinfo"} <= seen("!zdf")[0]
    assert seen("-!zdf")[0] == everything[0] - seen("!zdf")[0]  # as "!zdf", so without ZDFinfo too
    assert "ZDFinfo" in seen('!zdf -!"zdf"')[0] and "ZDF" not in seen('!zdf -!"zdf"')[0]
    assert seen('-#"das gipfeltreffen"')[1] == everything[1] - {"Das Gipfeltreffen"}
    assert store.search("gipfeltreffen -#das,gipfeltreffen").total < store.search("gipfeltreffen").total
    # an unknown channel or nothing to look for excludes nothing, not everything
    assert store.search('-!nonsense -!"nonsense" -!,, -!"-" -#,, -#"-"').total == 220
    # only the topic counts: a title that names it stays
    assert any("Gipfeltreffen" in f.title for f in store.search("-#gipfeltreffen", limit=1000).films)


def test_titles_and_descriptions_can_be_left_out(store: FilmStore) -> None:
    show = store.search("#das,gipfeltreffen", limit=1000).films
    # the topic does not count for the title, nor the title for the description
    assert store.search("#das,gipfeltreffen -+gipfeltreffen", limit=1000).films == [
        f for f in show if "gipfeltreffen" not in f.title.lower()
    ]
    without = store.search("#das,gipfeltreffen -*sträter", limit=1000).films
    assert without == [f for f in show if "sträter" not in f.description.lower()] and 0 < len(without) < len(show)
    assert store.search('#das,gipfeltreffen -*"sträter torsten"').total == len(show)  # the order counts


@pytest.mark.parametrize("text", ["*sträter", "-*sträter", '-*"torsten sträter"'])
def test_descriptions_need_their_index(tmp_path: Path, text: str) -> None:
    with FilmStore(tmp_path / "films.sqlite", index_description=False) as store:
        with pytest.raises(ValueError):
            store.search(text)
        assert store.search("-!ard -#a -+b -c").total == 0  # the other exclusions work without


def test_the_api_and_subscriptions_understand_the_syntax(tmp_path: Path, extract_films: list[Film]) -> None:
    text = "!mdr #das,gipfeltreffen >20"
    expected = _oracle(extract_films, text)
    with running_app(tmp_path, MediaServer()) as api:
        found = api.get("/api/v1/search", params={"q": text, "limit": 1000}).json()
        assert {int(f["id"]) for f in found["films"]} == expected and found["total"] == len(expected)
        draft = {"name": "Gipfeltreffen", "query": text, "conditions": []}
        preview = api.post("/api/v1/subscriptions/preview", json=draft).json()
        assert len(preview["items"]) == len(expected)


def test_query_words_are_folded_like_the_index() -> None:
    istanbul = chr(0x130) + "stanbul"  # "İ".lower() is "i" plus a combining dot
    assert match_expression(istanbul) == '{topic title} : ("istanbul"*)'
    assert match_expression("Ko" + chr(0x308) + "ln") == match_expression("Köln") == '{topic title} : ("köln"*)'


def test_subscriptions_check_their_query_before_anything_is_saved(tmp_path: Path) -> None:
    internet = Internet()
    app = create_app(
        settings_for(tmp_path, index_description=False),
        transport=httpx.MockTransport(internet.handler),
        background=False,
    )
    with TestClient(app) as api:
        for query in ("#tatort *münster", "#tatort -*münster"):
            draft: dict[str, object] = {"name": "Tatort Münster", "query": query, "conditions": []}
            for answer in (
                api.post("/api/v1/subscriptions/preview", json=draft),
                api.post("/api/v1/subscriptions", json={**draft, "skip_existing": True}),
                api.get("/api/v1/search", params={"q": query}),
            ):
                assert (answer.status_code, answer.json()["detail"]["code"]) == (400, "description_search_unavailable")
        assert api.get("/api/v1/subscriptions").json() == []  # nothing half saved
