import json
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

import detail_sheet
import server
from test_detail_sheet import Box


def desktop(scale=1, horizontal=False):
    image = Image.new('RGB', (480, 600), '#e4e7eb')
    pen = ImageDraw.Draw(image)
    controls = [(60, 90+28*i, 84, 114+28*i) for i in range(8)]
    controls += [(60+20*j, 326+20*i, 76+20*j, 342+20*i) for i in range(4) for j in range(2)]
    for index, bounds in enumerate(controls):
        pen.rectangle(bounds, fill='#228850' if index%2 else '#88444b', outline='#202630', width=2)
    request = (50, 74, 78, 147)
    if horizontal:
        image = image.transpose(Image.Transpose.TRANSPOSE)
        request = tuple(request[i] for i in (1, 0, 3, 2))
    if scale != 1:
        image = image.resize(tuple(round(v * scale) for v in image.size), Image.Resampling.BILINEAR)
    return image, tuple(round(v*scale) for v in request)


class ContinuedStrip(unittest.TestCase):
    def test_repeated_column_and_row_across_scale_and_partial_width(self):
        for scale in (1, 1.5):
            for horizontal in (False, True):
                with self.subTest(scale=scale, horizontal=horizontal):
                    image, request = desktop(scale, horizontal)
                    probed = []
                    def clear(bounds):
                        probed.append(bounds)
                        return True
                    area, shapes = detail_sheet.continued_strip(image, request, (0, 0, *image.size), clear)
                    self.assertEqual(len(shapes), 16)
                    self.assertLess((area[2]-area[0])*(area[3]-area[1]), image.width*image.height / 5)
                    self.assertTrue(all((r-l)*(b-t) <= 190_000 for l,t,r,b in probed))

    def test_complete_wide_irregular_covered_and_large_probes_do_not_expand(self):
        image, request = desktop()
        client = (0, 0, *image.size)
        with patch.object(detail_sheet, 'rectangles') as scan:
            self.assertIsNone(detail_sheet.continued_strip(image, (0, 0, 300, 300), client, lambda _:True))
            self.assertIsNone(detail_sheet.continued_strip(image, request, client, lambda _:True, probe_budget=100))
            scan.assert_not_called()
        self.assertIsNone(detail_sheet.continued_strip(image, (48, 75, 110, 430), client, lambda _:True))
        self.assertIsNone(detail_sheet.continued_strip(image, request, client, lambda b: b[3] < 240))
        blank = Image.new('RGB', image.size, 'white')
        draw = ImageDraw.Draw(blank)
        for y in (90, 118, 195, 239):
            draw.rectangle((60, y, 84, y+24), fill='navy')
        self.assertIsNone(detail_sheet.continued_strip(blank, request, client, lambda _:True))

    def test_wire_bindings_and_foreign_overlay(self):
        image, bounds = desktop()
        client = (9, 20, 'start', ('app',), 0, 0, image.width, image.height, 2)
        scope = {'identity': (9, 20, 'start', ('app',), *image.size), 'bounds': (0, 0, *image.size), 'overlays': []}
        image.info.update(window_context=(client,), detail_scene=scope)
        box = Box(id='sbx_strip', gui=True, owner='ses_strip', image=image, windows=lambda:[])
        area = {'x': bounds[0], 'y': bounds[1], 'width':bounds[2]-bounds[0], 'height':bounds[3]-bounds[1]}
        self.enterContext(patch.object(server.CALL, 'session', box.owner, create=True))
        self.enterContext(patch.object(server, 'get', return_value=box))
        self.enterContext(patch.object(server, 'settle'))
        self.enterContext(patch.object(server, 'app_opened', return_value=(None,False)))
        control = {'mode':'agent', 'epoch':1}
        self.enterContext(patch.object(server, 'read_control', return_value=control))
        args = {'region':area, 'scale':3, 'grid':False}
        self.assertNotIn('continued_strip', json.loads(server.t_screenshot(args)[0]['text']))
        server.remember_returned(box, server.t_screenshot({'grid':False}))
        result = server.remember_returned(box, server.t_screenshot(args))
        body = json.loads(result[0]['text'])
        strip = body['continued_strip']
        self.assertEqual(body['image']['region'],area)
        self.assertEqual(body['image']['view_id'],box.returned_view)
        self.assertEqual(box.returned_view,next(reversed(box.views)))
        self.assertEqual(strip['detail_sheet']['count'],16)
        local = strip['image']['view_id']
        self.assertNotEqual(local,box.returned_view)
        mark = next(iter(box.views[local]['detail_spots']))
        self.assertEqual(server.point(box,{'spot':mark,'view_id':local}), (72,102))
        with self.assertRaises(server.ToolError):
            server.point(box,{'spot':mark,'view_id':box.returned_view})
        scope['overlays'].append((60,360,74,380))
        with self.assertRaisesRegex(server.ToolError, 'visible area changed'):
            server.point(box,{'spot':mark,'view_id':local})
        self.assertNotIn('continued_strip',json.loads(server.t_screenshot(args)[0]['text']))
        scope['overlays'].clear()
        image.putpixel((65, 203), (11, 17, 39))
        self.assertNotIn('continued_strip', json.loads(server.t_screenshot(args)[0]['text']))
        server.remember_returned(box, server.t_screenshot({'grid':False}))
        self.assertIn('continued_strip', json.loads(server.t_screenshot(args)[0]['text']))
        control['epoch'] = 2
        self.assertNotIn('continued_strip', json.loads(server.t_screenshot(args)[0]['text']))
        for mode in ('human','paused'):
            control['mode']=mode
            self.assertNotIn('continued_strip',json.loads(server.t_screenshot(args)[0]['text']))
