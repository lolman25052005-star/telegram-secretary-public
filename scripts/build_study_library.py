"""Build an atomic, read-only student library index from a scoped Drive manifest.

Use only published source text bound to the exact listed Drive file, not text
from a private predecessor. A localPath is the original binary, verified by MD5.
"""

import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from document_reader import read_document
from study_library import DRIVE_ID, MIMES, PUBLISHED_FOLDER


def string(value, limit):
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= limit
        or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in value)
    ):
        raise ValueError("invalid library metadata")
    return value


def chunks(value):
    # Avoid cutting the context of every page at the first 12k characters.
    pos = 0
    while pos < len(value):
        end = min(len(value), pos + 1200)
        if end < len(value):
            cut = max(value.rfind("\n", pos + 550, end), value.rfind(". ", pos + 550, end))
            if cut > pos:
                end = cut + 1
        passage = " ".join(value[pos:end].split())
        if passage:
            yield passage
        if end == len(value):
            break
        pos = max(pos + 1, end - 80)


async def populate(manifest, out, root):
    if root != PUBLISHED_FOLDER:
        raise ValueError("unrecognised published root")
    out = Path(out)
    if not out.parent.is_dir():
        raise ValueError("index parent is missing")
    fd, tmp = tempfile.mkstemp(prefix=".study-index-", suffix=".sqlite", dir=out.parent)
    os.close(fd)
    db = sqlite3.connect(tmp)
    files = passages = 0
    try:
        db.executescript("""
        PRAGMA journal_mode=DELETE;
        CREATE TABLE metadata(folder TEXT NOT NULL);
        CREATE TABLE files(id TEXT PRIMARY KEY,name TEXT,mime TEXT,size INTEGER,version TEXT,checksum TEXT,ancestors TEXT,path TEXT);
        CREATE VIRTUAL TABLE titles USING fts5(file UNINDEXED, body);
        CREATE VIRTUAL TABLE passages USING fts5(file UNINDEXED, body);
        """)
        db.execute("INSERT INTO metadata VALUES (?)", (root,))
        with Path(manifest).open(encoding="utf-8-sig") as src:
            for line in src:
                rec = json.loads(line)
                if not isinstance(rec, dict):
                    raise ValueError("invalid library record")
                if rec.get("mimeType") not in MIMES:
                    continue
                if not isinstance(rec.get("ancestorIds"), list) or rec["ancestorIds"][:1] != [root]:
                    raise ValueError("wrong library scope")
                chain = rec["ancestorIds"]
                file_id = rec["id"]
                if (
                    not 1 <= len(chain) <= 16
                    or not all(isinstance(x, str) and DRIVE_ID.fullmatch(x) for x in [*chain, file_id])
                    or len(set(chain + [file_id])) != len(chain) + 1
                    or rec.get("parents") != chain[-1:]
                ):
                    raise ValueError("invalid library parent chain")
                name = string(rec["name"], 250)
                path = rec.get("path", [])
                if not isinstance(path, list) or len(path) > 20:
                    raise ValueError("invalid library path")
                label = " / ".join(string(s, 250) for s in path)
                version = str(rec.get("version") or "")
                if version and (len(version) > 64 or not version.isascii() or not version.isdecimal()):
                    raise ValueError("invalid library version")
                size = int(rec["size"])
                if not 0 < size <= 2**45:
                    raise ValueError("invalid size")
                checksum = (rec.get("sha256Checksum") or rec.get("md5Checksum") or "").lower()
                if not version and not checksum:
                    raise ValueError("no revision or checksum")
                if checksum and (
                    len(checksum) not in (32, 64) or any(c not in "abcdef0123456789" for c in checksum)
                ):
                    raise ValueError("invalid checksum")
                text = rec.get("text", "")
                if not isinstance(text, str) or "\x00" in text or len(text) > 12_000_000:
                    raise ValueError("invalid library text")
                if not text and rec.get("localPath") and size <= 8 * 1024 * 1024:
                    local = Path(rec["localPath"])
                    if (
                        local.is_symlink()
                        or not local.is_file()
                        or local.stat().st_size != size
                        or not checksum
                    ):
                        raise ValueError("unverified original")
                    data = local.read_bytes()
                    algorithm = "sha256" if len(checksum) == 64 else "md5"
                    if (
                        len(data) != size
                        or hashlib.new(algorithm, data, usedforsecurity=False).hexdigest() != checksum
                    ):
                        raise ValueError("original checksum mismatch")
                    out_text = await read_document(data, filename=name, mime_type=rec["mimeType"])
                    if out_text["status"] in {"ok", "truncated"}:
                        text = out_text["text"]
                db.execute(
                    "INSERT INTO files VALUES(?,?,?,?,?,?,?,?)",
                    (file_id, name, rec["mimeType"], size, version, checksum, json.dumps(chain), label),
                )
                db.execute("INSERT INTO titles(file,body) VALUES(?,?)", (file_id, name + " " + label))
                for part in chunks(text):
                    db.execute("INSERT INTO passages(file,body) VALUES(?,?)", (file_id, part))
                    passages += 1
                files += 1
        if not files:
            raise ValueError("empty published inventory")
        db.execute("INSERT INTO titles(titles) VALUES('optimize')")
        db.execute("INSERT INTO passages(passages) VALUES('optimize')")
        db.commit()
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("index integrity")
        db.close()
        os.replace(tmp, out)
        return {"files": files, "passages": passages}
    finally:
        db.close()
        Path(tmp).unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--folder", required=True)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(populate(args.manifest, args.output, args.folder))))
