import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, mkdirSync, rmSync, symlinkSync, linkSync, realpathSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { execFileSync } from 'node:child_process';

const modulePath = '../../plugins/edc/hooks/lib/review-findings.mjs';
const record = () => ({ id: 'F1', title: 'preserve zero', severity: 'medium', primaryLocation: { path: 'a.js', startLine: 1, endLine: 1 }, relatedLocations: [{ path: 'b.js', startLine: 1, endLine: 2 }], description: 'zero becomes the default', impact: 'extra attempts occur', recommendation: 'default only absent values', verification: { evidence: ['source and consumer read'], limitations: ['not executed'] } });
const block = (findings = [record()], status = 'complete') => '\n```edc-findings-v1\n' + JSON.stringify({ schemaVersion: 1, status, findings, limitations: status === 'complete' ? [] : ['coverage incomplete'] }) + '\n```\n';
function fixture(sources = { 'a.js': 'one\ntwo\n', 'b.js': 'three\nfour\n' }) {
  const root = realpathSync(mkdtempSync(join(tmpdir(), 'edc-findings-')));
  const git = (...args) => execFileSync('git', args, { cwd: root, encoding: 'utf8', env: { ...process.env, GIT_CONFIG_GLOBAL: '/dev/null', GIT_CONFIG_SYSTEM: '/dev/null' } }).trim();
  git('init', '-q'); git('config', 'user.name', 'Test'); git('config', 'user.email', 'test@example.com');
  for (const [path, contents] of Object.entries(sources)) { mkdirSync(dirname(join(root, path)), { recursive: true }); writeFileSync(join(root, path), contents); }
  symlinkSync('a.js', join(root, 'link.js'));
  git('add', '.'); git('-c', 'commit.gpgsign=false', 'commit', '-qm', 'candidate');
  const candidate = git('rev-parse', 'HEAD');
  const reports = join(root, '.git', 'reports'); mkdirSync(reports);
  const report = join(reports, 'module.md'); writeFileSync(report, '# Any human format\n' + block());
  return { root, candidate, reports, report, close: () => rmSync(root, { recursive: true, force: true }) };
}
test('structured records validate against immutable source, preserve related locations and namespace local IDs', async () => {
  const { readSourceReport } = await import(modulePath); const f = fixture();
  try {
    writeFileSync(join(f.root, 'b.js'), 'working tree poison');
    const parsed = readSourceReport({ path: f.report, root: f.reports, phase: 'security', namespace: 'module' }, f.root, f.candidate);
    assert.equal(parsed.findings[0].id, 'security:module:F1');
    assert.equal(parsed.findings[0].relatedLocations[0].endLine, 2);
    assert.match(parsed.provenance.sha256, /^[a-f0-9]{64}$/);
    for (const namespace of [undefined, 12, true, null]) {
      assert.throws(() => readSourceReport({ path: f.report, root: f.reports, phase: 'security', namespace }, f.root, f.candidate), /namespace/);
    }
  } finally { f.close(); }
});
test('strict blocks reject malformed/missing records, duplicates, false empty success, paths and ranges', async () => {
  const { readSourceReport } = await import(modulePath); const f = fixture();
  try {
    const invalid = ['No findings', block() + block(), '```edc-findings-v1\n{}\n```', block([record(), record()])];
    for (const mutate of [
      x => { x.primaryLocation.startLine = true; }, x => { x.extra = 'unknown'; },
      x => { x.description = ''; }, x => { x.severity = 'unknown'; },
      // Location shape is schema: types and keys stay report-level failures.
      x => { x.primaryLocation.path = 12; }, x => { x.primaryLocation.endLine = 1.5; },
      x => { delete x.relatedLocations[0].endLine; }, x => { x.relatedLocations[0].extra = 1; },
      x => { x.relatedLocations = {}; }, x => { x.verification.evidence = []; },
      x => { x.id = 'bad id'; },
    ]) { const r = record(); mutate(r); invalid.push(block([r])); }
    for (const value of invalid) {
      writeFileSync(f.report, value);
      assert.throws(() => readSourceReport({ path: f.report, root: f.reports, phase: 'security', namespace: 'module' }, f.root, f.candidate));
    }
    writeFileSync(f.report, block([], 'unavailable'));
    assert.equal(readSourceReport({ path: f.report, root: f.reports, phase: 'security', namespace: 'module' }, f.root, f.candidate).status, 'unavailable');
    writeFileSync(f.report, block([]));
    assert.equal(readSourceReport({ path: f.report, root: f.reports, phase: 'security', namespace: 'module' }, f.root, f.candidate).findings.length, 0);
    assert.throws(() => readSourceReport({ path: f.report, root: f.reports, phase: 'security', namespace: 'module' }, f.root, 'HEAD'));
  } finally { f.close(); }
});
test('unanchored locations reject one record or drop one related location with structured diagnostics', async () => {
  const { readSourceReport } = await import(modulePath); const f = fixture();
  try {
    const read = () => readSourceReport({ path: f.report, root: f.reports, phase: 'security', namespace: 'module' }, f.root, f.candidate);
    const cases = [
      [x => { x.primaryLocation.path = '../a.js'; }, 'primaryLocation', /unsafe relative source path/],
      [x => { x.primaryLocation.path = '/a.js'; }, 'primaryLocation', /unsafe relative source path/],
      [x => { x.primaryLocation.path = 'link.js'; }, 'primaryLocation', /not a regular candidate blob/],
      [x => { x.primaryLocation.path = 'missing.js'; }, 'primaryLocation', /not a regular candidate blob/],
      [x => { x.primaryLocation.endLine = 3; }, 'primaryLocation', /outside immutable candidate.*a\.js:1-3.*2 lines/],
      [x => { x.primaryLocation.startLine = 0; }, 'primaryLocation', /invalid source line range: a\.js:0-1/],
      [x => { x.primaryLocation.startLine = 2; x.primaryLocation.endLine = 1; }, 'primaryLocation', /invalid source line range: a\.js:2-1/],
      [x => { x.relatedLocations[0].endLine = 3; }, 'relatedLocations[0]', /outside immutable candidate.*b\.js:1-3.*2 lines/],
      [x => { x.relatedLocations[0].path = 'link.js'; }, 'relatedLocations[0]', /not a regular candidate blob/],
    ];
    for (const [mutate, field, message] of cases) {
      const bad = { ...record(), id: 'F2' }; mutate(bad);
      const valid = record();
      writeFileSync(f.report, block([valid, bad]));
      const parsed = read();
      assert.equal(parsed.status, 'complete');
      assert.equal(parsed.findings[0].id, 'security:module:F1');
      assert.deepEqual(parsed.findings[0].relatedLocations, valid.relatedLocations);
      assert.deepEqual(parsed.records.map(x => x.id), ['security:module:F1', 'security:module:F2'], 'declared records remain comparable');
      assert.equal(parsed.diagnostics.length, 1, field);
      const [diagnostic] = parsed.diagnostics;
      assert.equal(diagnostic.findingId, 'security:module:F2');
      assert.equal(diagnostic.field, field);
      assert.match(diagnostic.message, message);
      if (field === 'primaryLocation') {
        assert.equal(diagnostic.code, 'finding-rejected');
        assert.deepEqual(diagnostic.location, bad.primaryLocation);
        assert.deepEqual(parsed.findings.map(x => x.id), ['security:module:F1'], 'no clamped or fabricated primary anchor');
      } else {
        assert.equal(diagnostic.code, 'related-location-dropped');
        assert.deepEqual(diagnostic.location, bad.relatedLocations[0]);
        assert.deepEqual(parsed.findings.map(x => x.id), ['security:module:F1', 'security:module:F2']);
        assert.deepEqual(parsed.findings[1].relatedLocations, [], 'invalid related location is dropped, never clamped');
        assert.deepEqual({ ...parsed.findings[1], relatedLocations: bad.relatedLocations, id: 'F2' }, bad, 'other fields are unchanged');
      }
    }
    // A rejected record still occupies its ID; duplicates remain report-level failures.
    const bad = record(); bad.primaryLocation.path = 'missing.js';
    writeFileSync(f.report, block([record(), bad]));
    assert.throws(read, /duplicate\/conflicting finding IDs/);
  } finally { f.close(); }
});

