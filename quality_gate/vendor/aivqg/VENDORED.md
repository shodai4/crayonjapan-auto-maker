# Vendored code — do not edit in place
# ================================
#
# `aivqg/` is a copy of AIVideoQualityGate
# (https://github.com/madebysaira/AIVideoQualityGate, MIT, commit
# a16555aee296dad79db8aa4cda78bdf971a07f77, 2026-08-14), vendored as the
# skeleton of this gate: ffprobe structure checks plus the ffmpeg
# black/freeze/loudness filters. The upstream project is tiny (0 stars) and
# unmaintained, so it is copied in rather than depended on; its own CLI
# (`qualitygate.py`) and example batch file were not vendored.
#
# What was changed when vendoring:
# - nothing in `checks.py`, `probe.py`, `profiles.py`, `report.py` or
#   `__init__.py`: they are byte-identical to the upstream commit, so a
#   future upstream fix can be dropped in by copying the files again.
# - `LICENSE` is the upstream MIT license, kept verbatim.
#
# Project-specific checks (caption width, still-image presence, voice/caption
# sync, silence, freeze windows the pipeline itself expects) live in
# `quality_gate/_gate.py`, not here.
