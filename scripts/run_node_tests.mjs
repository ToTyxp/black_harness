import { globSync } from 'node:fs';
import { resolve } from 'node:path';
import { run } from 'node:test';
import { spec } from 'node:test/reporters';

const pattern = 'bbx-observer/tests/*.test.mjs';
const files = globSync(pattern).sort().map(file => resolve(file));
const controller = new AbortController();

function zeroTests(file) {
  console.error(`${file}: no executed leaf tests`);
  process.exitCode = 65;
  controller.abort();
}

if (!files.length) {
  zeroTests(pattern);
} else {
  // IDs are local to each child process. Imported tests belong to the entry file.
  const counts = new Map(files.map(file => [file, { parents: new Set(), leaves: 0 }]));
  // An inherited child marker makes node:test skip the entire run.
  delete process.env.NODE_TEST_CONTEXT;
  const tests = run({ files, isolation: 'process', concurrency: true, signal: controller.signal });
  tests.on('test:enqueue', ({ entryFile, parentId }) => {
    if (entryFile) counts.get(entryFile).parents.add(parentId);
  });
  tests.on('test:complete', ({ entryFile, file, testId, details, skip, todo }) => {
    // The runner also completes a synthetic file test, even for an empty file.
    if (!entryFile) {
      if (!controller.signal.aborted && !counts.get(file).leaves) zeroTests(file);
      return;
    }
    const count = counts.get(entryFile);
    if (details.type === 'test' && skip === undefined && todo === undefined && !count.parents.has(testId)) {
      count.leaves++;
    }
  });
  tests.once('end', () => {
    if (controller.signal.aborted) return;
    for (const [file, count] of counts) {
      if (!count.leaves) return zeroTests(file);
    }
  });
  tests.on('test:summary', ({ success }) => {
    if (!success) process.exitCode ||= 1;
  });
  tests.compose(spec).pipe(process.stdout);
}