// Invented reproduction of the bindery-63 shape: one low-severity quality record
// cites a related range one line past the end of a 184-line candidate file.
function binderyShape() {
  const lines = n => Array.from({ length: n }, (_, i) => `const line${i + 1} = ${i + 1};`).join('\n') + '\n';
  const f = fixture({ 'ext/src/setup.ts': lines(184), 'ext/src/panel.ts': lines(40), 'a.js': 'one\ntwo\n', 'b.js': 'three\nfour\n' });
  const at = (path, startLine, endLine) => ({ path, startLine, endLine });
  const records = [
    { ...record(), id: 'quality:direct-source:F1', severity: 'medium', primaryLocation: at('ext/src/panel.ts', 3, 9), relatedLocations: [] },
    { ...record(), id: 'quality:direct-source:F2', severity: 'medium', primaryLocation: at('ext/src/setup.ts', 10, 20), relatedLocations: [at('ext/src/panel.ts', 1, 2)] },
    { ...record(), id: 'quality:direct-source:F3', severity: 'low', primaryLocation: at('ext/src/setup.ts', 40, 60), relatedLocations: [at('ext/src/setup.ts', 100, 185), at('ext/src/panel.ts', 30, 40)] },
    { ...record(), id: 'quality:direct-source:F4', severity: 'low', primaryLocation: at('ext/src/setup.ts', 184, 184), relatedLocations: [] },
  ];
  const registry = join(f.reports, 'registry'); mkdirSync(registry);
  const synthesis = join(f.reports, 'issues.md'), complexity = join(f.reports, 'complexity.md');
  writeFileSync(complexity, 'see quality:direct-source:F1 through F4\n');
  const write = (sourceRecords, synthesisRecords = sourceRecords) => {
    writeFileSync(synthesis, '# issues\n' + block(synthesisRecords));
    for (const phase of ['security', 'delivery', 'quality']) {
      const path = join(f.reports, `${phase}.md`);
      writeFileSync(path, '# human report\n' + block(phase === 'quality' ? sourceRecords : []));
      const namespace = phase === 'quality' ? 'direct-source' : 'main';
      writeFileSync(join(registry, `${phase}.json`), JSON.stringify({ root: f.reports, sources: [{ phase, namespace, path, root: f.reports }], synthesis, complexity }));
    }
  };
  const phaseResults = ['security', 'delivery', 'quality'].map(phase => ({ phase, status: 'success', exitCode: 0, childExitCode: 0 }));
  return { f, records, write, registry, phaseResults };
}

