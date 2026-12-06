"""Retired CPU geometry entrypoint. Word/line geometry uses the authenticated GPU job queue.

No direct CLI inference: GPU admission, cancellation, checkpoints and ASR
coordination must be enforced by ragnode.server before a model is loaded.
"""


def extract(*args, **kwargs):
    raise RuntimeError("CPU_OCR_RETIRED: submit document.ocr geometry=words to the V100 queue")


if __name__ == '__main__':
    raise SystemExit("CPU_OCR_RETIRED: use authenticated V100 document.ocr geometry=words")
