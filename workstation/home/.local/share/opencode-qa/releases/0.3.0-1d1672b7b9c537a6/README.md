# qa — measurement tools for the agent's own checks

MCP server (stdio, Code Mode via mcp-lazy). Deterministic: ffmpeg/OpenCV/numpy/whisper.cpp and the page's own
three.js/SVG objects; no model call.

| tool | what it measures |
|---|---|
| media_probe | kind, size, duration, fps/VFR, GIF delays (<20 ms → 100 ms in browsers), loop, transparency, audio start offset |
| media_motion | per-frame change timeline; jumps, flicker, blank, freeze, position jumps, loop seam, timing gaps — with timestamps |
| media_sheet | labelled contact sheet: uniform coverage + every anomaly (+first/last); or exact times; or a native-res region |
| audio_analyze | level/peak/clipping/DC, silences, sound events (start/end, character, onsets), whisper.cpp transcript, spectrogram |
| av_sync | sound vs picture offset from paired events (change onsets + velocity changes of the moving region) |
| image_measure | zoom (pixel grid, rulers), sample, profile (stroke widths), edges (sub-pixel alignment), path (stroke vs intended path), diff (regions) |
| scene_audit | web page on a fake clock at fixed times × fixed camera views; three.js mesh intersections (sliding / partial / joint / rigid) with depth and close-ups; SVG painted overlaps |

Pictures go to `~/.local/state/opencode-qa/out/<day>/` (kept 3 days, ≤ 2 GiB). Browser: visible Chrome on the agent
display `:418` (no headless programs on this host). Tests: `python3 tests/make_fixtures.py tests/fixtures && python3 tests/run.py tests/test_*.py`.
