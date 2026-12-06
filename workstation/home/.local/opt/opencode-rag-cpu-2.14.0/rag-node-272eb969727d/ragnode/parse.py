"""Document parsers on the V100, FP16, for the parse worker and the bake-off.

Every backend turns a page image into blocks in reading order, then into markdown:
  {"type": "title"|"text"|"table"|"formula"|"figure"|"caption"|"header"|"footer"|"footnote"|"list"|"code", "bbox": [x0,y0,x1,y1]
   as fractions of the page, "text": markdown text | "html": table | "latex": display formula}
Backends:
  layout-vlm   PP-DocLayoutV3 (layout and reading order) + an element VLM: PaddleOCR-VL-1.6 or GLM-OCR, each with its own
               task prompts (the two-stage pipeline both model cards describe). The VLM runs in transformers (``engine``
               "transformers") or in a private llama-server (``engine`` "llama.cpp": CUDA build for SM70, FP16 GGUF, bound to a
               Unix socket in the job directory, continuous batching over ``parallel`` slots). Transformers' generate decodes at
               26 ms a token for one crop and does not gain from batching on this card (measured 2026-11-14), hence llama.cpp.
  fake         ragnode.fake.Parser (tests).
Pages of a PDF are rendered at ``dpi`` (200 by default, the resolution of OmniDocBench's page images).
"""
from __future__ import annotations

import html as htmllib
import io
import math
import os
import re
import time

LAYOUT_TYPES = {
    "doc_title": "title", "paragraph_title": "title", "text": "text", "content": "text", "abstract": "text", "reference_content": "text",
    "reference": "text", "aside_text": "text", "algorithm": "code", "table": "table", "formula": "formula", "chart": "figure",
    "image": "figure", "seal": "figure", "figure_title": "caption", "vision_footnote": "caption", "footnote": "footnote",
    "header": "header", "footer": "footer", "number": "page_number", "formula_number": "formula_number",
}
SKIP_RECOGNITION = {"figure", "page_number", "formula_number"}
OUT_OF_BODY = {"header", "footer", "page_number"}


def render_pages(path, pages=None, dpi=200):
    """Yield one (1-based page number, PIL image) at a time; a long PDF never becomes an in-memory image list."""
    from PIL import Image, ImageOps
    if not str(path).lower().endswith(".pdf"):
        with Image.open(path) as source:
            if source.width*source.height>64_000_000:
                raise ValueError('PAGE_PIXEL_LIMIT: use explicit source regions')
            yield 1, ImageOps.exif_transpose(source).convert("RGB")
        return
    import fitz
    with fitz.open(path) as doc:
        if len(doc)>2000 or doc.needs_pass:
            raise ValueError('PDF encrypted or exceeds the page limit')
        if pages is not None and any(n<1 or n>len(doc) for n in pages):
            raise ValueError('Page outside document')
        wanted = pages or range(1, len(doc) + 1)
        for n in wanted:
            if 1 <= n <= len(doc):
                from .geometry import page_geometry
                page = doc[n - 1]
                if math.ceil(page.rect.width*dpi/72)*math.ceil(page.rect.height*dpi/72)>64_000_000:
                    raise ValueError('PAGE_PIXEL_LIMIT: use explicit source regions')
                geometry = page_geometry(page)
                pix = page.get_pixmap(dpi=dpi)
                image = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
                image.info['pdf_geometry'] = geometry
                yield n, image


# ---------------- OTSL (PaddleOCR-VL tables) -> HTML --------------------------------------------------------------------
_OTSL = re.compile(r"<(fcel|ecel|lcel|ucel|xcel|nl)>")


