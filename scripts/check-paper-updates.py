import html
import json
import os
import re
import time
import unicodedata
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, unquote, urlparse
from urllib.request import Request, urlopen


ORCID = "0000-0003-0764-9606"
AUTHOR = "mingtao zhou"
CROSSREF = "https://api.crossref.org/works"
SSRN_PROFILE = "https://papers.ssrn.com/sol3/cf_dev/AbsByAuth.cfm?per_id=4820860"
GROUPS = {"publications": "Publications", "working-papers": "Working Papers"}
NETWORK_ERRORS = (HTTPError, URLError, TimeoutError, ValueError, OSError)


def fetch(url, accept="application/json"):
    request = Request(url, headers={
        "Accept": accept,
        "User-Agent": "MingtaoZhouPaperReview/1.0 (+https://mingtaozhou.github.io/)",
    })
    for attempt in range(3):
        try:
            with urlopen(request, timeout=12) as response:
                return response.read().decode("utf-8")
        except HTTPError as error:
            if attempt == 2 or error.code not in (429, 500, 502, 503, 504):
                raise
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(2 ** (attempt + 1))


def clean(value):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", value)).split())


def title_key(value):
    text = unicodedata.normalize("NFKC", clean(value)).casefold().replace("&", " and ")
    return re.sub(r"[^\w]+", " ", text).strip()


def doi_key(value):
    text = unquote(html.unescape(value)).strip().lower()
    ssrn_id = parse_qs(urlparse(text).query).get("abstract_id", [""])[0]
    if ssrn_id.isdigit() and urlparse(text).hostname in {"papers.ssrn.com", "ssrn.com"}:
        return "10.2139/ssrn." + ssrn_id
    text = re.sub(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)", "", text)
    return text if re.fullmatch(r"10\.\d{4,9}/[^\s<>]+", text) else ""


def current_papers(source):
    groups = {}
    for group in GROUPS:
        section = re.search(r'<section\b[^>]*\bid="' + group + r'"[^>]*>(.*?)</section>', source, re.S)
        if not section:
            raise ValueError(f"Could not identify {GROUPS[group]} in index.md")
        rows = re.findall(r"<article\b[^>]*>\s*<h3>(.*?)</h3>", section[1], re.S)
        if not rows:
            raise ValueError(f"No papers found in {GROUPS[group]}")
        groups[group] = []
        for row in rows:
            link = re.search(r'href="([^"]+)"', row)
            groups[group].append((title_key(row), doi_key(link[1]) if link else ""))
    return groups


def orcid_dois():
    record = json.loads(fetch(f"https://pub.orcid.org/v3.0/{ORCID}/works"))
    return {
        identifier
        for group in record["group"]
        for item in group.get("external-ids", {}).get("external-id", [])
        if item.get("external-id-type") == "doi"
        if (identifier := doi_key(item.get("external-id-value", "")))
    }


def ssrn_dois():
    page = html.unescape(fetch(SSRN_PROFILE, "text/html"))
    identifiers = set(re.findall(r"papers\.cfm\?abstract_id=(\d+)\b", page, re.I))
    if not identifiers:
        raise ValueError("No paper links found on the SSRN author page")
    return {"10.2139/ssrn." + identifier for identifier in identifiers}


def get_catalogue(current):
    notes = []
    try:
        query = urlencode({"filter": f"orcid:{ORCID}", "rows": 100})
        response = json.loads(fetch(f"{CROSSREF}?{query}"))["message"]
        records = {doi_key(item["DOI"]): item for item in response["items"]}
        crossref_ok = True
        notes.append(f"Crossref author search: {len(records)} records.")
    except NETWORK_ERRORS as error:
        records = {}
        crossref_ok = False
        notes.append(f"Crossref author search unavailable ({error}).")
    try:
        orcid = orcid_dois()
        orcid_ok = True
        notes.append(f"ORCID: {len(orcid)} DOIs.")
    except NETWORK_ERRORS as error:
        orcid = set()
        orcid_ok = False
        notes.append(f"ORCID unavailable ({error}).")
    try:
        ssrn = ssrn_dois()
        notes.append(f"SSRN author page: {len(ssrn)} paper links.")
    except NETWORK_ERRORS as error:
        ssrn = set()
        notes.append(f"SSRN author page unavailable ({error}). Preprint coverage is limited to ORCID and Crossref.")
    existing = {identifier for _, identifier in current["working-papers"] if identifier}
    missing = []
    for doi in sorted((orcid | ssrn | existing) - records.keys()):
        try:
            records[doi] = json.loads(fetch(f"{CROSSREF}/{quote(doi, safe='/')}"))["message"]
        except NETWORK_ERRORS:
            missing.append(doi)
    if missing:
        notes.append(f"Crossref metadata unavailable for {len(missing)} linked DOI(s).")
    if not (orcid_ok or crossref_ok or ssrn):
        raise RuntimeError("No bibliography source could be checked. " + " ".join(notes))
    return records, notes, orcid


