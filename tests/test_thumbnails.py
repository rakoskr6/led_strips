"""tools/make_thumbnails.py: the previews the website's Options page shows."""

import os
import sys
import tempfile
import time
import unittest

from PIL import Image

from support import REPO

sys.path.insert(0, os.path.join(REPO, 'tools'))
import make_thumbnails  # noqa: E402


class MakeThumbnailsTest(unittest.TestCase):

    def test_makes_updates_and_removes_previews(self):
        with tempfile.TemporaryDirectory() as images:
            thumbs = os.path.join(images, 'thumbs')
            Image.new('RGB', (640, 320), (255, 0, 0)).save(os.path.join(images, 'big.png'))
            frames = [Image.new('RGB', (8, 8), c) for c in ((0, 255, 0), (0, 0, 255))]
            frames[0].save(os.path.join(images, 'tiny.gif'), save_all=True, append_images=frames[1:])
            open(os.path.join(images, 'notes.txt'), 'w').close()

            made, removed = make_thumbnails.make_thumbnails(images, thumbs, size=160)
            self.assertEqual((made, removed), (['big.png', 'tiny.gif'], []))
            with Image.open(os.path.join(thumbs, 'big.png.png')) as big:
                self.assertEqual(big.size, (160, 80))
            with Image.open(os.path.join(thumbs, 'tiny.gif.png')) as tiny:
                self.assertEqual(tiny.size, (160, 160))                 # blown up, pixels kept square
                self.assertEqual(tiny.convert('RGB').getpixel((80, 80)), (0, 255, 0))   # the first frame

            self.assertEqual(make_thumbnails.make_thumbnails(images, thumbs), ([], []))   # nothing new

            later = time.time() + 10                                    # the picture changed
            os.utime(os.path.join(images, 'big.png'), (later, later))
            os.remove(os.path.join(images, 'tiny.gif'))                 # and one went away
            self.assertEqual(make_thumbnails.make_thumbnails(images, thumbs), (['big.png'], ['tiny.gif.png']))

    def test_every_picture_in_the_repo_has_a_preview(self):
        thumbs = os.path.join(REPO, 'images', 'thumbs')
        missing = [name for name in make_thumbnails.pictures()
                   if not os.path.exists(os.path.join(thumbs, name + '.png'))]
        self.assertEqual(missing, [], 'run: venv/bin/python tools/make_thumbnails.py')


if __name__ == '__main__':
    unittest.main()
