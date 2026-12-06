"""A retain answer is brought to its schema at the gate: no grammar holds the model to it on the real path (OpenCode lowers a
schema to a forced tool call and the model's arguments are not checked), and one stray key used to lose the whole document."""
import json
import unittest

from engmem.llmgate import conform_completion, conform_facts, prepare_payload, retry_temperature, STRUCTURED_RESULT_MISSING

SCHEMA = {
    '$defs': {
        'Relation': {'type': 'object', 'additionalProperties': False,
                     'properties': {'target_index': {'type': 'integer'}, 'relation_type': {'type': 'string', 'enum': ['caused_by']},
                                    'strength': {'type': 'number'}}},
        'Fact': {'type': 'object', 'additionalProperties': False, 'properties': {
            'what': {'type': 'string'}, 'when': {'type': 'string'}, 'where': {'type': 'string'}, 'who': {'type': 'string'},
            'why': {'type': 'string'}, 'fact_kind': {'type': 'string'}, 'fact_type': {'type': 'string', 'enum': ['world', 'assistant']},
            'entities': {'type': 'array', 'items': {'type': 'string'}},
            'causal_relations': {'anyOf': [{'type': 'array', 'items': {'$ref': '#/$defs/Relation'}}, {'type': 'null'}]}}},
    },
    'type': 'object', 'additionalProperties': False, 'properties': {'facts': {'type': 'array', 'items': {'$ref': '#/$defs/Fact'}}},
}


def fact(what='a thing happened', **extra):
    return {'what': what, 'when': 'N/A', 'where': 'N/A', 'who': 'N/A', 'why': 'N/A', 'fact_type': 'world', 'entities': [], **extra}


class Conform(unittest.TestCase):
    def test_a_clean_answer_is_not_touched(self):
        document = {'facts': [fact()]}
        self.assertEqual(conform_facts(document, SCHEMA), (document, None))

    def test_a_stray_field_is_dropped_and_the_fact_kept(self):
        out, report = conform_facts({'facts': [fact(waitedMs=300)]}, SCHEMA)
        self.assertEqual(out['facts'], [fact()])
        self.assertEqual(report['stray'], {'waitedMs': 1})
        self.assertEqual(report['dropped_facts'], 0)

    def test_stray_fields_at_every_level_go(self):
        answer = {'note': 1, 'facts': [fact(causal_relations=[{'target_index': 0, 'relation_type': 'caused_by', 'wild': 1}])]}
        out, report = conform_facts({**answer, 'facts': [fact(), answer['facts'][0]]}, SCHEMA)
        self.assertNotIn('note', out)
        self.assertEqual(out['facts'][1]['causal_relations'], [{'target_index': 0, 'relation_type': 'caused_by'}])
        self.assertEqual(report['stray_count'], 2)

    def test_copied_tool_output_is_no_fact_and_the_others_survive(self):
        out, report = conform_facts({'facts': [fact('first'), {'waitedMs': 300, 'navError': 'x'}, fact('third')]}, SCHEMA)
        self.assertEqual([f['what'] for f in out['facts']], ['first', 'third'])
        self.assertEqual(report['dropped_facts'], 1)

    def test_a_fact_without_a_statement_or_a_type_is_left_out(self):
        for broken in (fact('  '), fact('n/a'), {**fact(), 'fact_type': 'other'}, {'when': 'N/A'}, 'not an object'):
            out, report = conform_facts({'facts': [fact(), broken]}, SCHEMA)
            self.assertEqual(len(out['facts']), 1, broken)
            self.assertEqual(report['dropped_facts'], 1)

    def test_relations_follow_their_facts_when_one_is_left_out(self):
        answer = {'facts': [fact('zero'), {'waitedMs': 1}, fact('two'), fact('three', causal_relations=[
            {'target_index': 2, 'relation_type': 'caused_by'}, {'target_index': 1, 'relation_type': 'caused_by'}])]}
        out, report = conform_facts(answer, SCHEMA)
        self.assertEqual(out['facts'][2]['causal_relations'], [{'target_index': 1, 'relation_type': 'caused_by'}])
        self.assertEqual(report['dropped_relations'], 1)

    def test_a_relation_pointing_forward_is_dropped(self):
        out, _ = conform_facts({'facts': [fact('zero', causal_relations=[{'target_index': 1, 'relation_type': 'caused_by'}]), fact('one')]}, SCHEMA)
        self.assertEqual(out['facts'][0]['causal_relations'], [])

    def test_a_missing_detail_takes_the_schema_s_own_unknown(self):
        partial = fact()
        del partial['when']
        partial['who'] = None
        out, report = conform_facts({'facts': [partial]}, SCHEMA)
        self.assertEqual((out['facts'][0]['when'], out['facts'][0]['who']), ('N/A', 'N/A'))
        self.assertEqual(report['filled'], 2)

    def test_entities_keep_only_strings(self):
        out, _ = conform_facts({'facts': [fact(entities=['Alice', {'name': 'Bob'}, 3])]}, SCHEMA)
        self.assertEqual(out['facts'][0]['entities'], ['Alice'])

    def test_the_model_s_words_are_never_changed(self):
        text = '部署在 300ms 后失败 ECONNRESET'
        out, _ = conform_facts({'facts': [fact(text, stray=1, why='因为网络')]}, SCHEMA)
        self.assertEqual((out['facts'][0]['what'], out['facts'][0]['why']), (text, '因为网络'))

    def test_no_fact_left_is_not_an_answer(self):
        document = {'facts': [{'waitedMs': 1}]}
        self.assertEqual(conform_facts(document, SCHEMA), (document, None))

    def test_an_answer_without_facts_comes_back_as_it_came(self):
        for document in ({'intended_function': 'x', 'error': 'y'}, {'facts': 'none'}, ['facts']):
            self.assertEqual(conform_facts(document, SCHEMA), (document, None))

    def test_an_array_sent_as_a_json_string_is_read(self):
        out, report = conform_facts({'facts': json.dumps([fact('zero', wild=1)])}, SCHEMA)
        self.assertEqual(out['facts'], [fact('zero')])
        self.assertTrue(report['unwrapped'])
        for broken in ('not json', '{"a":1}'):
            document = {'facts': broken}
            self.assertEqual(conform_facts(document, SCHEMA), (document, None))

    def test_an_empty_list_of_facts_is_a_valid_answer(self):
        self.assertEqual(conform_facts({'facts': []}, SCHEMA), ({'facts': []}, None))

    def test_the_report_holds_field_names_never_text(self):
        secret = 'the token is abc123 and more words'
        _, report = conform_facts({'facts': [fact(**{secret: 1, 'waitedMs': 2})]}, SCHEMA)
        self.assertEqual(report['stray'], {'waitedMs': 1})
        self.assertEqual(report['stray_count'], 2)
        self.assertNotIn('abc123', json.dumps(report))


