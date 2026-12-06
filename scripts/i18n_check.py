#!/usr/bin/env python3
"""List UI strings missing from a translation catalog (default zh), or unused catalog entries.

    python3 scripts/i18n_check.py            # missing entries
    python3 scripts/i18n_check.py --stub     # print missing entries as JSON to fill in
    python3 scripts/i18n_check.py --unused   # catalog entries no longer used
"""
import json
import re
import sys
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "platform" / "app"
LANG = next((a for a in sys.argv[1:] if not a.startswith("-")), "zh")
PAT = re.compile(r"""(?<![\w.])(?:_|tr|N_)\(\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')""", re.S)
DATA_PAT = re.compile(r"""\b(?:label|description|guide|help|desc)"?\s*[:=]\s*N_\(""")


def strings():
    found = {}
    for f in [p for p in APP.rglob("*.py") if p.name != "i18n.py"] + [p for p in APP.rglob("*.html") if "/help/" not in str(p) or p.name == "_layout.html"]:
        text = f.read_text(encoding="utf-8")
        # join implicit string concatenation inside N_( "a" "b" )
        for m in re.finditer(r"""(?<![\w.])(?:_|tr|N_)\(\s*((?:"(?:[^"\\]|\\.)*"\s*)+|(?:'(?:[^'\\]|\\.)*'\s*)+)""", text, re.S):
            parts = re.findall(r""""((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)'""", m.group(1))
            s = "".join(a or b for a, b in parts)
            s = s.encode().decode("unicode_escape").encode("latin-1").decode("utf-8") if "\\" in s else s
            if s:
                found.setdefault(s, f.relative_to(APP).as_posix())
    return found


def main():
    cat_path = APP / "i18n" / f"{LANG}.json"
    cat = json.loads(cat_path.read_text(encoding="utf-8")) if cat_path.exists() else {}
    used = strings()
    if "--unused" in sys.argv:
        for k in cat:
            if k not in used:
                print(k)
        return
    missing = {k: v for k, v in used.items() if k not in cat}
    if "--stub" in sys.argv:
        print(json.dumps({k: "" for k in missing}, ensure_ascii=False, indent=1))
    else:
        for k, f in sorted(missing.items(), key=lambda x: x[1]):
            print(f"{f}: {k}")
        print(f"{len(missing)} missing of {len(used)}", file=sys.stderr)
    sys.exit(1 if missing else 0)


if __name__ == "__main__":
    main()