test('bindery shape: one out-of-range related location no longer voids the quality phase', async () => {
  const { collectFindings } = await import(modulePath);
  const { f, records, write, registry, phaseResults } = binderyShape();
  try {
    const collect = () => collectFindings({ repo: f.root, commit: f.candidate, base: f.candidate, kind: 'committed', registry, phaseResults });
    write(records);
    const result = collect();
    assert.deepEqual(result.errors, []);
    assert.equal(result.status, 'success-with-warning');
    assert.deepEqual(result.findings.map(x => x.id), records.map(x => x.id), 'all four quality records survive');
    const f3 = result.findings.find(x => x.id === 'quality:direct-source:F3');
    assert.deepEqual(f3.relatedLocations, [{ path: 'ext/src/panel.ts', startLine: 30, endLine: 40 }]);
    assert.equal(result.warnings.length, 1, 'synthesis re-validation does not duplicate source diagnostics');
    const [warning] = result.warnings;
    assert.equal(warning.phase, 'quality'); assert.equal(warning.namespace, 'direct-source');
    assert.equal(warning.path, result.reports.find(r => r.namespace === 'direct-source').path);
    assert.equal(warning.code, 'related-location-dropped');
    assert.equal(warning.findingId, 'quality:direct-source:F3');
    assert.equal(warning.field, 'relatedLocations[0]');
    assert.deepEqual(warning.location, { path: 'ext/src/setup.ts', startLine: 100, endLine: 185 });
    assert.match(warning.message, /ext\/src\/setup\.ts:100-185.*184 lines/);

    // An invalid primary location rejects only that record.
    const rejected = structuredClone(records); rejected[1].primaryLocation.endLine = 999;
    write(rejected);
    const partial = collect();
    assert.deepEqual(partial.errors, []);
    assert.equal(partial.status, 'success-with-warning');
    assert.deepEqual(partial.findings.map(x => x.id), ['quality:direct-source:F1', 'quality:direct-source:F3', 'quality:direct-source:F4']);
    assert.deepEqual(partial.warnings.map(w => [w.code, w.findingId]), [['finding-rejected', 'quality:direct-source:F2'], ['related-location-dropped', 'quality:direct-source:F3']]);

    // Synthesis must still copy declared records unchanged: clamping or omitting fails.
    const clamped = structuredClone(records); clamped[2].relatedLocations[0].endLine = 184;
    write(records, clamped);
    assert.match(collect().errors[0].message, /synthesis lost, changed, or duplicated/);
    write(rejected, rejected.filter(x => x.id !== 'quality:direct-source:F2'));
    assert.match(collect().errors[0].message, /synthesis lost, changed, or duplicated/);
    // Genuinely malformed reports still fail as a whole.
    const malformed = structuredClone(records); malformed[2].relatedLocations[0].endLine = '185';
    write(malformed);
    const failed = collect();
    assert.equal(failed.status, 'failed');
    assert.ok(failed.errors.some(e => e.path && /startLine\/endLine must be safe integers/.test(e.message)));
    assert.deepEqual(failed.warnings, []);
  } finally { f.close(); }
});

