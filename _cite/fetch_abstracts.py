"""Fill missing publication abstracts. Use --dry-run to look them up without writing."""

import argparse
import difflib
import html
import json
import logging
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode
from urllib.request import Request, urlopen

import yaml


DATA_DIR = Path(__file__).resolve().parents[1] / "_data"
CONTACT = "mnigh@ucsd.edu"
USER_AGENT = f"TRELA-abstract-sync/1.0 (mailto:{CONTACT})"
ABSTRACT_FIELDS = ("abstract", "abstract_source")
ARXIV_NAMESPACES = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}


def fetch(url, parse=json.loads, delay=0.4):
    for attempt in range(3):
        time.sleep(max(delay, attempt))
        try:
            with urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=8) as response:
                return parse(response.read())
        except Exception as error:
            retry = not isinstance(error, HTTPError) or error.code >= 500 or error.code in (408, 429)
            if not retry or attempt == 2:
                logging.warning("Could not fetch %s: %s", url, error)
                return None


def clean_text(text):
    text = html.unescape(text or "")
    text = re.sub(r"</?(?:[\w.-]+:)?(?:p|div|br|li|sec|title)\b[^>]*>", " ", text, flags=re.I)
    text = re.sub(r"</?[A-Za-z][^>]*>", "", text)
    text = clean_latex(text)
    text = " ".join(text.split())
    # Crossref sometimes keeps the "Abstract" label at the start
    return re.sub(r"^(?:Abstract|ABSTRACT)\s*[:.\u2014-]?\s*", "", text)


GREEK = {
    "alpha": "\u03b1", "beta": "\u03b2", "gamma": "\u03b3", "delta": "\u03b4", "epsilon": "\u03b5",
    "theta": "\u03b8", "lambda": "\u03bb", "mu": "\u03bc", "sigma": "\u03c3", "omega": "\u03c9",
    "Delta": "\u0394", "Sigma": "\u03a3", "Omega": "\u03a9",
}
SYMBOLS = {"pm": "\u00b1", "times": "\u00d7", "cdot": "\u00b7", "leq": "\u2264", "geq": "\u2265", "approx": "\u2248"}


def clean_latex(text):
    """Turn simple inline LaTeX such as $\\pm 2 \\sigma$ into plain text."""
    def fragment(match):
        body = match.group(1)
        body = re.sub(r"\\(?:mathrm|mathbf|mathit|text|textrm)\s*\{([^{}]*)\}", r"\1", body)
        body = re.sub(r"\\([A-Za-z]+)", lambda m: GREEK.get(m.group(1), SYMBOLS.get(m.group(1), m.group(0))), body)
        body = re.sub(r"_\s*\{([^{}]*)\}", r"_\1", body)
        body = re.sub(r"_(\w)", r"_\1", body)
        body = re.sub(r"\^\s*\{([^{}]*)\}", r"\1", body)
        body = re.sub(r"\^(\w)", r"\1", body)
        if "\\" in body:
            return match.group(0)  # unknown command: leave the fragment as it is
        body = body.replace("{", "").replace("}", "")
        # drop spaces that only separated LaTeX tokens
        body = re.sub(r"\s*/\s*", "/", body)
        body = re.sub(r"\b([A-Za-z])\s+(?=[A-Za-z]\b)", r"\1", body)
        body = re.sub(r"(\d)\s+(?=[A-Za-z](?:/|$))", r"\1", body)
        body = re.sub("[\u00b1\u2213]\\s+", lambda m: m.group(0).strip(), body)
        body = re.sub("(\\d)\\s+([\u0370-\u03ff])", r"\1\2", body)
        body = " ".join(body.split())
        before = text[max(0, match.start() - 1):match.start()]
        after = text[match.end():match.end() + 1]
        if before.isalnum() or before in ",;:":
            body = " " + body
        if after.isalnum():
            body = body + " "
        return body

    # only treat $...$ as LaTeX when it contains a command, subscript or superscript
    return re.sub(r"(?<!\$)\$([^$]*[\\_^][^$]*)\$(?!\$)", fragment, text)


def normalize_doi(value):
    value = unquote(str(value or "")).strip().casefold()
    value = re.sub(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)", "", value)
    return value if re.fullmatch(r"10\.\d+/\S+", value) else ""


