"""Restore the optional, verified local-only OCR package from persistent storage."""
from hashlib import sha256
from pathlib import Path
import shutil
import tempfile
from zipfile import ZipFile

PACKAGE_NAME = "MOVENTA-local-ocr-preview.zip"
PACKAGE_SHA256 = "26831ff6ed0a4b106a7585532f5dc12d767d4a1f601e3a445dff8c9ccd580007"
FILES = frozenset({"index.html", "app.js", "districts.json", "tesseract.js", "worker.min.js",
                   "tesseract-core-lstm.wasm.js", "eng.traineddata.gz", "rus.traineddata.gz",
                   "NOTICE.txt", "Tesseract.js-Core-LICENSE.txt", "Tesseract.js-LICENSE.txt",
                   "tessdata-best-LICENSE.txt", "tesseract.js.LICENSE.txt", "worker.min.js.LICENSE.txt"})


def package_digest(path):
    with Path(path).open("rb") as file:
        digest = sha256()
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def restore_local_ocr_assets(data_dir, static_dir):
    """Opt-in by package presence. Never fetch, read user records, or touch existing files."""
    archive = Path(data_dir) / PACKAGE_NAME
    static_dir = Path(static_dir)
    destination = static_dir / "local-ocr-preview"
    if not archive.is_file():
        return False
    if package_digest(archive) != PACKAGE_SHA256:
        raise ValueError("Unverified local OCR package")
    if destination.exists():
        return all((destination / name).is_file() for name in FILES)
    with ZipFile(archive) as source:
        infos = source.infolist()
        if len(infos) != len(FILES) or {i.filename for i in infos} != FILES:
            raise ValueError("Unexpected local OCR package contents")
        if sum(i.file_size for i in infos) > 40 * 1024 * 1024:
            raise ValueError("Local OCR package too large")
        with tempfile.TemporaryDirectory(prefix=".local-ocr-restore-", dir=static_dir) as temporary:
            stage = Path(temporary) / "assets"
            stage.mkdir()
            for info in infos:
                with source.open(info) as inp, (stage / info.filename).open("xb") as out:
                    shutil.copyfileobj(inp, out, length=1024 * 1024)
            if destination.exists():
                return False
            stage.rename(destination)
    return True