test('impossible ranges reject before reading the blob, so an oversized blob cannot void valid siblings', async () => {
  const { readSourceReport } = await import(modulePath);
  // Generated at test time: larger than the 32 MiB git output buffer.
  const large = 'x'.repeat(1023) + '\n';
  const f = fixture({ 'a.js': 'one\ntwo\n', 'b.js': 'three\nfour\n', 'large.txt': large.repeat(33 * 1024) });
  try {
    const read = () => readSourceReport({ path: f.report, root: f.reports, phase: 'delivery', namespace: 'main' }, f.root, f.candidate);
    for (const [startLine, endLine] of [[2, 1], [0, 1], [-3, -1]]) {
      const bad = { ...record(), id: 'F2', primaryLocation: { path: 'large.txt', startLine, endLine } };
      const related = { ...record(), id: 'F3', relatedLocations: [{ path: 'large.txt', startLine, endLine }] };
      writeFileSync(f.report, block([record(), bad, related]));
      const parsed = read();
      assert.deepEqual(parsed.findings.map(x => [x.id, x.relatedLocations.length]), [['delivery:main:F1', 1], ['delivery:main:F3', 0]]);
      assert.deepEqual(parsed.diagnostics.map(d => [d.code, d.findingId]), [['finding-rejected', 'delivery:main:F2'], ['related-location-dropped', 'delivery:main:F3']]);
      for (const d of parsed.diagnostics) assert.match(d.message, new RegExp(`invalid source line range: large\\.txt:${startLine}-${endLine}`));
    }
  } finally { f.close(); }
});

test('candidate anchor lookup ignores caller global pathspec settings', async () => {
  const { readSourceReport } = await import(modulePath);
  const f = fixture({ 'a.js': 'one\ntwo\n', 'b.js': 'three\nfour\n', '[x].js': 'one\n', '*.js': 'one\n' });
  const settings = ['GIT_LITERAL_PATHSPECS', 'GIT_GLOB_PATHSPECS', 'GIT_NOGLOB_PATHSPECS', 'GIT_ICASE_PATHSPECS'];
  const saved = Object.fromEntries(settings.map(name => [name, process.env[name]]));
  try {
    const glob = { ...record(), id: 'F2', primaryLocation: { path: '[x].js', startLine: 1, endLine: 1 }, relatedLocations: [{ path: '*.js', startLine: 1, endLine: 1 }] };
    const wrongCase = { ...record(), id: 'F3', primaryLocation: { path: 'A.js', startLine: 1, endLine: 1 }, relatedLocations: [] };
    writeFileSync(f.report, block([record(), glob, wrongCase]));
    for (const name of [null, ...settings]) {
      for (const other of settings) delete process.env[other];
      if (name) process.env[name] = '1';
      const parsed = readSourceReport({ path: f.report, root: f.reports, phase: 'security', namespace: 'module' }, f.root, f.candidate);
      assert.deepEqual(parsed.findings.map(x => [x.id, x.relatedLocations.length]), [['security:module:F1', 1], ['security:module:F2', 1]], String(name));
      assert.deepEqual(parsed.diagnostics.map(d => [d.code, d.findingId]), [['finding-rejected', 'security:module:F3']], String(name));
    }
  } finally {
    for (const name of settings) { if (saved[name] === undefined) delete process.env[name]; else process.env[name] = saved[name]; }
    f.close();
  }
});

