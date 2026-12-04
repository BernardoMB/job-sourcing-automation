"""What the candidate reads names people in full; replies keep first names."""

from __future__ import annotations

from steward.briefing import full_name, with_last_names


def test_titles_and_pills_use_the_last_name_when_known():
    people = ["Dana Kimura", "Lucía Ortega"]
    assert with_last_names("Northwind: Recruiter Dana asks if Dana's offer works", people) == \
        "Northwind: Recruiter Dana Kimura asks if Dana Kimura's offer works"
    assert with_last_names("Dana Kimura confirms", people) == "Dana Kimura confirms"  # never doubled
    assert with_last_names("Lucía (Acme) thanks Alex", people) == "Lucía Ortega (Acme) thanks Alex"
    assert with_last_names("Danae and Dan wrote", people) == "Danae and Dan wrote"  # whole words only
    assert full_name("Dana", people) == "Dana Kimura"
    assert full_name("Victor", people) == "Victor"  # no last name known: left as is
    assert full_name("Priya Shah", people) == "Priya Shah"
