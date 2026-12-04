"""Collapse long lists of signal names into a few readable, expandable groups."""
# Big chips (a CPU with 100 pins, a block with hundreds of internal signals) are
# unreadable as one row per name. Names usually encode their family: R0..R12,
# IRQ0_ENABLED/IRQ0_PENDING, SVC_PRIORITY/PENDSV_PRIORITY. Group by those first;
# any long run of unrelated leftovers then folds into "first … last" ranges, in
# the design's own order. Grouping is presentation only: every member keeps its
# own live signal, and an expanded group shows its members exactly as before.

from collections import defaultdict
from dataclasses import dataclass
import re


GROUP_MINIMUM = 3   # a family needs this many members to become a group
GROUP_WHEN_OVER = 16  # lists this long or shorter are shown as they are
MAX_ROWS = 24  # past this, runs of ungrouped names fold into ranges
RUN_SIZE = 8  # names per folded range


@dataclass(frozen=True)
class NameGroup:
    key: str  # stable identity, used to remember which groups are open
    label: str  # what the row shows, e.g. "R0–R12" or "IRQ0_*"
    members: tuple  # original names, in their original order
    children: tuple = ()  # for a section: its rows (names and groups), shown when opened


def expand_rows(rows, is_open):
    """Rows as displayed: an open group shows itself (as a header), then its contents."""
    for row in rows:
        yield row
        if isinstance(row, NameGroup) and is_open(row):
            yield from expand_rows(row.children or row.members, is_open)


def short_name(name):
    """The last part of a hierarchical name: 'core.regs.R3' -> 'R3'."""
    return name.rsplit(".", 1)[-1].removeprefix("ooc_logic.")


def group_rows(names, *, minimum=GROUP_MINIMUM, when_over=GROUP_WHEN_OVER, max_rows=MAX_ROWS):
    """Rows for a list of names: each row is a name (str) or a NameGroup.

    Rows keep the order of their first member. Short lists come back unchanged.
    """
    names = list(dict.fromkeys(names))
    if len(names) <= when_over:
        return names
    groups, used = [], set()

    def take(key, label, members):
        members = [name for name in names if name in set(members)]
        groups.append(NameGroup(key, label, tuple(members)))
        used.update(members)

    # 1. Numbered families: R0..R12, RAM0..RAM10, regs_word0..regs_word12.
    numbered = defaultdict(list)
    for name in names:
        if match := re.fullmatch(r"(.*?\D)(\d+)", short_name(name)):
            numbered[match[1]].append((int(match[2]), name))
    for stem, entries in numbered.items():
        if len(entries) >= minimum:
            entries.sort()
            take(f"#{stem}", f"{stem}{entries[0][0]}–{stem}{entries[-1][0]}", [name for _, name in entries])
    # 2. Shared first word (IRQ0_*), then shared last word (*_PRIORITY).
    for side in ("first", "last"):
        words = defaultdict(list)
        for name in names:
            short = short_name(name)
            if name in used or "_" not in short.strip("_"):
                continue
            word = short.split("_", 1)[0] if side == "first" else short.rsplit("_", 1)[1]
            if word:
                words[word].append(name)
        for word, members in words.items():
            if len(members) >= minimum:
                take(f"{side}:{word}", f"{word}_*" if side == "first" else f"*_{word}", members)
    rows = _ordered(names, groups, used)
    if len(rows) <= max_rows:
        return rows
    # 3. Still too many rows: fold long runs of ungrouped names into ranges.
    folded, run = [], []

    def flush():
        if len(run) <= 3:
            folded.extend(run)
        else:
            # Even chunks of at most RUN_SIZE: 11 names fold as 6 + 5, not 8 + 3.
            chunks = -(-len(run) // RUN_SIZE)
            size = -(-len(run) // chunks)
            for start in range(0, len(run), size):
                part = run[start:start + size]
                if len(part) == 1:
                    folded.append(part[0])
                    continue
                first, last = short_name(part[0]), short_name(part[-1])
                folded.append(NameGroup(f"run:{part[0]}", f"{first} … {last}", tuple(part)))
        run.clear()

    for row in rows:
        if isinstance(row, str):
            run.append(row)
        else:
            flush()
            folded.append(row)
    flush()
    if len(folded) <= max_rows:
        return folded
    # 4. A big flat design (hundreds of uniquely named signals) is still too
    # long: bundle consecutive rows into at most max_rows sections. Opening a
    # section shows its rows, whose families open in turn.
    size = -(-len(folded) // max_rows)
    sections = []
    for start in range(0, len(folded), size):
        part = folded[start:start + size]
        if len(part) == 1:
            sections.append(part[0])
            continue
        members = tuple(name for row in part for name in (row.members if isinstance(row, NameGroup) else (row,)))
        first, last = members[0], members[-1]
        sections.append(NameGroup(f"section:{first}", f"{short_name(first)} … {short_name(last)}",
                                  members, tuple(part)))
    return sections


def _ordered(names, groups, used):
    first_index = {name: index for index, name in enumerate(names)}
    placed = [(first_index[group.members[0]], group) for group in groups]
    placed += [(first_index[name], name) for name in names if name not in used]
    return [row for _, row in sorted(placed, key=lambda item: item[0])]