test('duplicate JSON keys cannot hide records behind an empty successful array', async () => {
  const { parseBlock } = await import(modulePath);
  assert.throws(() => parseBlock(block().replace('"findings":[', '"findings":[],"findings":[')), /duplicate JSON key/);
});

test('collector requires every source, namespaces local IDs, and preserves partial phase results', async () => {
  const { collectFindings } = await import(modulePath); const f = fixture();
  try {
    const registry = join(f.reports, 'registry'); mkdirSync(registry);
    const source = (phase, namespace, content = block()) => {
      const path = join(f.reports, `${phase}-${namespace}.md`); writeFileSync(path, content);
      return { phase, namespace, path, root: f.reports };
    };
    const security = [source('security', 'one'), source('security', 'two'), { ...source('security', 'account', '# explicitly excluded by policy'), accountOnly: true }];
    const delivery = [source('delivery', 'main', block([], 'unavailable'))];
    const quality = [source('quality', 'mapping', block([{ ...record(), id: 'quality:mapping:F1' }]))];
    const synthesis = join(f.reports, 'issues.md'), complexity = join(f.reports, 'complexity.md');
    writeFileSync(synthesis, block([{ ...record(), id: 'quality:mapping:F1' }]));
    writeFileSync(complexity, '# quality summary\nsee quality:mapping:F1\n');
    for (const [phase, sources] of [['security', security], ['delivery', delivery], ['quality', quality]]) {
      writeFileSync(join(registry, `${phase}.json`), JSON.stringify({ root: f.reports, sources, synthesis, complexity }));
    }
    const phaseResults = ['security', 'delivery', 'quality'].map(phase => ({ phase, status: 'success', exitCode: 0, childExitCode: 0 }));
    const collect = () => collectFindings({ repo: f.root, commit: f.candidate, base: f.candidate, kind: 'committed', registry, phaseResults });
    const result = collect();
    assert.equal(result.status, 'success-with-warning');
    assert.deepEqual(result.findings.map(x => x.id), ['security:one:F1', 'security:two:F1', 'quality:mapping:F1']);
    assert.equal(result.reports.find(r => r.namespace === 'account').status, 'account-only');
    writeFileSync(security[1].path, '# missing structured block');
    let partial = collect();
    assert.equal(partial.status, 'failed'); assert.equal(partial.findings.length, 2);
    assert.equal(partial.phases.length, 3); assert.match(partial.errors[0].message, /exactly one/);
    writeFileSync(security[1].path, block());
    writeFileSync(synthesis, block([]));
    assert.match(collect().errors[0].message, /synthesis lost/);
    writeFileSync(synthesis, block([{ ...record(), id: 'quality:mapping:F1' }]));
    writeFileSync(complexity, block([]));
    assert.match(collect().errors[0].message, /complexity must reference/);
    writeFileSync(complexity, 'human summary only');
    phaseResults[0] = { phase: 'security', status: 'failed', exitCode: 1, childExitCode: 1 };
    partial = collect(); assert.equal(partial.status, 'failed'); assert.equal(partial.findings.length, 3);
  } finally { f.close(); }
});

