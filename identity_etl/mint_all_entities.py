"""Command-line entry point: ``python -m identity_etl.mint_all_entities``.

Mints an IISG id for *every* distinct sdo:Person/sdo:Organization node
anywhere in the merged knowledge graph -- archive, biblio, dataverse,
findingaid, authorities, orcid, events -- regardless of whether that node
already carries a recognized external identifier or is just a bare name
with a locally-minted, pipeline-internal URI.

This deliberately inverts this repo's earlier discovery scripts
(discover_organizations.py, add_viaf_persons.py), which only created an
entry for an entity that already matched something on Wikidata. Most
entities in the full population won't match anything external at all --
having only the IISG id is the normal, expected end state for most of
them, not a gap. External-identifier enrichment (ROR/VIAF/ORCID/Wikidata
matching) is a separate, later pass per entity, not done here.

Does NOT attempt to deduplicate bare-name entities that represent the
same real person/organization under different spellings across pipelines
(e.g. authority's "Zijdeman, Richard" vs dataverse's "Richard Zijdeman")
-- that needs its own pass, and is explicitly out of scope for this one.
What it *does* still do is skip any entity URI that's already a known
identifier value on an existing identities.yaml entry (via
IdentifierIndex) -- e.g. a ROR or VIAF-linked authority record already
covered by an earlier pass gets no second, redundant hub.

One exception to "no matching": an archive heading (archive-etl's
archive-name:<key> node, see authorities-etl's static/archive-names/) is
not given a hub of its own when authorities-etl has already linked it,
by sdo:sameAs, to an identifier that an entry here owns -- usually the
IISG authority record with the same heading. It joins that entry
instead, as its archive_name field. The match is authorities-etl's,
asserted in the graph with its provenance; nothing is matched here.

No network calls -- purely local SPARQL + file writes. All classification
is by URI scheme; nothing here invents an identifier a source doesn't
already assert.
"""
from __future__ import annotations

import argparse

import requests
import yaml

from .cli import resolve_data_dir
from .pipeline import RESERVED_KEYS, IdentifierIndex, append_entries, apply_merges, next_free_id, validate_entries

DEFAULT_ENDPOINT = "http://localhost:7878"

# Every distinct Person/Organization node across every named graph, with
# its own rdf:type and (where asserted) sdo:name. Measured live: 555,609
# rows in ~2.6s -- selective by construction (?s a ?type with ?type
# restricted to exactly two values), nothing like the unbound "?s ?p ?o"
# scan that timed out elsewhere in this project.
ALL_ENTITIES_QUERY = """
SELECT ?s ?type (SAMPLE(?n) AS ?name) WHERE {
  GRAPH ?g { ?s a ?type . FILTER(?type IN (<https://schema.org/Person>, <https://schema.org/Organization>)) }
  OPTIONAL { GRAPH ?g2 { ?s <https://schema.org/name> ?n } }
} GROUP BY ?s ?type
"""

TYPE_MAP = {
    "https://schema.org/Person": "Person",
    "https://schema.org/Organization": "Organization",
}

# A node's own URI, classified by scheme -- this is what ends up in the
# matching identity-etl field when that URI isn't already covered by an
# existing entry. A URI matching none of these (a dataverse-etl
# #creator-<hash>/#org-<hash> fragment, an orcid-etl urn:orcidgraph:org:
# fallback, ...) is a locally-minted, non-dereferenceable-elsewhere id --
# it gets an IISG id and a name, nothing else; there's no external system
# it means anything to.
URI_SCHEME_FIELDS = (
    ("https://iisg.amsterdam/authority/", "authority"),
    ("https://orcid.org/", "orcid"),
    ("https://ror.org/", "ror"),
    ("https://viaf.org/", "viaf"),
    ("https://isni.org/", "isni"),
    ("https://d-nb.info/gnd/", "gnd"),
    ("https://id.loc.gov/", "lcauth"),
    ("https://iisg.amsterdam/id/archive-name/", "archive_name"),
)

ARCHIVE_NAME = "https://iisg.amsterdam/id/archive-name/"

# Every sdo:sameAs authorities-etl asserts for an archive heading. The
# identity graph is left out: once built, it links hubs to archive names
# too, and a hub is no identifier any entry owns.
ARCHIVE_NAME_LINKS_QUERY = f"""
SELECT DISTINCT ?s ?o WHERE {{
  GRAPH ?g {{ ?s <https://schema.org/sameAs> ?o }}
  FILTER(STRSTARTS(STR(?s), "{ARCHIVE_NAME}"))
  FILTER(?g != <https://iisg.amsterdam/graph/identity>)
}}
"""


def classify_uri(uri: str) -> str | None:
    for prefix, field in URI_SCHEME_FIELDS:
        if uri.startswith(prefix):
            return field
    return None


def normalize_identifier(uri: str) -> str:
    """The spelling identities.yaml uses for a VIAF or Wikidata URI.
    authorities-etl links to the RDF forms (http://viaf.org/viaf/<n>,
    http://www.wikidata.org/entity/Q<n>); entries here store
    https://viaf.org/viaf/<n> and https://www.wikidata.org/wiki/Q<n>."""
    for old, new in (
        ("http://viaf.org/", "https://viaf.org/"),
        ("http://www.wikidata.org/entity/", "https://www.wikidata.org/wiki/"),
        ("https://www.wikidata.org/entity/", "https://www.wikidata.org/wiki/"),
    ):
        if uri.startswith(old):
            return new + uri[len(old):]
    return uri


