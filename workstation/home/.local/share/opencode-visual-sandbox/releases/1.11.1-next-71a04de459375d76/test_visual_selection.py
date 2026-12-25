import unittest
from types import SimpleNamespace
from PIL import Image

import visual_selection as selection


class VisualSelection(unittest.TestCase):
    def setUp(self):
        self.window = {"name":"Palette","dest":"a","path":"/main"}
        self.box = SimpleNamespace(nav_program="test-build")
        self.parts = {"gen":1,"items":[{"role":"toggle button","name":"Tone " + str(i),"id":"p"+str(i),
                      "dest":"a","path":"/"+str(i),"box":[12+i*58,10,50,38],"window":self.window,"states":[]}
                      for i in (1,2)]}
        self.image = Image.new("RGB",(220,88),(30,34,40))
        self.image.paste((41,93,180),(70,10,120,48))
        self.image.paste((201,90,42),(128,10,178,48))
        self.image.info.update(detail_scene={"identity":(19,20),"bounds":(4,4,215,84),"overlays":[]},gesture_owner=(1,19,19))

    def test_exclusive_visible_selection(self):
        first = selection.sample(self.box,self.parts,self.image)
        old = {**first,"view":"before","sha256":"before-hash"}
        self.assertTrue(all(r["distinct"] for r in old["rows"]))
        row = old["rows"][0]
        self.parts["gen"] = 2
        def observation():
            now = selection.sample(self.box,self.parts,self.image)
            self.box.views = {"after":{"visual_selection":{**now,"view":"after","sha256":"after-hash"}}}
            return selection.verified(self.box,(old,row),{"image":{"view_id":"after"}})
        self.assertIsNone(observation())
        self.parts["items"][1]["states"]=["checked"]
        self.assertIsNone(observation())               # another item received input
        self.parts["items"][0]["states"]=["checked"]
        self.assertIsNone(observation())               # two selections cannot be attributed
        self.parts["items"][1]["states"]=[]
        self.assertEqual(observation()["feature"],row["feature"])
        self.image.info["detail_scene"]["overlays"]=[(72,12,75,17)]
        self.assertIsNone(observation())
        self.image.info["detail_scene"]["overlays"]=[]
        self.image.paste((42,94,181),(128,10,178,48))
        self.assertFalse(any(r["distinct"] for r in selection.sample(self.box,self.parts,self.image)["rows"]))
