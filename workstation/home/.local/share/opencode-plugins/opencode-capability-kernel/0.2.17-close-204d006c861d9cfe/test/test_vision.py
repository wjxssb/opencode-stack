"""capkit.vision: one sizing rule with the host (Core Image.normalize): within maxSide and the pixel share, never up,
on the encoder grid when the model has one; the request budget is shared among a result's pictures."""
import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from capkit import vision as V

QWEN4 = {"ai.opencode/vision": {"maxSide": 2048, "maxPixels": 1048576, "tokensPerMegapixel": 977, "grid": 32}}


class Fit(unittest.TestCase):
    def test_limits(self):
        self.assertEqual(V.limits(QWEN4), {"maxSide": 2048, "maxPixels": 1048576, "tokensPerMegapixel": 977, "grid": 32})
        self.assertIsNone(V.limits({}))
        self.assertIsNone(V.limits(None))

    def test_grid_is_identity_for_the_encoder(self):
        w, h = V.fit(3840, 2160, V.limits(QWEN4))
        self.assertEqual((w % 32, h % 32), (0, 0))
        self.assertLessEqual(w * h, 1048576)
        # Qwen-VL smart resize of a grid-aligned picture within its pixels is the identity
        self.assertEqual((round(w / 32) * 32, round(h / 32) * 32), (w, h))
        self.assertLess(abs((w / h) / (3840 / 2160) - 1), 32 / h)

    def test_never_up(self):
        self.assertEqual(V.fit(640, 480, {"maxSide": 2048, "maxPixels": 1048576}), (640, 480))
        self.assertEqual(V.fit(640, 480, V.limits(QWEN4)), (640, 480))

    def test_request_share(self):
        v = {"maxSide": 2048, "maxPixels": 1048576, "requestPixels": 4_000_000}
        w, h = V.fit(3840, 2160, v, count=4)
        self.assertLessEqual(w * h, 4_000_000 * V.REQUEST_SHARE / 4)

    def test_no_host_limits_keeps_inline_budget(self):
        w, h = V.fit(3840, 2160, None)
        self.assertLessEqual(max(w, h), 1024)

    def test_view(self):
        e = V.view("frame", (0, 0, 3840, 2160), (1344, 736), b"x", time_ms=[1, 1])
        self.assertEqual(e["output"], {"width": 1344, "height": 736})
        self.assertFalse(e["upscaled"])
        self.assertEqual(len(e["sha256"]), 64)


if __name__ == "__main__":
    unittest.main()
