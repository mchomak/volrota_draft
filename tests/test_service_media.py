import io
from pathlib import Path

import pytest
from PIL import Image

from volrota_sync.media import MediaError, inspect_image, store_image, remove_verified_image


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


def test_cleanup_checks_identity_checksum_and_is_idempotent(tmp_path):
    body = png_bytes()
    details = inspect_image(body, 'image/png', len(body))
    path = store_image(tmp_path, 1, 2, body, details)
    with pytest.raises(MediaError):
        remove_verified_image(tmp_path, 1, 2, '1/3', details.sha256)
    with pytest.raises(MediaError):
        remove_verified_image(tmp_path, 1, 2, path, '0' * 64)
    assert (tmp_path / path).read_bytes() == body
    assert remove_verified_image(tmp_path, 1, 2, path, details.sha256) == 'removed'
    assert remove_verified_image(tmp_path, 1, 2, path, details.sha256) == 'missing'


def test_cleanup_rejects_symlink_and_preserves_outside_file(tmp_path):
    outside = tmp_path / 'outside'
    outside.write_bytes(png_bytes())
    root = tmp_path / 'media'
    (root / '1').mkdir(parents=True)
    try:
        (root / '1' / '2').symlink_to(outside)
    except OSError:
        pytest.skip('symlink creation unavailable')
    from hashlib import sha256
    with pytest.raises(MediaError):
        remove_verified_image(root, 1, 2, '1/2', sha256(outside.read_bytes()).hexdigest())
    assert outside.exists()


def test_cleanup_failure_keeps_file_and_retry_succeeds(tmp_path, monkeypatch):
    body = png_bytes()
    details = inspect_image(body, 'image/png', len(body))
    path = store_image(tmp_path, 1, 2, body, details)
    unlink = Path.unlink
    def denied(self, *args, **kwargs):
        if self == tmp_path / path:
            raise PermissionError('injected')
        return unlink(self, *args, **kwargs)
    with monkeypatch.context() as context:
        context.setattr(Path, 'unlink', denied)
        with pytest.raises(PermissionError):
            remove_verified_image(tmp_path, 1, 2, path, details.sha256)
    assert (tmp_path / path).read_bytes() == body
    assert remove_verified_image(tmp_path, 1, 2, path, details.sha256) == 'removed'


def test_cleanup_rejects_file_changed_during_verification(tmp_path, monkeypatch):
    body = png_bytes()
    details = inspect_image(body, 'image/png', len(body))
    relative = store_image(tmp_path, 1, 2, body, details)
    target = tmp_path / relative
    original_lstat = Path.lstat
    calls = 0
    def changed(self, *args, **kwargs):
        nonlocal calls
        if self == target:
            calls += 1
            if calls == 2:
                self.write_bytes(b'changed')
        return original_lstat(self, *args, **kwargs)
    with monkeypatch.context() as context:
        context.setattr(Path, 'lstat', changed)
        with pytest.raises(MediaError):
            remove_verified_image(tmp_path, 1, 2, relative, details.sha256)
    assert target.read_bytes() == b'changed'


def test_cleanup_rejects_symlinked_post_directory(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / '2').write_bytes(png_bytes())
    root = tmp_path / 'media'
    root.mkdir()
    try:
        (root / '1').symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('symlink creation unavailable')
    with pytest.raises(MediaError):
        remove_verified_image(root, 1, 2, '1/2', '0' * 64)
    assert (outside / '2').exists()