def otsl_to_html(s):
    """PaddleOCR-VL writes tables in OTSL: <fcel> cell with text, <ecel> empty, <lcel> merged left, <ucel> merged up,
    <xcel> both, <nl> row end. Rebuilt as HTML with colspan/rowspan."""
    if "<fcel>" not in s and "<ecel>" not in s:
        return s if "<table" in s else None
    rows, row, pos = [], [], 0
    tokens = []
    for m in _OTSL.finditer(s):
        if tokens:
            tokens[-1][1] = s[pos:m.start()]
        tokens.append([m.group(1), ""])
        pos = m.end()
    if tokens:
        tokens[-1][1] = s[pos:]
    for tag, text in tokens:
        if tag == "nl":
            rows.append(row)
            row = []
        else:
            row.append((tag, text.strip()))
    if row:
        rows.append(row)
    width = max((len(r) for r in rows), default=0)
    grid = [r + [("ecel", "")] * (width - len(r)) for r in rows]
    html, taken = ["<table>"], set()
    for i, r in enumerate(grid):
        html.append("<tr>")
        for j, (tag, text) in enumerate(r):
            if (i, j) in taken or tag in ("lcel", "ucel", "xcel"):
                continue
            cs = 1
            while j + cs < width and grid[i][j + cs][0] == "lcel":
                cs += 1
            rs = 1
            while i + rs < len(grid) and grid[i + rs][j][0] == "ucel":
                rs += 1
            for a in range(rs):
                for b in range(cs):
                    taken.add((i + a, j + b))
            attrs = (f' colspan="{cs}"' if cs > 1 else "") + (f' rowspan="{rs}"' if rs > 1 else "")
            html.append(f"<td{attrs}>{htmllib.escape(text)}</td>")
        html.append("</tr>")
    html.append("</table>")
    return "".join(html)


# PP-DocLayoutV3 label ids (inference.yml label_list): 15 inline_formula. The HF config names both 5 (display_formula) and 15
# "formula", so ids, not names, decide.
INLINE_LABEL_IDS = {15}
CONTAINERS = {"table", "figure", "text", "code"}


def _drop_contained(blocks, share=0.85):
    """A box lying (85 %) inside a table, figure, text or code box is read as part of it, not again on its own."""
    def area(b):
        x0, y0, x1, y1 = b["px"]
        return max(0.0, x1 - x0) * max(0.0, y1 - y0)
    keep = []
    for i, b in enumerate(blocks):
        inside = False
        for j, o in enumerate(blocks):
            if i == j or o["type"] not in CONTAINERS or area(o) <= area(b):
                continue
            x0, y0 = max(b["px"][0], o["px"][0]), max(b["px"][1], o["px"][1])
            x1, y1 = min(b["px"][2], o["px"][2]), min(b["px"][3], o["px"][3])
            if area(b) and max(0, x1 - x0) * max(0, y1 - y0) / area(b) >= share:
                inside = True
                break
        if not inside:
            keep.append(b)
    return keep


def blocks_to_markdown(blocks):
    out = []
    for b in blocks:
        t = b["type"]
        if t in OUT_OF_BODY or t in ("figure", "formula_number"):
            continue
        if t == "table" and b.get("html"):
            out.append(b["html"])
        elif t == "formula" and b.get("latex"):
            out.append("$$\n" + b["latex"].strip().strip("$").strip() + "\n$$")
        elif t == "title" and b.get("text"):
            out.append("## " + b["text"].strip())
        elif b.get("text"):
            out.append(b["text"].strip())
    return "\n\n".join(out)


