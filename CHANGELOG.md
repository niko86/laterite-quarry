# Changelog

Notable changes to laterite-quarry.

## 0.1.1 - 2026-11-28

No change to the code. The README's "Use" section now shows a command run
once with `uvx`, before the forms that assume an installed `quarry`.

## 0.1.0 - 2026-11-28

First release.

- `quarry bgs count` / `bgs pull`: BGS AGS exports by bounding box, planned into
  cells when an area holds more than the export limit.
- `quarry rvo list` / `rvo pull`: a curated catalogue of RVO AGS deliverables.
- `quarry list`, `check`, `cite`, `doctor`.
- Requests are refused unless they are https to a known host; responses and
  unpacked archives are size-capped; a pull is staged and only replaces the
  mirror once it has finished.
- Dataset names are restricted to one plain path component, so a pull can
  only ever replace its own folder in the mirror.
- `quarry holes`: an index of every borehole in a dataset, de-duplicated on
  BGS's own identifier, so a hole on a shared cell edge is counted once.
- `--files as-sent | per-project | archives` chooses how a pull is laid out;
  `per-project` merges a project's pieces into one AGS4 file.
- The gap between requests holds between runs, and `--interval` has a floor.
