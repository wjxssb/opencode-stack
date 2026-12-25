"""Fault-injection checks for optional stationary-drag observation on private displays."""
import contextlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from PIL import Image
import server


from test_input_backend import recorded_pointer


@recorded_pointer(server)
class PressFrame(unittest.TestCase):
    def setUp(self):
        self.box=SimpleNamespace(gui=True,id="isolated",env={})
        self.xy=(20,30)
        self.up={"window":(9,9),"left_down":False,"xy":self.xy,"at":1}
        self.pressed=dict(self.up,left_down=True)
        img=Image.new("RGB",(60,50));img.info["pointer"]=self.pressed
        self.box.capture=Mock(return_value=img)
        self.args={"view_id":"view_known","x":20,"y":30,"inspect_press":True,"grid":False,"duration_ms":100}
        st=self.enterContext(contextlib.ExitStack())
        def local(name,**options):return st.enter_context(patch.object(server,name,**options))
        local("get",return_value=self.box)
        self.point=local("point",return_value=self.xy)
        local("validated",return_value={})
        local("require_agent")
        local("begin_step",return_value={"id":"id"})
        local("note_activity");local("point_at")
        local("control_epoch",return_value=4)
        self.input=local("run")
        self.pointer=local("drag_pointer",side_effect=[self.up,self.up])
        local("observation",side_effect=lambda box,args,note:[{"type":"text","text":json.dumps(note)},{"type":"image","data":"current"}])
    def test_no_input_for_stale_view(self):
        self.point.side_effect=server.ToolError("STALE_VIEW","changed")
        with self.assertRaises(server.ToolError) as failed:server.t_drag(self.args)
        self.assertEqual(failed.exception.code,"STALE_VIEW")
        self.input.assert_not_called()
    def test_preexisting_physical_hold_is_not_released(self):
        self.pointer.side_effect=[self.pressed]
        with self.assertRaises(server.ToolError) as failed:server.t_drag(self.args)
        self.assertEqual(failed.exception.code,"PRESS_UNAVAILABLE")
        self.input.assert_not_called()
    def test_motion_inspection_is_refused_before_input(self):
        self.point.side_effect=[self.xy,(30,31)]
        with self.assertRaises(server.ToolError) as failed:server.t_drag(dict(self.args,to_x=30,to_y=31))
        self.assertEqual(failed.exception.code,"INVALID_ARGUMENT")
        self.input.assert_not_called()
    def test_release_reply_failure_remains_unknown(self):
        def run(argv,**_):
            if argv[1]=="mouseup":
                raise server.ToolError("COMMAND_FAILED","simulated lost release reply")
        self.input.side_effect=run
        with self.assertRaises(server.ToolError) as failed:server.t_drag(self.args)
        self.assertEqual(failed.exception.code,"RELEASE_UNCONFIRMED")
        self.assertEqual(failed.exception.receipt,{"phase":"UNKNOWN","input_dispatched":"UNKNOWN","replay_safe":False})
        button_commands=[call.args[0][1] for call in self.input.call_args_list if call.args[0][1] in ("mousedown","mouseup")]
        self.assertEqual(button_commands,["mousedown","mouseup"])
    def test_successful_command_but_physical_button_still_down_is_unknown(self):
        self.pointer.side_effect=[self.up,self.pressed]
        with self.assertRaises(server.ToolError) as failed:server.t_drag(self.args)
        self.assertEqual(failed.exception.code,"RELEASE_UNCONFIRMED")
        self.assertFalse(failed.exception.receipt["replay_safe"])
    def test_changed_focus_withholds_historical_frame(self):
        self.pointer.side_effect=[self.up,dict(self.up,window=(12,12))]
        result=server.t_drag(self.args)
        self.assertEqual(len(result),2)
        self.assertEqual(json.loads(result[0]["text"])["press_frame"]["status"],"unavailable")
        self.assertEqual(result[-1]["data"],"current")
    def test_historical_hash_is_not_registered_and_current_image_is_last(self):
        result=server.t_drag(self.args)
        note=json.loads(result[0]["text"])["press_frame"]
        self.assertEqual(note["status"],"observed")
        self.assertTrue(note["release_confirmed"])
        self.assertNotIn("view_id",note)
        self.assertFalse(hasattr(self.box,"views"))
        self.assertEqual([p["type"] for p in result],["text","image","image"])
        self.assertEqual(result[-1]["data"],"current")
    def test_default_path_never_samples(self):
        args={**self.args,"inspect_press":False,"to_x":20,"to_y":30}
        result=server.t_drag(args)
        self.assertNotIn("press_frame",json.loads(result[0]["text"]))
        self.box.capture.assert_not_called();self.pointer.assert_not_called()
