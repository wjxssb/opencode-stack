"""A native route can be observed only for the selected tab and one of its actual descendants."""
import copy
import unittest

import verified_nav as nav


class NativeTab(unittest.TestCase):
    def setUp(self):
        self.program = nav.digest("program")
        self.window = {"name": "Panel", "dest": ":1.9", "path": "/frame/1"}
        self.tab = {"id": "p1", "role": "page tab", "name": "Tab A", "dest": ":1.9", "path": "/tab/1",
                    "window": self.window, "states": []}
        self.child = {"id": "p2", "role": "check box", "name": "Input", "dest": ":1.9", "path": "/child",
                      "window": self.window, "states": [], "tab_parent": [":1.9", "/tab/1"]}
        self.raw = {"items": [self.tab], "gen": 1}
        self.next = {"items": [{**self.tab, "states": ["selected"]}, self.child], "gen": 2}

    def step(self, other):
        return nav.transition(nav.screen(self.program, self.raw), nav.screen(self.program, other), self.tab)

    def test_lookup_binds_the_live_id_without_a_coordinate(self):
        a = nav.lookup(nav.screen(self.program, self.raw), "INPUT")
        self.assertEqual(a["tabs"], [{"part": "p1", "key": nav.key("Tab A")}])
        self.assertEqual(a["wanted"], nav.key("Input"))
        self.assertIsNone(nav.lookup(nav.screen(self.program, self.next), "input"))

    def test_selects_the_same_object_and_observes_its_newly_visible_descendant(self):
        self.assertEqual(self.step(self.next)["revealed"], [nav.key("Input")])
        for changed in (
            {"items": [self.tab, self.child], "gen": 2},
            {**self.next, "gen": 1},
            {**self.next, "partial": True},
            {**self.next, "modal": self.window},
        ):
            self.assertIsNone(self.step(changed))
        for field, value in (("path", "/replacement"), ("dest", ":1.10")):
            replaced = copy.deepcopy(self.next)
            replaced["items"][0][field] = value
            self.assertIsNone(self.step(replaced))

    def test_concurrent_change_outside_the_selected_tab_teaches_no_route(self):
        for owner in (None, [":1.9", "/tab/2"], [":1.10", "/tab/1"]):
            other = {**self.next, "items": [self.next["items"][0], {**self.child, "tab_parent": owner}]}
            self.assertEqual(self.step(other)["revealed"], [])
        other_window = {**self.window, "path": "/different-frame"}
        simultaneous = {**self.next, "items": self.next["items"] + [{**self.child, "window": other_window}]}
        self.assertIsNone(self.step(simultaneous))
        # A replacement window with the same title and tab path cannot attest activity in the old one.
        replacement = {**self.next, "items": [{**p, "window": other_window} for p in self.next["items"]]}
        self.assertIsNone(self.step(replacement))

    def test_failure_requires_the_same_other_native_tab_to_remain_selected(self):
        selected = {**self.tab, "id": "p8", "path": "/other", "name": "Tab B", "states": ["selected"]}
        self.raw["items"].append(selected)
        after = {**self.raw, "gen": 2}
        self.assertEqual(self.step(after)["outcome"], "still_unselected")
        moved = {**after, "items": [self.tab, {**selected, "path": "/replacement"}]}
        self.assertIsNone(self.step(moved))
        two = {**after, "items": [*self.raw["items"], {**selected, "name": "Tab C", "path": "/third"}]}
        self.assertIsNone(self.step(two))

    def test_duplicate_tabs_and_active_controls_are_never_suggested(self):
        duplicate = {**self.tab, "id": "p7", "path": "/tab/7", "name": "TAB A"}
        self.assertIsNone(nav.screen(self.program, {"items": [self.tab, duplicate], "gen": 1}))
        self.assertIsNone(nav.lookup(nav.screen(self.program, self.next), "elsewhere"))
        self.assertIsNone(nav.screen(None, self.raw))