class LlamaServer:
    """A llama-server child on a Unix socket (no TCP), killed with its parent; OpenAI-style chat completions with images."""

    def __init__(self, spec, sock, extra=()):
        import subprocess
        self.sock, self.parallel = sock, int(spec.get("parallel", 4))
        ctx = int(spec.get("ctx_per_slot", 16384)) * self.parallel
        args = [spec["llama_server"], "-m", spec["gguf"], *(["--mmproj", spec["mmproj"]] if spec.get("mmproj") else []), "--host", sock,
                "-ngl", "999", "-c", str(ctx), "--parallel", str(self.parallel), "--cont-batching", "--temp", "0",
                "--no-webui", "--log-disable", "--image-min-tokens", str(spec.get("image_min_tokens", 0) or 0)]
        if not spec.get("image_min_tokens"):
            args = args[:-2]
        if spec.get("special_tokens"):  # MinerU's layout answer is written in special tokens (<|box_start|> ...)
            args.append("--special")
        args += list(extra)
        env = {"PATH": "/usr/bin:/bin", "LD_LIBRARY_PATH": spec.get("ld_library_path", ""), "CUDA_VISIBLE_DEVICES": spec.get("cuda_visible_devices", "")}
        def die_with_parent():
            # A worker that dies must not leave a llama-server holding GPU memory: the arbiter would count it as foreign.
            import ctypes
            import signal
            ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
        self.proc = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=die_with_parent)
        import atexit
        atexit.register(self.close)
        until = time.monotonic() + 180
        while time.monotonic() < until:
            if self.proc.poll() is not None:
                raise RuntimeError("llama_server_exited")
            try:
                if self._get("/health").get("status") == "ok":
                    return
            except OSError:
                pass
            time.sleep(0.5)
        raise RuntimeError("llama_server_not_ready")

    def _conn(self, timeout=600):
        import http.client
        import socket as so

        class C(http.client.HTTPConnection):
            def connect(c):
                c.sock = so.socket(so.AF_UNIX, so.SOCK_STREAM)
                c.sock.settimeout(timeout)
                c.sock.connect(self.sock)
        return C("localhost")

    def _get(self, path):
        import json
        c = self._conn(5)
        try:
            c.request("GET", path)
            return json.loads(c.getresponse().read() or b"{}")
        finally:
            c.close()

    def embed(self, token_lists):
        """[[token ids]] -> [vector]: the pooled embedding of each list (llama-server /embedding takes ids as content)."""
        import json
        c = self._conn(120)
        try:
            c.request("POST", "/embedding", json.dumps({"content": token_lists}), {"Content-Type": "application/json"})
            out = json.loads(c.getresponse().read())
        finally:
            c.close()
        rows = out if isinstance(out, list) else out.get("data", out)
        vecs = []
        for r in rows:
            e = r["embedding"]
            vecs.append(e[0] if e and isinstance(e[0], list) else e)
        return vecs

    def chat(self, image, prompt, max_tokens):
        import base64
        import json
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        body = {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()}},
            {"type": "text", "text": prompt}]}], "temperature": 0, "max_tokens": max_tokens, "cache_prompt": False}
        c = self._conn()
        try:
            c.request("POST", "/v1/chat/completions", json.dumps(body), {"Content-Type": "application/json"})
            out = json.loads(c.getresponse().read())
        finally:
            c.close()
        return out["choices"][0]["message"]["content"] or ""

    def gpu_residency(self):
        """Verify the decoder process actually owns CUDA memory, rather than trusting an offload flag."""
        import subprocess
        rows=subprocess.check_output(['nvidia-smi','--query-compute-apps=gpu_uuid,pid,used_memory','--format=csv,noheader,nounits'],text=True,timeout=10)
        for row in rows.splitlines():
            fields=[part.strip() for part in row.split(',')]
            if len(fields)>=3 and fields[1]==str(self.proc.pid) and float(fields[2])>64:
                return {'gpu_uuid':fields[0],'pid':self.proc.pid,'resident_mib_at_load':float(fields[2])}
        raise RuntimeError('DOCUMENT_DECODER_GPU_UNVERIFIED')

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except Exception:
                self.proc.kill()


