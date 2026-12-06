import io
from pathlib import Path

import pytest
from PIL import Image

from volrota_sync.media import MediaError, inspect_image, store_image


def png_bytes():
    out = io.BytesIO()
    Image.new('RGB', (2, 2), 'red').save(out, format='PNG')
    return out.getvalue()


def test_image_verification_and_atomic_write(tmp_path):
    body = png_bytes()
    details = inspect_image(body, 'image/png', len(body))
    relative = store_image(tmp_path, 1, 2, body, details)
    assert (tmp_path / relative).read_bytes() == body
    assert details.size == len(body)
    assert len(details.sha256) == 64
    assert list((tmp_path / '1').iterdir()) == [tmp_path / relative]


@pytest.mark.parametrize('content_type, truncate, length', [
    ('text/html', False, None), ('image/png', True, None), ('image/png', False, 999),
])
def test_rejects_invalid_or_truncated_response(content_type, truncate, length):
    body = png_bytes()
    if truncate:
        body = body[:-10]
    with pytest.raises(MediaError):
        inspect_image(body, content_type, length)


def test_rejects_symlink_escape(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    root = tmp_path / 'media'
    root.mkdir()
    try:
        (root / '1').symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('symlink creation unavailable')
    body = png_bytes()
    with pytest.raises(MediaError):
        store_image(root, 1, 2, body, inspect_image(body, 'image/png', len(body)))
    assert not list(outside.iterdir())