def normalize_title(title):
    text = unicodedata.normalize("NFKC", clean_text(title)).casefold()
    return re.sub(r"[\W_]+", " ", text).strip()


def publication_year(value):
    year = re.match(r"\d{4}", str(value))
    return int(year[0]) if year else None


def matches(doi, title, year, candidate_doi, candidate_title, candidate_year):
    candidate_doi = normalize_doi(candidate_doi)
    candidate_title = normalize_title(candidate_title)
    similarity = difflib.SequenceMatcher(None, title, candidate_title, autojunk=False).ratio() if title and candidate_title else 0
    if doi and candidate_doi:
        # the same DOI can be listed for a different version of a paper under another title;
        # require the titles to agree at least loosely as well
        return doi == candidate_doi and (not candidate_title or similarity >= 0.8)
    candidate_year = publication_year(candidate_year)
    if year is None or candidate_year is None or abs(year - candidate_year) > 1:
        return False
    return similarity >= 0.95


def crossref_candidates(doi, title):
    if not doi:
        return
    query = urlencode({"mailto": CONTACT})
    response = fetch(f"https://api.crossref.org/works/{quote(doi)}?{query}")
    if response is not None:
        work = response["message"]
        dates = (work.get("issued") or work.get("published") or {}).get("date-parts") or [[]]
        work_title = next(iter(work.get("title") or []), None)
        year = next(iter(dates[0]), None)
        yield work.get("DOI"), work_title, year, work.get("abstract")


def openalex_candidates(doi, title):
    url = "https://api.openalex.org/works"
    params = {"mailto": CONTACT, "select": "doi,title,publication_year,abstract_inverted_index"}
    if doi:
        response = fetch(f"{url}/https://doi.org/{quote(doi)}?{urlencode(params)}")
        works = [response] if response is not None else []
    else:
        params.update({"search": title, "per-page": 5})
        response = fetch(f"{url}?{urlencode(params)}")
        works = response["results"] if response is not None else []

    for work in works:
        index = work.get("abstract_inverted_index") or {}
        tokens = sorted((position, word) for word, positions in index.items() for position in positions)
        if any(position != expected for expected, (position, _) in enumerate(tokens)):
            raise ValueError("invalid OpenAlex abstract word positions")
        abstract = " ".join(word for _, word in tokens)
        yield work.get("doi"), work.get("title"), work.get("publication_year"), abstract


def semanticscholar_candidates(doi, title):
    url = "https://api.semanticscholar.org/graph/v1/paper"
    params = {"fields": "title,abstract,year,externalIds"}
    if doi:
        response = fetch(f"{url}/DOI:{quote(doi)}?{urlencode(params)}")
        works = [response] if response is not None else []
    else:
        params.update({"query": title, "limit": 5})
        response = fetch(f"{url}/search?{urlencode(params)}")
        works = response.get("data", []) if response is not None else []

    for work in works:
        work_doi = (work.get("externalIds") or {}).get("DOI")
        yield work_doi, work.get("title"), work.get("year"), work.get("abstract")


def arxiv_candidates(doi, title):
    title = clean_text(title).replace('"', " ")
    params = {"search_query": f'ti:"{title}"', "max_results": 5}
    feed = fetch(f"https://export.arxiv.org/api/query?{urlencode(params)}", ET.fromstring, delay=3)
    if feed is not None:
        for work in feed.findall("atom:entry", ARXIV_NAMESPACES):
            yield tuple(work.findtext(tag, namespaces=ARXIV_NAMESPACES) for tag in (
                "arxiv:doi", "atom:title", "atom:published", "atom:summary"
            ))


def find_abstract(entry):
    title = entry.get("title")
    if not title:
        return None
    doi = normalize_doi(entry.get("doi")) or normalize_doi(entry.get("link"))
    normalized_title = normalize_title(title)
    year = publication_year(entry.get("date"))
    for source, candidates in (
        ("Crossref", crossref_candidates),
        ("OpenAlex", openalex_candidates),
        ("Semantic Scholar", semanticscholar_candidates),
        ("arXiv", arxiv_candidates),
    ):
        try:
            for candidate_doi, candidate_title, candidate_year, abstract in candidates(doi, title):
                if not abstract or not matches(doi, normalized_title, year, candidate_doi, candidate_title, candidate_year):
                    continue
                abstract = clean_text(abstract)
                if abstract:
                    return abstract, source
        except Exception as error:
            logging.warning("%s lookup failed for %r: %s", source, title, error)
    return None


