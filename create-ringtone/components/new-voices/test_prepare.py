import tempfile
import io
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import discover
import prepare


class SpeechWindowsTest(unittest.TestCase):
    def test_silence_and_short_bursts_are_rejected(self):
        self.assertEqual(prepare.speech_windows([False] * 1000), [])
        self.assertEqual(prepare.speech_windows([True] * 50), [])

    def test_long_silence_splits_utterances(self):
        windows = prepare.speech_windows([True] * 200 + [False] * 100 + [True] * 200)
        self.assertEqual(windows, [(0, 200, 1.0), (300, 500, 1.0)])

    def test_short_pause_is_preserved(self):
        windows = prepare.speech_windows([True] * 100 + [False] * 10 + [True] * 100)
        self.assertEqual(len(windows), 1)
        self.assertAlmostEqual(windows[0][2], 200 / 210)

    def test_maximum_duration_is_enforced(self):
        windows = prepare.speech_windows([True] * 1000, maximum=12)
        self.assertEqual([(a, b) for a, b, _ in windows], [(0, 400), (400, 800), (800, 1000)])

    def test_fragmented_noise_is_rejected(self):
        self.assertEqual(prepare.speech_windows([True, False, False] * 300), [])


class SpokenVoiceTest(unittest.TestCase):
    def test_rejects_article_narration_about_a_character(self):
        page = {'pageid': 1, 'title': 'File:Eric Cartman.ogg', 'videoinfo': [{
            'mime': 'audio/ogg', 'extmetadata': {'ImageDescription': {
                'value': 'This is a spoken word version of the Wikipedia article: Eric Cartman'}}}]}
        self.assertIsNone(discover.candidate('Eric Cartman', page))

    def test_video_uses_smallest_available_derivative_and_keeps_source(self):
        page = {'pageid': 1, 'title': 'File:Speaker interview.webm', 'videoinfo': [{
            'mime': 'video/webm', 'mediatype': 'VIDEO', 'url': 'https://example.org/original',
            'duration': 20, 'size': 100000000, 'derivatives': [
                {'src': 'https://example.org/large', 'type': 'video/webm', 'bandwidth': 1000000},
                {'src': 'https://example.org/small', 'type': 'video/webm', 'bandwidth': 100000}]}]}
        clip = discover.candidate('Speaker', page)
        self.assertEqual(clip['media_url'], 'https://example.org/small')
        self.assertEqual(clip['original_media_url'], 'https://example.org/original')
        self.assertEqual(clip['duration_seconds'], 20)
        self.assertIsNone(clip['size_bytes'])

    def test_pinned_local_wikipedia_sample_uses_selected_endpoint(self):
        with patch.object(discover, 'query_api', return_value={}) as api:
            self.assertEqual(discover.discover_files('GLaDOS', 'Q1', ['sample.ogg'], wiki='enwiki'), [])
        self.assertEqual(api.call_args.args[1], 'https://en.wikipedia.org/w/api.php')

    def test_uses_only_non_deprecated_spoken_voice_statements(self):
        def statement(filename, rank):
            return {'rank': rank, 'mainsnak': {'datavalue': {'value': filename}}}
        entity = {'entities': {'Q937': {'claims': {'P990': [statement('voice.ogg', 'normal'),
                  statement('wrong.ogg', 'deprecated')]}}}}
        media = {'query': {'pages': [{'pageid': 1, 'title': 'File:voice.ogg',
                 'imageinfo': [{'mime': 'audio/ogg', 'url': 'https://example.org/voice.ogg'}]}]}}
        with patch.object(discover, 'query_api', side_effect=[entity, media]) as api:
            clips = discover.discover_spoken_voice('Q937')
        self.assertEqual(len(clips), 1)
        self.assertEqual(api.call_count, 2)
        self.assertFalse(clips[0]['speaker_verified'])

    def test_missing_property_does_not_fall_back_to_search(self):
        with patch.object(discover, 'query_api', return_value={'entities': {'Q42': {'claims': {}}}}) as api:
            self.assertEqual(discover.discover_spoken_voice('Q42'), [])
            self.assertEqual(api.call_count, 1)

    def test_preview_escapes_source_metadata(self):
        clip = {'person_query': '<script>alert(1)</script>', 'clip_file': 'clip.wav',
                'duration_seconds': 6, 'speech_fraction': 0.9, 'start_seconds': 0,
                'end_seconds': 6, 'source_page': 'https://example.org'}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'index.html'
            prepare.write_preview({'clips': [clip]}, path)
            self.assertNotIn('<script>alert(1)</script>', path.read_text())
            self.assertIn('&lt;script&gt;', path.read_text())


class DownloadTest(unittest.TestCase):
    def test_rate_limit_retries_after_cooldown(self):
        response = io.BytesIO(b'audio')
        response.headers = {}
        error = HTTPError('https://example.org/a', 429, 'rate limited', {'Retry-After': '20'}, None)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'source'
            with patch.object(prepare, 'urlopen', side_effect=[error, response]), patch.object(prepare.time, 'sleep') as sleep:
                prepare.download('https://example.org/a', path, 100)
            self.assertEqual(path.read_bytes(), b'audio')
            sleep.assert_called_once_with(20)

    def test_long_cooldown_is_not_ignored(self):
        error = HTTPError('https://example.org/a', 429, 'rate limited', {'Retry-After': '600'}, None)
        with patch.object(prepare, 'urlopen', side_effect=error), patch.object(prepare.time, 'sleep') as sleep:
            with self.assertRaises(HTTPError):
                prepare.download('https://example.org/a', Path('/unused'), 100)
            sleep.assert_not_called()


if __name__ == '__main__':
    unittest.main()
