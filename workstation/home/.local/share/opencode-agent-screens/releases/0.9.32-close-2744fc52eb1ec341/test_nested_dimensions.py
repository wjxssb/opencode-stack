import unittest
from PIL import Image
import card_input
import cards
from test_cards import FakeHands

class NestedDimensions(unittest.TestCase):
    def test_coordinates_follow_nested_root_not_the_outer_stage_window(self):
        card=cards.Card(id='panel-test', info={'kind':'app'}, kind='app', owner='user', box=(0,0,1632,1054), display=':9', extras=())
        deck=type('Deck', (), {'find':lambda self, ident:card, 'acted':lambda *args,**kw:None})()
        inputs=card_input.Inputs(deck, ':0', '', None)
        hands=FakeHands(screen=lambda:Image.new('RGB',(1300,1500)))
        inputs.way=lambda card,by:(hands,True)
        inputs.allow=inputs.mirror_shown=inputs.goes_on=inputs.ask_stage=inputs.note=lambda *a,**kw:None
        inputs.when_there=lambda hands,held,card,by,strike,action,check:strike()
        result=inputs.act({'card':'panel-test','x':600,'y':1450},card_input.Held(),'agent','click',1)
        self.assertEqual(result['size'],[1300,1500])
        self.assertIn(('move',600,1450),hands.sent)

    def test_resize_between_lookup_and_dispatch_refuses_without_click(self):
        card=cards.Card(id='panel-test', info={'kind':'app'}, kind='app', owner='user', box=(0,0,1632,1054), display=':9', extras=())
        deck=type('Deck', (), {'find':lambda self, ident:card, 'acted':lambda *args,**kw:None})()
        inputs=card_input.Inputs(deck, ':0', '', None)
        size=[(1300,1500)]
        hands=FakeHands(screen=lambda:Image.new('RGB',size[0]))
        hands.d.grab_server=lambda: size.__setitem__(0,(1300,800))
        inputs.way=lambda card,by:(hands,True)
        inputs.allow=inputs.mirror_shown=inputs.goes_on=inputs.ask_stage=inputs.note=lambda *a,**kw:None
        inputs.when_there=lambda hands,held,card,by,strike,action,check:strike()
        with self.assertRaises(cards.Refused) as refused:
            inputs.act({'card':'panel-test','x':.5,'y':.9,'unit':'fraction'},card_input.Held(),'agent','click',1)
        self.assertEqual(refused.exception.code,'RESIZED')          # a place, not a name: it cannot be found again
        self.assertEqual(hands.sent,[])
