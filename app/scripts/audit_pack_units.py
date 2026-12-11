"""Print the order units every catalogue product will accept.

1. Export the active catalogue to CSV with the columns
   medicine_id, medicine_name, description. In psql, for example:
     \\copy (select medicine_id, medicine_name, description from <medicines_table>
             where is_active) to 'catalogue.csv' csv header
2. python scripts/audit_pack_units.py catalogue.csv

Check every line with the pharmacy. Rows marked UNKNOWN accept any unit
until a rule in app/services/pack_rules.py (or an allowed_units column)
covers them. Rows marked CHECK have a natural unit that the rules do not allow.

Place this file at scripts/audit_pack_units.py.
"""
import csv
import sys

from app.services.pack_rules import allowed_units


def main(path: str) -> None:
    unknown = 0
    with open(path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        units = allowed_units(row["medicine_name"], row.get("description"))
        if units is None:
            unknown += 1
            label = "UNKNOWN"
        else:
            label = "/".join(sorted(unit.value for unit in units))
        print(f"{row['medicine_id']:<12} {label:<16} {row['medicine_name']} | {row.get('description') or ''}")
    print(f"\n{len(rows)} products, {unknown} with an unknown pack.")


if __name__ == "__main__":
    main(sys.argv[1])