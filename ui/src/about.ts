import { $, getJson } from "./common.js";

// The version is the deploy time and commit (YYYY-MM-DD_hh.mm.ss_<short sha>, UTC), or "dev" when run from a checkout.
getJson("/api/about").then(({ version }) => { $("version").textContent = version; });
