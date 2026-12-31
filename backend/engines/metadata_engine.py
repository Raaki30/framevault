"""Metadata management & Adobe-compatible XMP sidecar engine (Phase 4).

Safety guarantees:
- Original RAW files are NEVER modified in place.
- Edits are stored in SQLite and written to standard `<filename_stem>.xmp` sidecar files.
- Existing `.xmp` sidecars are backed up to `<stem>.xmp.bak` before modification.
"""

from __future__ import annotations

import json
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from backend.core.database import CatalogDatabase, utc_now_iso

XMP_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="FrameVault">
  <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
    <rdf:Description rdf:about=""
      xmlns:dc="http://purl.org/dc/elements/1.1/"
      xmlns:xmp="http://ns.adobe.com/xap/1.0/"
      xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/">
    </rdf:Description>
  </rdf:RDF>
</x:xmpmeta>
"""


def write_xmp_sidecar(
    photo_path: Path,
    rating: int = 0,
    color_label: str | None = None,
    copyright_text: str | None = None,
    photographer: str | None = None,
    caption: str | None = None,
    keywords: list[str] | None = None,
) -> Path:
    """Write an Adobe-compatible XMP sidecar next to photo_path, backing up any prior XMP."""
    xmp_path = photo_path.with_suffix(".xmp")
    if xmp_path.is_file():
        bak_path = photo_path.with_suffix(".xmp.bak")
        shutil.copy2(xmp_path, bak_path)

    ns = {
        "x": "adobe:ns:meta/",
        "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
        "dc": "http://purl.org/dc/elements/1.1/",
        "xmp": "http://ns.adobe.com/xap/1.0/",
        "photoshop": "http://ns.adobe.com/photoshop/1.0/",
    }
    for prefix, uri in ns.items():
        ET.register_namespace(prefix, uri)

    root = ET.fromstring(XMP_TEMPLATE)
    desc = root.find(".//rdf:Description", ns)
    assert desc is not None

    desc.set(f"{{{ns['xmp']}}}Rating", str(int(rating)))
    if color_label:
        desc.set(f"{{{ns['xmp']}}}Label", color_label.capitalize())

    if copyright_text:
        rights = ET.SubElement(desc, f"{{{ns['dc']}}}rights")
        alt = ET.SubElement(rights, f"{{{ns['rdf']}}}Alt")
        li = ET.SubElement(alt, f"{{{ns['rdf']}}}li")
        li.set("{http://www.w3.org/XML/1998/namespace}lang", "x-default")
        li.text = copyright_text

    if photographer:
        creator = ET.SubElement(desc, f"{{{ns['dc']}}}creator")
        seq = ET.SubElement(creator, f"{{{ns['rdf']}}}Seq")
        li = ET.SubElement(seq, f"{{{ns['rdf']}}}li")
        li.text = photographer

    if caption:
        description = ET.SubElement(desc, f"{{{ns['dc']}}}description")
        alt = ET.SubElement(description, f"{{{ns['rdf']}}}Alt")
        li = ET.SubElement(alt, f"{{{ns['rdf']}}}li")
        li.set("{http://www.w3.org/XML/1998/namespace}lang", "x-default")
        li.text = caption

    if keywords:
        subj = ET.SubElement(desc, f"{{{ns['dc']}}}subject")
        bag = ET.SubElement(subj, f"{{{ns['rdf']}}}Bag")
        for kw in keywords:
            cleaned = kw.strip()
            if cleaned:
                li = ET.SubElement(bag, f"{{{ns['rdf']}}}li")
                li.text = cleaned

    tree = ET.ElementTree(root)
    tree.write(xmp_path, encoding="utf-8", xml_declaration=True)
    return xmp_path


class MetadataEngine:
    """Batch metadata editor with safe XMP sidecar persistence."""

    def __init__(self, db: CatalogDatabase) -> None:
        self.db = db

    def batch_update_metadata(
        self,
        photo_ids: list[int],
        copyright_text: str | None = None,
        photographer: str | None = None,
        caption: str | None = None,
        keywords: list[str] | None = None,
        keywords_mode: str = "replace",
        write_sidecar: bool = True,
    ) -> dict[str, Any]:
        if not photo_ids:
            return {"updated": 0, "sidecars_written": []}

        placeholders = ",".join("?" for _ in photo_ids)
        rows = self.db.query_all(
            f"""
            SELECT p.id, p.original_path, p.is_raw, p.rating, p.color_label,
                   m.copyright, m.photographer, m.caption, m.keywords_json
            FROM photos p
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            WHERE p.id IN ({placeholders})
            """,
            tuple(photo_ids),
        )

        sidecars_written: list[str] = []
        now = utc_now_iso()

        with self.db.transaction() as conn:
            for r in rows:
                new_copy = copyright_text if copyright_text is not None else r.get("copyright")
                new_photog = photographer if photographer is not None else r.get("photographer")
                new_cap = caption if caption is not None else r.get("caption")

                existing_kws = json.loads(r.get("keywords_json") or "[]")
                if keywords is not None:
                    cleaned = [k.strip() for k in keywords if k.strip()]
                    if keywords_mode == "append":
                        new_kws = sorted(set(existing_kws) | set(cleaned))
                    else:
                        new_kws = cleaned
                else:
                    new_kws = existing_kws

                conn.execute(
                    """
                    INSERT INTO photo_metadata (photo_id, copyright, photographer, caption, keywords_json)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(photo_id) DO UPDATE SET
                        copyright = excluded.copyright,
                        photographer = excluded.photographer,
                        caption = excluded.caption,
                        keywords_json = excluded.keywords_json
                    """,
                    (r["id"], new_copy, new_photog, new_cap, json.dumps(new_kws)),
                )
                conn.execute("UPDATE photos SET updated_at = ? WHERE id = ?", (now, r["id"]))

                if write_sidecar:
                    orig = Path(r["original_path"])
                    if orig.parent.is_dir():
                        xmp_file = write_xmp_sidecar(
                            photo_path=orig,
                            rating=r.get("rating") or 0,
                            color_label=r.get("color_label"),
                            copyright_text=new_copy,
                            photographer=new_photog,
                            caption=new_cap,
                            keywords=new_kws,
                        )
                        sidecars_written.append(str(xmp_file))

        return {"updated": len(rows), "sidecars_written": sidecars_written}