class Completion(unittest.TestCase):
    FORMAT = {'type': 'json_schema', 'json_schema': {'name': 'facts', 'schema': SCHEMA}}

    @staticmethod
    def body(content):
        return json.dumps({'choices': [{'message': {'role': 'assistant', 'content': content}, 'finish_reason': 'stop'}], 'usage': {'total_tokens': 9}}).encode()

    def test_content_is_rewritten_and_the_rest_kept(self):
        body, report = conform_completion(self.body(json.dumps({'facts': [fact(wild=1)]})), self.FORMAT)
        completion = json.loads(body)
        self.assertEqual(json.loads(completion['choices'][0]['message']['content']), {'facts': [fact()]})
        self.assertEqual(completion['usage'], {'total_tokens': 9})
        self.assertEqual(report['stray_count'], 1)

    def test_nothing_happens_without_a_schema_or_valid_json(self):
        body = self.body('{"facts": [')
        self.assertEqual(conform_completion(body, self.FORMAT), (body, None))
        body = self.body(json.dumps({'facts': [fact(wild=1)]}))
        for response_format in (None, {'type': 'json_object'}):
            self.assertEqual(conform_completion(body, response_format), (body, None))


class Retries(unittest.TestCase):
    def test_the_first_attempt_is_deterministic_and_later_ones_differ_within_a_bound(self):
        self.assertEqual(retry_temperature(1), 0)
        self.assertEqual(retry_temperature(2), 0.2)
        self.assertEqual(retry_temperature(3), 0.4)
        self.assertEqual(retry_temperature(9), 0.4)

    def test_the_temperature_reaches_the_wire(self):
        raw = prepare_payload({'messages': [{'role': 'user', 'content': 'x'}], 'max_tokens': 9},
                              {'backend_kind': 'opencode', 'model': 'm', 'max_tokens': 16, 'max_prompt_tokens': 12000}, temperature=.2)[0]
        self.assertEqual(json.loads(raw)['temperature'], .2)
        raw = prepare_payload({'messages': [{'role': 'user', 'content': 'x'}], 'max_tokens': 9},
                              {'backend_kind': 'opencode', 'model': 'm', 'max_tokens': 16, 'max_prompt_tokens': 12000})[0]
        self.assertEqual(json.loads(raw)['temperature'], 0)


class FinishedCall(unittest.TestCase):
    def test_the_reason_matches_what_opencode_says(self):
        self.assertEqual(STRUCTURED_RESULT_MISSING, 'structured_result_missing')


if __name__ == '__main__':
    unittest.main()
