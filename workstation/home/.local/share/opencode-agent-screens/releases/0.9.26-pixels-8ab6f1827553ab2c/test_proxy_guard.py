"""A still must never imply downstream verification on the legacy proxy hosts."""
import unittest
from unittest.mock import Mock

import card_input
import cards


class GuardedProxy(unittest.TestCase):
    def test_still_actions_on_proxy_cards_are_refused_before_taking_or_dispatching(self):
        for info in ({"kind": "device"}, {"kind": "app", "mirror": True}):
            for by in ("agent", "user"):
                for request in ({"still": "stale"}, {"to_still": "stale"}):
                    with self.subTest(info=info, by=by, request=request):
                        card = cards.Card(id="card", info=info)
                        deck = type("Deck", (), {"find": lambda self, ident: card})()
                        inputs = card_input.Inputs(deck, ":0", "", None)
                        inputs.allow = Mock()
                        with self.assertRaises(cards.Refused) as refused:
                            inputs.act({"card": "card", "take": True, **request}, None, by, "click", 1)
                        self.assertEqual(refused.exception.code, "PROXY_VERIFICATION_UNAVAILABLE")
                        inputs.allow.assert_not_called()

    def test_internal_aim_is_also_refused_for_proxy(self):
        card = cards.Card(id="card", info={"kind": "device"})
        deck = type("Deck", (), {"find": lambda self, ident: card})()
        inputs = card_input.Inputs(deck, ":0", "", None)
        with self.assertRaises(cards.Refused) as refused:
            inputs.act({"card": "card"}, None, "agent", "scroll", 1, card_input.Aim())
        self.assertEqual(refused.exception.code, "PROXY_VERIFICATION_UNAVAILABLE")
