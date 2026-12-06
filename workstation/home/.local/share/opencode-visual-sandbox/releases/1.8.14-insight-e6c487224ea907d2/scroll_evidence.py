"""Bounded endpoint evidence, never a claim of frame-complete reading."""
import base64
import io
from PIL import Image, ImageChops, ImageFilter, ImageStat


def movement(before, after, direction='down', region=None):
    result = {'actual_pixels': None, 'unit': 'image pixels', 'coverage': 'UNKNOWN',
              'complete_content_review': False, 'automatic_remainder': False,
              'note': 'Inspect both frames and clipped content before continuing. One wheel tick is application-defined, not a pixel/page distance. Unknown overlap requires recovery; do not claim complete coverage.'}
    if before is None or after is None:
        return result
    # an image part as a tool returns it, or a capture itself
    a, b = (image.convert('RGB') if isinstance(image, Image.Image) else
            Image.open(io.BytesIO(base64.b64decode(image['data']))).convert('RGB') for image in (before, after))
    if a.size != b.size:
        return result
    if region:
        x, y, w, h = (region[k] for k in ('x','y','width','height'))
        if min(x,y) < 0 or min(w,h) <= 0 or x+w > a.width or y+h > a.height:
            return result
        a, b = a.crop((x,y,x+w,y+h)), b.crop((x,y,x+w,y+h))
    if ImageChops.difference(a,b).getbbox() is None:
        return dict(result, actual_pixels=0, coverage='UNCHANGED_ENDPOINTS', boundary='UNKNOWN')
    horizontal = direction in ('left','right')
    if horizontal:
        a, b = a.transpose(Image.Transpose.TRANSPOSE), b.transpose(Image.Transpose.TRANSPOSE)
    if direction in ('left','up'):
        a, b = a.transpose(Image.Transpose.FLIP_TOP_BOTTOM), b.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    height = a.height
    if height < 16 or a.width < 8:
        return result
    scale = max(1, height / 160)
    size = (min(128,a.width),max(16,round(height/scale)))
    a,b = a.resize(size),b.resize(size)
    if max(ImageStat.Stat(a).stddev) < 8:
        return result  # Flat/ambiguous content cannot establish displacement.
    def error(offset):
        return sum(ImageStat.Stat(ImageChops.difference(a.crop((0,offset,a.width,a.height)),b.crop((0,0,b.width,b.height-offset)))).mean)/3
    zero = error(0)
    scores = sorted((error(k),k) for k in range(1,max(2,int(a.height*.65))))
    best,offset = scores[0]
    alternatives = [s for s,k in scores if abs(k-offset)>2]
    if best > 12 or best >= zero*.65 or (alternatives and min(alternatives) <= best+2):
        return result
    pixels = round(offset*height/a.height)
    return dict(result, actual_pixels=pixels*(-1 if direction in ('up','left') else 1),
                measurement='pixel translation estimate', uncertainty_pixels=max(1,round(scale)),
                overlap_pixels=height-pixels, coverage='ESTIMATED_OVERLAP', boundary='UNKNOWN')