def fetch_archive_name_links(endpoint: str) -> dict[str, list[str]]:
    """archive-name URI -> the URIs authorities-etl says it is the same as."""
    response = requests.get(
        endpoint,
        params={"query": ARCHIVE_NAME_LINKS_QUERY},
        headers={"Accept": "application/sparql-results+json"},
        timeout=120,
    )
    response.raise_for_status()
    links: dict[str, list[str]] = {}
    for row in response.json()["results"]["bindings"]:
        links.setdefault(row["s"]["value"], []).append(row["o"]["value"])
    return links


def _join(row, links, index, existing_ids, merges) -> bool:
    """Makes an archive heading the archive_name of an entry one of its
    sdo:sameAs targets belongs to; False if none can take it. The IISG
    authority is tried first (the heading match is the main evidence),
    then the rest in a fixed order. Several entries can qualify when the
    targets belong to entries that are really one entity, minted twice
    (README: bare-name entity resolution): the first that has no
    archive_name yet takes it."""
    targets = sorted(links.get(row["uri"], []), key=lambda t: (classify_uri(t) != "authority", t))
    for target in targets:
        owner = index.find({"target": normalize_identifier(target)})
        if owner is None or owner["type"] != row["type"]:
            continue
        added = index.merge(owner, {"archive_name": row["uri"]})
        if added:
            if owner["id"] in existing_ids:
                merges.setdefault(owner["id"], {}).update(added)
            return True
    return False


def plan_mint(
    rows: list[dict], links: dict[str, list[str]], entries: list[dict], index: IdentifierIndex,
) -> tuple[list[dict], dict[int, dict[str, str]]]:
    """Decides, without writing anything, what a run adds: (new entries,
    fields to merge into existing entries by id). index must be built
    from entries; it is kept current.

    Every row gets a new entry, as before -- except an archive heading
    whose sdo:sameAs targets include an identifier some entry owns, of the
    same type, that has no archive_name yet. That heading becomes that
    entry's archive_name instead. Archive headings come last, so an
    authority minted in this same run can take its heading too. A second
    heading for one entry (two headings, one authority: 2 of ~5,000 in the
    first match) still gets its own entry: one value per field."""
    existing_ids = {entry["id"] for entry in entries}
    rows = sorted(rows, key=lambda row: row["uri"].startswith(ARCHIVE_NAME))
    next_id = next_free_id(entries)
    new_entries: list[dict] = []
    merges: dict[int, dict[str, str]] = {}
    for row in rows:
        if row["uri"] in index:
            continue
        if row["uri"].startswith(ARCHIVE_NAME) and _join(row, links, index, existing_ids, merges):
            continue
        entry = {"id": next_id, "name": row["name"], "type": row["type"]}
        field = classify_uri(row["uri"])
        if field:
            entry[field] = row["uri"]
        index.add(entry)
        new_entries.append(entry)
        next_id += 1
    return new_entries, merges


def fetch_all_entities(endpoint: str) -> list[dict]:
    """[{"uri": str, "type": "Person"|"Organization", "name": str}, ...].
    A node missing sdo:name entirely (rare -- ~33 of 555,609 measured
    live) falls back to its own URI's last path segment."""
    response = requests.get(
        endpoint,
        params={"query": ALL_ENTITIES_QUERY},
        headers={"Accept": "application/sparql-results+json"},
        timeout=120,
    )
    response.raise_for_status()
    rows = []
    for row in response.json()["results"]["bindings"]:
        uri = row["s"]["value"]
        rows.append({
            "uri": uri,
            "type": TYPE_MAP[row["type"]["value"]],
            "name": row["name"]["value"] if "name" in row else uri.rsplit("/", 1)[-1],
        })
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mint an IISG id for every Person/Organization entity across the whole merged "
                     "graph, identified or not"
    )
    parser.add_argument("--data-dir", help="same --data-dir as python -m identity_etl.cli")
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help=f"SPARQL endpoint (default: {DEFAULT_ENDPOINT})")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="print counts without writing to identities.yaml",
    )
    args = parser.parse_args(argv)

    data_dir = resolve_data_dir(args.data_dir)
    identities_file = data_dir / "identities.yaml"
    entries = yaml.safe_load(identities_file.read_text()) if identities_file.exists() else []
    entries = entries or []
    index = IdentifierIndex(entries)

    print("Fetching every Person/Organization entity across the merged graph...")
    all_entities = fetch_all_entities(args.endpoint)
    links = fetch_archive_name_links(args.endpoint)
    known_uris = {row["uri"] for row in all_entities if row["uri"] in index}
    print(f"{len(all_entities)} total distinct entities, {len(all_entities) - len(known_uris)} not already known")

    new_entries, merges = plan_mint(all_entities, links, entries, index)
    new_headings = sum(1 for row in all_entities if row["uri"].startswith(ARCHIVE_NAME) and row["uri"] not in known_uris)
    own_hub = sum(1 for entry in new_entries if set(entry) - RESERVED_KEYS == {"archive_name"})
    joined = new_headings - own_hub
    with_field = sum(1 for entry in new_entries if set(entry) - RESERVED_KEYS)
    print(
        f"{len(new_entries)} new entries to mint -- {with_field} with a recognized external "
        f"identifier field (from the entity's own URI scheme), "
        f"{len(new_entries) - with_field} with only an IISG id (locally-minted source URI, "
        f"no recognized external scheme)"
    )
    print(f"{joined} archive headings join the entry of the identifier authorities-etl linked them to")
    if not new_entries and not merges:
        return 0

    if args.dry_run:
        print("--dry-run: not writing anything.")
        return 0

    validate_entries(entries + new_entries)  # fail before writing anything, not partway through
    apply_merges(identities_file, merges)
    append_entries(identities_file, new_entries)
    print(f"Merged into {len(merges)} entries and appended {len(new_entries)} entries to {identities_file}.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