def last_value_end(node):
    """Find the end of the last value, before comments or the next entry."""
    while not getattr(node, "flow_style", False) and node.value:
        if isinstance(node, yaml.MappingNode):
            node = node.value[-1][1]
        elif isinstance(node, yaml.SequenceNode):
            node = node.value[-1]
        else:
            break
    return node.end_mark


def replace_value(text, node, quoted):
    start, end = node.start_mark.index, node.end_mark.index
    if not isinstance(node, yaml.ScalarNode):
        raise ValueError("expected a scalar abstract field")
    if node.style in ("|", ">"):
        # Preserve the comment and newline after the block scalar indicator.
        indicator_end = start + re.match(r"[|>][0-9+-]*", text[start:]).end()
        header_end = text.find("\n", indicator_end, end)
        if header_end == -1:
            end = indicator_end
        else:
            quoted += text[indicator_end:header_end + 1]
    elif start == end:
        quoted = " " + quoted
    return start, end, quoted


def has_abstract(entry):
    value = entry.get("abstract")
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def append_abstracts(text, entries, updates):
    """Write quoted YAML fields without reserializing existing entries."""
    document = yaml.compose(text, Loader=yaml.SafeLoader)
    if not isinstance(document, yaml.SequenceNode) or document.flow_style:
        raise ValueError("expected a block sequence of publications")
    newline = "\r\n" if "\r\n" in text else "\n"
    expected = entries.copy()
    edits = []
    for index, values in updates.items():
        entry = document.value[index]
        if not isinstance(entry, yaml.MappingNode) or entry.flow_style or not entry.value:
            raise ValueError(f"expected a block mapping at entry {index + 1}")
        fields = dict(zip(ABSTRACT_FIELDS, values))
        if has_abstract(entries[index]):
            raise ValueError(f"abstract already exists at entry {index + 1}")
        expected[index] = {**entries[index], **fields}

        indent = " " * entry.value[-1][0].start_mark.column
        end = last_value_end(entry)
        # A block scalar may already end at the start of the next line.
        line_end = text.find("\n", end.index) if end.column else end.index - 1
        offset = len(text) if line_end == -1 else line_end + 1
        value_nodes = {key.value: value for key, value in entry.value}
        lines = []
        for key, value in fields.items():
            quoted = yaml.safe_dump(value, default_style='"', allow_unicode=True, width=float("inf")).rstrip("\n")
            if key in value_nodes:
                edits.append(replace_value(text, value_nodes[key], quoted))
            else:
                lines.append(f"{indent}{key}: {quoted}")
        if lines:
            addition = newline.join(lines)
            edits.append((offset, offset, newline + addition if line_end == -1 else addition + newline))

    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    if yaml.safe_load(text) != expected:
        raise ValueError("the appended abstracts did not round-trip with the original entries")
    return text


def update_file(path, dry_run):
    original = path.read_bytes()
    text = original.decode("utf-8")
    entries = yaml.safe_load(text) or []
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        raise ValueError("expected a list of publications")
    updates = {}
    for index, entry in enumerate(entries):
        if has_abstract(entry):
            continue
        try:
            result = find_abstract(entry)
            if result:
                updates[index] = result
        except Exception as error:
            logging.warning("%s entry %d: %s", path.name, index + 1, error)

    if updates:
        updated = append_abstracts(text, entries, updates)
        if not dry_run:
            with NamedTemporaryFile(dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
            try:
                temporary.write_bytes(updated.encode("utf-8"))
                temporary.chmod(path.stat().st_mode & 0o777)
                if path.read_bytes() != original:
                    raise ValueError("file changed during abstract lookup")
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
    print(f"{path.name}: {'would add' if dry_run else 'added'} {len(updates)} abstract(s)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="report only, do not write")
    args = parser.parse_args()
    logging.basicConfig(format="%(levelname)s: %(message)s")
    for filename in ("sources.yaml", "sources-synced.yaml"):
        try:
            update_file(DATA_DIR / filename, args.dry_run)
        except Exception as error:
            logging.warning("%s: %s", filename, error)


if __name__ == "__main__":
    main()
