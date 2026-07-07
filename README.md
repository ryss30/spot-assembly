# spot-assembly — a Claude skill that edits UGC ad spots

Give Claude a talking-head video and a few B-roll clips. It edits a finished 9:16 ad spot: B-roll placed by meaning on real speech pauses, punch-in zooms, synced captions, music, optional disclaimer, and a QC gate that refuses to ship a broken cut.

The editing playbook was not written in theory: a professional ad editor rejected 40+ versions on a live campaign until the algorithm earned approval. Every rule in `EDITING_CANON.md` is a rejection that became a specification.

## Install

1. Download `spot-assembly.skill` from this repo.
2. Give the file to Claude (Cowork or Claude Code) and ask it to install the skill.
3. Put your talking-head video and B-roll clips in a folder, say "assemble a spot".

Dependencies: ffmpeg, python3, PIL, numpy (Claude installs them if missing).

## What's inside

- `SKILL.md` — the skill definition and workflow (two layers: B-roll first, your approval, then zooms).
- `EDITING_CANON.md` — the full editing playbook.
- `tools/` — deterministic assembler (build / qc / perceive) and the two-layer auto-timing planner.

## Where the inputs come from

This skill edits; it does not create source material. If you need the upstream pieces — an AI avatar talking-head, app B-roll, or ranked ad concepts tuned to your brand — that is what [Orcool](https://get.orcool.com) does.
