// Fail when a package added or changed in frontend/package-lock.json (direct or
// transitive) was published less than MIN_AGE_DAYS ago. Fails closed: a version
// whose publish date cannot be read is an error, not a skip.
//
// Usage: node npm-age-check.mjs <base-lockfile> <head-lockfile>
import { readFileSync } from "node:fs";

const MIN_AGE_DAYS = Number(process.env.MIN_AGE_DAYS || 7);
const [basePath, headPath] = process.argv.slice(2);

const load = (p, { required }) => {
  try {
    const pkgs = JSON.parse(readFileSync(p, "utf8")).packages;
    if (pkgs && typeof pkgs === "object") return pkgs;
  } catch {
    // handled below
  }
  if (required) {
    console.log(`::error::Cannot read a lockfileVersion >= 2 "packages" map from ${p}`);
    process.exit(1);
  }
  return {};
};
const base = load(basePath, { required: false });
const head = load(headPath, { required: true });

let failed = 0;
const changed = new Map(); // "name@version" -> name
for (const [path, entry] of Object.entries(head)) {
  if (!path || entry.link) continue; // root project / workspace links
  const prev = base[path];
  if (
    prev &&
    prev.version === entry.version &&
    prev.resolved === entry.resolved &&
    prev.integrity === entry.integrity
  ) {
    continue;
  }
  const name = entry.name || path.slice(path.lastIndexOf("node_modules/") + "node_modules/".length);
  const file = name.slice(name.lastIndexOf("/") + 1);
  const expected = `https://registry.npmjs.org/${name}/-/${file}-${entry.version}.tgz`;
  if (!entry.version || entry.resolved !== expected) {
    console.log(`::error::${path}: not a plain npm registry tarball (resolved=${entry.resolved}, expected ${expected})`);
    failed++;
    continue;
  }
  changed.set(`${name}@${entry.version}`, name);
}

console.log(`${changed.size} package version(s) added or changed`);
const times = new Map();
const now = Date.now();

for (const [spec, name] of changed) {
  const version = spec.slice(name.length + 1);
  let t = times.get(name);
  if (!t) {
    const res = await fetch(`https://registry.npmjs.org/${name.replace("/", "%2F")}`, {
      headers: { accept: "application/json" },
    });
    t = res.ok ? (await res.json()).time || {} : {};
    times.set(name, t);
  }
  const published = t[version];
  if (!published) {
    console.log(`::error::Cannot read the publish date of ${spec}`);
    failed++;
    continue;
  }
  const ageDays = (now - Date.parse(published)) / 86_400_000;
  if (!Number.isFinite(ageDays) || ageDays < MIN_AGE_DAYS) {
    console.log(`::error::${spec} was published ${ageDays.toFixed(1)} days ago (minimum ${MIN_AGE_DAYS})`);
    failed++;
  }
}

if (failed) {
  console.log(`::error::${failed} package version(s) fail the ${MIN_AGE_DAYS}-day age gate`);
  process.exit(1);
}
console.log(`All added or changed versions are older than ${MIN_AGE_DAYS} days`);
