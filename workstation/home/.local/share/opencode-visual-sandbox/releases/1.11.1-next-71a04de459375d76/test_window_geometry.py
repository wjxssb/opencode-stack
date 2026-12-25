import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from Xlib import display

import server


class WindowGeometry(unittest.TestCase):
    def test_client_origin_in_root_space_and_focused_descendant(self):
        connection = Mock()
        root = connection.screen.return_value.root
        root.get_full_property.return_value.value = [73]
        client = connection.create_resource_object.return_value
        client.id = 73
        child = Mock()
        child.id = 74
        child.query_tree.return_value.parent = client
        connection.get_input_focus.return_value.focus = child
        client.get_geometry.return_value = SimpleNamespace(x=1, y=18, width=590, height=440)
        root.translate_coords.return_value = SimpleNamespace(x=985, y=506)
        box = SimpleNamespace(display=99, env={})
        with patch.object(display, "Display", return_value=connection), patch.object(server, "run", return_value="Document") as tool:
            rows = server.Sandbox.windows(box)
        root.translate_coords.assert_called_once_with(client, 0, 0)
        tool.assert_called_once_with(["xdotool", "getwindowname", "73"], env={}, check=False)
        self.assertEqual(rows, [{"window": 73, "title": "Document", "keyboard_focus": True, "x": 985,
                                 "y": 506, "width": 590, "height": 440, "coordinate_space": "source-screen-pixels"}])
        connection.close.assert_called_once()
