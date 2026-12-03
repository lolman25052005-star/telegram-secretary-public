"""Convert the November published IKM receipts to a scoped input manifest.

Never opens a raw source_path. The human release defines the material, the
Drive breadth-first listing proves its parent chain, and a published clean
text may only bind by an exact PDF checksum and original Drive link.
"""

import argparse
import hashlib
import json
import re
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from study_library import MIMES, PUBLISHED_FOLDER

FOLDER = "application/vnd.google-apps.folder"
PUBLIC_SECTIONS = {"NEIKM", *(f"{n} курс" for n in range(1, 7))}


def load(p):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def convert(release, out):
    inventory = load(release / "final_human_consolidated_manifest.json")
    if (
        not inventory.get("complete")
        or inventory.get("mismatches")
        or inventory.get("unbound_actual_files")
    ):
        raise ValueError("unverified publication receipt")
    entries = inventory["records"]
    by_url = {r["public_url"]: r for r in entries}
    graph = {}
    for shard in sorted((release / "final_human_bfs_shards").glob("final_batch_*.json")):
        batch = load(shard)
        if batch.get("read_only") is not True:
            raise ValueError("invalid listing")
        for item in batch["items"]:
            if item["id"] in graph and graph[item["id"]] != item:
                raise ValueError("conflicting listing")
            graph[item["id"]] = item
    clean = release / "public_ai_release"
    copies = {}
    for p in (clean / "texts").rglob("*.txt"):
        copies.setdefault(p.name, []).append(p)
    verified = {}
    for row in load(clean / "Каталог источников.json")["sources"]:
        original = by_url.get(row.get("original_url"))
        sha = row.get("original_sha256")
        if (
            row.get("quality") != []
            or not original
            or not original.get("matches_expected")
            or original.get("expected_sha256") != sha
            or original.get("source_id") != row.get("id")
        ):
            continue
        paths = copies.get(row.get("text_filename"), [])
        if len(paths) != 1:
            continue
        candidate = paths[0]
        if (
            candidate.is_symlink()
            or not candidate.resolve().is_relative_to(clean.resolve())
            or candidate.stat().st_size > 12_000_000
        ):
            continue
        b = candidate.read_bytes()
        if hashlib.sha256(b).hexdigest() != row.get("text_sha256"):
            continue
        verified[sha] = b.decode("utf-8-sig")
    n = texts = 0
    with out.open("w", encoding="utf-8", newline="\n") as f:
        for r in entries:
            if r.get("matches_expected") is not True:
                continue
            expected = r.get("expected_relative_path")
            if (
                (expected and r["actual_path"] != expected)
                or r["actual_name"] != r["expected_name"]
                or r["actual_parent_id"] != r["expected_parent_id"]
            ):
                continue
            parts = r["actual_path"].split("/")
            if parts[0] not in PUBLIC_SECTIONS or len(parts) < 2:
                continue
            if any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in r["actual_path"]):
                continue
            item = graph.get(r["remote_id"])
            if (
                not item
                or item["mime_type"] not in MIMES
                or item["name"] != r["actual_name"]
                or int(item["size"]) != r["actual_bytes"]
                or item["parent_id"] != r["actual_parent_id"]
            ):
                continue
            parents = []
            seen = {item["id"]}
            walker = item
            labels = []
            while walker["parent_id"] != PUBLISHED_FOLDER:
                walker = graph.get(walker["parent_id"])
                if not walker or walker["mime_type"] != FOLDER or walker["id"] in seen or len(seen) > 15:
                    break
                seen.add(walker["id"])
                parents.insert(0, walker["id"])
                labels.insert(0, walker["name"])
            else:
                if labels != parts[:-1]:
                    continue
                sha = r.get("expected_sha256") or ""
                if not re.fullmatch("[a-fA-F0-9]{64}", sha):
                    continue
                body = verified.get(sha, "")
                record = {
                    "id": item["id"],
                    "name": item["name"],
                    "mimeType": item["mime_type"],
                    "size": r["actual_bytes"],
                    "ancestorIds": [PUBLISHED_FOLDER, *parents],
                    "parents": [item["parent_id"]],
                    "path": labels,
                    "sha256Checksum": sha,
                    "text": body,
                }
                if r["public_url"] != "https://drive.google.com/file/d/" + item["id"] + "/view":
                    continue
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
                n += 1
                texts += bool(body)
    return {"files": n, "with_verified_text": texts, "distinct_verified_source_hashes": len(verified)}


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("release", type=Path)
    p.add_argument("output", type=Path)
    a = p.parse_args()
    print(json.dumps(convert(a.release, a.output)))
