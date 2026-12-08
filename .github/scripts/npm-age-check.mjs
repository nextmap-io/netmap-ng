// Fail when a package added or changed in frontend/package-lock.json (direct or
// transitive) was published less than MIN_AGE_DAYS ago. Fails closed: a version
// whose publish date cannot be read is an error, not a skip.
//
// Usage: node npm-age-check.mjs <base-lockfile> <head-lockfile>
import { readFileSync } from "node:fs";

const MIN_AGE_DAYS = Number(process.env.MIN_AGE_DAYS || 7);
const [basePath, headPath] = process.argv.slice(2);

const load = (p) => {
  try {
    return JSON.parse(readFileSync(p, "utf8")).packages || {};
  } catch {
    return {};
  }
};
const base = load(basePath);
const head = load(headPath);

const changed = new Map(); // "name@version" -> name
for (const [path, entry] of Object.entries(head)) {
  if (!path || !entry.version || entry.link) continue;
  if (base[path]?.version === entry.version) continue;
  const name = entry.name || path.slice(path.lastIndexOf("node_modules/") + "node_modules/".length);
  changed.set(`${name}@${entry.version}`, name);
}

console.log(`${changed.size} package version(s) added or changed`);
const times = new Map();
let failed = 0;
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
  if (ageDays < MIN_AGE_DAYS) {
    console.log(`::error::${spec} was published ${ageDays.toFixed(1)} days ago (minimum ${MIN_AGE_DAYS})`);
    failed++;
  }
}

if (failed) {
  console.log(`::error::${failed} package version(s) fail the ${MIN_AGE_DAYS}-day age gate`);
  process.exit(1);
}
console.log(`All added or changed versions are older than ${MIN_AGE_DAYS} days`);
