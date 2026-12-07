"""Validate and atomically store photographs beneath a trusted media volume."""
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import re
import stat
import tempfile
import warnings

from PIL import Image, UnidentifiedImageError

MAX_IMAGE_BYTES = 30 * 1024 * 1024
FORMATS = {'JPEG': 'image/jpeg', 'PNG': 'image/png', 'WEBP': 'image/webp', 'GIF': 'image/gif'}


class MediaError(ValueError):
    pass


class PhotoAccessError(MediaError):
    def __init__(self, status):
        if status not in ('auth_required', 'access_restricted'):
            raise ValueError('invalid access status')
        self.status = status
        self.downloaded = 0
        self.failed = 0
        super().__init__('VK photo access requires operator')


@dataclass(frozen=True)
class ImageDetails:
    size: int
    sha256: str
    content_type: str


def inspect_image(body, content_type, content_length=None):
    if not isinstance(body, bytes) or not 0 < len(body) <= MAX_IMAGE_BYTES:
        raise MediaError('image size invalid')
    if content_length is not None and content_length != len(body):
        raise MediaError('incomplete image response')
    mime = content_type.split(';', 1)[0].strip().lower()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(BytesIO(body)) as image:
                expected = FORMATS.get(image.format)
                image.verify()
            with Image.open(BytesIO(body)) as image:
                image.load()
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError,
            Image.DecompressionBombWarning) as exc:
        raise MediaError('invalid image') from exc
    if not expected or mime != expected:
        raise MediaError('unexpected image content type')
    return ImageDetails(len(body), sha256(body).hexdigest(), expected)


def media_path(root, post_id, media_id):
    if type(post_id) is not int or type(media_id) is not int or min(post_id, media_id) <= 0:
        raise MediaError('invalid database identity')
    root = Path(root)
    if root.is_symlink():
        raise MediaError('media root is a symlink')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = root.resolve(strict=True)
    directory = root / str(post_id)
    if directory.is_symlink():
        raise MediaError('media directory is a symlink')
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.resolve(strict=True).parent != root:
        raise MediaError('media directory escapes root')
    destination = directory / str(media_id)
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise MediaError('invalid destination')
    return root, destination


def store_image(root, post_id, media_id, body, details):
    if inspect_image(body, details.content_type, details.size) != details:
        raise MediaError('image does not match expected metadata')
    root, destination = media_path(root, post_id, media_id)
    if destination.exists():
        if destination.read_bytes() != body:
            raise MediaError('existing file differs; manual review required')
        return destination.relative_to(root).as_posix()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.photo-', delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        # The directory belongs to the service; recheck before replacement.
        if destination.is_symlink() or destination.exists():
            raise MediaError('destination changed during download')
        os.replace(temporary, destination)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return destination.relative_to(root).as_posix()


def remove_verified_image(root, post_id, media_id, relative_path, expected_sha256):
    """Remove a matching file under an exclusively controlled media directory.

    The caller must prevent *all* concurrent modification of the directory and
    its files, and journal the result separately. A missing file is reported as
    'missing', not as proof that an earlier deletion succeeded. This primitive
    does not establish that a transfer was verified or that deletion is due.
    """
    if (type(post_id) is not int or type(media_id) is not int or min(post_id, media_id) <= 0
            or relative_path != f'{post_id}/{media_id}'
            or not isinstance(expected_sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', expected_sha256)):
        raise MediaError('invalid cleanup identity or checksum')
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise MediaError('invalid media root')
    root = root.resolve(strict=True)
    directory = root / str(post_id)
    if directory.is_symlink() or not directory.is_dir() or directory.resolve(strict=True).parent != root:
        raise MediaError('invalid media directory')
    path = directory / str(media_id)
    try:
        original = path.lstat()
    except FileNotFoundError:
        return 'missing'
    if not stat.S_ISREG(original.st_mode) or original.st_nlink != 1:
        raise MediaError('invalid media file')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
    try:
        fd = os.open(path, flags)
        with os.fdopen(fd, 'rb') as file:
            opened = os.fstat(file.fileno())
            if (opened.st_dev, opened.st_ino) != (original.st_dev, original.st_ino):
                raise MediaError('media file changed')
            digest = sha256()
            for block in iter(lambda: file.read(1024 * 1024), b''):
                digest.update(block)
            after = os.fstat(file.fileno())
        current = path.lstat()
        identity = lambda value: (value.st_dev, value.st_ino, value.st_mode, value.st_nlink,
                                  value.st_size, value.st_mtime_ns, value.st_ctime_ns)
        if (identity(original) != identity(opened) or identity(opened) != identity(after)
                or identity(after) != identity(current) or digest.hexdigest() != expected_sha256
                or directory.is_symlink() or directory.resolve(strict=True).parent != root):
            raise MediaError('media file changed or checksum mismatch')
        path.unlink()
    except FileNotFoundError:
        raise MediaError('media file disappeared during cleanup') from None
    return 'removed'
