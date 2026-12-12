"""Pin readable URLs for publications that do not yet have a slug."""

import argparse
from itertools import count
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import unicodedata

import yaml


DATA_DIR = Path(__file__).resolve().parents[1] / "_data"
SOURCE_FILES = ("sources.yaml", "sources-synced.yaml")
TITLE_FILLER = set(
    "a an the of for and on in to using via with through from by at as towards toward "
    "based novel new approach method methods methodology data quality study case can is are its".split()
)
VENUE_FILLER = set(
    "a an the in of on for and at annual international ieee acm proceedings proceeding "
    "presented conference symposium workshop journal transactions letters".split()
)


def ascii_text(text):
    text = re.sub(r"[‐‑‒–—−]", "-", text)
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def title_words(title):
    title = ascii_text(title)
    acronym = re.match(r"^((?=[A-Z0-9-]*[A-Z])[A-Z0-9]+(?:-[A-Z0-9]+)*)\s*:", title.strip())
    if acronym:
        return [acronym[1].lower()]
    return [word for word in re.findall(r"[a-z0-9]+", title.lower()) if word not in TITLE_FILLER]


def compact_acronym(value):
    value = re.sub(r"\s+[0-9]{4}$", "", value.strip())
    return re.sub(r"[^a-z0-9]", "", value.lower())


def venue_name(venue):
    venue = re.sub(r"\([^)]*\)", " ", venue)
    venue = ascii_text(venue).lower().replace("&", " and ")
    venue = re.sub(r"\b[0-9]+(?:st|nd|rd|th)?\b", " ", venue)
    venue = " ".join(re.findall(r"[a-z0-9]+", venue))
    return re.sub(r"^(?:(?:proceedings? of|presented at|in|the|ieee|acm|asm|iacr|src)\s+)+", "", venue)


def venue_aliases(venues):
    acronyms = {compact_acronym(short): short for short in venues.values()}
    names = {
        "tcad": "tcad",
        "computer aided design of integrated circuits": "tcad",
        "transactions on computers": "tc",
        "design and test": "dt",
    }
    for venue, short in venues.items():
        if venue == "(empty venue)" or short.startswith("patent-"):
            continue
        for parenthetical in re.findall(r"\(([^)]+)\)", venue):
            acronym = compact_acronym(parenthetical)
            if acronym and acronym not in {"editor", "editors"}:
                acronyms.setdefault(acronym, short)
        name = venue_name(venue)
        if name:
            names.setdefault(name, short)
    # Prefer longer names, including ASP-DAC and ICCAD variants that contain the DAC name.
    return acronyms, sorted(names.items(), key=lambda pair: len(pair[0]), reverse=True)


def venue_short(publisher, doi, venues, acronyms, names):
    if not publisher:
        match = re.search(r"\b10\.[0-9]+/([a-z][a-z0-9-]*)", doi.lower())
        if match:
            code = compact_acronym(re.sub(r"[0-9]+$", "", match[1]))
            return acronyms.get(code, "paper")
        return "paper"
    if publisher in venues:
        return venues[publisher]

    name = venue_name(publisher)
    # Check ASP-DAC first, including names that also contain the generic DAC phrase.
    if re.search(r"\basp[-\s]?dac\b", ascii_text(publisher), re.IGNORECASE) or re.search(
        r"\basia(?:n)? (?:and )?(?:south )?pacific design automation\b", name
    ):
        return "aspdac"

    for candidate in [*re.findall(r"\(([^)]+)\)", publisher), publisher]:
        short = acronyms.get(compact_acronym(candidate))
        if short:
            return short
    padded_name = f" {name} "
    for alias, short in names:
        if f" {alias} " in padded_name:
            return short

    words = re.findall(r"\b[a-z][a-z0-9]*\b", name or ascii_text(publisher).lower())
    return next((word for word in words if word not in VENUE_FILLER), words[0] if words else "paper")