def related_dois(record, relation):
    return {
        identifier
        for entry in record.get("relation", {}).get(relation, [])
        if (identifier := doi_key(entry.get("id", "")))
    }


def author_matches(record, doi, orcid_doi_set):
    return doi in orcid_doi_set or any(
        author.get("ORCID", "").endswith("/" + ORCID)
        or title_key(f"{author.get('given', '')} {author.get('family', '')}") == AUTHOR
        for author in record.get("author", [])
    )


def find_updates(current, records, orcid):
    published_titles, published_dois = map(set, zip(*current["publications"]))
    working_titles, working_dois = map(set, zip(*current["working-papers"]))
    added = {"Publications": [], "Working Papers": [], "Possible journal versions": []}
    matched_preprints, journal_titles = set(), set(published_titles)
    candidates = []
    for doi, record in sorted(records.items()):
        title = clean(next(iter(record.get("title", [])), ""))
        if not title or not doi or not author_matches(record, doi, orcid):
            continue
        candidates.append((doi, title, title_key(title), record))
        if record.get("type") == "journal-article":
            journal_titles.add(title_key(title))
            matched_preprints.update(related_dois(record, "has-preprint"))
    for doi, title, normalized, record in candidates:
        if record.get("type") != "journal-article" or doi in published_dois or normalized in published_titles:
            continue
        preprints = related_dois(record, "has-preprint")
        preprints.update(
            preprint for preprint in working_dois
            if doi in related_dois(records.get(preprint, {}), "is-preprint-of")
        )
        group = "Possible journal versions" if normalized in working_titles or preprints & working_dois else "Publications"
        added[group].append((title, doi, record))
        published_titles.add(normalized)
    seen = set(working_titles)
    for doi, title, normalized, record in reversed(candidates):
        if not doi.startswith("10.2139/ssrn.") or record.get("type") != "posted-content":
            continue
        if doi in working_dois | matched_preprints or normalized in seen | journal_titles:
            continue
        if related_dois(record, "is-preprint-of"):
            continue
        added["Working Papers"].append((title, doi, record))
        seen.add(normalized)
    return added


def report(updates, notes):
    lines = ["# Paper updates awaiting review", ""]
    for group, entries in updates.items():
        lines.extend([f"## {group}", ""])
        if not entries:
            lines.extend(["No candidates found.", ""])
        for title, doi, record in entries:
            venue = clean(next(iter(record.get("container-title", [])), ""))
            names = ", ".join(
                clean(f"{author.get('given', '')} {author.get('family', '')}")
                for author in record.get("author", [])
            )
            year = next(iter(record.get("published", {}).get("date-parts", [[None]])[0]), None)
            details = " · ".join(html.escape(value) for value in (names, venue, str(year) if year else "") if value)
            lines.extend([f"- **{html.escape(title)}** — [DOI](https://doi.org/{quote(doi, safe='/')})" + (f" — {details}" if details else "")])
        if entries:
            lines.append("")
    lines.extend(["Check the author list and publication status before editing the site. Use the original English abstract supplied by the authors.", "", "## Source checks", ""])
    lines.extend(f"- {note}" for note in notes)
    return "\n".join(lines) + "\n"


def main():
    current = current_papers(Path("index.md").read_text(encoding="utf-8"))
    records, notes, orcid = get_catalogue(current)
    updates = find_updates(current, records, orcid)
    result = report(updates, notes)
    Path("paper-review.md").write_text(result, encoding="utf-8")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as output:
            output.write(result)
    if output_file := os.environ.get("GITHUB_OUTPUT"):
        with Path(output_file).open("a", encoding="utf-8") as output:
            output.write(f"has_changes={str(any(updates.values())).lower()}\n")
    print(result)


if __name__ == "__main__":
    main()
