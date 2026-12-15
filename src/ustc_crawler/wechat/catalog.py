"""Read account names and stable numeric IDs, without importing profile or credential fields."""

from __future__ import annotations

import csv
from pathlib import Path

from .records import Account, from_biz, text


def read_catalog(path: Path) -> list[Account]:
    accounts = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            mp_id = text(row.get("id"))
            if row.get("faker_id") and from_biz(row["faker_id"]) != mp_id:
                raise ValueError("mismatched catalog account")
            aliases = tuple(a.strip() for a in text(row.get("aliases")).split("|") if a.strip())
            account = Account(mp_id, text(row.get("name") or row.get("公众号名称")), aliases)
            if mp_id in accounts:
                raise ValueError("duplicate catalog account")
            accounts[mp_id] = account
    if not accounts:
        raise ValueError("empty account catalog")
    return list(accounts.values())