def slug_prefix(entry, venues, acronyms, names):
    publisher = (entry.get("publisher") or "").strip()
    if entry.get("type") == "patent" or publisher.lower().startswith("patent"):
        pct = re.search(r"\bPCT/US\s*([0-9]+)/([0-9]+)", publisher, re.IGNORECASE)
        if pct:
            return f"patent-pct-us{pct[1]}{pct[2]}"
        us = re.search(
            r"\bU\.?S\.?\s*(?:patent\s*)?(?:(?:no\.?|#)\s*)?([0-9]+(?:,[0-9]+)*)",
            publisher, re.IGNORECASE,
        )
        return f"patent-us{us[1].replace(',', '')}" if us else "patent"

    short = venue_short(publisher, entry.get("doi") or "", venues, acronyms, names)
    year = re.match(r"[0-9]{2}([0-9]{2})(?![0-9])", str(entry.get("date", "")))
    return short + (year[1] if year else "")


def available_slug(prefix, words, used):
    slug = "-".join([prefix, *words[:3]])
    for word in words[3:]:
        if slug not in used:
            return slug
        slug = f"{slug}-{word}"
    if slug not in used:
        return slug
    return next(f"{slug}-{number}" for number in count(2) if f"{slug}-{number}" not in used)


def insert_slugs(text, entries, assignments):
    """Insert fields after their title scalars without reformatting the YAML."""
    document = yaml.compose(text, Loader=yaml.SafeLoader)
    if not isinstance(document, yaml.SequenceNode) or document.flow_style:
        raise ValueError("expected a block sequence of publications")
    newline = "\r\n" if "\r\n" in text else "\n"
    expected = entries.copy()
    insertions = []
    for index, slug in assignments.items():
        entry = document.value[index]
        if not isinstance(entry, yaml.MappingNode) or entry.flow_style:
            raise ValueError(f"expected a block mapping at entry {index + 1}")
        title = next(((key, value) for key, value in entry.value if key.value == "title"), None)
        if title is None or not isinstance(title[1], yaml.ScalarNode):
            raise ValueError(f"expected a title scalar at entry {index + 1}")
        key, value = title
        end = value.end_mark
        line_end = text.find("\n", end.index) if end.column else end.index - 1
        line = " " * key.start_mark.column + f"slug: {slug}"
        if line_end == -1:
            insertions.append((len(text), newline + line))
        else:
            insertions.append((line_end + 1, line + newline))
        expected[index] = {**entries[index], "slug": slug}

    for offset, line in sorted(insertions, reverse=True):
        text = text[:offset] + line + text[offset:]
    if yaml.safe_load(text) != expected:
        raise ValueError("adding slugs changed other publication data")
    return text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="print assignments without writing")
    args = parser.parse_args()

    venues = {
        row["venue"]: row["short"]
        for row in yaml.safe_load((DATA_DIR / "venue-slugs.yaml").read_text(encoding="utf-8"))
    }
    acronyms, names = venue_aliases(venues)
    originals = {}
    publications = {}
    used = set()
    for filename in SOURCE_FILES:
        path = DATA_DIR / filename
        originals[path] = path.read_bytes()
        entries = yaml.safe_load(originals[path])
        if entries is None:
            entries = []
        if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
            raise ValueError(f"{path.name}: expected a list of publications")
        publications[path] = entries
        used.update(entry["slug"] for entry in entries if isinstance(entry.get("slug"), str))

    updates = {}
    for path, entries in publications.items():
        assignments = {}
        for index, entry in enumerate(entries):
            if "slug" in entry:
                continue
            prefix = slug_prefix(entry, venues, acronyms, names)
            slug = available_slug(prefix, title_words(entry["title"]), used)
            assignments[index] = slug
            used.add(slug)
            print(f"{path.name}: {slug} — {entry['title']}")
        if assignments:
            updates[path] = insert_slugs(originals[path].decode("utf-8"), entries, assignments)

    if not args.dry_run:
        for path, updated in updates.items():
            with NamedTemporaryFile(dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
            try:
                temporary.write_bytes(updated.encode("utf-8"))
                temporary.chmod(path.stat().st_mode & 0o777)
                if path.read_bytes() != originals[path]:
                    raise ValueError(f"{path.name} changed during slug assignment")
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
    if not updates:
        print("All publications already have pinned slugs.")


if __name__ == "__main__":
    main()