def shift(before, after, direction='down'):
    """How far what changed between two captures of one screen moved, when one translation along the direction
    explains most of it: {'pixels', 'explained', 'area': (left, top, right, bottom)} or None.

    Unlike movement() it needs no region. Only pixels that changed in place vote, so the still bars around a
    scrolled pane take no part; an offset is the share of the voters it explains, so the few that changed for
    another reason (a window title that counts, a scroll bar's thumb, the strip that scrolled into view) are
    outvoted instead of blurring a mean. The voters are the pixels on an edge along the direction (a line of text,
    a bubble's border) at or next to a changed pixel: inside a flat shape nearly every offset explains a pixel, on
    an edge only the right one does. None when no offset explains half of them (a tick that moved more than half
    the pane is one), or when another one explains nearly as much (rows that repeat, a picture that changed
    without moving). area is the box the moved content was seen in."""
    a, b = before.convert('RGB'), after.convert('RGB')
    if a.size != b.size:
        return None
    horizontal, backwards = direction in ('left', 'right'), direction in ('up', 'left')
    if horizontal:
        a, b = a.transpose(Image.Transpose.TRANSPOSE), b.transpose(Image.Transpose.TRANSPOSE)
    if backwards:
        a, b = a.transpose(Image.Transpose.FLIP_TOP_BOTTOM), b.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    # from here on the content moved towards row 0: after[y] is before[y + offset]
    across, height = a.width, a.height
    if height < 16:
        return None
    width = min(160, across)        # rows are kept whole: a translation is exact in rows, and averaging along them costs nothing
    if width != across:
        a, b = a.resize((width, height), Image.BOX), b.resize((width, height), Image.BOX)
    differs = [0] * 17 + [255] * 239
    changed = ImageChops.difference(a, b).convert('L').point(differs)
    if not changed.getbbox():
        return None
    edge = Image.new('L', (width, height))
    edge.paste(ImageChops.difference(b.crop((0, 0, width, height - 1)), b.crop((0, 1, width, height))).convert('L').point(differs))
    voters = ImageChops.multiply(changed.filter(ImageFilter.MaxFilter(3)), ImageChops.lighter(edge, ImageChops.offset(edge, 0, 1)))
    total = voters.histogram()[255]
    shares = {}
    for offset in range(1, max(2, int(height * .65))):
        unexplained = ImageChops.difference(a.crop((0, offset, width, height)), b.crop((0, 0, width, height - offset))).convert('L').point(differs)
        shares[offset] = unexplained.histogram(voters.crop((0, 0, width, height - offset)))[0] / total
    offset = max(shares, key=shares.get)
    best = shares[offset]
    others = [share for k, share in shares.items() if abs(k - offset) > 2]
    if best < .5 or (others and max(others) > best - .15):
        return None
    moved = ImageChops.multiply(voters.crop((0, 0, width, height - offset)), ImageChops.invert(
        ImageChops.difference(a.crop((0, offset, width, height)), b.crop((0, 0, width, height - offset))).convert('L').point(differs)))
    # The rows the moved content was seen in: where it is now and, `offset` further, where it was. A row counts
    # when three voters or more agree and the row it came from changed too: a blank row that scrolled into view
    # looks like the still bar beside the pane, which is where it would have come from, and nothing changed there.
    def counts(mask):
        return [mean * width / 255 for mean in mask.resize((1, mask.height), Image.BOX).getdata()]
    agree, change = counts(moved), counts(changed)
    rows = [y for y, n in enumerate(agree) if n >= 3 and change[y + offset] >= 3] or [y for y, n in enumerate(agree) if n]
    box = moved.crop((0, rows[0], width, rows[-1] + 1)).getbbox()
    left, top, right, bottom = box[0] * across // width, rows[0], -(-box[2] * across // width), rows[-1] + 1 + offset
    if backwards:
        top, bottom = height - bottom, height - top
    if horizontal:
        left, top, right, bottom = top, left, bottom, right
    return {'pixels': offset, 'explained': round(best, 3), 'area': (left, top, right, bottom)}


def scrollbar_readings(before, after):
    """Expose application Value readings without pretending their units are pixels."""
    import json, math
    def bars(observation):
        found={}
        for n in (observation or {}).get('tree',[]):
            value=n.get('value');states=n.get('states',[])
            if n.get('role')!='scroll bar' or 'showing' not in states or type(value) not in (int,float) or not math.isfinite(value):continue
            key=json.dumps([n.get('name'),n.get('bounds'),[s for s in states if s in ('vertical','horizontal')]],sort_keys=True)
            found.setdefault(key,[]).append(n)
        return found
    old,new=bars(before),bars(after);out=[]
    for key,rows in old.items():
        if len(rows)!=1 or len(new.get(key,[]))!=1:continue
        a,b=rows[0],new[key][0]
        out.append({'before_ref':a['ref'],'after_ref':b['ref'],'before':a['value'],'after':b['value'],
                    'delta':b['value']-a['value'],'unit':'application Value units, not assumed pixels',
                    'orientation':'vertical' if 'vertical' in a['states'] else 'horizontal',
                    'matching':'unique observed role/name/orientation/bounds; not persistent accessible identity'})
    return out


def recovery(evidence, direction, recording=None):
    """Suggest only a fresh, deliberate reverse step; never replay input automatically."""
    reverse = {'down':'up','up':'down','left':'right','right':'left'}[direction]
    return {'required': evidence.get('coverage') in ('UNKNOWN','TARGET_JUMP_NOT_SCANNED'),
            'decision': 'Review both endpoints and any recording; if content was skipped, re-observe the same viewport and reverse one tick.',
            'next_action_after_fresh_observation': {'action':'scroll','direction':reverse,'amount':1},
            'same_viewport_required': True, 'automatic': False,
            'uncertain_interval': 'Between the before and after frames; endpoint overlap does not prove every animation frame was captured.',
            'recording_annotation': recording or {'status':'not_observed'},
            'video_review': 'If an existing owned recorder was running, stop/export it through its existing tool, inspect the returned media duration with visual_observe, then retrieve relevant frames with visual_evidence(include_image:true). No recording is implied by endpoint screenshots.',
            'unresolved': True}