test('collector preserves authored input/output contracts, grouped callers and conditional consequences', async () => {
  const { collectFindings } = await import(modulePath);
  const detail = JSON.parse(readFileSync(new URL('../fixtures/structured-findings/contract-detail.json', import.meta.url), 'utf8'));
  const f = fixture(detail.sources);
  try {
    const registry = join(f.reports, 'registry'); mkdirSync(registry);
    const records = detail.findings.map(finding => ({ ...finding, id: `quality:contracts:${finding.id}` }));
    const synthesis = join(f.reports, 'issues.md'), complexity = join(f.reports, 'complexity.md');
    writeFileSync(synthesis, block(records));
    writeFileSync(complexity, 'see quality:contracts:F1 and quality:contracts:F2');
    for (const phase of ['security', 'delivery', 'quality']) {
      const path = join(f.reports, `${phase}.md`);
      writeFileSync(path, '# human summary may be shorter\n' + block(phase === 'quality' ? records : []));
      writeFileSync(join(registry, `${phase}.json`), JSON.stringify({ root: f.reports,
        sources: [{ phase, namespace: 'contracts', path, root: f.reports }], synthesis, complexity }));
    }
    const phaseResults = ['security', 'delivery', 'quality'].map(phase => ({ phase, status: 'success', exitCode: 0, childExitCode: 0 }));
    const collect = () => collectFindings({ repo: f.root, commit: f.candidate, base: f.candidate, kind: 'committed', registry, phaseResults });
    const result = collect();
    assert.equal(result.status, 'success');
    assert.deepEqual(result.findings.map(({ phase, report, ...finding }) => finding), records);
    const shortened = structuredClone(records);
    shortened[1].impact = 'formatting fails';
    writeFileSync(synthesis, block(shortened));
    assert.equal(collect().status, 'failed', 'synthesis cannot discard the conditional consequence');
    assert.match(collect().errors[0].message, /synthesis lost, changed, or duplicated/);
  } finally { f.close(); }
});

test('destination identity supports aliases and ordinary absent suffixes but rejects parent traversal', async () => {
  const { checkOutputPath } = await import(modulePath); const f = fixture();
  try {
    mkdirSync(join(f.root, 'target/deep'), { recursive: true });
    symlinkSync('target/deep', join(f.root, 'alias'));
    const output = join(f.root, 'target/findings.json');
    for (const reserved of [f.root + '/alias/../missing/../findings.json', '../elsewhere.json', f.root + '/missing/../alias/../findings.json']) {
      assert.throws(() => checkOutputPath(output, [reserved]), /unsupported reserved coordinator output path.*parent-directory/);
      // Raw reserved-path validation precedes even the findings parent's lookup.
      assert.throws(() => checkOutputPath(join(f.root, 'absent/findings.json'), [reserved]), /unsupported reserved coordinator output path.*parent-directory/);
    }
    assert.equal(checkOutputPath(output, [f.root + '/alias/missing/other.json']), output);
    assert.equal(checkOutputPath(output, [f.root + '/ordinary/other.json']), output);
    assert.equal(checkOutputPath(output, [f.root + '/..ordinary/other.json']), output);
    symlinkSync('target', join(f.root, 'target-alias'));
    assert.throws(() => checkOutputPath(output, [f.root + '/target-alias/findings.json']), /collides with coordinator output/);
    symlinkSync(output, join(f.root, 'dangling'));
    assert.throws(() => checkOutputPath(output, [join(f.root, 'dangling')]), /ENOENT/);
  } finally { f.close(); }
});

test('report and publication containment reject symlinks, hardlinks and overwrite', async () => {
  const { readSourceReport, checkOutputPath, publishArtifact } = await import(modulePath); const f = fixture();
  try {
    const read = path => readSourceReport({ path, root: f.reports, phase: 'delivery', namespace: 'main' }, f.root, f.candidate);
    const link = join(f.reports, 'symbol.md'); symlinkSync(f.report, link); assert.throws(() => read(link));
    const hard = join(f.reports, 'hard.md'); linkSync(f.report, hard); assert.throws(() => read(hard));
    const dir = join(f.root, 'alias'); symlinkSync(f.reports, dir); assert.throws(() => read(join(dir, 'module.md')));
    assert.throws(() => checkOutputPath(f.report)); assert.throws(() => checkOutputPath(join(dir, 'output.json')));
    const out = join(f.root, 'findings.json'); publishArtifact(out, { status: 'failed' });
    assert.throws(() => publishArtifact(out, {}));
  } finally { f.close(); }
});