class LayoutVLM:
    PROMPTS = {
        "paddleocr-vl": {"text": "OCR:", "table": "Table Recognition:", "formula": "Formula Recognition:", "code": "OCR:"},
        "glm-ocr": {"text": "Text Recognition:", "table": "Table Recognition:", "formula": "Formula Recognition:", "code": "Text Recognition:"},
    }

    def __init__(self, spec, pacer=None):
        import torch
        from transformers import AutoImageProcessor, AutoModelForImageTextToText, AutoModelForObjectDetection, AutoProcessor
        self.torch, self.pacer = torch, pacer
        self.device = spec.get("device", "cuda:0")
        if not str(self.device).startswith('cuda') or not torch.cuda.is_available() or torch.cuda.get_device_capability()!=(7,0) or 'V100' not in torch.cuda.get_device_name():
            raise RuntimeError('V100_REQUIRED')
        self.dpi = spec.get("dpi", 200)
        self.vlm_kind = spec["vlm_kind"]
        # 0.3: at 0.5 the title and body of sparse slides were missed (OmniDocBench 83efa985…: one box of three, 2026-11-14)
        self.layout_threshold = spec.get("layout_threshold", 0.3)
        self.max_new_tokens = spec.get("max_new_tokens", 2048)
        self.max_table_tokens = spec.get("max_table_tokens", 8192)
        self.batch = spec.get("batch", 8)
        self.layout_proc = AutoImageProcessor.from_pretrained(spec["layout_path"])
        self.layout = AutoModelForObjectDetection.from_pretrained(spec["layout_path"], dtype=torch.float32).to(self.device).eval()
        self.engine, self.server = spec.get("engine", "transformers"), None
        if self.engine == "llama.cpp":
            import tempfile
            self.sockdir = tempfile.mkdtemp(prefix="ragnode-llama-")
            self.server = LlamaServer(spec, os.path.join(self.sockdir, "llama.sock"))
            self.decoder_gpu=self.server.gpu_residency()
        else:
            self.proc = AutoProcessor.from_pretrained(spec["vlm_path"])
            if hasattr(self.proc, "tokenizer"):
                self.proc.tokenizer.padding_side = "left"
            self.vlm = AutoModelForImageTextToText.from_pretrained(spec["vlm_path"], dtype=torch.float16, attn_implementation="sdpa").to(self.device).eval()
        self.max_pixels = spec.get("max_pixels")

    def detect(self, image):
        torch = self.torch
        inputs = self.layout_proc(images=image, return_tensors="pt").to(self.device)
        with torch.inference_mode():
            outputs = self.layout(**inputs)
        res = self.layout_proc.post_process_object_detection(outputs, target_sizes=[image.size[::-1]], threshold=self.layout_threshold)[0]
        w, h = image.size
        blocks = []
        for score, label, box in zip(res["scores"], res["labels"], res["boxes"]):
            if int(label) in INLINE_LABEL_IDS:
                continue  # inline formulas (and other in-line marks) are read with the text or table around them
            name = self.layout.config.id2label[int(label)]
            x0, y0, x1, y1 = [float(v) for v in box.tolist()]
            x0, y0, x1, y1 = max(0, x0), max(0, y0), min(w, x1), min(h, y1)
            if x1 - x0 < 4 or y1 - y0 < 4:
                continue
            blocks.append({"type": LAYOUT_TYPES.get(name, "text"), "label": name, "score": round(float(score), 3),
                           "px": [x0, y0, x1, y1], "bbox": [round(x0 / w, 4), round(y0 / h, 4), round(x1 / w, 4), round(y1 / h, 4)]})
        return _drop_contained(blocks)

    def recognize(self, crops_prompts):
        if self.server is not None:
            from concurrent.futures import ThreadPoolExecutor
            out = [None] * len(crops_prompts)

            limits = getattr(self, "_limits", None) or [self.max_new_tokens] * len(crops_prompts)

            def one(i):
                img, prompt = crops_prompts[i]
                out[i] = self.server.chat(img, prompt, limits[i]).strip()
            for start in range(0, len(crops_prompts), self.server.parallel * 4):
                if self.pacer is not None:
                    self.pacer.pace()
                with ThreadPoolExecutor(self.server.parallel) as ex:
                    list(ex.map(one, range(start, min(len(crops_prompts), start + self.server.parallel * 4))))
            return out
        torch = self.torch
        texts = []
        for start in range(0, len(crops_prompts), self.batch):
            if self.pacer is not None:
                self.pacer.pace()
            chunk = crops_prompts[start:start + self.batch]
            messages = [[{"role": "user", "content": [{"type": "image", "image": img}, {"type": "text", "text": prompt}]}]
                        for img, prompt in chunk]
            kw = {}
            if self.max_pixels and self.vlm_kind == "paddleocr-vl":
                kw["images_kwargs"] = {"size": {"shortest_edge": 112 * 112, "longest_edge": self.max_pixels}}
            inputs = self.proc.apply_chat_template(messages, add_generation_prompt=True, tokenize=True, return_dict=True,
                                                   return_tensors="pt", padding=True, **kw).to(self.device)
            for k, v in list(inputs.items()):
                if hasattr(v, "dtype") and v.dtype == torch.float32:
                    inputs[k] = v.to(torch.float16)
            with torch.inference_mode():
                out = self.vlm.generate(**inputs, max_new_tokens=self.max_new_tokens, do_sample=False)
            new = out[:, inputs["input_ids"].shape[1]:]
            texts.extend(self.proc.batch_decode(new, skip_special_tokens=True))
        return [t.strip() for t in texts]

    def page(self, image):
        blocks = self.detect(image)
        jobs = []
        self._limits = []
        for b in blocks:
            if b["type"] in SKIP_RECOGNITION:
                continue
            kind = b["type"] if b["type"] in ("table", "formula", "code") else "text"
            x0, y0, x1, y1 = b["px"]
            pad = 4
            crop = image.crop((max(0, x0 - pad), max(0, y0 - pad), min(image.size[0], x1 + pad), min(image.size[1], y1 + pad)))
            jobs.append((b, crop, self.PROMPTS[self.vlm_kind][kind]))
            # a large table's HTML runs past 2,048 tokens (GLM-OCR cut 3 English tables of OmniDocBench there)
            self._limits.append(self.max_table_tokens if kind == "table" else self.max_new_tokens)
        # Longest crops first in a batch is not needed: generation length, not image size, sets the time.
        results = self.recognize([(c, p) for _, c, p in jobs])
        for (b, _, _), text in zip(jobs, results):
            if b["type"] == "table":
                b["html"] = otsl_to_html(text) or _markdown_table_html(text) or text
            elif b["type"] == "formula":
                b["latex"] = text
            else:
                b["text"] = text
        for b in blocks:
            b.pop("px", None)
        return blocks

    def parse(self, path, pages=None, out=None):
        result = []
        began = time.monotonic()
        for n, image in render_pages(path, pages, self.dpi):
            from .geometry import map_blocks
            blocks = map_blocks(self.page(image), image)
            stages = {"layout":{"status":"executed", "model":"PP-DocLayoutV3", "compute_device":"v100"}}
            for stage, types in (("ocr", {"text","title","caption","header","footer","footnote","list","code"}), ("formula", {"formula"}), ("table", {"table"})):
                count = sum(1 for b in blocks if b.get("type") in types)
                stages[stage] = {"status":"executed" if count else "not_detected", "regions":count,"model":self.vlm_kind,"compute_device":"v100"}
            stages["visual_review"] = {"status":"not_executed", "reason":"OCR is not independent pixel review"}
            result.append({"page": n, "blocks": blocks, "stages":stages,"dpi":self.dpi,"input_image_size":list(image.size),"pdf_geometry":image.info.get("pdf_geometry"), "markdown": blocks_to_markdown(blocks), "coordinate_space": "displayed_media_box" if image.info.get('pdf_geometry') else "image"})
        return {"pages": result, "engine": f"pp-doclayoutv3+{self.vlm_kind}","gpu_execution":{"layout_device":self.device,"decoder":getattr(self,"decoder_gpu",None)}, "seconds": round(time.monotonic() - began, 2)}


