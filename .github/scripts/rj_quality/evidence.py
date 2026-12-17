"""Validate a PR description as data. Never run any contributor-supplied commands."""

import re

from guide import checked

LOCAL = r"(?:#|renoukhan39-bit/rj-metabase#|https://github\.com/renoukhan39-bit/rj-metabase/issues/)"
CLOSE = r"(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)"
LINK = re.compile(rf"(?im)^(?:[-*] +)?({CLOSE}|refs?)[ \t]+{LOCAL}([1-9][0-9]{{0,8}})[ \t]*[.]?[ \t]*$")
TESTED = re.compile(r"- Tested `([0-9a-f]{40})` on (\S.*)")
PASS = re.compile(r"- PASS `([^`\s<>][^`<>\r\n]*)` (?:—|-) [1-9][0-9]* passed, 0 failed, 0 skipped")


def visible_text(body):
    """Strip examples and template prompts before counting issue links and results."""
    text = re.sub(r"<!--.*?(?:-->|\Z)", "", body or "", flags=re.S)
    fence = None
    for line in text.splitlines():
        if fence:
            if re.fullmatch(r" {0,3}" + fence + r"\s*", line):
                fence = None
        elif match := re.match(r" {0,3}(`{3,}|~{3,})", line):
            marker = match[1]
            fence = marker[0] + "{" + str(len(marker)) + ",}"
        elif not line.startswith(("    ", "\t")):
            yield line.rstrip()


def section(text, heading):
    parts = re.split(rf"(?im)^### +{re.escape(heading)}[ \t]*$", text)
    if len(parts) != 2:
        raise ValueError(f"Include exactly one ### {heading} section.")
    lines = re.split(r"(?m)^#{1,6}[ \t]", parts[1], maxsplit=1)[0].splitlines()
    return [line.strip() for line in lines if line.strip()]


def evidence(body, head):
    text = "\n".join(visible_text(body))
    prose = re.sub(r"`[^`\n]*`", "", text)
    if tracker := re.search(rf"(?i)\b{CLOSE}:?\s+{LOCAL}(1|24|25|28)\b", prose):
        raise ValueError(f"Keep the master tracker open. Use Refs #{tracker[1]}.")
    links = LINK.findall(prose)
    if len(links) != 1:
        raise ValueError("Use one standalone issue line, e.g. Closes #8 or Refs #1 for maintenance.")
    verb, number = links[0]
    rows = section(text, "Requirements and dependencies")
    if len(rows) < 3 or not re.fullmatch(r"\|(?:\s*:?-{3,}:?\s*\|){3}", rows[1]):
        raise ValueError("Fill in the three-column requirements table from the PR template.")
    for row in rows[2:]:
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        if len(cells) != 3 or any(c.lower() in ("", "-", "tbd", "todo", "...") for c in cells):
            raise ValueError("Map each requirement to code, a test and the observed result.")
    results = section(text, "Test evidence")
    tested = results and TESTED.fullmatch(results[0])
    if not tested or tested[1] != head or tested[2].startswith("<"):
        raise ValueError(
            "Start Test evidence with '- Tested `HEAD_SHA` on environment' for the current PR head."
        )
    if len(results) < 2 or any(not PASS.fullmatch(line) for line in results[1:]):
        raise ValueError(
            "Report real test counts, e.g. '- PASS `command` — 4 passed, 0 failed, 0 skipped'. "
            "Fix failures and run missing tests before requesting a merge."
        )
    if [line.replace("[X]", "[x]", 1) for line in section(text, "Mandatory checklist")] != checked():
        raise ValueError("Complete the mandatory checklist from the PR template and supply the evidence.")
    if len(set(results[1:])) != len(results[1:]) or any(
        re.fullmatch(
            r"(?:true|echo(?: .*?)?|command|todo|tbd|\.\.\.)", PASS.fullmatch(line)[1].strip(), re.I
        )
        for line in results[1:]
    ):
        raise ValueError("Report distinct, executable test commands.")
    handoff = section(text, "Handoff")
    for label in ("Next", "Remaining"):
        if not any(re.fullmatch(rf"- {label} [^\s<].+", line) for line in handoff):
            raise ValueError("Name the next owner and remaining work using '- Next …' and '- Remaining …'.")
    return int(number), not verb.lower().startswith("ref")
