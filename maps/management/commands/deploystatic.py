import hashlib
import json
import os
import re
import tempfile

import boto3
from django.conf import settings
from django.core.management import BaseCommand, CommandError


# Bundlers append the map reference as the final comment of the asset.  The
# patterns are anchored at end-of-file and only match genuine comments so
# that string literals inside minified libraries (which may contain the text
# `sourceMappingURL=...`) are never touched.
JS_SOURCE_MAP_TAIL_RE = re.compile(
    rb'\r?\n[ \t]*//[#@][ \t]*sourceMappingURL=[^\r\n]*\r?\n?$'
)
CSS_SOURCE_MAP_TAIL_RE = re.compile(
    rb'\r?\n?[ \t]*/\*[#@][ \t]*sourceMappingURL=.*?\*/[ \t]*\r?\n?$',
    re.DOTALL,
)

# Build integrity manifest produced by webpack.config.js.  It lives next to
# the bundles in the collect directory but is internal and is not published.
MANIFEST_REL = os.path.join('js', 'build-manifest.json')

# Standalone source maps are diagnostic artifacts for Sentry only.
MAP_SUFFIX = '.map'

TEXT_ASSET_EXTENSIONS = {'js', 'css'}


class Command(BaseCommand):
    EXTENSIONS = {
        'png': 'image/png',
        'svg': 'image/svg+xml',
        'gif': 'image/gif',
        'mp4': 'video/mp4',

        'css': 'text/css',
        'js': 'application/javascript',
        'map': 'text/plain',

        'txt': 'text/plain',
        'md': 'text/markdown',

        'woff': 'application/font-woff',
        'woff2': 'application/font-woff',
        'ttf': 'application/x-font-ttf',
        'otf': 'application/font-otf',
        'eot': 'application/vnd.ms-fontobject',
    }

    help = (
        'Upload collected static files to the public S3 bucket. '
        'Source maps and the build manifest are never uploaded; collected '
        'bundles are verified against js/build-manifest.json first.'
    )

    def load_manifest(self, static_path):
        manifest_path = os.path.join(static_path, MANIFEST_REL)
        if not os.path.isfile(manifest_path):
            return None
        with open(manifest_path, 'r', encoding='utf-8') as manifest_file:
            return json.load(manifest_file)

    def verify_manifest(self, static_path, manifest):
        """Verify every published build asset against the build manifest.

        Source maps are intentionally excluded from the gate: they are not
        public assets and stale maps left in the collect directory must not
        block a release as long as the published files match this build.
        The check runs before any storage write so a mismatched collect
        result fails with zero uploads.
        """
        files = manifest.get('files', {}) if isinstance(manifest, dict) else {}
        for relative_name, metadata in files.items():
            if relative_name.endswith(MAP_SUFFIX):
                continue

            asset_path = os.path.join(static_path, *relative_name.split('/'))
            if not os.path.isfile(asset_path):
                raise CommandError(
                    'Static asset {} is missing from the collect directory, '
                    'but js/build-manifest.json records it for this build. '
                    'Re-run collectstatic with the matching build.'.format(relative_name)
                )

            expected_digest = metadata.get('sha256') if isinstance(metadata, dict) else metadata
            actual_digest = self.sha256_file(asset_path)
            if actual_digest != expected_digest:
                raise CommandError(
                    'Integrity check failed for static asset {}: its SHA-256 '
                    'does not match js/build-manifest.json. The collected file '
                    'does not belong to the build that produced the Sentry '
                    'diagnostic artifacts; refusing to publish (no files were '
                    'uploaded).'.format(relative_name)
                )

    @staticmethod
    def sha256_file(path):
        digest = hashlib.sha256()
        with open(path, 'rb') as asset_file:
            for chunk in iter(lambda: asset_file.read(65536), b''):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def strip_source_map_reference(path, extension):
        """Return sanitized bytes for a JS/CSS asset, or None if unchanged."""
        with open(path, 'rb') as asset_file:
            content = asset_file.read()
        if extension == 'js':
            sanitized = JS_SOURCE_MAP_TAIL_RE.sub(b'', content)
        elif extension == 'css':
            sanitized = CSS_SOURCE_MAP_TAIL_RE.sub(b'', content)
        else:
            return None
        if sanitized == content:
            return None
        return sanitized

    def handle(self, *args, **kwargs):
        static_path = os.path.join(settings.BASE_DIR, settings.STATIC_ROOT)

        manifest = self.load_manifest(static_path)
        if manifest is not None:
            self.verify_manifest(static_path, manifest)
            print('Build manifest verified: all published build assets match this build.')
        else:
            print(
                'WARNING: {} not found in {}; skipping build integrity '
                'verification.'.format(MANIFEST_REL, static_path)
            )

        s3 = boto3.resource('s3')
        bucket = s3.Bucket('geo-puzzle')

        temporary_files = []
        try:
            for root, dirs, files in os.walk(static_path):
                for file in sorted(files):
                    path = os.path.join(root, file)
                    relative_name = os.path.relpath(path, static_path).replace(os.sep, '/')

                    if relative_name.endswith(MAP_SUFFIX):
                        print('SKIP {}: source map is diagnostic-only (Sentry), '
                              'never published'.format(relative_name))
                        continue

                    if relative_name == MANIFEST_REL.replace(os.sep, '/'):
                        print('SKIP {}: build integrity manifest is internal'.format(relative_name))
                        continue

                    extension = self.EXTENSIONS.get(file.split('.')[-1], '')
                    upload_path = path

                    if file.split('.')[-1] in TEXT_ASSET_EXTENSIONS:
                        sanitized = self.strip_source_map_reference(path, file.split('.')[-1])
                        if sanitized is not None:
                            descriptor, temporary_path = tempfile.mkstemp(
                                suffix='.{}.sanitized'.format(file.split('.')[-1]),
                                prefix='geopuzzle-static-',
                            )
                            with os.fdopen(descriptor, 'wb') as temporary_file:
                                temporary_file.write(sanitized)
                            temporary_files.append(temporary_path)
                            upload_path = temporary_path

                    key = 'static/static-{}{}'.format(
                        settings.GIT_REVISION,
                        path.replace(static_path, ''),
                    )
                    print('{} -> {} ({})'.format(path, key, extension))
                    bucket.upload_file(
                        upload_path,
                        key,
                        ExtraArgs={'ACL': 'public-read', 'ContentType': extension},
                    )
        finally:
            for temporary_path in temporary_files:
                try:
                    os.remove(temporary_path)
                except OSError:
                    pass
