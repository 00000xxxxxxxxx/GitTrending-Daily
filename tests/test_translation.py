import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from scripts import fetch_trending as digest


def response(status, payload=None):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(payload).encode('utf-8')
    return result


def repos(*entries):
    return [{'full_name': name, 'description': source} for name, source in entries]


class TranslationTest(unittest.TestCase):
    def setUp(self):
        sleep = patch.object(digest.time, 'sleep')
        sleep.start()
        self.addCleanup(sleep.stop)

    def run_digest(self, entries, responses, summary):
        with (
            patch.object(digest, 'fetch_hot_repos', return_value=entries),
            patch.object(digest.requests, 'get', side_effect=responses) as get,
            patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(summary)}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            digest.main()
            return get

    def test_main_reuses_unchanged_translation_and_consistent_outputs(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
            summary = Path(directory) / 'summary.md'
            first = repos(('a/cached', 'Original'), ('a/changed', 'Old text'))
            get = self.run_digest(first, [
                response(200, [[['译文']]]), response(200, [[['旧译文']]]),
            ], summary)
            self.assertEqual(get.call_count, 2)

            summary.unlink()
            second = repos(
                ('a/cached', 'Original'),
                ('a/changed', 'New text'),
                ('a/new', 'Another one'),
                ('a/chinese', '现有中文'),
            )
            get = self.run_digest(second, [response(429), response(429)], summary)
            self.assertEqual(get.call_count, 2)
            self.assertIn('translate.googleapis.com', get.call_args_list[0].args[0])
            self.assertIn('mymemory', get.call_args_list[1].args[0])
            data = json.loads(Path('output/latest.json').read_text(encoding='utf-8'))
            descriptions = [item['description'] for item in data['repos']]
            self.assertEqual(descriptions, ['译文', 'New text', 'Another one', '现有中文'])
            markdown = Path('docs/index.md').read_text(encoding='utf-8')
            self.assertEqual(markdown, Path(f"output/{data['date']}.md").read_text(encoding='utf-8'))
            for description in descriptions:
                self.assertIn(f'> {description}\n', markdown)
            self.assertNotIn('旧译文', markdown)
            self.assertIn('复用缓存：1 · 本次翻译：0 · 回退到原文：2', summary.read_text(encoding='utf-8'))
            cache = json.loads(digest.TRANSLATION_CACHE_PATH.read_text(encoding='utf-8'))
            self.assertEqual(set(cache), {'a/cached', 'a/changed'})

    def test_provider_can_fall_back_successfully_after_429(self):
        entries = repos(('a/one', 'First'), ('a/two', 'Second'))
        with patch.object(digest.requests, 'get', side_effect=[
            response(429),
            response(200, {'responseData': {'translatedText': '第一项'}}),
            response(200, {'responseData': {'translatedText': '第二项'}}),
        ]) as get:
            counts = digest.prepare_descriptions(entries, {})
        self.assertEqual(get.call_count, 3)
        self.assertEqual(counts['本次翻译'], 2)
        self.assertEqual([x['display_description'] for x in entries], ['第一项', '第二项'])

    def test_mymemory_payload_429_also_disables_provider(self):
        entries = repos(('a/one', 'First'), ('a/two', 'Second'))
        cache = {}
        with patch.object(digest.requests, 'get', side_effect=[
            response(429),
            response(200, {'responseStatus': '429', 'responseData': {'translatedText': 'error'}}),
        ]) as get:
            counts = digest.prepare_descriptions(entries, cache)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(counts['回退到原文'], 2)
        self.assertEqual(cache, {})

    def test_unchanged_provider_result_is_not_cached(self):
        entries = repos(('a/one', 'Original'))
        cache = {}
        with (
            patch.object(digest, '_translate_google', return_value='Original'),
            patch.object(digest, '_translate_mymemory', return_value=None),
        ):
            counts = digest.prepare_descriptions(entries, cache)
        self.assertEqual(counts['回退到原文'], 1)
        self.assertEqual(cache, {})

    def test_cache_is_bounded_and_recovers_from_bad_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'cache.json'
            path.write_text('not json', encoding='utf-8')
            self.assertEqual(digest.load_translation_cache(path), {})
            limit = digest.TRANSLATION_CACHE_LIMIT
            digest.save_translation_cache(path, {
                f'a/{i}': {'source_sha256': str(i), 'translation': '译文'}
                for i in range(limit + 1)
            })
            loaded = digest.load_translation_cache(path)
            self.assertEqual(len(loaded), limit)
            self.assertNotIn('a/0', loaded)
            self.assertIn(f'a/{limit}', loaded)


if __name__ == '__main__':
    unittest.main()
