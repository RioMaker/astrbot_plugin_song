// Short-lived ncm-api worker. Only the selected row may go to the parent.
const path = require("node:path");
const send = process.stdout.write.bind(process.stdout);
for (const method of ["log", "info", "debug", "warn", "error"]) {
  console[method] = () => {};
}

async function resolveTrack(id) {
  const api = require(path.resolve("node_modules/@neteasecloudmusicapienhanced/api"));
  const result = await api.song_url_v1({ id, level: "exhigh", unblock: "true" });
  const row = result?.body?.data?.[0];
  if (result?.body?.code !== 200 || String(row?.id) !== id || !row.url) {
    throw new Error("Missing recording");
  }
  // The matching service also uses the literal string "null" for full tracks.
  if (row.freeTrialInfo != null && row.freeTrialInfo !== "null") {
    throw new Error("Preview only");
  }
  send("\nSONG_SOURCE " + JSON.stringify({ id, url: row.url }), () => process.exit(0));
}

resolveTrack(process.argv[2]).catch(() => process.exit(1));
