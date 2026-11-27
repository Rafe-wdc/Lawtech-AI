"""Which labour statutes are in force: the four Labour Codes and the 29 Acts they replaced.

WHY THIS EXISTS
---------------
Asked on 2026-11-24 to "draft a recovery application with respect to the
Industrial Relations Code as well as the Industrial Disputes Act", dev and
prod both drafted under Section 33C(2) of the Industrial Disputes Act, 1947
"read with Sections 49 and 54 of the Code", and cited the Payment of Bonus
Act, the Payment of Gratuity Act and the Factories Act as current law. All
four Labour Codes came into force on 21 November 2025 and repealed those
Acts; the recovery provision of the Code is Section 59.

The legislation index cannot tell the drafter this. Its rows carry only
`page_content`, `section_number` and `source` — no in-force or repealed
field — and no row records the commencement date. Each Code's own repeal
section is in the index, but it says the Acts are repealed "with effect
from the date appointed in the notification", not what that date was.

So this module states it. The Act lists below are copied from the repeal
sections as stored in the index (Code on Wages s.69, Industrial Relations
Code s.104, Code on Social Security s.164, OSH Code s.143); the
commencement date is the Central Government's notification of 21 November
2025. The text is legal data for the drafter to read, not a rule applied to
the draft: nothing here edits a document.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Iterable

LABOUR_CODES_IN_FORCE_FROM = date(2025, 11, 21)


@dataclass(frozen=True)
class Code:
    name: str
    repeal_section: str
    repealed: tuple[str, ...]


LABOUR_CODES: tuple[Code, ...] = (
    Code("Industrial Relations Code, 2020", "104", (
        "Trade Unions Act, 1926",
        "Industrial Employment (Standing Orders) Act, 1946",
        "Industrial Disputes Act, 1947",
    )),
    Code("Code on Wages, 2019", "69", (
        "Payment of Wages Act, 1936",
        "Minimum Wages Act, 1948",
        "Payment of Bonus Act, 1965",
        "Equal Remuneration Act, 1976",
    )),
    Code("Code on Social Security, 2020", "164", (
        "Employee's Compensation Act, 1923",
        "Employees' State Insurance Act, 1948",
        "Employees' Provident Funds and Miscellaneous Provisions Act, 1952",
        "Employment Exchanges (Compulsory Notification of Vacancies) Act, 1959",
        "Maternity Benefit Act, 1961",
        "Payment of Gratuity Act, 1972",
        "Cine-Workers Welfare Fund Act, 1981",
        "Building and Other Construction Workers' Welfare Cess Act, 1996",
        "Unorganised Workers' Social Security Act, 2008",
    )),
    Code("Occupational Safety, Health and Working Conditions Code, 2020", "143", (
        "Factories Act, 1948",
        "Plantations Labour Act, 1951",
        "Mines Act, 1952",
        "Working Journalists and other Newspaper Employees (Conditions of Service) "
        "and Miscellaneous Provisions Act, 1955",
        "Working Journalists (Fixation of Rates of Wages) Act, 1958",
        "Motor Transport Workers Act, 1961",
        "Beedi and Cigar Workers (Conditions of Employment) Act, 1966",
        "Contract Labour (Regulation and Abolition) Act, 1970",
        "Sales Promotion Employees (Conditions of Service) Act, 1976",
        "Inter-State Migrant Workmen (Regulation of Employment and Conditions of "
        "Service) Act, 1979",
        "Cine-Workers and Cinema Theatre Workers (Regulation of Employment) Act, 1981",
        "Dock Workers (Safety, Health and Welfare) Act, 1986",
        "Building and Other Construction Workers (Regulation of Employment and "
        "Conditions of Service) Act, 1996",
    )),
)

# Short forms lawyers and users write. Only names that unambiguously mean one
# statute; anything else goes through the token comparison below.
_ALIASES = {
    "id act": "Industrial Disputes Act, 1947",
    "ida": "Industrial Disputes Act, 1947",
    "ir code": "Industrial Relations Code, 2020",
    "irc": "Industrial Relations Code, 2020",
    "wage code": "Code on Wages, 2019",
    "wages code": "Code on Wages, 2019",
    "ss code": "Code on Social Security, 2020",
    "social security code": "Code on Social Security, 2020",
    "osh code": "Occupational Safety, Health and Working Conditions Code, 2020",
    "oshwc code": "Occupational Safety, Health and Working Conditions Code, 2020",
}

_FILLER = {"the", "of", "and", "act", "a", "an", "on", "in", "for"}
_YEAR = re.compile(r"^(?:1[89]\d{2}|20\d{2})$")


def act_tokens(name: str) -> tuple[frozenset[str], str | None]:
    """(significant words, year) of a statute name, ignoring case, punctuation,
    filler words and a trailing plural — so "industrial dispute act",
    "The Industrial Disputes Act, 1947" and "Industrial Disputes Act 1947.csv"
    compare equal on words. "Act" is filler because the corpus itself is
    inconsistent ("Code on Wages Act 2019.csv")."""
    s = (name or "").lower()
    s = re.sub(r"\.csv$", "", s)
    words = re.findall(r"[a-z]+|\d{4}", s)
    year = next((w for w in words if _YEAR.match(w)), None)
    out = set()
    for w in words:
        if w in _FILLER or _YEAR.match(w) or w.isdigit():
            continue
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(w)
    return frozenset(out), year


_STOP = _FILLER - {"act"}


def _seq(s: str) -> list[str]:
    """Words of `s` in order, lower-case, plural trimmed as in act_tokens,
    filler words other than "act" dropped."""
    out = []
    for w in re.findall(r"[a-z]+", (s or "").lower()):
        if w in _STOP:
            continue
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return out


def _contains(words: list[str], part: list[str]) -> bool:
    n = len(part)
    return n > 0 and any(words[i:i + n] == part for i in range(len(words) - n + 1))


def named_in_request(act: str, text: str) -> bool:
    """True when the user's own words in `text` name `act`: its title in
    order ("industrial dispute act", "Payment of Bonus Act", "Contract Labour
    Act" without the bracketed part) or a short form ("ID Act", "IR Code").

    The intent extractor's `named_acts` cannot answer this: for "draft a
    recovery application for unpaid wages of a factory worker" it listed the
    Payment of Wages and Minimum Wages Acts (2026-11-25), and the user's rule
    is that an old Act is cited only when the user asks for it. "factory
    worker" does not name the Factories Act: the title must end in its "Act"
    or "Code" word."""
    words = _seq(text)
    for alias, full in _ALIASES.items():
        if same_statute(full, act) and _contains(words, _seq(alias)):
            return True
    title = re.sub(r"\.csv$", "", act or "", flags=re.I)
    title = re.sub(r"[,\s]*\b(?:1[89]\d{2}|20\d{2})\b.*$", "", title)
    for variant in (title, re.sub(r"\([^)]*\)", " ", title)):
        if _contains(words, _seq(variant)):
            return True
    return False


def canonical(name: str) -> str:
    """Expand a known short form; otherwise return the name unchanged."""
    key = re.sub(r"[^a-z ]", "", (name or "").lower()).strip()
    key = re.sub(r"\s+\d{4}$", "", key)
    return _ALIASES.get(key, name)


def same_statute(a: str, b: str) -> bool:
    wa, ya = act_tokens(canonical(a))
    wb, yb = act_tokens(canonical(b))
    if not wa or wa != wb:
        return False
    return ya is None or yb is None or ya == yb


@dataclass(frozen=True)
class Replacement:
    old_act: str
    code: Code


def replacement_for(act_name: str) -> Replacement | None:
    """The Code that replaced `act_name`, if it is one of the 29 repealed Acts."""
    for code in LABOUR_CODES:
        for old in code.repealed:
            if same_statute(act_name, old):
                return Replacement(old, code)
    return None


def labour_code_named(act_name: str) -> Code | None:
    for code in LABOUR_CODES:
        if same_statute(act_name, code.name):
            return code
    return None


def involves_labour_law(names: Iterable[str]) -> bool:
    return any(replacement_for(n) or labour_code_named(n) for n in names if n)


def law_in_force_note(names: Iterable[str], user_named: Iterable[str] = ()) -> str:
    """A block for the drafter when the matter touches labour law, else "".

    `names` are the statutes the user named or the retrieval returned;
    `user_named` are the ones the user's request itself named. The note
    names the repealed Acts among `names` first, then lists every Code with
    the Acts it replaced, because a draft on one labour Act routinely cites
    others nobody named (bonus, gratuity, overtime under the Factories Act).

    A repealed Act's section numbers are never cited, and the Act itself is
    mentioned once, only when the user named it (user's lawyer team,
    2026-11-26: new sections only). Before 2026-11-25, every draft carried
    the old Act as a bracketed alternative ("[where the dues accrued before
    21 November 2025: read with Section 15 of the Payment of Wages Act,
    1936]"), in the title and beside every definition, on a request that
    never mentioned that Act. The 2026-11-25 wording still put "read with
    Section 33C(2) ... (since repealed)" into the title when the user named
    the Industrial Disputes Act, and the draft repeated it 12 times.

    One case takes the old Act (the lawyers' answer 5, 2026-11-26): money
    due under the Industrial Disputes Act that fell due wholly before the
    Codes came into force is claimed under its section 33C, before the
    Industrial Tribunal (their forum decision). The other repealed Acts
    stay on the Codes until the lawyers decide them.
    """
    names = [n for n in names if n]
    if not involves_labour_law(names):
        return ""
    when = LABOUR_CODES_IN_FORCE_FROM.strftime("%d %B %Y").lstrip("0")
    asked = {r.old_act for r in (replacement_for(n) for n in user_named if n) if r}
    named = []
    for n in names:
        r = replacement_for(n)
        if r and r.old_act not in [x.old_act for x in named]:
            named.append(r)
    lines = [
        "## LAW IN FORCE — read before citing any labour statute",
        f"The four Labour Codes came into force on {when} and repealed the Acts "
        "listed below, each under the Code's own repeal-and-savings section.",
    ]
    for r in named:
        repealed = (f"is REPEALED; it was replaced by the {r.code.name} "
                    f"(section {r.code.repeal_section}).")
        if r.old_act in asked:
            lines.append(f"- The request names the {r.old_act}, which {repealed} "
                         "Mention it once, without its section numbers.")
        else:
            lines.append(f"- The {r.old_act} {repealed} The request does not name it: "
                         "do not mention it.")
    lines += [
        "For a document drafted today:",
        "- Proceed under the Code alone: the title, the body and the prayer cite only "
        "the Code's own section numbers. Do not cite a Code section unless its text, "
        "as retrieved, supports the point.",
        "- Never cite a section number of a repealed Act, except in the one case "
        "below where the old Act governs: not in the title, body, prayer or "
        "verification, not in brackets, and not as the \"erstwhile\", "
        "\"corresponding\" or \"saved\" provision. Do not mention a repealed Act the "
        "user's request or uploaded documents do not name.",
        "- Where the request names a repealed Act, or one of its sections (\"Section "
        "33C(2)\"), and that case does not apply, use the Code section that replaces "
        "it and mention the named Act ONCE, in one sentence and without its section "
        "numbers: the Code repealed and replaced it (name the Code's repeal section), "
        "and the rights that accrued under it are saved by that section and by "
        "section 6 of the General Clauses Act, 1897.",
        f"- THE ONE CASE: money due under the Industrial Disputes Act, 1947 that fell "
        f"due wholly before {when} (the request or the documents give a period or date "
        f"ending before then). The application proceeds under the Act's own provision, "
        "cited alone as the operative one: Section 33C(2) of the Industrial Disputes "
        "Act, 1947 to have money or a benefit computed, or Section 33C(1) for money "
        "due under a settlement or award (the provisions sections 59(2) and 59(1) of "
        "the Code replaced). Section 104 of the Industrial Relations Code, 2020 and "
        "section 6(e) of the General Clauses Act, 1897 let a remedy for an accrued "
        "right be started as if the Act were not repealed; say so once. Address a "
        "Section 33C(2) application to the Industrial Tribunal, which took over the "
        "Labour Courts' work, never to a Labour Court. Where the period is not given, "
        f"or any part of the dues fell due on or after {when}, proceed under the Code. "
        "Naming Section 33C(2), or the Industrial Disputes Act, does not show that the "
        "dues are old: a request for an application \"under Section 33C(2)\" that gives "
        f"no period ending before {when} is titled and pleaded under Section 59(2) of "
        "the Industrial Relations Code, 2020, and cites no Section 33C anywhere.",
        "- A judgment decided under a repealed Act may be cited for what it held: "
        "describe the holding without the old section number, and never say it was "
        "decided under the Code.",
        "- Describing an uploaded document, or an earlier award, settlement or order, "
        "as it reads is not citing the Act. A document filed in a proceeding begun "
        f"under the old Act before {when} keeps that proceeding's title.",
        f"- Do not state whether the right accrued before or after {when} unless "
        "the user said so.",
        "Acts replaced:",
    ]
    for code in LABOUR_CODES:
        lines.append(f"- {code.name} (s.{code.repeal_section}): " + "; ".join(code.repealed) + ".")
    return "\n".join(lines) + "\n"
