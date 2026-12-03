/* Frontend regression suite for the Novem Vitae Donor Management Assistant.
 *
 * Run:  node tests/frontend.test.js
 * Loads static/index.html in jsdom with fetch stubbed (no network, no
 * server) and exercises the computed frontend logic in place:
 *   * due-list MAP tiers (<50 urgent, 50-60 attention, >60 on track;
 *     a single MAP >110 raises nothing — Angela has not ruled on it)
 *   * liver card reference ranges (AST 10-40, ALT 7-56, bilirubin 0.3-1.2)
 *   * ECHO readiness computed states (Met / Pending / Unknown; tank and
 *     off-pressors are NOT tickable — only Solu-Medrol / T4 / time are,
 *     per Angela's Dec 2 ruling)
 *   * handover payload keys (no name / MRN / DOB fields)
 *   * photo hint text, chat PHI note element, To-do + BD review tabs
 *   * zero alert() / Notification code (alerts were cancelled Dec 2)
 *
 * Exit code 0 = all checks pass.
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");

const REPO = path.dirname(path.dirname(path.resolve(__filename)));
const HTML = fs.readFileSync(path.join(REPO, "static", "index.html"), "utf8");

let passed = 0;
const failed = [];
function check(name, cond, detail) {
  if (cond) {
    passed++;
    console.log("  PASS  " + name);
  } else {
    failed.push(name);
    console.log("  FAIL  " + name + "  " + (detail || ""));
  }
}
function eq(name, got, want) {
  check(name, got === want, "got " + JSON.stringify(got) + ", want " + JSON.stringify(want));
}

const scriptErrors = [];
const vc = new VirtualConsole();
vc.on("jsdomError", (e) => scriptErrors.push(String(e && e.detail || e)));

const dom = new JSDOM(HTML, {
  url: "http://localhost/",
  runScripts: "dangerously",
  virtualConsole: vc,
  beforeParse(window) {
    // No network: every API call gets a canned empty answer.
    window.fetch = (url) => {
      const body = String(url).includes("sample-cases")
        ? { ok: true, cases: [] }
        : { ok: false, error: "not signed in" };
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve(body),
      });
    };
    window.Element.prototype.scrollIntoView = function () {};
    window.HTMLCanvasElement.prototype.getContext = function () { return null; };
  },
});

const { window } = dom;
const ev = (code) => window.eval(code);
const $ = (id) => window.document.getElementById(id);

async function main() {
  // Let the inline script + the async session restore settle.
  await new Promise((r) => setTimeout(r, 300));

  console.log("\n== page load ==");
  check("no script errors on load", scriptErrors.length === 0, scriptErrors.join(" | "));
  eq("computeDueItems available", typeof window.computeDueItems, "function");
  eq("evalLiver available", typeof window.evalLiver, "function");
  eq("renderEchoCard available", typeof window.renderEchoCard, "function");
  eq("donorRecordForHandoff available", typeof window.donorRecordForHandoff, "function");
  check("To-do tab exists", !!$("todo-tab"));
  check("BD review tab exists", !!$("bd-tab"));
  check("chat PHI note element exists", !!$("chat-phi-note"));

  console.log("\n== due-list MAP tiers ==");
  function dueItemsForMap(map) {
    return ev(
      `(function(){ var d = newDonorRecord(); d.fields['d-map'] = '${map}'; ` +
      `d.fields['d-age'] = '45'; d.fields['d-weight'] = '80'; ` +
      `return computeDueItems(d, null, Date.now()).map(function(i){ return i.kind + ':' + i.sev; }); })()`
    );
  }
  let items = dueItemsForMap(45);
  check("MAP 45 -> map-low urgent", items.includes("map-low:urgent"), JSON.stringify(items));
  items = dueItemsForMap(55);
  check("MAP 55 -> map-low due-soon (attention)", items.includes("map-low:due-soon"), JSON.stringify(items));
  items = dueItemsForMap(70);
  check("MAP 70 -> no map-low item", !items.some((s) => s.startsWith("map-low")), JSON.stringify(items));
  items = dueItemsForMap(110);
  check("MAP 110 single reading -> no MAP item (unruled, not invented)",
    !items.some((s) => s.startsWith("map-low") || s.startsWith("map-high")), JSON.stringify(items));
  items = dueItemsForMap(49);
  check("MAP 49 -> still urgent", items.includes("map-low:urgent"), JSON.stringify(items));
  items = dueItemsForMap(60);
  check("MAP 60 -> on track, no map-low item", !items.some((s) => s.startsWith("map-low")), JSON.stringify(items));

  console.log("\n== liver card ranges ==");
  let liver = ev("evalLiver({ast:25, alt:30, bili:0.8})");
  eq("liver in range -> 'In range'", liver.status, "In range");
  liver = ev("evalLiver({ast:120, alt:30, bili:0.8})");
  eq("liver AST 120 -> '1 outside range'", liver.status, "1 outside range");
  check("liver AST line cites the range", liver.lines.some((l) => l.includes("AST 120") && l.includes("10–40")),
    JSON.stringify(liver.lines));
  liver = ev("evalLiver({ast:25, alt:30, bili:2.0})");
  eq("liver bilirubin 2.0 -> '1 outside range'", liver.status, "1 outside range");
  check("liver bili line cites 0.3–1.2", liver.lines.some((l) => l.includes("Total bilirubin 2.0") && l.includes("0.3–1.2")),
    JSON.stringify(liver.lines));
  liver = ev("evalLiver({ast:5, alt:30, bili:0.8})");
  check("liver AST 5 below range is flagged (current behaviour; Angela has not ruled on below-range)",
    liver.status === "1 outside range" && liver.lines.some((l) => l.includes("below the range")),
    JSON.stringify(liver.lines));
  liver = ev("evalLiver({})");
  eq("liver nothing entered -> 'Not entered'", liver.status, "Not entered");
  liver = ev("evalLiver({ast:120, alt:200, bili:2.0})");
  check("liver always says no single value rules the liver out",
    liver.lines.some((l) => l.includes("No single value rules the liver out")),
    JSON.stringify(liver.lines));

  console.log("\n== ECHO readiness computed states ==");
  ev(`(function(){
    var d = newDonorRecord(); d.optnId = '123456';
    donors.length = 0; donors.push(d); activeDonorId = d.id;
    d.fields['d-cvp'] = '8';
    renderEchoCard(readVitals());
  })()`);
  let echoHtml = $("d-echo-list").innerHTML;
  check("ECHO tank CVP 8 -> Met", echoHtml.includes("Full tank") && echoHtml.includes(">Met<"), echoHtml);
  check("ECHO tank row has NO checkbox (computed, not tickable)",
    !/<input[^>]*data-echo-check="tank"/.test(echoHtml), echoHtml);
  check("ECHO off-pressors row has NO checkbox (computed, not tickable)",
    !/<input[^>]*data-echo-check="off"/.test(echoHtml), echoHtml);
  check("ECHO Solu-Medrol / T4 / time ARE tickable checkboxes",
    /data-echo-check="solumedrol"/.test(echoHtml) &&
    /data-echo-check="t4"/.test(echoHtml) &&
    /data-echo-check="time"/.test(echoHtml), echoHtml);
  ev(`(function(){ var d = activeDonor(); d.fields['d-cvp'] = ''; renderEchoCard(readVitals()); })()`);
  echoHtml = $("d-echo-list").innerHTML;
  check("ECHO tank no CVP -> Unknown", echoHtml.includes(">Unknown<"), echoHtml);
  ev(`(function(){ var d = activeDonor(); d.fields['d-cvp'] = '20'; renderEchoCard(readVitals()); })()`);
  echoHtml = $("d-echo-list").innerHTML;
  check("ECHO tank CVP 20 -> Pending", echoHtml.includes(">Pending<"), echoHtml);

  console.log("\n== handover payload ==");
  const payload = ev(`(function(){
    var d = newDonorRecord();
    document.getElementById('d-optn').value = '123456';
    document.getElementById('d-wb-coordinator').value = 'Lorena';
    document.getElementById('d-map').value = '58';
    document.getElementById('d-rx').value = 'LR 500 mL challenge';
    d.interventions.push({text:'Fluid bolus given', ts:'2026-12-02T10:00:00Z'});
    return donorRecordForHandoff(d);
  })()`);
  function allKeys(o, acc) {
    if (o && typeof o === "object") {
      Object.keys(o).forEach((k) => { acc.push(k); allKeys(o[k], acc); });
    }
    return acc;
  }
  const keys = allKeys(payload, []);
  check("handover: no name/mrn/dob keys anywhere",
    !keys.some((k) => /^(name|mrn|dob|patientname|medicalrecord)$/i.test(k)), JSON.stringify(keys));
  eq("handover: optnId kept", payload.optnId, "123456");
  check("handover: carries recs/echo/due/flotrac/vent/bd",
    ["recs", "echo", "due", "flotrac", "vent", "bd"].every((k) => k in payload),
    JSON.stringify(Object.keys(payload)));
  check("handover: coordinator kept (staff name, not patient PHI)", payload.coordinator === "Lorena");

  console.log("\n== PHI hints + zero-alert code ==");
  check("photo button hint present",
    window.document.body.textContent.includes("Keep the monitor header — patient name and MRN — out of frame."));
  check("photo modal hint present",
    window.document.body.textContent.includes("Keep the patient name and MRN at the top of the screen out of the photo."));
  const dashFields = ev("DASH_FIELDS.slice()");
  check("DASH_FIELDS has no identifier field",
    !dashFields.some((f) => /name|mrn|dob/i.test(f)), JSON.stringify(dashFields));
  check("no alert( calls in page source", !/\balert\s*\(/.test(HTML));
  check("no Notification API in page source",
    !HTML.includes("new Notification") && !HTML.includes("Notification.requestPermission"));
  check("ECHO signal wording is a one-time signal, not an alert",
    HTML.includes("Ready for ECHO") && !/alert\(/.test(HTML));

  console.log("\n" + passed + " passed, " + failed.length + " failed");
  if (failed.length) {
    console.log("FAILED: " + failed.join(", "));
    process.exitCode = 1;
  } else {
    console.log("ALL TESTS PASSED");
  }
}

main()
  .catch((e) => { console.error(e); process.exitCode = 1; })
  .finally(() => { try { dom.window.close(); } catch (e) {} });
