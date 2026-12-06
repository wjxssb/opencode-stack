"""A large journal entry is verified without holding its text: same value, same digest, same refusals as object_fields."""
import hashlib
import json
import unittest
from unittest.mock import patch

from engmem.sources import integrity
from engmem.sources.integrity import object_fields, verified_object


def expected(text):
    value, fields = object_fields(text)
    body = '{' + ','.join(key + ':' + field for name, key, field in fields if name != 'sha256') + '}'
    return value, hashlib.sha256(body.encode()).hexdigest()


class Large(unittest.TestCase):
    CASES = [
        '{"a":1,"sha256":"x","b":{"c":[1,2,{"d":"}]"}],"e":"\\"quoted\\\\"},"f":null,"g":true,"h":-1.5e3,"i":"😀"}',
        '{ "a" : 1 ,\n"sha256" : "x", "b":[ ] , "c":{ } }',
        '{"sha256":"x"}',
        '{}',
        '{"a":"\\\\","b":"\\\\\\"","c":"]}"}',
    ]

    def test_the_same_as_the_join_for_any_size(self):
        for text in self.CASES:
            with patch.object(integrity, 'LARGE_OBJECT', 0):
                self.assertEqual(verified_object(text.encode()), expected(text), text)
                self.assertEqual(verified_object(text), expected(text), text)
            self.assertEqual(verified_object(text), expected(text), text)

    def test_the_small_path_takes_bytes_too(self):
        text = self.CASES[0]
        self.assertEqual(verified_object(text.encode()), expected(text))

    def test_a_large_real_shape(self):
        row = {'id': 'msg_1', 'data': {'output': 'x"y\\z😀' * 300000}}
        entry = {'schema': 2, 'sha256': 'abc', 'event': {'output': row['data']['output']},
                 'message_mutations': [{'op': 'upsert', 'row_json': json.dumps(row, ensure_ascii=False, separators=(',', ':'))}]}
        text = json.dumps(entry, ensure_ascii=False, separators=(',', ':'))
        self.assertGreater(len(text), integrity.LARGE_OBJECT)
        self.assertEqual(verified_object(text.encode()), expected(text))

    def test_the_same_refusals(self):
        with patch.object(integrity, 'LARGE_OBJECT', 0):
            for broken in ('[1]', '{"a":1,"a":2}', '{"a":1 "b":2}', '{"a" 1}', '{"a":{"b":1,"b":2}}', '{"a":}', '{"a":1} x', '{"a":"b}', '{"a":[1,}'):
                with self.assertRaises(ValueError, msg=broken):
                    verified_object(broken.encode())


if __name__ == '__main__':
    unittest.main()
