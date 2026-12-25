"""Read the last absolute motion actually issued to a unit fixture's mocked xdotool transport."""
import math
from unittest.mock import patch, MagicMock


def recorded_pointer(server, *, clicks=False):
    def observed(box,x,y):
        calls = getattr(server.run,"call_args_list",None)
        commands = [call.args[0] for call in calls if call.args] if calls is not None else (getattr(box,"sent",[]) or [])
        for command in reversed(commands):
            if command[:2] == ["xdotool","mousemove"]:
                px,py = map(int,command[-2:])
                return {"intended":[x,y],"pointer":[px,py],"error_px":math.hypot(px-x,py-y)}
        return None

    def decorate(cls):
        setup = cls.setUp
        def set_up(test):
            handle = patch.object(server,"pointer_landed",side_effect=observed)
            handle.start()
            test.addCleanup(handle.stop)
            if clicks:
                # Only explicitly decorated, hand-drawn fixtures have a fake native display.
                def simulated(display, button):
                    if display != "geometry-fixture":
                        raise AssertionError("unexpected private display in geometry fixture")
                    hand = MagicMock(owned=False, receipt={"phase":"PRE_INPUT","input_dispatched":False})
                    def press():
                        if hand.owned:
                            raise AssertionError("duplicate down")
                        hand.owned = True
                        hand.before_press()
                        hand.receipt.update(phase="POST_INPUT",input_dispatched=True)
                    def release():
                        if not hand.owned:
                            raise AssertionError("release without press")
                        hand.owned = False
                        if clicks == "drawn":
                            server.run(["native", "click", str(button)])
                        return True
                    hand.press.side_effect = press
                    hand.release_observed.side_effect = release
                    return hand
                native = patch.object(server.pointer_gesture, "PrivateClick", side_effect=simulated)
                native.start()
                test.addCleanup(native.stop)
            setup(test)
        cls.setUp = set_up
        return cls
    return decorate
