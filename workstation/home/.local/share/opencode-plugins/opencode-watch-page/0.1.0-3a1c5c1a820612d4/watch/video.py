"""The video of the watch's screen, cut into whole pictures a decoder can take (H.264, Annex B; standard library only)."""
import struct


class Told:
    """The helper's own film (helper/Film.java): every picture has its length before it."""

    def __init__(self):
        self.left = bytearray()

    def feed(self, data):
        """[(key, bytes)] that are complete now."""
        self.left += data
        out = []
        while len(self.left) >= 5:
            size, alone = struct.unpack(">IB", self.left[:5])
            if size > 1 << 23:
                raise ValueError("this is no film")
            if len(self.left) < 5 + size:
                break
            out.append((bool(alone), bytes(self.left[5:5 + size])))
            del self.left[:5 + size]
        return out

    def rest(self):
        return []


class Pictures:
    """The system's own recording. `screenrecord --output-format=h264 -` writes a picture when the screen changes and nothing when it rests, so the last
    picture of a movement has no successor that would mark its end: after a short silence what is there is taken for whole (`rest`)."""

    def __init__(self):
        self.left = bytearray()
        self.cut_short = False  # the last picture was taken as whole on silence

    def feed(self, data):
        """[(key, bytes)] that are complete now. ValueError: what was taken for whole had not been; only a new recording helps."""
        if self.cut_short and data:
            if not data.startswith((b"\0\0\0\1", b"\0\0\1")):
                raise ValueError("the last picture had more to it")
            self.cut_short = False
        self.left += data
        out, start, seen, at = [], 0, False, 0
        while True:
            at = self.left.find(b"\0\0\1", at)
            if at < 0 or at + 4 >= len(self.left):
                break
            kind, first = self.left[at + 3] & 31, self.left[at + 4] & 0x80
            if seen and (kind in (6, 7, 8, 9) or kind in (1, 5) and first):
                end = at - 1 if at and self.left[at - 1] == 0 else at
                out.append(self._of(bytes(self.left[start:end])))
                start, seen = end, False
            seen = seen or kind in (1, 5)
            at += 3
        del self.left[:start]
        return out

    def rest(self):
        """What is left, when it holds a picture."""
        if not self._has(self.left, (1, 5)):
            return []
        whole, self.left, self.cut_short = self._of(bytes(self.left)), bytearray(), True
        return [whole]

    @staticmethod
    def _has(data, kinds):
        at = data.find(b"\0\0\1")
        while 0 <= at < len(data) - 3:
            if data[at + 3] & 31 in kinds:
                return True
            at = data.find(b"\0\0\1", at + 3)
        return False

    def _of(self, data):
        return self._has(data, (5,)), data
