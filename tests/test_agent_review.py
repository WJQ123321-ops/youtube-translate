"""Focused Agent review delivery tests; no semantic review is automated."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import review_workflow as review
from srt_utils import Segment, validate_srt, write_srt


class AgentDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.source = write_srt([Segment(1, 0, 2, 'It costs 2 billion dollars.')], self.directory / 'en.srt')
        self.draft = write_srt([Segment(1, 0, 2, '它花费2亿美元')], self.directory / 'zh.srt')
        self.reviewed_source = write_srt(validate_srt(self.source), self.directory / 'en.reviewed.srt')
        self.reviewed_zh = write_srt([Segment(1, 0, 2, '它花费20亿美元')], self.directory / 'zh.reviewed.srt')
        self.report = self.directory / 'review_report.json'
        self.report_data = {'reviewer': 'agent', 'scope': 'full', 'reviewed_entries': 1,
                            'audio_checked': False,
                            'changes': [{'index': 1, 'before': '它花费2亿美元', 'after': '它花费20亿美元', 'reason': 'billion unit conversion'}],
                            'uncertainties': [], 'limitations': ['Original audio was not checked.']}
        self.report.write_text(json.dumps(self.report_data, ensure_ascii=False), encoding='utf-8')

    def tearDown(self):
        self.tmp.cleanup()

    def deliver(self):
        return review.deliver_agent(self.reviewed_source, self.reviewed_zh, self.directory / 'delivery',
                                    'en', 'user_supplied', self.report, self.source, self.draft)

    def test_default_delivery_only_publishes_bilingual_and_reuses_result(self):
        originals = [p.read_bytes() for p in (self.source, self.draft)]
        with patch('burn_subtitles.burn_subtitles', side_effect=AssertionError('delivery must not burn')):
            result = self.deliver()
            again = self.deliver()
        self.assertEqual(result['status'], 'agent_reviewed')
        self.assertFalse(result['burned'])
        self.assertEqual(result['files'], again['files'])
        self.assertEqual({Path(p).name for p in result['files']},
                         {'bilingual.reviewed.srt'})
        self.assertEqual({p.name for p in (self.directory / 'delivery').iterdir()},
                         {'bilingual.reviewed.srt'})
        self.assertEqual([p.read_bytes() for p in (self.source, self.draft)], originals)
        self.assertEqual(validate_srt(self.directory / 'delivery/bilingual.reviewed.srt')[0].text,
                         '它花费20亿美元\nIt costs 2 billion dollars.')
        self.assertEqual(result['reviewed_entries'], 1)
        self.assertFalse(result['audio_checked'])
        self.assertFalse(list(self.directory.rglob('*.mp4')))

    def test_explicit_keep_intermediates_delivers_separate_files(self):
        result = review.deliver_agent(self.reviewed_source, self.reviewed_zh, self.directory / 'delivery',
                                     'en', 'user_supplied', self.report, self.source, self.draft,
                                     keep_intermediates=True)
        self.assertEqual({Path(p).name for p in result['files']},
                         {'en.srt', 'zh.srt', 'en.reviewed.srt', 'zh.reviewed.srt', 'bilingual.reviewed.srt', 'review_report.json'})
        self.assertEqual(validate_srt(self.directory / 'delivery/zh.srt')[0].text, '它花费2亿美元')
        self.assertEqual(json.loads((self.directory / 'delivery/review_report.json').read_text(encoding='utf-8')), self.report_data)

    def test_cleanup_removes_only_the_finished_work_job(self):
        result = self.deliver()
        work = self.directory / 'work'
        job = work / 'finished-job'
        job.mkdir(parents=True)
        (job / 'video.mp4').write_bytes(b'temporary video')
        neighbor = work / 'other-job'
        neighbor.mkdir()
        (neighbor / 'source.srt').write_text('unrelated', encoding='utf-8')
        with patch.object(review.Path, 'cwd', return_value=self.directory):
            for unsafe in (self.directory, work):
                with self.assertRaisesRegex(ValueError, 'one job directory'):
                    review.cleanup_work_directory(unsafe, result['files'][0])
            with self.assertRaisesRegex(ValueError, 'contain the final'):
                review.cleanup_work_directory(job, job / 'final.srt')
            review.cleanup_work_directory(job, result['files'][0])
        self.assertFalse(job.exists())
        self.assertEqual((neighbor / 'source.srt').read_text(encoding='utf-8'), 'unrelated')
        self.assertEqual(validate_srt(result['files'][0])[0].text, '它花费20亿美元\nIt costs 2 billion dollars.')

    def test_failed_publication_preserves_inputs_and_existing_output(self):
        directory = self.directory / 'delivery'
        directory.mkdir()
        target = directory / 'bilingual.reviewed.srt'
        target.write_bytes(b'existing result')
        before = [p.read_bytes() for p in (self.source, self.draft, self.reviewed_source, self.reviewed_zh, self.report)]
        with patch.object(review, 'publish', side_effect=PermissionError('publication denied')):
            with self.assertRaises(PermissionError):
                self.deliver()
        self.assertEqual(target.read_bytes(), b'existing result')
        self.assertEqual([p.read_bytes() for p in (self.source, self.draft, self.reviewed_source, self.reviewed_zh, self.report)], before)

    def test_reviewed_pair_cannot_change_original_timeline(self):
        for path, text in ((self.reviewed_source, 'English'), (self.reviewed_zh, '中文')):
            write_srt([Segment(1, 0, 3, text)], path)
        with self.assertRaisesRegex(ValueError, 'timeline'):
            self.deliver()
        self.assertFalse((self.directory / 'delivery').exists())

    def test_partial_or_inaccurate_report_and_original_alias_are_rejected(self):
        for field, value in (('scope', 'sample'), ('reviewed_entries', 0), ('audio_checked', 'false')):
            with self.subTest(field=field):
                data = dict(self.report_data, **{field: value})
                self.report.write_text(json.dumps(data), encoding='utf-8')
                with self.assertRaises(ValueError):
                    self.deliver()
        self.report.write_text(json.dumps(self.report_data), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'separate files'):
            review.deliver_agent(self.source, self.reviewed_zh, self.directory / 'delivery',
                                 'en', 'user_supplied', self.report, self.source, self.draft)
        self.assertFalse((self.directory / 'delivery').exists())


if __name__ == '__main__':
    unittest.main()
