"""Folding long signal lists into name families and ranges for big-chip views."""

import unittest

from circuitlab.viewer.name_groups import NameGroup, expand_rows, group_rows


def labels(rows):
    return [row.label if isinstance(row, NameGroup) else row for row in rows]


class NameGroupTest(unittest.TestCase):
    def test_short_lists_are_left_alone(self):
        names = [f"R{i}" for i in range(13)]
        self.assertEqual(group_rows(names), names)

    def test_numbered_first_word_and_last_word_families(self):
        names = (["PC", "SP"] + [f"R{i}" for i in range(13)]
                 + ["IRQ0_ENABLED", "IRQ0_PENDING", "IRQ0_ACTIVE"]
                 + ["SVC_PRIORITY", "PENDSV_PRIORITY", "SYSTICK_PRIORITY"] + ["FAULT"])
        rows = group_rows(names)
        self.assertEqual(labels(rows), ["PC", "SP", "R0–R12", "IRQ0_*", "*_PRIORITY", "FAULT"])
        registers = rows[2]
        self.assertEqual(registers.members, tuple(f"R{i}" for i in range(13)))
        # Every name appears exactly once, in a row or a group.
        flat = [name for row in rows for name in (row.members if isinstance(row, NameGroup) else (row,))]
        self.assertEqual(sorted(flat), sorted(names))

    def test_hierarchical_names_group_by_their_last_part(self):
        names = [f"core.regs.r{i}" for i in range(20)]
        rows = group_rows(names)
        self.assertEqual(labels(rows), ["r0–r19"])

    def test_long_runs_of_unrelated_names_fold_into_even_ranges(self):
        names = [f"signal_{word}" for word in "abcdefghijk"]  # one first-word family
        unrelated = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel",
                     "india", "juliet", "kilo"]
        rows = group_rows(unrelated + [f"x{i}" for i in range(20)], max_rows=3)
        folded = [row for row in rows if isinstance(row, NameGroup) and row.key.startswith("run:")]
        self.assertEqual([len(row.members) for row in folded], [6, 5])  # 11 -> 6 + 5, not 8 + 3
        self.assertEqual(folded[0].label, "alpha … foxtrot")
        self.assertEqual(labels(group_rows(names + unrelated[:6]))[0], "signal_*")

    def test_huge_flat_lists_become_sections_that_open_in_layers(self):
        words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india",
                 "juliet", "kilo", "lima", "mike", "november", "oscar", "papa", "quebec", "romeo"]
        names = [f"{word}{suffix}" for word in words for suffix in ("x", "y", "z", "w")] + [f"r{i}" for i in range(13)]
        rows = group_rows(names, max_rows=4)  # 9 ranges + the r family still exceed 4 rows
        self.assertLessEqual(len(rows), 4)
        section = next(row for row in rows if isinstance(row, NameGroup) and row.children)
        self.assertEqual(section.members[0], names[0])  # source order is kept
        closed = list(expand_rows(rows, lambda row: False))
        self.assertEqual(closed, rows)
        opened = list(expand_rows(rows, lambda row: row is section))
        self.assertEqual(opened[1:1 + len(section.children)], list(section.children))
        families = [row for row in rows if isinstance(row, NameGroup) and not row.children]
        inner = [row for row in section.children if isinstance(row, NameGroup)] + families
        self.assertTrue(all(row.members for row in inner))


if __name__ == "__main__":
    unittest.main()
