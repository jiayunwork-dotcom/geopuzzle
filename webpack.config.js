'use strict';
const webpack = require('webpack');
const path = require('path');
const fs = require('fs');
const crypto = require('crypto');
const { sentryWebpackPlugin } = require("@sentry/webpack-plugin");
const { GitRevisionPlugin } = require('git-revision-webpack-plugin');
const gitRevisionPlugin = new GitRevisionPlugin();


/**
 * Records SHA-256 checksums of every asset emitted by this build into
 * `js/build-manifest.json`. The manifest is collected together with the
 * bundles so that `manage.py deploystatic` can prove that the files in the
 * collect directory belong to the build whose diagnostic artifacts
 * (source maps uploaded to Sentry) were produced.
 *
 * The manifest itself is an internal deployment artifact: deploystatic
 * never uploads it to the public bucket.
 */
class BuildManifestPlugin {
  constructor(options = {}) {
    this.release = options.release || null;
    this.manifestName = 'build-manifest.json';
  }

  apply(compiler) {
    compiler.hooks.afterEmit.tap('GeoPuzzleBuildManifest', (compilation) => {
      const outputPath = compilation.outputOptions.path;
      const files = {};

      for (const assetName of Object.keys(compilation.assets)) {
        if (assetName === this.manifestName) {
          continue;
        }
        const assetPath = path.join(outputPath, assetName);
        const content = fs.readFileSync(assetPath);
        const relativeName = assetName.split(path.sep).join('/');
        files[`js/${relativeName}`] = {
          sha256: crypto.createHash('sha256').update(content).digest('hex'),
          bytes: content.length,
        };
      }

      const manifest = {
        format: 1,
        release: this.release,
        files,
      };
      fs.writeFileSync(
        path.join(outputPath, this.manifestName),
        `${JSON.stringify(manifest, null, 2)}\n`,
        'utf8',
      );
      console.log(`[build-manifest] recorded ${Object.keys(files).length} build assets in js/${this.manifestName}`);
    });
  }
}

/**
 * Minimal parser for the INI-style `.sentryclirc` file so that a complete
 * Sentry configuration can be provided either through environment variables
 * (CI) or through the CLI config file (local builds).
 */
function readSentryClirc() {
  const clircPath = path.resolve(__dirname, '.sentryclirc');
  if (!fs.existsSync(clircPath)) {
    return {};
  }

  const config = {};
  let section = '';
  for (const rawLine of fs.readFileSync(clircPath, 'utf8').split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#') || line.startsWith(';')) {
      continue;
    }
    const sectionMatch = line.match(/^\[([^\]]+)\]$/);
    if (sectionMatch) {
      section = sectionMatch[1].trim();
      continue;
    }
    const equalsIndex = line.indexOf('=');
    if (equalsIndex === -1) {
      continue;
    }
    const key = line.slice(0, equalsIndex).trim();
    const value = line.slice(equalsIndex + 1).trim().replace(/^["']|["']$/g, '');
    if (section === 'auth' && key === 'token') {
      config.authToken = value;
    } else if (section === 'defaults') {
      if (key === 'org') {
        config.org = value;
      } else if (key === 'project') {
        config.project = value;
      } else if (key === 'url') {
        config.url = value;
      }
    }
  }
  return config;
}

/**
 * Sentry diagnostic upload is only enabled when the destination is fully
 * configured. Without credentials the build must succeed and must not talk
 * to Sentry at all.
 */
function getSentryUploadConfig() {
  const clirc = readSentryClirc();
  const authToken = process.env.SENTRY_AUTH_TOKEN || clirc.authToken || null;
  const org = process.env.SENTRY_ORG || clirc.org || null;
  const project = process.env.SENTRY_PROJECT || clirc.project || null;
  const url = process.env.SENTRY_URL || clirc.url || null;

  if (authToken && org && project) {
    return {authToken, org, project, url};
  }
  return null;
}


const webpackConfig = (env, argv) => {
  const isProduction = Boolean(argv && argv.mode === 'production') || process.env.NODE_ENV === 'production';
  // `webpack --mode production` is the production build even when NODE_ENV
  // is not exported in the shell; keep the DefinePlugin value consistent
  // with the mode so React is built for production.
  const NODE_ENV = process.env.NODE_ENV || (isProduction ? 'production' : 'development');
  let revision = process.env.GIT_REVISION || null;
  try {
    revision = gitRevisionPlugin.version() || revision;
  } catch (error) {
    // Building outside a git checkout (e.g. a source tarball): keep the
    // build manifest and Sentry release name usable from the environment.
    revision = revision || 'unknown';
  }

  let result = {
    context: __dirname + '/frontend',
    entry: {
      index: './index',
      games: './games',
      workshop: './workshop',
      profile: './profile',
    },
    output: {
      path: path.resolve(__dirname, 'static', 'js'),
      filename: "[name].js",
      sourceMapFilename: "[name].map",
    },
    resolve: {
      extensions: ['.js', '.jsx'],
    },
    watchOptions: {
      aggregateTimeout: 100
    },
    // Full source maps are emitted next to the bundles and the bundles keep
    // their `sourceMappingURL` reference while the build runs: the Sentry
    // plugin uses that reference to locate `[name].map` (the configured
    // sourceMapFilename) for diagnostic upload.  The public deploy boundary
    // (`manage.py deploystatic`) never uploads `.map` files and strips the
    // reference comments from the published JS/CSS copies.
    devtool: 'source-map',
    plugins: [
      new webpack.DefinePlugin({
        process: {
          env: {
            NODE_ENV: JSON.stringify(NODE_ENV)
          }
        }
      }),
      new BuildManifestPlugin({release: revision}),
    ],
      module: {
        rules: [{
          test: /\.jsx?$/,
            exclude: /node_modules/,
            use: ['babel-loader']
          }, {
            test: /\.css$/,
            exclude: /node_modules/,
            use: ['style-loader', 'css-loader']
        }]
      },
      optimization: {
        splitChunks: {
          cacheGroups: {
            commons: {
              test: /node_modules\/(?!html2canvas)/,
              chunks: 'initial',
              name: 'common',
              enforce: true,
            },
            components: {
              test: /components/,
              chunks: 'initial',
              name: 'components',
              enforce: true,
            },
          },
        },
      },
    };

    if (isProduction) {
      const sentryConfig = getSentryUploadConfig();
      if (sentryConfig) {
        result.plugins.push(
          sentryWebpackPlugin({
            release: revision,
            org: sentryConfig.org,
            project: sentryConfig.project,
            authToken: sentryConfig.authToken,
            ...(sentryConfig.url ? {url: sentryConfig.url} : {}),
            include: './static/js/',
            ignore: ['node_modules', 'webpack.config.js'],
            // The plugin's own usage telemetry is unrelated to source map
            // uploads and must not produce extra network traffic in CI.
            telemetry: false,
          })
        );
      } else {
        console.log('[webpack] Sentry diagnostic upload is not fully configured '
          + '(need SENTRY_AUTH_TOKEN, SENTRY_ORG and SENTRY_PROJECT or .sentryclirc); '
          + 'building source maps locally without uploading them.');
      }
    }

    return result;
};

module.exports = webpackConfig;
module.exports.BuildManifestPlugin = BuildManifestPlugin;
module.exports.getSentryUploadConfig = getSentryUploadConfig;
