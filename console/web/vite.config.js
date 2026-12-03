import { defineConfig } from 'vite';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const webRoot = fileURLToPath(new URL('.', import.meta.url));

function git(...args) {
  return execFileSync('git', args, { cwd: webRoot, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] });
}

function studioBuildManifest() {
  let revision;
  const inputs = ['.'];
  function cleanRevision() {
    try {
      if (!git('status', '--porcelain', '--untracked-files=all', '--', ...inputs)) {
        return git('rev-parse', 'HEAD').trim();
      }
    } catch {
      // A source export can still build a development UI without Git metadata.
    }
    return null;
  }
  const digest = (data) => createHash('sha256').update(data).digest('hex');
  return {
    name: 'studio-build-manifest',
    apply: 'build',
    enforce: 'post',
    configResolved(config) {
      const output = relative(webRoot, resolve(config.root, config.build.outDir));
      if (output && output !== '..' && !output.startsWith('../')) inputs.push(`:(exclude,literal)${output}`);
    },
    buildStart() {
      revision = cleanRevision();
    },
    generateBundle: {
      order: 'post',
      handler(_options, bundle) {
        const files = {};
        const studioRevision = revision && revision === cleanRevision() ? revision : null;
        if (studioRevision) {
          for (const path of git('ls-files', '-z', '--', 'public/').split('\0').filter(Boolean)) {
            files[path.slice('public/'.length)] = digest(readFileSync(resolve(webRoot, path)));
          }
          for (const [path, item] of Object.entries(bundle)) {
            files[path] = digest(item.type === 'chunk' ? item.code : item.source);
          }
        }
        this.emitFile({ type: 'asset', fileName: 'studio-build.json',
          source: JSON.stringify({ studio_revision: studioRevision, files }) });
      },
    },
  };
}

export default defineConfig({
  plugins: [studioBuildManifest()],
  build: {
    rollupOptions: {
      input: {
        index: fileURLToPath(new URL('./index.html', import.meta.url)),
        debug: fileURLToPath(new URL('./debug.html', import.meta.url)),
        save: fileURLToPath(new URL('./save.html', import.meta.url)),
      },
    },
  },
});
