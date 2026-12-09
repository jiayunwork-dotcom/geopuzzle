'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');

jest.mock('@sentry/webpack-plugin', () => ({
  sentryWebpackPlugin: jest.fn((options) => ({name: 'sentry-webpack-plugin-mock', options})),
}));

const {sentryWebpackPlugin} = require('@sentry/webpack-plugin');
const webpackConfigFactory = require('../../webpack.config.js');

const SENTRY_ENV_KEYS = ['SENTRY_AUTH_TOKEN', 'SENTRY_ORG', 'SENTRY_PROJECT', 'SENTRY_URL'];
let savedEnv;

beforeEach(() => {
  savedEnv = {};
  SENTRY_ENV_KEYS.forEach((key) => {
    savedEnv[key] = process.env[key];
    delete process.env[key];
  });
  sentryWebpackPlugin.mockClear();
});

afterEach(() => {
  SENTRY_ENV_KEYS.forEach((key) => {
    if (savedEnv[key] === undefined) {
      delete process.env[key];
    } else {
      process.env[key] = savedEnv[key];
    }
  });
});

describe('webpack production build configuration', () => {
  it('keeps the existing entries and output names', () => {
    const config = webpackConfigFactory({}, {mode: 'production'});
    expect(Object.keys(config.entry).sort()).toEqual(['games', 'index', 'profile', 'workshop']);
    expect(config.output.filename).toBe('[name].js');
    expect(config.output.sourceMapFilename).toBe('[name].map');
    expect(config.output.path).toBe(path.resolve(__dirname, '../../static/js'));
  });

  it('keeps full source maps with references for the Sentry upload flow', () => {
    const config = webpackConfigFactory({}, {mode: 'production'});
    // The build artifacts keep sourceMappingURL so the Sentry plugin can find
    // `[name].map`; deploystatic strips the references from public uploads.
    expect(config.devtool).toBe('source-map');
    expect(config.output.sourceMapFilename).toBe('[name].map');
    expect(config.plugins.some((plugin) => plugin.constructor.name === 'BuildManifestPlugin')).toBe(true);
  });

  it('uses source maps in development too', () => {
    const config = webpackConfigFactory({}, {mode: 'development'});
    expect(config.devtool).toBe('source-map');
  });

  it('does not enable or call the Sentry upload plugin when diagnostics are unconfigured', () => {
    const config = webpackConfigFactory({}, {mode: 'production'});
    expect(sentryWebpackPlugin).not.toHaveBeenCalled();
    expect(config.plugins.some((plugin) => plugin.name && plugin.name.includes('sentry'))).toBe(false);
  });

  it('enables the Sentry plugin with the complete environment configuration', () => {
    process.env.SENTRY_ORG = 'geogames';
    process.env.SENTRY_PROJECT = 'geopuzzle';
    process.env.SENTRY_AUTH_TOKEN = 'test-token';
    process.env.SENTRY_URL = 'http://127.0.0.1:19000';

    const config = webpackConfigFactory({}, {mode: 'production'});
    expect(sentryWebpackPlugin).toHaveBeenCalledTimes(1);
    const options = sentryWebpackPlugin.mock.calls[0][0];
    expect(options.org).toBe('geogames');
    expect(options.project).toBe('geopuzzle');
    expect(options.authToken).toBe('test-token');
    expect(options.url).toBe('http://127.0.0.1:19000');
    expect(typeof options.release).toBe('string');
    expect(options.release.length).toBeGreaterThan(0);
    // The build output directory with the maps remains the upload include.
    expect(options.include).toBe('./static/js/');
    // The Sentry plugin must be present in the webpack plugin list.
    expect(config.plugins.some((plugin) => plugin.name === 'sentry-webpack-plugin-mock')).toBe(true);
  });

  it('does not enable Sentry with only partial configuration', () => {
    process.env.SENTRY_AUTH_TOKEN = 'test-token';
    process.env.SENTRY_ORG = 'geogames';
    // SENTRY_PROJECT missing.
    webpackConfigFactory({}, {mode: 'production'});
    expect(sentryWebpackPlugin).not.toHaveBeenCalled();
  });

  it('does not upload to Sentry for development builds even with configuration', () => {
    process.env.SENTRY_ORG = 'geogames';
    process.env.SENTRY_PROJECT = 'geopuzzle';
    process.env.SENTRY_AUTH_TOKEN = 'test-token';
    webpackConfigFactory({}, {mode: 'development'});
    expect(sentryWebpackPlugin).not.toHaveBeenCalled();
  });
});

describe('BuildManifestPlugin', () => {
  it('records sha256 hashes of every emitted asset under js/ keys', () => {
    jest.spyOn(console, 'log').mockImplementation(() => {});
    const manifestPlugin = webpackConfigFactory.BuildManifestPlugin;
    expect(typeof manifestPlugin).toBe('function');

    const tempOutput = fs.mkdtempSync(path.join(os.tmpdir(), 'geopuzzle-manifest-'));
    const gamesContent = Buffer.from('mini games bundle');
    const mapContent = Buffer.from('{"version":3}');
    fs.writeFileSync(path.join(tempOutput, 'games.js'), gamesContent);
    fs.writeFileSync(path.join(tempOutput, 'games.map'), mapContent);

    const taps = {};
    const compiler = {
      hooks: {
        afterEmit: {
          tap: (name, callback) => {
            taps[name] = callback;
          },
        },
      },
    };
    const plugin = new manifestPlugin({release: 'abc123'});
    plugin.apply(compiler);

    const compilation = {
      outputOptions: {path: tempOutput},
      assets: {
        'games.js': {},
        'games.map': {},
      },
    };
    expect(typeof taps.GeoPuzzleBuildManifest).toBe('function');
    taps.GeoPuzzleBuildManifest(compilation);

    const manifest = JSON.parse(fs.readFileSync(path.join(tempOutput, 'build-manifest.json'), 'utf8'));
    expect(manifest.format).toBe(1);
    expect(manifest.release).toBe('abc123');
    expect(manifest.files['js/games.js']).toEqual({
      sha256: crypto.createHash('sha256').update(gamesContent).digest('hex'),
      bytes: gamesContent.length,
    });
    expect(manifest.files['js/games.map'].sha256).toBe(
      crypto.createHash('sha256').update(mapContent).digest('hex'),
    );

    fs.rmSync(tempOutput, {recursive: true, force: true});
    console.log.mockRestore();
  });
});