def _markdown_table_html(text):
    if "|" not in text:
        return None
    rows = [r.strip() for r in text.strip().splitlines() if r.strip().startswith("|")]
    rows = [r for r in rows if not re.fullmatch(r"\|?[\s:\-|]+\|?", r)]
    if not rows:
        return None
    return "<table>" + "".join("<tr>" + "".join(f"<td>{htmllib.escape(c.strip())}</td>" for c in r.strip("|").split("|")) + "</tr>"
                               for r in rows) + "</table>"


def block_geometry_pages(result):
    """Reuse the existing layout/OCR blocks; never invent character or word-tight geometry."""
    for page in result['pages']:
        words=[]
        for block in page.get('blocks',[]):
            text=block.get('text','').strip()
            if not text or block.get('type') not in ('text','title','caption','header','footer','footnote','list','code'):
                continue
            words.append({'text':text,'bbox':block['bbox'],'line':len(words),'conf':None,
                          'granularity':'block','geometry_method':'existing_layout_ocr_block_envelope'})
        page.update(words=words,source_kind='gpu_ocr_block_geometry',compute_device='v100',
                    uncertainty=['Detected OCR structure blocks, not measured individual word or ink bounds.'])
    return result


def load_parser(spec, pacer=None):
    p = spec["parser"]
    kind = p.get("backend")
    if kind == "fake" or spec.get("engine") == "fake":
        from .fake import Parser
        return Parser()
    if kind == "layout-vlm":
        return LayoutVLM(p, pacer)
    raise ValueError(kind)
