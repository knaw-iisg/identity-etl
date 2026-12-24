"""Exercises classify_uri against hand-built data -- no real entity data,
no network access."""
from __future__ import annotations

from identity_etl.mint_all_entities import classify_uri


def test_classify_known_schemes():
    assert classify_uri("https://iisg.amsterdam/authority/person/123") == "authority"
    assert classify_uri("https://iisg.amsterdam/authority/organization/456") == "authority"
    assert classify_uri("https://orcid.org/0000-0003-3902-3720") == "orcid"
    assert classify_uri("https://ror.org/05dq4pp56") == "ror"
    assert classify_uri("https://viaf.org/viaf/159839532") == "viaf"
    assert classify_uri("https://isni.org/isni/0000000403695151") == "isni"
    assert classify_uri("https://d-nb.info/gnd/1004926-5") == "gnd"
    assert classify_uri("https://id.loc.gov/authorities/names/no88006177") == "lcauth"


def test_classify_unrecognized_scheme_is_none():
    # dataverse-etl's own locally-minted fragment/fallback URIs, and
    # orcid-etl's urn: fallback for organizations with no ROR -- neither
    # means anything to an external system.
    assert classify_uri("https://iisg.amsterdam/id/dataset/10.34894/X#creator-abc123") is None
    assert classify_uri("urn:orcidgraph:org:some-institute") is None
    assert classify_uri("https://iisg.amsterdam/dataverse/knaw#org-abc123") is None


# --- archive headings join the entry authorities-etl linked them to ---

from identity_etl.mint_all_entities import normalize_identifier, plan_mint  # noqa: E402
from identity_etl.pipeline import IdentifierIndex  # noqa: E402

AN = "https://iisg.amsterdam/id/archive-name/"
AUTH = "https://iisg.amsterdam/authority/person/"


def _plan(rows, links, entries):
    return plan_mint(rows, links, entries, IdentifierIndex(entries))


def test_classify_archive_name():
    assert classify_uri(AN + "persname-5c07f0690b03395b") == "archive_name"


def test_normalize_identifier():
    assert normalize_identifier("http://viaf.org/viaf/49228757") == "https://viaf.org/viaf/49228757"
    assert normalize_identifier("http://www.wikidata.org/entity/Q9061") == "https://www.wikidata.org/wiki/Q9061"
    assert normalize_identifier(AUTH + "1") == AUTH + "1"


def test_heading_joins_existing_authority_entry():
    entries = [{"id": 7, "name": "Marx, Karl", "type": "Person", "authority": AUTH + "153540"}]
    rows = [{"uri": AN + "persname-a", "type": "Person", "name": "Marx, Karl"}]
    new, merges = _plan(rows, {AN + "persname-a": [AUTH + "153540"]}, entries)
    assert new == []
    assert merges == {7: {"archive_name": AN + "persname-a"}}


def test_heading_joins_via_viaf_spelled_differently():
    entries = [{"id": 3, "name": "Engels", "type": "Person", "viaf": "https://viaf.org/viaf/68928644"}]
    rows = [{"uri": AN + "persname-b", "type": "Person", "name": "Engels, Friedrich"}]
    new, merges = _plan(rows, {AN + "persname-b": ["http://viaf.org/viaf/68928644"]}, entries)
    assert new == [] and merges == {3: {"archive_name": AN + "persname-b"}}


def test_heading_joins_authority_minted_in_same_run():
    # archive headings sort last, whatever order the endpoint returns
    rows = [
        {"uri": AN + "persname-a", "type": "Person", "name": "Marx, Karl"},
        {"uri": AUTH + "153540", "type": "Person", "name": "Marx, Karl"},
    ]
    new, merges = _plan(rows, {AN + "persname-a": [AUTH + "153540"]}, [])
    assert merges == {}
    assert new == [{"id": 1, "name": "Marx, Karl", "type": "Person",
                    "authority": AUTH + "153540", "archive_name": AN + "persname-a"}]


def test_unlinked_or_mismatched_heading_gets_own_entry():
    entries = [{"id": 1, "name": "IISG", "type": "Organization", "authority": AUTH + "9"}]
    rows = [
        {"uri": AN + "persname-x", "type": "Person", "name": "Nobody"},       # no link
        {"uri": AN + "persname-y", "type": "Person", "name": "Odd"},          # links to an Organization
    ]
    new, merges = _plan(rows, {AN + "persname-y": [AUTH + "9"]}, entries)
    assert merges == {}
    assert [e["archive_name"] for e in new] == [AN + "persname-x", AN + "persname-y"]
    assert [e["id"] for e in new] == [2, 3]


def test_second_heading_for_one_entry_gets_own_entry():
    entries = [{"id": 1, "name": "X", "type": "Person", "authority": AUTH + "1"}]
    rows = [{"uri": AN + "persname-1", "type": "Person", "name": "X"},
            {"uri": AN + "persname-2", "type": "Person", "name": "X."}]
    links = {AN + "persname-1": [AUTH + "1"], AN + "persname-2": [AUTH + "1"]}
    new, merges = _plan(rows, links, entries)
    assert merges == {1: {"archive_name": AN + "persname-1"}}
    assert [e["archive_name"] for e in new] == [AN + "persname-2"]


def test_known_heading_is_skipped_on_rerun():
    entries = [{"id": 1, "name": "X", "type": "Person", "authority": AUTH + "1", "archive_name": AN + "persname-1"}]
    rows = [{"uri": AN + "persname-1", "type": "Person", "name": "X"}, {"uri": AUTH + "1", "type": "Person", "name": "X"}]
    assert _plan(rows, {AN + "persname-1": [AUTH + "1"]}, entries) == ([], {})


def test_authority_link_wins_and_next_owner_is_tried():
    entries = [
        {"id": 1, "name": "Man, H. de", "type": "Person", "viaf": "https://viaf.org/viaf/5", "archive_name": AN + "persname-old"},
        {"id": 2, "name": "Man, Hendrik de", "type": "Person", "authority": AUTH + "2"},
        {"id": 3, "name": "Man, Hendrik de", "type": "Person", "authority": AUTH + "3"},
    ]
    rows = [{"uri": AN + "persname-new", "type": "Person", "name": "Man, Hendrik de"}]
    # entry 1 is taken; of the two authorities the lower URI comes first
    links = {AN + "persname-new": ["http://viaf.org/viaf/5", AUTH + "3", AUTH + "2"]}
    assert _plan(rows, links, entries) == ([], {2: {"archive_name": AN + "persname-new"}})


def test_merged_heading_is_written_and_built(tmp_path):
    import yaml
    from rdflib import URIRef
    from identity_etl.pipeline import SDO, apply_merges, build_graph, format_entry_yaml

    path = tmp_path / "identities.yaml"
    path.write_text(format_entry_yaml({"id": 7, "name": "Marx, Karl", "type": "Person", "authority": AUTH + "153540"}) + "\n\n")
    apply_merges(path, {7: {"archive_name": AN + "persname-a"}})
    entries = yaml.safe_load(path.read_text())
    assert entries[0]["archive_name"] == AN + "persname-a"
    g = build_graph(entries)
    hub = URIRef("https://iisg.amsterdam/id/7")
    assert (URIRef(AN + "persname-a"), SDO.sameAs, hub) in g
    assert (hub, SDO.sameAs, URIRef(AUTH + "153540")) in g
