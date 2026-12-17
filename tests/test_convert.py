import subprocess
import tempfile
import unittest

from pathlib import Path
from unittest.mock import patch

from PIL import Image

from cbtools.constants import COMICINFO_XML_NAME
from cbtools.convert import _upscale_images


class UpscaleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.src = root / 'extract'
        self.dst = root / 'upscale'
        self.src.mkdir()
        self.dst.mkdir()
        (self.src / COMICINFO_XML_NAME).write_text('<ComicInfo/>', encoding='utf-8')
        (self.src / 'Thumbs.db').write_bytes(b'not an image')

        config_patch = patch.dict('cbtools.convert.config', {'image.size': (16, 24)})
        config_patch.start()
        self.addCleanup(config_patch.stop)

    def test_upscaler_receives_only_pages_that_need_upscaling(self):
        Image.new('RGB', (8, 12)).save(self.src / 'small.png')
        Image.new('RGB', (16, 24)).save(self.src / 'large.png')

        def run(cmd, **kwargs):
            input_path = Path(cmd[cmd.index('-i') + 1])
            self.assertEqual({path.name for path in input_path.iterdir()}, {'small.png'})
            return subprocess.CompletedProcess(cmd, 0, stdout=b'')

        with patch('cbtools.convert.subprocess.run', side_effect=run) as upscale:
            _upscale_images(self.src, self.dst)

        upscale.assert_called_once()
        self.assertTrue((self.src / COMICINFO_XML_NAME).is_file())
        self.assertTrue((self.dst / 'large.png').is_file())

    def test_upscaler_is_not_started_without_eligible_pages(self):
        Image.new('RGB', (16, 24)).save(self.src / 'large.png')

        with patch('cbtools.convert.subprocess.run') as upscale:
            _upscale_images(self.src, self.dst)

        upscale.assert_not_called()
        self.assertTrue((self.dst / 'large.png').is_file())

    def test_failed_batch_retries_unfinished_pages_with_fallback_tile_sizes(self):
        for name in ('done', 'retry', 'broken'):
            Image.new('RGB', (8, 12)).save(self.src / f'{name}.png')
        calls = []

        def run(cmd, **kwargs):
            src = Path(cmd[cmd.index('-i') + 1])
            dst = Path(cmd[cmd.index('-o') + 1])
            tile_size = int(cmd[cmd.index('-t') + 1])
            calls.append((src.name, tile_size))
            if src.is_dir():
                Image.new('RGB', (16, 24)).save(dst / 'done.png')
                return subprocess.CompletedProcess(cmd, 3221225477, stdout=b'')
            if src.name == 'broken.png' or tile_size % 32 == 0:
                return subprocess.CompletedProcess(cmd, 3221225477, stdout=b'')
            Image.new('RGB', (16, 24)).save(dst)
            return subprocess.CompletedProcess(cmd, 0, stdout=b'')

        with patch.dict('cbtools.convert.config', {'image.upscale.tile_size': 256, 'image.upscale.format': 'png'}), \
                patch('cbtools.convert.subprocess.run', side_effect=run), \
                patch('cbtools.convert.sys.stderr'):
            _upscale_images(self.src, self.dst)

        self.assertNotIn(('done.png', 256), calls)
        self.assertIn(('retry.png', 200), calls)
        self.assertEqual(Image.open(self.dst / 'retry.png').size, (16, 24))
        self.assertEqual(Image.open(self.dst / 'broken.png').size, (8, 12))
        self.assertEqual(Image.open(self.dst / 'done.png').size, (16, 24))
