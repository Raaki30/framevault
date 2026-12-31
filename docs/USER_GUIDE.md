# FrameVault User Guide (v1.0.0)

## 1. Local-First Safety Principles
- **Offline by default**: Your catalog, thumbnails, previews, and AI analysis run 100% locally. No photographs are ever uploaded.
- **Originals are protected**: Import supports **Reference** (catalog in place) and **Safe Copy** (originals untouched). Physical organization defaults to **COPY**; **MOVE** requires explicit confirmation and records full rollback logs.
- **No silent deletion**: Pressing `Delete` opens a confirmation dialog offering *Remove from Catalog Only* or *Move to Recoverable Quarantine*.

## 2. Recommended Photography Workflow
1. **Import**: Click **+ Import Photos**, browse to your SD card or shoot folder, choose *Safe Copy* (for memory cards) or *Reference* (for existing library folders), and start import. RAW+JPEG pairs are automatically linked.
2. **Pass 1 — Technical Culling**: Open the **Culling** tab and click **Run Pass 1 Technical Screen** (or **Run Local AI Analysis** in Events) to flag blurry, out-of-focus, or clipped-exposure frames with explanations.
3. **Pass 2 — Similarity & Bursts**: Review Exact Duplicates (`SHA-256`), Near-Duplicates (`dHash`), and Burst Sequences. Click **Compare** to inspect 2–4 frames side-by-side with synchronized zoom/pan and live sharpness badges.
4. **Pass 3 & 4 — Artistic & Final Selection**: Use keyboard shortcuts in Library Grid, Contact Sheet, or Full-Screen Loupe:
   - `P` Pick | `X` Reject | `U` Unflag
   - `1`–`5` Star Rating | `0` Clear Rating
   - `←` / `→` Navigate | `Space` Full-Screen Loupe | `I` EXIF Overlay
   - `C` Compare Selected (2–4 frames) | `Delete` Safe Removal Modal
5. **Event Organization & Timeline**: Open **Events**, create an event project using a template (*Graduation*, *Concert*, *Wedding*, *Conference*, *Campus Event*, or custom), add your rundown times, run **AI Classify Phases**, approve suggestions, and check **Timeline Intelligence** for gaps or missing phases.
6. **Storytelling & Portfolio**: Inspect the **8-Beat Story Coverage Dashboard**, generate virtual curated collections (*Best of Event*, *Storytelling Sequence*, *Press/Media*) with zero duplicate files, and explore **Portfolio** candidates + **Cross-Event Visual Discovery**.
7. **Physical Organization & XMP Sidecars**: Use the Right Sidebar to batch-apply Copyright/Photographer/Caption/Keywords (writes `.xmp` sidecars with `.xmp.bak` backups). Use **Organization** to preview and execute collision-safe renaming and folder filing—with one-click rollback if needed.

## 3. Catalog Backup & Recovery
- Click **Backup Catalog** in the left sidebar at any time to create a hot SQLite snapshot under `%LOCALAPPDATA%\FrameVault\backups\`.
- Click **Verify Missing Files** after moving drives or folders, and relink moved files without losing ratings, flags, or event assignments.
