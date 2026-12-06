"""Policy regressions with explicit secrets and bare derived echoes."""
import unittest
from engmem.privacy import Redactor


class PrivacyV2(unittest.TestCase):
    def test_short_authorization_and_url_credentials(self):
        red = Redactor(b'x'*32)
        for text, secret in [('Authorization: Bearer Q', 'Q'), ('postgres://u:Z@localhost/db', 'Z')]:
            result = red.text(text)
            self.assertNotIn(secret, result.split('[REDACTED:')[0].split('Bearer')[-1])
            self.assertIn('[REDACTED:', result)

    def test_prescan_protects_nested_env_and_bare_echo_before_declaration(self):
        red = Redactor(b'x'*32).scoped()
        raws = [ {'text': 'Assistant echoes tiny-secret here.'},
                 {'credentials': {'nested': ['tiny-secret']}, 'env': 'API_KEY=Q8'} ]
        red.learn(raws)
        for text in ('tiny-secret was accepted', 'Previous tool said Q8; repeat Q8.'):
            result = red.text(text)
            self.assertNotIn('tiny-secret', result);self.assertNotIn('Q8', result)
        self.assertEqual(red.scoped().text('Q8 public identifier'), 'Q8 public identifier')

    def test_repeated_prescan_is_identical_and_never_caches_a_secret(self):
        from engmem import privacy
        history = {'messages': ['plain engineering text', 'export API_KEY=zetaRepeatedSecret42', 'plain engineering text']}
        first, second = Redactor(b'k' * 32), Redactor(b'k' * 32)
        first.learn(history); second.learn(history)
        self.assertEqual(first._known_secrets, second._known_secrets)
        self.assertIn('zetaRepeatedSecret42', second._known_secrets)
        # Secret-bearing text or keys are rescanned for every scoped lexicon.
        self.assertNotIn(__import__('hashlib').blake2b('export API_KEY=zetaRepeatedSecret42'.encode(), digest_size=16).digest(), privacy._NO_VALUE_FINDINGS)
        keyed = Redactor(b'k' * 32); keyed.learn({'api_key': 'plain engineering text'})
        self.assertIn('plain engineering text', keyed._known_secrets)

    def test_lexicon_limit_fails_instead_of_silently_forgetting(self):
        red = Redactor(b'x'*32)
        with self.assertRaises(ValueError):red.learn({'passwords': [f'bound-secret-{i}' for i in range(4097)]})

    def test_safe_token_accounting_and_hashes_survive(self):
        red = Redactor(b'x'*32)
        value = {'max_tokens': 3200, 'input_tokens': 18896, 'sha256': 'a'*64}
        red.learn(value)
        self.assertEqual(red.value(value), value)

    def test_literal_values_are_not_credentials_or_echoes(self):
        red = Redactor(b'x'*32).scoped()
        frame = '{"budget":{"tokenizer":"glm-5.3","tokenizer_fallback":false,"cap_tokens":6000},"truncated":false}'
        red.learn({'text': frame, 'env': 'SECRET_TOKEN=null API_TOKEN=false', 'tokenizer': 'glm-5.3'})
        self.assertFalse({'false', 'null', 'glm-5.3'} & red._known_secrets)
        self.assertEqual(red.text(frame), frame)
        self.assertEqual(red.text('the result was false; exit 0'), 'the result was false; exit 0')
        # Real values under the same keys stay protected, including short numbers.
        red.learn({'env': 'API_TOKEN=zeta-Real-77 PIN_SECRET=12', 'access_token': 'tok-Value-9'})
        result = red.text('echo zeta-Real-77 and tok-Value-9; password=12')
        for secret in ('zeta-Real-77', 'tok-Value-9', '=12'):self.assertNotIn(secret, result)

    def test_a_one_character_or_short_numeric_secret_is_not_echo_redacted(self):
        """2026-10-30: a learned secret '1' rewrote IPs, versions, flags and numbers in stored memories."""
        red = Redactor(b'x'*32).scoped()
        red.learn({'access_token': '1', 'env': 'PIN_SECRET=12 PORT_TOKEN=29374 BUILD_SECRET=0.3.3'})
        self.assertFalse({'1', '12', '29374', '0.3.3'} & red._known_secrets)
        for text in ('http://127.0.0.1:29374/health', '/extension/0.3.3.1-88c383324c004e98/manifest.json',
                     'TRACE_ADVERSARIAL=1', 'self-cost was 1,974 tokens', 'exit 12'):
            self.assertEqual(red.text(text), text)
        red.include({'1', '29374'})
        self.assertEqual(red.text('127.0.0.1:29374'), '127.0.0.1:29374')
        # The field or assignment that holds it is still redacted in place.
        self.assertIn('[REDACTED:secret_field:', red.value({'access_token': '1'})['access_token'])
        self.assertNotIn('=12', red.text('PIN_SECRET=12'))
        # A long numeric secret, a short secret with a letter and a long token keep their echo protection.
        red.learn({'pin_secret': '12345678', 'api_key': 'Q8', 'access_token': 'zetaLongToken-42'})
        result = red.text('echo 12345678, Q8 and zetaLongToken-42')
        for secret in ('12345678', 'Q8', 'zetaLongToken-42'):
            self.assertNotIn(secret, result)
        self.assertEqual(result.count('[REDACTED:credential_echo:'), 3)


if __name__ == '__main__':unittest.main()
