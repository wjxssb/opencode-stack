# whisper.cpp models for tier1-browser watch (CPU transcription)

| file | sha256 | from |
|---|---|---|
| ggml-small-q5_1.bin | ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb | https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small-q5_1.bin (2026-10-24) |
| ggml-large-v3-turbo-q5_0.bin | 394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2 | https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin (2026-10-24) |

The adapter (server.py TRANSCRIBERS / VAD_MODEL) refuses a file whose sha256 differs. Chosen by measurement, see
~/opencode-tier1-attention-20261023/REPORT.md (0.4.5).
