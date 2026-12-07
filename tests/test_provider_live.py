"""Explicit opt-in live provider test. Never runs without the user's flag."""
import os
import unittest

@unittest.skipUnless(os.environ.get('AECS_RUN_LIVE')=='1','live provider test not enabled')
class LiveProviderTests(unittest.TestCase):
    def test_responses_api_live(self):
        from aecs.provider import OpenAIResponses
        model=os.environ.get('AECS_OPENAI_MODEL')
        if not model or not os.environ.get('OPENAI_API_KEY'): self.skipTest('model or provider key unavailable')
        result=OpenAIResponses(model,timeout=30,max_output_tokens=64)({'request':'Reply OK'})
        self.assertTrue(result['message']); self.assertIsInstance(result['usage']['tokens'],int)
