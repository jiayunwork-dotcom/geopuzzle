"""Regression tests for `manage.py deploystatic`.

These tests exercise the public deployment contract:

* standalone ``*.map`` files (including leftovers from previous builds) are
  never uploaded;
* the build manifest binds the collected ``js/*.js`` files to the build that
  produced the Sentry diagnostic artifacts;
* a swapped ``js/games.js`` is reported by name, aborts the command with a
  non-zero exit (CommandError) and performs zero storage writes;
* restoring the matching script allows the release to proceed;
* published JS/CSS bytes never contain a ``sourceMappingURL`` reference.

The tests use a fake ``boto3.resource`` so they run without AWS credentials
or network access.  They can be executed either through Django's test runner
(``python manage.py test maps.tests.test_deploystatic``) or directly with
``python -m unittest maps.tests.test_deploystatic`` after installing Django
and boto3.
"""
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import boto3
import django
from django.conf import settings
from django.core.management.base import CommandError
from django.test import override_settings

from maps.management.commands.deploystatic import MANIFEST_REL, Command


REPO_ROOT = Path(__file__).resolve().parents[2]

if not settings.configured:
    settings.configure(
        DEBUG=False,
        SECRET_KEY='deploystatic-regression-test-secret',
        BASE_DIR=str(REPO_ROOT),
        STATIC_ROOT='collected_static',
        GIT_REVISION=None,
        INSTALLED_APPS=[],
        DATABASES={},
        USE_TZ=True,
    )
    django.setup()


def sha256_bytes(content):
    return hashlib.sha256(content).hexdigest()


class FakeBucket:
    """Records ``upload_file`` calls and captures the uploaded bytes."""

    def __init__(self):
        self.uploads = []

    def upload_file(self, path, key, ExtraArgs=None):
        with open(path, 'rb') as handle:
            content = handle.read()
        self.uploads.append({
            'path': path,
            'key': key,
            'extra_args': ExtraArgs or {},
            'content': content,
        })


class FakeS3Resource:
    def __init__(self):
        self.bucket = FakeBucket()
        self.bucket_names = []

    def Bucket(self, name):
        self.bucket_names.append(name)
        return self.bucket


class DeploystaticTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp_root = Path(tempfile.mkdtemp(prefix='geopuzzle-collect-'))
        self.js_dir = self.tmp_root / 'js'
        self.css_dir = self.tmp_root / 'css'
        self.js_dir.mkdir(parents=True)
        self.css_dir.mkdir(parents=True)

        self.games_original = (
            b'(()=>{"use strict";var games={caption:"I\'ll search the regions by"};})();\n'
            b'//# sourceMappingURL=games.map\n'
        )
        self.index_original = b'console.log("index");\n//# sourceMappingURL=index.map\n'
        self.common_original = b'var common=1;\n//# sourceMappingURL=common.map\n'
        self.components_original = b'var components=1;\n//# sourceMappingURL=components.map\n'
        self.base_css_original = (
            b'body{margin:0}\n/*# sourceMappingURL=base.css.map */\n'
        )

        self._write('js/games.js', self.games_original)
        self._write('js/index.js', self.index_original)
        self._write('js/common.js', self.common_original)
        self._write('js/components.js', self.components_original)
        self._write('css/base.css', self.base_css_original)
        # This build's maps (diagnostic artifacts for Sentry).
        self._write('js/games.map', b'{"version":3,"file":"games.js","sources":[],"mappings":""}')
        self._write('js/index.map', b'{"version":3,"file":"index.js","sources":[],"mappings":""}')
        # A standalone map left over from a previous, different build.
        self._write('js/old-game.map', b'{"version":3,"file":"old-game.js","sources":[],"mappings":""}')

        self.write_manifest()

    def tearDown(self):
        shutil.rmtree(self.tmp_root, ignore_errors=True)

    def _write(self, relative, content):
        path = self.tmp_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            content = content.encode('utf-8')
        path.write_bytes(content)
        return path

    def write_manifest(self, overrides=None):
        files = {}
        for relative in (
            'js/games.js', 'js/index.js', 'js/common.js', 'js/components.js',
            'js/games.map', 'js/index.map',
        ):
            content = (self.tmp_root / relative).read_bytes()
            files[relative] = {'sha256': sha256_bytes(content), 'bytes': len(content)}
        if overrides:
            files.update(overrides)
        manifest = {'format': 1, 'release': 'test-revision', 'files': files}
        self._write(MANIFEST_REL.replace(os.sep, '/'), json.dumps(manifest, indent=2))

    def run_command(self, revision='abc123', resource=None):
        resource = resource or FakeS3Resource()
        stdout = io.StringIO()
        with override_settings(
            BASE_DIR=str(self.tmp_root.parent),
            STATIC_ROOT=str(self.tmp_root),
            GIT_REVISION=revision,
        ), mock.patch.object(boto3, 'resource', return_value=resource) as resource_mock:
            with redirect_stdout(stdout):
                Command().handle()
        return resource, resource_mock, stdout.getvalue()

    def uploaded_keys(self, resource):
        return [upload['key'] for upload in resource.bucket.uploads]

    def test_publishes_public_assets_without_maps_or_manifest(self):
        resource, _, output = self.run_command()
        keys = self.uploaded_keys(resource)

        expected_keys = {
            'static/static-abc123/js/games.js',
            'static/static-abc123/js/index.js',
            'static/static-abc123/js/common.js',
            'static/static-abc123/js/components.js',
            'static/static-abc123/css/base.css',
        }
        self.assertTrue(expected_keys.issubset(set(keys)), 'missing keys: {}'.format(expected_keys - set(keys)))

        # Version prefix and bucket are unchanged.
        self.assertEqual(resource.bucket_names, ['geo-puzzle'])
        self.assertTrue(all(key.startswith('static/static-abc123/') for key in keys))

        # No standalone maps and no internal manifest are public objects.
        self.assertFalse(any(key.endswith('.map') for key in keys), keys)
        self.assertFalse(any(key.endswith('js/build-manifest.json') for key in keys), keys)
        self.assertIn('SKIP js/games.map', output)
        self.assertIn('SKIP js/old-game.map', output)
        self.assertIn('SKIP js/build-manifest.json', output)

        # Published scripts/styles carry no source map reference and no
        # inline map data.
        by_key = {upload['key']: upload for upload in resource.bucket.uploads}
        games_published = by_key['static/static-abc123/js/games.js']['content']
        self.assertNotIn(b'sourceMappingURL', games_published)
        self.assertIn(b'caption', games_published)
        base_css_published = by_key['static/static-abc123/css/base.css']['content']
        self.assertNotIn(b'sourceMappingURL', base_css_published)

        # Public-read ACL and content types are preserved.
        games_upload = by_key['static/static-abc123/js/games.js']
        self.assertEqual(games_upload['extra_args']['ACL'], 'public-read')
        self.assertEqual(games_upload['extra_args']['ContentType'], 'application/javascript')
        css_upload = by_key['static/static-abc123/css/base.css']
        self.assertEqual(css_upload['extra_args']['ContentType'], 'text/css')

    def test_swapped_games_script_fails_naming_asset_with_zero_writes(self):
        second_build_games = (
            b'(()=>{"use strict";var games={caption:"CHANGED english caption"};})();\n'
            b'//# sourceMappingURL=games.map\n'
        )
        self._write('js/games.js', second_build_games)

        resource = FakeS3Resource()
        stdout = io.StringIO()
        with override_settings(
            BASE_DIR=str(self.tmp_root.parent),
            STATIC_ROOT=str(self.tmp_root),
            GIT_REVISION='abc123',
        ), mock.patch.object(boto3, 'resource', return_value=resource) as resource_mock:
            with redirect_stdout(stdout):
                with self.assertRaises(CommandError) as context:
                    Command().handle()

        message = str(context.exception)
        self.assertIn('js/games.js', message)
        # Verification happens before any S3 client is created and before
        # any storage write.
        resource_mock.assert_not_called()
        self.assertEqual(resource.bucket.uploads, [])

    def test_restoring_matching_games_script_allows_republish(self):
        swapped = b'// second build games.js with different content\n'
        self._write('js/games.js', swapped)

        resource = FakeS3Resource()
        with override_settings(
            BASE_DIR=str(self.tmp_root.parent),
            STATIC_ROOT=str(self.tmp_root),
            GIT_REVISION='abc123',
        ), mock.patch.object(boto3, 'resource', return_value=resource):
            with redirect_stdout(io.StringIO()):
                with self.assertRaises(CommandError):
                    Command().handle()
        self.assertEqual(resource.bucket.uploads, [])

        # Restore the first build's script (the manifest still records it).
        self._write('js/games.js', self.games_original)
        resource_again, _, _ = self.run_command()
        keys = self.uploaded_keys(resource_again)
        self.assertIn('static/static-abc123/js/games.js', keys)
        games_upload = next(
            upload for upload in resource_again.bucket.uploads
            if upload['key'] == 'static/static-abc123/js/games.js'
        )
        self.assertNotIn(b'sourceMappingURL', games_upload['content'])
        self.assertIn(b"I'll search the regions by", games_upload['content'])

    def test_manifest_without_published_asset_entry_still_skips_maps(self):
        # A collect directory containing only stale maps plus the current
        # published files must publish successfully; maps are never uploaded.
        self._write('js/leftover-from-last-release.map', b'{}')
        resource, _, output = self.run_command()
        keys = self.uploaded_keys(resource)
        self.assertFalse(any(key.endswith('.map') for key in keys))
        self.assertIn('SKIP js/leftover-from-last-release.map', output)
        self.assertIn('static/static-abc123/js/index.js', keys)

    def test_sanitizer_only_strips_real_trailing_map_comments(self):
        # Minified dependencies may contain the text `sourceMappingURL=`
        # inside string literals (e.g. runtime map builders).  Those bytes
        # are code and must be preserved.
        library_like = (
            b'var t={sourceMap:1};'
            b't + "\\n/*# sourceMappingURL=data:application/json;base64,AAAA*/" + " */");'
            b'var end=1;'
        )
        vendor_path = self._write('js/vendor.js', library_like)
        self.assertIsNone(Command.strip_source_map_reference(str(vendor_path), 'js'))

        trailed_js = b'var x=1;\n//# sourceMappingURL=vendor.js.map\n'
        js_path = self._write('js/vendor2.js', trailed_js)
        cleaned_js = Command.strip_source_map_reference(str(js_path), 'js')
        self.assertNotIn(b'sourceMappingURL', cleaned_js)
        self.assertEqual(cleaned_js, b'var x=1;')

        trailed_css = b'body{color:red}\n/*# sourceMappingURL=base.css.map */\n'
        css_path = self._write('css/x.css', trailed_css)
        cleaned_css = Command.strip_source_map_reference(str(css_path), 'css')
        self.assertNotIn(b'sourceMappingURL', cleaned_css)
        self.assertEqual(cleaned_css, b'body{color:red}')

    def test_missing_manifest_falls_back_to_safe_publish(self):
        os.remove(str(self.tmp_root / MANIFEST_REL))
        resource, _, output = self.run_command()
        keys = self.uploaded_keys(resource)
        self.assertIn('static/static-abc123/js/games.js', keys)
        self.assertFalse(any(key.endswith('.map') for key in keys))
        self.assertIn('build-manifest.json not found', output)
        games_upload = next(
            upload for upload in resource.bucket.uploads
            if upload['key'] == 'static/static-abc123/js/games.js'
        )
        self.assertNotIn(b'sourceMappingURL', games_upload['content'])


if __name__ == '__main__':
    unittest.main()
