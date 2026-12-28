from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile
import local_ocr_assets as assets

class LocalOCRAssetsTests(TestCase):
    def test_opt_in_and_verified_restore_without_overwrite(self):
        with TemporaryDirectory() as d:
            root=Path(d); static=root/'static'; static.mkdir(); data=root/'data'; data.mkdir()
            self.assertFalse(assets.restore_local_ocr_assets(data,static))
            package=data/assets.PACKAGE_NAME
            with ZipFile(package,'w') as archive:
                for name in assets.FILES: archive.writestr(name,name)
            with patch.object(assets,'PACKAGE_SHA256',assets.package_digest(package)):
                self.assertTrue(assets.restore_local_ocr_assets(data,static))
                target=static/'local-ocr-preview'/'app.js'
                target.write_text('existing')
                self.assertTrue(assets.restore_local_ocr_assets(data,static))
                self.assertEqual(target.read_text(),'existing')
    def test_unverified_or_extra_file_never_extracted(self):
        with TemporaryDirectory() as d:
            root=Path(d); static=root/'static'; static.mkdir(); package=root/assets.PACKAGE_NAME
            with ZipFile(package,'w') as archive: archive.writestr('../outside','bad')
            with self.assertRaises(ValueError): assets.restore_local_ocr_assets(root,static)
            with patch.object(assets,'PACKAGE_SHA256',assets.package_digest(package)):
                with self.assertRaises(ValueError): assets.restore_local_ocr_assets(root,static)
            self.assertFalse((static/'local-ocr-preview').exists())
            self.assertFalse((root/'outside').exists())
