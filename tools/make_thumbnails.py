#!/usr/bin/env python3
"""Small still previews of the pictures in images/, for the website's Options page.

    venv/bin/python tools/make_thumbnails.py

Writes images/thumbs/<picture's file name>.png (the first frame, at most
SIZE pixels each way) for every picture that doesn't have one yet or has
changed since, and removes previews whose picture is gone. Run it after adding
a picture; the website shows the full picture if a preview is missing.
"""

import os
import sys

from PIL import Image

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMAGES = os.path.join(REPO, 'images')
THUMBS = os.path.join(IMAGES, 'thumbs')
EXTENSIONS = ('.gif', '.png', '.jpg', '.jpeg')     # the same list as the website's images.php
SIZE = 160


def pictures(folder=IMAGES):
    return sorted(name for name in os.listdir(folder)
                  if name.lower().endswith(EXTENSIONS) and os.path.isfile(os.path.join(folder, name)))


def make_thumbnails(images=IMAGES, thumbs=THUMBS, size=SIZE):
    """Returns (made, removed): the file names of previews written and deleted."""
    os.makedirs(thumbs, exist_ok=True)
    made, removed = [], []
    names = pictures(images)
    for name in names:
        source = os.path.join(images, name)
        target = os.path.join(thumbs, name + '.png')
        if os.path.exists(target) and os.path.getmtime(target) >= os.path.getmtime(source):
            continue
        with Image.open(source) as image:
            image.seek(0)
            frame = image.convert('RGB')
        # Pixel art stays sharp with NEAREST; photos look better smoothed.
        small = max(frame.size) <= size
        frame.thumbnail((size, size), Image.NEAREST if small else Image.LANCZOS)
        if small:      # blow tiny pictures up so they're visible, keeping the pixels square
            scale = max(1, size // max(frame.size))
            frame = frame.resize((frame.width * scale, frame.height * scale), Image.NEAREST)
        frame.save(target, optimize=True)
        made.append(name)
    for thumb in sorted(os.listdir(thumbs)):
        if thumb.endswith('.png') and thumb[:-4] not in names:
            os.remove(os.path.join(thumbs, thumb))
            removed.append(thumb)
    return made, removed


def main():
    made, removed = make_thumbnails()
    print('Made {} preview(s){}'.format(len(made), ': ' + ', '.join(made) if made else ''))
    if removed:
        print('Removed {} old preview(s): {}'.format(len(removed), ', '.join(removed)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
