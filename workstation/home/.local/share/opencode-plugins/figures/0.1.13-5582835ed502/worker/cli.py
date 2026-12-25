#!/usr/bin/env python3
"""The figure tools' worker: one request (JSON on stdin) in, one answer (JSON on stdout) out.

  python3 -I -B cli.py <find|add|annotate|generate|explain|modules|check|sweep>

An answer is {"ok": true, ...} or {"ok": false, "message": "a sentence the model can act on"}. Pictures the model
should see come back as {"show": [{"data": base64, "mime": ..., "name": ...}]}.
"""
import base64, json, re, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from figkit import store  # noqa: E402
from figkit.store import FigureError  # noqa: E402

# The long side a picture is shown to the model at when the host does not say how large it takes one in at a glance.
VIEW_SIDE = 2000
VIEW_SIDES = (1024, 2560)


def view(path: Path, side: int | None = None) -> dict:
    """A picture as the model is shown it: as large as the host takes a picture in at a glance (`side`, 1024-2560 px
    on the long side; 2000 when not said), never enlarged; the file stays as it is. A picture made smaller keeps its
    kind: a PNG (a diagram, a screenshot, text) stays lossless, a photo is JPEG at full colour resolution, so thin
    coloured lines and small text keep their edges. Transparent parts are shown over a checkerboard: a model's image
    encoder drops the alpha channel and sees the colours hidden under it (seen: rounded corners looked square, and the
    model rebuilt the result with ImageMagick)."""
    import io
    from PIL import Image
    longest = max(VIEW_SIDES[0], min(VIEW_SIDES[1], int(side or VIEW_SIDE)))
    data = path.read_bytes()
    kind = store.sniff(data)
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        clear = image.mode in ('RGBA', 'LA', 'PA') or 'transparency' in image.info
        if not clear and max(image.size) <= longest and kind and kind[0] in ('png', 'jpg') and len(data) < 4_000_000:
            return {'data': base64.b64encode(data).decode(), 'mime': kind[1], 'name': path.name}
        lossless = (kind or ('',))[0] in ('png', 'gif')
        image = image.convert('RGBA' if clear else 'RGB')
        image.thumbnail((longest, longest), Image.LANCZOS)
        if clear:
            board = Image.new('RGBA', image.size, (255, 255, 255, 255))
            cell = max(8, min(image.size) // 32)
            for y in range(0, image.height, cell):
                for x in range((y // cell) % 2 * cell, image.width, 2 * cell):
                    board.paste((204, 204, 204, 255), (x, y, x + cell, y + cell))
            board.alpha_composite(image)
            image = board.convert('RGB')
        out = io.BytesIO()
        if lossless:
            image.save(out, 'PNG', compress_level=6)
            if out.tell() < 4_000_000:
                return {'data': base64.b64encode(out.getvalue()).decode(), 'mime': 'image/png', 'name': path.stem + '.png'}
            out = io.BytesIO()
        image.save(out, 'JPEG', quality=92, subsampling=0)
    return {'data': base64.b64encode(out.getvalue()).decode(), 'mime': 'image/jpeg', 'name': path.stem + '.jpg'}


def last_worked_on(session: str):
    """What a call that left out `image` means: the picture the session's previous figure_annotate call worked on.
    After a retouch with no marks (a crop, a correction) that is its result, the picture as it now is; after a
    mark-up or a guide it is that call's own picture (marks do not add up, and a guide is only for reading)."""
    folder = store.session_dir(session)
    for entry in reversed(store.history(session)):
        if entry.get('kind') not in ('annotated', 'guide'):
            continue
        result = folder / entry.get('file', '')
        if entry.get('kind') == 'annotated' and entry.get('ops') and not entry.get('marks') and result.is_file():
            return result
        if entry.get('source') and Path(entry['source']).is_file():
            return Path(entry['source'])
    return None


def listing(session: str) -> list[dict]:
    """The session's figures, newest first, each with a line ready for the answer."""
    folder = store.session_dir(session)
    shown = []
    for entry in reversed(store.history(session)):
        path = folder / entry.get('file', '')
        if entry.get('kind') == 'guide' or not path.exists() or any(item['path'] == str(path) for item in shown):
            continue
        about = entry.get('title') or entry.get('prompt') or entry.get('credit') or entry.get('source') or ''
        # the latest check of the bytes the file holds decides; the record's count stands only where no check of them is known
        # (review codex-17, finding 4: the worst count ever recorded kept a mended picture not ready)
        verdict = store.verdict_at(path) if store.is_picture(path) else None
        shown.append({'path': str(path), 'kind': entry.get('kind'), 'about': str(about)[:120], 'faults': int(entry.get('faults') or 0) if verdict is None else verdict})
    return shown[:20]


def run(command: str, request: dict) -> dict:
    session = str(request.get('session') or 'no-session')
    if command == 'find':
        from figkit import fetch
        pages = request.get('pages') or request.get('page') or []
        found = fetch.find(request.get('query', ''), request.get('limit') or 8, pages=[pages] if isinstance(pages, str) else pages,
                           web=request.get('web'), web_note=request.get('web_note'), commons_only=bool(request.get('commons')), session=session)
        sheet, note = fetch.sheet(found['results'], request.get('sheet_width') or fetch.SHEET_WIDTH) if found['results'] else (None, None)
        return {**found, 'results': [fetch.public(item) for item in found['results']], 'sheet_note': note,
                'show': [{'data': base64.b64encode(sheet).decode(), 'mime': 'image/jpeg', 'name': 'found.jpg'}] if sheet else []}
    if command == 'choices':
        from figkit import fetch
        return {'choices': fetch.choices(session, request.get('numbers') or [])}
    if command == 'add':
        from figkit import fetch
        given = str(request.get('source') or '').strip()
        pick = request.get('pick')
        picking = pick is not None and str(pick).strip() != ''
        if not picking and not given:
            return {'listed': listing(session)}
        if not picking and not re.match(r'^(https?|media):', given, re.I) and Path(given).expanduser().is_dir():
            # A folder is never a picture (seen: a stray {"source": "/tmp"} after an answer was planned): it is
            # answered as an empty call is, with the session's pictures.
            return {'listed': listing(session), 'folder': given}
        added = fetch.add(session, given, request.get('name'), request.get('credit'), pick=pick if picking else None)
        if not added.get('animation'):
            # A capture whose side runs through words (its top line cut off) is said before anything is drawn on it.
            from figkit import annotate
            added['warnings'] = annotate.picture_notes(added['path'])
        # A moving picture is shown to the model by two of its frames.
        shown = [added.pop('first_frame'), added.pop('middle_frame')] if added.get('animation') else [added['path']]
        return {**added, 'show': [view(Path(file), request.get('view_side')) for file in shown]}
    if command == 'annotate':
        from figkit import annotate
        given = str(request.get('image') or '').strip()
        source = Path(given).expanduser() if given else last_worked_on(session)
        if source is None:
            raise FigureError('image is missing: no figure_annotate call in this session has worked on a picture yet, so name it: its path, or media:<hash> for the user\'s picture (the handle its attachment shows).')
        if not source.is_file():
            raise store.missing(given, source)
        if source.name.endswith('.explainer.json'):
            # Seen: a model passed an explainer to look at one of its frames, then listed folders to find them.
            frames = sorted((source.parent / 'frames').glob('*.png'))
            raise FigureError(f'{source.name} is an explainer, not a picture; its frames are pictures: {source.parent / "frames"}/'
                              f'v<option>-s<step>.png ({len(frames)} of them, from {frames[0].name} to {frames[-1].name}), for '
                              'example the first option\'s step 5 is v0-s04.png.' if frames else f'{source.name} is an explainer, not a picture.')
        marks, ops, guide = request.get('marks') or [], request.get('ops') or [], bool(request.get('guide'))
        if not marks and not ops and not guide:
            # A picture and nothing to do with it: the caller wants to look at it to place marks, which is the guide.
            guide = True
        extension = 'png' if source.suffix.lower() not in ('.jpg', '.jpeg') or any(op.get('op') == 'round' for op in ops if isinstance(op, dict)) else 'jpg'
        # "03-cat.png" marked up is "04-cat.png"; its position guide is "04-cat-guide.png".
        stem = request.get('name') or re.sub(r'^\d+-', '', source.stem)
        if re.fullmatch(r'[0-9a-f]{16,64}', stem):  # the user's attachment, named by its content hash
            stem = 'picture'

        out = store.new_path(session, f'{stem}-guide' if guide else stem, extension, 'guide' if guide else 'annotated')
        try:
            result = annotate.annotate(source, out, ops=ops, marks=marks, guide=guide)
        except annotate.AnnotateError as error:
            store.discard(out)
            raise FigureError(str(error))
        except Exception:
            store.discard(out)
            raise
        # notes that say a mark or the crop cuts through or covers what is drawn: the picture is not ready for the answer, now or when listed
        faults = [w for w in result.get('warnings', []) if re.match(r'(marks\[\d+\]|crop:)', w) and re.search(r'cuts? through|runs? over|covers part', w)]
        inherited = store.faults_of(source.read_bytes()) if source.is_file() else 0
        if inherited:  # marks on a picture found wrong when it was made do not make it right
            faults.append(f'the picture marked up had {inherited} problem{"s" if inherited > 1 else ""} when it was made; make it again first')
        store.record(session, out, 'guide' if guide else 'annotated', source=str(source), marks=len(marks), ops=len(ops), faults=len(faults) or None)
        answer = {'path': str(out), 'width': result['width'], 'height': result['height'], 'faults': faults, 'guide': guide,
                  'warnings': result.get('warnings', []) + ([faults[-1]] if inherited else []),
                  'defaulted_image': None if given else str(source), 'source': str(source.resolve()), 'show': [view(out, request.get('view_side'))]}
        if ops and not guide:
            answer['before'] = str(store.keep_original(session, source))
            answer['before_faults'] = store.faults_at(answer['before'])  # a before found wrong is no before for the answer
        return answer
    if command == 'generate':
        from figkit import generate
        made = generate.generate(session, request.get('prompt', ''), request.get('references') or [], request.get('size'),
                                 request.get('width'), request.get('height'), request.get('seed'), request.get('name'))
        return {**made, 'show': [view(Path(made['path']), request.get('view_side'))]}
    if command == 'explain':
        from figkit import explain
        if request.get('list'):
            return {'modules': explain.modules()}
        made = explain.render(session, request.get('title'), request.get('html'), request.get('module'), request.get('data'),
                              request.get('save_as'), request.get('about'), request.get('theme') or 'dark', request.get('name'),
                              request.get('still'))
        review = made.pop('review')
        # the pictures handed back are judged with the render that checked them: found right, a mark the same bytes carry from an
        # earlier render is cleared (review codex-17, finding 4)
        for picture in ([review['sheet']] if review['sheet'] else []) + list(review['pictures']):
            store.mark_bytes(picture, len(made['problems']))
        # The sheet of every different frame first (only when they are not all shown large), then the frames large.
        show = ([{'data': base64.b64encode(review['sheet']).decode(), 'mime': 'image/jpeg', 'name': 'frames.jpg'}] if review['sheet'] else []) + [
            {'data': base64.b64encode(picture).decode(), 'mime': 'image/png', 'name': f'frame-{index + 1}.png'} for index, picture in enumerate(review['pictures'])]
        return {**made, 'review': {key: review[key] for key in ('different', 'shown_large', 'not_large', 'labels')}, 'sheet': review['sheet'] is not None, 'show': show}
    if command == 'modules':
        from figkit import explain
        return {'modules': explain.modules()}
    if command == 'check':
        from figkit import generate
        return generate.check()
    if command == 'sweep':
        return store.sweep(force=bool(request.get('force')))
    raise FigureError(f'unknown command {command}')


def main() -> None:
    try:
        request = json.loads(sys.stdin.read() or '{}')
        answer = {'ok': True, **run(sys.argv[1] if len(sys.argv) > 1 else '', request)}
        # Every picture the tools hand back leaves here (show): a labelled frame, a sheet, a view of a file. One found wrong is
        # marked by its own bytes, so it is not ready either when it is brought in by its handle (review codex-10, finding 1).
        said = answer.get('faults')  # a count (made, added) or the problems themselves (annotate)
        faults = max(len(said) if isinstance(said, list) else int(said or 0), len(answer.get('problems') or []))
        for shown in answer.get('show') or [] if faults else []:
            store.mark_bytes(base64.b64decode(shown['data']), faults)
        try:
            store.sweep()
        except OSError:
            pass
    except FigureError as error:
        answer = {'ok': False, 'message': str(error), 'kind': error.kind, **({'browser': error.browser} if getattr(error, 'browser', None) else {})}
    except Exception as error:  # one JSON answer whatever happened
        answer = {'ok': False, 'message': f'{type(error).__name__}: {error}'[:800], 'crash': True}
    sys.stdout.write(json.dumps(answer, ensure_ascii=False))


if __name__ == '__main__':
    main()
